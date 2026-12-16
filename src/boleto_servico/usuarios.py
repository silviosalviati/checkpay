"""Usuários, senhas e sessões do painel.

Primeiro administrador: python -m boleto_servico.usuarios criar-admin
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import os
import secrets
import sys
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import Engine, delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from .banco import agora, auditar, conectar, sessoes, travar, usuarios
from .config import Config
from .selos import assinar, selo_usuario, usuario_integro

PERFIS = {"LANCADOR": "Lançador", "APROVADOR": "Aprovador", "ADMIN": "Administrador"}
SENHA_MINIMA = 6
MAX_FALHAS = 5
BLOQUEIO = timedelta(minutes=15)
_scrypt_simultaneos = threading.Semaphore(4)  # cada cálculo usa 32 MB


class ErroUsuario(Exception):
    """Mensagem pode ser exibida."""


def _scrypt(senha: str, sal: bytes) -> bytes:
    with _scrypt_simultaneos:
        return hashlib.scrypt(senha.encode(), salt=sal, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024)


def gerar_hash(senha: str) -> str:
    sal = os.urandom(16)
    return f"{base64.b64encode(sal).decode()}${base64.b64encode(_scrypt(senha, sal)).decode()}"


def conferir_senha(senha: str, guardado: str) -> bool:
    sal, resumo = (base64.b64decode(p) for p in guardado.split("$"))
    return hmac.compare_digest(_scrypt(senha, sal), resumo)


_HASH_FICTICIO = f"{base64.b64encode(bytes(16)).decode()}${base64.b64encode(bytes(64)).decode()}"


def _resumo(cfg: Config, token: str) -> str:
    """Com chave: quem grava no banco não consegue fabricar uma sessão."""
    return assinar(cfg, "sessao", token)


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # SQLite devolve sem fuso


def validar_senha(senha: str) -> None:
    if len(senha) < SENHA_MINIMA:
        raise ErroUsuario(f"A senha precisa de pelo menos {SENHA_MINIMA} caracteres")
    if len(senha) > 200:
        raise ErroUsuario("Senha longa demais")


def _registrar(c, cfg: Config, evento: str, uid: int, **detalhes) -> None:
    auditar(c, cfg, evento, f"usuario:{uid}", usuario=uid, selo=selo_usuario(c, cfg, uid), **detalhes)


def _exigir_integro(c, cfg: Config, uid: int) -> None:
    """Antes de mudar: senão, o novo selo legitimaria uma alteração feita por fora."""
    travar(c)
    if not usuario_integro(c, cfg, uid):
        raise ErroUsuario("Este cadastro foi alterado fora do sistema e está travado. Crie outro usuário e investigue")


def criar(eng: Engine, cfg: Config, email: str, nome: str, perfil: str, senha: str, trocar: bool,
          por: int | None) -> int:
    email, nome = email.strip().lower(), nome.strip()
    if "@" not in email or len(email) > 254 or not 2 <= len(nome) <= 100 or perfil not in PERFIS:
        raise ErroUsuario("Confira e-mail, nome e perfil")
    validar_senha(senha)
    resumo = gerar_hash(senha)
    try:
        with eng.begin() as c:
            uid = c.execute(insert(usuarios).values(
                email=email, nome=nome, perfil=perfil, senha_hash=resumo, trocar_senha=trocar, ativo=True,
                falhas_login=0)).inserted_primary_key[0]
            _registrar(c, cfg, "USUARIO_CRIADO", uid, perfil=perfil, por=por)
    except IntegrityError:
        raise ErroUsuario("Já existe um usuário com esse e-mail")
    return uid


def entrar(eng: Engine, cfg: Config, email: str, senha: str) -> str | None:
    """Devolve o token da sessão, ou None sem dizer o motivo."""
    with eng.connect() as c:
        u = c.execute(select(usuarios).where(usuarios.c.email == email.strip().lower())).first()
    # Calcula mesmo sem usuário: o tempo de resposta não revela quais e-mails existem.
    confere = conferir_senha(senha[:200], u.senha_hash if u else _HASH_FICTICIO)
    if not u or not u.ativo or (u.bloqueado_ate and _utc(u.bloqueado_ate) > agora()):
        return None
    with eng.begin() as c:
        if not confere:
            _contar_falha(c, cfg, u.id)
            return None
        travar(c)
        if not usuario_integro(c, cfg, u.id):
            auditar(c, cfg, "ACESSO_ADULTERADO", None, usuario=u.id)
            return None
        c.execute(update(usuarios).where(usuarios.c.id == u.id).values(falhas_login=0, bloqueado_ate=None))
        c.execute(delete(sessoes).where(sessoes.c.expira_em < agora()))
        token = f"{secrets.token_urlsafe(32)}.{u.id}"  # dono dentro do token: trocar o dono na tabela não funciona
        c.execute(insert(sessoes).values(token_hash=_resumo(cfg, token), usuario_id=u.id,
                                         expira_em=agora() + timedelta(hours=cfg.sessao_horas)))
        auditar(c, cfg, "LOGIN", None, usuario=u.id)
    return token


def _contar_falha(c, cfg: Config, uid: int) -> None:
    eu = usuarios.c.id == uid
    c.execute(update(usuarios).where(eu).values(falhas_login=usuarios.c.falhas_login + 1))
    bloquear = c.scalar(select(usuarios.c.falhas_login).where(eu)) >= MAX_FALHAS
    if bloquear:
        c.execute(update(usuarios).where(eu).values(falhas_login=0, bloqueado_ate=agora() + BLOQUEIO))
        c.execute(delete(sessoes).where(sessoes.c.usuario_id == uid))
    auditar(c, cfg, "LOGIN_FALHOU", None, usuario=uid, bloqueado=bloquear)


def da_sessao(eng: Engine, cfg: Config, token: str | None):
    if not token:
        return None
    with eng.begin() as c:
        u = c.execute(select(usuarios).join(sessoes, sessoes.c.usuario_id == usuarios.c.id).where(
            sessoes.c.token_hash == _resumo(cfg, token), sessoes.c.expira_em > agora(), usuarios.c.ativo)).first()
        if not u or token.rpartition(".")[2] != str(u.id):
            return None
        if usuario_integro(c, cfg, u.id):
            return u
        travar(c)  # pode ter sido uma mudança legítima entre as duas leituras: confere de novo, sem concorrência
        atual = c.execute(select(usuarios).where(usuarios.c.id == u.id, usuarios.c.ativo)).first()
        return atual if usuario_integro(c, cfg, u.id) else None


def sair(eng: Engine, cfg: Config, token: str | None) -> None:
    with eng.begin() as c:
        c.execute(delete(sessoes).where(sessoes.c.token_hash == _resumo(cfg, token or "")))


def trocar_senha(eng: Engine, cfg: Config, usuario, atual: str, nova: str) -> None:
    """Encerra todas as sessões, inclusive a atual."""
    if not conferir_senha(atual[:200], usuario.senha_hash):
        raise ErroUsuario("A senha atual não confere")
    validar_senha(nova)
    if nova == atual:
        raise ErroUsuario("A nova senha precisa ser diferente da atual")
    _gravar_senha(eng, cfg, usuario.id, nova, False, "SENHA_TROCADA", usuario.id)


def redefinir_senha(eng: Engine, cfg: Config, uid: int, por: int) -> str:
    nova = secrets.token_urlsafe(12)
    _gravar_senha(eng, cfg, uid, nova, True, "SENHA_REDEFINIDA", por)
    return nova


def _gravar_senha(eng, cfg, uid: int, nova: str, trocar: bool, evento: str, por: int) -> None:
    resumo = gerar_hash(nova)
    with eng.begin() as c:
        _exigir_integro(c, cfg, uid)
        if not c.execute(update(usuarios).where(usuarios.c.id == uid).values(
                senha_hash=resumo, trocar_senha=trocar, falhas_login=0, bloqueado_ate=None)).rowcount:
            raise ErroUsuario("Usuário não encontrado")
        c.execute(delete(sessoes).where(sessoes.c.usuario_id == uid))
        _registrar(c, cfg, evento, uid, por=por)


def definir_ativo(eng: Engine, cfg: Config, uid: int, ativo: bool, por: int) -> None:
    if uid == por:
        raise ErroUsuario("Você não pode desativar a própria conta")
    with eng.begin() as c:
        _exigir_integro(c, cfg, uid)
        if not c.execute(update(usuarios).where(usuarios.c.id == uid).values(ativo=ativo)).rowcount:
            raise ErroUsuario("Usuário não encontrado")
        c.execute(delete(sessoes).where(sessoes.c.usuario_id == uid))
        _registrar(c, cfg, "USUARIO_ATIVADO" if ativo else "USUARIO_DESATIVADO", uid, por=por)


def _cli() -> int:
    if sys.argv[1:] != ["criar-admin"]:
        print("uso: python -m boleto_servico.usuarios criar-admin")
        return 2
    cfg = Config()
    email, nome = input("E-mail: "), input("Nome: ")
    senha = getpass.getpass(f"Senha (mínimo {SENHA_MINIMA} caracteres, não aparece ao digitar): ")
    if senha != getpass.getpass("Repita a senha: "):
        print("As senhas não são iguais.")
        return 1
    try:
        criar(conectar(cfg), cfg, email, nome, "ADMIN", senha, False, None)
    except ErroUsuario as exc:
        print(f"Erro: {exc}.")
        return 1
    print("Administrador criado.")
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
