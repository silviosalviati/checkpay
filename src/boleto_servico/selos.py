"""Selos: detectam alteração feita direto no banco, por fora do sistema.

Cada mudança legítima grava na auditoria um HMAC do estado completo do objeto
(boleto, fornecedor, conta bloqueada, usuário). Antes de confiar no que está na
tabela, o sistema recalcula e compara com o último selo. Sem a chave, que não fica
no banco, não dá para forjar um selo; e restaurar uma versão antiga da linha não
adianta, porque só vale o selo mais recente.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Connection, select

from .banco import (STATUS_FINAIS, analises, aprovacoes, auditoria, bloqueios, conferencias_banco, contas, destinos,
                    documentos, fornecedores, integracoes, registro_autentico, usuarios)
from .config import Config

_MARCA = '"selo": "'  # entre aspas no JSON: texto digitado por alguém apareceria com \"


def derivar(cfg: Config, uso: str) -> bytes:
    """Uma chave por finalidade, todas a partir da AUDITORIA_CHAVE."""
    return hmac.new(cfg.auditoria_chave.get_secret_value().encode(), f"derivada:{uso}".encode(), hashlib.sha256).digest()


def assinar(cfg: Config, uso: str, texto: str) -> str:
    return hmac.new(derivar(cfg, uso), texto.encode(), hashlib.sha256).hexdigest()


def _texto(v: Any) -> str:
    if isinstance(v, datetime):  # o fuso devolvido varia com o banco e a sessão
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    return str(v)


def selo(cfg: Config, entidade: str, estado: Any) -> str:
    return assinar(cfg, "selo", json.dumps([entidade, estado], ensure_ascii=False, sort_keys=True, default=_texto))


def ultimo_selo(c: Connection, cfg: Config, entidade: str) -> str | None:
    r = c.execute(select(auditoria).where(
        auditoria.c.documento_id == entidade, auditoria.c.detalhes.contains(_MARCA, autoescape=True))
        .order_by(auditoria.c.id.desc()).limit(1)).first()
    if not r:
        return None
    return json.loads(r.detalhes)["selo"] if registro_autentico(cfg, r) else "registro-forjado"


def confere(c: Connection, cfg: Config, entidade: str, estado: Any) -> bool:
    ultimo = ultimo_selo(c, cfg, entidade)
    if ultimo is None:
        return estado is None  # existe na tabela, mas o sistema nunca gravou
    return hmac.compare_digest(ultimo, selo(cfg, entidade, estado))


# ------------------------------------------------------------ estados

def _linhas(c: Connection, tabela, coluna, ids, ordem=()) -> list:
    q = select(tabela)
    return c.execute((q.where(coluna.in_(ids)) if ids is not None else q).order_by(coluna, *ordem)).mappings().all()


def estados_boletos(c: Connection, ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    d = documentos.c
    out = {}
    for r in _linhas(c, documentos, d.id, ids):
        e = {k: r[k] for k in ("nome_arquivo", "origem", "sha256", "linha_digitavel", "relatorio", "criado_em")}
        e["status"] = r["status"] if r["status"] in STATUS_FINAIS else "ABERTO"
        out[r["id"]] = e
    for nome, tabela in (("conta", contas), ("analise", analises), ("banco", conferencias_banco)):
        for r in _linhas(c, tabela, tabela.c.documento_id, ids):
            if r["documento_id"] in out:
                out[r["documento_id"]][nome] = dict(r)
    for r in _linhas(c, aprovacoes, aprovacoes.c.documento_id, ids, (aprovacoes.c.usuario_id,)):
        if r["documento_id"] in out:
            out[r["documento_id"]].setdefault("aprovacoes", []).append(dict(r))
    return out


def selo_boleto(c: Connection, cfg: Config, doc_id: str) -> str:
    return selo(cfg, doc_id, estados_boletos(c, [doc_id]).get(doc_id))


def boleto_integro(c: Connection, cfg: Config, doc_id: str) -> bool:
    return confere(c, cfg, doc_id, estados_boletos(c, [doc_id]).get(doc_id))


def estado_fornecedor(c: Connection, fid: int) -> dict[str, Any] | None:
    r = c.execute(select(fornecedores).where(fornecedores.c.id == fid)).mappings().first()
    contas_dele = c.execute(select(destinos).where(destinos.c.fornecedor_id == fid).order_by(destinos.c.id)).mappings()
    return {**r, "destinos": [dict(d) for d in contas_dele]} if r else None


def selo_fornecedor(c: Connection, cfg: Config, fid: int) -> str:
    return selo(cfg, f"fornecedor:{fid}", estado_fornecedor(c, fid))


def fornecedor_integro(c: Connection, cfg: Config, fid: int) -> bool:
    return confere(c, cfg, f"fornecedor:{fid}", estado_fornecedor(c, fid))


def estado_bloqueio(c: Connection, chave: str) -> dict[str, Any] | None:
    r = c.execute(select(bloqueios).where(bloqueios.c.chave == chave)).mappings().first()
    return dict(r) if r else None


def selo_bloqueio(c: Connection, cfg: Config, chave: str) -> str:
    return selo(cfg, f"conta:{chave}", estado_bloqueio(c, chave))


def bloqueio_integro(c: Connection, cfg: Config, chave: str) -> bool:
    return confere(c, cfg, f"conta:{chave}", estado_bloqueio(c, chave))


def estado_integracao(c: Connection, nome: str) -> dict[str, Any] | None:
    r = c.execute(select(integracoes).where(integracoes.c.nome == nome)).mappings().first()
    return dict(r) if r else None


def selo_integracao(c: Connection, cfg: Config, nome: str) -> str:
    return selo(cfg, f"integracao:{nome}", estado_integracao(c, nome))


def integracao_integra(c: Connection, cfg: Config, nome: str) -> bool:
    return confere(c, cfg, f"integracao:{nome}", estado_integracao(c, nome))


def estado_usuario(c: Connection, uid: int) -> dict[str, Any] | None:
    u = usuarios.c
    r = c.execute(select(u.id, u.email, u.nome, u.perfil, u.senha_hash, u.trocar_senha, u.ativo)
                  .where(u.id == uid)).mappings().first()
    return dict(r) if r else None


def selo_usuario(c: Connection, cfg: Config, uid: int) -> str:
    return selo(cfg, f"usuario:{uid}", estado_usuario(c, uid))


def usuario_integro(c: Connection, cfg: Config, uid: int) -> bool:
    return confere(c, cfg, f"usuario:{uid}", estado_usuario(c, uid))
