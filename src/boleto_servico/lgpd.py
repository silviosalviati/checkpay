"""Mascaramento de CPF/CNPJ em texto livre, estruturas e logs.

Na dúvida, mascara: 11 ou 14 dígitos isolados são tratados como documento mesmo
com DV errado (pode ser erro de OCR/digitação de um documento real).
"""
from __future__ import annotations

import logging
import re
from typing import Any

from boleto_validator.documentos import cnpj_valido, mascarar_documento

_INI, _FIM = r"(?<![0-9A-Za-z])", r"(?![0-9A-Za-z])"
CPF = r"\d{3}[. ]?\d{3}[. ]?\d{3}[- ]?\d{2}"
CNPJ_NUMERICO = r"\d{2}[. ]?\d{3}[. ]?\d{3}[/ ]?\d{4}[- ]?\d{2}"
CNPJ_FORMATADO = r"[0-9A-Z]{2}\.[0-9A-Z]{3}\.[0-9A-Z]{3}/[0-9A-Z]{4}-\d{2}"

RE_DOCUMENTO = re.compile(f"{_INI}(?:{CNPJ_FORMATADO}|{CNPJ_NUMERICO}|{CPF}){_FIM}", re.IGNORECASE)
_RE_CNPJ_ALFA_CRU = re.compile(f"{_INI}[0-9A-Z]{{12}}\\d{{2}}{_FIM}", re.IGNORECASE)
# "_" e letras coladas são comuns em nomes de arquivo: boleto_52998224725.pdf, cpf52998224725
_RE_DIGITOS = re.compile(r"(?<!\d)(?:\d{14}|\d{11})(?!\d)")

# Identificadores internos: hexadecimal pode conter 11 dígitos seguidos e seria corrompido.
_RE_IDS = re.compile(r"(\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b[0-9a-f]{64}\b)")


def mascarar_texto(texto: str) -> str:
    partes = _RE_IDS.split(texto)  # posições ímpares são os identificadores
    return "".join(p if i % 2 else _mascarar_trecho(p) for i, p in enumerate(partes))


def _mascarar_trecho(texto: str) -> str:
    texto = RE_DOCUMENTO.sub(lambda m: mascarar_documento(m[0]), texto)
    # Sem pontuação, letras+dígitos podem ser qualquer código: só mascara se o DV conferir.
    texto = _RE_CNPJ_ALFA_CRU.sub(lambda m: mascarar_documento(m[0]) if cnpj_valido(m[0]) else m[0], texto)
    return _RE_DIGITOS.sub(lambda m: mascarar_documento(m[0]), texto)


def mascarar(valor: Any) -> Any:
    if isinstance(valor, str):
        return mascarar_texto(valor)
    if isinstance(valor, dict):
        return {k: mascarar(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple)):
        return [mascarar(v) for v in valor]
    return valor


class FormatterLGPD(logging.Formatter):
    """Mascara a linha final do log, inclusive argumentos e traceback."""

    def format(self, record: logging.LogRecord) -> str:
        return mascarar_texto(super().format(record))


def configurar_logs() -> None:
    h = logging.StreamHandler()
    h.setFormatter(FormatterLGPD("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[h], force=True)
    # httpx registra a URL completa em INFO, e a URL do webhook pode conter um token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
