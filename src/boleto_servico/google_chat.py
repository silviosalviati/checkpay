"""Alerta de fraude num grupo do Google Chat, por webhook.

Dispara quando um boleto é negado por fraude: o sistema o considerou falso, o banco mostrou
outro beneficiário, ou uma pessoa rejeitou marcando suspeita de fraude. O envio passa pela
mesma fila das outras notificações, que repete se a internet falhar.
"""
from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import Connection, Engine, delete, insert, select

from . import NOME as SISTEMA
from . import selos
from .banco import agora, auditar, integracoes, notificacoes, travar
from .config import Config
from .lgpd import mascarar

NOME = "google_chat"
CANAL = "GCHAT"
TIMEOUT = 10
TITULOS = {"SISTEMA": ("🚨", "Boleto falso barrado"), "BANCO": ("🛑", "Pagamento interrompido: outro beneficiário no banco"),
           "PESSOA": ("⚠️", "Boleto rejeitado por suspeita de fraude")}


class ErroChat(Exception):
    """Mensagem pode ser exibida; nunca traz a URL, que contém a senha do webhook."""


# ------------------------------------------------------------ configuração

def validar(url: str, painel: str) -> tuple[str, str]:
    """Só o endereço do Google: senão, o campo serviria para mandar dados a qualquer lugar."""
    url, painel = url.strip(), painel.strip().rstrip("/")
    u = urlsplit(url)
    q = parse_qs(u.query)
    if not (u.scheme == "https" and u.netloc == "chat.googleapis.com" and re.fullmatch(r"/v1/spaces/[\w-]+/messages", u.path)
            and q.get("key") and q.get("token") and len(url) <= 500):
        raise ErroChat("Esse não é um link de webhook do Google Chat. Ele começa com https://chat.googleapis.com/v1/spaces/")
    if painel and not re.fullmatch(r"https?://[\w.-]+(:\d+)?", painel):
        raise ErroChat("O endereço do painel deve ser como https://contas.suaempresa.com.br")
    return url, painel


def atual(c: Connection, cfg: Config):
    """Configuração em uso, ou None. Trocada direto no banco, não vale: o alerta iria para o golpista."""
    r = c.execute(select(integracoes).where(integracoes.c.nome == NOME)).first()
    return r if r and selos.integracao_integra(c, cfg, NOME) else None


def _gravar(c: Connection, cfg: Config, u, evento: str) -> None:
    auditar(c, cfg, evento, f"integracao:{NOME}", usuario=u.id, selo=selos.selo_integracao(c, cfg, NOME))


def ligar(eng: Engine, cfg: Config, u, url: str, painel: str) -> None:
    """Só grava depois de o grupo receber a mensagem de teste."""
    with eng.connect() as c:
        salva = atual(c, cfg)
    url, painel = validar(url or (salva.url if salva else ""), painel)
    enviar(url, {"text": f"✅ *{' '.join(SISTEMA)} conectado*\nEste grupo vai receber um aviso quando um boleto for negado por suspeita de fraude. "
                         f"Ligado por {_limpo(u.nome)}."})
    with eng.begin() as c:
        travar(c)
        c.execute(delete(integracoes).where(integracoes.c.nome == NOME))
        c.execute(insert(integracoes).values(nome=NOME, url=url, painel_url=painel, por=u.id, em=agora()))
        _gravar(c, cfg, u, "INTEGRACAO_LIGADA")


def desligar(eng: Engine, cfg: Config, u) -> None:
    with eng.begin() as c:
        travar(c)
        c.execute(delete(integracoes).where(integracoes.c.nome == NOME))
        _gravar(c, cfg, u, "INTEGRACAO_DESLIGADA")


# ------------------------------------------------------------ alerta

def avisar(c: Connection, cfg: Config, i, origem: str, motivos: list[str], quem: str | None = None) -> None:
    """Na transação da recusa: ou os dois ficam gravados, ou nenhum. `i` é um Item de contas_a_pagar."""
    if not atual(c, cfg):
        return
    ja = c.scalar(select(notificacoes.c.id).where(notificacoes.c.documento_id == i.id, notificacoes.c.canal == CANAL,
                                                  notificacoes.c.status != "FALHOU").limit(1))
    if ja and origem == "PESSOA":
        return  # o grupo já soube quando o sistema barrou
    conteudo = {
        "origem": origem, "emissor": i.emissor, "documento": (i.relatorio.get("impresso") or {}).get("documento_beneficiario"),
        "valor": f"{i.valor:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") if i.valor is not None else None,
        "vencimento": f"{i.vencimento:%d/%m/%Y}" if i.vencimento else None, "conta": i.doc.rotulo, "motivos": motivos[:3],
        "quem": quem, "arquivo": i.arquivo}
    c.execute(insert(notificacoes).values(documento_id=i.id, canal=CANAL, conteudo=mascarar(conteudo), status="PENDENTE",
                                          tentativas=0, proxima_tentativa=agora()))


_LINK = re.compile(r"\b(?:https?:|www\.)\S*|\b[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|info|br|io|co|me|app|link|site|online|top|xyz)\b\S*", re.IGNORECASE)


def _limpo(v: Any) -> str:
    """Nome e motivo vêm do boleto: sem marcação, menção ao grupo inteiro nem link clicável."""
    v = re.sub(r"\*{2,}", lambda m: "•" * len(m[0]), str(v or ""))  # a máscara do CPF/CNPJ continua visível
    v = re.sub(r"[<>*_~`|\[\]]", " ", v)
    v = _LINK.sub("(link removido)", v)
    return " ".join(v.split())[:300]


def mensagem(doc_id: str, d: dict[str, Any], painel: str) -> dict[str, Any]:
    icone, titulo = TITULOS[d["origem"]]
    valor = f"R$ {d['valor']}" if d["valor"] else "Valor não identificado"
    campos = [("🏢 Fornecedor no boleto", " · ".join(_limpo(x) for x in (d["emissor"], d["documento"]) if x)), ("💰 Valor", valor),
              ("📅 Vencimento", d["vencimento"]), ("🏦 Conta que receberia", _limpo(d["conta"])),
              ("👤 Rejeitado por", _limpo(d["quem"])), ("📄 Arquivo", _limpo(d["arquivo"]))]
    passo = ("Não pague este boleto. Confirme a cobrança com o fornecedor por um telefone que vocês já tinham, "
             "nunca pelo que está no boleto.")
    motivos = [_limpo(m) for m in d["motivos"]]
    secoes = [{"widgets": [{"decoratedText": {"topLabel": r, "text": html.escape(str(v)), "wrapText": True}} for r, v in campos if v]}]
    if motivos:
        secoes.append({"header": "🔎 Por que foi negado", "widgets": [{"textParagraph": {"text": "<br>".join("• " + html.escape(m) for m in motivos)}}]})
    final: list[dict[str, Any]] = [{"textParagraph": {"text": f"<b>✋ O que fazer:</b> {passo}"}}]
    if painel:
        final.append({"buttonList": {"buttons": [{"text": "Abrir no sistema", "onClick": {"openLink": {"url": f"{painel}/painel/boletos/{doc_id}"}}}]}})
    secoes.append({"widgets": final})
    return {"text": f"{icone} *{titulo}*\n{_limpo(d['emissor'])}, {valor}. Não pague.",
            "cardsV2": [{"cardId": f"boleto-{doc_id}", "card": {"header": {"title": f"{icone} {titulo}", "subtitle": "Nenhum pagamento deve ser feito"},
                                                               "sections": secoes}}]}


def enviar(url: str, corpo: dict[str, Any]) -> None:
    try:
        r = httpx.post(url, json=corpo, timeout=TIMEOUT, follow_redirects=False)
        if r.status_code == 400 and "cardsV2" in corpo:  # cartão recusado: o aviso vale mais que o formato
            card = corpo["cardsV2"][0]["card"]
            motivos = [w["textParagraph"]["text"] for s in card["sections"] for w in s["widgets"] if "textParagraph" in w]
            simples = html.unescape(re.sub(r"<[^>]+>", " ", "\n".join(motivos).replace("<br>", "\n")))
            r = httpx.post(url, json={"text": corpo["text"] + "\n" + simples}, timeout=TIMEOUT, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise ErroChat("Não consegui falar com o Google Chat. Verifique a internet ou o bloqueio da rede da empresa") from exc
    if r.status_code != 200:
        raise ErroChat({400: "O Google Chat recusou a mensagem (400)", 401: "O link do webhook não é mais válido (401)",
                        403: "O link do webhook não é mais válido ou foi bloqueado pela empresa (403)", 404: "O grupo ou o webhook não existe mais (404)",
                        429: "Muitas mensagens em pouco tempo (429)"}.get(r.status_code, f"O Google Chat respondeu com erro {r.status_code}"))


def entregar(eng: Engine, cfg: Config, n) -> None:
    with eng.connect() as c:
        conf = atual(c, cfg)
    if not conf:
        raise ErroChat("Integração desligada")
    enviar(conf.url, mensagem(n.documento_id, n.conteudo, conf.painel_url))


def ultimos(c: Connection, limite: int = 10) -> list:
    return c.execute(select(notificacoes).where(notificacoes.c.canal == CANAL).order_by(notificacoes.c.id.desc()).limit(limite)).all()
