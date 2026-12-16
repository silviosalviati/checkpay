"""Leitura do arquivo: PDF/imagem -> linha digitável + campos impressos.

1. PDF com camada de texto: usa o texto (exato, sem risco de OCR).
2. Sem linha íntegra no texto, ou imagem: OCR (Tesseract), com várias tentativas.

Uma leitura de OCR só é aceita de imediato se todos os DVs conferem. Sem isso, o
melhor candidato segue para o motor, que o reprova: nada é "corrigido" em silêncio.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
import pytesseract
import zxingcpp
from PIL import Image, ImageOps, ImageSequence

from boleto_validator import DadosBoleto
from boleto_validator import codigos as C
from boleto_validator.bancos import BANCOS_COMPE
from boleto_validator.documentos import documento_valido, normalizar_documento, tipo_documento

from .config import Config
from .lgpd import RE_DOCUMENTO

MAX_PIXELS = 50_000_000
DPI_OCR = 300
LARGURA_MINIMA = 1800


class ErroExtracao(Exception):
    """Arquivo ilegível ou fora dos limites: repetir não resolve."""


@dataclass
class Leitura:
    linha: str | None = None
    origem: str | None = None  # TEXTO ou OCR
    texto: str = ""            # só em memória: contém dados pessoais, nunca é gravado
    avisos: list[str] = field(default_factory=list)


# ------------------------------------------------------------ linha digitável

_CONFUSOES = str.maketrans("OoQDIl|SsBZz", "000011155822")


def _padroes(d: str) -> tuple[re.Pattern, re.Pattern]:
    s = r"[\s.,]{0,3}"
    ini, fim = f"(?<!{d})", f"(?!{d})"
    bancaria = s.join(f"{d}{{{n}}}" for n in (5, 5, 5, 6, 5, 6, 1, 14))
    arrecadacao = r"[\s.]{0,3}".join([rf"{d}{{11}}[\s.\-]{{0,3}}{d}"] * 4)
    # lookahead: permite candidatos sobrepostos
    return tuple(re.compile(f"{ini}(?=({p}){fim})") for p in (bancaria, arrecadacao))


_PADROES = _padroes(r"\d")
_PADROES_OCR = _padroes(r"[0-9OoQDIl|SsBZz]")


def linha_integra(linha: str) -> bool:
    """True se todos os dígitos verificadores conferem."""
    if len(linha) == 47 and linha[0] != "8":
        return not C.dv_campos_linha_bancaria(linha) and (
            (b := C.linha_bancaria_para_barras(linha))[4] == str(C.dv_geral_bancario(b)))
    if len(linha) == 48 and linha[0] == "8" and linha[2] in "6789":
        return not C.dv_blocos_linha_arrecadacao(linha) and (
            (b := C.linha_arrecadacao_para_barras(linha))[3] == str(C.dv_geral_arrecadacao(b)))
    return False


def _juntar_pedacos(texto: str) -> list[str]:
    """Linhas íntegras formadas por pedaços vizinhos, quando o OCR cria espaços dentro dos campos."""
    achadas = []
    for linha_texto in texto.splitlines():
        pedacos = [re.sub(r"[.,\-]", "", p) for p in linha_texto.split()]
        for i in range(len(pedacos)):
            junto = ""
            for p in pedacos[i:]:
                if not p.isdecimal() or len(junto) > 48:
                    break
                junto += p
                if linha_integra(junto):
                    achadas.append(junto)
    return achadas


def buscar_linhas(texto: str, ocr: bool = False) -> tuple[list[str], list[str]]:
    """Retorna (íntegras, suspeitas), sem repetição e na ordem do texto."""
    integras: dict[str, None] = {}
    suspeitas: dict[str, None] = {}

    def coletar(padroes, traduzir: bool) -> None:
        for tam, inicio_8, padrao in ((47, False, padroes[0]), (48, True, padroes[1])):
            for m in padrao.finditer(texto):
                bruto = m[1].translate(_CONFUSOES) if traduzir else m[1]
                linha = C.so_digitos(bruto)
                if len(linha) != tam or (linha[0] == "8") != inicio_8:
                    continue
                if linha_integra(linha):
                    integras[linha] = None
                elif not traduzir:
                    suspeitas[linha] = None

    coletar(_PADROES, False)
    if ocr and not integras:
        # Reparos de leitura: só valem se todos os DVs conferirem.
        coletar(_PADROES_OCR, True)  # O->0, l->1...
        if not integras:
            integras.update(dict.fromkeys(_juntar_pedacos(texto)))  # "001 23.456782"
    return list(integras), list(suspeitas)


# ------------------------------------------------------------ arquivo -> páginas

def _tipo(conteudo: bytes) -> str:
    """Decide pelo conteúdo, não pela extensão."""
    if b"%PDF-" in conteudo[:1024]:
        return "PDF"
    if conteudo.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"II*\x00", b"MM\x00*")):
        return "IMAGEM"
    raise ErroExtracao("Formato não suportado: envie PDF, PNG, JPEG ou TIFF")


def _renderizar(pagina: pdfium.PdfPage) -> Image.Image:
    larg, alt = pagina.get_size()
    escala = min(DPI_OCR / 72, (MAX_PIXELS / max(larg * alt, 1)) ** 0.5)
    return pagina.render(scale=escala).to_pil()


def _ocr(img: Image.Image, psm: int, prazo: float, cfg: Config) -> str | None:
    """None quando o tempo acaba."""
    restante = prazo - time.monotonic()
    if restante <= 0:
        return None
    try:
        return pytesseract.image_to_string(img, lang=cfg.ocr_idioma, config=f"--psm {psm}",
                                           timeout=min(60, restante))
    except RuntimeError as exc:
        if isinstance(exc, pytesseract.TesseractError) or "timeout" not in str(exc).lower():
            raise
        return None


def _ler_imagem(img: Image.Image, prazo: float, cfg: Config) -> tuple[list[str], list[str], str, bool]:
    """Retorna (íntegras, suspeitas, texto, esgotou_tempo)."""
    img = ImageOps.autocontrast(ImageOps.exif_transpose(img).convert("L"))
    if img.width < LARGURA_MINIMA:
        fator = LARGURA_MINIMA / img.width
        if img.width * img.height * fator**2 <= MAX_PIXELS:
            img = img.resize((LARGURA_MINIMA, round(img.height * fator)), Image.Resampling.LANCZOS)

    suspeitas, texto_base = [], ""
    for psm, graus in ((6, 0), (11, 0), (4, 0), (6, 90), (6, 270), (6, 180)):
        texto = _ocr(img.rotate(graus, expand=True) if graus else img, psm, prazo, cfg)
        if texto is None:
            return [], suspeitas, texto_base, True
        integras, susp = buscar_linhas(texto, ocr=True)
        if integras:
            return integras, [], texto, False
        if susp and not suspeitas:
            suspeitas, texto_base = susp, texto
    return [], suspeitas, texto_base, False


def extrair(caminho: Path, cfg: Config, senha: str | None = None, ao_ler_imagem=None) -> Leitura:
    """`ao_ler_imagem(pagina)` é chamada antes de cada página que precisa de OCR, a parte demorada."""
    if caminho.stat().st_size > cfg.max_arquivo_mb * 1024 * 1024:
        raise ErroExtracao(f"Arquivo maior que {cfg.max_arquivo_mb} MB")
    conteudo = caminho.read_bytes()
    if _tipo(conteudo) == "IMAGEM":
        return _extrair_imagem(conteudo, cfg, ao_ler_imagem)
    return _extrair_pdf(conteudo, cfg, senha, ao_ler_imagem)


def _abrir_pdf(conteudo: bytes, cfg: Config, senha: str | None) -> pdfium.PdfDocument:
    """Tenta sem senha, com a senha do arquivo e com as configuradas. Não tenta adivinhar."""
    configuradas = cfg.pdf_senhas.get_secret_value().split(",") if cfg.pdf_senhas else []
    senhas = [s for s in (senha, *(c.strip() for c in configuradas)) if s]
    for tentativa in (None, *senhas):
        try:
            return pdfium.PdfDocument(conteudo, password=tentativa)
        except pdfium.PdfiumError as exc:
            if "password" not in str(exc).lower():
                raise ErroExtracao("PDF corrompido") from exc
    raise ErroExtracao("PDF protegido por senha: " + (
        "nenhuma das senhas informadas abriu o arquivo" if senhas else "nenhuma senha foi informada"))


def _extrair_pdf(conteudo: bytes, cfg: Config, senha: str | None, ao_ler_imagem=None) -> Leitura:
    pdf = _abrir_pdf(conteudo, cfg, senha)
    try:
        total = len(pdf)
        indices = range(min(total, cfg.max_paginas))
        avisos = []
        if total > cfg.max_paginas:
            avisos.append(f"Documento com {total} páginas: só as {cfg.max_paginas} primeiras foram lidas")

        textos = [pdf[i].get_textpage().get_text_range() for i in indices]
        achados = [buscar_linhas(t) for t in textos]
        if any(integras for integras, _ in achados):
            # No texto não há erro de leitura: linha suspeita ao lado de uma íntegra também conta.
            return _montar([(i + s, t) for (i, s), t in zip(achados, textos)], "TEXTO", avisos)

        leitura = _extrair_ocr((_renderizar(pdf[i]) for i in indices), avisos, cfg, ao_ler_imagem)
        if leitura.linha and linha_integra(leitura.linha):
            if any(s for _, s in achados):
                leitura.avisos.append("Camada de texto do PDF traz linha digitável diferente da imagem")
            return leitura
        if any(s for _, s in achados):
            return _montar([(s, t) for (_, s), t in zip(achados, textos)], "TEXTO", avisos)
        return leitura
    except pdfium.PdfiumError as exc:
        raise ErroExtracao("Falha ao ler páginas do PDF") from exc
    finally:
        pdf.close()


def contar_paginas(caminho: Path, cfg: Config) -> int:
    conteudo = caminho.read_bytes()
    try:
        if _tipo(conteudo) == "IMAGEM":
            with Image.open(BytesIO(conteudo)) as img:
                return getattr(img, "n_frames", 1)
        pdf = _abrir_pdf(conteudo, cfg, None)
        try:
            return len(pdf)
        finally:
            pdf.close()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ErroExtracao("Imagem corrompida ou ilegível") from exc


def pagina_para_ver(caminho: Path, cfg: Config, n: int) -> Image.Image:
    """Página `n` (a partir de 0) como imagem de até 1400 px de largura, para o painel."""
    conteudo = caminho.read_bytes()
    try:
        if _tipo(conteudo) == "IMAGEM":
            with Image.open(BytesIO(conteudo)) as img:
                img.seek(n)
                if img.width * img.height > MAX_PIXELS:
                    raise ErroExtracao("Imagem com resolução acima do limite")
                saida = ImageOps.exif_transpose(img).convert("RGB")
        else:
            pdf = _abrir_pdf(conteudo, cfg, None)
            try:
                if n >= len(pdf):
                    raise ErroExtracao("Página não encontrada")
                larg, alt = pdf[n].get_size()
                saida = pdf[n].render(scale=min(1400 / max(larg, 1), 4000 / max(alt, 1))).to_pil().convert("RGB")
            finally:
                pdf.close()
    except (OSError, EOFError, SyntaxError, ValueError, pdfium.PdfiumError, Image.DecompressionBombError) as exc:
        raise ErroExtracao("Não foi possível mostrar esta página") from exc
    saida.thumbnail((1400, 4000))
    return saida


def _extrair_imagem(conteudo: bytes, cfg: Config, ao_ler_imagem=None) -> Leitura:
    try:
        with Image.open(BytesIO(conteudo)) as img:
            quadros = getattr(img, "n_frames", 1)
            avisos = []
            if quadros > cfg.max_paginas:
                avisos.append(f"Imagem com {quadros} páginas: só as {cfg.max_paginas} primeiras foram lidas")

            def paginas():
                for n, q in enumerate(ImageSequence.Iterator(img)):
                    if n >= cfg.max_paginas:
                        return
                    if q.width * q.height > MAX_PIXELS:  # antes de descomprimir
                        raise ErroExtracao("Imagem com resolução acima do limite")
                    yield q

            return _extrair_ocr(paginas(), avisos, cfg, ao_ler_imagem)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        # TesseractNotFoundError é OSError, mas é falha de ambiente: deve ser repetida.
        if isinstance(exc, pytesseract.TesseractNotFoundError):
            raise
        raise ErroExtracao("Imagem corrompida ou ilegível") from exc


def _extrair_ocr(paginas, avisos: list[str], cfg: Config, ao_ler_imagem=None) -> Leitura:
    prazo = time.monotonic() + cfg.ocr_orcamento_segundos
    lidas = []
    for n, img in enumerate(paginas, 1):
        if ao_ler_imagem:
            ao_ler_imagem(n)
        integras, suspeitas, texto, esgotou = _ler_imagem(img, prazo, cfg)
        lidas.append((integras, suspeitas, texto))
        if esgotou:
            avisos.append("Tempo de OCR esgotado: leitura incompleta")
            break
    if any(i for i, _, _ in lidas):
        return _montar([(i, t) for i, _, t in lidas], "OCR", avisos)
    leitura = _montar([(s[:1], t) for _, s, t in lidas], "OCR", avisos)
    if leitura.linha:
        leitura.avisos.append("DV não confere em leitura por OCR: pode ser erro de leitura; confira o original")
    return leitura


def _montar(paginas: list[tuple[list[str], str]], origem: str, avisos: list[str]) -> Leitura:
    distintas = list(dict.fromkeys(l for linhas, _ in paginas for l in linhas))
    if not distintas:
        return Leitura(avisos=avisos)
    linha = next((l for l in distintas if linha_integra(l)), distintas[0])
    if len(distintas) > 1:
        avisos.append(f"{len(distintas)} linhas digitáveis diferentes no documento: só a primeira foi validada")
    texto = next(t for linhas, t in paginas if linha in linhas)
    return Leitura(linha, origem, texto, avisos)


# ------------------------------------------------------------ indícios no arquivo

DPI_BARRAS = 200
# Editores de uso manual. Bibliotecas de emissores (iText, Crystal etc.) são normais em boletos.
_EDITORES = re.compile(r"photoshop|illustrator|coreldraw|canva|inkscape|gimp|sejda|ilovepdf|smallpdf|pdfescape|"
                       r"pdf-?xchange editor|foxit.*editor|nitro|wondershare|pdfelement|microsoft.*word|libreoffice",
                       re.IGNORECASE)


@dataclass
class Indicios:
    codigos: list[str] = field(default_factory=list)  # códigos de barras de boleto, com DV correto
    pix: list[str] = field(default_factory=list)      # nome do recebedor em cada QR Pix
    editor: str | None = None
    regravado: bool = False


def _recebedor_pix(emv: str) -> str:
    """Campo 59 do QR (formato TLV: 2 dígitos de código, 2 de tamanho)."""
    i = 0
    while i + 4 <= len(emv) and emv[i:i + 4].isdecimal():
        fim = i + 4 + int(emv[i + 2:i + 4])
        if emv[i:i + 2] == "59":
            return emv[i + 4:fim]
        i = fim
    return "não identificado"


def _barras_integras(b: str) -> bool:
    if len(b) != 44 or not b.isdecimal():
        return False
    if b[0] != "8":
        return b[4] == str(C.dv_geral_bancario(b))
    return b[2] in "6789" and b[3] == str(C.dv_geral_arrecadacao(b))


def colher_indicios(caminho: Path, cfg: Config, senha: str | None = None) -> Indicios:
    """Lê as imagens de código de barras e QR, que um golpista costuma esquecer de trocar (ou troca sozinhas)."""
    conteudo, out = caminho.read_bytes(), Indicios()
    try:
        if _tipo(conteudo) == "PDF":
            pdf = _abrir_pdf(conteudo, cfg, senha)
            try:
                meta = pdf.get_metadata_dict()
                achado = _EDITORES.search(f"{meta.get('Producer', '')} {meta.get('Creator', '')}")
                out.editor = achado[0] if achado else None
                out.regravado = conteudo.count(b"%%EOF") > (2 if b"/Linearized" in conteudo[:2048] else 1)
                for n in range(min(len(pdf), cfg.max_paginas)):
                    larg, alt = pdf[n].get_size()
                    escala = min(DPI_BARRAS / 72, (MAX_PIXELS / max(larg * alt, 1)) ** 0.5)
                    _ler_codigos(pdf[n].render(scale=escala).to_pil(), out)
            finally:
                pdf.close()
        else:
            with Image.open(BytesIO(conteudo)) as img:
                for n, q in enumerate(ImageSequence.Iterator(img)):
                    if n >= cfg.max_paginas or q.width * q.height > MAX_PIXELS:
                        break
                    _ler_codigos(ImageOps.exif_transpose(q).convert("L"), out)
    except (OSError, SyntaxError, ValueError, pdfium.PdfiumError, Image.DecompressionBombError) as exc:
        raise ErroExtracao("Falha ao examinar o arquivo") from exc
    return out


def _ler_codigos(img: Image.Image, out: Indicios) -> None:
    for b in zxingcpp.read_barcodes(img.convert("L")):
        if _barras_integras(b.text) and b.text not in out.codigos:
            out.codigos.append(b.text)
        elif "br.gov.bcb.pix" in b.text.lower() and (nome := _recebedor_pix(b.text)) not in out.pix:
            out.pix.append(nome)


def _dv_compe(banco: str) -> str:
    dv = 11 - sum(int(d) * p for d, p in zip(banco, (4, 3, 2))) % 11
    return {10: "X", 11: "0"}.get(dv, str(dv))


def _banco_impresso(texto: str, banco_do_codigo: str) -> str | None:
    """Banco do cabeçalho ("237-2"), só quando nenhum dos impressos é o do código."""
    achados = [m[1] for m in re.finditer(r"(?<![\d.\-/])(\d{3}) ?- ?([\dX])(?![\d.\-/])", texto)
               if m[1] in BANCOS_COMPE and (m[2] == _dv_compe(m[1]) or (m[1], m[2]) == ("104", "0"))]
    return achados[0] if achados and banco_do_codigo not in achados else None


# ------------------------------------------------------------ campos impressos

_RE_VALOR = re.compile(r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+|\d+),(\d{2})(?!\d)")
_RE_DATA = re.compile(r"(?<!\d)(\d{2})/(\d{2})/(\d{4})(?!\d)")


def _valores(texto: str) -> list[Decimal]:
    return [Decimal(m[1].replace(".", "") + "." + m[2]) for m in _RE_VALOR.finditer(texto)]


def _datas(texto: str) -> list[date]:
    out = []
    for m in _RE_DATA.finditer(texto):
        try:
            out.append(datetime.strptime(m[0], "%d/%m/%Y").date())
        except ValueError:
            pass
    return out


def _impresso(texto: str, rotulo: str, ler, codificado):
    """Campo impresso a confrontar com o código.

    A posição do valor em relação ao rótulo varia por banco. Por isso, só há
    divergência se o dado codificado não aparece em lugar nenhum do documento.
    """
    if codificado is not None and codificado in ler(texto):
        return codificado
    m = re.search(rotulo, texto, re.IGNORECASE)
    return next(iter(ler(texto[m.end():m.end() + 250])), None) if m else None


_RE_ROTULO_DOC = re.compile(r"(?:CPF|CNPJ|MF)[\s:./\-]*$", re.IGNORECASE)


def _documentos_no_trecho(trecho: str) -> list[str]:
    """Só o que se apresenta como CPF/CNPJ: com pontuação, ou logo após o rótulo.

    Nosso Número e Nº do Documento costumam ter 11 dígitos soltos e não são CPF.
    """
    return [m[0] for m in RE_DOCUMENTO.finditer(trecho)
            if re.search(r"\d-\d{2}$", m[0]) and "." in m[0] or _RE_ROTULO_DOC.search(trecho[:m.start()])]


def _documento_beneficiario(texto: str, origem: str | None, esperado: str | None) -> str | None:
    texto = re.sub(r"recibo\s+do\s+(pagador|sacado)", " ", texto, flags=re.IGNORECASE)
    # "beneficiário" também aparece nas instruções: olha o que vem depois de cada ocorrência.
    docs: list[str] = []
    for m in re.finditer(r"benefici[aá]rio|cedente", texto, re.IGNORECASE):
        trecho = re.split(r"pagador|sacado", texto[m.end():], maxsplit=1, flags=re.IGNORECASE)[0]
        docs += _documentos_no_trecho(trecho)
    validos = [d for d in docs if documento_valido(d)]
    if esperado:
        for d in validos:
            if normalizar_documento(d) == normalizar_documento(esperado):
                return d
    if validos:
        return next((d for d in validos if tipo_documento(d) == "CNPJ"), validos[0])
    # Com DV errado: no texto é do documento; no OCR pode ser só leitura ruim.
    return docs[0] if docs and origem == "TEXTO" else None


def dados_do_boleto(leitura: Leitura, valor: Decimal | None, vencimento: date | None,
                    documento_esperado: str | None = None, lidos: list[str] | None = None) -> DadosBoleto:
    """Campos impressos; `valor` e `vencimento` são os decodificados da linha."""
    t, linha = leitura.texto, leitura.linha or ""
    bancaria = len(linha) == 47
    barras = C.linha_bancaria_para_barras(linha) if bancaria else C.linha_arrecadacao_para_barras(linha)
    return DadosBoleto(
        codigo=linha,
        # Carnê traz vários códigos: basta um ser o da linha digitável.
        codigo_barras_lido=(barras if barras in lidos else lidos[0]) if lidos else None,
        banco_impresso=_banco_impresso(t, linha[:3]) if bancaria and leitura.origem == "TEXTO" else None,
        documento_beneficiario=_documento_beneficiario(t, leitura.origem, documento_esperado),
        valor_impresso=_impresso(t, r"valor\s+(do\s+documento|cobrado|total)", _valores, valor),
        vencimento_impresso=_impresso(t, r"vencimento", _datas, vencimento),
    )
