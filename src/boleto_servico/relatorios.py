"""Números para decidir: gasto por mês e por categoria, golpes barrados e exportação."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from statistics import median

from . import aprendizado as ap
from . import contas_a_pagar as cp
from .config import Config

MESES = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")


@dataclass
class Mes:
    rotulo: str
    pago: Decimal = Decimal(0)
    aberto: Decimal = Decimal(0)
    previsto: Decimal = Decimal(0)
    alturas: tuple[int, int, int] = (0, 0, 0)

    @property
    def total(self) -> Decimal:
        return self.pago + self.aberto + self.previsto


def _mes(hoje: date, n: int) -> tuple[int, int]:
    total = hoje.year * 12 + hoje.month - 1 + n
    return total // 12, total % 12 + 1


def meses(itens: list[cp.Item], cfg: Config, altura: int, atras: int = 5, adiante: int = 2) -> tuple[list[Mes], Decimal]:
    """Por mês de vencimento: pago, em aberto e o que ainda deve chegar."""
    hoje = cfg.hoje()
    grade = {_mes(hoje, n): Mes(f"{MESES[_mes(hoje, n)[1] - 1]}/{_mes(hoje, n)[0] % 100:02}") for n in range(-atras, adiante + 1)}
    for i in itens:
        m = grade.get((i.vencimento.year, i.vencimento.month)) if i.vencimento else None
        if not m or not i.valor or i.duplicado_de or i.status not in cp.PAGAVEIS or i.situacao == "REJEITADO":
            continue
        if i.situacao == "PAGO":
            m.pago += i.valor
        else:
            m.aberto += i.valor
    ultimo = _mes(hoje, adiante + 1)
    for e in ap.esperados(itens, hoje, date(*ultimo, 1) - timedelta(days=1)):
        if m := grade.get((e.data.year, e.data.month)):
            m.previsto += e.valor
    lista = list(grade.values())
    maior = max(m.total for m in lista)
    if not maior:
        return lista, Decimal(0)
    topo = cp._escala(maior)
    for m in lista:
        m.alturas = tuple(max(4, int(v / topo * altura)) if v else 0 for v in (m.pago, m.aberto, m.previsto))
    return lista, topo


@dataclass
class Resumo:
    pago: Decimal
    pagos: int
    barrado: Decimal
    barrados: int
    horas_decisao: float | None
    categorias: list[tuple[str, Decimal]]


def _no_periodo(itens: list[cp.Item], desde) -> list[cp.Item]:
    from .usuarios import _utc
    return [i for i in itens if not desde or _utc(i.doc.pago_em or i.doc.decidido_em or i.doc.criado_em) >= desde]


def resumir(itens: list[cp.Item], desde) -> Resumo:
    """`desde` filtra pela data do pagamento, da decisão ou, sem elas, do recebimento."""
    no = _no_periodo(itens, desde)
    pagos = [i for i in no if i.situacao == "PAGO"]
    # Barrado: o sistema reprovou o código, o banco mostrou outro nome ou a conta foi bloqueada por golpe.
    barrados = [i for i in no if i.situacao != "PAGO" and (
        i.status == "INVALIDO" or i.doc.justificativa == cp.BANCO_DIVERGENTE or i.conta_bloqueada)]
    horas = [(i.doc.decidido_em - i.doc.criado_em).total_seconds() / 3600 for i in no
             if i.doc.decidido_em and i.situacao in ("APROVADO", "PAGO")]
    gasto = [i for i in no if i.situacao in ("APROVADO", "PAGO")]
    return Resumo(cp._total(pagos)[1], len(pagos), cp._total(barrados)[1], len(barrados), median(horas) if horas else None,
                  ap.por_categoria(gasto, ap.ensinadas(itens)))


def _celula(v) -> str:
    """Texto que começa com = + - @ vira fórmula no Excel: nome de arquivo vem de fora."""
    v = " ".join(str(v if v is not None else "").split())
    return f"'{v}" if v[:1] in ("=", "+", "-", "@") else v


def planilha(itens: list[cp.Item], cfg: Config, desde, rotulo) -> str:
    """CSV para o Excel em português: ponto e vírgula, vírgula decimal e BOM."""
    regras, f = ap.ensinadas(itens), StringIO()
    w = csv.writer(f, delimiter=";", lineterminator="\r\n")
    w.writerow(["Fornecedor", "CPF/CNPJ", "Descrição", "Categoria", "Valor", "Vencimento", "Situação", "Conferência", "Conta creditada",
                "Recebido em", "Decidido em", "Pago em", "Arquivo"])
    for i in _no_periodo(itens, desde):
        dias = [f"{cfg.dia(q):%d/%m/%Y}" if q else "" for q in (i.doc.criado_em, i.doc.decidido_em, i.doc.pago_em)]
        w.writerow([_celula(v) for v in (
            i.emissor, (i.relatorio.get("impresso") or {}).get("documento_beneficiario"), i.doc.ia_descricao, ap.categoria(i, regras)[0],
            f"{i.valor:.2f}".replace(".", ",") if i.valor is not None else "", f"{i.vencimento:%d/%m/%Y}" if i.vencimento else "",
            rotulo(i.situacao), rotulo(i.status), i.doc.rotulo, *dias, i.arquivo)])
    return "﻿" + f.getvalue()
