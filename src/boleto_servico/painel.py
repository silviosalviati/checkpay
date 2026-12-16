"""Painel web de contas a pagar (HTML renderizado no servidor)."""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select

from boleto_validator.codigos import linha_arrecadacao_para_barras, linha_bancaria_para_barras

from . import NOME
from . import andamento
from . import antifraude as af
from . import aprendizado as ap
from . import assistente as ass
from . import contas_a_pagar as cp
from . import extracao, google_chat, relatorios, usuarios, veredito, vigilancia
from .banco import agora, andamentos, auditar, auditoria, bloqueios, destinos, documentos, fornecedores, leituras_ia
from .banco import usuarios as tab_usuarios
from .codigo_barras import barras_itf
from .config import Config
from .processamento import ReferenciaEntrada
from .recebimento import EXTENSOES, EnvioRecusado, receber

AQUI = Path(__file__).parent
COOKIE = "sessao"
POR_PAGINA = 50
templates = Jinja2Templates(AQUI / "templates")
_pdfium = threading.Lock()  # o PDFium não aceita uso simultâneo

ROTULOS = {
    "VALIDO": "Conferido", "REVISAR": "Revisar", "INVALIDO": "Bloqueado", "NAO_LIDO": "Não lido",
    "ERRO": "Erro no arquivo", "PENDENTE": "Na fila", "PROCESSANDO": "Lendo",
    "AGUARDANDO": "Aguardando decisão", "APROVADO": "Aprovado", "REJEITADO": "Rejeitado", "PAGO": "Pago",
}
TELAS = [("geral", "Visão geral"), ("decidir", "Para aprovar"), ("pagar", "Para pagar"),
         ("problema", "Com problema"), ("historico", "Histórico")]
PERIODOS = {"30": "30 dias", "90": "90 dias", "365": "12 meses", "tudo": "Todo o período"}
EVENTOS = {
    "RECEBIDO": "Boleto recebido", "CONCLUIDO": "Leitura e validação concluídas", "APROVADO": "Aprovado",
    "REJEITADO": "Rejeitado", "PAGO": "Marcado como pago", "ORIGINAL_VISTO": "Documento original visualizado",
    "NOTIFICACAO_ENVIADA": "Notificação enviada", "NOTIFICACAO_FALHOU": "Notificação falhou",
    "ARQUIVO_EXPURGADO": "Arquivo original apagado", "SELADO": "Proteção contra alteração ativada",
    "ANALISADO": "Conta creditada identificada", "FORNECEDOR_LIGADO": "Ligado ao fornecedor",
    "PRIMEIRA_APROVACAO": "Primeira aprovação", "BANCO_CONFERIDO": "Beneficiário conferido no banco",
    "BANCO_DIVERGENTE": "O banco mostrou outro beneficiário", "CONTA_PROPOSTA": "Conta cadastrada",
    "CONTA_CONFIRMADA": "Conta confirmada", "CONTA_RECUSADA": "Conta recusada", "CONTA_BLOQUEADA": "Conta bloqueada",
    "CONTA_DESBLOQUEADA": "Conta desbloqueada", "LOGIN_FALHOU": "Falha de acesso", "USUARIO_CRIADO": "Usuário criado",
    "SENHA_REDEFINIDA": "Senha redefinida pelo administrador", "USUARIO_ATIVADO": "Usuário reativado",
    "USUARIO_DESATIVADO": "Usuário desativado", "IA_LEU": "Leitura da IA local concluída",
    "INTEGRACAO_LIGADA": "Google Chat ligado", "INTEGRACAO_DESLIGADA": "Google Chat desligado",
    "CATEGORIA_ENSINADA": "Categoria corrigida",
    "ACESSO_ADULTERADO": "Acesso negado: cadastro adulterado",
}
AVISOS = {
    "aprovado": "Boleto aprovado.", "rejeitado": "Boleto rejeitado.", "pago": "Pagamento registrado.",
    "chat": "Google Chat ligado. Confira a mensagem de teste no grupo.", "chat-off": "Google Chat desligado.",
    "lote": "Boletos enviados. Acompanhe a leitura aqui.", "categoria": "Aprendido. Vale também para os próximos boletos deste emissor.",
    "enviado": "Boleto enviado. A leitura costuma levar alguns segundos.", "senha": "Senha alterada. Entre de novo.",
    "usuario": "Usuário atualizado.", "parcial": "Sua aprovação foi registrada. Falta um segundo aprovador.",
    "cadastrada": "Conta cadastrada. Um aprovador precisa confirmar.", "confirmada": "Conta confirmada.",
    "recusada": "Conta recusada.", "bloqueada": "Conta bloqueada para todos os fornecedores.",
    "desbloqueada": "Conta desbloqueada.", "conferido": "Beneficiário confere. Pode confirmar o pagamento no banco.",
}


class Mensagem(Exception):
    """Vira uma página de erro legível."""

    def __init__(self, codigo: int, texto: str) -> None:
        self.codigo, self.texto = codigo, texto


# ------------------------------------------------------------ formatação

def _brl(v: Decimal | None) -> str:
    if v is None:
        return "—"
    return "R$ " + f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _legivel(v, campo: str) -> str:
    """Valores das divergências, que vêm do motor como texto."""
    if v is None:
        return "—"
    try:
        if campo == "valor":
            return _brl(Decimal(v))
        if campo == "vencimento":
            return _data(date.fromisoformat(v))
    except (ArithmeticError, ValueError, TypeError):
        pass
    return str(v)


def _linha(v: str) -> str:
    """Linha digitável com a pontuação usual, para conferir a olho."""
    if len(v) == 47:
        return f"{v[:5]}.{v[5:10]} {v[10:15]}.{v[15:21]} {v[21:26]}.{v[26:32]} {v[32]} {v[33:]}"
    return " ".join(f"{v[i:i + 11]}-{v[i + 11:i + 12]}" for i in range(0, len(v), 12))


def _curto(v: Decimal) -> str:
    """Valores do eixo: R$ 5 mil."""
    for limite, nome in ((Decimal(10**6), " mi"), (Decimal(1000), " mil")):
        if v >= limite:
            return f"R$ {(v / limite).normalize():f}{nome}".replace(".", ",")
    return f"R$ {v.normalize():f}".replace(".", ",")


SEMANA = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")


def _data(v: date | None) -> str:
    return v.strftime("%d/%m/%Y") if v else "—"


def _prazo(dias: int | None) -> str:
    if dias is None:
        return "sem vencimento"
    if dias < 0:
        return f"venceu há {-dias} dia{'s' if dias < -1 else ''}"
    return {0: "vence hoje", 1: "vence amanhã"}.get(dias, f"vence em {dias} dias")


templates.env.filters.update(brl=_brl, curto=_curto, legivel=_legivel, linha=_linha, semana=lambda d: SEMANA[d.weekday()], data=_data, prazo=_prazo, rotulo=lambda s: ROTULOS.get(s, s))

_macros = templates.env.get_template("_icones.html").module
templates.env.globals.update(nome_sistema=NOME, icone=_macros.icone, emblema=_macros.emblema)

def _contar(abertos: list[cp.Item]) -> dict[str, int]:
    return {nome: sum(map(filtro, abertos)) for nome, filtro in cp.ABAS.items()}


def _pagina(request: Request, nome: str, codigo: int = 200, **ctx) -> HTMLResponse:
    cfg: Config = request.app.state.cfg

    def momento(v: datetime | str | None) -> str:
        if not v:
            return "—"
        v = datetime.fromisoformat(v) if isinstance(v, str) else v
        return usuarios._utc(v).astimezone(ZoneInfo(cfg.fuso)).strftime("%d/%m/%Y %H:%M")
    u = getattr(request.state, "usuario", None)
    if u and "contagem" not in ctx:
        with request.app.state.eng.connect() as c:
            ctx["contagem"] = _contar(cp.em_aberto(c))
    if u:
        with request.app.state.eng.connect() as c:
            ctx["contas_pendentes"] = af.pendentes(c)
        ctx["perigos"] = _ronda(request)
    base = {"usuario": u, "eventos": EVENTOS, "versao": request.app.version, "telas": TELAS,
            "perfis": usuarios.PERFIS, "momento": momento, "tem_ia": bool(cfg.ia_url),
            "recolhido": request.cookies.get("menu") == "recolhido",  # pelo servidor, para a tela não piscar ao abrir
            "pulso": getattr(request.state, "pulso", ""),
            "vivo": request.method == "GET" and codigo == 200 and request.url.path.split("/")[-1] not in FORMULARIOS,
            "atalhos": {k: v[0] for k, v in ass.ATALHOS.items()},
            "hoje": cfg.hoje(), "hora": datetime.now(ZoneInfo(cfg.fuso)).hour, "aviso": AVISOS.get(request.query_params.get("ok", ""))}
    return templates.TemplateResponse(request, nome, base | ctx, status_code=codigo)


# Não mudam nada na tela. Ver o original entra aqui também para a atualização não se realimentar.
SEM_EFEITO = ("ORIGINAL_VISTO", "LOGIN", "LOGIN_FALHOU", "EXPORTADO")
FORMULARIOS = ("enviar", "senha", "usuarios", "integracoes", "assistente")  # trocar a tela perderia o que está nela


def _pulso(request: Request) -> str:
    """Muda quando há algo novo a mostrar. O navegador pergunta por ele a cada poucos segundos."""
    e = request.app.state
    perigos = _ronda(request)
    with e.eng.connect() as c:
        fato = c.scalar(select(auditoria.c.id).where(auditoria.c.evento.not_in(SEM_EFEITO))
                        .order_by(auditoria.c.id.desc()).limit(1))
        # Começar a ler e a IA desistir de um boleto não vão para a auditoria.
        lendo = c.scalar(select(func.count()).where(documentos.c.status == "PROCESSANDO"))
        passo = c.scalar(select(func.max(andamentos.c.desde)))
        ia = c.execute(select(func.count(), func.sum(leituras_ia.c.tentativas)).select_from(leituras_ia)).first()
    return hashlib.sha256(repr((fato, lendo, str(passo), tuple(ia), e.cfg.hoje(), perigos, request.app.version)).encode()).hexdigest()[:16]


def _ronda(request: Request, ja: bool = False) -> list[str]:
    """Resultado da ronda de integridade, refeita no máximo a cada RONDA segundos."""
    e = request.app.state
    if ja or time.monotonic() - getattr(e, "ronda_em", float("-inf")) > RONDA:
        with e.eng.begin() as c:
            e.ronda = vigilancia.problemas(c, e.cfg)
        e.ronda_em = time.monotonic()
    return e.ronda[0]


RONDA = 120


def _ir(destino: str) -> RedirectResponse:
    return RedirectResponse(destino, 303)


# ------------------------------------------------------------ acesso

def _mesma_origem(request: Request) -> None:
    """CSRF: além do cookie SameSite=Strict, formulário só vale se vier deste endereço."""
    if request.method == "POST" and urlsplit(request.headers.get("origin", "")).netloc != request.headers.get("host"):
        raise Mensagem(403, "Pedido recusado por segurança. Volte ao painel e tente de novo.")


def _logado(request: Request):
    e, token = request.app.state, request.cookies.get(COOKIE)
    u = usuarios.da_sessao(e.eng, e.cfg, token)
    if not u:
        raise HTTPException(303, headers={"Location": "/painel/entrar"})
    request.state.usuario = u
    if u.trocar_senha and request.url.path not in ("/painel/senha", "/painel/sair"):
        raise HTTPException(303, headers={"Location": "/painel/senha"})
    if request.method == "GET" and "/pagina/" not in request.url.path:
        request.state.pulso = _pulso(request)  # antes de ler os dados: o que mudar no meio ainda será avisado
    return u


def _volta_segura(v: str) -> str:
    return v if v.startswith("/painel") and "\\" not in v and "//" not in v and v.isprintable() else "/painel"


def _perfil(nome: str):
    def checar(u: Logado):
        if u.perfil != nome:
            raise Mensagem(403, "Seu perfil não tem acesso a esta página.")
        return u
    return checar


Logado = Annotated[object, Depends(_logado)]
Lancador = Annotated[object, Depends(_perfil("LANCADOR"))]
Admin = Annotated[object, Depends(_perfil("ADMIN"))]
rotas = APIRouter(prefix="/painel", include_in_schema=False, dependencies=[Depends(_mesma_origem)])


@rotas.get("/entrar")
def tela_entrar(request: Request):
    return _pagina(request, "entrar.html")


@rotas.post("/entrar")
def entrar(request: Request, email: Annotated[str, Form()], senha: Annotated[str, Form()]):
    cfg: Config = request.app.state.cfg
    token = usuarios.entrar(request.app.state.eng, cfg, email, senha)
    if not token:
        return _pagina(request, "entrar.html", 401, email=email,
                       erro="E-mail ou senha incorretos. Após 5 erros, a conta fica bloqueada por 15 minutos.")
    r = _ir("/painel")
    r.set_cookie(COOKIE, token, max_age=cfg.sessao_horas * 3600, httponly=True, samesite="strict",
                 secure=cfg.cookie_seguro or request.url.scheme == "https")
    return r


@rotas.post("/sair")
def sair(request: Request):
    usuarios.sair(request.app.state.eng, request.app.state.cfg, request.cookies.get(COOKIE))
    r = _ir("/painel/entrar")
    r.delete_cookie(COOKIE)
    return r


@rotas.get("/senha")
def tela_senha(request: Request, u: Logado):
    return _pagina(request, "senha.html")


@rotas.post("/senha")
def trocar_senha(request: Request, u: Logado, atual: Annotated[str, Form()], nova: Annotated[str, Form()],
                 repetida: Annotated[str, Form()]):
    try:
        if nova != repetida:
            raise usuarios.ErroUsuario("As senhas novas não são iguais")
        usuarios.trocar_senha(request.app.state.eng, request.app.state.cfg, u, atual, nova)
    except usuarios.ErroUsuario as exc:
        return _pagina(request, "senha.html", 422, erro=str(exc))
    return _ir("/painel/entrar?ok=senha")


# ------------------------------------------------------------ boletos

ALTURA_GRAFICO = 230  # as linhas de grade em painel.css dependem deste valor


@rotas.get("")
def fila(request: Request, u: Logado, aba: str = "geral", pagina: int = 1, q: str = "", dia: str = ""):
    if aba not in dict(TELAS):
        aba = "geral"
    pagina, q, hoje = min(max(pagina, 1), 100_000), q.strip()[:100], request.app.state.cfg.hoje()
    total, encerrados = 0, []
    with request.app.state.eng.connect() as c:
        abertos = cp.em_aberto(c)
        passos = andamento.atuais(c)
        if aba == "historico":
            encerrados, total = cp.historico(c, POR_PAGINA, (pagina - 1) * POR_PAGINA, q)
        extras = {"pagos": cp.pagos_desde(c, agora() - timedelta(days=30)), "atividade": cp.atividade(c, 6),
                  "prioridades": ass.prioridades(c, request.app.state.cfg, cp.todos(c), _brl)} if aba == "geral" else {}
    itens, filtro = encerrados, None
    if aba != "historico":
        itens = [i for i in abertos if cp.ABAS[aba](i)]
        if dia == "vencidos":
            itens, filtro = [i for i in itens if i.vencimento and i.vencimento < hoje], "Vencidos"
        elif dia:
            try:
                data = date.fromisoformat(dia)
            except ValueError:
                data, dia = None, ""
            if data:
                itens, filtro = [i for i in itens if i.vencimento == data], f"Vencimento em {_data(data)}"
        itens = cp.filtrar(itens, q) if q else itens
    dias, topo = cp.agenda(abertos, hoje, ALTURA_GRAFICO)
    grupos = [("", itens, None)] if aba == "historico" else cp.agrupar(itens, hoje)
    return _pagina(request, "fila.html", aba=aba, passos=passos, lendo=[i for i in abertos if cp.ABAS["processando"](i)], itens=itens, grupos=grupos, proximo=cp.proximo(u, abertos, ""),
                   **extras, contagem=_contar(abertos), q=q, dia=dia, filtro=filtro,
                   resumo=cp.resumir(abertos, hoje), agenda=dias, topo=topo,
                   altura=ALTURA_GRAFICO, pagina=pagina, tem_mais=pagina * POR_PAGINA < total)


@rotas.get("/enviar")
def tela_enviar(request: Request, u: Lancador):
    return _pagina(request, "enviar.html", extensoes=",".join(sorted(EXTENSOES)))


@rotas.post("/enviar")
def enviar(request: Request, u: Lancador, arquivo: Annotated[list[UploadFile], File()],
           documento: Annotated[str, Form()] = "", valor: Annotated[str, Form()] = "",
           vencimento: Annotated[str, Form()] = "", senha_pdf: Annotated[str, Form()] = ""):
    if len(arquivo) > 1:
        return _enviar_lote(request, u, arquivo)
    ref = {"documento_beneficiario": documento.strip(), "valor": valor.strip().removeprefix("R$").strip(),
           "vencimento": vencimento, "senha_pdf": senha_pdf}
    if "," in ref["valor"]:
        ref["valor"] = ref["valor"].replace(".", "").replace(",", ".")
    ref = {k: v for k, v in ref.items() if v}
    try:
        ReferenciaEntrada.model_validate(ref)
        doc_id = receber(request.app.state.eng, request.app.state.cfg, arquivo[0].filename, arquivo[0].file,
                         json.dumps(ref) if ref else None, u.id)
    except (ValidationError, EnvioRecusado) as exc:
        if isinstance(exc, ValidationError):
            nomes = {"documento_beneficiario": "CPF/CNPJ", "valor": "valor", "vencimento": "vencimento"}
            erro = "Confira: " + ", ".join(nomes.get(str(e["loc"][0]), "dados") for e in exc.errors())
        else:
            erro = str(exc)
        return _pagina(request, "enviar.html", 422, erro=erro, extensoes=",".join(sorted(EXTENSOES)),
                       valores={"documento": documento, "valor": valor, "vencimento": vencimento})
    return _ir(f"/painel/boletos/{doc_id}?ok=enviado")


LOTE_MAXIMO = 50


def _enviar_lote(request: Request, u, arquivos: list[UploadFile]):
    """Vários de uma vez, sem dados esperados: eles valeriam para um boleto só."""
    if len(arquivos) > LOTE_MAXIMO:
        return _pagina(request, "enviar.html", 422, erro=f"Envie no máximo {LOTE_MAXIMO} arquivos por vez. Nenhum foi enviado.",
                       extensoes=",".join(sorted(EXTENSOES)))
    recusados = []
    for a in arquivos:
        try:
            receber(request.app.state.eng, request.app.state.cfg, a.filename, a.file, None, u.id)
        except EnvioRecusado as exc:
            recusados.append(f"{a.filename}: {exc}")
    if recusados:
        bons = len(arquivos) - len(recusados)
        return _pagina(request, "enviar.html", 422, erro=f"{bons} de {len(arquivos)} enviados. Não aceitos: " + "; ".join(recusados),
                       extensoes=",".join(sorted(EXTENSOES)))
    return _ir("/painel?ok=lote")


@rotas.get("/pulso")
def pulso(request: Request, u: Logado):
    return Response(request.state.pulso, media_type="text/plain")


@rotas.get("/boletos/{doc_id}")
def detalhe(request: Request, u: Logado, doc_id: uuid.UUID):
    cfg = request.app.state.cfg
    with request.app.state.eng.connect() as c:
        i = cp.carregar(c, cfg, str(doc_id))
        if not i:
            raise Mensagem(404, "Boleto não encontrado.")
        trilha = [(r, json.loads(r.detalhes)) for r in c.execute(
            select(auditoria).where(auditoria.c.documento_id == i.id).order_by(auditoria.c.id))]
        nomes = _nomes(c)
        todos = cp.todos(c)
        avisa_chat = google_chat.atual(c, cfg) is not None
        andando = andamento.ver(c, i.doc)
    abertos = cp.ordenar_abertos(todos)
    regras = ap.ensinadas(todos)
    barras = None
    if i.situacao == "APROVADO" and not i.travas:  # da linha protegida pelo selo, não do relatório
        barras = barras_itf((linha_bancaria_para_barras if len(i.linha) == 47 else linha_arrecadacao_para_barras)(i.linha))
    paginas, erro_original, arquivo = 0, None, af.original(cfg, i.id)
    if arquivo:
        try:
            with _pdfium:
                paginas = extracao.contar_paginas(arquivo, cfg)
        except extracao.ErroExtracao as exc:
            erro_original = str(exc)
    aberto = i.situacao in ("AGUARDANDO", "APROVADO") and i.status in cp.PAGAVEIS
    return _pagina(request, "detalhe.html", i=i, veredito=veredito.julgar(i), contagem=_contar(abertos), proximo=cp.proximo(u, abertos, i.id),
                   categoria=ap.categoria(i, regras), categorias=ap.CATEGORIAS, avisa_chat=avisa_chat, andando=andando,
                   habitual=ap.comparar(i, ap.perfil(i, todos), _brl) if ap.quem(i) else [],
                   conferencias=cp.conferencias(i), etapas=cp.etapas(i), barras=barras, trilha=trilha, nomes=nomes,
                   paginas=min(paginas, cfg.max_paginas), tem_arquivo=bool(arquivo), erro_original=erro_original,
                   cadastrar=aberto and i.chave and not i.conta_bloqueada and i.conta_situacao in (None, "RECUSADO"),
                   acoes=[a for a in (*cp.ACOES, "conferir") if not cp.impedimento(u, a, i)],
                   exige={a: cp.exige_justificativa(a, i) for a in cp.ACOES})


def _nomes(c) -> dict[int, str]:
    return dict(c.execute(select(tab_usuarios.c.id, tab_usuarios.c.nome)).all())


@rotas.get("/boletos/{doc_id}/pagina/{n}")
def pagina_original(request: Request, u: Logado, doc_id: uuid.UUID, n: int):
    """Imagem sem máscara: cada visualização fica na auditoria."""
    cfg, arquivo = request.app.state.cfg, af.original(request.app.state.cfg, str(doc_id))
    if not arquivo or not 1 <= n <= cfg.max_paginas:
        raise Mensagem(404, "Página não encontrada.")
    try:
        with _pdfium:
            imagem = extracao.pagina_para_ver(arquivo, cfg, n - 1)
    except extracao.ErroExtracao as exc:
        raise Mensagem(404, str(exc))
    with request.app.state.eng.begin() as c:
        auditar(c, cfg, "ORIGINAL_VISTO", str(doc_id), usuario=u.id, pagina=n)
    buf = BytesIO()  # o navegador recebe só a imagem, nunca o arquivo do remetente
    imagem.save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png")


@rotas.post("/boletos/{doc_id}/conta")
def cadastrar_conta(request: Request, u: Logado, doc_id: uuid.UUID, como: Annotated[str, Form()],
                    nome: Annotated[str, Form()] = "", documento: Annotated[str, Form()] = ""):
    af.propor_conta(request.app.state.eng, request.app.state.cfg, u, str(doc_id), nome, documento, como)
    return _ir(f"/painel/boletos/{doc_id}?ok=cadastrada")


@rotas.post("/boletos/{doc_id}/conferir")
def conferir_banco(request: Request, u: Logado, doc_id: uuid.UUID, valor: Annotated[str, Form()],
                   documento: Annotated[str, Form()] = "", nome: Annotated[str, Form()] = "",
                   justificativa: Annotated[str, Form()] = ""):
    if not cp.conferir_banco(request.app.state.eng, request.app.state.cfg, u, str(doc_id), documento, nome, valor,
                             justificativa):
        raise Mensagem(409, "NÃO PAGUE. O banco mostrou um beneficiário diferente do cadastro. A aprovação foi "
                            "cancelada. Saia da tela de pagamento do banco e avise um aprovador.")
    return _ir(f"/painel/boletos/{doc_id}?ok=conferido")


@rotas.post("/boletos/{doc_id}/categoria")
def ensinar_categoria(request: Request, u: Logado, doc_id: uuid.UUID, categoria: Annotated[str, Form()]):
    with request.app.state.eng.connect() as c:
        if not cp.obter(c, str(doc_id)):
            raise Mensagem(404, "Boleto não encontrado.")
    if not ap.ensinar(request.app.state.eng, request.app.state.cfg, u, str(doc_id), categoria):
        raise Mensagem(422, "Categoria desconhecida.")
    return _ir(f"/painel/boletos/{doc_id}?ok=categoria")


@rotas.get("/boletos/{doc_id}/{acao}")
def voltar_ao_boleto(u: Logado, doc_id: uuid.UUID, acao: str):
    """Recarregar a página depois de uma ação que falhou volta ao boleto, sem repetir a ação."""
    return _ir(f"/painel/boletos/{doc_id}")


@rotas.post("/boletos/{doc_id}/{acao}")
def agir(request: Request, u: Logado, doc_id: uuid.UUID, acao: str, justificativa: Annotated[str, Form()] = "",
         fraude: Annotated[bool, Form()] = False):
    nova = cp.executar(request.app.state.eng, request.app.state.cfg, u, str(doc_id), acao, justificativa, fraude)
    return _ir(f"/painel/boletos/{doc_id}?ok={nova.lower()}")


# ------------------------------------------------------------ assistente e relatórios

@rotas.get("/assistente")
def tela_assistente(request: Request, u: Logado):
    return _pagina(request, "assistente.html", aba="assistente")


@rotas.post("/assistente")
def responder(request: Request, u: Logado, pergunta: Annotated[str, Form()] = "", atalho: Annotated[str, Form()] = "",
              boleto: Annotated[str, Form()] = ""):
    """A mesma resposta como página inteira ou, para o painel lateral, só o trecho."""
    e = request.app.state
    try:
        doc_id = str(uuid.UUID(boleto)) if boleto else None
    except ValueError:
        doc_id = None
    try:
        with e.eng.connect() as c:
            r = ass.perguntar(c, e.cfg, u, pergunta, doc_id, _brl, atalho)
    except ass.Ocupado:
        r = ass.Resposta("O assistente está atendendo outras pessoas. Tente de novo em alguns segundos.")
    feita = ass.ATALHOS[atalho][0] if atalho in ass.ATALHOS else pergunta[:ass.PERGUNTA_MAXIMA]
    if request.headers.get("x-trecho"):
        return templates.TemplateResponse(request, "_resposta.html", {"r": r, "pergunta": feita})
    return _pagina(request, "assistente.html", aba="assistente", r=r, pergunta=feita)


@rotas.get("/relatorios")
def tela_relatorios(request: Request, u: Logado, periodo: str = "90"):
    periodo = periodo if periodo in PERIODOS else "90"
    cfg = request.app.state.cfg
    with request.app.state.eng.connect() as c:
        itens = cp.todos(c)
    hoje = cfg.hoje()
    grafico, topo = relatorios.meses(itens, cfg, ALTURA_GRAFICO)
    return _pagina(request, "relatorios.html", aba="relatorios", periodo=periodo, periodos=PERIODOS,
                   r=relatorios.resumir(itens, _desde(periodo)), grafico=grafico, topo=topo, altura=ALTURA_GRAFICO,
                   esperados=ap.esperados(itens, hoje, hoje + timedelta(days=45)))


@rotas.get("/relatorios.csv")
def exportar(request: Request, u: Logado, periodo: str = "90"):
    cfg = request.app.state.cfg
    periodo = periodo if periodo in PERIODOS else "90"
    with request.app.state.eng.begin() as c:
        texto = relatorios.planilha(cp.todos(c), cfg, _desde(periodo), lambda s: ROTULOS.get(s, s))
        auditar(c, cfg, "EXPORTADO", None, usuario=u.id, periodo=periodo)
    return Response(texto.encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="contas-{cfg.hoje():%Y-%m-%d}.csv"'})


# ------------------------------------------------------------ fornecedores, contas creditadas e segurança

def _desde(periodo: str) -> datetime | None:
    return agora() - timedelta(days=int(periodo)) if periodo.isdecimal() else None


@rotas.get("/fornecedores")
def tela_fornecedores(request: Request, u: Logado, periodo: str = "365", por: str = "fornecedor"):
    periodo = periodo if periodo in PERIODOS else "365"
    with request.app.state.eng.connect() as c:
        por_fornecedor, por_conta = af.volumes(c, _desde(periodo))
        lista = {f.id: f for f in c.execute(select(fornecedores).order_by(fornecedores.c.nome))}
        todas = c.execute(select(destinos)).all()
        bloqueadas = {b.chave: b for b in c.execute(select(bloqueios))}
        rotulos = dict(c.execute(select(af.analises.c.chave, func.max(af.analises.c.rotulo)).group_by(af.analises.c.chave)).all())
        nomes = _nomes(c)
    vazio = af.Volume()
    linhas = []
    if por == "conta":
        situacao = {(d.fornecedor_id, d.chave): d.situacao for d in todas}
        for fid, chave in set(por_conta) | set(situacao):
            linhas.append({"nome": rotulos.get(chave, chave), "detalhe": lista[fid].nome if fid else "Fornecedor não cadastrado",
                           "link": f"/painel/contas/{chave}", "vol": por_conta.get((fid, chave), vazio),
                           "situacao": "BLOQUEADA" if chave in bloqueadas else situacao.get((fid, chave), "NOVA")})
    else:
        for fid, f in lista.items():
            dele = [d for d in todas if d.fornecedor_id == fid]
            n = sum(d.situacao == "CONFIAVEL" for d in dele)
            linhas.append({"nome": f.nome, "detalhe": f.documento_mascarado or "Sem CPF/CNPJ no cadastro",
                           "link": f"/painel/fornecedores/{fid}", "vol": por_fornecedor.get(fid, vazio),
                           "situacao": "PENDENTE" if any(d.situacao == "PENDENTE" for d in dele) else
                           "CONFIAVEL" if n else "RECUSADO", "contas": n})
        if None in por_fornecedor:
            linhas.append({"nome": "Fornecedor não cadastrado", "detalhe": "Aprovados antes do cadastro de contas",
                           "link": "/painel/fornecedores?por=conta&periodo=" + periodo, "vol": por_fornecedor[None],
                           "situacao": "NOVA"})
    linhas.sort(key=lambda x: (-x["vol"].total, x["nome"]))
    return _pagina(request, "fornecedores.html", aba="fornecedores", linhas=linhas, por=por, periodo=periodo,
                   periodos=PERIODOS, maior=max((x["vol"].total for x in linhas), default=0),
                   total=por_fornecedor.values(), nomes=nomes,
                   pendentes=[(d, lista[d.fornecedor_id]) for d in todas if d.situacao == "PENDENTE"])


@rotas.get("/fornecedores/{fid}")
def tela_fornecedor(request: Request, u: Logado, fid: int):
    cfg = request.app.state.cfg
    with request.app.state.eng.connect() as c:
        f = c.execute(select(fornecedores).where(fornecedores.c.id == fid)).first()
        if not f:
            raise Mensagem(404, "Fornecedor não encontrado.")
        por_fornecedor, por_conta = af.volumes(c)
        contas = c.execute(select(destinos).where(destinos.c.fornecedor_id == fid).order_by(destinos.c.id)).all()
        ctx = {"f": f, "vol": por_fornecedor.get(fid, af.Volume()), "contas": contas, "vol_conta": por_conta,
               "bloqueadas": set(c.scalars(select(bloqueios.c.chave))), "itens": cp.do_fornecedor(c, fid, POR_PAGINA),
               "integro": af.selos.fornecedor_integro(c, cfg, fid), "nomes": _nomes(c), "vazio": af.Volume()}
    return _pagina(request, "fornecedor.html", aba="fornecedores", **ctx)


@rotas.post("/destinos/{destino_id}/{acao}")
def decidir_conta(request: Request, u: Logado, destino_id: int, acao: str, boleto: Annotated[str, Form()] = ""):
    volta = _volta_segura(f"/painel/boletos/{boleto}") if boleto else "/painel/fornecedores"
    if acao not in ("confirmar", "recusar"):
        raise Mensagem(404, "Ação não encontrada.")
    fid = af.decidir_conta(request.app.state.eng, request.app.state.cfg, u, destino_id, acao == "confirmar")
    return _ir((volta if boleto else f"/painel/fornecedores/{fid}") + ("?ok=confirmada" if acao == "confirmar" else "?ok=recusada"))


@rotas.get("/contas/{chave}")
def rastro(request: Request, u: Logado, chave: str):
    """Tudo o que se sabe sobre uma conta creditada: serve de dossiê para o banco e a polícia."""
    with request.app.state.eng.connect() as c:
        itens = cp.da_conta(c, chave[:30])
        if not itens:
            raise Mensagem(404, "Conta não encontrada.")
        donos = c.execute(select(fornecedores.c.id, fornecedores.c.nome, destinos).join(
            destinos, destinos.c.fornecedor_id == fornecedores.c.id).where(destinos.c.chave == chave)).all()
        trilha = [(r, json.loads(r.detalhes)) for r in c.execute(
            select(auditoria).where(auditoria.c.documento_id == f"conta:{chave}").order_by(auditoria.c.id))]
        bloqueio = c.execute(select(bloqueios).where(bloqueios.c.chave == chave)).first()
        vol = af.Volume()
        for i in itens:
            if i.situacao in ("APROVADO", "PAGO"):
                vol.somar(i.situacao, i.valor, i.doc.pago_em or i.doc.decidido_em)
        nomes = _nomes(c)
    return _pagina(request, "conta.html", aba="fornecedores", itens=itens, donos=donos, trilha=trilha, vol=vol,
                   bloqueio=bloqueio, rotulo=itens[0].doc.rotulo, chave=chave, nomes=nomes)


@rotas.post("/contas/{chave}/{acao}")
def bloquear(request: Request, u: Logado, chave: str, acao: str, motivo: Annotated[str, Form()]):
    if acao not in ("bloquear", "desbloquear"):
        raise Mensagem(404, "Ação não encontrada.")
    af.bloquear_conta(request.app.state.eng, request.app.state.cfg, u, chave, motivo, acao == "bloquear")
    return _ir(f"/painel/contas/{chave}?ok={'bloqueada' if acao == 'bloquear' else 'desbloqueada'}")


ACESSO = ("LOGIN_FALHOU", "USUARIO_CRIADO", "SENHA_REDEFINIDA", "USUARIO_ATIVADO", "USUARIO_DESATIVADO",
          "ACESSO_ADULTERADO", "CONTA_PROPOSTA", "CONTA_CONFIRMADA",
          "CONTA_RECUSADA", "CONTA_BLOQUEADA", "CONTA_DESBLOQUEADA", "BANCO_DIVERGENTE", "INTEGRACAO_LIGADA", "INTEGRACAO_DESLIGADA")


@rotas.get("/seguranca")
def tela_seguranca(request: Request, u: Logado):
    cfg, _ = request.app.state.cfg, _ronda(request, ja=True)
    with request.app.state.eng.connect() as c:
        alertas = []
        for i in cp.em_aberto(c):
            if i.status in cp.PAGAVEIS:
                altos = [s.texto for s in af.sinais(c, cfg, i) if s.nivel == "ALTO"]
                if altos or i.travas:
                    alertas.append((i, altos or i.travas[:1], bool(altos)))
        eventos = [(r, json.loads(r.detalhes)) for r in c.execute(
            select(auditoria).where(auditoria.c.evento.in_(ACESSO)).order_by(auditoria.c.id.desc()).limit(25))]
        nomes = _nomes(c)
        bloqueadas = c.execute(select(bloqueios).order_by(bloqueios.c.em.desc())).all()
        divididas = c.execute(
            select(destinos.c.chave, func.max(destinos.c.rotulo).label("rotulo"), func.count().label("n"))
            .where(destinos.c.situacao == "CONFIAVEL").group_by(destinos.c.chave).having(func.count() > 1)).all()
    return _pagina(request, "seguranca.html", aba="seguranca", alertas=sorted(alertas, key=lambda x: not x[2]),
                   registros=eventos, nomes=nomes, bloqueadas=bloqueadas, divididas=divididas,
                   cadeia=request.app.state.ronda[1])


# ------------------------------------------------------------ usuários

def _tela_usuarios(request: Request, codigo: int = 200, **ctx):
    with request.app.state.eng.connect() as c:
        lista = c.execute(select(tab_usuarios).order_by(tab_usuarios.c.ativo.desc(), tab_usuarios.c.nome)).all()
    return _pagina(request, "usuarios.html", codigo, aba="usuarios", lista=lista, **ctx)


@rotas.get("/usuarios")
def listar_usuarios(request: Request, u: Admin):
    return _tela_usuarios(request)


@rotas.post("/usuarios")
def criar_usuario(request: Request, u: Admin, email: Annotated[str, Form()], nome: Annotated[str, Form()],
                  perfil: Annotated[str, Form()]):
    senha = secrets.token_urlsafe(12)
    try:
        usuarios.criar(request.app.state.eng, request.app.state.cfg, email, nome, perfil, senha, True, u.id)
    except usuarios.ErroUsuario as exc:
        return _tela_usuarios(request, 422, erro=str(exc))
    return _tela_usuarios(request, provisoria=(email.strip().lower(), senha))


@rotas.post("/usuarios/{uid}/{acao}")
def alterar_usuario(request: Request, u: Admin, uid: int, acao: str):
    e = request.app.state
    try:
        if acao == "redefinir":
            with e.eng.connect() as c:
                email = c.scalar(select(tab_usuarios.c.email).where(tab_usuarios.c.id == uid))
            return _tela_usuarios(request, provisoria=(email, usuarios.redefinir_senha(e.eng, e.cfg, uid, u.id)))
        if acao not in ("ativar", "desativar"):
            raise Mensagem(404, "Ação não encontrada.")
        usuarios.definir_ativo(e.eng, e.cfg, uid, acao == "ativar", u.id)
    except usuarios.ErroUsuario as exc:
        return _tela_usuarios(request, 422, erro=str(exc))
    return _ir("/painel/usuarios?ok=usuario")


# ------------------------------------------------------------ integrações

def _tela_integracoes(request: Request, codigo: int = 200, **ctx):
    with request.app.state.eng.connect() as c:
        conf, ultimos = google_chat.atual(c, request.app.state.cfg), google_chat.ultimos(c)
    return _pagina(request, "integracoes.html", codigo, aba="integracoes", conf=conf, ultimos=ultimos, **ctx)


@rotas.get("/integracoes")
def tela_integracoes(request: Request, u: Admin):
    return _tela_integracoes(request)


@rotas.post("/integracoes/google-chat")
def ligar_chat(request: Request, u: Admin, url: Annotated[str, Form()] = "", painel: Annotated[str, Form()] = ""):
    try:
        google_chat.ligar(request.app.state.eng, request.app.state.cfg, u, url, painel)
    except google_chat.ErroChat as exc:
        return _tela_integracoes(request, 422, erro=f"{exc}. Nada foi alterado.", painel=painel)
    return _ir("/painel/integracoes?ok=chat")


@rotas.post("/integracoes/google-chat/desligar")
def desligar_chat(request: Request, u: Admin):
    google_chat.desligar(request.app.state.eng, request.app.state.cfg, u)
    return _ir("/painel/integracoes?ok=chat-off")


# ------------------------------------------------------------ instalação

def instalar_painel(app: FastAPI) -> None:
    app.include_router(rotas)
    app.mount("/estatico", StaticFiles(directory=AQUI / "estatico"), name="estatico")

    @app.get("/", include_in_schema=False)
    def raiz():
        return _ir("/painel")

    @app.exception_handler(Mensagem)
    def _mensagem(request: Request, exc: Mensagem):
        return _pagina(request, "erro.html", exc.codigo, texto=exc.texto)

    @app.exception_handler(af.Recusado)
    def _recusado(request: Request, exc: af.Recusado):
        return _pagina(request, "erro.html", 409, texto=f"{exc}.")

    @app.middleware("http")
    async def _cabecalhos(request: Request, call_next):
        r = await call_next(request)
        if request.url.path.startswith("/painel"):
            r.headers.update({
                "Cache-Control": "no-store",  # computador compartilhado: nada fica no navegador
                "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; font-src 'self'; connect-src 'self'; "
                                           "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin",
            })
        return r
