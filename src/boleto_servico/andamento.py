"""O que está acontecendo com o boleto agora, para quem espera na tela.

Só informa: fica fora da auditoria e do selo, e uma falha aqui nunca interrompe a leitura.
"""
from __future__ import annotations

import logging
from datetime import timezone
from typing import Any

from sqlalchemy import Connection, Engine, delete, func, insert, select

from .banco import agora, andamentos, documentos

log = logging.getLogger(__name__)

# etapa: (enquanto acontece, explicação, depois de pronta, antes de começar)
PASSOS = {
    "FILA": ("Na fila", "O boleto chegou e será aberto em alguns segundos.", "Boleto recebido", ""),
    "ABRINDO": ("Abrindo o documento", "Procurando a linha digitável.", "Documento aberto", "Abrir o documento"),
    "IMAGEM": ("Lendo a imagem", "O documento é uma foto ou digitalização, por isso demora mais. Pode levar até 3 minutos.",
               "Imagem lida", ""),
    "CONFERINDO": ("Conferindo os dados", "Comparando a linha digitável com o código de barras, o valor e o vencimento.",
                   "Código, valor e vencimento conferidos", "Conferir código, valor e vencimento"),
    "GOLPES": ("Procurando sinais de golpe", "Vendo para qual conta vai o dinheiro e comparando com boletos anteriores.",
               "Busca por golpes concluída", "Procurar sinais de golpe"),
}
IA = "IA"


def marcar(eng: Engine, doc_id: str, etapa: str, pagina: int = 0) -> None:
    try:
        with eng.begin() as c:
            c.execute(delete(andamentos).where(andamentos.c.documento_id == doc_id))
            c.execute(insert(andamentos).values(documento_id=doc_id, etapa=etapa, pagina=pagina, desde=agora()))
    except Exception:
        log.warning("documento=%s andamento não gravado", doc_id, exc_info=True)


def limpar(c: Connection, doc_id: str) -> None:
    c.execute(delete(andamentos).where(andamentos.c.documento_id == doc_id))


def _segundos(desde) -> int:
    desde = desde if desde.tzinfo else desde.replace(tzinfo=timezone.utc)  # SQLite devolve sem fuso
    return max(0, int((agora() - desde).total_seconds()))


def atuais(c: Connection) -> dict[str, str]:
    """Texto curto por boleto, para as listas."""
    return {r.documento_id: PASSOS[r.etapa][0] for r in c.execute(select(andamentos)) if r.etapa in PASSOS}


def ver(c: Connection, doc) -> dict[str, Any]:
    """`passos`: (texto, feito | atual | futuro)."""
    r = c.execute(select(andamentos).where(andamentos.c.documento_id == doc.id)).first()
    if doc.status not in ("PENDENTE", "PROCESSANDO"):
        return {"ia_ha": _segundos(r.desde) if r and r.etapa == IA else None}
    etapa = r.etapa if r and r.etapa in PASSOS and doc.status == "PROCESSANDO" else "FILA"
    ordem = [p for p in PASSOS if p != "IMAGEM" or etapa == "IMAGEM"]
    n = ordem.index(etapa)
    titulo, explica = PASSOS[etapa][:2]
    if etapa == "IMAGEM" and r.pagina > 1:
        titulo += f", página {r.pagina}"
    if etapa == "FILA":
        frente = c.scalar(select(func.count()).where(documentos.c.status.in_(("PENDENTE", "PROCESSANDO")),
                                                     documentos.c.criado_em < doc.criado_em))
        if frente:
            explica = f"Há {frente} boleto{'s' if frente > 1 else ''} na frente. Eles são lidos um de cada vez."
    return {"titulo": titulo, "explica": explica, "ha": _segundos(r.desde if etapa != "FILA" else doc.criado_em),
            "passos": [(PASSOS[p][2], "feito") if k < n else (titulo, "atual") if k == n else (PASSOS[p][3], "futuro")
                       for k, p in enumerate(ordem)]}
