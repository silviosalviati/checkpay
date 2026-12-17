"""Quebra um modelo em partes que cabem no GitHub.

    python3 quebrar.py modelos/MeuModelo.gguf            # partes de 45 MB
    python3 quebrar.py modelos/MeuModelo.gguf --mb 20    # outro tamanho

Grava em partes/<modelo>/ as partes numeradas e um manifesto.json com o SHA-256 de cada uma.
O arquivo original não é alterado. Só usa a biblioteca padrão do Python.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

AQUI = Path(__file__).resolve().parent
BLOCO = 1 << 20  # lê de 1 em 1 MB: funciona com pouca memória
LIMITE_GITHUB_MB = 100


def quebrar(origem: Path, destino: Path, mb: int) -> Path:
    pasta = destino / origem.stem
    temporaria = destino / f".{origem.stem}.incompleta"
    shutil.rmtree(temporaria, ignore_errors=True)
    temporaria.mkdir(parents=True)
    total, partes = hashlib.sha256(), []
    tamanho = origem.stat().st_size
    quantas = -(-tamanho // (mb * BLOCO))
    with origem.open("rb") as entrada:
        for n in range(1, quantas + 1):
            nome, resumo, escrito = f"{origem.name}.parte-{n:03d}", hashlib.sha256(), 0
            with (temporaria / nome).open("wb") as saida:
                while escrito < mb * BLOCO and (dados := entrada.read(BLOCO)):
                    saida.write(dados)
                    resumo.update(dados)
                    total.update(dados)
                    escrito += len(dados)
            partes.append({"arquivo": nome, "bytes": escrito, "sha256": resumo.hexdigest()})
            print(f"\r{origem.name}: parte {n} de {quantas}", end="", flush=True)
    print()
    manifesto = {"arquivo": origem.name, "bytes": tamanho, "sha256": total.hexdigest(), "partes": partes}
    (temporaria / "manifesto.json").write_text(json.dumps(manifesto, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(pasta, ignore_errors=True)  # só troca as partes antigas depois que as novas estão completas
    temporaria.rename(pasta)
    return pasta


def main() -> int:
    p = argparse.ArgumentParser(description="Quebra modelos em partes que cabem no GitHub.")
    p.add_argument("modelos", nargs="+", type=Path, help="arquivo(s) do modelo")
    p.add_argument("--mb", type=int, default=45, help="tamanho de cada parte em MB (padrão: 45)")
    p.add_argument("--destino", type=Path, default=AQUI / "partes", help="pasta das partes")
    a = p.parse_args()
    if not 1 <= a.mb < LIMITE_GITHUB_MB - 4:  # o limite deles é 100 MB exatos; a folga evita recusa
        p.error(f"--mb precisa ficar entre 1 e {LIMITE_GITHUB_MB - 5}: o GitHub recusa arquivos de {LIMITE_GITHUB_MB} MB")
    for modelo in a.modelos:
        if not modelo.is_file() or not modelo.stat().st_size:
            print(f"Arquivo não encontrado ou vazio: {modelo}", file=sys.stderr)
            return 1
        print(f"Pronto: {quebrar(modelo, a.destino, a.mb)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
