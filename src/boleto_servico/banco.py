"""Persistência: documentos, trilha de auditoria encadeada e fila de notificações."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (DDL, JSON, Boolean, Column, Connection, DateTime, Engine, ForeignKey, Integer, MetaData,
                        String, Table, Text, UniqueConstraint, create_engine, event, func, insert, select, text)

from .config import Config
from .lgpd import mascarar

metadata = MetaData()

documentos = Table(
    "documentos", metadata,
    Column("id", String(36), primary_key=True),
    Column("nome_arquivo", String(255), nullable=False),  # mascarado
    Column("origem", String(10), nullable=False),         # PASTA | API
    Column("sha256", String(64)),
    # PENDENTE PROCESSANDO | VALIDO REVISAR INVALIDO NAO_LIDO ERRO
    Column("status", String(12), nullable=False, index=True),
    Column("tentativas", Integer, nullable=False, default=0),
    Column("linha_digitavel", String(48), index=True),
    Column("relatorio", JSON),                            # mascarado
    Column("criado_em", DateTime(timezone=True), nullable=False, index=True),
    Column("concluido_em", DateTime(timezone=True)),
    Column("arquivo_expurgado_em", DateTime(timezone=True)),
)
STATUS_FINAIS = ("VALIDO", "REVISAR", "INVALIDO", "NAO_LIDO", "ERRO")

auditoria = Table(
    "auditoria", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("momento", String(40), nullable=False),  # ISO-8601 em texto: entra no hash sem ambiguidade
    Column("documento_id", String(36), index=True),
    Column("evento", String(30), nullable=False),
    Column("detalhes", Text, nullable=False),       # JSON canônico, mascarado
    Column("hash_anterior", String(64), nullable=False),
    Column("hash", String(64), nullable=False, unique=True),
)

notificacoes = Table(
    "notificacoes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("documento_id", String(36), ForeignKey("documentos.id"), nullable=False),
    Column("canal", String(10), nullable=False),    # GCHAT
    Column("conteudo", JSON, nullable=False),       # mascarado
    Column("status", String(10), nullable=False, index=True),  # PENDENTE ENVIADA FALHOU
    Column("tentativas", Integer, nullable=False, default=0),
    Column("proxima_tentativa", DateTime(timezone=True), nullable=False),
)

usuarios = Table(
    "usuarios", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("email", String(254), nullable=False, unique=True),  # minúsculas
    Column("nome", String(100), nullable=False),
    Column("perfil", String(10), nullable=False),               # LANCADOR | APROVADOR | ADMIN
    Column("senha_hash", String(200), nullable=False),
    Column("trocar_senha", Boolean, nullable=False),
    Column("ativo", Boolean, nullable=False),
    Column("falhas_login", Integer, nullable=False, default=0),
    Column("bloqueado_ate", DateTime(timezone=True)),
)

sessoes = Table(
    "sessoes", metadata,
    Column("token_hash", String(64), primary_key=True),  # o token só existe no cookie
    Column("usuario_id", Integer, ForeignKey("usuarios.id"), nullable=False, index=True),
    Column("expira_em", DateTime(timezone=True), nullable=False),
)

# Decisão humana, separada do resultado técnico. Sem linha = aguardando decisão.
contas = Table(
    "contas", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("situacao", String(10), nullable=False, index=True),  # AGUARDANDO APROVADO REJEITADO PAGO
    Column("enviado_por", Integer, ForeignKey("usuarios.id")),
    Column("decidido_por", Integer, ForeignKey("usuarios.id")),
    Column("decidido_em", DateTime(timezone=True)),
    Column("justificativa", String(500)),                        # mascarada
    Column("pago_por", Integer, ForeignKey("usuarios.id")),
    Column("pago_em", DateTime(timezone=True)),
)

# ------------------------------------------------------------ antifraude

fornecedores = Table(
    "fornecedores", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("nome", String(100), nullable=False),
    Column("documento_hash", String(64), unique=True),   # HMAC do CPF/CNPJ: compara sem guardar o número
    Column("documento_mascarado", String(20)),
    Column("criado_por", Integer, ForeignKey("usuarios.id"), nullable=False),
    Column("criado_em", DateTime(timezone=True), nullable=False),
)

# Conta creditada de um fornecedor. A confiança vale para o par, nunca para a conta sozinha:
# a mesma conta de um intermediador de pagamentos serve a muitas empresas, inclusive golpistas.
destinos = Table(
    "destinos", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("fornecedor_id", Integer, ForeignKey("fornecedores.id"), nullable=False),
    Column("chave", String(30), nullable=False, index=True),
    Column("rotulo", String(120), nullable=False),
    Column("situacao", String(10), nullable=False),      # PENDENTE CONFIAVEL RECUSADO
    Column("como_confirmou", String(500), nullable=False),  # mascarado
    Column("proposto_por", Integer, ForeignKey("usuarios.id"), nullable=False),
    Column("proposto_em", DateTime(timezone=True), nullable=False),
    Column("decidido_por", Integer, ForeignKey("usuarios.id")),
    Column("decidido_em", DateTime(timezone=True)),
    UniqueConstraint("fornecedor_id", "chave"),
)

bloqueios = Table(
    "bloqueios", metadata,
    Column("chave", String(30), primary_key=True),
    Column("rotulo", String(120), nullable=False),
    Column("motivo", String(500), nullable=False),       # mascarado
    Column("por", Integer, ForeignKey("usuarios.id"), nullable=False),
    Column("em", DateTime(timezone=True), nullable=False),
)

analises = Table(
    "analises", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("fornecedor_id", Integer, ForeignKey("fornecedores.id"), index=True),
    Column("chave", String(30), nullable=False, index=True),
    Column("rotulo", String(120), nullable=False),
    Column("identificado", Boolean, nullable=False),
    Column("documento_hash", String(64), index=True),    # beneficiário impresso no boleto
    Column("sinais", JSON, nullable=False),              # achados no arquivo
)

aprovacoes = Table(
    "aprovacoes", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("usuario_id", Integer, ForeignKey("usuarios.id"), primary_key=True),
    Column("em", DateTime(timezone=True), nullable=False),
)

conferencias_banco = Table(  # o que o app do banco mostrou bateu com o cadastro
    "conferencias_banco", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("por", Integer, ForeignKey("usuarios.id"), nullable=False),
    Column("em", DateTime(timezone=True), nullable=False),
)

# ------------------------------------------------------------ IA local e aprendizado
# Só informam: não entram no selo do boleto nem liberam nada.

leituras_ia = Table(
    "leituras_ia", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("situacao", String(10), nullable=False),      # PRONTA | FALHA
    Column("tentativas", Integer, nullable=False),
    Column("beneficiario", String(80), nullable=False, default=""),  # todos conferidos contra o texto
    Column("descricao", String(160), nullable=False, default=""),
    Column("pressao", String(200), nullable=False, default=""),      # trecho que tenta desviar o pagamento
    Column("categoria", String(40)),
    Column("em", DateTime(timezone=True), nullable=False),
)

andamentos = Table(  # passo da leitura em curso, só para mostrar na tela
    "andamentos", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("etapa", String(12), nullable=False),
    Column("pagina", Integer, nullable=False, default=0),
    Column("desde", DateTime(timezone=True), nullable=False),
)

correcoes = Table(  # categoria informada por uma pessoa
    "correcoes", metadata,
    Column("documento_id", String(36), ForeignKey("documentos.id"), primary_key=True),
    Column("categoria", String(40), nullable=False),
    Column("por", Integer, ForeignKey("usuarios.id"), nullable=False),
    Column("em", DateTime(timezone=True), nullable=False),
)

integracoes = Table(
    "integracoes", metadata,
    Column("nome", String(20), primary_key=True),
    Column("url", String(500), nullable=False),          # contém a senha do webhook: nunca exibir nem registrar
    Column("painel_url", String(200), nullable=False),
    Column("por", Integer, ForeignKey("usuarios.id"), nullable=False),
    Column("em", DateTime(timezone=True), nullable=False),
)

# Auditoria só aceita INSERT, também para quem acessa o banco por fora da aplicação.
for _ddl in (
    """CREATE OR REPLACE FUNCTION auditoria_imutavel() RETURNS trigger AS $$
       BEGIN RAISE EXCEPTION 'auditoria é somente inserção'; END $$ LANGUAGE plpgsql""",
    """CREATE TRIGGER auditoria_imutavel BEFORE UPDATE OR DELETE OR TRUNCATE ON auditoria
       FOR EACH STATEMENT EXECUTE FUNCTION auditoria_imutavel()""",
):
    event.listen(auditoria, "after_create", DDL(_ddl).execute_if(dialect="postgresql"))
for _op in ("UPDATE", "DELETE"):
    event.listen(auditoria, "after_create", DDL(
        f"CREATE TRIGGER auditoria_sem_{_op.lower()} BEFORE {_op} ON auditoria "
        "BEGIN SELECT RAISE(ABORT, 'auditoria é somente inserção'); END").execute_if(dialect="sqlite"))


def agora() -> datetime:
    return datetime.now(timezone.utc)


def conectar(cfg: Config) -> Engine:
    return create_engine(cfg.database_url, pool_pre_ping=True)


def travar(conn: Connection) -> None:
    """Serializa até o fim da transação quem grava auditoria ou procura duplicidade."""
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(727001)"))


# ------------------------------------------------------------ auditoria

GENESIS = "0" * 64


def _hash(cfg: Config, anterior: str, momento: str, documento_id: str | None, evento: str, detalhes: str) -> str:
    msg = json.dumps([anterior, momento, documento_id, evento, detalhes], ensure_ascii=False)
    return hmac.new(cfg.auditoria_chave.get_secret_value().encode(), msg.encode(), hashlib.sha256).hexdigest()


def auditar(conn: Connection, cfg: Config, evento: str, documento_id: str | None, **detalhes: Any) -> None:
    """Grava na mesma transação do fato auditado: ou os dois persistem, ou nenhum."""
    travar(conn)
    anterior = conn.scalar(select(auditoria.c.hash).order_by(auditoria.c.id.desc()).limit(1)) or GENESIS
    momento = agora().isoformat()
    corpo = json.dumps(mascarar(detalhes), ensure_ascii=False, sort_keys=True)
    conn.execute(insert(auditoria).values(
        momento=momento, documento_id=documento_id, evento=evento, detalhes=corpo, hash_anterior=anterior,
        hash=_hash(cfg, anterior, momento, documento_id, evento, corpo)))


def registro_autentico(cfg: Config, r) -> bool:
    return hmac.compare_digest(r.hash, _hash(cfg, r.hash_anterior, r.momento, r.documento_id, r.evento, r.detalhes))


def _arquivo_ancoras(cfg: Config) -> Path:
    return cfg.dados_dir / "seguranca" / "ancoras.log"


def _ultima_ancora(cfg: Config) -> tuple[int, str] | None:
    try:
        total, resumo = _arquivo_ancoras(cfg).read_text().splitlines()[-1].split()[1:3]
        return int(total), resumo
    except FileNotFoundError:
        return None
    except (IndexError, ValueError):
        return -1, ""  # arquivo estragado: nunca confere


def ancorar(cfg: Config, total: int, ultimo_hash: str) -> None:
    """Cópia do fim da cadeia fora do banco: revela quem apagar os últimos registros."""
    if _ultima_ancora(cfg) == (total, ultimo_hash) or not total:
        return
    arq = _arquivo_ancoras(cfg)
    arq.parent.mkdir(mode=0o700, exist_ok=True)
    with arq.open("a") as f:
        f.write(f"{agora().isoformat()} {total} {ultimo_hash}\n")


def verificar_auditoria(conn: Connection, cfg: Config) -> dict[str, Any]:
    """Recalcula a cadeia e confronta com a última âncora gravada em disco."""
    ancora = _ultima_ancora(cfg)  # lida antes: o banco nunca pode estar atrás dela
    anterior, total, ancorado = GENESIS, 0, ancora is None
    for r in conn.execute(select(auditoria).order_by(auditoria.c.id)):
        if r.hash_anterior != anterior or not registro_autentico(cfg, r):
            return {"integra": False, "total": total, "primeiro_registro_invalido": r.id}
        anterior, total = r.hash, total + 1
        ancorado = ancorado or (total, anterior) == ancora
    if not ancorado:
        return {"integra": False, "total": total, "motivo": "registros apagados ou substituídos desde a última âncora"}
    return {"integra": True, "total": total, "ultimo_hash": anterior}


def contar(conn: Connection, consulta) -> int:
    return conn.scalar(select(func.count()).select_from(consulta.subquery())) or 0


def migrar(cfg: Config) -> None:
    """Cria as tabelas que faltam. Na primeira vez, põe selo no que já existia."""
    from . import selos
    eng = conectar(cfg)
    metadata.create_all(eng)
    with eng.begin() as c:
        travar(c)
        if c.scalar(select(auditoria.c.id).where(auditoria.c.evento == "PROTECAO_ATIVADA").limit(1)):
            return  # só uma vez: senão, bastaria rodar de novo para legitimar uma alteração
        if not verificar_auditoria(c, cfg)["integra"]:
            raise SystemExit("A auditoria não confere: o sistema não vai certificar dados possivelmente alterados")
        for doc_id, estado in selos.estados_boletos(c).items():
            auditar(c, cfg, "SELADO", doc_id, selo=selos.selo(cfg, doc_id, estado))
        for uid in c.scalars(select(usuarios.c.id)).all():
            auditar(c, cfg, "SELADO", f"usuario:{uid}", selo=selos.selo_usuario(c, cfg, uid))
        auditar(c, cfg, "PROTECAO_ATIVADA", None)


if __name__ == "__main__":  # serviço "migrar" do compose
    migrar(Config())
