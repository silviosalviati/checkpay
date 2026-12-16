"""Tabela de bancos (código COMPE).

SUPOSIÇÃO: lista parcial e estática, suficiente para a POC. Em produção, carregar
a relação oficial de participantes do STR publicada pelo Banco Central (CSV com
COMPE + ISPB) e versionar a data de atualização.
"""
BANCOS_COMPE: dict[str, str] = {
    "001": "Banco do Brasil",
    "004": "Banco do Nordeste",
    "021": "Banestes",
    "033": "Santander",
    "037": "Banpará",
    "041": "Banrisul",
    "070": "BRB",
    "077": "Banco Inter",
    "085": "Ailos",
    "104": "Caixa Econômica Federal",
    "136": "Unicred",
    "208": "BTG Pactual",
    "212": "Banco Original",
    "237": "Bradesco",
    "260": "Nu Pagamentos",
    "318": "Banco BMG",
    "336": "C6 Bank",
    "341": "Itaú Unibanco",
    "389": "Banco Mercantil do Brasil",
    "422": "Banco Safra",
    "633": "Banco Rendimento",
    "655": "Banco Votorantim",
    "745": "Citibank",
    "748": "Sicredi",
    "756": "Sicoob",
}


def nome_banco(codigo: str) -> str | None:
    return BANCOS_COMPE.get(codigo)
