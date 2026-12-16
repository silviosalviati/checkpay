"""Ataques: conta trocada, banco de dados alterado, senha roubada, administrador invadido."""
import json
from datetime import timedelta

import pytest
from conftest import ORIGEM, SENHA
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select, text, update

from apoio import CNPJ, linha, pdf_texto, textos
from boleto_servico import antifraude as af
from boleto_servico import banco, vigilancia
from boleto_servico import usuarios as us
from boleto_servico.banco import (agora, analises, aprovacoes, auditoria, bloqueios, contas, destinos, documentos,
                                  fornecedores, sessoes, verificar_auditoria)
from boleto_servico.banco import usuarios as tab
from boleto_validator.codigos import linha_bancaria_para_barras
from boleto_validator.destino import identificar_destino

CNPJ_GOLPISTA = "45.723.174/0001-10"
LIVRE_GOLPE = "1090000123456999912345000"  # Itaú: outra agência e conta
LIVRE = "1090000123450001234567000"


def _pdf(valor=123456, impresso="1.234,56", livre=LIVRE, **kw):
    return pdf_texto(textos(linha(valor=valor, livre=livre, **kw), valor=impresso))


@pytest.fixture
def novo(rodar):
    def _novo(nome="b.pdf", conteudo=None):
        return rodar({nome: conteudo or _pdf()})[nome].id
    return _novo


@pytest.fixture
def aprovado(novo, confirmar_conta, entrar):
    doc = novo()
    confirmar_conta(doc)
    apr = entrar("APROVADOR")
    assert _agir(apr, doc, "aprovar").status_code == 200
    return doc, apr, entrar("LANCADOR")


def _agir(c, doc, acao, justificativa="", **dados):
    return c.post(f"/painel/boletos/{doc}/{acao}", data={"justificativa": justificativa, **dados})


def _sql(eng, *comandos):
    with eng.begin() as c:
        for q in comandos:
            c.execute(q)


def _sem_protecao_da_auditoria(eng):
    """O dono do banco consegue derrubar os gatilhos: o teste parte daí."""
    _sql(eng, text("DROP TRIGGER auditoria_sem_update"), text("DROP TRIGGER auditoria_sem_delete"))


# ---------------------------------------------------------------- conta creditada

@pytest.mark.parametrize("barras,chave", [
    ("23791166100000370001234090000000012500567890", "237-1234-0056789"),                              # Bradesco
    (linha_bancaria_para_barras(linha(livre=LIVRE)), f"341-{LIVRE[12:16]}-{LIVRE[16:21]}"),              # Itaú
    ("84670000002018401622026121592400000863187449", "84-0162"),                                        # concessionária
])
def test_identifica_a_conta(barras, chave):
    d = identificar_destino(barras)
    assert d.identificado and d.chave == chave


def test_conta_muda_so_com_a_conta_e_layout_desconhecido_nunca_se_repete():
    def chave(banco, livre):
        return identificar_destino(linha_bancaria_para_barras(linha(banco=banco, livre=livre)))
    outro_boleto = "1099999999950001234567000"  # mesmo destino, outro Nosso Número
    assert chave("341", LIVRE).chave != chave("341", LIVRE_GOLPE).chave
    assert chave("341", LIVRE).chave == chave("341", outro_boleto[:12] + LIVRE[12:]).chave
    a, b = chave("260", LIVRE), chave("260", outro_boleto)
    assert not a.identificado and a.chave != b.chave


def test_conta_nova_trava_ate_duas_pessoas_confirmarem(eng, entrar, novo):
    doc, apr, lanc = novo(), entrar("APROVADOR"), entrar("LANCADOR")
    assert "ainda não cadastrado" in _agir(apr, doc, "aprovar").text
    form = {"nome": "Padaria", "documento": CNPJ, "como": "liguei para o telefone do contrato"}
    assert apr.post(f"/painel/boletos/{doc}/conta", data=form).status_code == 409  # só o lançador cadastra
    for ruim in ({"documento": CNPJ_GOLPISTA}, {"documento": "11.222.333/0001-80"}, {"documento": ""}, {"como": "sim"}):
        assert lanc.post(f"/painel/boletos/{doc}/conta", data=form | ruim).status_code == 409, ruim
    assert "Um aprovador precisa confirmar" in lanc.post(f"/painel/boletos/{doc}/conta", data=form).text
    assert _agir(apr, doc, "aprovar").status_code == 409
    assert lanc.post("/painel/destinos/1/confirmar").status_code == 409
    assert "Conta confirmada" in apr.post("/painel/destinos/1/confirmar", data={"boleto": doc}).text
    assert "Boleto aprovado" in _agir(apr, doc, "aprovar").text


def test_golpe_da_conta_trocada(entrar, aprovado, novo):
    """Mesmo CNPJ e layout do fornecedor de verdade, mas o dinheiro vai para outra conta."""
    _, apr, _ = aprovado
    golpe = novo("golpe.pdf", _pdf(valor=99900, impresso="999,00", livre=LIVRE_GOLPE))
    html = apr.get(f"/painel/boletos/{golpe}").text
    assert "CONTA TROCADA?" in html and "Conta creditada nova para este fornecedor" in html
    assert _agir(apr, golpe, "aprovar", "parece certo").status_code == 409
    assert golpe in apr.get("/painel/seguranca").text


def test_conta_bloqueada_vale_para_todos(entrar, aprovado):
    doc, apr, lanc = aprovado
    chave = f"341-{LIVRE[12:16]}-{LIVRE[16:21]}"
    assert lanc.post(f"/painel/contas/{chave}/bloquear", data={"motivo": "golpe confirmado pelo banco"}).status_code == 409
    assert "Conta bloqueada" in apr.post(f"/painel/contas/{chave}/bloquear", data={"motivo": "golpe confirmado pelo banco"}).text
    html = lanc.get(f"/painel/boletos/{doc}").text
    assert linha(livre=LIVRE) not in html and "suspeita de golpe" in html
    assert _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56").status_code == 409
    assert "Conta desbloqueada" in apr.post(f"/painel/contas/{chave}/desbloquear", data={"motivo": "banco confirmou engano"}).text
    assert linha(livre=LIVRE) in lanc.get(f"/painel/boletos/{doc}").text


def test_mesmo_valor_e_vencimento_com_outro_codigo(entrar, aprovado, novo):
    _, apr, _ = aprovado
    segundo = novo("2.pdf", _pdf(livre="1090000999950001234567000"[:11] + LIVRE[11:]))
    assert "mesmo valor e vencimento" in apr.get(f"/painel/boletos/{segundo}").text
    assert _agir(apr, segundo, "aprovar").status_code == 409  # exige justificativa
    assert "Falta um segundo aprovador" in _agir(apr, segundo, "aprovar", "são duas notas").text


def test_valor_fora_do_habitual(entrar, novo, confirmar_conta):
    apr = entrar("APROVADOR")
    for n, v in enumerate((10000, 11000, 12000)):
        doc = novo(f"{n}.pdf", _pdf(valor=v, impresso=f"{v / 100:.2f}".replace(".", ",")))
        confirmar_conta(doc) if n == 0 else None
        assert "Boleto aprovado" in _agir(apr, doc, "aprovar").text
    normal = novo("n.pdf", _pdf(valor=30000, impresso="300,00"))
    alto = novo("a.pdf", _pdf(valor=40000, impresso="400,00"))
    assert "acima do habitual" not in apr.get(f"/painel/boletos/{normal}").text
    assert "acima do habitual" in apr.get(f"/painel/boletos/{alto}").text


def test_valor_alto_exige_dois_aprovadores(entrar, novo, confirmar_conta):
    a, b = entrar("APROVADOR"), entrar("APROVADOR", "outro@exemplo.com")
    doc = novo(conteudo=_pdf(valor=500000, impresso="5.000,00"))
    confirmar_conta(doc)
    assert "Falta um segundo aprovador" in _agir(a, doc, "aprovar").text
    assert "Você já aprovou" in _agir(a, doc, "aprovar").text
    assert "Boleto aprovado" in _agir(b, doc, "aprovar").text


# ---------------------------------------------------------------- o que o banco mostra

def test_banco_mostra_outro_beneficiario(eng, aprovado):
    doc, _, lanc = aprovado
    assert "não existe" in _agir(lanc, doc, "conferir", documento="11.222.333/0001-80", valor="1234,56").text  # digitação
    r = _agir(lanc, doc, "conferir", documento=CNPJ_GOLPISTA, valor="1234,56")
    assert r.status_code == 409 and "NÃO PAGUE" in r.text
    assert linha(livre=LIVRE) not in lanc.get(f"/painel/boletos/{doc}").text
    assert _agir(lanc, doc, "pagar").status_code == 409
    with eng.connect() as c:
        assert c.scalar(select(contas.c.situacao)) == "REJEITADO"


def test_banco_com_digitos_escondidos_e_valor_diferente(aprovado):
    doc, _, lanc = aprovado
    assert _agir(lanc, doc, "conferir", documento="**.***.333/0001-**", valor="1234,56").status_code == 409  # pouco visível
    assert _agir(lanc, doc, "conferir", documento="**.222.334/0001-**", valor="1234,56").status_code == 409
    assert "valor no banco é diferente" in _agir(lanc, doc, "conferir", documento="**.222.333/0001-**", valor="1.300,00").text
    assert "Beneficiário confere" in _agir(lanc, doc, "conferir", "juros de atraso", documento="**.222.333/0001-**", valor="1.300,00").text
    assert "Pagamento registrado" in _agir(lanc, doc, "pagar").text


# ---------------------------------------------------------------- invasor com acesso ao banco de dados

@pytest.mark.parametrize("ataque", [
    lambda d: update(documentos).values(linha_digitavel=linha(livre=LIVRE_GOLPE)),
    lambda d: update(analises).values(chave="341-9999-12345"),
    lambda d: update(contas).values(decidido_por=99),
    lambda d: delete(analises),
    lambda d: insert(aprovacoes).values(documento_id=d, usuario_id=99, em=agora()),
    lambda d: update(destinos).values(chave="341-9999-12345"),
    lambda d: update(fornecedores).values(documento_hash="0" * 64),
    lambda d: insert(bloqueios).values(chave="x", rotulo="x", motivo="x", por=1, em=agora()),
])
def test_alteracao_no_banco_trava_e_e_detectada(cfg, eng, aprovado, ataque):
    doc, apr, lanc = aprovado
    assert vigilancia.vigiar(eng, cfg) == []
    _sql(eng, ataque(doc))
    achados = vigilancia.vigiar(eng, cfg)
    assert len(achados) == 1
    if "Bloqueio" not in achados[0]:
        html = lanc.get(f"/painel/boletos/{doc}").text
        assert 'id="barras"' not in html and 'class="digitos"' not in html
        assert _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56").status_code == 409
    assert "Possível invasão" in apr.get("/painel/seguranca").text


def test_restaurar_registro_antigo_nao_funciona(eng, aprovado):
    """Aprovado, depois rejeitado por fraude: o invasor recoloca a linha de quando estava aprovado."""
    doc, apr, lanc = aprovado
    with eng.connect() as c:
        antes = dict(c.execute(select(contas)).mappings().one())
    _agir(apr, doc, "rejeitar", "é golpe")
    _sql(eng, update(contas).values(**antes))
    assert "alterado fora do sistema" in lanc.get(f"/painel/boletos/{doc}").text
    assert _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56").status_code == 409


def test_reescrever_ou_apagar_auditoria_para_tudo(cfg, eng, aprovado):
    doc, _, lanc = aprovado
    us.entrar(eng, cfg, "lancador@exemplo.com", "errada")  # último registro: não leva selo de ninguém
    vigilancia.vigiar(eng, cfg)
    _sem_protecao_da_auditoria(eng)
    with eng.connect() as c:
        ultimo = c.scalar(select(auditoria.c.id).order_by(auditoria.c.id.desc()).limit(1))
        assert verificar_auditoria(c, cfg)["integra"]
    _sql(eng, delete(auditoria).where(auditoria.c.id == ultimo))  # a ponta da cadeia: só a âncora revela
    with eng.connect() as c:
        assert "âncora" in verificar_auditoria(c, cfg)["motivo"]
    assert "auditoria foi violada" in _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56").text


def test_registro_de_auditoria_forjado_nao_vira_selo(cfg, eng, aprovado):
    doc, _, lanc = aprovado
    _sql(eng, update(documentos).values(nome_arquivo="outro.pdf"),
         insert(auditoria).values(momento=agora().isoformat(), documento_id=doc, evento="APROVADO",
                                  detalhes=json.dumps({"selo": "a" * 64}), hash_anterior="0" * 64, hash="b" * 64))
    assert _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56").status_code == 409


def test_arquivo_original_trocado(cfg, aprovado):
    doc, _, lanc = aprovado
    next(cfg.processados.glob(f"{doc}.*")).write_bytes(_pdf(livre=LIVRE_GOLPE))
    assert "arquivo original foi trocado" in lanc.get(f"/painel/boletos/{doc}").text
    assert _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56").status_code == 409


def test_enviado_por_alterado_durante_a_leitura(cfg, eng, rodar):
    rodar({"b.pdf": _pdf()}, ciclos=0)
    from boleto_servico.processamento import processar, registrar
    arq = cfg.processando / "x.pdf"
    arq.write_bytes(_pdf())
    registrar(eng, cfg, "doc-1", "b.pdf", "API", None)
    _sql(eng, insert(contas).values(documento_id="doc-1", situacao="APROVADO"))
    assert processar(eng, cfg, "doc-1", arq, None) == "ERRO"


# ---------------------------------------------------------------- usuários e sessões

def _login(app, email, senha=SENHA):
    c = TestClient(app, headers=ORIGEM)
    return c, c.post("/painel/entrar", data={"email": email, "senha": senha})


@pytest.mark.parametrize("ataque", [
    lambda: update(tab).values(perfil="APROVADOR"),
    lambda: update(tab).values(senha_hash=us.gerar_hash("outra-senha-qualquer")),
    lambda: update(tab).values(email="outro@x.com"),
])
def test_usuario_alterado_no_banco_perde_o_acesso(app, eng, entrar, ataque):
    lanc = entrar("LANCADOR")
    _sql(eng, ataque())
    assert lanc.get("/painel").url.path == "/painel/entrar"
    assert _login(app, "lancador@exemplo.com")[1].status_code == 401


def test_usuario_e_sessao_inseridos_no_banco(app, cfg, eng, entrar):
    lanc, apr = entrar("LANCADOR"), entrar("APROVADOR")
    _sql(eng, insert(tab).values(email="h@x.com", nome="H", perfil="APROVADOR", senha_hash=us.gerar_hash(SENHA),
                                 trocar_senha=False, ativo=True, falhas_login=0))
    assert _login(app, "h@x.com")[1].status_code == 401
    # O dono de uma sessão comum tenta transformá-la na sessão do aprovador.
    _sql(eng, update(sessoes).where(sessoes.c.usuario_id == lanc.uid).values(usuario_id=apr.uid))
    assert lanc.get("/painel").url.path == "/painel/entrar"
    assert apr.get("/painel").url.path == "/painel"


def test_conta_recem_confirmada_exige_dois(cfg, entrar, novo, confirmar_conta):
    a, b = entrar("APROVADOR"), entrar("APROVADOR", "outro@exemplo.com")
    doc = novo()
    confirmar_conta(doc)
    cfg.carencia_horas = 24
    assert "Falta um segundo aprovador" in _agir(a, doc, "aprovar").text
    assert "Boleto aprovado" in _agir(b, doc, "aprovar").text


# ---------------------------------------------------------------- veredito

def _julgar(app, doc):
    r = TestClient(app).get(f"/boletos/{doc}", headers={"X-API-Key": "chave-api-de-teste"}).json()
    assert r["conta_creditada"] or r["status"] in ("NAO_LIDO", "INVALIDO")
    return r["veredito"]["resultado"], " ".join(r["veredito"]["motivos"])


def test_veredito_do_desconhecido_ao_verdadeiro(app, entrar, novo, confirmar_conta):
    doc = novo()
    assert _julgar(app, doc)[0] == "NAO_CONFIRMADO"
    confirmar_conta(doc)
    assert _julgar(app, doc)[0] == "PARECE_VERDADEIRO"
    apr, lanc = entrar("APROVADOR"), entrar("LANCADOR")
    _agir(apr, doc, "aprovar"), _agir(lanc, doc, "conferir", documento=CNPJ, valor="1234,56")
    assert _julgar(app, doc)[0] == "VERDADEIRO"
    assert "Verdadeiro" in apr.get(f"/painel/boletos/{doc}").text


def test_veredito_falso_e_suspeito(app, eng, aprovado, novo, sem_ocr):
    doc, _, lanc = aprovado
    assert _julgar(app, novo("valor.pdf", _pdf(impresso="99,90")))[0] == "FALSO"
    resultado, motivos = _julgar(app, novo("troca.pdf", _pdf(valor=500, impresso="5,00", livre=LIVRE_GOLPE)))
    assert resultado == "SUSPEITO" and "CONTA TROCADA?" in motivos
    assert _julgar(app, novo("vazio.pdf", pdf_texto(["nada"])))[0] == "NAO_VERIFICADO"
    _agir(lanc, doc, "conferir", documento=CNPJ_GOLPISTA, valor="1234,56")
    assert _julgar(app, doc)[0] == "FALSO"


def test_veredito_de_registro_alterado_e_de_foto_ruim(app, eng, aprovado):
    doc, _, _ = aprovado
    _sql(eng, update(documentos).values(linha_digitavel=linha(livre=LIVRE_GOLPE)))
    assert _julgar(app, doc)[0] == "FALSO"
    from boleto_servico.veredito import julgar
    from types import SimpleNamespace as N
    foto = N(status="INVALIDO", adulteracoes=[], conta_bloqueada=False, situacao="AGUARDANDO", sinais=[], relatorio={
        "divergencias": [{"severidade": "CRITICA", "motivo_da_falha": "DV"}],
        "avisos": ["DV não confere em leitura por OCR: pode ser erro de leitura"]})
    assert julgar(foto).resultado == "SUSPEITO"


# ---------------------------------------------------------------- indícios no arquivo

def _pdf_com_barras(codigo, linha_impressa, qr=None, cabecalho="341-7", criador=None):
    from io import BytesIO

    from reportlab.graphics.barcode.common import I2of5
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    from reportlab.pdfgen import canvas
    buf = BytesIO()
    c = canvas.Canvas(buf)
    if criador:
        c.setCreator(criador)
    for i, t in enumerate(textos(linha_impressa)):
        c.drawString(40, 780 - 30 * i, t.replace("341-7", cabecalho))
    I2of5(codigo, barWidth=1, ratio=3, barHeight=40, checksum=0, bearers=0).drawOn(c, 40, 450)
    if qr:
        d = Drawing(120, 120)
        d.add(QrCodeWidget(qr, barWidth=120, barHeight=120))
        d.drawOn(c, 400, 300)
    c.save()
    return buf.getvalue()


def test_codigo_de_barras_diferente_da_linha(rodar):
    bom, mau = linha(livre=LIVRE), linha(livre=LIVRE_GOLPE)
    docs = rodar({"bom.pdf": _pdf_com_barras(linha_bancaria_para_barras(bom), bom),
                  "mau.pdf": _pdf_com_barras(linha_bancaria_para_barras(mau), bom)})
    assert docs["bom.pdf"].status == "VALIDO" and docs["bom.pdf"].relatorio["barras_lidas"]
    assert docs["mau.pdf"].status == "INVALIDO"
    assert "não corresponde à linha digitável" in json.dumps(docs["mau.pdf"].relatorio, ensure_ascii=False)


def test_banco_do_cabecalho_editor_e_pix(eng, rodar):
    l = linha(livre=LIVRE)
    pix = "00020126360014br.gov.bcb.pix0114+55119999999995204000053039865802BR5908GOLPISTA6009SAO PAULO62070503***63041D3D"
    docs = rodar({"a.pdf": _pdf_com_barras(linha_bancaria_para_barras(l), l, cabecalho="237-2"),
                  "b.pdf": _pdf_com_barras(linha_bancaria_para_barras(l), l, qr=pix, criador="Canva")})
    assert docs["a.pdf"].status == "INVALIDO" and "cabeçalho" in json.dumps(docs["a.pdf"].relatorio, ensure_ascii=False)
    with eng.connect() as c:
        sinais = c.scalar(select(analises.c.sinais).where(analises.c.documento_id == docs["b.pdf"].id))
    assert "Canva" in sinais[0]["texto"] and "GOLPISTA" in sinais[1]["texto"]


# ---------------------------------------------------------------- volumes, rastro e privacidade

def test_volumes_por_fornecedor_e_por_conta(eng, aprovado, novo, confirmar_conta):
    doc, apr, lanc = aprovado
    outro = novo("2.pdf", _pdf(valor=10000, impresso="100,00"))
    assert "Boleto aprovado" in _agir(apr, outro, "aprovar").text
    _agir(lanc, doc, "conferir", documento=CNPJ, valor="1.234,56"), _agir(lanc, doc, "pagar")
    with eng.connect() as c:
        por_fornecedor, por_conta = af.volumes(c)
        assert af.volumes(c, agora() + timedelta(days=1)) == ({}, {})
    for v in (por_fornecedor[1], por_conta[(1, f"341-{LIVRE[12:16]}-{LIVRE[16:21]}")]):
        assert (str(v.pago), v.pagos, str(v.aprovado), v.aprovados) == ("1234.56", 1, "100.00", 1)
    for rota in ("/painel/fornecedores", "/painel/fornecedores?por=conta&periodo=30", "/painel/fornecedores/1"):
        html = apr.get(rota).text
        assert "R$ 1.234,56" in html and "R$ 100,00" in html, rota
    chave = f"341-{LIVRE[12:16]}-{LIVRE[16:21]}"
    with eng.connect() as c:
        sha = c.scalar(select(documentos.c.sha256).where(documentos.c.id == doc))
    assert sha in apr.get(f"/painel/contas/{chave}").text


def test_cnpj_nao_fica_em_claro(eng, cfg, aprovado):
    with eng.connect() as c:
        for t in banco.metadata.sorted_tables:
            tudo = str(c.execute(select(t)).all())
            assert "11222333000181" not in tudo and "0001-81" not in tudo, t.name


# ---------------------------------------------------------------- entrada em vigor num sistema já em uso


def test_migracao_sela_uma_vez_so(cfg, eng, rodar):
    rodar({"b.pdf": _pdf()})
    _sql(eng, text("DROP TRIGGER auditoria_sem_update"), text("DROP TRIGGER auditoria_sem_delete"),
         delete(auditoria))  # como um sistema da versão anterior
    banco.migrar(cfg)
    with eng.connect() as c:
        assert vigilancia.problemas(c, cfg)[0] == []
    _sql(eng, update(documentos).values(linha_digitavel="1"))
    banco.migrar(cfg)  # rodar de novo não legitima a alteração
    with eng.connect() as c:
        assert len(vigilancia.problemas(c, cfg)[0]) == 1
