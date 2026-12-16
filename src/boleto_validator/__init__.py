"""Validador determinístico de boletos (FEBRABAN)."""
from .modelos import DadosBoleto, Divergencia, Referencia, Resultado, Severidade, Status
from .validador import validar

__all__ = ["DadosBoleto", "Divergencia", "Referencia", "Resultado", "Severidade", "Status", "validar"]
__version__ = "0.9.1"
