"""Testes da regra de cálculo do fechamento (sem Flask e sem banco)."""

from decimal import Decimal as D

import pytest

import fechamento_calc as fc


# --- arredondamento -------------------------------------------------------------

@pytest.mark.parametrize("valor, esperado", [
    (181.745, D("181.75")),      # meio centavo sobe (float não pode virar 181.74)
    (545.235, D("545.24")),
    ("109.047", D("109.05")),
    (D("0.005"), D("0.01")),
    (None, D("0.00")),
    (10, D("10.00")),
])
def test_dinheiro_arredonda_meio_centavo_para_cima(valor, esperado):
    assert fc.dinheiro(valor) == esperado


# --- repasses -------------------------------------------------------------------

def test_novembro_2026_linhas_e_totais_batem_com_o_papel():
    """Caso real do fechamento de 11/2026 (bruto 3.634,90; dízimo do pastor 353,30)."""
    r = fc.calcular_repasses("3634.90", "353.30")
    assert (r.sede, r.fundo, r.regional) == (D("545.24"), D("109.05"), D("181.75"))
    # antes: 836,03 e 1.007,58 (soma de floats sem arredondar por linha)
    assert r.total_taxas == D("836.04")
    assert r.total_enviado_sede == D("1007.59")
    assert r.total_taxas == r.sede + r.fundo + r.regional


def test_dizimo_do_pastor_fora_das_saidas_por_padrao():
    r = fc.calcular_repasses("3634.90", "353.30")
    assert r.total_nas_saidas == D("836.04")


def test_dizimo_do_pastor_nas_saidas_quando_regra_ligada():
    r = fc.calcular_repasses("3634.90", "353.30", incluir_dizimo_pastor=True)
    assert r.total_nas_saidas == D("1189.34")


def test_bruto_zero_sem_repasses():
    r = fc.calcular_repasses(0, None)
    assert r.total_taxas == D("0.00") and r.total_nas_saidas == D("0.00")


def test_bruto_negativo_e_erro():
    with pytest.raises(ValueError):
        fc.calcular_repasses("-1")


# --- resumo do mês ----------------------------------------------------------------

def test_resumo_novembro_2026_taxas_entram_no_total_de_saidas():
    r = fc.calcular_repasses("3634.90", "353.30")
    res = fc.calcular_resumo("3634.90", "2330.37", r)
    assert res.total_despesas == D("2330.37")
    assert res.total_repasses == D("836.04")
    assert res.total_saidas == D("3166.41")
    assert res.saldo_mes == D("468.49")        # antes: 1.304,53 (sem as taxas)
    assert res.total_saidas + res.saldo_mes == res.total_bruto


def test_resumo_com_dizimo_do_pastor_nas_saidas():
    r = fc.calcular_repasses("3634.90", "353.30", incluir_dizimo_pastor=True)
    res = fc.calcular_resumo("3634.90", "2330.37", r)
    assert res.total_saidas == D("3519.71")
    assert res.saldo_mes == D("115.19")


def test_saldo_do_mes_pode_ser_negativo():
    r = fc.calcular_repasses("100.00")
    res = fc.calcular_resumo("100.00", "90.00", r)
    assert res.saldo_mes == D("-13.00")


# --- acumulado ----------------------------------------------------------------------

def test_acumulado_soma_mes_a_mes_ja_arredondado():
    # 0,10 * 23% por mês: 0,02 (0,015->0,02) + 0,00 (0,003) + 0,01 (0,005) = 0,03 por mês
    brutos = {"2026-10": "0.10", "2026-11": "0.10"}
    assert fc.repasses_acumulados(brutos) == D("0.06")
    # 23% do total (0,20) daria 0,05: mês a mês é o que bate com os PDFs mensais
    assert fc.calcular_repasses("0.20").total_taxas == D("0.05")


def test_acumulado_inclui_dizimo_do_pastor_so_com_regra_ligada():
    brutos = {"2026-10": "1000", "2026-11": "1000"}
    dizimos = {"2026-10": "100", "2026-11": "100", "2026-12": "100"}
    assert fc.repasses_acumulados(brutos, dizimos) == D("460.00")
    # mês só com dízimo do pastor (sem entradas) também conta quando a regra está ligada
    assert fc.repasses_acumulados(brutos, dizimos, incluir_dizimo_pastor=True) == D("760.00")


def test_acumulado_vazio():
    assert fc.repasses_acumulados({}) == D("0.00")
