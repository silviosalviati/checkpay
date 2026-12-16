"""Ronda periódica: confere a auditoria e o selo de tudo que já foi gravado.

Na linha de comando: python -m boleto_servico.vigilancia   (sai com 1 se houver problema)
"""
from __future__ import annotations

import logging
import sys
from typing import Any

from sqlalchemy import Connection, Engine, select

from . import selos
from .banco import ancorar, auditoria, bloqueios, conectar, destinos, documentos, fornecedores, integracoes, travar, usuarios, verificar_auditoria
from .config import Config
from .lgpd import configurar_logs

log = logging.getLogger(__name__)


def problemas(c: Connection, cfg: Config) -> tuple[list[str], dict[str, Any]]:
    """(descrições, resultado da auditoria). Descrições sem dados pessoais."""
    travar(c)  # sem isto, uma gravação no meio da ronda pareceria adulteração
    cadeia = verificar_auditoria(c, cfg)
    out = []
    if not cadeia["integra"]:
        onde = cadeia.get("motivo") or f"registro {cadeia['primeiro_registro_invalido']}"
        out.append(f"A trilha de auditoria foi violada ({onde})")
    vistos = set(c.scalars(select(auditoria.c.documento_id).where(
        auditoria.c.detalhes.contains(selos._MARCA, autoescape=True)).distinct()))

    # Da tabela e da auditoria: pega também o que foi apagado e o que foi inserido por fora.
    def ids(prefixo: str, existentes, tipo) -> set:
        return {tipo(v.removeprefix(prefixo)) for v in vistos if v.startswith(prefixo)} | set(existentes)
    boletos = selos.estados_boletos(c)
    for doc_id in {v for v in vistos if ":" not in v} | set(c.scalars(select(documentos.c.id))):
        if not selos.confere(c, cfg, doc_id, boletos.get(doc_id)):
            out.append(f"Boleto {doc_id[:8]} alterado fora do sistema")
    for uid in ids("usuario:", c.scalars(select(usuarios.c.id)), int):
        if not selos.usuario_integro(c, cfg, uid):
            out.append(f"Usuário nº {uid} alterado fora do sistema")
    for fid in ids("fornecedor:", [*c.scalars(select(fornecedores.c.id)), *c.scalars(select(destinos.c.fornecedor_id))], int):
        if not selos.fornecedor_integro(c, cfg, fid):
            out.append(f"Fornecedor nº {fid} ou suas contas alterados fora do sistema")
    for chave in ids("conta:", c.scalars(select(bloqueios.c.chave)), str):
        if not selos.bloqueio_integro(c, cfg, chave):
            out.append(f"Bloqueio da conta {chave} alterado fora do sistema")
    for nome in ids("integracao:", c.scalars(select(integracoes.c.nome)), str):
        if not selos.integracao_integra(c, cfg, nome):
            out.append("A integração com o Google Chat foi alterada fora do sistema: os alertas estão parados")
    return out, cadeia


def vigiar(eng: Engine, cfg: Config) -> list[str]:
    with eng.begin() as c:
        achados, cadeia = problemas(c, cfg)
    for a in achados:
        log.error("ALERTA DE SEGURANCA: %s", a)
    if cadeia["integra"]:
        ancorar(cfg, cadeia["total"], cadeia["ultimo_hash"])
    return achados


def main() -> int:
    configurar_logs()
    cfg = Config()
    with conectar(cfg).begin() as c:
        achados, cadeia = problemas(c, cfg)
    print("\n".join(achados) or f"Tudo íntegro: {cadeia['total']} registros de auditoria conferidos.")
    return bool(achados)


if __name__ == "__main__":
    sys.exit(main())
