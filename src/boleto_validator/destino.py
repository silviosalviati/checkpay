"""Conta creditada: para onde vai o dinheiro, segundo o código de barras.

Cada banco grava agência, conta ou código do beneficiário numa posição própria do
campo livre (25 dígitos). Layout não confirmado NÃO é adivinhado: a chave passa a
ser única por boleto, e cada um precisa de confirmação humana.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .bancos import nome_banco

_ITAU_SEM_AGENCIA = ("107", "122", "142", "143", "196", "198")


@dataclass(frozen=True)
class Destino:
    chave: str          # estável entre boletos da mesma conta
    rotulo: str         # para a tela
    identificado: bool


def _conta(banco: str, v: str) -> tuple[str, str] | None:
    """(identificador, descrição) a partir do campo livre."""
    if banco == "237" and v[24] == "0":
        return f"{v[:4]}-{v[17:24]}", f"agência {v[:4]}, conta {v[17:24]}"
    if banco == "341" and v[:3] in _ITAU_SEM_AGENCIA:
        return f"cli-{v[18:23]}", f"cliente {v[18:23]}"
    if banco == "341" and v[22:] == "000":
        return f"{v[12:16]}-{v[16:21]}", f"agência {v[12:16]}, conta {v[16:21]}-{v[21]}"
    if banco == "033" and v[0] == "9":
        return v[1:8], f"beneficiário {v[1:8]}"
    if banco == "104":
        return v[:7], f"beneficiário {v[:7]}"
    if banco == "756":
        return f"{v[1:5]}-{v[7:14]}", f"cooperativa {v[1:5]}, cliente {v[7:14]}"
    if banco == "748":
        return f"{v[11:15]}-{v[15:17]}-{v[17:22]}", f"cooperativa {v[11:15]}, beneficiário {v[17:22]}"
    if banco == "001":
        n = v[6:13] if v.startswith("000000") else v[:6]
        return f"conv-{n}", f"convênio {n}"
    if banco == "422" and v[0] == "7":
        return f"{v[1:6]}-{v[6:15]}", f"agência {v[1:6]}, conta {v[6:15]}"
    if banco == "077" and v[:4] == "0001":
        return f"op-{v[7:14]}", f"operação {v[7:14]}"
    return None


def identificar_destino(barras: str) -> Destino:
    """`barras`: código de 44 dígitos já validado."""
    if barras[0] == "8":  # concessionárias e órgãos: código de empresa dado pela FEBRABAN
        segmento = barras[1]
        empresa = barras[15:23] if segmento == "6" else barras[15:19]
        return Destino(f"8{segmento}-{empresa}", f"Convênio {empresa} (segmento {segmento})", True)
    banco, livre = barras[:3], barras[19:44]
    nome = nome_banco(banco) or f"Banco {banco}"
    if conta := _conta(banco, livre):
        return Destino(f"{banco}-{conta[0]}", f"{nome}, {conta[1]}", True)
    return Destino(f"{banco}-x{hashlib.sha256(livre.encode()).hexdigest()[:12]}",
                   f"{nome}, conta não identificável pelo código", False)
