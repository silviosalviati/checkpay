"""Regras do serviço: leitura + motor determinístico -> status, auditoria e alerta de fraude."""
from __future__ import annotations

import hashlib
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from sqlalchemy import Engine, insert, select, update

from boleto_validator import Referencia, Status, validar
from boleto_validator.documentos import documento_valido, mascarar_documento

from . import andamento, antifraude, contas_a_pagar, extracao, google_chat, veredito
from .banco import STATUS_FINAIS, agora, auditar, contas, documentos, travar
from .config import Config
from .lgpd import mascarar
from .selos import boleto_integro, selo_boleto

log = logging.getLogger(__name__)


class ReferenciaEntrada(BaseModel):
    """Dados esperados. Campo desconhecido é erro: um nome digitado errado desligaria a checagem."""
    model_config = ConfigDict(extra="forbid")

    documento_beneficiario: str | None = None
    nome_beneficiario: str | None = None
    valor: Decimal | None = None
    vencimento: date | None = None
    banco: str | None = Field(default=None, pattern=r"^\d{1,3}$")
    tolerancia_valor: Decimal = Field(default=Decimal("0.00"), ge=0)
    senha_pdf: SecretStr | None = None  # só abre o arquivo; não vai para o motor nem é gravada

    @field_validator("documento_beneficiario")
    @classmethod
    def _documento(cls, v: str | None) -> str | None:
        if v is not None and not documento_valido(v):
            raise ValueError("CPF/CNPJ inválido")
        return v

    def para_motor(self) -> Referencia:
        return Referencia(**self.model_dump(exclude={"senha_pdf"}))

    def tem_dados_esperados(self) -> bool:
        return any((self.documento_beneficiario, self.nome_beneficiario, self.valor is not None,
                    self.vencimento, self.banco))


Avaliacao = tuple[str, str | None, dict[str, Any], dict[str, Any] | None]


def avaliar(caminho: Path, arquivo_ref: Path | None, cfg: Config, passo=lambda etapa, pagina=0: None) -> Avaliacao:
    """Retorna (status, linha digitável, relatório mascarado, análise antifraude)."""
    avisos: list[str] = []
    ref = None
    passo("ABRINDO")
    if arquivo_ref:
        try:
            ref = ReferenciaEntrada.model_validate_json(arquivo_ref.read_bytes())
        except ValidationError:
            avisos.append("Arquivo de referência inválido: dados esperados NÃO foram conferidos")

    try:
        senha = ref.senha_pdf.get_secret_value() if ref and ref.senha_pdf else None
        leitura = extracao.extrair(caminho, cfg, senha, lambda n: passo("IMAGEM", n))
    except extracao.ErroExtracao as exc:
        return "ERRO", None, {"avisos": [*avisos, str(exc)]}, None
    avisos += leitura.avisos
    if not leitura.linha:
        return "NAO_LIDO", None, {"avisos": [*avisos, "Nenhuma linha digitável encontrada. Veja se o arquivo é mesmo o boleto: "
                                                         "pode ser só a fatura, um aviso de débito automático ou um comprovante"]}, None

    passo("CONFERINDO")
    hoje = cfg.hoje()
    motor_ref = ref.para_motor() if ref else None
    # 1ª passada decodifica a linha; com valor e vencimento, localiza os campos impressos.
    dec = validar(extracao.DadosBoleto(leitura.linha), hoje=hoje).dados_decodificados
    indicios = extracao.colher_indicios(caminho, cfg, senha)
    dados = extracao.dados_do_boleto(leitura, dec.get("valor"), dec.get("vencimento"),
                                     ref.documento_beneficiario if ref else None, indicios.codigos)
    res = validar(dados, motor_ref, hoje)

    # O texto de nome não é extraído; o motor ignoraria a conferência em silêncio.
    if ref and ref.nome_beneficiario and not ref.documento_beneficiario:
        avisos.append("Nome do beneficiário não é lido do documento: informe o CPF/CNPJ na referência")

    status = res.status
    if avisos and status == Status.VALIDO:
        status = Status.REVISAR
    rel = res.to_dict()
    del rel["linha_digitavel"], rel["status"]  # colunas próprias
    rel |= {
        "origem_leitura": leitura.origem,
        "barras_lidas": bool(indicios.codigos),
        "referencia_conferida": ref is not None and ref.tem_dados_esperados(),
        "impresso": {
            "documento_beneficiario": mascarar_documento(dados.documento_beneficiario),
            "valor": str(dados.valor_impresso) if dados.valor_impresso is not None else None,
            "vencimento": str(dados.vencimento_impresso) if dados.vencimento_impresso else None,
        },
        "avisos": avisos,
    }
    passo("GOLPES")
    analise = antifraude.analisar(cfg, res.codigo_barras, dados.documento_beneficiario, indicios)
    return status.value, res.linha_digitavel or leitura.linha, mascarar(rel), analise


def registrar(eng: Engine, cfg: Config, doc_id: str, nome: str, origem: str, usuario_id: int | None = None) -> None:
    nome = mascarar(nome)[:255]
    with eng.begin() as c:
        c.execute(insert(documentos).values(id=doc_id, nome_arquivo=nome, origem=origem, status="PENDENTE",
                                            tentativas=0, criado_em=agora()))
        if usuario_id is not None:
            c.execute(insert(contas).values(documento_id=doc_id, situacao="AGUARDANDO", enviado_por=usuario_id))
        auditar(c, cfg, "RECEBIDO", doc_id, arquivo=nome, origem=origem, usuario=usuario_id,
                selo=selo_boleto(c, cfg, doc_id))


def processar(eng: Engine, cfg: Config, doc_id: str, caminho: Path, arquivo_ref: Path | None) -> str:
    """Processa e conclui. Reexecutável: documento já concluído só devolve o status."""
    with eng.begin() as c:
        doc = c.execute(select(documentos).where(documentos.c.id == doc_id)).one()
        if doc.status in STATUS_FINAIS:
            return doc.status
        # Persistida antes do OCR: conta também a tentativa que derruba o processo.
        c.execute(update(documentos).where(documentos.c.id == doc_id)
                  .values(status="PROCESSANDO", tentativas=doc.tentativas + 1))

    if doc.tentativas >= cfg.max_tentativas:
        status, linha, rel, analise = "ERRO", None, {"avisos": [f"Falha interna após {doc.tentativas} tentativas"]}, None
    else:
        status, linha, rel, analise = avaliar(
            caminho, arquivo_ref, cfg, lambda etapa, pagina=0: andamento.marcar(eng, doc_id, etapa, pagina))
    with caminho.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()

    with eng.begin() as c:
        travar(c)  # dois workers com o mesmo boleto: o segundo enxerga o primeiro
        if not boleto_integro(c, cfg, doc_id):
            status, linha, analise = "ERRO", None, None
            rel = {"avisos": ["O registro foi alterado fora do sistema enquanto o boleto era lido"]}
        if linha:
            anterior = c.scalar(select(documentos.c.id).where(
                documentos.c.linha_digitavel == linha, documentos.c.id != doc_id,
                documentos.c.status.in_(("VALIDO", "REVISAR")))  # bloqueado não é pagável: não há duplicidade
                .order_by(documentos.c.criado_em).limit(1))
            if anterior:
                rel["avisos"].append(f"Boleto já recebido no documento {anterior}: risco de pagamento em duplicidade")
                rel["duplicado_de"] = anterior
                status = "REVISAR" if status == "VALIDO" else status
        c.execute(update(documentos).where(documentos.c.id == doc_id).values(
            status=status, linha_digitavel=linha, relatorio=rel, sha256=sha, concluido_em=agora()))
        andamento.limpar(c, doc_id)
        alertas = antifraude.gravar_analise(c, cfg, doc_id, analise) if analise else []
        auditar(c, cfg, "CONCLUIDO", doc_id, status=status, sha256=sha, origem_leitura=rel.get("origem_leitura"),
                divergencias=[f"{d['severidade']}:{d['campo']}" for d in rel.get("divergencias", [])],
                avisos=rel["avisos"], alertas=alertas, selo=selo_boleto(c, cfg, doc_id))
        item = contas_a_pagar.carregar(c, cfg, doc_id)
        resposta = veredito.julgar(item)
        if resposta.resultado == "FALSO":
            google_chat.avisar(c, cfg, item, "SISTEMA", resposta.motivos)
    log.info("documento=%s status=%s", doc_id, status)
    return status
