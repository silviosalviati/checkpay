import shutil
from datetime import date
from decimal import Decimal

import pytest

from apoio import CNPJ, em_bytes, formatar, imagem, linha, pdf_texto, textos
from boleto_servico import extracao
from boleto_servico.extracao import ErroExtracao, buscar_linhas, dados_do_boleto, extrair
from boleto_validator.codigos import barras_arrecadacao_para_linha, montar_barras_arrecadacao

ocr = pytest.mark.ocr
precisa_tesseract = pytest.mark.skipif(not shutil.which("tesseract"), reason="Tesseract não instalado")


def _ler(tmp_path, cfg, conteudo, nome="b.pdf"):
    p = tmp_path / nome
    p.write_bytes(conteudo)
    return extrair(p, cfg)


# ---------------------------------------------------------------- busca da linha

@pytest.mark.parametrize("fmt", [
    lambda l: l, formatar, lambda l: f"341-7 | {formatar(l)}", lambda l: formatar(l).replace(" ", "\n"),
    lambda l: formatar(l).replace(".", " . "),
])
def test_acha_linha_bancaria(fmt):
    l = linha()
    assert buscar_linhas(f"abc {fmt(l)} xyz") == ([l], [])


def test_acha_linha_arrecadacao():
    l = barras_arrecadacao_para_linha(montar_barras_arrecadacao("6", "6", 15090, "11222333" + "0" * 21))
    fmt = " ".join(f"{l[i:i+11]}-{l[i+11]}" for i in range(0, 48, 12))
    assert buscar_linhas(fmt) == ([l], [])
    assert buscar_linhas(l) == ([l], [])


def test_confusao_de_ocr_so_e_corrigida_se_dv_confere():
    l = linha()
    sujo = formatar(l).replace("0", "O", 3)
    assert buscar_linhas(sujo, ocr=True) == ([l], [])
    assert buscar_linhas(sujo) == ([], [])  # em texto de PDF não se corrige nada
    adulterada = formatar(l[:-1] + "7").replace("0", "O", 3)
    assert buscar_linhas(adulterada, ocr=True) == ([], [])


def test_espaco_dentro_do_campo_so_e_reparado_no_ocr_e_com_dv_certo():
    l = linha()
    partido = "341-7 " + formatar(l).replace("00123.", "001 23.")
    assert buscar_linhas(partido, ocr=True) == ([l], [])
    assert buscar_linhas(partido) == ([], [])
    assert buscar_linhas(partido[:-1] + "7", ocr=True) == ([], [])


def test_linha_com_dv_errado_e_suspeita():
    l = linha()[:-6] + "999999"
    assert buscar_linhas(formatar(l)) == ([], [l])


# ---------------------------------------------------------------- arquivos

def test_pdf_com_texto_nao_usa_ocr(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(extracao, "_ocr", lambda *a: pytest.fail("não deveria usar OCR"))
    r = _ler(tmp_path, cfg, pdf_texto(textos(linha())))
    assert (r.linha, r.origem, r.avisos) == (linha(), "TEXTO", [])


def test_linhas_diferentes_geram_aviso(tmp_path, cfg):
    r = _ler(tmp_path, cfg, pdf_texto(textos(linha()), textos(linha(valor=999))))
    assert r.linha == linha() and "2 linhas" in r.avisos[0]


def test_paginas_alem_do_limite_geram_aviso(tmp_path, cfg):
    cfg.max_paginas = 1
    r = _ler(tmp_path, cfg, pdf_texto(textos(linha()), ["outra"]))
    assert "2 páginas" in r.avisos[0]


def test_ocr_sem_tempo_gera_aviso(tmp_path, cfg):
    cfg.ocr_orcamento_segundos = 0
    r = _ler(tmp_path, cfg, em_bytes(imagem(["x"]), "PNG"), "b.png")
    assert r.linha is None and "Tempo de OCR" in r.avisos[0]


@pytest.mark.parametrize("conteudo", [b"", b"texto qualquer", b"%PDF-1.4 lixo", b"\x89PNG\r\n\x1a\nlixo"])
def test_arquivo_ilegivel(tmp_path, cfg, conteudo):
    with pytest.raises(ErroExtracao):
        _ler(tmp_path, cfg, conteudo)


def test_limites_de_tamanho(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(extracao, "MAX_PIXELS", 1000)
    with pytest.raises(ErroExtracao, match="resolução"):
        _ler(tmp_path, cfg, em_bytes(imagem(["x"]), "PNG"), "b.png")
    cfg.max_arquivo_mb = 0
    with pytest.raises(ErroExtracao, match="maior"):
        _ler(tmp_path, cfg, b"%PDF-")


# ---------------------------------------------------------------- campos impressos

def test_campos_impressos(tmp_path, cfg):
    r = _ler(tmp_path, cfg, pdf_texto(textos(linha())))
    d = dados_do_boleto(r, Decimal("1234.56"), date(2026, 12, 20))
    assert d.documento_beneficiario == CNPJ  # e não o CPF do pagador
    assert (d.valor_impresso, d.vencimento_impresso) == (Decimal("1234.56"), date(2026, 12, 20))


def test_campos_impressos_divergentes(tmp_path, cfg):
    r = _ler(tmp_path, cfg, pdf_texto(textos(linha(), valor="99,90", venc="01/02/2027")))
    d = dados_do_boleto(r, Decimal("1234.56"), date(2026, 12, 20))
    assert (d.valor_impresso, d.vencimento_impresso) == (Decimal("99.90"), date(2027, 2, 1))


# ---------------------------------------------------------------- Tesseract de verdade

def _pdf_escaneado():
    return em_bytes(imagem(textos(linha())), "PDF")


@ocr
@precisa_tesseract
@pytest.mark.parametrize("nome,gerar", [
    ("b.png", lambda: em_bytes(imagem(textos(linha())), "PNG")),
    ("b.jpg", lambda: em_bytes(imagem(textos(linha())), "JPEG")),
    ("b.tif", lambda: em_bytes(imagem(textos(linha())), "TIFF")),
    ("b.pdf", _pdf_escaneado),
    ("pequena.png", lambda: em_bytes(imagem(textos(linha())).resize((1100, 495)), "PNG")),
    ("torta.png", lambda: em_bytes(imagem(textos(linha())).rotate(1.5, fillcolor="white"), "PNG")),
    ("deitada.png", lambda: em_bytes(imagem(textos(linha())).rotate(90, expand=True), "PNG")),
])
def test_ocr_le_linha_e_campos(tmp_path, cfg, nome, gerar):
    r = _ler(tmp_path, cfg, gerar(), nome)
    assert (r.linha, r.origem, r.avisos) == (linha(), "OCR", [])
    d = dados_do_boleto(r, Decimal("1234.56"), date(2026, 12, 20))
    # Na deitada o Tesseract erra um dígito do CNPJ: DV não confere, então é descartado.
    assert d.documento_beneficiario == (None if nome == "deitada.png" else CNPJ)
    assert d.valor_impresso == Decimal("1234.56")


@ocr
@precisa_tesseract
def test_ocr_de_linha_adulterada_nao_passa(tmp_path, cfg):
    r = _ler(tmp_path, cfg, em_bytes(imagem(textos(linha()[:-6] + "999999")), "PNG"), "b.png")
    assert r.linha and not extracao.linha_integra(r.linha)
    assert "DV não confere" in r.avisos[0]


# ---------------------------------------------------------------- layout real (Bradesco, condomínio)

def _leitura(*linhas):
    return extracao.Leitura(linha(), "TEXTO", "\n".join(linhas))


CONDOMINIO = ("Recibo do Pagador", "1234-Fulano CPF:52998224725", "Fulano de Tal Pagador",
              "(Instrucoes de responsabilidade do beneficiário.)",
              "10/12/2026 00000001234 N 10/12/2026 09/00000001234-5",  # nº do documento e nosso número
              "Sacador / Avalista", "CONDOMINIO EXEMPLO", "Beneficiario Agência / Código Beneficiário",
              "Rua das Flores, 100", CNPJ, "No do Documento", "00000001234")


def test_nosso_numero_nao_e_cpf_e_cnpj_do_beneficiario_e_achado():
    assert dados_do_boleto(_leitura(*CONDOMINIO), None, None).documento_beneficiario == CNPJ


def test_sem_cnpj_impresso_nao_inventa_documento():
    sem = [l for l in CONDOMINIO if l != CNPJ]
    assert dados_do_boleto(_leitura(*sem), None, None).documento_beneficiario is None


def test_prefere_documento_esperado_entre_os_impressos():
    l = _leitura("Beneficiário", "45.723.174/0001-10", CNPJ)
    assert dados_do_boleto(l, None, None, "11222333000181").documento_beneficiario == CNPJ


def test_documento_com_rotulo_e_dv_errado_continua_bloqueando():
    for doc in ("CNPJ: 11222333000182", "11.222.333/0001-82"):
        assert dados_do_boleto(_leitura("Beneficiário X", doc), None, None).documento_beneficiario in doc
