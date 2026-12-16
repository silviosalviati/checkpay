"""Geração de boletos sintéticos (PDF com texto e imagem) para os testes."""
from datetime import date
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfgen import canvas

from boleto_validator.codigos import barras_bancario_para_linha, montar_barras_bancario
from boleto_validator.vencimento import data_para_fator

CNPJ = "11.222.333/0001-81"
CPF_PAGADOR = "529.982.247-25"


def linha(valor=123456, banco="341", venc=date(2026, 12, 20), livre="1090000123456789012345678") -> str:
    return barras_bancario_para_linha(montar_barras_bancario(banco, data_para_fator(venc), valor, livre))


def formatar(l: str) -> str:
    return f"{l[:5]}.{l[5:10]} {l[10:15]}.{l[15:21]} {l[21:26]}.{l[26:32]} {l[32]} {l[33:]}"


def textos(l: str, valor="1.234,56", cnpj=CNPJ, venc="20/12/2026") -> list[str]:
    return ["Recibo do Pagador", f"341-7  {formatar(l)}", "Beneficiario: Fornecedor Exemplo Ltda",
            f"CNPJ: {cnpj}", f"Vencimento: {venc}", f"Valor do documento: {valor}",
            f"Pagador: Fulano de Tal CPF: {CPF_PAGADOR}"]


def pdf_texto(*paginas: list[str], senha: str | None = None) -> bytes:
    buf = BytesIO()
    c = canvas.Canvas(buf, encrypt=senha)
    for linhas in paginas:
        for i, t in enumerate(linhas):
            c.drawString(40, 780 - 30 * i, t)
        c.showPage()
    c.save()
    return buf.getvalue()


def imagem(linhas: list[str]) -> Image.Image:
    img = Image.new("RGB", (2000, 900), "white")
    d = ImageDraw.Draw(img)
    for i, t in enumerate(linhas):
        d.text((60, 60 + 110 * i), t, fill="black", font=ImageFont.load_default(44))
    return img


def em_bytes(img: Image.Image, formato: str) -> bytes:
    buf = BytesIO()
    img.save(buf, formato)
    return buf.getvalue()
