"""Cálculo determinístico de dígitos verificadores (FEBRABAN).

Nenhuma regra aqui depende de LLM: tudo é aritmética pura e reprodutível.
"""
from __future__ import annotations


def _validar_digitos(numero: str) -> None:
    if not numero or not numero.isdigit():
        raise ValueError(f"Esperado apenas dígitos, recebido: {numero!r}")


def modulo10(numero: str) -> int:
    """Módulo 10: pesos 2,1,2,1... da direita p/ esquerda; produtos >9 somam os dígitos.

    Usado nos DVs dos campos 1-3 da linha digitável bancária e em arrecadação
    com identificador de valor 6 ou 7.
    """
    _validar_digitos(numero)
    soma = 0
    peso = 2
    for d in reversed(numero):
        p = int(d) * peso
        soma += p // 10 + p % 10
        peso = 1 if peso == 2 else 2
    return (10 - soma % 10) % 10


def _soma_mod11(numero: str, peso_max: int = 9) -> int:
    soma = 0
    peso = 2
    for d in reversed(numero):
        soma += int(d) * peso
        peso = 2 if peso == peso_max else peso + 1
    return soma


def modulo11_bancario(numero: str) -> int:
    """DV geral do código de barras de cobrança bancária (posição 5).

    DV = 11 - (soma % 11); se o resultado for 0, 10 ou 11, o DV é 1.
    """
    _validar_digitos(numero)
    dv = 11 - (_soma_mod11(numero) % 11)
    return 1 if dv in (0, 10, 11) else dv


def modulo11_arrecadacao(numero: str) -> int:
    """Módulo 11 para arrecadação/convênios (identificador de valor 8 ou 9).

    DV = 11 - (soma % 11); se resto for 0 ou 1, o DV é 0.
    """
    _validar_digitos(numero)
    resto = _soma_mod11(numero) % 11
    return 0 if resto in (0, 1) else 11 - resto
