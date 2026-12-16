"""Entrega dos alertas ao Google Chat, com repetição e espera crescente."""
from __future__ import annotations

import logging
import time
from datetime import timedelta

import httpx
from sqlalchemy import Engine, select, update

from . import google_chat
from .banco import agora, auditar, notificacoes
from .config import Config

log = logging.getLogger(__name__)
LOTE = 20
PAUSA_CHAT = 1.1  # o Google aceita uma mensagem por segundo em cada grupo


def entregar_pendentes(eng: Engine, cfg: Config) -> None:
    with eng.connect() as c:
        fila = c.execute(select(notificacoes).where(
            notificacoes.c.status == "PENDENTE", notificacoes.c.proxima_tentativa <= agora())
            .order_by(notificacoes.c.id).limit(LOTE)).all()
    for n in fila:
        tentativas, erro = n.tentativas + 1, None
        try:
            google_chat.entregar(eng, cfg, n)
            time.sleep(PAUSA_CHAT)
        except Exception as exc:  # qualquer falha de um canal não pode parar o worker
            # Só o tipo/código: a mensagem do httpx inclui a URL, que pode ter token.
            codigo = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else ""
            erro = str(exc) if isinstance(exc, google_chat.ErroChat) else f"{type(exc).__name__} {codigo}".strip()
        status = "ENVIADA" if not erro else "FALHOU" if tentativas >= cfg.notificacao_max_tentativas else "PENDENTE"
        espera = timedelta(seconds=min(30 * 2 ** (tentativas - 1), 3600))
        with eng.begin() as c:
            c.execute(update(notificacoes).where(notificacoes.c.id == n.id).values(
                status=status, tentativas=tentativas, proxima_tentativa=agora() + espera))
            if status != "PENDENTE":
                auditar(c, cfg, f"NOTIFICACAO_{status}", n.documento_id, canal=n.canal,
                        tentativas=tentativas, erro=erro)
        if erro:
            log.warning("notificacao=%s canal=%s tentativa=%s erro=%s", n.id, n.canal, tentativas, erro)
