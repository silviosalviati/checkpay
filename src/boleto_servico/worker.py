"""Monitor da pasta de entrada: python -m boleto_servico.worker

Varredura periódica em vez de inotify, que não recebe eventos de SMB/NFS nem de
alguns bind mounts do Docker. Rodar UMA instância: `processando/` é retomada a
cada ciclo, então duas instâncias disputariam os mesmos arquivos.
"""
from __future__ import annotations

import logging
import re
import signal
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import Engine, select, update

from . import notificacao, vigilancia
from .banco import agora, auditar, conectar, documentos
from .config import Config
from .lgpd import configurar_logs
from .processamento import processar, registrar
from .recebimento import EXTENSOES, SUFIXO_REF

log = logging.getLogger(__name__)

PARCIAIS = (".parcial", ".part", ".tmp", ".crdownload", ".filepart")
VIGIA_SEGUNDOS = 300
BATIMENTO = Path("/tmp/worker.vivo")
_RE_API = re.compile(r"api-([0-9a-f-]{36})\.")


class Worker:
    def __init__(self, cfg: Config, eng: Engine) -> None:
        self.cfg, self.eng = cfg, eng
        self._vistos: dict[str, tuple[int, int]] = {}
        self._proxima_vigia = 0.0

    def ciclo(self) -> None:
        for arq in self._estaveis():
            self._reivindicar(arq)
        for arq in sorted(p for p in self.cfg.processando.iterdir() if not p.name.endswith(SUFIXO_REF)):
            BATIMENTO.touch()
            try:
                self._processar(arq)
            except Exception:  # fica em processando/ e é repetido, até max_tentativas
                log.exception("falha ao processar documento=%s", arq.stem)
        notificacao.entregar_pendentes(self.eng, self.cfg)
        self._expurgar()
        if time.monotonic() >= self._proxima_vigia:
            self._proxima_vigia = time.monotonic() + VIGIA_SEGUNDOS
            vigilancia.vigiar(self.eng, self.cfg)
        BATIMENTO.touch()

    def _estaveis(self) -> list[Path]:
        """Arquivos iguais em duas varreduras seguidas (a cópia já terminou)."""
        atuais, prontos = {}, []
        for p in sorted(self.cfg.entrada.iterdir()):
            nome = p.name.lower()
            if (nome.startswith(".") or nome.endswith((*PARCIAIS, SUFIXO_REF))
                    or p.is_symlink() or not p.is_file()):
                continue
            st = p.stat()
            atuais[p.name] = (st.st_size, st.st_mtime_ns)
            if self._vistos.get(p.name) == atuais[p.name]:
                prontos.append(p)
        self._vistos = atuais
        return prontos

    def _reivindicar(self, arq: Path) -> None:
        # Id estável: se cair no meio da movimentação, a retomada reencontra o registro e a referência.
        doc_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{arq.name}|{arq.stat().st_ctime_ns}"))
        with self.eng.connect() as c:
            def status(id_: str) -> str | None:
                return c.scalar(select(documentos.c.status).where(documentos.c.id == id_))
            if (m := _RE_API.match(arq.name)) and status(m[1]) == "PENDENTE":
                doc_id = m[1]
            registrado = status(doc_id) is not None
        if not registrado:  # antes de mover: com o banco fora do ar, o arquivo fica na entrada
            registrar(self.eng, self.cfg, doc_id, arq.name, "PASTA")
        ext = arq.suffix.lower() if arq.suffix.lower() in EXTENSOES else ".bin"
        ref = arq.with_name(arq.stem + SUFIXO_REF)
        if ref.is_file() and not ref.is_symlink():  # antes do documento: nunca validar sem ela
            ref.rename(self.cfg.processando / f"{doc_id}{SUFIXO_REF}")
        arq.rename(self.cfg.processando / f"{doc_id}{ext}")

    def _processar(self, arq: Path) -> None:
        doc_id = arq.stem
        with self.eng.connect() as c:
            existe = c.scalar(select(documentos.c.id).where(documentos.c.id == doc_id))
        if not existe:  # ex.: banco restaurado de um backup anterior ao arquivo
            registrar(self.eng, self.cfg, doc_id, "(recuperado)", "PASTA")
        ref = arq.with_name(doc_id + SUFIXO_REF)
        status = processar(self.eng, self.cfg, doc_id, arq, ref if ref.exists() else None)
        destino = self.cfg.erro if status in ("ERRO", "NAO_LIDO") else self.cfg.processados
        ref.unlink(missing_ok=True)  # contém CPF/CNPJ em claro e já cumpriu a função
        arq.rename(destino / arq.name)

    def _expurgar(self) -> None:
        """LGPD: o original tem dados pessoais em claro e só vive pelo prazo de retenção."""
        corte = agora() - timedelta(days=self.cfg.retencao_dias)
        with self.eng.connect() as c:
            ids = c.scalars(select(documentos.c.id).where(
                documentos.c.concluido_em < corte, documentos.c.arquivo_expurgado_em.is_(None)).limit(100)).all()
        for doc_id in ids:
            for pasta in (self.cfg.processados, self.cfg.erro):
                for p in pasta.glob(f"{doc_id}.*"):
                    p.unlink()
            with self.eng.begin() as c:
                c.execute(update(documentos).where(documentos.c.id == doc_id).values(arquivo_expurgado_em=agora()))
                auditar(c, self.cfg, "ARQUIVO_EXPURGADO", doc_id, retencao_dias=self.cfg.retencao_dias)


def main() -> None:
    configurar_logs()
    cfg = Config()
    cfg.criar_pastas()
    worker = Worker(cfg, conectar(cfg))
    parar = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: parar.set())
    log.info("monitorando %s a cada %ss", cfg.entrada, cfg.intervalo_segundos)
    while not parar.is_set():
        try:
            worker.ciclo()
        except Exception:  # ex.: banco fora do ar; tenta de novo no próximo ciclo
            log.exception("falha no ciclo")
        parar.wait(cfg.intervalo_segundos)


if __name__ == "__main__":
    main()
