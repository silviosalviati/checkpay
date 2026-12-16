"""A resposta central: o boleto é verdadeiro ou falso, e por quê.

O arquivo sozinho prova que um boleto é FALSO, nunca que é verdadeiro: um golpista gera
um código perfeito para a própria conta. Por isso VERDADEIRO exige o que o banco mostrou.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .contas_a_pagar import BANCO_DIVERGENTE, Item

TITULOS = {
    "FALSO": "Falso ou adulterado",
    "SUSPEITO": "Suspeito",
    "NAO_CONFIRMADO": "Ainda não confirmado",
    "PARECE_VERDADEIRO": "Parece verdadeiro",
    "VERDADEIRO": "Verdadeiro",
    "NAO_VERIFICADO": "Não foi possível verificar",
    "EM_ANALISE": "Em análise",
}


@dataclass
class Veredito:
    resultado: str
    titulo: str
    motivos: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def julgar(i: Item) -> Veredito:
    """`i` precisa vir de `contas_a_pagar.carregar`, que preenche sinais e adulterações."""
    def resposta(resultado: str, *motivos: str) -> Veredito:
        return Veredito(resultado, TITULOS[resultado], list(dict.fromkeys(motivos)))

    divergencias = i.relatorio.get("divergencias") or []
    avisos = i.relatorio.get("avisos") or []
    criticas = [d["motivo_da_falha"] for d in divergencias if d["severidade"] == "CRITICA"]
    duvidas = [d["motivo_da_falha"] for d in divergencias if d["severidade"] in ("ALTA", "MEDIA")] + avisos
    altos = [s.texto for s in i.sinais if s.nivel == "ALTO"]

    if i.status in ("PENDENTE", "PROCESSANDO"):
        return resposta("EM_ANALISE", "O boleto ainda está sendo lido")
    certezas = [t for t in i.adulteracoes if "Não pague" in t]
    if i.conta_bloqueada:
        certezas.append("A conta que recebe está bloqueada por golpe")
    if i.situacao == "REJEITADO" and i.doc.justificativa == BANCO_DIVERGENTE:
        certezas.append(BANCO_DIVERGENTE)
    if certezas:
        return resposta("FALSO", *certezas, *criticas, *altos)
    if i.status in ("NAO_LIDO", "ERRO"):
        return resposta("NAO_VERIFICADO", *avisos)
    if i.status == "INVALIDO":
        if any("por OCR" in a for a in avisos):  # foto ruim não é prova de fraude
            return resposta("SUSPEITO", *avisos, *criticas)
        return resposta("FALSO", *criticas, *altos)
    if i.banco_conferido:
        return resposta("VERDADEIRO", "O banco mostrou o mesmo beneficiário do cadastro")
    suspeitas = [*altos, *i.adulteracoes, *duvidas]
    if i.conta_situacao == "RECUSADO":
        suspeitas.insert(0, "A conta que recebe foi recusada por um aprovador")
    if suspeitas:
        return resposta("SUSPEITO", *suspeitas)
    if i.conta_situacao == "CONFIAVEL":
        return resposta("PARECE_VERDADEIRO", "O código confere e o dinheiro vai para a conta já confirmada deste fornecedor",
                        "Para ter certeza, confira no banco o nome de quem recebe")
    return resposta("NAO_CONFIRMADO", "O código confere, mas esta conta nunca foi confirmada. "
                                      "Um boleto falso bem feito chega exatamente assim")
