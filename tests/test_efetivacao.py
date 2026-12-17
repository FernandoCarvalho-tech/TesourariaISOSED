"""Testes das regras de efetivação e de comprovantes (sem Flask e sem banco)."""

import io
from datetime import date
from decimal import Decimal as D

import pytest
from PIL import Image

import efetivacao as ef


@pytest.mark.parametrize("texto, esperado", [
    ("545.24", D("545.24")), ("545,24", D("545.24")), ("1.234,56", D("1234.56")),
    ("R$ 10", D("10.00")), ("", D("0.00")), (None, D("0.00")), ("181.745", D("181.75")),
])
def test_ler_valor(texto, esperado):
    assert ef.ler_valor(texto, "x") == esperado


@pytest.mark.parametrize("texto", ["abc", "-1", "1,2,3"])
def test_ler_valor_invalido(texto):
    with pytest.raises(ef.EntradaInvalida):
        ef.ler_valor(texto, "x")


@pytest.mark.parametrize("mes", ["2026-13", "2026-1", "26-12", "2026-12'; drop", ""])
def test_validar_mes_recusa(mes):
    with pytest.raises(ef.EntradaInvalida):
        ef.validar_mes(mes)


def test_data_envio_no_mes_seguinte_e_aceita():
    assert ef.validar_data_envio("2027-01-07", "2026-12") == date(2027, 1, 7)


def test_data_envio_antes_do_mes_e_recusada():
    with pytest.raises(ef.EntradaInvalida):
        ef.validar_data_envio("2026-11-30", "2026-12")


def test_montar_saidas_pula_zero_e_marca_competencia():
    saidas = ef.montar_saidas("2026-12", {"sede": D("545.24"), "fundo": D("0"), "regional": D("181.75")})
    assert [s.chave for s in saidas] == ["sede", "regional"]
    assert all("ref. 12/2026" in s.motivo for s in saidas)


def test_montar_saidas_tudo_zero():
    with pytest.raises(ef.EntradaInvalida):
        ef.montar_saidas("2026-12", {})


def test_pdf_aceito_como_esta():
    dados = b"%PDF-1.4 conteudo"
    p = ef.preparar_comprovante("Comprovante Sede.PDF", dados, 1000)
    assert (p.mime, p.conteudo, p.nome) == ("application/pdf", dados, "Comprovante_Sede.pdf")


def test_pdf_grande_recusado():
    with pytest.raises(ef.ComprovanteInvalido):
        ef.preparar_comprovante("a.pdf", b"%PDF-" + b"0" * 2000, 1000)


def test_foto_grande_reduzida_para_jpeg():
    buf = io.BytesIO()
    Image.new("RGBA", (4000, 3000), (200, 10, 10, 255)).save(buf, "PNG")
    p = ef.preparar_comprovante("../../foto.png", buf.getvalue(), 3_000_000)
    assert p.mime == "image/jpeg" and p.nome == "foto.jpg"
    with Image.open(io.BytesIO(p.conteudo)) as img:
        assert max(img.size) == ef.LADO_MAX_IMAGEM


def test_arquivo_disfarcado_recusado():
    with pytest.raises(ef.ComprovanteInvalido):
        ef.preparar_comprovante("virus.pdf.jpg", b"MZ\x90\x00 executavel", 3_000_000)


def test_tamanho_legivel():
    assert ef.tamanho_legivel(512) == "512 B"
    assert ef.tamanho_legivel(2048) == "2 KB"
    assert ef.tamanho_legivel(3_250_000) == "3,1 MB"
