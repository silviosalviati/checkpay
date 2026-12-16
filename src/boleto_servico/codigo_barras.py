"""Desenho do código de barras (Intercalado 2 de 5, padrão FEBRABAN)."""
from __future__ import annotations

# 1 = barra/espaço largo; ordem dos dígitos 0-9
_PADROES = ("00110", "10001", "01001", "11000", "00101", "10100", "01100", "00011", "10010", "01010")
LARGO = 3
MARGEM = 10  # zona de silêncio, em módulos


def barras_itf(digitos: str) -> tuple[list[tuple[int, int]], int]:
    """Devolve ([(posição, largura)] das barras pretas, largura total), em módulos."""
    if len(digitos) % 2 or not digitos.isdecimal():
        raise ValueError("O código precisa de uma quantidade par de dígitos")
    larguras = [1, 1, 1, 1]  # início
    for a, b in zip(digitos[::2], digitos[1::2]):
        for barra, espaco in zip(_PADROES[int(a)], _PADROES[int(b)]):
            larguras += [LARGO if barra == "1" else 1, LARGO if espaco == "1" else 1]
    larguras += [LARGO, 1, 1]  # fim
    barras, x = [], MARGEM
    for i, largura in enumerate(larguras):
        if i % 2 == 0:
            barras.append((x, largura))
        x += largura
    return barras, x + MARGEM
