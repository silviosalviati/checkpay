"""Parsing e conversão entre linha digitável (47/48) e código de barras (44).

Layout cobrança bancária (código de barras, 44 posições, índices 0-based):
  [0:3] banco | [3] moeda (9=Real) | [4] DV geral (mód. 11) |
  [5:9] fator de vencimento | [9:19] valor (centavos) | [19:44] campo livre

Linha digitável bancária (47):
  campo1 = banco+moeda+livre[0:5] + DV10   (10)
  campo2 = livre[5:15] + DV10              (11)
  campo3 = livre[15:25] + DV10             (11)
  campo4 = DV geral                        (1)
  campo5 = fator + valor                   (14)

Arrecadação/convênios (código de barras 44, começa com '8'):
  [0] '8' | [1] segmento | [2] identificador de valor | [3] DV geral |
  [4:15] valor | [15:19] empresa/órgão (segmento 6: [15:23] = raiz do CNPJ) | resto livre
  Identificador 6/7 -> módulo 10; 8/9 -> módulo 11.
Linha digitável de arrecadação (48): 4 blocos de 11 dígitos + 1 DV cada.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from .modulos import modulo10, modulo11_arrecadacao, modulo11_bancario


class TipoBoleto(str, Enum):
    BANCARIO = "BANCARIO"
    ARRECADACAO = "ARRECADACAO"


@dataclass(frozen=True)
class ErroDV:
    campo: str
    informado: str
    calculado: str


def so_digitos(texto: str) -> str:
    return re.sub(r"\D", "", texto or "")


# ---------------- cobrança bancária ----------------

def barras_bancario_para_linha(b: str) -> str:
    livre = b[19:44]
    c1 = b[0:4] + livre[0:5]
    c2 = livre[5:15]
    c3 = livre[15:25]
    return (
        c1 + str(modulo10(c1))
        + c2 + str(modulo10(c2))
        + c3 + str(modulo10(c3))
        + b[4]
        + b[5:19]
    )


def linha_bancaria_para_barras(l: str) -> str:
    return l[0:4] + l[32] + l[33:47] + l[4:9] + l[10:20] + l[21:31]


def dv_campos_linha_bancaria(l: str) -> list[ErroDV]:
    erros = []
    for nome, ini, fim in (("campo1", 0, 9), ("campo2", 10, 20), ("campo3", 21, 31)):
        calc = str(modulo10(l[ini:fim]))
        if l[fim] != calc:
            erros.append(ErroDV(f"linha_digitavel.{nome}.dv", l[fim], calc))
    return erros


def dv_geral_bancario(b: str) -> int:
    return modulo11_bancario(b[0:4] + b[5:44])


# ---------------- arrecadação ----------------

def _funcao_dv_arrecadacao(identificador: str):
    if identificador in ("6", "7"):
        return modulo10
    if identificador in ("8", "9"):
        return modulo11_arrecadacao
    raise ValueError(f"Identificador de valor inválido: {identificador!r} (esperado 6, 7, 8 ou 9)")


def barras_arrecadacao_para_linha(b: str) -> str:
    f = _funcao_dv_arrecadacao(b[2])
    blocos = [b[i:i + 11] for i in range(0, 44, 11)]
    return "".join(bl + str(f(bl)) for bl in blocos)


def linha_arrecadacao_para_barras(l: str) -> str:
    return "".join(l[i:i + 11] for i in range(0, 48, 12))


def dv_blocos_linha_arrecadacao(l: str) -> list[ErroDV]:
    f = _funcao_dv_arrecadacao(l[2])
    erros = []
    for n, i in enumerate(range(0, 48, 12), start=1):
        bloco, dv = l[i:i + 11], l[i + 11]
        calc = str(f(bloco))
        if dv != calc:
            erros.append(ErroDV(f"linha_digitavel.bloco{n}.dv", dv, calc))
    return erros


def dv_geral_arrecadacao(b: str) -> int:
    return _funcao_dv_arrecadacao(b[2])(b[0:3] + b[4:44])


# ---------------- helpers de construção (testes / geração de massa) ----------------

def montar_barras_bancario(banco: str, fator: int, valor_centavos: int, campo_livre: str, moeda: str = "9") -> str:
    """Monta código de barras bancário com DV geral correto. Útil para testes."""
    if len(banco) != 3 or len(campo_livre) != 25:
        raise ValueError("banco deve ter 3 dígitos e campo livre 25")
    sem_dv = f"{banco}{moeda}{fator:04d}{valor_centavos:010d}{campo_livre}"
    dv = modulo11_bancario(sem_dv)
    return sem_dv[:4] + str(dv) + sem_dv[4:]


def montar_barras_arrecadacao(segmento: str, identificador: str, valor_centavos: int, resto: str) -> str:
    """Monta código de barras de arrecadação (resto = 29 dígitos após o valor)."""
    if len(resto) != 29:
        raise ValueError("resto deve ter 29 dígitos")
    sem_dv = f"8{segmento}{identificador}{valor_centavos:011d}{resto}"
    dv = _funcao_dv_arrecadacao(identificador)(sem_dv)
    return sem_dv[:3] + str(dv) + sem_dv[3:]
