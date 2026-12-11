"""Testes do keepalive (sem rede e sem banco: tudo simulado)."""

import io
import urllib.error

import pytest

import keepalive as ka


def _cfg(**kw):
    base = dict(url="https://abc.supabase.co", key="sb_publishable_x",
                interval_s=6 * 3600, timeout_s=5)
    base.update(kw)
    return ka.KeepaliveConfig(**base)


class _Resp(io.BytesIO):
    def __init__(self, body=b'"2026-12-11T00:00:00+00:00"', status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# --- configuração -------------------------------------------------------------

def test_config_ausente_desativa(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEEPALIVE_KEY", raising=False)
    assert ka.KeepaliveConfig.from_env() is None


def test_config_exige_https(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "http://abc.supabase.co")
    monkeypatch.setenv("SUPABASE_KEEPALIVE_KEY", "k")
    assert ka.KeepaliveConfig.from_env() is None


def test_config_limita_intervalo(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://abc.supabase.co/")
    monkeypatch.setenv("SUPABASE_KEEPALIVE_KEY", "k")
    monkeypatch.setenv("KEEPALIVE_INTERVAL_H", "999")
    cfg = ka.KeepaliveConfig.from_env()
    assert cfg.url == "https://abc.supabase.co"
    assert cfg.interval_s == 24 * 3600


# --- requisição ---------------------------------------------------------------

def test_chave_publishable_nao_vai_no_authorization():
    req = ka._build_request(_cfg())
    assert req.get_header("Apikey") == "sb_publishable_x"
    assert req.get_header("Authorization") is None
    assert req.full_url == "https://abc.supabase.co/rest/v1/rpc/keepalive_ping"
    assert req.get_method() == "POST"


def test_chave_jwt_vai_no_authorization():
    req = ka._build_request(_cfg(key="eyJabc"))
    assert req.get_header("Authorization") == "Bearer eyJabc"


def test_ping_ok():
    assert ka.ping_supabase(_cfg(), opener=lambda req, timeout: _Resp()) is True


def test_ping_http_erro_nao_levanta(caplog):
    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)
    assert ka.ping_supabase(_cfg(), opener=opener) is False
    assert "HTTP 404" in caplog.text
    assert "sb_publishable_x" not in caplog.text  # chave nunca no log


def test_ping_timeout_nao_levanta():
    def opener(req, timeout):
        raise TimeoutError()
    assert ka.ping_supabase(_cfg(), opener=opener) is False


# --- agendamento --------------------------------------------------------------

class _Relogio:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_throttle_respeita_intervalo():
    rel, chamadas = _Relogio(), []
    k = ka.Keepalive(_cfg(), clock=rel, run_async=False,
                     pinger=lambda c: chamadas.append(1) or True)
    assert k.tick() is True
    rel.t += 3600                      # 1 h depois: ainda não
    assert k.tick() is False
    rel.t += 5 * 3600 + 1              # passou de 6 h: dispara
    assert k.tick() is True
    assert len(chamadas) == 2


def test_falha_reintenta_a_cada_15_min():
    rel, chamadas = _Relogio(), []
    k = ka.Keepalive(_cfg(), clock=rel, run_async=False,
                     pinger=lambda c: chamadas.append(1) and False)
    assert k.tick() is True
    rel.t += 300
    assert k.tick() is False           # 5 min depois da falha: espera
    rel.t += 600
    assert k.tick() is True            # 15 min: tenta de novo
    assert len(chamadas) == 2


def test_desativado_nao_faz_nada():
    k = ka.Keepalive(None, run_async=False, pinger=lambda c: pytest.fail("não deveria pingar"))
    assert k.tick() is False


# --- integração com o /health -------------------------------------------------

def test_health_dispara_keepalive_e_nao_muda_status(monkeypatch):
    import db
    monkeypatch.setattr(db, "init_db", lambda: None)
    import app as app_mod
    monkeypatch.setattr(app_mod, "check_db", lambda: None)
    disparos = []
    monkeypatch.setattr(app_mod.keepalive, "tick", lambda: disparos.append(1) or True)
    resp = app_mod.app.test_client().get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}
    assert disparos == [1]
