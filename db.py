import os
import psycopg2
import psycopg2.extras
from werkzeug.security import generate_password_hash

DATABASE_URL = os.environ.get("DATABASE_URL")


class _PGCursor:
    """Wraps a psycopg2 cursor to expose sqlite3-style .lastrowid."""

    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()


class _PGConnection:
    """Wraps a psycopg2 connection to expose a sqlite3-style .execute() API
    (using '?' placeholders and dict-like rows) so the rest of the app can stay unchanged."""

    def __init__(self, raw_conn):
        self._conn = raw_conn

    def execute(self, query, params=()):
        pg_query = query.replace("?", "%s")
        cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        is_insert = pg_query.strip().upper().startswith("INSERT")
        if is_insert and "RETURNING" not in pg_query.upper():
            pg_query += " RETURNING id"
        cur.execute(pg_query, params)
        lastrowid = None
        if is_insert:
            row = cur.fetchone()
            lastrowid = row["id"] if row else None
        return _PGCursor(cur, lastrowid)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def get_conn():
    raw_conn = psycopg2.connect(DATABASE_URL)
    return _PGConnection(raw_conn)


HEALTHCHECK_TIMEOUT_S = int(os.environ.get("HEALTHCHECK_TIMEOUT_S", "5"))


def check_db() -> None:
    """Verifica se o banco responde, com timeout curto.

    Usado pela rota /health (monitor externo, ex.: UptimeRobot). Faz um
    SELECT 1 real, para que o monitor detecte banco pausado/fora do ar e, de
    quebra, gere atividade no Supabase free (que pausa por inatividade).
    Levanta psycopg2.Error se não conectar ou não responder.
    """
    raw_conn = psycopg2.connect(DATABASE_URL, connect_timeout=HEALTHCHECK_TIMEOUT_S)
    try:
        with raw_conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    finally:
        raw_conn.close()


def init_db():
    conn = get_conn()
    cur = conn._conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            usuario TEXT UNIQUE NOT NULL,
            senha_hash TEXT NOT NULL,
            papel TEXT NOT NULL CHECK (papel IN ('admin', 'tesoureiro', 'visualizador')),
            ativo BOOLEAN NOT NULL DEFAULT TRUE,
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("SELECT 1 FROM usuarios WHERE usuario = %s", ("admin",))
    if not cur.fetchone():
        cur.execute(
            "INSERT INTO usuarios (nome, usuario, senha_hash, papel) VALUES (%s, %s, %s, %s)",
            ("Administrador", "admin", generate_password_hash("admin123"), "admin"),
        )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS contas (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            tipo TEXT NOT NULL CHECK (tipo IN ('dinheiro', 'moedas', 'banco', 'outro')),
            ativo BOOLEAN NOT NULL DEFAULT TRUE
        )
    """)
    cur.execute("SELECT 1 FROM contas")
    if not cur.fetchone():
        for nome, tipo in [
            ("Dinheiro", "dinheiro"),
            ("Cofrinho (moedas)", "moedas"),
            ("Banco", "banco"),
        ]:
            cur.execute(
                "INSERT INTO contas (nome, tipo) VALUES (%s, %s)", (nome, tipo)
            )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS dizimistas (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            ativo BOOLEAN NOT NULL DEFAULT TRUE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS entradas (
            id SERIAL PRIMARY KEY,
            tipo TEXT NOT NULL CHECK (tipo IN ('dizimo', 'oferta_nominal', 'oferta_coletiva')),
            dizimista_id INTEGER REFERENCES dizimistas (id),
            nome_avulso TEXT,
            valor NUMERIC(12, 2) NOT NULL,
            conta_id INTEGER NOT NULL REFERENCES contas (id),
            data DATE NOT NULL,
            observacao TEXT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios (id),
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS saidas (
            id SERIAL PRIMARY KEY,
            categoria TEXT NOT NULL DEFAULT 'OUTROS',
            motivo TEXT NOT NULL,
            valor NUMERIC(12, 2) NOT NULL,
            conta_id INTEGER NOT NULL REFERENCES contas (id),
            data DATE NOT NULL,
            observacao TEXT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios (id),
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("ALTER TABLE saidas ADD COLUMN IF NOT EXISTS categoria TEXT NOT NULL DEFAULT 'OUTROS'")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS transferencias (
            id SERIAL PRIMARY KEY,
            conta_origem_id INTEGER NOT NULL REFERENCES contas (id),
            conta_destino_id INTEGER NOT NULL REFERENCES contas (id),
            valor NUMERIC(12, 2) NOT NULL,
            data DATE NOT NULL,
            motivo TEXT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios (id),
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS dizimo_pastor (
            id SERIAL PRIMARY KEY,
            mes TEXT NOT NULL UNIQUE,
            valor NUMERIC(12,2) NOT NULL DEFAULT 0,
            observacao TEXT,
            usuario_id INTEGER REFERENCES usuarios (id),
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS membros (
            id SERIAL PRIMARY KEY,
            dizimista_id INTEGER REFERENCES dizimistas (id),
            nome TEXT NOT NULL,
            sexo TEXT,
            endereco TEXT,
            numero TEXT,
            bairro TEXT,
            cep TEXT,
            naturalidade TEXT,
            data_nascimento DATE,
            data_batizo DATE,
            fone TEXT,
            profissao TEXT,
            rg TEXT,
            cpf TEXT,
            estado_civil TEXT,
            nome_conjuge TEXT,
            cargo_igreja TEXT,
            funcao TEXT,
            ativo BOOLEAN NOT NULL DEFAULT TRUE,
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS membros_pendentes (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            sexo TEXT,
            endereco TEXT,
            numero TEXT,
            bairro TEXT,
            cep TEXT,
            naturalidade TEXT,
            data_nascimento DATE,
            data_batizo DATE,
            fone TEXT,
            profissao TEXT,
            rg TEXT,
            cpf TEXT,
            estado_civil TEXT,
            nome_conjuge TEXT,
            cargo_igreja TEXT,
            funcao TEXT,
            status TEXT NOT NULL DEFAULT 'pendente',
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)

    # Efetivação do envio das taxas de um mês (1 por mês). As saídas geradas
    # apontam para cá; desfazer apaga a efetivação e as saídas juntas.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS fechamento_efetivacoes (
            id SERIAL PRIMARY KEY,
            mes TEXT NOT NULL UNIQUE,
            data_envio DATE NOT NULL,
            conta_id INTEGER NOT NULL REFERENCES contas (id),
            valor_sede NUMERIC(12,2) NOT NULL DEFAULT 0,
            valor_fundo NUMERIC(12,2) NOT NULL DEFAULT 0,
            valor_regional NUMERIC(12,2) NOT NULL DEFAULT 0,
            usuario_id INTEGER NOT NULL REFERENCES usuarios (id),
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute(
        "ALTER TABLE saidas ADD COLUMN IF NOT EXISTS efetivacao_id INTEGER "
        "REFERENCES fechamento_efetivacoes (id) ON DELETE SET NULL"
    )

    # Comprovantes de pagamento (taxas e Dízimo do Pastor). Arquivo no próprio
    # banco (BYTEA), já reduzido; listagens nunca selecionam a coluna conteudo.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS comprovantes (
            id SERIAL PRIMARY KEY,
            mes TEXT NOT NULL,
            tipo TEXT NOT NULL CHECK (tipo IN ('sede', 'fundo', 'regional', 'dizimo_pastor', 'outro')),
            nome_arquivo TEXT NOT NULL,
            mime TEXT NOT NULL,
            tamanho INTEGER NOT NULL,
            conteudo BYTEA NOT NULL,
            usuario_id INTEGER NOT NULL REFERENCES usuarios (id),
            criado_em TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_comprovantes_mes ON comprovantes (mes)")

    cur.execute("ALTER TABLE membros ADD COLUMN IF NOT EXISTS conjuge_membro_id INTEGER REFERENCES membros(id)")
    cur.execute("ALTER TABLE membros ADD COLUMN IF NOT EXISTS dizimista_casal_id INTEGER REFERENCES dizimistas(id)")

    conn.commit()
    conn.close()
