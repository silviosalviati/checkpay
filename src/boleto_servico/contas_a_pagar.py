"""Fluxo de decisão: AGUARDANDO -> APROVADO -> PAGO, ou REJEITADO.

As regras ficam só em `impedimento`: a tela usa para mostrar os botões e a
gravação usa de novo, dentro da transação.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, Engine, func, insert, or_, select, update

from . import antifraude as af
from . import google_chat
from .antifraude import Recusado, Sinal
from .banco import (agora, analises, aprovacoes, auditar, auditoria, bloqueios, conferencias_banco, contar, contas,
                    correcoes, destinos, documentos, fornecedores, leituras_ia, travar, usuarios)
from .config import Config
from .lgpd import mascarar_texto
from .selos import selo_boleto

PAGAVEIS = ("VALIDO", "REVISAR")
PROBLEMA = ("INVALIDO", "NAO_LIDO", "ERRO")
ACOES = {"aprovar": "APROVADO", "rejeitar": "REJEITADO", "pagar": "PAGO"}
JUSTIFICATIVA_MINIMA = 5
BANCO_DIVERGENTE = "O banco mostrou um beneficiário diferente do cadastro"
SEGMENTOS = {"1": "Prefeitura", "2": "Saneamento", "3": "Energia ou gás", "4": "Telecomunicações",
             "5": "Órgão governamental", "6": "Carnê ou convênio", "7": "Multa de trânsito", "9": "Uso do banco"}


@dataclass
class Item:
    """Documento + decisão, pronto para a tela."""
    id: str
    arquivo: str
    status: str
    situacao: str
    emissor: str
    valor: Decimal | None
    vencimento: date | None
    duplicado_de: str | None
    linha: str | None
    relatorio: dict[str, Any]
    doc: Any
    chave: str | None = None            # conta creditada
    fornecedor_id: int | None = None
    conta_situacao: str | None = None   # PENDENTE CONFIAVEL RECUSADO
    conta_decidida_em: datetime | None = None
    conta_bloqueada: bool = False
    aprovadores: list[int] = field(default_factory=list)
    banco_conferido: bool = False
    travas: list[str] = field(default_factory=list)
    adulteracoes: list[str] = field(default_factory=list)  # só em `carregar`
    sinais: list[Sinal] = field(default_factory=list)  # só em `carregar`
    dupla: list[str] = field(default_factory=list)     # motivos para dois aprovadores; só em `carregar`

    @property
    def emblema(self) -> tuple[str, str]:
        """(tipo, código): banco e número COMPE, ou segmento da conta de consumo."""
        dec = self.relatorio.get("dados_decodificados") or {}
        if dec.get("banco"):
            return "banco", dec["banco"]
        return ("segmento", dec["segmento"]) if dec.get("segmento") else ("nenhum", "")

    def dias(self, hoje: date) -> int | None:
        return (self.vencimento - hoje).days if self.vencimento else None


_COLUNAS = (
    *documentos.c, *(c for c in contas.c if c.name != "documento_id"),
    *(c for c in analises.c if c.name != "documento_id"),
    fornecedores.c.nome.label("fornecedor_nome"), fornecedores.c.documento_hash.label("fornecedor_hash"),
    fornecedores.c.documento_mascarado.label("fornecedor_documento"),
    destinos.c.id.label("destino_id"), destinos.c.situacao.label("conta_situacao"),
    destinos.c.decidido_em.label("conta_decidida_em"), destinos.c.como_confirmou, destinos.c.proposto_por,
    bloqueios.c.motivo.label("bloqueio_motivo"), conferencias_banco.c.em.label("banco_em"),
    leituras_ia.c.situacao.label("ia_situacao"), leituras_ia.c.beneficiario.label("ia_beneficiario"),
    leituras_ia.c.descricao.label("ia_descricao"), leituras_ia.c.pressao.label("ia_pressao"),
    leituras_ia.c.categoria.label("ia_categoria"),
    correcoes.c.categoria.label("correcao"), correcoes.c.em.label("correcao_em"),
)


def _consulta():
    return select(*_COLUNAS).select_from(
        documentos.outerjoin(contas, contas.c.documento_id == documentos.c.id)
        .outerjoin(analises, analises.c.documento_id == documentos.c.id)
        .outerjoin(fornecedores, fornecedores.c.id == analises.c.fornecedor_id)
        .outerjoin(destinos, (destinos.c.fornecedor_id == analises.c.fornecedor_id) & (destinos.c.chave == analises.c.chave))
        .outerjoin(bloqueios, bloqueios.c.chave == analises.c.chave)
        .outerjoin(conferencias_banco, conferencias_banco.c.documento_id == documentos.c.id)
        .outerjoin(leituras_ia, leituras_ia.c.documento_id == documentos.c.id)
        .outerjoin(correcoes, correcoes.c.documento_id == documentos.c.id))


def _item(r, aprovadores: dict[str, list[int]] | None = None) -> Item:
    rel = r.relatorio or {}
    dec = rel.get("dados_decodificados") or {}
    valor, venc = af.valor_e_vencimento(rel)
    emissor = (r.fornecedor_nome or r.ia_beneficiario or dec.get("nome_banco") or (f"Banco {dec['banco']}" if dec.get("banco") else None)
               or SEGMENTOS.get(dec.get("segmento", "")) or "Não identificado")
    i = Item(r.id, r.nome_arquivo, r.status, r.situacao or "AGUARDANDO", emissor, valor,
             date.fromisoformat(venc) if venc else None,
             rel.get("duplicado_de"), r.linha_digitavel, rel, r, r.chave, r.fornecedor_id, r.conta_situacao,
             r.conta_decidida_em, r.bloqueio_motivo is not None, (aprovadores or {}).get(r.id, []), r.banco_em is not None)
    if trava := af.trava_da_conta(i):
        i.travas.append(trava)
    return i


def _itens(c: Connection, q) -> list[Item]:
    linhas = c.execute(q).all()
    quem: dict[str, list[int]] = {}
    for a in c.execute(select(aprovacoes).where(aprovacoes.c.documento_id.in_([r.id for r in linhas]))):
        quem.setdefault(a.documento_id, []).append(a.usuario_id)
    return [_item(r, quem) for r in linhas]


def obter(c: Connection, doc_id: str) -> Item | None:
    """Sem as verificações de integridade: para decidir ou pagar, use `carregar`."""
    return next(iter(_itens(c, _consulta().where(documentos.c.id == doc_id))), None)


def carregar(c: Connection, cfg: Config, doc_id: str) -> Item | None:
    travar(c)  # selo e tabela lidos no mesmo instante: uma gravação no meio pareceria adulteração
    i = obter(c, doc_id)
    if i:
        i.adulteracoes = af.travas(c, cfg, i)
        i.travas = i.adulteracoes + i.travas
        i.sinais = af.sinais(c, cfg, i)
        i.dupla = af.motivos_dupla(cfg, i)
    return i


def da_conta(c: Connection, chave: str) -> list[Item]:
    return _itens(c, _consulta().where(analises.c.chave == chave).order_by(documentos.c.criado_em.desc()))


def do_fornecedor(c: Connection, fid: int, limite: int) -> list[Item]:
    return _itens(c, _consulta().where(analises.c.fornecedor_id == fid).order_by(documentos.c.criado_em.desc()).limit(limite))


def todos(c: Connection) -> list[Item]:
    return _itens(c, _consulta().order_by(documentos.c.criado_em))


def em_aberto(c: Connection) -> list[Item]:
    """Nem pagos nem rejeitados, do vencimento mais próximo ao mais distante."""
    q = _consulta().where(or_(contas.c.situacao.is_(None), contas.c.situacao.in_(("AGUARDANDO", "APROVADO"))))
    return ordenar_abertos(_itens(c, q.order_by(documentos.c.criado_em)))


def ordenar_abertos(itens: list[Item]) -> list[Item]:
    return sorted((i for i in itens if i.situacao in ("AGUARDANDO", "APROVADO")), key=lambda i: i.vencimento or date.max)


def historico(c: Connection, limite: int, deslocamento: int, busca: str = "") -> tuple[list[Item], int]:
    q = _consulta().where(contas.c.situacao.in_(("PAGO", "REJEITADO")))
    if busca:
        q = q.where(documentos.c.nome_arquivo.icontains(busca, autoescape=True))
    ordem = func.coalesce(contas.c.pago_em, contas.c.decidido_em).desc()
    return _itens(c, q.order_by(ordem).limit(limite).offset(deslocamento)), contar(c, q)


ABAS = {
    "geral": lambda i: i.status in PAGAVEIS,
    "decidir": lambda i: i.situacao == "AGUARDANDO" and i.status in PAGAVEIS,
    "pagar": lambda i: i.situacao == "APROVADO",
    "problema": lambda i: i.situacao == "AGUARDANDO" and i.status in PROBLEMA,
    "processando": lambda i: i.status in ("PENDENTE", "PROCESSANDO"),
}
DIAS_AGENDA = 14


def _total(itens) -> tuple[int, Decimal]:
    itens = list(itens)
    return len(itens), sum((i.valor or Decimal(0) for i in itens), Decimal(0))


def somar(itens) -> Decimal:
    """Sem contar repetidos."""
    return _total(i for i in itens if not i.duplicado_de)[1]


def devidos(abertos: list[Item]) -> list[Item]:
    """Repetidos ficam de fora: seria contar a mesma dívida duas vezes."""
    return [i for i in abertos if i.status in PAGAVEIS and not i.duplicado_de]


def resumir(abertos: list[Item], hoje: date) -> dict[str, tuple[int, Decimal]]:
    """Quantidade e valor."""
    com_data = [(i, i.dias(hoje)) for i in devidos(abertos) if i.vencimento]
    return {
        "periodo": _total(i for i, d in com_data if d < DIAS_AGENDA),
        "falta_aprovar": _total(i for i, d in com_data if d < DIAS_AGENDA and i.situacao == "AGUARDANDO"),
        "vencidos": _total(i for i, d in com_data if d < 0),
        "hoje": _total(i for i, d in com_data if d == 0),
        "bloqueados": _total(i for i in abertos if ABAS["problema"](i)),
    }


@dataclass
class Dia:
    data: date | None  # None = vencidos
    aprovado: Decimal
    falta: Decimal
    quantidade: int
    altura_aprovado: int = 0
    altura_falta: int = 0

    @property
    def total(self) -> Decimal:
        return self.aprovado + self.falta


def _escala(maior: Decimal) -> Decimal:
    """Topo do eixo: o próximo valor redondo (1, 2, 4, 5 ou 10 × potência de dez)."""
    base = Decimal(10) ** (maior.adjusted())
    return next(base * n for n in (1, 2, 4, 5, 10) if base * n >= maior)


def agenda(abertos: list[Item], hoje: date, altura: int) -> tuple[list[Dia], Decimal]:
    """Colunas do gráfico (vencidos e próximos dias), com alturas em pixels, e o topo do eixo."""
    grupos: dict[date | None, list[Item]] = {None: []}
    grupos |= {hoje + timedelta(days=n): [] for n in range(DIAS_AGENDA)}
    for i in devidos(abertos):
        if i.vencimento:
            chave = None if i.vencimento < hoje else i.vencimento
            if chave in grupos:
                grupos[chave].append(i)
    dias = [Dia(d, _total(i for i in itens if i.situacao == "APROVADO")[1],
                _total(i for i in itens if i.situacao != "APROVADO")[1], len(itens)) for d, itens in grupos.items()]
    maior = max(d.total for d in dias)
    if not maior:
        return dias, Decimal(0)
    topo = _escala(maior)
    for d in dias:  # mínimo visível para valores pequenos ao lado de um muito grande
        d.altura_aprovado = max(4, int(d.aprovado / topo * altura)) if d.aprovado else 0
        d.altura_falta = max(4, int(d.falta / topo * altura)) if d.falta else 0
    return dias, topo


def agrupar(itens: list[Item], hoje: date) -> list[tuple[str, list[Item], Decimal]]:
    """Seções da lista por prazo, com subtotal (sem contar repetidos)."""
    def secao(i: Item) -> str:
        d = i.dias(hoje)
        if d is None:
            return "Sem vencimento"
        return ("Vencidos" if d < 0 else "Vencem hoje" if d == 0 else "Vencem amanhã" if d == 1
                else "Próximos 7 dias" if d <= 7 else "Mais adiante")
    grupos: dict[str, list[Item]] = {}
    for i in itens:  # já em ordem de vencimento
        grupos.setdefault(secao(i), []).append(i)
    return [(nome, lista, _total(i for i in lista if not i.duplicado_de)[1]) for nome, lista in grupos.items()]


def pagos_desde(c: Connection, inicio: datetime) -> tuple[int, Decimal]:
    q = _consulta().where(contas.c.situacao == "PAGO", contas.c.pago_em >= inicio)
    return _total(_itens(c, q))


def atividade(c: Connection, limite: int) -> list[dict[str, Any]]:
    """Últimos fatos da equipe, a partir da auditoria."""
    q = (select(auditoria.c.evento, auditoria.c.momento, auditoria.c.detalhes, documentos.c.id, documentos.c.nome_arquivo)
         .join(documentos, documentos.c.id == auditoria.c.documento_id)
         .where(auditoria.c.evento.in_(("CONCLUIDO", "APROVADO", "REJEITADO", "PAGO", "BANCO_DIVERGENTE")))
         .order_by(auditoria.c.id.desc()).limit(limite))
    nomes = dict(c.execute(select(usuarios.c.id, usuarios.c.nome)).all())
    out = []
    for r in c.execute(q):
        d = json.loads(r.detalhes)
        out.append({"evento": r.evento, "momento": r.momento, "doc": r.id, "arquivo": r.nome_arquivo,
                    "quem": nomes.get(d.get("usuario")), "status": d.get("status"),
                    "valor": Decimal(d["valor"]) if d.get("valor") else None})
    return out


def etapas(i: Item) -> list[tuple[str, str]]:
    """Linha de progresso: (rótulo, feito | atual | falha | futuro)."""
    lendo = i.status in ("PENDENTE", "PROCESSANDO")
    problema = i.status in PROBLEMA
    conf = ("Lendo", "atual") if lendo else ("Bloqueado", "falha") if problema else ("Conferido", "feito")
    if i.situacao == "REJEITADO":
        return [("Recebido", "feito"), conf, ("Rejeitado", "falha"), ("Pago", "futuro")]
    aprovado = i.situacao in ("APROVADO", "PAGO")
    return [("Recebido", "feito"), conf,
            ("Aprovado", "feito") if aprovado else ("Aprovação", "futuro" if lendo or problema else "atual"),
            ("Pago", "feito") if i.situacao == "PAGO" else ("Pagamento", "atual" if aprovado else "futuro")]


def conferencias(i: Item) -> list[tuple[bool, str]]:
    """O que foi checado e bateu (True) e o que não pôde ser checado (False).

    O que não bateu já aparece como divergência e não se repete aqui.
    """
    dec, imp = i.relatorio.get("dados_decodificados") or {}, i.relatorio.get("impresso") or {}
    if not dec:
        return []
    divergentes = [d["campo"] for d in i.relatorio.get("divergencias") or []
                   if d["severidade"] != "BAIXA"]  # vencido e valor em aberto são só informativos
    out: list[tuple[bool, str]] = []
    if not any(".dv" in c for c in divergentes):
        out.append((True, "Dígitos verificadores corretos"))
    if "codigo_barras" not in divergentes and "barras_lidas" in i.relatorio:
        out.append((True, "Código de barras impresso igual à linha digitável") if i.relatorio["barras_lidas"]
                   else (False, "A imagem do código de barras não pôde ser lida"))
    if "valor" not in divergentes:
        if imp.get("valor") and dec.get("valor_efetivo") is not False and Decimal(dec.get("valor") or 0):
            out.append((True, "Valor do código igual ao impresso"))
        else:
            out.append((False, "Valor do código não comparado com o impresso"))
    if "vencimento" not in divergentes:
        if dec.get("vencimento") and imp.get("vencimento"):
            out.append((True, "Vencimento do código igual ao impresso"))
        elif not dec.get("vencimento"):
            out.append((False, "O código não traz vencimento: confirme no documento"))
        else:
            out.append((False, "Vencimento impresso não encontrado"))
    if not any(c.startswith("documento_beneficiario") for c in divergentes):
        out.append((True, "CPF/CNPJ do beneficiário com dígitos corretos") if imp.get("documento_beneficiario")
                   else (False, "CPF/CNPJ do beneficiário não encontrado"))
    if not i.relatorio.get("referencia_conferida"):
        out.append((False, "Sem dados esperados para comparar"))
    elif not divergentes:
        out.append((True, "Confere com os dados informados no envio"))
    return out


def filtrar(itens: list[Item], busca: str) -> list[Item]:
    termo = busca.casefold()
    return [i for i in itens if termo in " ".join((
        i.emissor, i.arquivo, i.doc.rotulo or "", i.doc.ia_descricao or "", (i.relatorio.get("impresso") or {}).get("documento_beneficiario") or "",
        f"{i.valor:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") if i.valor is not None else "",
        str(i.valor or ""))).casefold()]


def proximo(usuario, abertos: list[Item], atual: str) -> Item | None:
    """Próximo boleto que depende desta pessoa."""
    acoes = {"APROVADOR": ("aprovar",), "LANCADOR": ("conferir", "pagar")}.get(usuario.perfil, ())
    return next((i for i in abertos if i.id != atual and any(not impedimento(usuario, a, i) for a in acoes)), None)


def impedimento(usuario, acao: str, i: Item) -> str | None:
    """Motivo para recusar a ação, ou None se for permitida."""
    if acao in ("aprovar", "conferir", "pagar") and i.travas:
        return i.travas[0]
    if acao in ("aprovar", "rejeitar"):
        if usuario.perfil != "APROVADOR":
            return "Só um aprovador pode decidir"
        if i.doc.enviado_por == usuario.id:
            return "Quem enviou o boleto não pode decidir sobre ele"
        if acao == "aprovar":
            if i.status not in PAGAVEIS:
                return "Boleto com problema crítico não pode ser aprovado"
            if usuario.id in i.aprovadores:
                return "Você já aprovou. Falta outro aprovador"
            return None if i.situacao == "AGUARDANDO" else "Este boleto já teve uma decisão"
        if i.status not in PAGAVEIS + PROBLEMA:
            return "O boleto ainda está sendo processado"
        return None if i.situacao in ("AGUARDANDO", "APROVADO") else "Este boleto já foi encerrado"
    if acao in ("conferir", "pagar"):
        if usuario.perfil != "LANCADOR":
            return "Só um lançador pode registrar o pagamento"
        if i.doc.decidido_por == usuario.id or usuario.id in i.aprovadores:
            return "Quem aprovou não pode registrar o pagamento"
        if i.situacao != "APROVADO":
            return "Só boleto aprovado pode ser marcado como pago"
        if acao == "conferir":
            return "O beneficiário já foi conferido no banco" if i.banco_conferido else None
        return None if i.banco_conferido else "Antes, confira no banco quem vai receber o dinheiro"
    return "Ação desconhecida"


def exige_justificativa(acao: str, i: Item) -> bool:
    return acao == "rejeitar" or (
        acao == "aprovar" and (i.status == "REVISAR" or any(s.nivel == "ALTO" for s in i.sinais)))


def _gravar_conta(c: Connection, i: Item, **valores) -> None:
    if i.doc.situacao is None:
        c.execute(insert(contas).values(documento_id=i.id, **valores))
    else:
        c.execute(update(contas).where(contas.c.documento_id == i.id).values(**valores))


def executar(eng: Engine, cfg: Config, usuario, doc_id: str, acao: str, justificativa: str = "",
             fraude: bool = False) -> str:
    """Devolve a situação nova, ou PARCIAL quando ainda falta o segundo aprovador."""
    if acao not in ACOES:
        raise Recusado("Ação desconhecida")
    justificativa = mascarar_texto(" ".join(justificativa.split()))[:500]
    with eng.begin() as c:
        travar(c)  # duas pessoas decidindo ao mesmo tempo: a segunda vê a decisão da primeira
        i = carregar(c, cfg, doc_id)
        if not i:
            raise Recusado("Boleto não encontrado")
        if motivo := impedimento(usuario, acao, i):
            raise Recusado(motivo)
        if exige_justificativa(acao, i) and len(justificativa) < JUSTIFICATIVA_MINIMA:
            raise Recusado("Escreva uma justificativa")
        nova = ACOES[acao]
        if acao == "aprovar":
            c.execute(insert(aprovacoes).values(documento_id=doc_id, usuario_id=usuario.id, em=agora()))
            if i.dupla and not i.aprovadores:
                auditar(c, cfg, "PRIMEIRA_APROVACAO", doc_id, usuario=usuario.id, justificativa=justificativa or None,
                        motivos=i.dupla, selo=selo_boleto(c, cfg, doc_id))
                return "PARCIAL"
        if acao == "pagar":
            _gravar_conta(c, i, situacao=nova, pago_por=usuario.id, pago_em=agora())
        else:
            _gravar_conta(c, i, situacao=nova, decidido_por=usuario.id, decidido_em=agora(),
                          justificativa=justificativa or None)
        auditar(c, cfg, nova, doc_id, usuario=usuario.id, de=i.situacao, justificativa=justificativa or None,
                valor=str(i.valor) if i.valor is not None else None, selo=selo_boleto(c, cfg, doc_id),
                **({"suspeita_de_fraude": True} if fraude and acao == "rejeitar" else {}))
        if fraude and acao == "rejeitar":
            google_chat.avisar(c, cfg, i, "PESSOA", [justificativa, *(s.texto for s in i.sinais if s.nivel == "ALTO")], usuario.nome)
        return nova


def conferir_banco(eng: Engine, cfg: Config, usuario, doc_id: str, documento: str, nome: str, valor: str,
                   justificativa: str = "") -> bool:
    """O lançador digita o que o banco mostrou ANTES de confirmar o pagamento.

    É a única checagem contra o registro oficial do boleto. Divergência de beneficiário
    cancela a aprovação na hora; False avisa a tela.
    """
    justificativa = mascarar_texto(" ".join(justificativa.split()))[:500]
    with eng.begin() as c:
        travar(c)
        i = carregar(c, cfg, doc_id)
        if not i:
            raise Recusado("Boleto não encontrado")
        if motivo := impedimento(usuario, "conferir", i):
            raise Recusado(motivo)
        visto = ler_valor(valor)
        if visto is None:
            raise Recusado("Digite o valor que o banco mostrou")
        if not af.banco_confere(cfg, i, documento.strip(), nome):
            motivo = BANCO_DIVERGENTE
            _gravar_conta(c, i, situacao="REJEITADO", decidido_por=usuario.id, decidido_em=agora(), justificativa=motivo)
            auditar(c, cfg, "BANCO_DIVERGENTE", doc_id, usuario=usuario.id, justificativa=motivo,
                    selo=selo_boleto(c, cfg, doc_id))
            google_chat.avisar(c, cfg, i, "BANCO", [motivo])
            return False
        if visto != i.valor and len(justificativa) < JUSTIFICATIVA_MINIMA:
            raise Recusado("O valor no banco é diferente do boleto aprovado. Se for juros, multa ou desconto, explique no campo de diferença")
        c.execute(insert(conferencias_banco).values(documento_id=doc_id, por=usuario.id, em=agora()))
        auditar(c, cfg, "BANCO_CONFERIDO", doc_id, usuario=usuario.id, valor_no_banco=str(visto),
                justificativa=justificativa or None, selo=selo_boleto(c, cfg, doc_id))
        return True


def ler_valor(texto: str) -> Decimal | None:
    texto = texto.strip().removeprefix("R$").strip()
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        v = Decimal(texto)
    except ArithmeticError:
        return None
    return v if v.is_finite() and v > 0 else None
