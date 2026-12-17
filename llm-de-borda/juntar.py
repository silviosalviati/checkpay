"""Junta as partes de volta em um arquivo só, conferindo se nada se perdeu.

    python3 juntar.py                          # junta todos os modelos
    python3 juntar.py MiniCPM5-2B-Q4_K_M       # junta só um
    python3 juntar.py --conferir               # só confere as partes, sem gravar nada

O resultado vai para modelos/. Se uma parte faltar ou estiver corrompida, nada é gravado.
Só usa a biblioteca padrão do Python.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

AQUI = Path(__file__).resolve().parent
BLOCO = 1 << 20


class ErroParte(Exception):
    pass


def _resumo(arquivo: Path) -> str:
    with arquivo.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def juntar(pasta: Path, destino: Path, so_conferir: bool) -> str:
    m = json.loads((pasta / "manifesto.json").read_text(encoding="utf-8"))
    nomes = [m["arquivo"], *(p["arquivo"] for p in m["partes"])]
    if any(Path(n).name != n for n in nomes):  # um manifesto alterado não pode escrever fora da pasta
        raise ErroParte("manifesto com nome de arquivo inválido")
    final, parcial = destino / m["arquivo"], destino / f"{m['arquivo']}.incompleto"
    if not so_conferir and final.exists() and final.stat().st_size == m["bytes"] and _resumo(final) == m["sha256"]:
        return f"{final} já estava pronto"
    faltam = [p["arquivo"] for p in m["partes"] if not (pasta / p["arquivo"]).is_file()]
    if faltam:
        raise ErroParte(f"faltam {len(faltam)} partes, a começar por {faltam[0]}")

    total, saida = hashlib.sha256(), None
    try:
        if not so_conferir:
            destino.mkdir(parents=True, exist_ok=True)
            saida = parcial.open("wb")
        for n, p in enumerate(m["partes"], 1):
            resumo = hashlib.sha256()
            with (pasta / p["arquivo"]).open("rb") as f:
                while dados := f.read(BLOCO):
                    resumo.update(dados)
                    total.update(dados)
                    if saida:
                        saida.write(dados)
            if resumo.hexdigest() != p["sha256"]:
                raise ErroParte(f"{p['arquivo']} está corrompida: baixe essa parte de novo")
            print(f"\r{m['arquivo']}: parte {n} de {len(m['partes'])}", end="", flush=True)
        print()
        if total.hexdigest() != m["sha256"]:
            raise ErroParte("as partes estão boas, mas o arquivo final não confere com o original")
        if saida:
            saida.close()
            parcial.replace(final)
    finally:
        if saida:
            saida.close()
            parcial.unlink(missing_ok=True)
    return "partes conferidas, tudo certo" if so_conferir else f"pronto em {final}"


def main() -> int:
    p = argparse.ArgumentParser(description="Junta as partes de um modelo e confere o resultado.")
    p.add_argument("modelos", nargs="*", help="nome da pasta em partes/ (vazio = todos)")
    p.add_argument("--origem", type=Path, default=AQUI / "partes", help="pasta das partes")
    p.add_argument("--destino", type=Path, default=AQUI / "modelos", help="onde gravar o arquivo final")
    p.add_argument("--conferir", action="store_true", help="só confere, sem gravar")
    a = p.parse_args()
    pastas = [a.origem / n for n in a.modelos] or sorted(m.parent for m in a.origem.glob("*/manifesto.json"))
    if not pastas:
        print(f"Nenhum modelo em {a.origem}", file=sys.stderr)
        return 1
    falhou = False
    for pasta in pastas:
        try:
            print(f"{pasta.name}: {juntar(pasta, a.destino, a.conferir)}")
        except (ErroParte, OSError, KeyError, TypeError, ValueError) as erro:
            print(f"\n{pasta.name}: ERRO: {erro}", file=sys.stderr)
            falhou = True
    return int(falhou)


if __name__ == "__main__":
    sys.exit(main())
