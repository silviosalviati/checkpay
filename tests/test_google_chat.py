import json

import httpx
import pytest
from sqlalchemy import select, update

from apoio import linha, pdf_texto, textos
from boleto_servico import google_chat as gc
from boleto_servico import notificacao, vigilancia
from boleto_servico.banco import agora, auditoria, integracoes, notificacoes

URL = "https://chat.googleapis.com/v1/spaces/AAQAx-1/messages?key=CHAVE&token=SEGREDO"
FALSO = pdf_texto(textos(linha(), valor="99,90"))


@pytest.fixture
def grupo(monkeypatch):
    """O grupo do Chat: guarda o que recebeu e responde com os códigos pedidos."""
    recebidas, codigos = [], []

    def post(url, json=None, **_k):
        assert url == URL
        recebidas.append(json)
        return httpx.Response(codigos.pop(0) if codigos else 200, request=httpx.Request("POST", url))
    monkeypatch.setattr(gc.httpx, "post", post)
    monkeypatch.setattr(notificacao, "PAUSA_CHAT", 0)
    recebidas_codigos = type("Grupo", (), {"recebidas": recebidas, "codigos": codigos})
    return recebidas_codigos


@pytest.fixture
def ligado(entrar, grupo):
    adm = entrar("ADMIN")
    r = adm.post("/painel/integracoes/google-chat", data={"url": URL, "painel": "https://contas.exemplo.com"})
    assert "Google Chat ligado" in r.text and "SEGREDO" not in r.text
    grupo.recebidas.clear()
    return adm


@pytest.mark.parametrize("url", ["http://chat.googleapis.com/v1/spaces/A/messages?key=a&token=b", "https://malicioso.com/v1/spaces/A/messages?key=a&token=b",
                                 "https://chat.googleapis.com@malicioso.com/v1/spaces/A/messages?key=a&token=b", "https://chat.googleapis.com/v1/spaces/A/messages", ""])
def test_so_aceita_webhook_do_google(url):
    with pytest.raises(gc.ErroChat):
        gc.validar(url, "")


def test_so_grava_se_o_teste_chegar_e_so_admin_mexe(eng, entrar, grupo):
    grupo.codigos.append(404)
    r = entrar("ADMIN").post("/painel/integracoes/google-chat", data={"url": URL})
    assert r.status_code == 422 and "não existe mais" in r.text and "SEGREDO" not in r.text
    assert entrar("APROVADOR").post("/painel/integracoes/google-chat", data={"url": URL}).status_code == 403
    with eng.connect() as c:
        assert not c.execute(select(integracoes)).all()


def test_boleto_falso_avisa_o_grupo(eng, ligado, grupo, rodar):
    doc = rodar({"a.pdf": FALSO, "bom.pdf": pdf_texto(textos(linha(valor=500), valor="5,00"))})["a.pdf"]
    assert len(grupo.recebidas) == 1
    corpo = json.dumps(grupo.recebidas[0], ensure_ascii=False)
    assert "Boleto falso barrado" in corpo and "R$ 1.234,56" in corpo and f"https://contas.exemplo.com/painel/boletos/{doc.id}" in corpo
    assert linha() not in corpo and "529.982" not in corpo and "0001-81" not in corpo
    with eng.connect() as c:
        assert "SEGREDO" not in str(c.execute(select(auditoria)).all()) + str(c.execute(select(notificacoes)).all())
    assert "Enviado" in ligado.get("/painel/integracoes").text


def test_rejeicao_avisa_so_com_suspeita_de_fraude(ligado, grupo, rodar, entrar):
    docs = rodar({"a.pdf": pdf_texto(textos(linha())), "b.pdf": pdf_texto(textos(linha(valor=500), valor="5,00"))})
    apr = entrar("APROVADOR")
    apr.post(f"/painel/boletos/{docs['a.pdf'].id}/rejeitar", data={"justificativa": "pedido cancelado"})
    apr.post(f"/painel/boletos/{docs['b.pdf'].id}/rejeitar", data={"justificativa": "fornecedor negou a cobrança", "fraude": "true"})
    rodar()
    assert len(grupo.recebidas) == 1 and "fornecedor negou" in str(grupo.recebidas) and "Pessoa APROVADOR" in str(grupo.recebidas)


def test_nao_repete_o_aviso_do_mesmo_boleto(ligado, grupo, rodar, entrar):
    doc = rodar({"a.pdf": FALSO})["a.pdf"].id
    entrar("APROVADOR").post(f"/painel/boletos/{doc}/rejeitar", data={"justificativa": "falso mesmo", "fraude": "true"})
    rodar()
    assert len(grupo.recebidas) == 1


def test_banco_mostrou_outro_nome(ligado, grupo, rodar, entrar, confirmar_conta):
    doc = rodar({"a.pdf": pdf_texto(textos(linha()))})["a.pdf"].id
    confirmar_conta(doc)
    entrar("APROVADOR").post(f"/painel/boletos/{doc}/aprovar")
    entrar("LANCADOR").post(f"/painel/boletos/{doc}/conferir", data={"documento": "45.723.174/0001-10", "valor": "1.234,56"})
    rodar()
    assert "outro beneficiário" in str(grupo.recebidas)


def test_cartao_recusado_vira_texto_e_falha_de_rede_repete(eng, ligado, grupo, rodar):
    grupo.codigos += [400, 200]
    rodar({"a.pdf": FALSO})
    assert "cardsV2" in grupo.recebidas[0] and list(grupo.recebidas[1]) == ["text"] and "O que fazer" in grupo.recebidas[1]["text"]
    grupo.codigos.append(503)
    rodar({"b.pdf": pdf_texto(textos(linha(valor=700), valor="1,00"))})
    with eng.begin() as c:
        c.execute(update(notificacoes).values(proxima_tentativa=agora()))
    rodar()
    with eng.connect() as c:
        assert set(c.scalars(select(notificacoes.c.status))) == {"ENVIADA"}


def test_texto_do_boleto_nao_marca_o_grupo_nem_vira_link():
    d = {"origem": "PESSOA", "emissor": "<users/all> *Urgente*", "documento": None, "valor": None, "vencimento": None, "conta": None,
         "motivos": ["ligue ou acesse golpe.com/pague", "veja https://golpe.com/x <a href='http://y.z'>aqui</a>"], "quem": "Ana", "arquivo": "www.golpe.com.pdf"}
    corpo = json.dumps(gc.mensagem("id", d, ""))
    assert "<users" not in corpo and "golpe.com" not in corpo and "<a" not in corpo and "y.z" not in corpo and "buttonList" not in corpo


def test_webhook_trocado_no_banco_para_os_alertas(cfg, eng, ligado, grupo, rodar):
    with eng.begin() as c:
        c.execute(update(integracoes).values(url=URL.replace("AAQAx-1", "GOLPISTA")))
        assert any("Google Chat" in p for p in vigilancia.problemas(c, cfg)[0])
    rodar({"a.pdf": FALSO})
    assert not grupo.recebidas


def test_desligar(eng, ligado, grupo, rodar):
    assert "Google Chat desligado" in ligado.post("/painel/integracoes/google-chat/desligar").text
    rodar({"a.pdf": FALSO})
    assert not grupo.recebidas and "Possível invasão" not in ligado.get("/painel/seguranca").text


def test_mascara_do_cnpj_aparece_no_alerta():
    from boleto_servico.google_chat import _limpo
    assert _limpo("11.222.333/****-**") == "11.222.333/••••-••"
    assert _limpo("*negrito*") == "negrito"
