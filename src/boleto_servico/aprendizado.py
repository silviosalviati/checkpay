"""O que o sistema aprende com o uso.

São contas sobre o histórico e correções da equipe, não treino de modelo: dá para ver
de onde veio cada conclusão, e um boleto falso não "ensina" nada, porque só entram os
que uma pessoa aprovou.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy import Connection, Engine, delete, insert, select

from .banco import agora, analises, auditar, correcoes
from .config import Config

CATEGORIAS = ("Energia", "Água e saneamento", "Internet e telefone", "Aluguel e condomínio", "Impostos e taxas", "Seguros",
              "Software e tecnologia", "Serviços profissionais", "Material e insumos", "Transporte e logística", "Saúde",
              "Educação", "Cartão e financiamento", "Outros")
MINIMO = 3               # boletos para falar em "habitual"
FOLGA_VALOR = Decimal("0.35")
FOLGA_DIAS = 5
SUMIU_DIAS = 45          # depois disso, a conta mensal é dada como encerrada

Quem = tuple[str, str]


def quem(i) -> Quem | None:
    """Quem cobra: o fornecedor cadastrado, o CNPJ impresso ou a conta creditada."""
    if i.fornecedor_id:
        return "fornecedor", str(i.fornecedor_id)
    if i.doc.documento_hash:
        return "documento", i.doc.documento_hash
    return ("conta", i.chave) if i.chave and i.doc.identificado else None


# ------------------------------------------------------------ categorias

def ensinar(eng: Engine, cfg: Config, u, doc_id: str, categoria: str) -> bool:
    """Vale para este boleto e para os próximos de quem cobra."""
    if categoria not in CATEGORIAS:
        return False
    with eng.begin() as c:
        c.execute(delete(correcoes).where(correcoes.c.documento_id == doc_id))
        c.execute(insert(correcoes).values(documento_id=doc_id, categoria=categoria, por=u.id, em=agora()))
        auditar(c, cfg, "CATEGORIA_ENSINADA", doc_id, usuario=u.id, categoria=categoria)
    return True


def ensinadas(itens) -> dict[Quem, str]:
    """A correção mais recente da equipe, por quem cobra."""
    com = [(i.doc.correcao_em, quem(i), i.doc.correcao) for i in itens if i.doc.correcao and quem(i)]
    return {q: cat for _, q, cat in sorted(com, key=lambda x: str(x[0]))}


def categoria(i, regras: dict[Quem, str]) -> tuple[str | None, str]:
    """(categoria, de onde veio: equipe | aprendida | ia)."""
    if i.doc.correcao:
        return i.doc.correcao, "equipe"
    if (q := quem(i)) in regras:
        return regras[q], "aprendida"
    return i.doc.ia_categoria, "ia"


def por_categoria(itens, regras: dict[Quem, str]) -> list[tuple[str, Decimal]]:
    soma: dict[str, Decimal] = {}
    for i in itens:
        if i.valor and not i.duplicado_de:
            nome = categoria(i, regras)[0] or "Sem categoria"
            soma[nome] = soma.get(nome, Decimal(0)) + i.valor
    return sorted(soma.items(), key=lambda x: -x[1])


# ------------------------------------------------------------ perfil de quem cobra

@dataclass
class Perfil:
    quantidade: int
    mediana: Decimal
    menor: Decimal
    maior: Decimal
    dia: int | None     # dia do mês em que costuma vencer
    contas: set[str]


def perfil(i, itens) -> Perfil | None:
    """Só com boletos aprovados por uma pessoa, e sem contar o próprio."""
    q = quem(i)
    base = [x for x in itens if q and quem(x) == q and x.id != i.id and x.valor and x.situacao in ("APROVADO", "PAGO")]
    if not base:
        return None
    valores, dias = [x.valor for x in base], [x.vencimento.day for x in base if x.vencimento]
    dia = int(median(dias)) if len(dias) >= MINIMO else None
    if dia and any(_distancia(d, dia) > FOLGA_DIAS for d in dias):
        dia = None  # não há dia habitual
    return Perfil(len(base), median(valores), min(valores), max(valores), dia, {x.chave for x in base})


def _distancia(a: int, b: int) -> int:
    d = abs(a - b)
    return min(d, 30 - d if d < 30 else d)


def comparar(i, p: Perfil | None, brl) -> list[tuple[bool, str]]:
    """Este boleto contra o histórico: (dentro do habitual?, texto)."""
    if not p:
        return [(False, "Primeiro boleto deste emissor: ainda não há histórico para comparar")]
    n = f"{p.quantidade} boleto{'s' if p.quantidade > 1 else ''} anterior{'es' if p.quantidade > 1 else ''}"
    out = []
    if i.valor:
        perto = p.menor * (1 - FOLGA_VALOR) <= i.valor <= p.maior * (1 + FOLGA_VALOR)
        faixa = brl(p.menor) if p.menor == p.maior else f"{brl(p.menor)} a {brl(p.maior)}"
        out.append((perto, f"Valor {'dentro' if perto else 'fora'} do habitual ({faixa} em {n})"))
    if p.dia and i.vencimento:
        perto = _distancia(i.vencimento.day, p.dia) <= FOLGA_DIAS
        out.append((perto, f"{'Vence perto do' if perto else 'Costuma vencer no'} dia {p.dia}{', como sempre' if perto else ''}"))
    mesma = i.chave in p.contas
    out.append((mesma, "Mesma conta creditada dos boletos anteriores" if mesma else "Conta creditada diferente das anteriores"))
    return out


# ------------------------------------------------------------ contas que se repetem

@dataclass
class Esperado:
    nome: str
    data: date
    valor: Decimal
    ultimo: str          # id do último boleto
    categoria: str | None = None


def _mes_seguinte(d: date, dia: int) -> date:
    ano, mes = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(ano, mes, min(dia, calendar.monthrange(ano, mes)[1]))


def esperados(itens, hoje: date, ate: date) -> list[Esperado]:
    """Contas mensais que ainda não chegaram. Data passada = já devia ter chegado."""
    grupos: dict[Quem, dict[date, object]] = {}
    for i in itens:
        if i.vencimento and i.valor and i.status in ("VALIDO", "REVISAR") and i.situacao != "REJEITADO" and (q := quem(i)):
            grupos.setdefault(q, {})[i.vencimento] = i
    regras, out = ensinadas(itens), []
    for por_data in grupos.values():
        datas = sorted(por_data)
        if len(datas) < MINIMO:
            continue
        vaos = [(b - a).days for a, b in zip(datas, datas[1:])][-3:]
        if any(not 24 <= v <= 37 for v in vaos):
            continue
        dia, ult = max(d.day for d in datas[-3:]), por_data[datas[-1]]
        prox, valor = _mes_seguinte(datas[-1], dia), median(por_data[d].valor for d in datas[-3:])
        if prox < hoje - timedelta(days=SUMIU_DIAS):
            continue
        while prox <= ate:
            out.append(Esperado(ult.emissor, prox, valor, ult.id, categoria(ult, regras)[0]))
            prox = _mes_seguinte(prox, dia)
    return sorted(out, key=lambda e: (e.data, e.nome))


def exemplos(c: Connection, limite: int = 6) -> list[tuple[str, str]]:
    """Últimas correções, para a IA imitar ao ler boletos de emissores novos."""
    from .banco import leituras_ia
    return [tuple(r) for r in c.execute(
        select(leituras_ia.c.descricao, correcoes.c.categoria).join(correcoes, correcoes.c.documento_id == leituras_ia.c.documento_id)
        .join(analises, analises.c.documento_id == correcoes.c.documento_id)
        .where(leituras_ia.c.descricao != "").order_by(correcoes.c.em.desc()).limit(limite))]
