"""Entrada de arquivos pela API e pelo painel: grava na pasta monitorada."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import Engine

from .config import Config
from .processamento import registrar

SUFIXO_REF = ".ref.json"
EXTENSOES = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}


class EnvioRecusado(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo


def receber(eng: Engine, cfg: Config, nome: str | None, arquivo: BinaryIO, referencia: str | None,
            usuario_id: int | None = None) -> str:
    """`referencia` é o JSON de ReferenciaEntrada, já validado."""
    nome = Path(nome or "sem-nome").name
    ext = Path(nome).suffix.lower()
    if ext not in EXTENSOES:
        raise EnvioRecusado(415, f"Extensão não suportada. Use: {', '.join(sorted(EXTENSOES))}")
    conteudo = arquivo.read(cfg.max_arquivo_mb * 1024 * 1024 + 1)
    if len(conteudo) > cfg.max_arquivo_mb * 1024 * 1024:
        raise EnvioRecusado(413, f"Arquivo maior que {cfg.max_arquivo_mb} MB")

    doc_id = str(uuid.uuid4())
    parcial = cfg.entrada / f".{doc_id}.parcial"
    ref = cfg.entrada / f"api-{doc_id}{SUFIXO_REF}"
    try:
        parcial.write_bytes(conteudo)
        if referencia:
            ref.write_text(referencia, encoding="utf-8")
        registrar(eng, cfg, doc_id, nome, "API", usuario_id)
        parcial.rename(cfg.entrada / f"api-{doc_id}{ext}")  # só agora o worker o enxerga
    except Exception:
        parcial.unlink(missing_ok=True)
        ref.unlink(missing_ok=True)
        raise
    return doc_id
