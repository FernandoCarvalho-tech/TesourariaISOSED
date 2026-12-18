import io
import os
import zipfile
from datetime import date
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, flash, session, jsonify,
    make_response,
)
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable,
)
from werkzeug.security import check_password_hash, generate_password_hash

import logging

import psycopg2

from db import get_conn, init_db, check_db
from fechamento_calc import (
    CATEGORIA_REPASSES, TAXA_FUNDO, TAXA_REGIONAL, TAXA_SEDE,
    calcular_repasses, calcular_resumo, dinheiro, repasses_acumulados,
)
from efetivacao import (
    TIPOS_COMPROVANTE, ComprovanteInvalido, EntradaInvalida, montar_saidas,
    ler_valor, preparar_comprovante, rotulo_mes, tamanho_legivel,
    validar_data_envio, validar_mes,
)
from keepalive import Keepalive, KeepaliveConfig
from werkzeug.exceptions import RequestEntityTooLarge

app = Flask(__name__)
# Sem isso o Python descarta INFO (nível padrão WARNING) e linhas como
# "keepalive: ok" e "init_db concluido" nunca chegam ao log do Render.
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("tesouraria")
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-troque-em-producao")

# Comprovantes: limite por arquivo depois de reduzido, e da requisição inteira
# (várias fotos de celular de uma vez, antes da redução).
COMPROVANTE_MAX_BYTES = int(float(os.environ.get("COMPROVANTE_MAX_MB", "3")) * 1_048_576)
app.config["MAX_CONTENT_LENGTH"] = int(float(os.environ.get("UPLOAD_MAX_MB", "25")) * 1_048_576)
app.jinja_env.filters["tamanho"] = tamanho_legivel
app.jinja_env.globals["rotulo_mes"] = rotulo_mes

# Ping pela API REST do Supabase para o plano free não pausar o projeto.
# Disparado pelo /health (UptimeRobot a cada 5 min), no máx. 1x a cada
# KEEPALIVE_INTERVAL_H. Desativado se as variáveis não estiverem definidas.
keepalive = Keepalive(KeepaliveConfig.from_env())

# Taxas (Sede 15%, Fundo 3%, Regional 5%) ficam em fechamento_calc.py.
# Dízimo do Pastor: por ora NÃO entra no total de saídas do fechamento (só no
# "Total enviado à Sede Mundial"). Regra a confirmar com o tesoureiro.
INCLUIR_DIZIMO_PASTOR_NAS_SAIDAS = False

CATEGORIAS_SAIDA = [
    "Aluguel",
    "Programa de Rádio",
    "Água e Energia Elétrica",
    "Telefone",
    "Correio e Xerox (Cópias)",
    "Despesas de Viagens e Combustível",
    "Realização de Eventos",
    "Realização de Santa Ceia",
    "Conservação e Reparo da Igreja",
    "Aquisição de Bens Materiais",
    "Porcentagens",
    "Outros",
]

# Última categoria usada como fallback para registros antigos ou desconhecidos
_CATEGORIA_FALLBACK = CATEGORIAS_SAIDA[-1]

# --- Inicialização do banco tolerante a falha ---------------------------------
# Antes, init_db() rodava no import: se o banco estivesse fora (ex.: Supabase
# pausado/restaurando), o gunicorn morria e o Render marcava "Failed service".
# Agora o app sobe sempre; o init é tentado no boot e, se falhar, re-tentado
# nas requisições seguintes (no máximo 1 tentativa a cada INIT_RETRY_S).
import time

INIT_RETRY_S = int(os.environ.get("DB_INIT_RETRY_S", "30"))
_db_estado = {"pronto": False, "ultima_tentativa": 0.0}


def _tentar_init_db() -> bool:
    """Tenta criar/migrar as tabelas. Retorna True se o banco está pronto."""
    if _db_estado["pronto"]:
        return True
    agora = time.monotonic()
    if _db_estado["ultima_tentativa"] and agora - _db_estado["ultima_tentativa"] < INIT_RETRY_S:
        return False
    _db_estado["ultima_tentativa"] = agora
    try:
        init_db()
    except psycopg2.Error as exc:
        log.warning("init_db falhou (banco indisponivel): %s", exc.__class__.__name__)
        return False
    _db_estado["pronto"] = True
    log.info("init_db concluido")
    return True


_tentar_init_db()


@app.before_request
def garantir_db():
    # Rotas que não usam o banco não esperam pelo init.
    if request.endpoint in {"static", "manifest", "service_worker", "health"}:
        return
    _tentar_init_db()


@app.errorhandler(psycopg2.OperationalError)
def banco_indisponivel(exc):
    """Banco fora do ar: mensagem amigável (503) em vez do 500 genérico."""
    log.error("banco indisponivel em %s: %s", request.path, exc.__class__.__name__)
    html = (
        "<!doctype html><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Tesouraria - indisponível</title>"
        "<div style='font-family:sans-serif;max-width:480px;margin:15vh auto;padding:16px;text-align:center'>"
        "<h2>Banco de dados indisponível</h2>"
        "<p>O sistema está no ar, mas o banco de dados não respondeu. "
        "Tente novamente em alguns minutos.</p>"
        "<p><a href='/'>Tentar de novo</a></p></div>"
    )
    return html, 503, {"Cache-Control": "no-store"}


@app.before_request
def exigir_login():
    rotas_publicas = {"login", "static", "manifest", "service_worker", "cadastro_publico", "health"}
    if request.endpoint in rotas_publicas or request.endpoint is None:
        return
    if not session.get("logado"):
        return redirect(url_for("login", next=request.path))


def requer_papel(*papeis):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if session.get("papel") not in papeis:
                flash("Você não tem permissão para acessar esta página.", "error")
                return redirect(url_for("dashboard"))
            return f(*args, **kwargs)
        return wrapper
    return decorator


@app.route("/health")
def health():
    """Health check público para monitor externo (UptimeRobot).

    200 = app e banco respondendo; 503 = banco inacessível.
    Não expõe detalhes do erro na resposta (só no log do servidor).
    Aceita GET e HEAD (o Flask responde HEAD automaticamente).
    """
    # O ping roda em thread própria e nunca muda o status do /health.
    keepalive.tick()
    try:
        check_db()
        corpo, status = {"status": "ok"}, 200
    except psycopg2.Error as exc:
        log.error("health: banco inacessivel: %s", exc.__class__.__name__)
        corpo, status = {"status": "db_unavailable"}, 503
    resp = jsonify(corpo)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/manifest.json")
def manifest():
    return app.send_static_file("manifest.json")


@app.route("/service-worker.js")
def service_worker():
    return app.send_static_file("service-worker.js")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        usuario = request.form.get("usuario", "").strip()
        senha = request.form.get("senha", "")
        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM usuarios WHERE usuario=? AND ativo=TRUE", (usuario,)
        ).fetchone()
        conn.close()
        if row and check_password_hash(row["senha_hash"], senha):
            session["logado"] = True
            session["usuario_id"] = row["id"]
            session["usuario_nome"] = row["nome"]
            session["papel"] = row["papel"]
            destino = request.args.get("next") or url_for("dashboard")
            return redirect(destino)
        flash("Usuário ou senha inválidos.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def _contas_ativas(conn):
    return conn.execute("SELECT * FROM contas WHERE ativo=TRUE ORDER BY nome").fetchall()


def _totais_por_tipo(entradas):
    """Recebe lista de rows de entradas e retorna dict com totais por tipo e o bruto geral."""
    totais = {"dizimo": 0.0, "oferta_nominal": 0.0, "oferta_coletiva": 0.0}
    for e in entradas:
        totais[e["tipo"]] = totais.get(e["tipo"], 0.0) + float(e["valor"])
    totais["total_ofertas"] = totais["oferta_nominal"] + totais["oferta_coletiva"]
    totais["total_bruto"] = totais["dizimo"] + totais["total_ofertas"]
    return totais


def _saldo_conta(conn, conta_id):
    entradas = conn.execute(
        "SELECT COALESCE(SUM(valor),0) AS total FROM entradas WHERE conta_id=?", (conta_id,)
    ).fetchone()["total"]
    saidas = conn.execute(
        "SELECT COALESCE(SUM(valor),0) AS total FROM saidas WHERE conta_id=?", (conta_id,)
    ).fetchone()["total"]
    transf_saida = conn.execute(
        "SELECT COALESCE(SUM(valor),0) AS total FROM transferencias WHERE conta_origem_id=?",
        (conta_id,),
    ).fetchone()["total"]
    transf_entrada = conn.execute(
        "SELECT COALESCE(SUM(valor),0) AS total FROM transferencias WHERE conta_destino_id=?",
        (conta_id,),
    ).fetchone()["total"]
    return float(entradas) - float(saidas) - float(transf_saida) + float(transf_entrada)


@app.route("/")
def dashboard():
    hoje = date.today()
    mes = request.args.get("mes") or f"{hoje.year:04d}-{hoje.month:02d}"

    conn = get_conn()
    contas = _contas_ativas(conn)
    saldos = [(c, _saldo_conta(conn, c["id"])) for c in contas]
    saldo_total = sum(s for _, s in saldos)

    entradas_mes = conn.execute(
        """SELECT e.*, c.nome AS conta_nome, u.nome AS usuario_nome,
                  COALESCE(d.nome, e.nome_avulso) AS nome_pessoa
           FROM entradas e
           JOIN contas c ON c.id = e.conta_id
           JOIN usuarios u ON u.id = e.usuario_id
           LEFT JOIN dizimistas d ON d.id = e.dizimista_id
           WHERE to_char(e.data,'YYYY-MM') = ?
           ORDER BY e.data DESC, e.criado_em DESC""",
        (mes,),
    ).fetchall()
    saidas_mes = conn.execute(
        """SELECT s.*, c.nome AS conta_nome, u.nome AS usuario_nome
           FROM saidas s
           JOIN contas c ON c.id = s.conta_id
           JOIN usuarios u ON u.id = s.usuario_id
           WHERE to_char(s.data,'YYYY-MM') = ?
           ORDER BY s.data DESC, s.criado_em DESC""",
        (mes,),
    ).fetchall()
    totais_entradas = _totais_por_tipo(entradas_mes)
    total_saidas_mes = sum(float(s["valor"]) for s in saidas_mes)
    conn.close()
    return render_template(
        "dashboard.html",
        saldos=saldos,
        saldo_total=saldo_total,
        entradas_mes=entradas_mes,
        saidas_mes=saidas_mes,
        totais_entradas=totais_entradas,
        total_saidas_mes=total_saidas_mes,
        mes=mes,
    )


@app.route("/entradas/nova", methods=["GET", "POST"])
@requer_papel("admin", "tesoureiro")
def nova_entrada():
    conn = get_conn()
    if request.method == "POST":
        tipo = request.form.get("tipo")
        dizimista_id = request.form.get("dizimista_id") or None
        nome_avulso = request.form.get("nome_avulso", "").strip() or None
        valor = request.form.get("valor", "0").replace(",", ".")
        conta_id = request.form.get("conta_id")
        data_lanc = request.form.get("data") or date.today().isoformat()
        observacao = request.form.get("observacao", "").strip() or None

        if tipo == "oferta_coletiva":
            dizimista_id = None
            nome_avulso = None

        try:
            valor_f = float(valor)
            if valor_f <= 0:
                raise ValueError
        except ValueError:
            flash("Valor inválido.", "error")
            return redirect(url_for("nova_entrada"))

        conn.execute(
            """INSERT INTO entradas
               (tipo, dizimista_id, nome_avulso, valor, conta_id, data, observacao, usuario_id)
               VALUES (?,?,?,?,?,?,?,?)""",
            (tipo, dizimista_id, nome_avulso, valor_f, conta_id, data_lanc, observacao,
             session["usuario_id"]),
        )
        conn.commit()
        conn.close()
        flash("Entrada registrada com sucesso.", "success")
        return redirect(url_for("nova_entrada"))

    contas = _contas_ativas(conn)
    dizimistas = conn.execute(
        "SELECT * FROM dizimistas WHERE ativo=TRUE ORDER BY nome"
    ).fetchall()
    conn.close()
    return render_template(
        "nova_entrada.html", contas=contas, dizimistas=dizimistas, hoje=date.today().isoformat()
    )


@app.route("/entradas/<int:entrada_id>/editar", methods=["GET", "POST"])
@requer_papel("admin")
def editar_entrada(entrada_id):
    conn = get_conn()
    if request.method == "POST":
        tipo = request.form.get("tipo")
        dizimista_id = request.form.get("dizimista_id") or None
        nome_avulso = request.form.get("nome_avulso", "").strip() or None
        valor = request.form.get("valor", "0").replace(",", ".")
        conta_id = request.form.get("conta_id")
        data_lanc = request.form.get("data")
        observacao = request.form.get("observacao", "").strip() or None
        if tipo == "oferta_coletiva":
            dizimista_id = None
            nome_avulso = None
        try:
            valor_f = float(valor)
            if valor_f <= 0:
                raise ValueError
        except ValueError:
            flash("Valor inválido.", "error")
            return redirect(url_for("editar_entrada", entrada_id=entrada_id))
        conn.execute(
            """UPDATE entradas SET tipo=?, dizimista_id=?, nome_avulso=?, valor=?,
               conta_id=?, data=?, observacao=? WHERE id=?""",
            (tipo, dizimista_id, nome_avulso, valor_f, conta_id, data_lanc, observacao, entrada_id),
        )
        conn.commit()
        conn.close()
        flash("Entrada atualizada com sucesso.", "success")
        return redirect(url_for("extrato"))

    entrada = conn.execute("SELECT * FROM entradas WHERE id=?", (entrada_id,)).fetchone()
    if not entrada:
        conn.close()
        flash("Entrada não encontrada.", "error")
        return redirect(url_for("extrato"))
    contas = _contas_ativas(conn)
    dizimistas = conn.execute("SELECT * FROM dizimistas WHERE ativo=TRUE ORDER BY nome").fetchall()
    conn.close()
    return render_template("editar_entrada.html", entrada=entrada, contas=contas, dizimistas=dizimistas)


@app.route("/entradas/<int:entrada_id>/excluir", methods=["POST"])
@requer_papel("admin")
def excluir_entrada(entrada_id):
    conn = get_conn()
    conn.execute("DELETE FROM entradas WHERE id=?", (entrada_id,))
    conn.commit()
    conn.close()
    flash("Entrada excluída.", "success")
    return redirect(url_for("extrato"))


@app.route("/saidas/nova", methods=["GET", "POST"])
@requer_papel("admin", "tesoureiro")
def nova_saida():
    conn = get_conn()
    if request.method == "POST":
        categoria = request.form.get("categoria", _CATEGORIA_FALLBACK)
        motivo = request.form.get("motivo", "").strip()
        valor = request.form.get("valor", "0").replace(",", ".")
        conta_id = request.form.get("conta_id")
        data_lanc = request.form.get("data") or date.today().isoformat()
        observacao = request.form.get("observacao", "").strip() or None

        if categoria not in CATEGORIAS_SAIDA:
            categoria = _CATEGORIA_FALLBACK
        try:
            valor_f = float(valor)
            if valor_f <= 0 or not motivo:
                raise ValueError
        except ValueError:
            flash("Preencha a descrição e um valor válido.", "error")
            return redirect(url_for("nova_saida"))

        conn.execute(
            """INSERT INTO saidas (categoria, motivo, valor, conta_id, data, observacao, usuario_id)
               VALUES (?,?,?,?,?,?,?)""",
            (categoria, motivo, valor_f, conta_id, data_lanc, observacao, session["usuario_id"]),
        )
        conn.commit()
        saldo_atual = _saldo_conta(conn, conta_id)
        conn.close()
        flash("Saída registrada com sucesso.", "success")
        if saldo_atual < 0:
            valor_fmt = f"{saldo_atual:.2f}".replace(".", ",")
            flash(f"Atenção: a conta selecionada ficou com saldo negativo (R$ {valor_fmt})", "error")
        return redirect(url_for("nova_saida"))

    contas = _contas_ativas(conn)
    conn.close()
    return render_template("nova_saida.html", contas=contas, categorias=CATEGORIAS_SAIDA, hoje=date.today().isoformat())


@app.route("/saidas/<int:saida_id>/editar", methods=["GET", "POST"])
@requer_papel("admin")
def editar_saida(saida_id):
    conn = get_conn()
    if request.method == "POST":
        categoria = request.form.get("categoria", _CATEGORIA_FALLBACK)
        motivo = request.form.get("motivo", "").strip()
        valor = request.form.get("valor", "0").replace(",", ".")
        conta_id = request.form.get("conta_id")
        data_lanc = request.form.get("data")
        observacao = request.form.get("observacao", "").strip() or None
        if categoria not in CATEGORIAS_SAIDA:
            categoria = _CATEGORIA_FALLBACK
        try:
            valor_f = float(valor)
            if valor_f <= 0 or not motivo:
                raise ValueError
        except ValueError:
            flash("Preencha a descrição e um valor válido.", "error")
            return redirect(url_for("editar_saida", saida_id=saida_id))
        conn.execute(
            "UPDATE saidas SET categoria=?, motivo=?, valor=?, conta_id=?, data=?, observacao=? WHERE id=?",
            (categoria, motivo, valor_f, conta_id, data_lanc, observacao, saida_id),
        )
        conn.commit()
        conn.close()
        flash("Saída atualizada com sucesso.", "success")
        return redirect(url_for("extrato"))

    saida = conn.execute("SELECT * FROM saidas WHERE id=?", (saida_id,)).fetchone()
    if not saida:
        conn.close()
        flash("Saída não encontrada.", "error")
        return redirect(url_for("extrato"))
    contas = _contas_ativas(conn)
    conn.close()
    return render_template("editar_saida.html", saida=saida, contas=contas, categorias=CATEGORIAS_SAIDA)


@app.route("/saidas/<int:saida_id>/excluir", methods=["POST"])
@requer_papel("admin")
def excluir_saida(saida_id):
    conn = get_conn()
    vinculo = conn.execute(
        """SELECT f.mes FROM saidas s JOIN fechamento_efetivacoes f ON f.id = s.efetivacao_id
           WHERE s.id = ?""",
        (saida_id,),
    ).fetchone()
    if vinculo:
        conn.close()
        flash(
            f"Esta saída faz parte da efetivação das taxas de {rotulo_mes(vinculo['mes'])}. "
            "Para corrigir, use \"Desfazer efetivação\" no Fechamento.",
            "error",
        )
        return redirect(url_for("extrato"))
    conn.execute("DELETE FROM saidas WHERE id=?", (saida_id,))
    conn.commit()
    conn.close()
    flash("Saída excluída.", "success")
    return redirect(url_for("extrato"))


@app.route("/transferencias/nova", methods=["GET", "POST"])
@requer_papel("admin", "tesoureiro")
def nova_transferencia():
    conn = get_conn()
    if request.method == "POST":
        origem = request.form.get("conta_origem_id")
        destino = request.form.get("conta_destino_id")
        valor = request.form.get("valor", "0").replace(",", ".")
        data_lanc = request.form.get("data") or date.today().isoformat()
        motivo = request.form.get("motivo", "").strip() or None

        try:
            valor_f = float(valor)
            if valor_f <= 0 or origem == destino:
                raise ValueError
        except ValueError:
            flash("Verifique os valores: contas devem ser diferentes e valor maior que zero.", "error")
            return redirect(url_for("nova_transferencia"))

        conn.execute(
            """INSERT INTO transferencias
               (conta_origem_id, conta_destino_id, valor, data, motivo, usuario_id)
               VALUES (?,?,?,?,?,?)""",
            (origem, destino, valor_f, data_lanc, motivo, session["usuario_id"]),
        )
        conn.commit()
        saldo_origem = _saldo_conta(conn, origem)
        conn.close()
        flash("Transferência registrada com sucesso.", "success")
        if saldo_origem < 0:
            valor_fmt = f"{saldo_origem:.2f}".replace(".", ",")
            flash(f"Atenção: a conta de origem ficou com saldo negativo (R$ {valor_fmt})", "error")
        return redirect(url_for("nova_transferencia"))

    contas = _contas_ativas(conn)
    conn.close()
    return render_template("nova_transferencia.html", contas=contas, hoje=date.today().isoformat())


@app.route("/transferencias/<int:transf_id>/editar", methods=["GET", "POST"])
@requer_papel("admin")
def editar_transferencia(transf_id):
    conn = get_conn()
    if request.method == "POST":
        origem = request.form.get("conta_origem_id")
        destino = request.form.get("conta_destino_id")
        valor = request.form.get("valor", "0").replace(",", ".")
        data_lanc = request.form.get("data")
        motivo = request.form.get("motivo", "").strip() or None
        try:
            valor_f = float(valor)
            if valor_f <= 0 or origem == destino:
                raise ValueError
        except ValueError:
            flash("Verifique os valores: contas devem ser diferentes e valor maior que zero.", "error")
            return redirect(url_for("editar_transferencia", transf_id=transf_id))
        conn.execute(
            """UPDATE transferencias SET conta_origem_id=?, conta_destino_id=?,
               valor=?, data=?, motivo=? WHERE id=?""",
            (origem, destino, valor_f, data_lanc, motivo, transf_id),
        )
        conn.commit()
        conn.close()
        flash("Transferência atualizada com sucesso.", "success")
        return redirect(url_for("extrato"))

    transf = conn.execute("SELECT * FROM transferencias WHERE id=?", (transf_id,)).fetchone()
    if not transf:
        conn.close()
        flash("Transferência não encontrada.", "error")
        return redirect(url_for("extrato"))
    contas = _contas_ativas(conn)
    conn.close()
    return render_template("editar_transferencia.html", transf=transf, contas=contas)


@app.route("/transferencias/<int:transf_id>/excluir", methods=["POST"])
@requer_papel("admin")
def excluir_transferencia(transf_id):
    conn = get_conn()
    conn.execute("DELETE FROM transferencias WHERE id=?", (transf_id,))
    conn.commit()
    conn.close()
    flash("Transferência excluída.", "success")
    return redirect(url_for("extrato"))


def _ids_contas_validos(valores, contas):
    """Converte os valores de ?conta_id= (um ou vários) em lista de ids de contas ativas.

    Ignora o que não for inteiro ou não for uma conta ativa; lista vazia = todas as contas.
    """
    ativos = {c["id"] for c in contas}
    ids = []
    for valor in valores:
        try:
            conta_id = int(valor)
        except (TypeError, ValueError):
            continue
        if conta_id in ativos and conta_id not in ids:
            ids.append(conta_id)
    return ids


def _data_iso_ou_vazio(valor):
    """Normaliza uma data AAAA-MM-DD vinda da URL; data inválida vira '' (sem filtro)."""
    try:
        return date.fromisoformat(valor).isoformat() if valor else ""
    except ValueError:
        return ""


def _saldo_antes_de(conn, conta_ids, data_limite):
    """Saldo das contas indicadas imediatamente antes de data_limite (exclusive).

    conta_ids vazio = todas as contas. Sem data_limite não há "antes": retorna 0.
    Transferências entre contas da própria seleção se anulam (entra numa, sai da outra);
    só pesam as que cruzam a fronteira da seleção. Tabelas/colunas abaixo são constantes
    do código (nunca vêm da URL); todos os valores vão parametrizados.
    """
    if not data_limite:
        return 0.0

    def soma(tabela, coluna_conta):
        sql = f"SELECT COALESCE(SUM(valor),0) AS total FROM {tabela} WHERE data < ?"
        params = [data_limite]
        if conta_ids:
            sql += f" AND {coluna_conta} = ANY(?)"
            params.append(conta_ids)
        return conn.execute(sql, params).fetchone()["total"]

    entradas = soma("entradas", "conta_id")
    saidas = soma("saidas", "conta_id")
    transf_entrada = soma("transferencias", "conta_destino_id")
    transf_saida = soma("transferencias", "conta_origem_id")
    return float(entradas - saidas + transf_entrada - transf_saida)


def _taxas_a_enviar(conn, data_limite):
    """Taxas apuradas (competência) até data_limite menos o que já foi pago.

    O extrato é caixa: as taxas de um mês só saem no dia do envio (até o 5º dia
    útil do mês seguinte, pelo botão Efetivar). O fechamento é competência: já
    desconta as taxas no próprio mês. Esta diferença é o que falta enviar, e
    saldo do extrato − ela = saldo acumulado do fechamento.
    Sem data_limite: tudo até hoje (inclui o mês corrente, parcial).
    """
    filtro, params = "", []
    if data_limite:
        filtro, params = " WHERE data <= ?", [data_limite]
    brutos_por_mes = {
        r["mes"]: r["total"]
        for r in conn.execute(
            f"SELECT to_char(data,'YYYY-MM') AS mes, COALESCE(SUM(valor),0) AS total "
            f"FROM entradas{filtro} GROUP BY 1",
            params,
        ).fetchall()
    }
    pagos = conn.execute(
        "SELECT COALESCE(SUM(valor),0) AS t FROM saidas WHERE categoria = ?"
        + (" AND data <= ?" if data_limite else ""),
        [CATEGORIA_REPASSES] + params,
    ).fetchone()["t"]
    return repasses_acumulados(brutos_por_mes) - dinheiro(pagos)


@app.route("/extrato")
def extrato():
    conn = get_conn()
    contas = _contas_ativas(conn)

    # ?conta_id= pode repetir (várias contas); links antigos com uma só continuam valendo.
    conta_ids = _ids_contas_validos(request.args.getlist("conta_id"), contas)
    data_ini = _data_iso_ou_vazio(request.args.get("data_ini", ""))
    data_fim = _data_iso_ou_vazio(request.args.get("data_fim", ""))

    filtros_entrada = []
    params_entrada = []
    filtros_saida = []
    params_saida = []
    filtros_transf = []
    params_transf = []

    if conta_ids:
        filtros_entrada.append("e.conta_id = ANY(?)")
        params_entrada.append(conta_ids)
        filtros_saida.append("s.conta_id = ANY(?)")
        params_saida.append(conta_ids)
        filtros_transf.append("(t.conta_origem_id = ANY(?) OR t.conta_destino_id = ANY(?))")
        params_transf.extend([conta_ids, conta_ids])
    if data_ini:
        filtros_entrada.append("e.data >= ?")
        params_entrada.append(data_ini)
        filtros_saida.append("s.data >= ?")
        params_saida.append(data_ini)
        filtros_transf.append("t.data >= ?")
        params_transf.append(data_ini)
    if data_fim:
        filtros_entrada.append("e.data <= ?")
        params_entrada.append(data_fim)
        filtros_saida.append("s.data <= ?")
        params_saida.append(data_fim)
        filtros_transf.append("t.data <= ?")
        params_transf.append(data_fim)

    where_e = (" WHERE " + " AND ".join(filtros_entrada)) if filtros_entrada else ""
    where_s = (" WHERE " + " AND ".join(filtros_saida)) if filtros_saida else ""
    where_t = (" WHERE " + " AND ".join(filtros_transf)) if filtros_transf else ""

    entradas = conn.execute(
        f"""SELECT e.*, c.nome AS conta_nome, u.nome AS usuario_nome,
                   COALESCE(d.nome, e.nome_avulso) AS nome_pessoa
            FROM entradas e
            JOIN contas c ON c.id = e.conta_id
            JOIN usuarios u ON u.id = e.usuario_id
            LEFT JOIN dizimistas d ON d.id = e.dizimista_id
            {where_e}
            ORDER BY e.data DESC, e.criado_em DESC""",
        params_entrada,
    ).fetchall()

    saidas = conn.execute(
        f"""SELECT s.*, c.nome AS conta_nome, u.nome AS usuario_nome
            FROM saidas s
            JOIN contas c ON c.id = s.conta_id
            JOIN usuarios u ON u.id = s.usuario_id
            {where_s}
            ORDER BY s.data DESC, s.criado_em DESC""",
        params_saida,
    ).fetchall()

    transferencias = conn.execute(
        f"""SELECT t.*, co.nome AS conta_origem_nome, cd.nome AS conta_destino_nome,
                   u.nome AS usuario_nome
            FROM transferencias t
            JOIN contas co ON co.id = t.conta_origem_id
            JOIN contas cd ON cd.id = t.conta_destino_id
            JOIN usuarios u ON u.id = t.usuario_id
            {where_t}
            ORDER BY t.data DESC, t.criado_em DESC""",
        params_transf,
    ).fetchall()

    totais_entradas = _totais_por_tipo(entradas)
    total_saidas = sum(float(s["valor"]) for s in saidas)

    saldo_anterior = _saldo_antes_de(conn, conta_ids, data_ini)
    # Taxas a enviar só fazem sentido no caixa inteiro (não são de uma conta).
    taxas_a_enviar = None if conta_ids else _taxas_a_enviar(conn, data_fim)
    conn.close()

    # Transferências líquidas do período para a seleção: só as que cruzam a fronteira
    # (com todas as contas selecionadas, tudo é interno e o líquido é zero).
    transf_liquidas = 0.0
    if conta_ids:
        selecionadas = set(conta_ids)
        for t in transferencias:
            if t["conta_destino_id"] in selecionadas:
                transf_liquidas += float(t["valor"])
            if t["conta_origem_id"] in selecionadas:
                transf_liquidas -= float(t["valor"])
    saldo_final = round(
        saldo_anterior + totais_entradas["total_bruto"] - total_saidas + transf_liquidas, 2
    )

    saldo_apos_taxas = (
        round(saldo_final - float(taxas_a_enviar), 2) if taxas_a_enviar is not None else None
    )

    nomes_contas = [c["nome"] for c in contas if c["id"] in conta_ids]
    return render_template(
        "extrato.html",
        contas=contas,
        entradas=entradas,
        saidas=saidas,
        transferencias=transferencias,
        totais_entradas=totais_entradas,
        total_saidas=total_saidas,
        conta_ids=conta_ids,
        nomes_contas=nomes_contas,
        saldo_anterior=round(saldo_anterior, 2),
        transf_liquidas=round(transf_liquidas, 2),
        saldo_final=saldo_final,
        taxas_a_enviar=float(taxas_a_enviar) if taxas_a_enviar is not None else None,
        saldo_apos_taxas=saldo_apos_taxas,
        data_ini=data_ini,
        data_fim=data_fim,
    )


def _dados_fechamento(mes):
    """Retorna dict com todos os dados do fechamento de um mês (regime de competência).

    Total de saídas = despesas lançadas no mês + repasses calculados do mês
    (Sede 15%, Fundo 3%, Regional 5%, cada um arredondado). Saídas lançadas na
    categoria "Porcentagens" são o PAGAMENTO desses repasses (caixa): aparecem à
    parte, para conferência, e não são somadas de novo. O saldo das contas
    (dashboard/extrato) continua sendo de caixa.
    """
    import calendar

    conn = get_conn()
    entradas = conn.execute(
        """SELECT e.*, c.nome AS conta_nome, COALESCE(d.nome, e.nome_avulso) AS nome_pessoa
           FROM entradas e
           JOIN contas c ON c.id = e.conta_id
           LEFT JOIN dizimistas d ON d.id = e.dizimista_id
           WHERE to_char(e.data,'YYYY-MM') = ?
           ORDER BY e.data, e.criado_em""",
        (mes,),
    ).fetchall()
    saidas_mes = conn.execute(
        """SELECT s.*, c.nome AS conta_nome
           FROM saidas s
           JOIN contas c ON c.id = s.conta_id
           WHERE to_char(s.data,'YYYY-MM') = ?
           ORDER BY s.data, s.criado_em""",
        (mes,),
    ).fetchall()

    dp_row = conn.execute(
        "SELECT valor, observacao FROM dizimo_pastor WHERE mes = ?", (mes,)
    ).fetchone()
    dizimo_pastor = dinheiro(dp_row["valor"]) if dp_row else dinheiro(0)
    dizimo_pastor_obs = dp_row["observacao"] if dp_row else ""

    # Saldo acumulado até o último dia do mês, na mesma regra do mês:
    # entradas - despesas (sem "Porcentagens") - repasses calculados mês a mês.
    ano, m = int(mes[:4]), int(mes[5:7])
    ultimo_dia = calendar.monthrange(ano, m)[1]
    data_ate = f"{mes}-{ultimo_dia:02d}"
    brutos_por_mes = {
        r["mes"]: r["total"]
        for r in conn.execute(
            """SELECT to_char(data,'YYYY-MM') AS mes, COALESCE(SUM(valor),0) AS total
               FROM entradas WHERE data <= ? GROUP BY 1""",
            (data_ate,),
        ).fetchall()
    }
    total_despesas_acum = conn.execute(
        """SELECT COALESCE(SUM(valor),0) AS t FROM saidas
           WHERE data <= ? AND COALESCE(categoria,'') <> ?""",
        (data_ate, CATEGORIA_REPASSES),
    ).fetchone()["t"] or 0
    dizimos_por_mes = {}
    if INCLUIR_DIZIMO_PASTOR_NAS_SAIDAS:
        dizimos_por_mes = {
            r["mes"]: r["valor"]
            for r in conn.execute(
                "SELECT mes, valor FROM dizimo_pastor WHERE mes <= ?", (mes,)
            ).fetchall()
        }

    total_entradas_acum = sum((dinheiro(v) for v in brutos_por_mes.values()), dinheiro(0))
    saldo_acumulado = (
        total_entradas_acum
        - dinheiro(total_despesas_acum)
        - repasses_acumulados(brutos_por_mes, dizimos_por_mes, INCLUIR_DIZIMO_PASTOR_NAS_SAIDAS)
    )

    despesas = [s for s in saidas_mes if (s["categoria"] or "") != CATEGORIA_REPASSES]
    # Pagamento dos repasses deste mês: os efetivados para ele (mesmo com data de
    # envio no mês seguinte) + lançamentos manuais antigos datados no mês.
    repasses_pagos = conn.execute(
        """SELECT s.*, c.nome AS conta_nome
           FROM saidas s
           JOIN contas c ON c.id = s.conta_id
           LEFT JOIN fechamento_efetivacoes f ON f.id = s.efetivacao_id
           WHERE s.categoria = ?
             AND (f.mes = ? OR (s.efetivacao_id IS NULL AND to_char(s.data,'YYYY-MM') = ?))
           ORDER BY s.data, s.criado_em""",
        (CATEGORIA_REPASSES, mes, mes),
    ).fetchall()
    efetivacao = conn.execute(
        """SELECT f.*, c.nome AS conta_nome, u.nome AS usuario_nome
           FROM fechamento_efetivacoes f
           JOIN contas c ON c.id = f.conta_id
           JOIN usuarios u ON u.id = f.usuario_id
           WHERE f.mes = ?""",
        (mes,),
    ).fetchone()
    comprovantes = conn.execute(
        """SELECT cp.id, cp.tipo, cp.nome_arquivo, cp.mime, cp.tamanho, cp.criado_em,
                  u.nome AS usuario_nome
           FROM comprovantes cp JOIN usuarios u ON u.id = cp.usuario_id
           WHERE cp.mes = ? ORDER BY cp.tipo, cp.criado_em""",
        (mes,),
    ).fetchall()
    espaco_comprovantes = conn.execute(
        "SELECT COALESCE(SUM(tamanho),0) AS t, COUNT(*) AS n FROM comprovantes"
    ).fetchone()
    contas_ativas = _contas_ativas(conn)
    conn.close()

    totais_entradas = _totais_por_tipo(entradas)
    total_bruto = dinheiro(totais_entradas["total_bruto"])
    total_despesas = sum((dinheiro(s["valor"]) for s in despesas), dinheiro(0))
    total_repasses_pagos = sum((dinheiro(s["valor"]) for s in repasses_pagos), dinheiro(0))

    repasses = calcular_repasses(total_bruto, dizimo_pastor, INCLUIR_DIZIMO_PASTOR_NAS_SAIDAS)
    resumo = calcular_resumo(total_bruto, total_despesas, repasses)

    categorias_despesa = [c for c in CATEGORIAS_SAIDA if c != CATEGORIA_REPASSES]
    totais_categorias = {cat: 0.0 for cat in categorias_despesa}
    for s in despesas:
        cat = s["categoria"] or _CATEGORIA_FALLBACK
        if cat not in totais_categorias:
            cat = _CATEGORIA_FALLBACK
        totais_categorias[cat] += float(s["valor"])

    return dict(
        mes=mes,
        entradas=entradas,
        saidas=despesas,
        repasses_pagos=repasses_pagos,
        total_repasses_pagos=total_repasses_pagos,
        total_bruto=total_bruto,
        total_despesas=resumo.total_despesas,
        total_repasses=resumo.total_repasses,
        total_saidas=resumo.total_saidas,
        saldo_mes=resumo.saldo_mes,
        totais_entradas=totais_entradas,
        totais_categorias=totais_categorias,
        categorias_saida=categorias_despesa,
        valor_sede=repasses.sede,
        valor_fundo=repasses.fundo,
        valor_regional=repasses.regional,
        valor_total_taxas=repasses.total_taxas,
        taxa_sede=TAXA_SEDE,
        taxa_fundo=TAXA_FUNDO,
        taxa_regional=TAXA_REGIONAL,
        dizimo_pastor=repasses.dizimo_pastor,
        dizimo_pastor_obs=dizimo_pastor_obs,
        dizimo_pastor_nas_saidas=INCLUIR_DIZIMO_PASTOR_NAS_SAIDAS,
        total_enviado_sede=repasses.total_enviado_sede,
        saldo_acumulado=saldo_acumulado,
        efetivacao=efetivacao,
        efetivacao_total=(
            dinheiro(efetivacao["valor_sede"]) + dinheiro(efetivacao["valor_fundo"])
            + dinheiro(efetivacao["valor_regional"])
        ) if efetivacao else None,
        comprovantes=comprovantes,
        tipos_comprovante=TIPOS_COMPROVANTE,
        espaco_comprovantes=espaco_comprovantes,
        contas=contas_ativas,
        hoje=date.today().isoformat(),
    )


@app.route("/fechamento")
def fechamento():
    hoje = date.today()
    mes = request.args.get("mes") or f"{hoje.year:04d}-{hoje.month:02d}"
    dados = _dados_fechamento(mes)
    return render_template("fechamento.html", **dados)


@app.route("/fechamento/dizimo-pastor", methods=["POST"])
@requer_papel("admin", "tesoureiro")
def salvar_dizimo_pastor():
    mes = request.form.get("mes", "")
    valor = float(request.form.get("valor") or 0)
    obs = request.form.get("observacao", "")
    conn = get_conn()
    existing = conn.execute("SELECT id FROM dizimo_pastor WHERE mes = ?", (mes,)).fetchone()
    if existing:
        conn.execute(
            "UPDATE dizimo_pastor SET valor=?, observacao=?, usuario_id=? WHERE mes=?",
            (valor, obs, session["usuario_id"], mes),
        )
    else:
        conn.execute(
            "INSERT INTO dizimo_pastor (mes, valor, observacao, usuario_id) VALUES (?,?,?,?)",
            (mes, valor, obs, session["usuario_id"]),
        )
    conn.commit()
    conn.close()
    flash("Dízimo do Pastor salvo.", "success")
    return redirect(url_for("fechamento", mes=mes))


# --- Efetivação do envio das taxas -------------------------------------------------

def _voltar_fechamento(mes):
    try:
        return redirect(url_for("fechamento", mes=validar_mes(mes)))
    except EntradaInvalida:
        return redirect(url_for("fechamento"))


@app.route("/fechamento/efetivar", methods=["POST"])
@requer_papel("admin", "tesoureiro")
def efetivar_fechamento():
    """Lança o pagamento das taxas do mês (Sede, Fundo, Regional) como saídas.

    Data = data real do envio; competência = mês do fechamento. Tudo numa
    transação: ou lança as três saídas e a efetivação, ou nada. O UNIQUE(mes)
    impede efetivar duas vezes o mesmo mês (duplo clique, duas abas).
    """
    mes_form = request.form.get("mes", "")
    try:
        mes = validar_mes(mes_form)
        data_envio = validar_data_envio(request.form.get("data_envio"), mes)
        valores = {
            "sede": ler_valor(request.form.get("valor_sede"), "Sede Mundial"),
            "fundo": ler_valor(request.form.get("valor_fundo"), "Fundo"),
            "regional": ler_valor(request.form.get("valor_regional"), "Sede Regional"),
        }
        saidas = montar_saidas(mes, valores)
        conta_id = int(request.form.get("conta_id") or 0)
    except (EntradaInvalida, ValueError) as exc:
        flash(str(exc) if isinstance(exc, EntradaInvalida) else "Conta inválida.", "error")
        return _voltar_fechamento(mes_form)

    conn = get_conn()
    try:
        if not conn.execute("SELECT 1 FROM contas WHERE id=? AND ativo", (conta_id,)).fetchone():
            flash("Selecione uma conta ativa para o pagamento.", "error")
            return _voltar_fechamento(mes)
        ef_id = conn.execute(
            """INSERT INTO fechamento_efetivacoes
               (mes, data_envio, conta_id, valor_sede, valor_fundo, valor_regional, usuario_id)
               VALUES (?,?,?,?,?,?,?)""",
            (mes, data_envio, conta_id, valores["sede"], valores["fundo"],
             valores["regional"], session["usuario_id"]),
        ).lastrowid
        for s in saidas:
            conn.execute(
                """INSERT INTO saidas (categoria, motivo, valor, conta_id, data, observacao,
                                       usuario_id, efetivacao_id)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (CATEGORIA_REPASSES, s.motivo, s.valor, conta_id, data_envio,
                 f"Efetivação do fechamento {rotulo_mes(mes)}", session["usuario_id"], ef_id),
            )
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        flash(f"As taxas de {rotulo_mes(mes)} já foram efetivadas.", "error")
        return _voltar_fechamento(mes)
    except psycopg2.Error as exc:
        conn.rollback()
        log.error("efetivacao %s falhou: %s", mes, exc.__class__.__name__)
        flash("Não foi possível efetivar agora; nada foi lançado. Tente de novo.", "error")
        return _voltar_fechamento(mes)
    finally:
        conn.close()

    total = sum((s.valor for s in saidas), dinheiro(0))
    log.info("efetivacao ok mes=%s saidas=%d usuario=%s", mes, len(saidas), session.get("usuario_id"))
    flash(
        f"Taxas de {rotulo_mes(mes)} efetivadas: {len(saidas)} saídas lançadas em "
        f"{data_envio.strftime('%d/%m/%Y')}, total R$ {total:.2f}".replace(".", ",") + ".",
        "success",
    )
    return _voltar_fechamento(mes)


@app.route("/fechamento/efetivar/desfazer", methods=["POST"])
@requer_papel("admin")
def desfazer_efetivacao():
    """Apaga a efetivação do mês e as saídas que ela gerou (comprovantes ficam)."""
    try:
        mes = validar_mes(request.form.get("mes", ""))
    except EntradaInvalida as exc:
        flash(str(exc), "error")
        return redirect(url_for("fechamento"))
    conn = get_conn()
    try:
        ef = conn.execute("SELECT id FROM fechamento_efetivacoes WHERE mes=?", (mes,)).fetchone()
        if not ef:
            flash(f"Não há efetivação em {rotulo_mes(mes)}.", "error")
            return _voltar_fechamento(mes)
        conn.execute("DELETE FROM saidas WHERE efetivacao_id=?", (ef["id"],))
        conn.execute("DELETE FROM fechamento_efetivacoes WHERE id=?", (ef["id"],))
        conn.commit()
    except psycopg2.Error as exc:
        conn.rollback()
        log.error("desfazer efetivacao %s falhou: %s", mes, exc.__class__.__name__)
        flash("Não foi possível desfazer agora; nada foi alterado.", "error")
        return _voltar_fechamento(mes)
    finally:
        conn.close()
    log.info("efetivacao desfeita mes=%s usuario=%s", mes, session.get("usuario_id"))
    flash(f"Efetivação de {rotulo_mes(mes)} desfeita; as saídas geradas foram removidas.", "success")
    return _voltar_fechamento(mes)


# --- Comprovantes ---------------------------------------------------------------

@app.errorhandler(RequestEntityTooLarge)
def upload_grande_demais(exc):
    flash("Arquivos grandes demais para enviar de uma vez. Envie um por vez.", "error")
    return _voltar_fechamento(request.args.get("mes", ""))


@app.route("/fechamento/comprovantes", methods=["POST"])
@requer_papel("admin", "tesoureiro")
def enviar_comprovantes():
    """Recebe um ou mais arquivos; cada um é validado e gravado sozinho, então
    um arquivo ruim não impede os outros."""
    mes_form = request.form.get("mes", "")
    try:
        mes = validar_mes(mes_form)
    except EntradaInvalida as exc:
        flash(str(exc), "error")
        return redirect(url_for("fechamento"))
    tipo = request.form.get("tipo", "")
    if tipo not in TIPOS_COMPROVANTE:
        flash("Escolha de qual pagamento é o comprovante.", "error")
        return _voltar_fechamento(mes)
    arquivos = [a for a in request.files.getlist("arquivos") if a and a.filename]
    if not arquivos:
        flash("Selecione ao menos um arquivo.", "error")
        return _voltar_fechamento(mes)

    ok, falhas = 0, []
    conn = get_conn()
    try:
        for arq in arquivos:
            try:
                pronto = preparar_comprovante(arq.filename, arq.read(), COMPROVANTE_MAX_BYTES)
                conn.execute(
                    """INSERT INTO comprovantes (mes, tipo, nome_arquivo, mime, tamanho, conteudo, usuario_id)
                       VALUES (?,?,?,?,?,?,?)""",
                    (mes, tipo, pronto.nome, pronto.mime, len(pronto.conteudo),
                     psycopg2.Binary(pronto.conteudo), session["usuario_id"]),
                )
                conn.commit()
                ok += 1
            except ComprovanteInvalido as exc:
                falhas.append(f"{arq.filename}: {exc}")
            except psycopg2.Error as exc:
                conn.rollback()
                log.error("comprovante mes=%s falhou: %s", mes, exc.__class__.__name__)
                falhas.append(f"{arq.filename}: erro ao gravar, tente de novo.")
    finally:
        conn.close()
    if ok:
        flash(f"{ok} comprovante(s) anexado(s) em {rotulo_mes(mes)}.", "success")
    for f in falhas:
        flash(f, "error")
    return _voltar_fechamento(mes)


def _resposta_arquivo(conteudo, mime, nome):
    resp = make_response(bytes(conteudo))
    resp.headers["Content-Type"] = mime
    resp.headers["Content-Disposition"] = f'attachment; filename="{nome}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.route("/fechamento/comprovantes/<int:cid>")
def baixar_comprovante(cid):
    conn = get_conn()
    row = conn.execute(
        "SELECT mes, tipo, nome_arquivo, mime, conteudo FROM comprovantes WHERE id=?", (cid,)
    ).fetchone()
    conn.close()
    if not row:
        flash("Comprovante não encontrado.", "error")
        return redirect(url_for("fechamento"))
    nome = f"{row['mes']}_{row['tipo']}_{row['nome_arquivo']}"
    return _resposta_arquivo(row["conteudo"], row["mime"], nome)


@app.route("/fechamento/comprovantes/zip")
def baixar_comprovantes_zip():
    try:
        mes = validar_mes(request.args.get("mes", ""))
    except EntradaInvalida as exc:
        flash(str(exc), "error")
        return redirect(url_for("fechamento"))
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, tipo, nome_arquivo, conteudo FROM comprovantes WHERE mes=? ORDER BY tipo, id",
        (mes,),
    ).fetchall()
    conn.close()
    if not rows:
        flash(f"Nenhum comprovante anexado em {rotulo_mes(mes)}.", "error")
        return _voltar_fechamento(mes)
    buf = io.BytesIO()
    # Comprovantes já são JPEG/PDF comprimidos: ZIP_STORED evita gastar CPU à toa.
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for r in rows:
            z.writestr(f"{r['tipo']}_{r['id']}_{r['nome_arquivo']}", bytes(r["conteudo"]))
    return _resposta_arquivo(buf.getvalue(), "application/zip", f"comprovantes_{mes}.zip")


@app.route("/fechamento/comprovantes/<int:cid>/excluir", methods=["POST"])
@requer_papel("admin")
def excluir_comprovante(cid):
    conn = get_conn()
    row = conn.execute("SELECT mes FROM comprovantes WHERE id=?", (cid,)).fetchone()
    if row:
        conn.execute("DELETE FROM comprovantes WHERE id=?", (cid,))
        conn.commit()
        flash("Comprovante excluído.", "success")
    conn.close()
    return _voltar_fechamento(row["mes"] if row else "")


def _pdf_story_mes(dados, styles, azul, verde, laranja, fmt):
    """Retorna lista de flowables ReportLab para um mês de fechamento."""
    from reportlab.platypus import PageBreak as _PB

    MESES_PT = {
        "01": "Janeiro", "02": "Fevereiro", "03": "Março", "04": "Abril",
        "05": "Maio", "06": "Junho", "07": "Julho", "08": "Agosto",
        "09": "Setembro", "10": "Outubro", "11": "Novembro", "12": "Dezembro",
    }
    TIPO_LABEL = {
        "dizimo": "Dízimo",
        "oferta_nominal": "Oferta Nominal",
        "oferta_coletiva": "Oferta Coletiva",
    }

    ano, mes_num = dados["mes"].split("-")
    mes_label = f"{MESES_PT[mes_num]}/{ano}"

    titulo_style = ParagraphStyle("titulo", parent=styles["Title"],
                                  fontSize=16, textColor=azul, spaceAfter=4)
    sub_style = ParagraphStyle("sub", parent=styles["Normal"],
                               fontSize=10, textColor=colors.grey, spaceAfter=12)
    secao_style = ParagraphStyle("secao", parent=styles["Heading2"],
                                 fontSize=12, textColor=azul, spaceBefore=12, spaceAfter=4)

    els = []
    els.append(Paragraph("TESOURARIA ISOSED", titulo_style))
    els.append(Paragraph(f"Fechamento Mensal — {mes_label}", sub_style))
    els.append(HRFlowable(width="100%", thickness=1, color=azul))
    els.append(Spacer(1, 0.4*cm))

    # Entradas
    els.append(Paragraph("Entradas", secao_style))
    e_data = [["Data", "Tipo", "Pessoa/Descrição", "Conta", "Valor"]]
    for e in dados["entradas"]:
        e_data.append([str(e["data"]), TIPO_LABEL.get(e["tipo"], e["tipo"]),
                       e["nome_pessoa"] or "-", e["conta_nome"], fmt(float(e["valor"]))])
    e_data.append(["", "", "", "TOTAL", fmt(dados["total_bruto"])])
    t_e = Table(e_data, colWidths=[2.2*cm, 3.5*cm, 5.5*cm, 3*cm, 2.8*cm])
    t_e.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), azul), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, 0), 9), ("FONTSIZE", (0, 1), (-1, -1), 8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#eef3fb")]),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#d4e8d4")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ALIGN", (-1, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cccccc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    els.append(t_e)
    els.append(Spacer(1, 0.5*cm))

    # Despesas por categoria
    els.append(Paragraph("Despesas por Categoria", secao_style))
    cat_data = [["Categoria", "Total"]]
    for cat in dados["categorias_saida"]:
        val = dados["totais_categorias"].get(cat, 0.0)
        if val > 0:
            cat_data.append([cat, fmt(val)])
    cat_data.append(["TOTAL DESPESAS", fmt(dados["total_despesas"])])
    t_cat = Table(cat_data, colWidths=[12.5*cm, 4*cm])
    t_cat.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), azul), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#fff4ee")]),
        ("BACKGROUND", (0, -1), (-1, -1), laranja), ("TEXTCOLOR", (0, -1), (-1, -1), colors.white),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cccccc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    els.append(t_cat)
    els.append(Spacer(1, 0.5*cm))

    # Saídas detalhadas
    els.append(Paragraph("Despesas Detalhadas", secao_style))
    s_data = [["Data", "Categoria", "Descrição", "Conta", "Valor"]]
    for s in dados["saidas"]:
        s_data.append([str(s["data"]), s["categoria"] or _CATEGORIA_FALLBACK,
                       s["motivo"], s["conta_nome"], fmt(float(s["valor"]))])
    s_data.append(["", "", "", "TOTAL", fmt(dados["total_despesas"])])
    t_s = Table(s_data, colWidths=[2*cm, 4.5*cm, 4.5*cm, 2.8*cm, 2.7*cm])
    t_s.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), azul), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#fff4ee")]),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#fde8d8")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ALIGN", (-1, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cccccc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    els.append(t_s)
    els.append(Spacer(1, 0.5*cm))

    # Repasses
    els.append(Paragraph("Repasses às Sedes", secao_style))
    taxas_data = [
        ["Destino", "% sobre Bruto", "Valor"],
        ["Sede Mundial (Maringá)", f"{int(TAXA_SEDE*100)}%", fmt(dados["valor_sede"])],
        ["Fundo (Sede Mundial)", f"{int(TAXA_FUNDO*100)}%", fmt(dados["valor_fundo"])],
        ["Dízimo do Pastor", "-", fmt(dados["dizimo_pastor"])],
        ["TOTAL ENVIADO À SEDE MUNDIAL", "", fmt(dados["total_enviado_sede"])],
        ["Sede Regional (Francisco Beltrão)", f"{int(TAXA_REGIONAL*100)}%", fmt(dados["valor_regional"])],
        ["TOTAL DAS TAXAS (23%)", "", fmt(dados["valor_total_taxas"])],
    ]
    t_t = Table(taxas_data, colWidths=[9*cm, 3*cm, 3*cm])
    t_t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), azul), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 4), (-1, 4), azul), ("TEXTCOLOR", (0, 4), (-1, 4), colors.white),
        ("FONTNAME", (0, 4), (-1, 4), "Helvetica-Bold"),
        ("BACKGROUND", (0, -1), (-1, -1), laranja), ("TEXTCOLOR", (0, -1), (-1, -1), colors.white),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ALIGN", (-1, 0), (-1, -1), "RIGHT"), ("ALIGN", (1, 0), (1, -1), "CENTER"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cccccc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    els.append(t_t)
    els.append(Spacer(1, 0.4*cm))

    if dados.get("efetivacao"):
        ef = dados["efetivacao"]
        els.append(Paragraph(
            f"Taxas efetivadas (enviadas) em {ef['data_envio'].strftime('%d/%m/%Y')}: "
            f"{fmt(dados['efetivacao_total'])}",
            ParagraphStyle("efet", parent=styles["Normal"], fontSize=8, textColor=colors.grey),
        ))
    if dados["repasses_pagos"]:
        els.append(Paragraph(
            f"Repasses pagos lançados no mês (categoria {CATEGORIA_REPASSES}, só conferência, "
            f"não somados de novo): {fmt(dados['total_repasses_pagos'])}",
            ParagraphStyle("obs", parent=styles["Normal"], fontSize=8, textColor=colors.grey),
        ))
        els.append(Spacer(1, 0.2*cm))

    saldo_mes = dados["saldo_mes"]
    rotulo_repasses = (
        "Repasses (taxas 23% + Dízimo do Pastor)" if dados["dizimo_pastor_nas_saidas"]
        else "Repasses (taxas 23%)"
    )
    resumo_data = [
        ["Total Bruto Entradas", fmt(dados["total_bruto"])],
        ["Despesas", fmt(dados["total_despesas"])],
        [rotulo_repasses, fmt(dados["total_repasses"])],
        ["Total Saídas", fmt(dados["total_saidas"])],
        ["Saldo do Mês", fmt(saldo_mes)],
        ["Saldo Acumulado (até o mês)", fmt(dados["saldo_acumulado"])],
    ]
    t_r = Table(resumo_data, colWidths=[9*cm, 6*cm])
    t_r.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("FONTNAME", (0, 3), (-1, 3), "Helvetica-Bold"),
        ("FONTNAME", (0, 4), (-1, 4), "Helvetica-Bold"),
        ("FONTNAME", (0, 5), (-1, 5), "Helvetica-Bold"),
        ("BACKGROUND", (0, 4), (-1, 4), verde if saldo_mes >= 0 else colors.HexColor("#fadbd8")),
        ("TEXTCOLOR", (0, 4), (-1, 4), colors.white if saldo_mes >= 0 else colors.HexColor("#922b21")),
        ("BACKGROUND", (0, 5), (-1, 5), azul), ("TEXTCOLOR", (0, 5), (-1, 5), colors.white),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("LINEABOVE", (0, 0), (-1, 0), 0.5, azul),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    els.append(t_r)
    return els


def _pdf_setup():
    """Retorna (buf, doc, styles, azul, verde, laranja, fmt)."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=2*cm, rightMargin=2*cm,
                            topMargin=2*cm, bottomMargin=2*cm)
    styles = getSampleStyleSheet()
    azul = colors.HexColor("#1a4d8f")
    verde = colors.HexColor("#2e8b3a")
    laranja = colors.HexColor("#e8650f")

    def fmt(v):
        return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

    return buf, doc, styles, azul, verde, laranja, fmt


def _range_meses(mes_ini, mes_fim):
    """Retorna lista de strings 'YYYY-MM' entre mes_ini e mes_fim inclusive."""
    import calendar
    resultado = []
    ano, m = int(mes_ini[:4]), int(mes_ini[5:7])
    ano_fim, m_fim = int(mes_fim[:4]), int(mes_fim[5:7])
    while (ano, m) <= (ano_fim, m_fim):
        resultado.append(f"{ano:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            ano += 1
    return resultado


@app.route("/fechamento/pdf")
def fechamento_pdf():
    hoje = date.today()
    mes = request.args.get("mes") or f"{hoje.year:04d}-{hoje.month:02d}"
    dados = _dados_fechamento(mes)
    buf, doc, styles, azul, verde, laranja, fmt = _pdf_setup()

    story = _pdf_story_mes(dados, styles, azul, verde, laranja, fmt)
    story.append(Spacer(1, 0.6*cm))
    story.append(Paragraph(
        f"Emitido em {date.today().strftime('%d/%m/%Y')} por {session.get('usuario_nome', '')}",
        ParagraphStyle("rodape", parent=styles["Normal"], fontSize=8, textColor=colors.grey),
    ))

    doc.build(story)
    buf.seek(0)
    resp = make_response(buf.read())
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f"attachment; filename=fechamento_{mes}.pdf"
    return resp


@app.route("/fechamento/pdf-multiplo")
def fechamento_pdf_multiplo():
    from reportlab.platypus import PageBreak
    hoje = date.today()
    mes_ini = request.args.get("mes_ini") or f"{hoje.year:04d}-{hoje.month:02d}"
    mes_fim = request.args.get("mes_fim") or f"{hoje.year:04d}-{hoje.month:02d}"

    meses = _range_meses(mes_ini, mes_fim)
    if len(meses) > 24:
        flash("Máximo de 24 meses por exportação.", "error")
        return redirect(url_for("fechamento"))

    buf, doc, styles, azul, verde, laranja, fmt = _pdf_setup()
    rodape_style = ParagraphStyle("rodape", parent=styles["Normal"], fontSize=8, textColor=colors.grey)

    story = []
    for i, mes in enumerate(meses):
        dados = _dados_fechamento(mes)
        story += _pdf_story_mes(dados, styles, azul, verde, laranja, fmt)
        if i < len(meses) - 1:
            story.append(PageBreak())

    story.append(Spacer(1, 0.6*cm))
    story.append(Paragraph(
        f"Emitido em {date.today().strftime('%d/%m/%Y')} por {session.get('usuario_nome', '')} "
        f"— período: {mes_ini} a {mes_fim}",
        rodape_style,
    ))

    doc.build(story)
    buf.seek(0)
    resp = make_response(buf.read())
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f"attachment; filename=fechamento_{mes_ini}_a_{mes_fim}.pdf"
    return resp


@app.route("/dizimistas", methods=["GET", "POST"])
@requer_papel("admin", "tesoureiro")
def dizimistas():
    conn = get_conn()
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        if nome:
            conn.execute("INSERT INTO dizimistas (nome) VALUES (?)", (nome,))
            conn.commit()
            flash("Dizimista cadastrado.", "success")
        conn.close()
        return redirect(url_for("dizimistas"))

    lista = conn.execute("SELECT * FROM dizimistas ORDER BY nome").fetchall()
    conn.close()
    return render_template("dizimistas.html", dizimistas=lista)


@app.route("/dizimistas/<int:dizimista_id>/toggle", methods=["POST"])
@requer_papel("admin", "tesoureiro")
def toggle_dizimista(dizimista_id):
    conn = get_conn()
    conn.execute(
        "UPDATE dizimistas SET ativo = NOT ativo WHERE id = ?", (dizimista_id,)
    )
    conn.commit()
    conn.close()
    return redirect(url_for("dizimistas"))


@app.route("/dizimistas/<int:dizimista_id>/editar", methods=["GET", "POST"])
@requer_papel("admin")
def editar_dizimista(dizimista_id):
    conn = get_conn()
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        if nome:
            conn.execute(
                "UPDATE dizimistas SET nome = ? WHERE id = ?", (nome, dizimista_id)
            )
            conn.commit()
            flash("Dizimista atualizado.", "success")
        else:
            flash("Informe um nome válido.", "error")
        conn.close()
        return redirect(url_for("dizimistas"))

    dizimista = conn.execute(
        "SELECT * FROM dizimistas WHERE id = ?", (dizimista_id,)
    ).fetchone()
    conn.close()
    if not dizimista:
        flash("Dizimista não encontrado.", "error")
        return redirect(url_for("dizimistas"))
    return render_template("editar_dizimista.html", dizimista=dizimista)


@app.route("/admin/contas", methods=["GET", "POST"])
@requer_papel("admin")
def admin_contas():
    conn = get_conn()
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        tipo = request.form.get("tipo")
        if nome and tipo:
            conn.execute("INSERT INTO contas (nome, tipo) VALUES (?, ?)", (nome, tipo))
            conn.commit()
            flash("Conta cadastrada.", "success")
        conn.close()
        return redirect(url_for("admin_contas"))

    contas = conn.execute("SELECT * FROM contas ORDER BY nome").fetchall()
    conn.close()
    return render_template("admin_contas.html", contas=contas)


@app.route("/admin/contas/<int:conta_id>/toggle", methods=["POST"])
@requer_papel("admin")
def toggle_conta(conta_id):
    conn = get_conn()
    conn.execute("UPDATE contas SET ativo = NOT ativo WHERE id = ?", (conta_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("admin_contas"))


@app.route("/admin/contas/<int:conta_id>/editar", methods=["GET", "POST"])
@requer_papel("admin")
def editar_conta(conta_id):
    conn = get_conn()
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        tipo = request.form.get("tipo")
        if nome and tipo:
            conn.execute(
                "UPDATE contas SET nome = ?, tipo = ? WHERE id = ?",
                (nome, tipo, conta_id),
            )
            conn.commit()
            flash("Conta atualizada.", "success")
        else:
            flash("Preencha nome e tipo.", "error")
        conn.close()
        return redirect(url_for("admin_contas"))

    conta = conn.execute("SELECT * FROM contas WHERE id = ?", (conta_id,)).fetchone()
    conn.close()
    if not conta:
        flash("Conta não encontrada.", "error")
        return redirect(url_for("admin_contas"))
    return render_template("editar_conta.html", conta=conta)


@app.route("/admin/usuarios", methods=["GET", "POST"])
@requer_papel("admin")
def admin_usuarios():
    conn = get_conn()
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        usuario = request.form.get("usuario", "").strip()
        senha = request.form.get("senha", "")
        papel = request.form.get("papel")
        if nome and usuario and senha and papel:
            existente = conn.execute(
                "SELECT 1 FROM usuarios WHERE usuario = ?", (usuario,)
            ).fetchone()
            if existente:
                flash("Já existe um usuário com esse login.", "error")
            else:
                conn.execute(
                    """INSERT INTO usuarios (nome, usuario, senha_hash, papel)
                       VALUES (?,?,?,?)""",
                    (nome, usuario, generate_password_hash(senha), papel),
                )
                conn.commit()
                flash("Usuário criado com sucesso.", "success")
        else:
            flash("Preencha todos os campos.", "error")
        conn.close()
        return redirect(url_for("admin_usuarios"))

    usuarios = conn.execute("SELECT * FROM usuarios ORDER BY nome").fetchall()
    conn.close()
    return render_template("admin_usuarios.html", usuarios=usuarios)


@app.route("/admin/usuarios/<int:usuario_id>/toggle", methods=["POST"])
@requer_papel("admin")
def toggle_usuario(usuario_id):
    if usuario_id == session.get("usuario_id"):
        flash("Você não pode desativar seu próprio usuário.", "error")
        return redirect(url_for("admin_usuarios"))
    conn = get_conn()
    conn.execute("UPDATE usuarios SET ativo = NOT ativo WHERE id = ?", (usuario_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("admin_usuarios"))


@app.route("/conta", methods=["GET", "POST"])
def minha_conta():
    conn = get_conn()
    if request.method == "POST":
        senha_atual = request.form.get("senha_atual", "")
        nova_senha = request.form.get("nova_senha", "")
        row = conn.execute(
            "SELECT * FROM usuarios WHERE id = ?", (session["usuario_id"],)
        ).fetchone()
        if not check_password_hash(row["senha_hash"], senha_atual):
            flash("Senha atual incorreta.", "error")
        elif not nova_senha:
            flash("Informe a nova senha.", "error")
        else:
            conn.execute(
                "UPDATE usuarios SET senha_hash = ? WHERE id = ?",
                (generate_password_hash(nova_senha), session["usuario_id"]),
            )
            conn.commit()
            flash("Senha atualizada com sucesso.", "success")
        conn.close()
        return redirect(url_for("minha_conta"))

    conn.close()
    return render_template("conta.html")


@app.route("/api/dizimistas")
def api_dizimistas():
    termo = request.args.get("q", "")
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, nome FROM dizimistas WHERE ativo=TRUE AND nome ILIKE ? ORDER BY nome LIMIT 10",
        (f"%{termo}%",),
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])



_ESTADOS_CIVIS = ["Solteiro(a)", "Casado(a)", "Divorciado(a)", "Viúvo(a)", "Separado(a)", "União Estável"]


@app.route("/cadastro", methods=["GET", "POST"])
def cadastro_publico():
    if request.method == "POST":
        campos = ["nome", "sexo", "endereco", "numero", "bairro", "cep",
                  "naturalidade", "data_nascimento", "data_batizo", "fone",
                  "profissao", "rg", "cpf", "estado_civil", "nome_conjuge",
                  "cargo_igreja", "funcao"]
        dados = {c: request.form.get(c, "").strip() or None for c in campos}
        conn = get_conn()
        conn.execute(
            """INSERT INTO membros_pendentes
               (nome,sexo,endereco,numero,bairro,cep,naturalidade,data_nascimento,
                data_batizo,fone,profissao,rg,cpf,estado_civil,nome_conjuge,cargo_igreja,funcao)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            tuple(dados[c] for c in campos),
        )
        conn.commit()
        conn.close()
        return render_template("cadastro_publico_ok.html")
    return render_template("cadastro_publico.html", estados_civis=_ESTADOS_CIVIS)


@app.route("/admin/membros")
@requer_papel("admin", "tesoureiro")
def membros():
    conn = get_conn()
    rows = conn.execute(
        """SELECT m.*, d.nome AS dizimista_nome
           FROM membros m
           LEFT JOIN dizimistas d ON d.id = m.dizimista_id
           WHERE m.ativo = TRUE
           ORDER BY m.nome"""
    ).fetchall()
    pendentes = conn.execute(
        "SELECT COUNT(*) AS n FROM membros_pendentes WHERE status='pendente'"
    ).fetchone()["n"]
    conn.close()
    return render_template("membros.html", membros=rows, pendentes=pendentes)


@app.route("/admin/membros/pendentes")
@requer_papel("admin")
def membros_pendentes():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM membros_pendentes WHERE status='pendente' ORDER BY criado_em DESC"
    ).fetchall()
    conn.close()
    return render_template("membros_pendentes.html", pendentes=rows)


@app.route("/admin/membros/pendentes/<int:pid>/aprovar", methods=["GET", "POST"])
@requer_papel("admin")
def aprovar_pendente(pid):
    conn = get_conn()
    p = conn.execute("SELECT * FROM membros_pendentes WHERE id=?", (pid,)).fetchone()
    if not p:
        conn.close()
        flash("Cadastro pendente não encontrado.", "error")
        return redirect(url_for("membros_pendentes"))

    dizimistas_lista = conn.execute(
        "SELECT id, nome FROM dizimistas WHERE ativo=TRUE ORDER BY nome"
    ).fetchall()
    membros_lista = conn.execute(
        "SELECT id, nome FROM membros WHERE ativo=TRUE ORDER BY nome"
    ).fetchall()

    if request.method == "POST":
        acao = request.form.get("acao")
        vincular_id = request.form.get("dizimista_id") or None
        conjuge_membro_id = request.form.get("conjuge_membro_id") or None
        dizimista_casal_id = request.form.get("dizimista_casal_id") or None

        if conjuge_membro_id:
            conjuge_membro_id = int(conjuge_membro_id)
        if dizimista_casal_id:
            dizimista_casal_id = int(dizimista_casal_id)

        if acao == "novo":
            cur = conn.execute("INSERT INTO dizimistas (nome) VALUES (?)", (p["nome"],))
            diz_id = cur.lastrowid
        else:
            diz_id = int(vincular_id) if vincular_id else None
            if diz_id:
                conn.execute("UPDATE dizimistas SET nome=? WHERE id=?", (p["nome"], diz_id))

        novo_cur = conn.execute(
            """INSERT INTO membros
               (dizimista_id,conjuge_membro_id,dizimista_casal_id,
                nome,sexo,endereco,numero,bairro,cep,naturalidade,
                data_nascimento,data_batizo,fone,profissao,rg,cpf,
                estado_civil,nome_conjuge,cargo_igreja,funcao)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (diz_id, conjuge_membro_id, dizimista_casal_id,
             p["nome"], p["sexo"], p["endereco"], p["numero"], p["bairro"],
             p["cep"], p["naturalidade"], p["data_nascimento"], p["data_batizo"],
             p["fone"], p["profissao"], p["rg"], p["cpf"],
             p["estado_civil"], p["nome_conjuge"], p["cargo_igreja"], p["funcao"]),
        )
        novo_id = novo_cur.lastrowid

        # Vínculo bidirecional: atualiza o cônjuge com o ID deste novo membro
        if conjuge_membro_id:
            conn.execute(
                "UPDATE membros SET conjuge_membro_id=?, dizimista_casal_id=? WHERE id=?",
                (novo_id, dizimista_casal_id, conjuge_membro_id),
            )

        conn.execute("UPDATE membros_pendentes SET status='aprovado' WHERE id=?", (pid,))
        conn.commit()
        conn.close()
        flash(f"Membro '{p['nome']}' cadastrado com sucesso.", "success")
        return redirect(url_for("membros_pendentes"))

    conn.close()
    return render_template("aprovar_pendente.html", p=p, dizimistas=dizimistas_lista,
                           membros=membros_lista, estados_civis=_ESTADOS_CIVIS)


@app.route("/admin/membros/pendentes/<int:pid>/rejeitar", methods=["POST"])
@requer_papel("admin")
def rejeitar_pendente(pid):
    conn = get_conn()
    conn.execute("UPDATE membros_pendentes SET status='rejeitado' WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    flash("Cadastro rejeitado.", "success")
    return redirect(url_for("membros_pendentes"))


@app.route("/admin/membros/<int:mid>/editar", methods=["GET", "POST"])
@requer_papel("admin")
def editar_membro(mid):
    conn = get_conn()
    m = conn.execute("SELECT * FROM membros WHERE id=?", (mid,)).fetchone()
    if not m:
        conn.close()
        flash("Membro não encontrado.", "error")
        return redirect(url_for("membros"))
    membros_lista = conn.execute(
        "SELECT id, nome FROM membros WHERE ativo=TRUE AND id != ? ORDER BY nome", (mid,)
    ).fetchall()
    dizimistas_lista = conn.execute(
        "SELECT id, nome FROM dizimistas WHERE ativo=TRUE ORDER BY nome"
    ).fetchall()

    if request.method == "POST":
        conjuge_membro_id = request.form.get("conjuge_membro_id") or None
        dizimista_casal_id = request.form.get("dizimista_casal_id") or None
        if conjuge_membro_id:
            conjuge_membro_id = int(conjuge_membro_id)
        if dizimista_casal_id:
            dizimista_casal_id = int(dizimista_casal_id)

        conn.execute(
            """UPDATE membros SET nome=?,sexo=?,endereco=?,numero=?,bairro=?,cep=?,
               naturalidade=?,data_nascimento=?,data_batizo=?,fone=?,profissao=?,
               rg=?,cpf=?,estado_civil=?,nome_conjuge=?,cargo_igreja=?,funcao=?,
               conjuge_membro_id=?,dizimista_casal_id=?
               WHERE id=?""",
            (request.form.get("nome"), request.form.get("sexo"),
             request.form.get("endereco"), request.form.get("numero"),
             request.form.get("bairro"), request.form.get("cep") or None,
             request.form.get("naturalidade"), request.form.get("data_nascimento") or None,
             request.form.get("data_batizo") or None, request.form.get("fone"),
             request.form.get("profissao") or None, request.form.get("rg") or None,
             request.form.get("cpf") or None, request.form.get("estado_civil"),
             request.form.get("nome_conjuge") or None, request.form.get("cargo_igreja"),
             request.form.get("funcao"), conjuge_membro_id, dizimista_casal_id, mid),
        )
        # Vínculo bidirecional
        if conjuge_membro_id:
            conn.execute(
                "UPDATE membros SET conjuge_membro_id=?, dizimista_casal_id=? WHERE id=?",
                (mid, dizimista_casal_id, conjuge_membro_id),
            )
        conn.commit()
        conn.close()
        flash("Membro atualizado.", "success")
        return redirect(url_for("membros"))
    conn.close()
    return render_template("editar_membro.html", m=m, estados_civis=_ESTADOS_CIVIS,
                           membros=membros_lista, dizimistas=dizimistas_lista)


@app.route("/admin/membros/<int:mid>/toggle", methods=["POST"])
@requer_papel("admin")
def toggle_membro(mid):
    conn = get_conn()
    conn.execute("UPDATE membros SET ativo = NOT ativo WHERE id=?", (mid,))
    conn.commit()
    conn.close()
    return redirect(url_for("membros"))


@app.route("/api/casal-dizimista")
def api_casal_dizimista():
    """Dado um dizimista_id, retorna o dizimista do casal vinculado (se houver)."""
    diz_id = request.args.get("dizimista_id", type=int)
    if not diz_id:
        return jsonify(None)
    conn = get_conn()
    row = conn.execute(
        """SELECT d.id, d.nome
           FROM membros m
           JOIN dizimistas d ON d.id = m.dizimista_casal_id
           WHERE m.dizimista_id = ? AND m.dizimista_casal_id IS NOT NULL
           LIMIT 1""",
        (diz_id,),
    ).fetchone()
    conn.close()
    return jsonify(dict(row) if row else None)


if __name__ == "__main__":
    app.run(debug=True)
