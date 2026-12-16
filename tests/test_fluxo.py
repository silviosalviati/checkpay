"""Fluxo completo: pasta -> worker -> banco, auditoria, arquivos e notificação."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DatabaseError

from apoio import CNPJ, linha, pdf_texto, textos
from boleto_servico import processamento
from boleto_servico.banco import agora, auditoria, documentos, notificacoes, verificar_auditoria

REF = {"documento_beneficiario": CNPJ, "valor": "1234.56", "vencimento": "2026-12-20", "banco": "341"}


def _ref(**kw):
    return json.dumps({**REF, **kw}).encode()


def _eventos(eng):
    with eng.connect() as c:
        return [r.evento for r in c.execute(select(auditoria).order_by(auditoria.c.id))]


def test_boleto_valido(cfg, eng, rodar):
    d = rodar({"b.pdf": pdf_texto(textos(linha())), "b.ref.json": _ref()})["b.pdf"]
    assert d.status == "VALIDO", d.relatorio
    assert d.linha_digitavel == linha()
    assert d.relatorio["referencia_conferida"] is True
    assert _eventos(eng) == ["RECEBIDO", "CONCLUIDO"]
    assert [p.name for p in cfg.processados.iterdir()] == [f"{d.id}.pdf"]
    assert not list(cfg.entrada.iterdir()) and not list(cfg.processando.iterdir())


@pytest.mark.parametrize("arquivo,ref,status,trecho", [
    (textos(linha()), _ref(valor="10.00"), "INVALIDO", "Valor difere do esperado"),
    (textos(linha(), valor="99,90"), None, "INVALIDO", "valor impresso"),
    (textos(linha(), cnpj="45.723.174/0001-10"), _ref(), "INVALIDO", "difere do cadastro"),
    (textos(linha()[:-6] + "999999"), None, "INVALIDO", "DV geral"),
    (textos(linha()), b"{quebrado", "REVISAR", "referência inválido"),
    (textos(linha()), b'{"valr": 1}', "REVISAR", "referência inválido"),
    (textos(linha()), b'{"nome_beneficiario": "X"}', "REVISAR", "Nome do beneficiário"),
    (["nada aqui"], None, "NAO_LIDO", "Nenhuma linha"),
])
def test_reprovacoes(rodar, sem_ocr, arquivo, ref, status, trecho):
    d = rodar({"b.pdf": pdf_texto(arquivo), **({"b.ref.json": ref} if ref else {})})["b.pdf"]
    assert d.status == status
    assert trecho in json.dumps(d.relatorio, ensure_ascii=False)


def test_mesmo_boleto_duas_vezes_vai_para_revisao(rodar):
    rodar({"a.pdf": pdf_texto(textos(linha()))})
    docs = rodar({"b.pdf": pdf_texto(textos(linha()))})
    assert docs["a.pdf"].status == "VALIDO" and docs["b.pdf"].status == "REVISAR"
    assert docs["b.pdf"].relatorio["duplicado_de"] == docs["a.pdf"].id


def test_aguarda_copia_terminar_e_ignora_parciais(cfg, rodar):
    conteudo = pdf_texto(textos(linha()))
    assert rodar({"b.pdf": conteudo[:100], "c.pdf.part": b"x", ".oculto": b"x"}, ciclos=1) == {}
    assert rodar({"b.pdf": conteudo}, ciclos=1) == {}  # mudou: espera mais um ciclo
    assert rodar(ciclos=1)["b.pdf"].status == "VALIDO"
    assert {p.name for p in cfg.entrada.iterdir()} == {"c.pdf.part", ".oculto"}


def test_formato_nao_suportado_vai_para_erro(cfg, rodar):
    d = rodar({"b.docx": b"PK"})["b.docx"]
    assert d.status == "ERRO" and len(list(cfg.erro.iterdir())) == 1


def test_falha_interna_repete_ate_o_limite(cfg, rodar, monkeypatch):
    def quebrar(*a):
        raise RuntimeError("bug")
    monkeypatch.setattr(processamento, "avaliar", quebrar)
    assert rodar({"b.pdf": b"%PDF-"}, ciclos=3)["b.pdf"].status == "PROCESSANDO"
    d = rodar(ciclos=2)["b.pdf"]
    assert d.status == "ERRO" and "3 tentativas" in d.relatorio["avisos"][0]


def test_retoma_arquivo_orfao_com_referencia(cfg, rodar):
    """Arquivo em processamento sem registro no banco (ex.: backup restaurado)."""
    (cfg.processando / "orfao.pdf").write_bytes(pdf_texto(textos(linha())))
    (cfg.processando / "orfao.ref.json").write_bytes(_ref(valor="1.00"))
    assert rodar()["(recuperado)"].status == "INVALIDO"


def test_banco_fora_do_ar_mantem_arquivo_na_entrada(cfg, rodar, monkeypatch):
    from boleto_servico import worker
    with monkeypatch.context() as m:
        m.setattr(worker, "registrar", lambda *a: (_ for _ in ()).throw(OSError("banco fora")))
        with pytest.raises(OSError):
            rodar({"b.pdf": pdf_texto(textos(linha()))})
        assert [p.name for p in cfg.entrada.iterdir()] == ["b.pdf"]
    assert rodar()["b.pdf"].status == "VALIDO"


def test_queda_entre_mover_referencia_e_documento(cfg, rodar, monkeypatch):
    from pathlib import Path
    original, falhou = Path.rename, []

    def rename(self, destino):
        if self.name == "b.pdf" and not falhou:
            falhou.append(1)
            raise OSError("queda")
        return original(self, destino)
    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(OSError):
        rodar({"b.pdf": pdf_texto(textos(linha())), "b.ref.json": _ref(valor="1.00")})
    assert rodar()["b.pdf"].status == "INVALIDO"  # a referência não se perdeu


# ---------------------------------------------------------------- LGPD

def test_nenhum_documento_em_claro_no_banco(cfg, eng, rodar):
    rodar({"boleto_52998224725.pdf": pdf_texto(textos(linha())),
           "boleto_52998224725.ref.json": _ref(documento_beneficiario="45.723.174/0001-10")})
    with eng.connect() as c:
        tudo = " ".join(str(r) for t in (documentos, auditoria, notificacoes) for r in c.execute(select(t)))
    assert "INVALIDO" in tudo and "****" in tudo
    for claro in ("52998224725", "529.982.247-25", "11222333000181", CNPJ, "0001-10", "Fulano"):
        assert claro not in tudo


def test_expurgo_apos_retencao(cfg, eng, rodar):
    rodar({"b.pdf": pdf_texto(textos(linha()))})
    assert list(cfg.processados.iterdir())
    with eng.begin() as c:
        c.execute(update(documentos).values(concluido_em=agora() - timedelta(days=cfg.retencao_dias + 1)))
    assert rodar(ciclos=1)["b.pdf"].arquivo_expurgado_em
    assert not list(cfg.processados.iterdir())
    assert _eventos(eng)[-1] == "ARQUIVO_EXPURGADO"


# ---------------------------------------------------------------- auditoria

def test_auditoria_e_somente_insercao(eng, rodar):
    rodar({"b.pdf": pdf_texto(textos(linha()))})
    for sql in ("UPDATE auditoria SET evento='X'", "DELETE FROM auditoria"):
        with pytest.raises(DatabaseError), eng.begin() as c:
            c.execute(text(sql))


def test_auditoria_detecta_adulteracao(cfg, eng, rodar):
    rodar({"b.pdf": pdf_texto(textos(linha()))})
    with eng.connect() as c:
        assert verificar_auditoria(c, cfg)["integra"] is True
    with eng.begin() as c:
        c.execute(text("DROP TRIGGER auditoria_sem_update"))
        c.execute(text("UPDATE auditoria SET detalhes='{}' WHERE id=1"))
    with eng.connect() as c:
        assert verificar_auditoria(c, cfg)["primeiro_registro_invalido"] == 1


# ---------------------------------------------------------------- PDF com senha

@pytest.mark.parametrize("configuradas,ref,status,trecho", [
    (None, None, "ERRO", "nenhuma senha foi informada"),
    ("000, 111", None, "ERRO", "nenhuma das senhas"),
    ("000, segredo9", None, "VALIDO", None),
    (None, b'{"senha_pdf": "segredo9"}', "VALIDO", None),
    (None, _ref(senha_pdf="segredo9", valor="1.00"), "INVALIDO", "Valor difere"),
])
def test_pdf_com_senha(cfg, eng, rodar, configuradas, ref, status, trecho):
    from pydantic import SecretStr
    cfg.pdf_senhas = SecretStr(configuradas) if configuradas else None
    d = rodar({"b.pdf": pdf_texto(textos(linha()), senha="segredo9"), **({"b.ref.json": ref} if ref else {})})["b.pdf"]
    rel = json.dumps(d.relatorio, ensure_ascii=False)
    assert d.status == status and (trecho or "") in rel
    if status == "VALIDO":
        assert d.relatorio["referencia_conferida"] is False  # só a senha não é referência
    with eng.connect() as c:
        assert "segredo9" not in rel + str(c.execute(select(auditoria)).all())


def test_reenvio_de_boleto_bloqueado_nao_e_duplicidade(rodar):
    rodar({"a.pdf": pdf_texto(textos(linha(), valor="99,90"))})
    docs = rodar({"b.pdf": pdf_texto(textos(linha()))})
    assert (docs["a.pdf"].status, docs["b.pdf"].status) == ("INVALIDO", "VALIDO")
