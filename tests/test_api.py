import json

import pytest
from fastapi.testclient import TestClient

from apoio import linha, pdf_texto, textos
from boleto_servico.api import criar_app

H = {"X-API-Key": "chave-api-de-teste"}


@pytest.fixture
def api(cfg, eng):
    with TestClient(criar_app(cfg)) as c:
        yield c


def _enviar(api, nome="b.pdf", conteudo=None, **data):
    return api.post("/boletos", headers=H, data=data,
                    files={"arquivo": (nome, conteudo or pdf_texto(textos(linha())))})


@pytest.mark.parametrize("rota", ["/boletos", "/boletos/3f2b8c1e-1234-4abc-9def-a12345678901"])
@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "errada"}])
def test_exige_chave(api, rota, headers):
    assert api.get(rota, headers=headers).status_code == 401


def test_envio_sem_chave(api, cfg):
    assert api.post("/boletos", files={"arquivo": ("b.pdf", b"x")}).status_code == 401
    assert not list(cfg.entrada.iterdir())


def test_nao_sobe_sem_chave(cfg):
    with pytest.raises(RuntimeError, match="API_KEY"):
        criar_app(cfg.model_copy(update={"api_key": None}))


def test_saude(api):
    assert api.get("/saude").json() == {"status": "ok"}


def test_envio_ate_resultado(api, rodar):
    r = _enviar(api, "boleto_52998224725.pdf", referencia='{"valor": "10.00"}')
    assert r.status_code == 202
    url = f"/boletos/{r.json()['id']}"
    assert api.get(url, headers=H).json()["status"] == "PENDENTE"
    rodar()
    d = api.get(url, headers=H).json()
    assert (d["status"], d["origem"], d["linha_digitavel"]) == ("INVALIDO", "API", linha())
    assert "52998224725" not in json.dumps(d)

    lista = api.get("/boletos", headers=H, params={"status": "INVALIDO"}).json()
    assert lista["total"] == 1 and lista["itens"][0]["id"] == d["id"]
    assert api.get("/boletos", headers=H, params={"status": "VALIDO"}).json()["total"] == 0


def test_envios_recusados(api, cfg):
    assert _enviar(api, "b.exe").status_code == 415
    r = _enviar(api, referencia='{"documento_beneficiario": "529.982.247-24"}')
    assert r.status_code == 422 and "529" not in r.text
    cfg.max_arquivo_mb = 0
    assert _enviar(api).status_code == 413
    assert not list(cfg.entrada.iterdir())


def test_nao_encontrado(api):
    assert api.get("/boletos/3f2b8c1e-1234-4abc-9def-a12345678901", headers=H).status_code == 404
