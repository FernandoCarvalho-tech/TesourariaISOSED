"""
keepalive.py - Mantém o projeto Supabase (plano free) ativo.

Objetivo
    O Supabase free pausa o projeto quando não vê "atividade suficiente" em
    7 dias. O SELECT 1 que o /health faz pelo pooler (a cada 5 min, via
    UptimeRobot) NÃO bastou: o projeto foi pausado mesmo com o /health
    respondendo 200 de 06/12 a 11/12/2026. Por isso este módulo gera
    atividade pela API REST do próprio Supabase (PostgREST), chamando a
    função keepalive_ping(), que grava um timestamp numa tabela de 1 linha.

Entradas (variáveis de ambiente)
    SUPABASE_URL            ex.: https://<ref>.supabase.co  (sem barra final)
    SUPABASE_KEEPALIVE_KEY  chave publishable (sb_publishable_...) ou anon
                            legada. Só tem permissão de EXECUTE na função.
    KEEPALIVE_INTERVAL_H    intervalo mínimo entre pings (padrão 6 horas)
    KEEPALIVE_TIMEOUT_S     timeout da chamada HTTP (padrão 5 s)

Saída
    Nenhuma para o cliente. Resultado só no log ("keepalive: ok" / falha).

Dependências
    Somente biblioteca padrão (urllib). Exige a migração
    sql/2026-12-11_keepalive.sql aplicada no Supabase.

Versão 1.0 - 2026-12-11
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger("tesouraria.keepalive")

RPC_PATH = "/rest/v1/rpc/keepalive_ping"


@dataclass(frozen=True)
class KeepaliveConfig:
    url: str
    key: str
    interval_s: float
    timeout_s: float

    @classmethod
    def from_env(cls) -> Optional["KeepaliveConfig"]:
        """Lê a configuração do ambiente. Retorna None se estiver incompleta."""
        url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
        key = os.environ.get("SUPABASE_KEEPALIVE_KEY", "").strip()
        if not url or not key:
            return None
        if not url.startswith("https://"):
            log.warning("keepalive: SUPABASE_URL precisa comecar com https://; desativado")
            return None
        try:
            interval_h = float(os.environ.get("KEEPALIVE_INTERVAL_H", "6"))
            timeout_s = float(os.environ.get("KEEPALIVE_TIMEOUT_S", "5"))
        except ValueError:
            log.warning("keepalive: KEEPALIVE_INTERVAL_H/TIMEOUT_S invalidos; usando padrao")
            interval_h, timeout_s = 6.0, 5.0
        # Limites de sanidade: nunca mais que 1 ping/10 min, nunca menos que 1/dia.
        interval_h = min(max(interval_h, 1 / 6), 24.0)
        timeout_s = min(max(timeout_s, 1.0), 20.0)
        return cls(url=url, key=key, interval_s=interval_h * 3600, timeout_s=timeout_s)


def _build_request(cfg: KeepaliveConfig) -> urllib.request.Request:
    headers = {
        "apikey": cfg.key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    # Chave anon legada é um JWT e vai também no Authorization.
    # Chave nova (sb_publishable_...) vai só no header apikey.
    if cfg.key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {cfg.key}"
    return urllib.request.Request(
        cfg.url + RPC_PATH, data=b"{}", headers=headers, method="POST"
    )


def ping_supabase(cfg: KeepaliveConfig,
                  opener: Callable[..., object] = urllib.request.urlopen) -> bool:
    """Chama a RPC keepalive_ping uma vez. Nunca levanta exceção.

    Retorna True se o Supabase respondeu 2xx. Erros vão para o log sem a
    chave e sem o corpo da resposta.
    """
    req = _build_request(cfg)
    try:
        with opener(req, timeout=cfg.timeout_s) as resp:  # type: ignore[attr-defined]
            status = getattr(resp, "status", 200)
            body = resp.read(200)
        if 200 <= status < 300:
            try:
                ultimo = json.loads(body or b"null")
            except ValueError:
                ultimo = None
            log.info("keepalive: ok (last_ping=%s)", ultimo)
            return True
        log.warning("keepalive: resposta inesperada HTTP %s", status)
    except urllib.error.HTTPError as exc:
        # 404 = migração não aplicada; 401/403 = chave errada ou sem GRANT;
        # 5xx/540 = projeto pausado ou reiniciando.
        log.warning("keepalive: HTTP %s ao chamar keepalive_ping", exc.code)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("keepalive: falha de rede (%s)", exc.__class__.__name__)
    return False


class Keepalive:
    """Dispara ping_supabase no máximo 1x por intervalo, em thread separada.

    Chamado a partir do /health: como o UptimeRobot bate a cada 5 min, não é
    preciso agendador novo. A thread evita que a resposta do /health espere
    pela chamada HTTP ao Supabase, e o lock evita pings simultâneos.
    """

    def __init__(self, cfg: Optional[KeepaliveConfig],
                 clock: Callable[[], float] = time.monotonic,
                 pinger: Callable[[KeepaliveConfig], bool] = ping_supabase,
                 run_async: bool = True) -> None:
        self.cfg = cfg
        self._clock = clock
        self._pinger = pinger
        self._async = run_async
        self._lock = threading.Lock()
        self._ultimo_ok: Optional[float] = None
        self._ultima_tentativa: Optional[float] = None
        if cfg is None:
            log.info("keepalive: desativado (SUPABASE_URL/SUPABASE_KEEPALIVE_KEY ausentes)")

    def _vencido(self, agora: float) -> bool:
        assert self.cfg is not None
        precisa = self._ultimo_ok is None or agora - self._ultimo_ok >= self.cfg.interval_s
        # Após falha, re-tenta no máximo a cada 15 min (não martela o Supabase).
        espera = min(900.0, self.cfg.interval_s)
        pode = self._ultima_tentativa is None or agora - self._ultima_tentativa >= espera
        return precisa and pode

    def _executar(self) -> None:
        try:
            assert self.cfg is not None
            if self._pinger(self.cfg):
                self._ultimo_ok = self._clock()
        finally:
            self._lock.release()

    def tick(self) -> bool:
        """Dispara o ping se estiver vencido. Retorna True se disparou."""
        if self.cfg is None:
            return False
        agora = self._clock()
        if not self._vencido(agora):
            return False
        if not self._lock.acquire(blocking=False):
            return False  # já há um ping em andamento
        self._ultima_tentativa = agora
        if self._async:
            threading.Thread(target=self._executar, name="keepalive", daemon=True).start()
        else:
            self._executar()
        return True
