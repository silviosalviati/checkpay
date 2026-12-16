"""Motor determinístico de validação e diagnóstico de divergências.

Importante: "válido" aqui significa matematicamente consistente e aderente à
referência. Isso NÃO prova autenticidade (um fraudador pode gerar um boleto com
DVs corretos para a conta dele). A prova de registro exige consulta à CIP/banco
(DDA ou API de consulta de boleto), fora do escopo desta v1.
"""
from __future__ import annotations

import unicodedata
from datetime import date
from decimal import Decimal

from . import codigos as C
from .bancos import nome_banco
from .documentos import documento_valido, normalizar_documento, tipo_documento
from .modelos import DadosBoleto, Divergencia, Referencia, Resultado, Severidade, Status
from .vencimento import fator_para_data

SUPOSICOES_PADRAO = [
    "Validade matemática não prova autenticidade; falta consulta de registro (CIP/DDA/API do banco).",
    "Tabela COMPE parcial e estática; substituir pela lista oficial do BCB em produção.",
    "Fator de vencimento desambiguado por janela -3000/+5500 dias em relação à data de referência.",
    "Nome do beneficiário comparado de forma exata após normalização (sem fuzzy); similaridade fica para etapa com LLM/regra dedicada.",
]


def _normalizar_nome(nome: str) -> str:
    s = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode()
    return " ".join(s.upper().replace(".", " ").replace(",", " ").split())


class _Coletor:
    def __init__(self) -> None:
        self.itens: list[Divergencia] = []

    def add(self, campo, no_boleto, esperado, motivo, sev: Severidade) -> None:
        self.itens.append(Divergencia(campo, no_boleto, esperado, motivo, sev))


def _status(divs: list[Divergencia]) -> Status:
    sevs = {d.severidade for d in divs}
    if Severidade.CRITICA in sevs:
        return Status.INVALIDO
    if Severidade.ALTA in sevs or Severidade.MEDIA in sevs:
        return Status.REVISAR
    return Status.VALIDO


def validar(dados: DadosBoleto, ref: Referencia | None = None, hoje: date | None = None) -> Resultado:
    hoje = hoje or date.today()
    ref = ref or Referencia()
    col = _Coletor()
    digitos = C.so_digitos(dados.codigo)

    res = Resultado(status=Status.INVALIDO, tipo=None, codigo_barras=None, linha_digitavel=None,
                    suposicoes=list(SUPOSICOES_PADRAO))

    # 1. Formato e tipo
    if len(digitos) not in (44, 47, 48):
        col.add("codigo", digitos, "44, 47 ou 48 dígitos",
                f"Quantidade de dígitos inválida ({len(digitos)})", Severidade.CRITICA)
        res.divergencias = col.itens
        return res

    arrecadacao = digitos[0] == "8"
    if len(digitos) == 47 and arrecadacao or len(digitos) == 48 and not arrecadacao:
        col.add("codigo", digitos, "47 dígitos (bancário) ou 48 iniciando com 8 (arrecadação)",
                "Tamanho incompatível com o tipo indicado pelo 1º dígito", Severidade.CRITICA)
        res.divergencias = col.itens
        return res

    if arrecadacao:
        _validar_arrecadacao(digitos, dados, ref, col, res)
    else:
        _validar_bancario(digitos, dados, ref, col, res, hoje)

    if res.codigo_barras and dados.codigo_barras_lido:
        lido = C.so_digitos(dados.codigo_barras_lido)
        if lido != res.codigo_barras:
            col.add("codigo_barras", lido, res.codigo_barras,
                    "Código de barras lido não corresponde à linha digitável", Severidade.CRITICA)

    _validar_beneficiario(dados, ref, col, res)

    res.divergencias = col.itens
    res.status = _status(col.itens)
    return res


# ---------------------------------------------------------------- bancário

def _validar_bancario(digitos, dados, ref, col, res, hoje) -> None:
    res.tipo = C.TipoBoleto.BANCARIO.value
    if len(digitos) == 47:
        for e in C.dv_campos_linha_bancaria(digitos):
            col.add(e.campo, e.informado, e.calculado,
                    "Dígito verificador (módulo 10) do campo não confere: digitação errada ou adulteração",
                    Severidade.CRITICA)
        barras = C.linha_bancaria_para_barras(digitos)
        linha = digitos
    else:
        barras = digitos
        linha = C.barras_bancario_para_linha(digitos)
    res.codigo_barras, res.linha_digitavel = barras, linha

    dv_calc = C.dv_geral_bancario(barras)
    if barras[4] != str(dv_calc):
        col.add("codigo_barras.dv_geral", barras[4], str(dv_calc),
                "DV geral (módulo 11) não confere: algum dígito de banco, valor, vencimento ou campo livre foi alterado",
                Severidade.CRITICA)

    banco, moeda = barras[0:3], barras[3]
    fator, valor_cent = int(barras[5:9]), int(barras[9:19])
    valor = Decimal(valor_cent).scaleb(-2)

    if moeda != "9":
        col.add("moeda", moeda, "9", "Código de moeda diferente de Real (9)", Severidade.CRITICA)

    nb = nome_banco(banco)
    if nb is None:
        col.add("banco", banco, "código COMPE conhecido",
                "Banco não encontrado na tabela COMPE local", Severidade.ALTA)
    if ref.banco and banco != ref.banco.zfill(3):
        col.add("banco", banco, ref.banco.zfill(3),
                "Banco emissor diverge do banco cadastrado do beneficiário", Severidade.CRITICA)
    if dados.banco_impresso and banco != C.so_digitos(dados.banco_impresso)[:3].zfill(3):
        col.add("banco", banco, C.so_digitos(dados.banco_impresso)[:3],
                "Banco do código difere do banco impresso no cabeçalho do boleto", Severidade.CRITICA)

    venc = None
    if fator != 0:
        try:
            venc = fator_para_data(fator, hoje)
        except ValueError as exc:
            col.add("vencimento", fator, "fator 1000-9999 em janela válida", str(exc), Severidade.CRITICA)

    res.dados_decodificados = {
        "banco": banco, "nome_banco": nb, "moeda": moeda,
        "fator_vencimento": fator, "vencimento": venc, "valor": valor,
        "campo_livre": barras[19:44],
    }

    _comparar_valor(valor, dados, ref, col, permite_zero=True)

    if venc is not None:
        if dados.vencimento_impresso and dados.vencimento_impresso != venc:
            col.add("vencimento", venc, dados.vencimento_impresso,
                    "Vencimento codificado difere do vencimento impresso", Severidade.ALTA)
        if ref.vencimento and ref.vencimento != venc:
            col.add("vencimento", venc, ref.vencimento,
                    "Vencimento difere do esperado", Severidade.MEDIA)
        if venc < hoje:
            col.add("vencimento", venc, f">= {hoje}",
                    "Boleto vencido (pode haver juros/multa ou não ser mais aceito)", Severidade.BAIXA)


# ------------------------------------------------------------- arrecadação

def _validar_arrecadacao(digitos, dados, ref, col, res) -> None:
    res.tipo = C.TipoBoleto.ARRECADACAO.value
    ident = digitos[2]
    if ident not in "6789":
        col.add("identificador_valor", ident, "6, 7, 8 ou 9",
                "Identificador de valor inválido: impossível determinar o módulo do DV", Severidade.CRITICA)
        return

    if len(digitos) == 48:
        for e in C.dv_blocos_linha_arrecadacao(digitos):
            col.add(e.campo, e.informado, e.calculado,
                    "DV do bloco não confere: digitação errada ou adulteração", Severidade.CRITICA)
        barras = C.linha_arrecadacao_para_barras(digitos)
        linha = digitos
    else:
        barras = digitos
        linha = C.barras_arrecadacao_para_linha(digitos)
    res.codigo_barras, res.linha_digitavel = barras, linha

    dv_calc = C.dv_geral_arrecadacao(barras)
    if barras[3] != str(dv_calc):
        col.add("codigo_barras.dv_geral", barras[3], str(dv_calc),
                "DV geral não confere: algum dígito do código foi alterado", Severidade.CRITICA)

    segmento = barras[1]
    valor = Decimal(int(barras[4:15])).scaleb(-2)
    empresa = barras[15:23] if segmento == "6" else barras[15:19]
    res.dados_decodificados = {
        "segmento": segmento,
        "identificador_valor": ident,
        "valor_efetivo": ident in ("6", "8"),
        "valor": valor,
        "identificacao_empresa": empresa,
    }
    if ident in ("6", "8"):
        _comparar_valor(valor, dados, ref, col, permite_zero=False)

    # Segmento 6: posições 16-23 = raiz (8 primeiros) do CNPJ do órgão/empresa
    if segmento == "6" and ref.documento_beneficiario:
        raiz = normalizar_documento(ref.documento_beneficiario)[:8]
        if raiz != empresa:
            col.add("documento_beneficiario.raiz_cnpj", empresa, raiz,
                    "Raiz do CNPJ codificada no código de barras difere do beneficiário esperado",
                    Severidade.CRITICA)


# ------------------------------------------------------------ comuns

def _comparar_valor(valor: Decimal, dados, ref, col, permite_zero: bool) -> None:
    if valor == 0:
        if permite_zero:
            col.add("valor", valor, None, "Valor zerado no código (valor livre/em aberto)", Severidade.BAIXA)
        return
    if dados.valor_impresso is not None and Decimal(dados.valor_impresso) != valor:
        col.add("valor", valor, Decimal(dados.valor_impresso),
                "Valor codificado no código difere do valor impresso: indício clássico de adulteração",
                Severidade.CRITICA)
    if ref.valor is not None and abs(valor - Decimal(ref.valor)) > ref.tolerancia_valor:
        col.add("valor", valor, Decimal(ref.valor),
                f"Valor difere do esperado além da tolerância ({ref.tolerancia_valor})", Severidade.CRITICA)


def _validar_beneficiario(dados, ref, col, res) -> None:
    doc = dados.documento_beneficiario
    if doc:
        if tipo_documento(doc) is None or not documento_valido(doc):
            col.add("documento_beneficiario", doc, "CPF/CNPJ com DV válido",
                    "CPF/CNPJ do beneficiário inválido (DV ou formato)", Severidade.CRITICA)
        if ref.documento_beneficiario and normalizar_documento(doc) != normalizar_documento(ref.documento_beneficiario):
            col.add("documento_beneficiario", doc, ref.documento_beneficiario,
                    "CPF/CNPJ do beneficiário difere do cadastro de referência", Severidade.CRITICA)
    elif ref.documento_beneficiario and res.tipo == C.TipoBoleto.BANCARIO.value:
        col.add("documento_beneficiario", None, ref.documento_beneficiario,
                "CPF/CNPJ do beneficiário não informado no boleto: impossível conferir", Severidade.ALTA)

    if dados.nome_beneficiario and ref.nome_beneficiario:
        if _normalizar_nome(dados.nome_beneficiario) != _normalizar_nome(ref.nome_beneficiario):
            col.add("nome_beneficiario", dados.nome_beneficiario, ref.nome_beneficiario,
                    "Nome do beneficiário difere do cadastro (comparação exata normalizada)", Severidade.MEDIA)
