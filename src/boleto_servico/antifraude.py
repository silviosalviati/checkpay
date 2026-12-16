"""Antifraude: a conta creditada é conhecida? O boleto foge do padrão? Alguém mexeu?

Nada aqui aprova sozinho. `travas` impede aprovar e pagar; `sinais` informam e, quando
altos, exigem um segundo aprovador.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median
from typing import Any

from sqlalchemy import Connection, Engine, delete, func, insert, or_, select, update

from boleto_validator.destino import identificar_destino
from boleto_validator.documentos import documento_valido, mascarar_documento, normalizar_documento

from . import extracao, selos, usuarios
from .banco import (agora, analises, auditar, bloqueios, contas, destinos, documentos, fornecedores, travar,
                    verificar_auditoria)
from .config import Config
from .lgpd import mascarar_texto

HISTORICO_MINIMO = 3      # pagamentos anteriores para comparar valores
FATOR_VALOR = 3           # vezes a mediana
TEXTO_MINIMO = 10


class Recusado(Exception):
    """Mensagem pode ser exibida."""


@dataclass
class Sinal:
    nivel: str  # ALTO | MEDIO | INFO
    texto: str


def hash_documento(cfg: Config, doc: str) -> str:
    """Com chave: CPF tem poucas combinações, e um hash simples seria revertido por tentativa."""
    return selos.assinar(cfg, "documento", normalizar_documento(doc))


# ------------------------------------------------------------ análise na leitura

def analisar(cfg: Config, barras: str | None, documento: str | None, indicios: extracao.Indicios) -> dict[str, Any] | None:
    """Parte que depende só do arquivo. `documento` em claro não é gravado."""
    if not barras or len(barras) != 44:
        return None
    d = identificar_destino(barras)
    sinais = []
    if indicios.editor:
        sinais.append({"nivel": "ALTO", "texto": f"O PDF passou por um programa de edição ({indicios.editor})"})
    if indicios.regravado:
        sinais.append({"nivel": "MEDIO", "texto": "O PDF foi alterado e salvo de novo depois de criado"})
    for nome in indicios.pix:
        sinais.append({"nivel": "INFO", "texto": f"O documento traz um QR Pix em nome de “{mascarar_texto(nome)[:60]}”. "
                                                 "Não pague pelo QR: só o código de barras é conferido aqui"})
    return {"chave": d.chave, "rotulo": d.rotulo, "identificado": d.identificado,
            "documento_hash": hash_documento(cfg, documento) if documento and documento_valido(documento) else None,
            "sinais": sinais}


def gravar_analise(c: Connection, cfg: Config, doc_id: str, analise: dict[str, Any]) -> list[str]:
    """Liga ao fornecedor conhecido e devolve os alertas, para a notificação. Quem chama grava o selo."""
    fid = None
    if analise["documento_hash"]:
        fid = c.scalar(select(fornecedores.c.id).where(fornecedores.c.documento_hash == analise["documento_hash"]))
    else:  # conta de consumo não imprime o CNPJ de forma legível: vale a conta, se for de um só
        donos = c.scalars(select(destinos.c.fornecedor_id).where(
            destinos.c.chave == analise["chave"], destinos.c.situacao == "CONFIAVEL")).all()
        fid = donos[0] if len(donos) == 1 else None
    c.execute(insert(analises).values(documento_id=doc_id, fornecedor_id=fid, **analise))
    confiavel = fid and c.scalar(select(destinos.c.id).where(
        destinos.c.fornecedor_id == fid, destinos.c.chave == analise["chave"], destinos.c.situacao == "CONFIAVEL"))
    out = [s["texto"] for s in analise["sinais"]]
    if not confiavel:
        out.insert(0, f"Conta creditada ainda não confirmada: {analise['rotulo']}")
    return out


# ------------------------------------------------------------ arquivo original

def original(cfg: Config, doc_id: str) -> Path | None:
    return next((p for pasta in (cfg.processados, cfg.erro) for p in pasta.glob(f"{doc_id}.*")), None)


def arquivo_trocado(cfg: Config, doc_id: str, sha256: str | None) -> bool:
    arq = original(cfg, doc_id)
    if not arq or not sha256:
        return False  # apagado pelo prazo de retenção
    with arq.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() != sha256


# ------------------------------------------------------------ travas e sinais de um boleto

def travas(c: Connection, cfg: Config, i) -> list[str]:
    """Motivos que impedem aprovar e pagar. `i` é um Item de contas_a_pagar."""
    out = []
    if not verificar_auditoria(c, cfg)["integra"]:
        out.append("A trilha de auditoria foi violada: nada pode ser aprovado ou pago até a investigação")
    if not selos.boleto_integro(c, cfg, i.id):
        out.append("Este registro foi alterado fora do sistema. Não pague")
    if arquivo_trocado(cfg, i.id, i.doc.sha256):
        out.append("O arquivo original foi trocado depois da leitura. Não pague")
    if i.chave:
        if not selos.bloqueio_integro(c, cfg, i.chave):
            out.append("O bloqueio desta conta foi alterado fora do sistema. Não pague")
        if i.fornecedor_id and not selos.fornecedor_integro(c, cfg, i.fornecedor_id):
            out.append("O cadastro do fornecedor foi alterado fora do sistema. Não pague")
    return out


def trava_da_conta(i) -> str | None:
    """Trava que aparece já na lista, sem recalcular selos."""
    if not i.chave:
        return "A análise de segurança deste boleto ainda não terminou"
    if i.conta_bloqueada:
        return "Conta bloqueada por suspeita de golpe"
    if not i.fornecedor_id:
        return "Fornecedor ainda não cadastrado: a conta creditada precisa ser confirmada"
    if i.conta_situacao != "CONFIAVEL":
        return {"PENDENTE": "Conta creditada à espera da confirmação de um aprovador",
                "RECUSADO": "Conta creditada recusada por um aprovador"}.get(
                    i.conta_situacao, "Conta creditada nova para este fornecedor: confirme antes de pagar")
    return None


def sinais(c: Connection, cfg: Config, i) -> list[Sinal]:
    if not i.chave:
        return []
    out = [Sinal(**s) for s in i.doc.sinais or []]
    if not i.doc.identificado:
        out.append(Sinal("MEDIO", "Este banco não permite identificar a conta pelo código: a confirmação vale só para este boleto"))
    if i.fornecedor_id and i.conta_situacao != "CONFIAVEL":
        usuais = c.scalars(select(destinos.c.rotulo).where(
            destinos.c.fornecedor_id == i.fornecedor_id, destinos.c.situacao == "CONFIAVEL")).all()
        if usuais:
            out.append(Sinal("ALTO", f"CONTA TROCADA? Este fornecedor recebe em {' ou '.join(usuais[:3])}. "
                                     f"Este boleto paga em {i.doc.rotulo}"))
    outros = c.scalars(select(fornecedores.c.nome).join(destinos, destinos.c.fornecedor_id == fornecedores.c.id).where(
        destinos.c.chave == i.chave, destinos.c.situacao == "CONFIAVEL",
        fornecedores.c.id != (i.fornecedor_id or 0))).all()
    if outros:
        out.append(Sinal("ALTO", f"Esta conta já recebe de outro fornecedor: {', '.join(outros[:3])}"))

    out += _sinais_da_leitura(c, i)

    mesmo = [analises.c.fornecedor_id == i.fornecedor_id] if i.fornecedor_id else []
    if i.doc.documento_hash:
        mesmo.append(analises.c.documento_hash == i.doc.documento_hash)
    if mesmo:
        valores = []
        for r in c.execute(select(documentos.c.id, documentos.c.linha_digitavel, documentos.c.relatorio, contas.c.situacao)
                           .join(analises, analises.c.documento_id == documentos.c.id)
                           .outerjoin(contas, contas.c.documento_id == documentos.c.id)
                           .where(or_(*mesmo), documentos.c.id != i.id)):
            v, venc = valor_e_vencimento(r.relatorio)
            if r.situacao in ("APROVADO", "PAGO") and v:
                valores.append(v)
            if (r.situacao != "REJEITADO" and r.linha_digitavel != i.linha and v and v == i.valor and venc
                    and venc == (i.vencimento.isoformat() if i.vencimento else None)):
                out.append(Sinal("ALTO", "Já existe outro boleto deste fornecedor com o mesmo valor e vencimento, mas com código diferente"))
        if i.valor and len(valores) >= HISTORICO_MINIMO and i.valor > FATOR_VALOR * median(valores):
            out.append(Sinal("ALTO", f"Valor muito acima do habitual deste fornecedor (mediana de {len(valores)} boletos: "
                                     f"R$ {median(valores):.2f})".replace(".", ",")))
    ordem = {"ALTO": 0, "MEDIO": 1, "INFO": 2}
    unicos = {s.texto: s for s in out}
    return sorted(unicos.values(), key=lambda s: ordem[s.nivel])


def _sinais_da_leitura(c: Connection, i) -> list[Sinal]:
    """O que a IA local leu no documento. Só acrescenta alerta: nunca retira."""
    out = []
    if i.doc.ia_pressao:
        out.append(Sinal("MEDIO", f"O documento tenta mudar a forma de pagar: “{i.doc.ia_pressao}”. "
                                  "Confirme por um telefone que você já tinha"))
    if i.doc.ia_beneficiario and i.doc.documento_hash and not i.fornecedor_id:
        impresso = (i.relatorio.get("impresso") or {}).get("documento_beneficiario") or ""
        for f in c.execute(select(fornecedores).where(fornecedores.c.documento_hash.is_not(None))):
            filial = impresso[:10] == (f.documento_mascarado or "")[:10] and len(impresso) == 18
            if not filial and nomes_iguais(f.nome, i.doc.ia_beneficiario):
                out.append(Sinal("ALTO", f"O nome impresso é o do fornecedor “{f.nome}”, mas o CPF/CNPJ é outro. "
                                         "Golpistas imitam o nome de quem você já paga"))
    return out


_FORMAS = {"sa", "me", "epp", "mei", "ltda", "eireli", "cia", "companhia", "de", "da", "do", "das", "dos", "e"}


def nomes_iguais(a: str, b: str) -> bool:
    """Ignora acento, forma jurídica e pequenas trocas de letra."""
    def nucleo(t: str) -> list[str]:
        return [p for p in sem_acento(t.replace("S.A", "SA").replace("S/A", "SA")).split() if p not in _FORMAS and len(p) > 1]
    x, y = nucleo(a), nucleo(b)
    if not x or not y:
        return False
    if len(min(x, y, key=len)) > 1 and (set(x) <= set(y) or set(y) <= set(x)):
        return True
    return SequenceMatcher(None, " ".join(x), " ".join(y)).ratio() >= 0.88


def valor_e_vencimento(rel: dict[str, Any] | None) -> tuple[Decimal | None, str | None]:
    """Em parte das contas de consumo o código não traz o valor a pagar: vale o impresso."""
    rel = rel or {}
    dec, imp = rel.get("dados_decodificados") or {}, rel.get("impresso") or {}
    bruto = imp.get("valor") if dec.get("valor_efetivo") is False else dec.get("valor")
    try:
        valor = Decimal(bruto) if bruto is not None else None
    except InvalidOperation:
        valor = None
    return valor, dec.get("vencimento") or imp.get("vencimento")


def motivos_dupla(cfg: Config, i) -> list[str]:
    """Por que este boleto precisa de dois aprovadores."""
    out = []
    if i.valor is None or i.valor == 0:
        out.append("o valor não foi identificado")
    elif i.valor >= cfg.dupla_aprovacao_acima:
        out.append("o valor é alto")
    if any(s.nivel == "ALTO" for s in i.sinais):
        out.append("há alerta de fraude")
    if i.conta_decidida_em and usuarios._utc(i.conta_decidida_em) > agora() - timedelta(hours=cfg.carencia_horas):
        out.append(f"a conta foi confirmada há menos de {cfg.carencia_horas} horas")
    return out


# ------------------------------------------------------------ cadastro de fornecedores e contas

def _texto(v: str, limite: int) -> str:
    return mascarar_texto(" ".join(v.split()))[:limite]


def _exigir_fornecedor_integro(c: Connection, cfg: Config, fid: int) -> None:
    if not selos.fornecedor_integro(c, cfg, fid):
        raise Recusado("O cadastro deste fornecedor foi alterado fora do sistema e está travado")


def _selar_fornecedor(c: Connection, cfg: Config, evento: str, fid: int, u, **detalhes) -> None:
    auditar(c, cfg, evento, f"fornecedor:{fid}", usuario=u.id, selo=selos.selo_fornecedor(c, cfg, fid), **detalhes)


def propor_conta(eng: Engine, cfg: Config, u, doc_id: str, nome: str, documento: str, como: str) -> None:
    """O lançador cadastra com dados do contrato, não do boleto. Outra pessoa confirma."""
    nome, como, documento = " ".join(nome.split()), _texto(como, 500), documento.strip()
    if u.perfil != "LANCADOR":
        raise Recusado("Só um lançador pode cadastrar a conta")
    if len(como) < TEXTO_MINIMO:
        raise Recusado("Conte como a conta foi confirmada com o fornecedor")
    if documento and not documento_valido(documento):
        raise Recusado("CPF/CNPJ inválido. Confira a digitação")
    with eng.begin() as c:
        travar(c)
        a = c.execute(select(analises, documentos.c.linha_digitavel).join(
            documentos, documentos.c.id == analises.c.documento_id).where(analises.c.documento_id == doc_id)).first()
        if not a or not selos.boleto_integro(c, cfg, doc_id):
            raise Recusado("Este boleto não pode ser usado para cadastrar uma conta")
        if c.scalar(select(bloqueios.c.chave).where(bloqueios.c.chave == a.chave)):
            raise Recusado("Esta conta está bloqueada por suspeita de golpe")
        resumo = hash_documento(cfg, documento) if documento else None
        if not resumo and not a.chave.startswith("8"):
            raise Recusado("Informe o CPF/CNPJ que está no contrato ou no pedido")
        if resumo and a.documento_hash and resumo != a.documento_hash:
            raise Recusado("O CPF/CNPJ informado é diferente do impresso no boleto. Não pague e fale com o fornecedor")
        f = None
        if resumo:
            f = c.execute(select(fornecedores).where(fornecedores.c.documento_hash == resumo)).first()
        if not f and a.fornecedor_id:
            f = c.execute(select(fornecedores).where(fornecedores.c.id == a.fornecedor_id)).first()
        if not f and not resumo:
            f = c.execute(select(fornecedores).where(func.lower(fornecedores.c.nome) == nome.lower())).first()
        if f:
            fid = f.id
            _exigir_fornecedor_integro(c, cfg, fid)
        else:
            if not 2 <= len(nome) <= 100:
                raise Recusado("Informe o nome do fornecedor")
            fid = c.execute(insert(fornecedores).values(
                nome=mascarar_texto(nome), documento_hash=resumo, documento_mascarado=mascarar_documento(documento) or None,
                criado_por=u.id, criado_em=agora())).inserted_primary_key[0]
        d = c.execute(select(destinos).where(destinos.c.fornecedor_id == fid, destinos.c.chave == a.chave)).first()
        novo = {"situacao": "PENDENTE", "como_confirmou": como, "proposto_por": u.id, "proposto_em": agora(),
                "decidido_por": None, "decidido_em": None}
        if not d:
            c.execute(insert(destinos).values(fornecedor_id=fid, chave=a.chave, rotulo=a.rotulo, **novo))
        elif d.situacao == "RECUSADO":
            c.execute(update(destinos).where(destinos.c.id == d.id).values(**novo))
        if not d or d.situacao == "RECUSADO":
            _selar_fornecedor(c, cfg, "CONTA_PROPOSTA", fid, u, conta=a.rotulo, como=como, boleto=doc_id)
        _ligar_boletos(c, cfg, u, fid, a)


def _ligar_boletos(c: Connection, cfg: Config, u, fid: int, a) -> None:
    """Liga este e os demais boletos do mesmo beneficiário (ou, sem CNPJ, da mesma conta)."""
    iguais = (analises.c.documento_hash == a.documento_hash if a.documento_hash
              else (analises.c.documento_hash.is_(None)) & (analises.c.chave == a.chave))
    for doc_id in c.scalars(select(analises.c.documento_id).where(analises.c.fornecedor_id.is_(None), iguais)).all():
        if selos.boleto_integro(c, cfg, doc_id):
            c.execute(update(analises).where(analises.c.documento_id == doc_id).values(fornecedor_id=fid))
            auditar(c, cfg, "FORNECEDOR_LIGADO", doc_id, usuario=u.id, fornecedor=fid, selo=selos.selo_boleto(c, cfg, doc_id))


def _exigir_aprovador(u) -> None:
    if u.perfil != "APROVADOR":
        raise Recusado("Só um aprovador pode fazer isso")


def decidir_conta(eng: Engine, cfg: Config, u, destino_id: int, confirmar: bool) -> int:
    with eng.begin() as c:
        travar(c)
        _exigir_aprovador(u)
        d = c.execute(select(destinos).where(destinos.c.id == destino_id)).first()
        if not d:
            raise Recusado("Conta não encontrada")
        _exigir_fornecedor_integro(c, cfg, d.fornecedor_id)
        if d.proposto_por == u.id:
            raise Recusado("Quem cadastrou a conta não pode confirmá-la")
        if d.situacao != "PENDENTE" and not (d.situacao == "CONFIAVEL" and not confirmar):
            raise Recusado("Esta conta já teve uma decisão")
        c.execute(update(destinos).where(destinos.c.id == d.id).values(
            situacao="CONFIAVEL" if confirmar else "RECUSADO", decidido_por=u.id, decidido_em=agora()))
        _selar_fornecedor(c, cfg, "CONTA_CONFIRMADA" if confirmar else "CONTA_RECUSADA", d.fornecedor_id, u, conta=d.rotulo)
        return d.fornecedor_id


def bloquear_conta(eng: Engine, cfg: Config, u, chave: str, motivo: str, bloquear: bool) -> None:
    """Vale para qualquer fornecedor. O CNPJ não é bloqueado: golpista imprime o CNPJ da vítima."""
    motivo = _texto(motivo, 500)
    with eng.begin() as c:
        travar(c)
        _exigir_aprovador(u)
        if len(motivo) < TEXTO_MINIMO:
            raise Recusado("Explique o motivo")
        rotulo = c.scalar(select(analises.c.rotulo).where(analises.c.chave == chave).limit(1))
        if not rotulo:
            raise Recusado("Conta não encontrada")
        if not selos.bloqueio_integro(c, cfg, chave):
            raise Recusado("O bloqueio desta conta foi alterado fora do sistema")
        existe = selos.estado_bloqueio(c, chave) is not None
        if existe == bloquear:
            raise Recusado("Esta conta já está bloqueada" if existe else "Esta conta não está bloqueada")
        if bloquear:
            c.execute(insert(bloqueios).values(chave=chave, rotulo=rotulo, motivo=motivo, por=u.id, em=agora()))
        else:
            c.execute(delete(bloqueios).where(bloqueios.c.chave == chave))
        auditar(c, cfg, "CONTA_BLOQUEADA" if bloquear else "CONTA_DESBLOQUEADA", f"conta:{chave}", usuario=u.id,
                conta=rotulo, motivo=motivo, selo=selos.selo_bloqueio(c, cfg, chave))


# ------------------------------------------------------------ o que o banco mostrou

def banco_confere(cfg: Config, i, documento: str, nome: str) -> bool:
    """Compara o beneficiário exibido pelo banco com o cadastro. False = divergência certa."""
    if not i.doc.fornecedor_documento:  # concessionária cadastrada sem CNPJ
        def palavras(t: str) -> set[str]:
            return {p for p in sem_acento(t).split() if len(p) > 2} - _GENERICAS
        if not palavras(nome) & palavras(i.doc.fornecedor_nome):
            raise Recusado(f"O nome informado não lembra “{i.doc.fornecedor_nome}”. Não pague e confirme com o fornecedor")
        return True
    if "*" in documento:  # parte dos bancos esconde dígitos
        visto = [x for x in documento.upper() if x.isalnum() or x == "*"]
        salvo = [x for x in i.doc.fornecedor_documento if x.isalnum() or x == "*"]
        pares = [(a, b) for a, b in zip(visto, salvo) if "*" not in (a, b)] if len(visto) == len(salvo) else []
        if len(pares) < 5:
            raise Recusado("Há poucos números visíveis para comparar. Procure no banco o CPF/CNPJ completo")
        if any(a != b for a, b in pares):
            raise Recusado("Os números visíveis não batem com o cadastro. Confira a digitação; se estiver certa, não pague")
        return True
    if not documento_valido(documento):
        raise Recusado("Esse CPF/CNPJ não existe. Confira a digitação")
    return hash_documento(cfg, documento) == i.doc.fornecedor_hash


_GENERICAS = {"ltda", "eireli", "cia", "companhia", "empresa", "brasil", "servicos", "comercio", "banco", "dos", "das",
              "sao", "paulo", "rio", "nacional", "grupo", "pagamentos", "participacoes"}


def sem_acento(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower())


# ------------------------------------------------------------ volumes e rastro

@dataclass
class Volume:
    aprovados: int = 0
    aprovado: Decimal = Decimal(0)
    pagos: int = 0
    pago: Decimal = Decimal(0)
    ultimo: datetime | None = None

    @property
    def total(self) -> Decimal:
        return self.aprovado + self.pago

    def somar(self, situacao: str, valor: Decimal | None, quando: datetime | None) -> None:
        if situacao == "PAGO":
            self.pagos, self.pago = self.pagos + 1, self.pago + (valor or 0)
        else:
            self.aprovados, self.aprovado = self.aprovados + 1, self.aprovado + (valor or 0)
        if quando and (not self.ultimo or quando > self.ultimo):
            self.ultimo = quando


def volumes(c: Connection, desde: datetime | None = None) -> tuple[dict[int | None, Volume], dict[tuple, Volume]]:
    """Aprovado (a pagar) e pago, por fornecedor e por (fornecedor, conta creditada)."""
    q = (select(analises.c.fornecedor_id, analises.c.chave, documentos.c.relatorio, contas.c.situacao, contas.c.decidido_em,
                contas.c.pago_em)
         .join(documentos, documentos.c.id == analises.c.documento_id)
         .join(contas, contas.c.documento_id == documentos.c.id).where(contas.c.situacao.in_(("APROVADO", "PAGO"))))
    if desde:
        q = q.where(func.coalesce(contas.c.pago_em, contas.c.decidido_em) >= desde)
    por_fornecedor: dict[int | None, Volume] = {}
    por_conta: dict[tuple, Volume] = {}
    for r in c.execute(q):
        valor = valor_e_vencimento(r.relatorio)[0]
        for grupo, k in ((por_fornecedor, r.fornecedor_id), (por_conta, (r.fornecedor_id, r.chave))):
            grupo.setdefault(k, Volume()).somar(r.situacao, valor, r.pago_em or r.decidido_em)
    return por_fornecedor, por_conta


def pendentes(c: Connection) -> int:
    return c.scalar(select(func.count()).select_from(destinos).where(destinos.c.situacao == "PENDENTE")) or 0
