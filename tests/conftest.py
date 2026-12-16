from datetime import date
from decimal import Decimal

import pytest

from boleto_validator.codigos import barras_bancario_para_linha, montar_barras_bancario
from boleto_validator.vencimento import data_para_fator

HOJE = date(2026, 12, 14)
VENC = date(2026, 12, 20)
CNPJ_OK = "11.222.333/0001-81"
CNPJ_OUTRO = "45.723.174/0001-10"


@pytest.fixture
def hoje():
    return HOJE


@pytest.fixture
def barras_ok():
    # Itaú, R$ 1.234,56, vencimento 20/12/2026 (ciclo 2 do fator)
    return montar_barras_bancario("341", data_para_fator(VENC), 123456, "1090000123456789012345678")


@pytest.fixture
def linha_ok(barras_ok):
    return barras_bancario_para_linha(barras_ok)


@pytest.fixture
def ref_ok():
    from boleto_validator import Referencia
    return Referencia(documento_beneficiario=CNPJ_OK, nome_beneficiario="Fornecedor Exemplo Ltda",
                      valor=Decimal("1234.56"), vencimento=VENC, banco="341")


# ---------------------------------------------------------------- serviço

@pytest.fixture
def cfg(tmp_path, monkeypatch):
    from boleto_servico import worker
    from boleto_servico.config import Config
    monkeypatch.setattr(Config, "hoje", lambda self: HOJE)
    monkeypatch.setattr(worker, "BATIMENTO", tmp_path / "vivo")
    c = Config(database_url=f"sqlite:///{tmp_path}/t.db", auditoria_chave="chave-auditoria-teste",
               api_key="chave-api-de-teste", dados_dir=tmp_path / "dados",
               carencia_horas=0)
    c.criar_pastas()
    return c


@pytest.fixture
def eng(cfg):
    from boleto_servico.banco import conectar, metadata
    e = conectar(cfg)
    metadata.create_all(e)
    yield e
    e.dispose()


@pytest.fixture
def sem_ocr(monkeypatch):
    """OCR que não lê nada: testa o fluxo sem depender do Tesseract."""
    import pytesseract
    monkeypatch.setattr(pytesseract, "image_to_string", lambda *a, **k: "")


@pytest.fixture
def rodar(cfg, eng):
    """Deposita arquivos na pasta, roda o worker e devolve os documentos por nome."""
    from sqlalchemy import select

    from boleto_servico.banco import documentos
    from boleto_servico.worker import Worker
    w = Worker(cfg, eng)

    def _rodar(arquivos=None, ciclos=2):
        for nome, conteudo in (arquivos or {}).items():
            (cfg.entrada / nome).write_bytes(conteudo)
        for _ in range(ciclos):
            w.ciclo()
        with eng.connect() as c:
            return {d.nome_arquivo: d for d in c.execute(select(documentos))}
    return _rodar


# ---------------------------------------------------------------- painel

SENHA = "senha-de-teste-123"
ORIGEM = {"Origin": "http://testserver"}


@pytest.fixture
def app(cfg, eng):
    from boleto_servico.api import criar_app
    return criar_app(cfg)


@pytest.fixture
def entrar(app, cfg, eng):
    """Cliente já autenticado; cria o usuário com o perfil pedido."""
    from fastapi.testclient import TestClient

    from boleto_servico import usuarios as us

    def _entrar(perfil, email=None):
        email = email or f"{perfil.lower()}@exemplo.com"
        uid = us.criar(eng, cfg, email, f"Pessoa {perfil}", perfil, SENHA, False, None)
        c = TestClient(app, headers=ORIGEM)
        assert c.post("/painel/entrar", data={"email": email, "senha": SENHA}).url.path == "/painel"
        c.uid = uid
        return c
    return _entrar


@pytest.fixture
def confirmar_conta(cfg, eng):
    """Cadastra e confirma a conta do boleto, com duas pessoas criadas para isso."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from boleto_servico import antifraude as af
    from boleto_servico import usuarios as us
    from boleto_servico.banco import analises, destinos

    ids = {}

    def _confirmar(doc, documento="11.222.333/0001-81", nome="Fornecedor Exemplo"):
        if not ids:
            for p in ("LANCADOR", "APROVADOR"):
                ids[p] = SimpleNamespace(perfil=p, id=us.criar(eng, cfg, f"cadastro-{p}@x.com", f"Cadastro {p}", p, SENHA, False, None))
        af.propor_conta(eng, cfg, ids["LANCADOR"], doc, nome, documento, "telefone que consta no contrato")
        with eng.connect() as c:
            d = c.execute(select(destinos.c.id, destinos.c.situacao).join(analises, (
                analises.c.chave == destinos.c.chave) & (analises.c.fornecedor_id == destinos.c.fornecedor_id))
                .where(analises.c.documento_id == doc)).one()
        if d.situacao == "PENDENTE":
            af.decidir_conta(eng, cfg, ids["APROVADOR"], d.id, True)
    return _confirmar
