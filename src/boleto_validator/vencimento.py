"""Fator de vencimento (posições 6-9 do código de barras bancário).

Ciclo 1: fator 1000 = 03/07/2000 (base histórica 07/10/1997).
Ciclo 2: em 22/02/2025 o fator atingiu 9999 e reiniciou; fator 1000 = 22/02/2025.

Como o mesmo fator mapeia para duas datas (~24,6 anos de distância), a data é
desambiguada por uma janela relativa à data de referência (hoje, por padrão).
SUPOSIÇÃO: janela de -3000/+5500 dias, que contém exatamente um candidato.
Ajustar se houver regra interna diferente.
"""
from __future__ import annotations

from datetime import date, timedelta

BASE_CICLO_1 = date(1997, 10, 7)        # fator 0 teórico do ciclo 1
INICIO_CICLO_2 = date(2025, 2, 22)      # fator 1000 do ciclo 2
JANELA_PASSADO_DIAS = 3000
JANELA_FUTURO_DIAS = 5500


def candidatos(fator: int) -> list[date]:
    if not 1000 <= fator <= 9999:
        raise ValueError(f"Fator de vencimento fora do intervalo 1000-9999: {fator}")
    c1 = BASE_CICLO_1 + timedelta(days=fator)
    c2 = INICIO_CICLO_2 + timedelta(days=fator - 1000)
    return [c1, c2]


def fator_para_data(fator: int, referencia: date | None = None) -> date | None:
    """Converte fator em data. Retorna None para fator 0000 (sem vencimento)."""
    if fator == 0:
        return None
    referencia = referencia or date.today()
    ini = referencia - timedelta(days=JANELA_PASSADO_DIAS)
    fim = referencia + timedelta(days=JANELA_FUTURO_DIAS)
    validos = [d for d in candidatos(fator) if ini <= d <= fim]
    if not validos:
        raise ValueError(f"Fator {fator} não cai na janela de datas aceitas")
    return validos[0]


def data_para_fator(venc: date) -> int:
    if venc >= INICIO_CICLO_2:
        fator = 1000 + (venc - INICIO_CICLO_2).days
    else:
        fator = (venc - BASE_CICLO_1).days
    if not 1000 <= fator <= 9999:
        raise ValueError(f"Data {venc} não representável por fator de vencimento")
    return fator
