"""Validação de CPF e CNPJ (numérico e alfanumérico).

CNPJ alfanumérico (IN RFB 2.229/2024, vigente desde jul/2026): as 12 primeiras
posições podem ter letras A-Z; o valor de cada caractere é ord(c) - 48
(dígitos 0-9 continuam 0-9, 'A' = 17 ... 'Z' = 42). Os 2 DVs seguem numéricos
e calculados por módulo 11 com os mesmos pesos do CNPJ tradicional.
"""
from __future__ import annotations

import re

_PESOS_CNPJ_1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
_PESOS_CNPJ_2 = [6] + _PESOS_CNPJ_1


def normalizar_documento(doc: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", doc or "").upper()


def _dv_mod11(valores: list[int], pesos: list[int]) -> int:
    resto = sum(v * p for v, p in zip(valores, pesos)) % 11
    return 0 if resto < 2 else 11 - resto


def cpf_valido(cpf: str) -> bool:
    c = normalizar_documento(cpf)
    if len(c) != 11 or not c.isdigit() or c == c[0] * 11:
        return False
    nums = [int(x) for x in c]
    dv1 = _dv_mod11(nums[:9], list(range(10, 1, -1)))
    dv2 = _dv_mod11(nums[:10], list(range(11, 1, -1)))
    return nums[9] == dv1 and nums[10] == dv2


def cnpj_valido(cnpj: str) -> bool:
    c = normalizar_documento(cnpj)
    if len(c) != 14 or not re.fullmatch(r"[0-9A-Z]{12}[0-9]{2}", c):
        return False
    if c == c[0] * 14:
        return False
    valores = [ord(ch) - 48 for ch in c[:12]]
    dv1 = _dv_mod11(valores, _PESOS_CNPJ_1)
    dv2 = _dv_mod11(valores + [dv1], _PESOS_CNPJ_2)
    return c[12:] == f"{dv1}{dv2}"


def tipo_documento(doc: str) -> str | None:
    c = normalizar_documento(doc)
    if len(c) == 11:
        return "CPF"
    if len(c) == 14:
        return "CNPJ"
    return None


def documento_valido(doc: str) -> bool:
    t = tipo_documento(doc)
    if t == "CPF":
        return cpf_valido(doc)
    if t == "CNPJ":
        return cnpj_valido(doc)
    return False


def mascarar_documento(doc: str | None) -> str | None:
    """Mascara PII para relatórios/logs (LGPD): mantém só o trecho central."""
    if not doc:
        return doc
    c = normalizar_documento(doc)
    if len(c) == 11:
        return f"***.{c[3:6]}.{c[6:9]}-**"
    if len(c) == 14:
        # CNPJ é de PJ (não é dado pessoal em regra), mas mascaramos a filial/DV
        return f"{c[:2]}.{c[2:5]}.{c[5:8]}/****-**"
    return "***"
