import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from conftest import ORIGEM, SENHA

from apoio import em_bytes, imagem, linha, pdf_texto, textos
from boleto_servico import usuarios as us
from boleto_servico.banco import agora, auditoria, contas, documentos, sessoes
from boleto_servico.banco import usuarios as tab

@pytest.fixture
def boleto(rodar, confirmar_conta):
    """Processa um boleto pela pasta, confirma a conta creditada e devolve o id."""
    def _boleto(nome="b.pdf", conteudo=None):
        d = rodar({nome: conteudo or pdf_texto(textos(linha()))})[nome]
        if d.status in ("VALIDO", "REVISAR"):
            confirmar_conta(d.id)
        return d.id
    return _boleto


def _agir(c, doc, acao, justificativa=""):
    return c.post(f"/painel/boletos/{doc}/{acao}", data={"justificativa": justificativa})


def _pagar(c, doc, valor="1.234,56"):
    r = c.post(f"/painel/boletos/{doc}/conferir", data={"documento": "11.222.333/0001-81", "valor": valor})
    assert r.status_code == 200, r.text
    return _agir(c, doc, "pagar")


# ---------------------------------------------------------------- acesso

@pytest.mark.parametrize("rota", ["/", "/painel", "/painel/enviar", "/painel/usuarios",
                                  "/painel/boletos/3f2b8c1e-1234-4abc-9def-a12345678901",
                                  "/painel/boletos/3f2b8c1e-1234-4abc-9def-a12345678901/pagina/1"])
def test_exige_login(app, rota):
    assert TestClient(app).get(rota).url.path == "/painel/entrar"


def test_login_errado_bloqueia_apos_cinco_falhas(app, cfg, eng, entrar):
    entrar("ADMIN")
    c = TestClient(app, headers=ORIGEM)
    dados = {"email": "admin@exemplo.com", "senha": "errada"}
    respostas = {c.post("/painel/entrar", data=dados).text.replace("admin@", "x@") for _ in range(5)}
    respostas.add(c.post("/painel/entrar", data={**dados, "email": "x@exemplo.com"}).text)
    assert len(respostas) == 1  # não revela se o e-mail existe
    assert c.post("/painel/entrar", data={**dados, "senha": SENHA}).status_code == 401
    with eng.begin() as con:
        con.execute(update(tab).values(bloqueado_ate=agora() - timedelta(minutes=1)))
    assert c.post("/painel/entrar", data={**dados, "senha": SENHA}).url.path == "/painel"


def test_cookie_protegido_e_token_so_em_hash(app, cfg, eng, entrar):
    c = entrar("ADMIN")
    r = TestClient(app, headers=ORIGEM).post("/painel/entrar", follow_redirects=False,
                                             data={"email": "admin@exemplo.com", "senha": SENHA})
    assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=strict" in r.headers["set-cookie"]
    with eng.connect() as con:
        assert c.cookies["sessao"] not in str(con.execute(select(sessoes)).all())


def test_sair_e_expiracao_encerram_sessao(app, cfg, eng, entrar):
    c = entrar("ADMIN")
    token = c.cookies["sessao"]
    c.post("/painel/sair")
    assert us.da_sessao(eng, cfg, token) is None
    c2 = entrar("APROVADOR")
    with eng.begin() as con:
        con.execute(update(sessoes).values(expira_em=agora()))
    assert c2.get("/painel").url.path == "/painel/entrar"


@pytest.mark.parametrize("origem", [{}, {"Origin": "null"}, {"Origin": "http://malicioso.com"}])
def test_formulario_de_outra_origem_e_recusado(app, entrar, boleto, origem):
    c, doc = entrar("APROVADOR"), boleto()
    c.headers.pop("Origin")
    assert c.post(f"/painel/boletos/{doc}/aprovar", headers=origem).status_code == 403


# ---------------------------------------------------------------- fluxo e separação de funções

def test_fluxo_enviar_aprovar_pagar(cfg, eng, entrar, rodar, confirmar_conta):
    lanc, apr = entrar("LANCADOR"), entrar("APROVADOR")
    r = lanc.post("/painel/enviar", files={"arquivo": ("b.pdf", pdf_texto(textos(linha())))},
                  data={"documento": "11.222.333/0001-81", "valor": "1.234,56", "vencimento": "2026-12-20"})
    assert "Boleto enviado" in r.text
    rodar()
    doc = r.url.path.split("/")[-1]
    confirmar_conta(doc)
    assert lanc.get("/painel?aba=decidir").text.count(doc) == 1

    antes = lanc.get(f"/painel/boletos/{doc}").text
    assert linha() not in antes and "Pessoa LANCADOR" in antes
    for acao in ("aprovar", "rejeitar", "pagar"):
        assert _agir(lanc, doc, acao, "porque sim").status_code == 409
    assert _agir(apr, doc, "pagar").status_code == 409  # ainda não aprovado

    assert "Boleto aprovado" in _agir(apr, doc, "aprovar").text
    assert _agir(apr, doc, "aprovar").status_code == 409  # uma decisão só
    assert _agir(apr, doc, "pagar").status_code == 409    # aprovador não paga
    assert linha() in lanc.get(f"/painel/boletos/{doc}").text
    assert _agir(lanc, doc, "pagar").status_code == 409   # falta conferir no banco
    assert "Pagamento registrado" in _pagar(lanc, doc).text
    assert _agir(apr, doc, "rejeitar", "tarde demais").status_code == 409
    assert doc in lanc.get("/painel?aba=historico").text
    with eng.connect() as c:
        eventos = [r.evento for r in c.execute(select(auditoria).where(auditoria.c.documento_id == doc))]
    assert eventos == ["RECEBIDO", "CONCLUIDO", "FORNECEDOR_LIGADO", "APROVADO", "BANCO_CONFERIDO", "PAGO"]


def test_quem_enviou_nao_aprova_mesmo_mudando_de_perfil(eng, entrar, boleto):
    apr, doc = entrar("APROVADOR"), boleto()
    with eng.begin() as c:
        uid = c.scalar(select(tab.c.id))
        c.execute(contas.insert().values(documento_id=doc, situacao="AGUARDANDO", enviado_por=uid))
    assert _agir(apr, doc, "aprovar").status_code == 409


def test_bloqueado_nao_pode_ser_aprovado(entrar, boleto):
    apr, doc = entrar("APROVADOR"), boleto(conteudo=pdf_texto(textos(linha(), valor="99,90")))
    assert "formaction=\"/painel/boletos/%s/aprovar" % doc not in apr.get(f"/painel/boletos/{doc}").text
    assert _agir(apr, doc, "aprovar", "eu garanto").status_code == 409
    assert _agir(apr, doc, "rejeitar").status_code == 409  # sem justificativa
    assert _agir(apr, doc, "rejeitar", "valor não bate").status_code == 200


def test_revisar_exige_justificativa_e_mascara_cpf(eng, entrar, boleto):
    apr = entrar("APROVADOR")
    boleto("a.pdf")
    doc = boleto("b.pdf")  # repetido
    assert _agir(apr, doc, "aprovar").status_code == 409
    assert _agir(apr, doc, "aprovar", "conferido com 529.982.247-25").status_code == 200
    with eng.connect() as c:
        assert "529.982" not in str(c.execute(select(contas)).all()) + str(c.execute(select(auditoria)).all())


def test_admin_nao_decide_nem_paga(entrar, boleto):
    adm, doc = entrar("ADMIN"), boleto()
    for a in ("aprovar", "pagar", "rejeitar"):
        r = _agir(adm, doc, a, "quero mesmo")
        assert (r.status_code, r.url.path) == (409, f"/painel/boletos/{doc}/{a}")
    assert adm.get("/painel/enviar").status_code == 403


def test_resumo_nao_soma_repetido(entrar, boleto):
    apr = entrar("APROVADOR")
    boleto("a.pdf"), boleto("b.pdf")
    html = apr.get("/painel").text
    assert "R$ 1.234,56" in html and "R$ 2.469,12" not in html


# ---------------------------------------------------------------- documento original

def test_ver_original_e_auditado(eng, entrar, boleto):
    apr, doc = entrar("APROVADOR"), boleto()
    r = apr.get(f"/painel/boletos/{doc}/pagina/1")
    assert r.headers["content-type"] == "image/png" and r.headers["cache-control"] == "no-store"
    assert apr.get(f"/painel/boletos/{doc}/pagina/2").status_code == 404
    with eng.connect() as c:
        vistos = c.scalars(select(auditoria.c.detalhes).where(auditoria.c.evento == "ORIGINAL_VISTO")).all()
    assert [json.loads(v) for v in vistos] == [{"pagina": 1, "usuario": 1}]


def test_original_com_senha_e_imagem(cfg, entrar, boleto, sem_ocr):
    from pydantic import SecretStr
    apr = entrar("APROVADOR")
    cfg.pdf_senhas = SecretStr("segredo9")
    doc = boleto("s.pdf", pdf_texto(textos(linha()), senha="segredo9"))
    assert apr.get(f"/painel/boletos/{doc}/pagina/1").status_code == 200
    cfg.pdf_senhas = None
    assert "protegido por senha" in apr.get(f"/painel/boletos/{doc}").text
    foto = boleto("f.png", em_bytes(imagem(["x"]), "PNG"))
    assert apr.get(f"/painel/boletos/{foto}/pagina/1").status_code == 200


def test_nome_de_arquivo_malicioso_e_escapado(entrar, boleto):
    boleto("<img src=x onerror=alert(1)>.pdf")
    html = entrar("APROVADOR").get("/painel").text
    assert "<img src=x" not in html and "&lt;img" in html


def test_boleto_de_antes_do_painel_aparece(eng, entrar, boleto):
    """Registro antigo, sem linha em `contas`."""
    doc = boleto()
    with eng.begin() as c:
        c.execute(update(documentos).values(relatorio={"avisos": ["PDF corrompido"], "divergencias": None}, status="ERRO"))
    apr = entrar("APROVADOR")
    assert doc in apr.get("/painel?aba=problema").text
    assert apr.get(f"/painel/boletos/{doc}").status_code == 200


# ---------------------------------------------------------------- usuários

def test_admin_cria_usuario_com_senha_provisoria(app, eng, entrar):
    adm = entrar("ADMIN")
    html = adm.post("/painel/usuarios", data={"email": "Ana@exemplo.com", "nome": "Ana", "perfil": "APROVADOR"}).text
    provisoria = re.search(r"<code>(.+?)</code>", html)[1]
    assert provisoria not in adm.get("/painel/usuarios").text

    ana = TestClient(app, headers=ORIGEM)
    assert ana.post("/painel/entrar", data={"email": "ana@exemplo.com", "senha": provisoria}).url.path == "/painel/senha"
    assert ana.get("/painel").url.path == "/painel/senha"  # obrigatória
    troca = {"atual": provisoria, "nova": SENHA, "repetida": SENHA}
    assert ana.post("/painel/senha", data={**troca, "nova": "curta", "repetida": "curta"}).status_code == 422
    assert ana.post("/painel/senha", data=troca).url.path == "/painel/entrar"
    assert ana.post("/painel/entrar", data={"email": "ana@exemplo.com", "senha": SENHA}).url.path == "/painel"

    assert adm.post("/painel/usuarios/2/desativar").status_code == 200
    assert ana.get("/painel").url.path == "/painel/entrar"  # cai na hora
    assert adm.post("/painel/usuarios/1/desativar").status_code == 422  # a si mesmo


def test_so_admin_gerencia_usuarios(entrar):
    for c in (entrar("LANCADOR"), entrar("APROVADOR")):
        assert c.get("/painel/usuarios").status_code == 403
        assert c.post("/painel/usuarios", data={"email": "a@b.c", "nome": "Xx", "perfil": "ADMIN"}).status_code == 403
        assert c.post("/painel/usuarios/1/redefinir").status_code == 403


# ---------------------------------------------------------------- visão geral, filtros e código de barras

def _decodificar_itf(barras, total):
    """Leitor independente: reconstrói os dígitos a partir das larguras desenhadas."""
    from boleto_servico.codigo_barras import _PADROES, MARGEM
    larguras = []
    for (x, l), (prox, _) in zip(barras, barras[1:] + [(total - MARGEM, 0)]):
        larguras += [l, prox - x - l]
    dados, saida = larguras[4:-4], ""
    for i in range(0, len(dados), 10):
        for grupo in (dados[i:i + 10:2], dados[i + 1:i + 10:2]):
            saida += str(_PADROES.index("".join("1" if l > 1 else "0" for l in grupo)))
    return saida


def test_codigo_de_barras_desenhado_confere():
    from boleto_servico.codigo_barras import barras_itf
    from boleto_validator.codigos import linha_bancaria_para_barras
    codigo = linha_bancaria_para_barras(linha())
    assert _decodificar_itf(*barras_itf(codigo)) == codigo


def test_barras_e_linha_so_depois_da_aprovacao(entrar, boleto):
    apr, doc = entrar("APROVADOR"), boleto()
    antes = apr.get(f"/painel/boletos/{doc}").text
    assert 'id="barras"' not in antes and linha() not in antes
    assert 'id="barras"' in _agir(apr, doc, "aprovar").text


def test_busca_e_filtro_por_dia(entrar, boleto):
    apr, doc = entrar("APROVADOR"), boleto()
    for consulta, acha in (("q=ita%C3%BA", 1), ("q=1.234,56", 1), ("q=bradesco", 0), ("dia=2026-12-20", 1),
                           ("dia=2026-12-21", 0), ("dia=vencidos", 0), ("dia=lixo", 1), ("aba=inexistente", 1)):
        lista = apr.get(f"/painel?{consulta}").text.split('id="lista"')[1].split("Atividade recente")[0]
        assert lista.count(f"/painel/boletos/{doc}") == acha, consulta
    _agir(apr, doc, "rejeitar", "teste de busca")
    assert doc in apr.get("/painel?aba=historico&q=b.pdf").text
    assert doc not in apr.get("/painel?aba=historico&q=%25").text  # curinga do SQL não vaza


def test_agenda_separa_aprovado_do_que_falta(cfg, eng, entrar, boleto):
    from decimal import Decimal

    from boleto_servico import contas_a_pagar as cp
    apr, a = entrar("APROVADOR"), boleto("a.pdf")
    boleto("b.pdf", pdf_texto(textos(linha(valor=10000), valor="100,00")))
    _agir(apr, a, "aprovar")
    with eng.connect() as c:
        dias, topo = cp.agenda(cp.em_aberto(c), cfg.hoje(), 100)
    dia = next(d for d in dias if d.quantidade)
    assert topo == 2000 and dia.altura_aprovado == 61
    assert len(dias) == 15 and str(dia.data) == "2026-12-20"
    assert (dia.aprovado, dia.falta) == (Decimal("1234.56"), Decimal("100.00"))


def test_conferencias_nao_afirmam_o_que_nao_foi_checado(entrar, boleto):
    apr = entrar("APROVADOR")
    html = apr.get(f"/painel/boletos/{boleto('a.pdf')}").text
    assert "Valor do código igual ao impresso" in html and "Sem dados esperados para comparar" in html
    sem_valor = textos(linha(valor=777))
    html = apr.get(f"/painel/boletos/{boleto('b.pdf', pdf_texto(sem_valor))}").text
    assert "Valor do código igual ao impresso" not in html and "indício clássico" in html
    so_linha = apr.get(f"/painel/boletos/{boleto('c.pdf', pdf_texto([linha(valor=888)]))}").text
    assert "não comparado com o impresso" in so_linha and "Vencimento impresso não encontrado" in so_linha


def test_proximo_da_fila(entrar, boleto):
    apr, a = entrar("APROVADOR"), boleto("a.pdf")
    b = boleto("b.pdf", pdf_texto(textos(linha(valor=10000), valor="100,00")))
    assert f'/painel/boletos/{b}">Próximo da fila' in _agir(apr, a, "aprovar").text
    assert "Próximo da fila" not in _agir(apr, b, "aprovar").text


def test_visao_geral_agrupa_soma_e_mostra_atividade(entrar, boleto):
    apr, lanc = entrar("APROVADOR"), entrar("LANCADOR")
    a = boleto("a.pdf")
    boleto("b.pdf", pdf_texto(textos(linha(valor=10000), valor="100,00")))
    _agir(apr, a, "aprovar"), _pagar(lanc, a)
    html = " ".join(apr.get("/painel").text.split())
    assert "Próximos 7 dias" in html and "1 boleto espera sua decisão" in html
    assert "Pago em 30 dias</span><strong>R$ 1.234,56" in html
    assert "<b>Pessoa LANCADOR</b> registrou o pagamento de R$ 1.234,56" in html


def test_visao_geral_vazia(entrar):
    html = entrar("LANCADOR").get("/painel").text
    assert "Nenhum vencimento nos próximos 14 dias" in html and "Nenhuma conta em aberto" in html


# ---------------------------------------------------------------- atualização sozinha

def test_pulso_muda_so_quando_ha_o_que_mostrar(app, boleto, entrar):
    c = entrar("APROVADOR")

    def pulso():
        return c.get("/painel/pulso").text
    vazio = pulso()
    doc = boleto()
    chegou = pulso()
    assert chegou != vazio
    tela = c.get(f"/painel/boletos/{doc}").text
    assert f'data-pulso="{chegou}"' in tela and "data-vivo" in tela
    assert c.get(f"/painel/boletos/{doc}/pagina/1").status_code == 200
    entrar("LANCADOR").get("/painel")
    parado = pulso()
    assert c.get(f"/painel/boletos/{doc}/pagina/1").status_code == 200  # senão a tela se atualizaria para sempre
    assert pulso() == parado
    _agir(c, doc, "aprovar")
    assert pulso() != parado


def test_pulso_percebe_a_ia_que_desistiu(app, eng, boleto, entrar):
    from sqlalchemy import insert

    from boleto_servico.banco import leituras_ia
    doc, c = boleto(), entrar("APROVADOR")
    antes = c.get("/painel/pulso").text
    with eng.begin() as con:
        con.execute(insert(leituras_ia).values(documento_id=doc, situacao="FALHA", tentativas=1, em=agora()))
    assert c.get("/painel/pulso").text != antes


def test_tela_com_formulario_nao_e_trocada(app, entrar):
    assert "data-vivo" not in entrar("LANCADOR").get("/painel/enviar").text
    assert "data-vivo" not in entrar("APROVADOR").get("/painel/assistente").text
    assert TestClient(app).get("/painel/pulso").url.path == "/painel/entrar"
