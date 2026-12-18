"""Teste ponta a ponta da efetivação e dos comprovantes num Postgres de TESTE.

Só roda com TEST_DATABASE_URL definido (nunca aponte para o banco de produção:
o teste apaga e recria as tabelas). Ex.: um Postgres local descartável.
"""

import io
import os
import zipfile

import pytest

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL não definido")


@pytest.fixture()
def cliente(monkeypatch):
    import psycopg2
    monkeypatch.setenv("DATABASE_URL", URL)
    raw = psycopg2.connect(URL)
    with raw, raw.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    raw.close()
    import db
    monkeypatch.setattr(db, "DATABASE_URL", URL)
    import app as app_mod
    app_mod._db_estado.update(pronto=False, ultima_tentativa=0.0)
    app_mod._tentar_init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO entradas (tipo, nome_avulso, valor, conta_id, data, usuario_id) "
                 "VALUES ('oferta_coletiva','x',1000,3,'2026-12-10',1)")
    conn.commit(); conn.close()
    c = app_mod.app.test_client()
    with c.session_transaction() as s:
        s.update(logado=True, usuario_id=1, papel="admin", nome="Admin")
    return c, db


def _saidas(db):
    conn = db.get_conn()
    rows = conn.execute("SELECT motivo, valor, data, efetivacao_id FROM saidas ORDER BY id").fetchall()
    conn.close()
    return rows


def test_efetivar_desfazer_e_comprovantes(cliente):
    c, db = cliente
    form = dict(mes="2026-12", data_envio="2027-01-07", conta_id="3",
                valor_sede="150,00", valor_fundo="30.00", valor_regional="50")
    r = c.post("/fechamento/efetivar", data=form)
    assert r.status_code == 302
    s = _saidas(db)
    assert [str(x["valor"]) for x in s] == ["150.00", "30.00", "50.00"]
    assert all(str(x["data"]) == "2027-01-07" and x["efetivacao_id"] for x in s)

    # idempotente: 2º clique não duplica
    c.post("/fechamento/efetivar", data=form)
    assert len(_saidas(db)) == 3

    # dezembro mostra efetivado; janeiro não conta essas saídas como despesa
    dez = c.get("/fechamento?mes=2026-12").get_data(as_text=True)
    assert "Efetivado" in dez and "07/01/2027" in dez
    jan = c.get("/fechamento?mes=2027-01").get_data(as_text=True)
    assert "Efetivado" not in jan and "Pagamento das taxas deste mês já lançado" not in jan

    # saída da efetivação não pode ser excluída avulsa
    c.post("/saidas/1/excluir")
    assert len(_saidas(db)) == 3

    # comprovantes: um PDF bom e um arquivo inválido no mesmo envio
    r = c.post("/fechamento/comprovantes?mes=2026-12", data={
        "mes": "2026-12", "tipo": "sede",
        "arquivos": [(io.BytesIO(b"%PDF-1.4 teste"), "sede.pdf"), (io.BytesIO(b"lixo"), "x.exe")],
    }, content_type="multipart/form-data", follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "1 comprovante(s) anexado(s)" in html and "x.exe" in html
    d = c.get("/fechamento/comprovantes/1")
    assert d.data == b"%PDF-1.4 teste" and "attachment" in d.headers["Content-Disposition"]
    z = c.get("/fechamento/comprovantes/zip?mes=2026-12")
    assert zipfile.ZipFile(io.BytesIO(z.data)).namelist() == ["sede_1_sede.pdf"]

    # PDF do fechamento continua gerando
    assert c.get("/fechamento/pdf?mes=2026-12").status_code == 200

    # desfazer apaga as saídas e libera para efetivar de novo
    c.post("/fechamento/efetivar/desfazer", data={"mes": "2026-12"})
    assert _saidas(db) == []
    c.post("/fechamento/efetivar", data=form)
    assert len(_saidas(db)) == 3


def test_tesoureiro_nao_desfaz(cliente):
    c, db = cliente
    c.post("/fechamento/efetivar", data=dict(mes="2026-12", data_envio="2027-01-07", conta_id="3",
                                             valor_sede="1", valor_fundo="1", valor_regional="1"))
    with c.session_transaction() as s:
        s["papel"] = "tesoureiro"
    c.post("/fechamento/efetivar/desfazer", data={"mes": "2026-12"})
    assert len(_saidas(db)) == 3


def test_extrato_mostra_taxas_a_enviar_e_bate_com_fechamento(cliente):
    c, db = cliente
    # dez/2026: entrada 1000 -> taxas 230; enviadas em 07/01/2027
    c.post("/fechamento/efetivar", data=dict(mes="2026-12", data_envio="2027-01-07", conta_id="3",
                                             valor_sede="150", valor_fundo="30", valor_regional="50"))
    html = c.get("/extrato?data_fim=2026-12-31").get_data(as_text=True)
    assert "R$ 1000,00" in html  # saldo final de caixa em 31/12
    assert "R$ 230,00" in html and "R$ 770,00" in html  # a enviar / saldo após taxas
    fech = c.get("/fechamento?mes=2026-12").get_data(as_text=True)
    assert "R$ 770,00" in fech  # saldo acumulado do fechamento
    # depois do envio, nada a enviar
    html = c.get("/extrato?data_fim=2027-01-31").get_data(as_text=True)
    assert "ainda não enviadas" not in html
