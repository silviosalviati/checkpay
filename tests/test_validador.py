from datetime import date
from decimal import Decimal

from boleto_validator import DadosBoleto, Referencia, Severidade, Status, validar
from boleto_validator.codigos import (
    barras_arrecadacao_para_linha,
    linha_bancaria_para_barras,
    montar_barras_arrecadacao,
    montar_barras_bancario,
)
from boleto_validator.vencimento import data_para_fator

from conftest import CNPJ_OK, CNPJ_OUTRO, VENC


def campos(res):
    return {(d.campo, d.severidade) for d in res.divergencias}


def dados(codigo, **kw):
    base = dict(documento_beneficiario=CNPJ_OK, nome_beneficiario="FORNECEDOR EXEMPLO LTDA.",
                valor_impresso=Decimal("1234.56"), vencimento_impresso=VENC, banco_impresso="341-7")
    base.update(kw)
    return DadosBoleto(codigo=codigo, **base)


# ---------------------------------------------------------------- válido

def test_boleto_valido_linha(linha_ok, barras_ok, ref_ok, hoje):
    r = validar(dados(linha_ok, codigo_barras_lido=barras_ok), ref_ok, hoje)
    assert r.status == Status.VALIDO, r.divergencias
    assert r.divergencias == []
    assert r.codigo_barras == barras_ok
    assert r.dados_decodificados["valor"] == Decimal("1234.56")
    assert r.dados_decodificados["vencimento"] == VENC


def test_boleto_valido_por_codigo_barras(barras_ok, linha_ok, ref_ok, hoje):
    r = validar(dados(barras_ok), ref_ok, hoje)
    assert r.status == Status.VALIDO
    assert r.linha_digitavel == linha_ok


def test_conversao_ida_e_volta(linha_ok, barras_ok):
    assert linha_bancaria_para_barras(linha_ok) == barras_ok


def test_exemplo_publico_bb(hoje):
    r = validar(DadosBoleto("00190500954014481606906809350314337370000000100"), hoje=hoje)
    assert r.status == Status.VALIDO


# ---------------------------------------------------------------- DV inválido

def test_dv_campo_linha_invalido(linha_ok, ref_ok, hoje):
    l = linha_ok[:9] + str((int(linha_ok[9]) + 1) % 10) + linha_ok[10:]
    r = validar(dados(l), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    assert ("linha_digitavel.campo1.dv", Severidade.CRITICA) in campos(r)


def test_dv_geral_invalido(barras_ok, ref_ok, hoje):
    b = barras_ok[:4] + str((int(barras_ok[4]) % 9) + 1) + barras_ok[5:]
    r = validar(dados(b), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    assert ("codigo_barras.dv_geral", Severidade.CRITICA) in campos(r)


def test_tamanho_invalido(hoje):
    r = validar(DadosBoleto("123"), hoje=hoje)
    assert r.status == Status.INVALIDO
    assert r.divergencias[0].campo == "codigo"


# ---------------------------------------------------------------- valor alterado

def test_valor_alterado_sem_recalcular_dv(linha_ok, ref_ok, hoje):
    # fraudador muda o valor no campo 5 e não recalcula o DV geral
    l = linha_ok[:-6] + "999999"
    r = validar(dados(l), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    c = campos(r)
    assert ("codigo_barras.dv_geral", Severidade.CRITICA) in c
    assert ("valor", Severidade.CRITICA) in c


def test_valor_alterado_com_dv_recalculado(ref_ok, hoje):
    # fraudador gera um código matematicamente correto, mas com outro valor
    b = montar_barras_bancario("341", data_para_fator(VENC), 923456, "1090000123456789012345678")
    r = validar(dados(b), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    vals = [d for d in r.divergencias if d.campo == "valor"]
    assert {d.valor_esperado for d in vals} == {Decimal("1234.56")}
    assert all(d.valor_no_boleto == Decimal("9234.56") for d in vals)
    assert not any(d.campo.endswith(".dv") or d.campo.endswith("dv_geral") for d in r.divergencias)


def test_valor_dentro_da_tolerancia(barras_ok, hoje):
    ref = Referencia(valor=Decimal("1234.50"), tolerancia_valor=Decimal("0.10"))
    r = validar(DadosBoleto(barras_ok), ref, hoje)
    assert r.status == Status.VALIDO


# ---------------------------------------------------------------- CNPJ / beneficiário

def test_cnpj_divergente(barras_ok, ref_ok, hoje):
    r = validar(dados(barras_ok, documento_beneficiario=CNPJ_OUTRO), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    d = [x for x in r.divergencias if x.campo == "documento_beneficiario"]
    assert len(d) == 1 and "difere do cadastro" in d[0].motivo_da_falha


def test_cnpj_com_dv_invalido(barras_ok, ref_ok, hoje):
    r = validar(dados(barras_ok, documento_beneficiario="11.222.333/0001-82"), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    assert any("inválido" in d.motivo_da_falha for d in r.divergencias)


def test_relatorio_mascara_documento(barras_ok, ref_ok, hoje):
    r = validar(dados(barras_ok, documento_beneficiario=CNPJ_OUTRO), ref_ok, hoje)
    d = r.to_dict()["divergencias"][0]
    assert set(d) == {"campo", "valor_no_boleto", "valor_esperado", "motivo_da_falha", "severidade"}
    assert "****" in d["valor_no_boleto"] and "****" in d["valor_esperado"]


def test_nome_divergente_vai_para_revisao(barras_ok, ref_ok, hoje):
    r = validar(dados(barras_ok, nome_beneficiario="Outra Empresa SA"), ref_ok, hoje)
    assert r.status == Status.REVISAR


def test_banco_divergente(ref_ok, hoje):
    b = montar_barras_bancario("237", data_para_fator(VENC), 123456, "1090000123456789012345678")
    r = validar(dados(b), ref_ok, hoje)
    assert r.status == Status.INVALIDO
    assert ("banco", Severidade.CRITICA) in campos(r)


def test_vencido_e_informativo(barras_ok, hoje):
    r = validar(DadosBoleto(barras_ok), hoje=date(2027, 1, 10))
    assert r.status == Status.VALIDO
    assert ("vencimento", Severidade.BAIXA) in campos(r)


def test_codigo_barras_lido_diferente_da_linha(linha_ok, ref_ok, hoje):
    outro = montar_barras_bancario("341", data_para_fator(VENC), 123456, "9990000123456789012345678")
    r = validar(dados(linha_ok, codigo_barras_lido=outro), ref_ok, hoje)
    assert ("codigo_barras", Severidade.CRITICA) in campos(r)


# ---------------------------------------------------------------- arrecadação (48)

def _arrecadacao(ident="6", valor=15090, cnpj_raiz="11222333"):
    resto = cnpj_raiz + "0" * 21
    return montar_barras_arrecadacao("6", ident, valor, resto)


def test_arrecadacao_valida_mod10_e_mod11(hoje):
    for ident in ("6", "8"):
        b = _arrecadacao(ident)
        linha = barras_arrecadacao_para_linha(b)
        assert len(linha) == 48
        r = validar(DadosBoleto(linha, valor_impresso=Decimal("150.90")),
                    Referencia(documento_beneficiario=CNPJ_OK), hoje)
        assert r.status == Status.VALIDO, r.divergencias
        assert r.codigo_barras == b


def test_arrecadacao_bloco_com_dv_errado(hoje):
    linha = barras_arrecadacao_para_linha(_arrecadacao())
    l = linha[:11] + str((int(linha[11]) + 1) % 10) + linha[12:]
    r = validar(DadosBoleto(l), hoje=hoje)
    assert ("linha_digitavel.bloco1.dv", Severidade.CRITICA) in campos(r)


def test_arrecadacao_raiz_cnpj_divergente(hoje):
    b = _arrecadacao(cnpj_raiz="45723174")
    r = validar(DadosBoleto(b), Referencia(documento_beneficiario=CNPJ_OK), hoje)
    assert r.status == Status.INVALIDO
    assert ("documento_beneficiario.raiz_cnpj", Severidade.CRITICA) in campos(r)
