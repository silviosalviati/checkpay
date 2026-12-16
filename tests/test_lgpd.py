import logging

import pytest

from boleto_servico.lgpd import FormatterLGPD, mascarar, mascarar_texto


@pytest.mark.parametrize("texto", [
    "CPF 529.982.247-25", "52998224725", "boleto_52998224725.pdf", "cpf52998224725",
    "529 982 247 25", "529.982.247-24",  # DV errado também
    "CNPJ 11.222.333/0001-81", "11222333000181", "nf-11222333000181.pdf",
    "12.ABC.345/01DE-35", "12ABC34501DE35",
])
def test_mascara_documento_em_texto_livre(texto):
    saida = mascarar_texto(texto)
    assert "**" in saida
    for trecho in ("529", "0001", "000181", "01DE"):
        assert trecho not in saida


@pytest.mark.parametrize("texto", [
    "R$ 1.234.567,89", "20/12/2026", "2026-12-20T10:00:00.123456+00:00",
    "34191090080012345678190123456783214780000123456",           # linha digitável
    "3f2b8c1e-1234-4abc-9def-a12345678901",                      # UUID com 11 dígitos seguidos
    "a12345678901b" + "c" * 51,                                  # SHA-256 idem
])
def test_nao_altera_o_que_nao_e_documento(texto):
    assert mascarar_texto(texto) == texto


def test_mascara_estruturas():
    assert "529" not in str(mascarar({"a": ["x 529.982.247-25", {"b": "52998224725"}], "n": 1}))


def test_log_mascara_argumentos_e_traceback():
    try:
        raise ValueError("falhou para 529.982.247-25")
    except ValueError:
        import sys
        r = logging.LogRecord("x", logging.ERROR, "", 0, "doc %s", ("52998224725",), sys.exc_info())
    saida = FormatterLGPD("%(message)s").format(r)
    assert "Traceback" in saida and "529" not in saida
