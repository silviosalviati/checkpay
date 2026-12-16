"""Modelos de entrada e saída do validador."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any


class Severidade(str, Enum):
    CRITICA = "CRITICA"   # boleto inválido/adulterado: bloquear pagamento
    ALTA = "ALTA"         # forte indício de problema: revisão manual obrigatória
    MEDIA = "MEDIA"       # divergência cadastral/operacional: revisar
    BAIXA = "BAIXA"       # informativo (ex.: vencido, valor em aberto)


class Status(str, Enum):
    VALIDO = "VALIDO"
    REVISAR = "REVISAR"
    INVALIDO = "INVALIDO"


@dataclass
class DadosBoleto:
    """Dados lidos do boleto.

    `codigo` é obrigatório (linha digitável ou código de barras). Os demais vêm do
    texto impresso (extração via PDF/OCR/LLM numa etapa anterior) e são opcionais;
    servem para detectar boleto cujo código foi trocado mas o layout impresso não.
    """
    codigo: str
    codigo_barras_lido: str | None = None      # se o leitor de barras também leu o código
    documento_beneficiario: str | None = None  # CPF/CNPJ impresso
    nome_beneficiario: str | None = None
    valor_impresso: Decimal | None = None
    vencimento_impresso: date | None = None
    banco_impresso: str | None = None          # código COMPE impresso no cabeçalho


@dataclass
class Referencia:
    """Dados esperados (cadastro do fornecedor, pedido de compra, contrato...)."""
    documento_beneficiario: str | None = None
    nome_beneficiario: str | None = None
    valor: Decimal | None = None
    vencimento: date | None = None
    banco: str | None = None
    tolerancia_valor: Decimal = Decimal("0.00")


@dataclass
class Divergencia:
    campo: str
    valor_no_boleto: Any
    valor_esperado: Any
    motivo_da_falha: str
    severidade: Severidade


@dataclass
class Resultado:
    status: Status
    tipo: str | None
    codigo_barras: str | None
    linha_digitavel: str | None
    dados_decodificados: dict[str, Any] = field(default_factory=dict)
    divergencias: list[Divergencia] = field(default_factory=list)
    suposicoes: list[str] = field(default_factory=list)

    def to_dict(self, mascarar_pii: bool = True) -> dict[str, Any]:
        from .documentos import mascarar_documento, normalizar_documento

        def conv(v: Any) -> Any:
            if isinstance(v, Enum):
                return v.value
            if isinstance(v, (Decimal, date)):
                return str(v)
            if isinstance(v, dict):
                return {k: conv(x) for k, x in v.items()}
            if isinstance(v, list):
                return [conv(x) for x in v]
            return v

        d = conv(asdict(self))
        if mascarar_pii:
            for div in d["divergencias"]:
                if div["campo"].startswith("documento_beneficiario"):
                    # Lido do boleto: mascara mesmo com tamanho errado (documento mal digitado/lido)
                    if div["campo"] == "documento_beneficiario":
                        div["valor_no_boleto"] = mascarar_documento(div["valor_no_boleto"])
                    for k in ("valor_no_boleto", "valor_esperado"):
                        v = div[k]
                        if isinstance(v, str) and len(normalizar_documento(v)) in (11, 14):
                            div[k] = mascarar_documento(v)
        return d
