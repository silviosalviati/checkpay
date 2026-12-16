"""Baixa o modelo da IA local uma única vez: python -m boleto_servico.baixar_modelo <pasta>"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import httpx

NOME = "Qwen3.5-4B-Q4_K_M.gguf"
REVISAO = "8d43d974efc48399cb58957ad49c8b26bf5a109c"
URL = f"https://huggingface.co/ggml-org/Qwen3.5-4B-GGUF/resolve/{REVISAO}/{NOME}"
SHA256 = "217002fa8008ef4fc6d548353a3aebef055a96e6ff8e0e2c0953ef8254a89c14"


def resumo(arq: Path) -> str:
    with arq.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def main(pasta: Path) -> None:
    final, parcial = pasta / NOME, pasta / f"{NOME}.parcial"
    if not final.exists():
        print(f"Baixando {NOME} (3 GB)...", flush=True)
        with httpx.stream("GET", URL, follow_redirects=True, timeout=60) as r, parcial.open("wb") as f:
            r.raise_for_status()
            for bloco in r.iter_bytes(1 << 20):
                f.write(bloco)
        if resumo(parcial) != SHA256:
            parcial.unlink()
            raise SystemExit("O arquivo baixado não é o esperado e foi apagado")
        parcial.rename(final)
    elif resumo(final) != SHA256:
        raise SystemExit(f"{final} foi alterado ou está incompleto. Apague-o e suba de novo")
    print("Modelo conferido.")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
