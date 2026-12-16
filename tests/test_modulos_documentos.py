from datetime import date

import pytest

from boleto_validator.documentos import cnpj_valido, cpf_valido, mascarar_documento
from boleto_validator.modulos import modulo10, modulo11_arrecadacao, modulo11_bancario
from boleto_validator.vencimento import data_para_fator, fator_para_data


def test_modulo10_campo1_exemplo_bb():
    assert modulo10("001905009") == 5


def test_modulo11_bancario_resultado_0_10_11_vira_1():
    # força o caso "resto 0/1" via busca: garante que nunca retorna 0 nem >9
    for n in range(0, 2000):
        dv = modulo11_bancario(f"{n:043d}")
        assert 1 <= dv <= 9


def test_modulo11_arrecadacao_faixa():
    for n in range(0, 2000):
        assert 0 <= modulo11_arrecadacao(f"{n:043d}") <= 9


def test_cpf_cnpj():
    assert cpf_valido("529.982.247-25")
    assert not cpf_valido("529.982.247-24")
    assert not cpf_valido("111.111.111-11")
    assert cnpj_valido("11.222.333/0001-81")
    assert not cnpj_valido("11.222.333/0001-82")


def test_cnpj_alfanumerico():
    # exemplo oficial da Receita Federal
    assert cnpj_valido("12.ABC.345/01DE-35")
    assert not cnpj_valido("12.ABC.345/01DE-36")


def test_mascara_pii():
    assert mascarar_documento("529.982.247-25") == "***.982.247-**"


@pytest.mark.parametrize("fator,ref,esperado", [
    (1000, date(2001, 1, 1), date(2000, 7, 3)),
    (9999, date(2025, 1, 1), date(2025, 2, 21)),
    (1000, date(2026, 12, 14), date(2025, 2, 22)),   # reinício do fator
    (1666, date(2026, 12, 14), date(2026, 12, 20)),
])
def test_fator_vencimento(fator, ref, esperado):
    assert fator_para_data(fator, ref) == esperado


def test_data_para_fator_roundtrip():
    for d in (date(2024, 5, 10), date(2025, 2, 22), date(2027, 3, 1)):
        assert fator_para_data(data_para_fator(d), date(2026, 12, 14)) == d
