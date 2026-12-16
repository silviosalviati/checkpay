"""API HTTP: uvicorn boleto_servico.api:criar_app --factory"""
from __future__ import annotations

import json
import secrets
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.security import APIKeyHeader
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from . import NOME, contas_a_pagar, veredito
from .banco import conectar, contar, documentos
from .config import Config
from .lgpd import configurar_logs
from .painel import instalar_painel
from .processamento import ReferenciaEntrada
from .recebimento import EnvioRecusado, receber

_cabecalho = APIKeyHeader(name="X-API-Key", auto_error=False)


def _autenticar(request: Request, chave: Annotated[str | None, Depends(_cabecalho)]) -> None:
    esperada = request.app.state.cfg.api_key.get_secret_value()
    if not secrets.compare_digest((chave or "").encode(), esperada.encode()):
        raise HTTPException(401, "Chave de API ausente ou inválida")


publico = APIRouter()
privado = APIRouter(dependencies=[Depends(_autenticar)])

Status = Literal["PENDENTE", "PROCESSANDO", "VALIDO", "REVISAR", "INVALIDO", "NAO_LIDO", "ERRO"]
Limite = Annotated[int, Query(ge=1, le=200)]
Deslocamento = Annotated[int, Query(ge=0)]


@publico.get("/saude")
def saude(request: Request) -> dict[str, str]:
    try:
        with request.app.state.eng.connect() as c:
            c.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(503, "Banco de dados indisponível")
    return {"status": "ok"}


@privado.post("/boletos", status_code=202)
def enviar(request: Request, arquivo: Annotated[UploadFile, File(description="PDF, PNG, JPEG ou TIFF")],
           referencia: Annotated[str | None, Form(description="JSON com os dados esperados")] = None) -> dict[str, str]:
    """Coloca o arquivo na pasta monitorada. Consulte o resultado em GET /boletos/{id}."""
    e = request.app.state
    if referencia:
        try:
            ReferenciaEntrada.model_validate_json(referencia)
        except ValidationError as exc:  # sem ecoar o conteúdo, que pode ter CPF/CNPJ
            raise HTTPException(422, json.loads(exc.json(include_input=False, include_url=False, include_context=False)))
    try:
        doc_id = receber(e.eng, e.cfg, arquivo.filename, arquivo.file, referencia)
    except EnvioRecusado as exc:
        raise HTTPException(exc.codigo, str(exc))
    return {"id": doc_id, "status": "PENDENTE"}


@privado.get("/boletos")
def listar(request: Request, status: Status | None = None, limite: Limite = 50,
           deslocamento: Deslocamento = 0) -> dict[str, Any]:
    d = documentos.c
    q = select(d.id, d.nome_arquivo, d.origem, d.status, d.criado_em, d.concluido_em)
    if status:
        q = q.where(d.status == status)
    with request.app.state.eng.connect() as c:
        itens = c.execute(q.order_by(d.criado_em.desc(), d.id).limit(limite).offset(deslocamento)).mappings().all()
        return {"total": contar(c, q), "itens": [dict(i) for i in itens]}


@privado.get("/boletos/{doc_id}")
def detalhar(request: Request, doc_id: uuid.UUID) -> dict[str, Any]:
    with request.app.state.eng.connect() as c:
        doc = c.execute(select(documentos).where(documentos.c.id == str(doc_id))).mappings().first()
        if not doc:
            raise HTTPException(404, "Documento não encontrado")
        item = contas_a_pagar.carregar(c, request.app.state.cfg, str(doc_id))
    return {**doc, "veredito": veredito.julgar(item).to_dict(), "conta_creditada": item.doc.rotulo,
            "leitura_ia": {"beneficiario": item.doc.ia_beneficiario, "descricao": item.doc.ia_descricao,
                           "categoria": item.doc.correcao or item.doc.ia_categoria, "alerta": item.doc.ia_pressao}
            if item.doc.ia_situacao == "PRONTA" else None}


def criar_app(cfg: Config | None = None) -> FastAPI:
    configurar_logs()
    cfg = cfg or Config()
    if not cfg.api_key:
        raise RuntimeError("Defina API_KEY (mínimo de 16 caracteres)")
    cfg.criar_pastas()
    app = FastAPI(title=" ".join(NOME), version="0.9.1")
    app.state.cfg, app.state.eng = cfg, conectar(cfg)
    app.include_router(publico)
    app.include_router(privado)
    instalar_painel(app)
    return app
