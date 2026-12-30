#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Sondas de Saude e Exportador de Telemetria do DA-V Rendezvous para o Hub SDE v2.0
Autor: Dante Ferraz (MonoTech)

Operacao em stdlib pura (sem dependencias externas):
1. Sonda ativa de auto-diagnostico do gateway UDP STUN (`DAV_STUN_REQ` IPv4/IPv6),
   latencia do event-loop asyncio, uso de RAM RSS e contagem de file descriptors.
2. Push assincrono opcional para a Ingestion API do SDE (`/api/v1/ingest/heartbeat`,
   `/api/v1/ingest/metrics/network` e `/api/v1/ingest/exception`) com autenticacao
   via `X-SDE-API-Key` e sanitizacao estrita de segredos.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import traceback
import urllib.request
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("DAV-Rendezvous.SDE")

_SECRET_KEYS = ("pin", "token", "secret", "password", "senha", "owner_proof", "auth", "key")


def sanitize_context(ctx: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Remove qualquer dado sensivel antes de despachar contexto para telemetria externa."""
    if not isinstance(ctx, dict):
        return {}
    clean: Dict[str, Any] = {}
    for k, v in ctx.items():
        kl = str(k).lower()
        if any(sk in kl for sk in _SECRET_KEYS):
            clean[str(k)] = "[REDACTED]"
        elif isinstance(v, dict):
            clean[str(k)] = sanitize_context(v)
        else:
            clean[str(k)] = v
    return clean


def probe_udp_stun(
    host: str = "127.0.0.1",
    port: int = 8768,
    timeout_sec: float = 1.5,
    ipv6: bool = False,
) -> Tuple[bool, float, str]:
    """Executa sonda UDP real `DAV_STUN_REQ` contra o gateway STUN/Relay."""
    fam = socket.AF_INET6 if ipv6 else socket.AF_INET
    s = socket.socket(fam, socket.SOCK_DGRAM)
    s.settimeout(max(0.2, float(timeout_sec)))
    t0 = time.perf_counter()
    try:
        s.sendto(b"DAV_STUN_REQ", (host, int(port)))
        data, _ = s.recvfrom(2048)
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        payload = json.loads(data.decode("utf-8"))
        if isinstance(payload, dict) and payload.get("status") == "ok":
            return True, lat_ms, f"STUN UDP OK ({lat_ms} ms)"
        return False, lat_ms, "STUN resposta inesperada"
    except socket.timeout:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, lat_ms, f"STUN UDP timeout ({timeout_sec}s)"
    except OSError as exc:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, lat_ms, f"STUN UDP erro socket: {exc}"
    except Exception as exc:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, lat_ms, f"STUN UDP erro: {exc}"
    finally:
        try:
            s.close()
        except Exception:
            pass


def read_process_health() -> Dict[str, Any]:
    """Coleta RSS (MB) e numero de descritores abertos sem dependencias externas."""
    rss_mb = 0.0
    fd_count = 0

    try:
        if os.path.isfile("/proc/self/status"):
            with open("/proc/self/status", "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            rss_mb = round(int(parts[1]) / 1024.0, 2)
                        break
        if os.path.isdir("/proc/self/fd"):
            fd_count = len(os.listdir("/proc/self/fd"))
    except Exception:
        pass

    if rss_mb == 0.0:
        try:
            import psutil  # type: ignore

            proc = psutil.Process(os.getpid())
            rss_mb = round(proc.memory_info().rss / (1024.0 * 1024.0), 2)
            if hasattr(proc, "num_fds"):
                fd_count = int(proc.num_fds())
            elif hasattr(proc, "num_handles"):
                fd_count = int(proc.num_handles())
        except Exception:
            pass

    return {"rss_mb": rss_mb, "fd_count": fd_count}


class DavRendezvousSdeExporter:
    """
    Orquestrador de sondas internas de saude do Rendezvous e exportacao push para o SDE v2.0.
    Mesmo com `push_enabled=False`, mantem as sondas locais ativas para enriquecer `/p2p/health`.
    """

    def __init__(
        self,
        server: Any,
        sde_url: Optional[str] = None,
        api_key: Optional[str] = None,
        push_enabled: Optional[bool] = None,
        interval_sec: Optional[float] = None,
        rss_warn_mb: float = 100.0,
        fd_warn_limit: int = 512,
    ):
        self.server = server
        self.sde_url = str(
            sde_url if sde_url is not None else os.environ.get("DAV_SDE_URL", "http://127.0.0.1:5001")
        ).rstrip("/")
        self.api_key = str(
            api_key if api_key is not None else os.environ.get("DAV_SDE_API_KEY", "")
        ).strip()
        env_enabled = os.environ.get("DAV_SDE_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
        self.push_enabled = bool((env_enabled if push_enabled is None else push_enabled) and self.api_key)
        self.interval_sec = max(
            1.0,
            float(interval_sec if interval_sec is not None else os.environ.get("DAV_SDE_INTERVAL_SEC", "15")),
        )
        self.rss_warn_mb = float(rss_warn_mb)
        self.fd_warn_limit = int(fd_warn_limit)

        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._prev_ts = time.monotonic()
        self._prev_relayed_pkts = 0
        self._prev_relayed_bytes = 0
        self._prev_relay_drops = 0
        self._prev_sec_counters: Dict[str, int] = {
            "conflict_409": 0,
            "rate_limit_429": 0,
            "upgrade_426": 0,
            "payload_413": 0,
            "ed25519_fail": 0,
            "relay_replay_drop": 0,
            "relay_auth_fail": 0,
        }
        self._last_degraded_alert_ts = 0.0
        self._last_resource_alert_ts = 0.0
        self._last_security_alert_ts = 0.0

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._probe_loop(), name="dav-rendezvous-health-probes")
        if self.push_enabled:
            logger.info(
                f"Sondas de saude + exportador SDE ativos -> {self.sde_url} (intervalo {self.interval_sec:.0f}s)"
            )
        else:
            logger.info(
                f"Sondas locais de saude ativas (intervalo {self.interval_sec:.0f}s; push SDE desativado)"
            )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._task = None

    def _http_post(self, path: str, payload: Dict[str, Any], timeout_sec: float = 2.5) -> bool:
        if not self.push_enabled or not self.sde_url or not self.api_key:
            return False
        url = f"{self.sde_url}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-SDE-API-Key": self.api_key,
                "User-Agent": "DAV-Rendezvous-SDE-Probe/3.6.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                return 200 <= int(resp.status) < 300
        except Exception as exc:
            logger.debug(f"Falha ao enviar telemetria SDE ({path}): {exc}")
            return False

    async def run_probe_cycle(self) -> Dict[str, Any]:
        """Executa uma rodada completa de auto-sondagem e (se ativo) envia ao SDE."""
        loop = asyncio.get_running_loop()

        # 1. Medicao de lag do event loop
        t_lag0 = time.perf_counter()
        await asyncio.sleep(0.05)
        loop_lag_ms = round(max(0.0, (time.perf_counter() - t_lag0 - 0.05) * 1000.0), 2)

        # 2. Sonda ativa UDP STUN IPv4 (+ IPv6 quando dual-stack)
        stun_port = int(getattr(self.server, "stun_port", 8768))
        bind_host = str(getattr(self.server, "host", "0.0.0.0"))
        probe_v4_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "", "127.0.0.1") else bind_host
        v4_ok, v4_lat, v4_detail = await loop.run_in_executor(
            None, probe_udp_stun, probe_v4_host, stun_port, 1.5, False
        )
        v6_ok = False
        if bind_host in ("0.0.0.0", "::", "") and getattr(socket, "has_ipv6", False):
            v6_ok, _, _ = await loop.run_in_executor(
                None, probe_udp_stun, "::1", stun_port, 1.0, True
            )

        # 3. Saude do processo + taxas diferenciais
        proc_health = read_process_health()
        now_m = time.monotonic()
        dt = max(0.1, now_m - self._prev_ts)
        cur_pkts = int(getattr(self.server, "total_relayed_packets", 0))
        cur_bytes = int(getattr(self.server, "total_relayed_bytes", 0))
        cur_drops = int(getattr(self.server, "total_relay_drops", 0))

        d_pkts = max(0, cur_pkts - self._prev_relayed_pkts)
        d_bytes = max(0, cur_bytes - self._prev_relayed_bytes)
        d_drops = max(0, cur_drops - self._prev_relay_drops)

        relay_pps = round(d_pkts / dt, 2)
        relay_mbps = round((d_bytes * 8.0) / (dt * 1_000_000.0), 3)
        drop_rate = round(d_drops / dt, 2)

        self._prev_ts = now_m
        self._prev_relayed_pkts = cur_pkts
        self._prev_relayed_bytes = cur_bytes
        self._prev_relay_drops = cur_drops

        cur_sec = {
            "conflict_409": int(getattr(self.server, "total_conflict_409", 0)),
            "rate_limit_429": int(getattr(self.server, "total_rate_limit_429", 0)),
            "upgrade_426": int(getattr(self.server, "total_upgrade_required_426", 0)),
            "payload_413": int(getattr(self.server, "total_payload_too_large_413", 0)),
            "ed25519_fail": int(getattr(self.server, "total_ed25519_failures", 0)),
            "relay_replay_drop": int(getattr(self.server, "total_relay_replay_drops", 0)),
            "relay_auth_fail": int(getattr(self.server, "total_relay_auth_failures", 0)),
        }
        sec_deltas = {k: max(0, cur_sec[k] - self._prev_sec_counters.get(k, 0)) for k in cur_sec}
        self._prev_sec_counters = cur_sec

        snapshot = {
            "http_ok": True,
            "udp_stun_ok": v4_ok,
            "udp_stun_latency_ms": v4_lat,
            "udp_stun_detail": v4_detail,
            "udp_stun_v6_ok": v6_ok,
            "event_loop_lag_ms": loop_lag_ms,
            "rss_mb": proc_health["rss_mb"],
            "fd_count": proc_health["fd_count"],
            "relay_pps": relay_pps,
            "relay_mbps": relay_mbps,
            "relay_drop_rate": drop_rate,
            "security_deltas": sec_deltas,
            "last_probe_ts": round(time.time(), 2),
        }
        if hasattr(self.server, "update_probe_state"):
            self.server.update_probe_state(snapshot)

        # 4. Push opcional para SDE v2.0
        if self.push_enabled:
            active_sessions = len(getattr(self.server, "sessions", {}))
            active_conns = (
                int(getattr(self.server, "active_sse_streams", 0))
                + int(getattr(self.server, "active_ws_relays", 0))
                + int(getattr(self.server, "active_http_relays", 0))
            )
            version_str = str(getattr(self.server, "VERSION", "3.6.0"))
            stun_tag = f"STUN OK ({v4_lat} ms)" if v4_ok else f"STUN FALHA ({v4_detail})"
            sec_anom_total = sum(sec_deltas.values())
            sec_tag = f" | SecAnom +{sec_anom_total}" if sec_anom_total > 0 else ""
            detail = (
                f"Rendezvous v{version_str} | {stun_tag} | "
                f"{active_sessions} sessao(oes) | RSS {proc_health['rss_mb']} MB | FDs {proc_health['fd_count']}{sec_tag}"
            )

            hb_payload = {
                "versao": f"DAV-Rendezvous v{version_str}",
                "tipo_sistema": "p2p_rendezvous",
                "latencia_ms": v4_lat,
                "status_detalhe": detail[:255],
            }
            net_payload = {
                "interface_rede": "dav-rendezvous",
                "mbps_in": relay_mbps,
                "mbps_out": relay_mbps,
                "pacotes_enviados_sec": relay_pps,
                "pacotes_recebidos_sec": relay_pps,
                "taxa_drops_pacotes": drop_rate,
                "conexoes_ativas_tcp": active_conns,
                "streams_ativos": active_sessions,
                "bytes_pacing_delay_ms": loop_lag_ms,
                "status_detalhe": detail[:255],
            }
            await loop.run_in_executor(None, self._http_post, "/api/v1/ingest/heartbeat", hb_payload)
            await loop.run_in_executor(None, self._http_post, "/api/v1/ingest/metrics/network", net_payload)

            if not v4_ok and (now_m - self._last_degraded_alert_ts) >= 60.0:
                self._last_degraded_alert_ts = now_m
                await self.report_exception_async(
                    RuntimeError(f"Sonda local STUN UDP falhou: {v4_detail}"),
                    context={"stun_port": stun_port, "rss_mb": proc_health["rss_mb"], "fd_count": proc_health["fd_count"]},
                    nivel="CRITICAL",
                )
            if (
                (proc_health["rss_mb"] >= self.rss_warn_mb or proc_health["fd_count"] >= self.fd_warn_limit)
                and (now_m - self._last_resource_alert_ts) >= 300.0
            ):
                self._last_resource_alert_ts = now_m
                await self.report_exception_async(
                    RuntimeError(
                        f"Limiar de recursos atingido no Rendezvous (RSS={proc_health['rss_mb']} MB, FDs={proc_health['fd_count']})"
                    ),
                    context=proc_health,
                    nivel="WARNING",
                )
            if (
                (
                    sec_deltas["ed25519_fail"] >= 3
                    or sec_deltas["rate_limit_429"] >= 5
                    or sec_deltas["upgrade_426"] >= 3
                    or sec_deltas["payload_413"] >= 3
                    or sec_deltas["relay_replay_drop"] >= 20
                    or sec_deltas["relay_auth_fail"] >= 20
                )
                and (now_m - self._last_security_alert_ts) >= 120.0
            ):
                self._last_security_alert_ts = now_m
                await self.report_exception_async(
                    RuntimeError(f"Anomalia de seguranca detectada no Rendezvous: {sec_deltas}"),
                    context={"security_deltas": sec_deltas, "security_totals": cur_sec},
                    nivel="WARNING",
                )

        return snapshot

    async def report_exception_async(
        self,
        exc: BaseException,
        context: Optional[Dict[str, Any]] = None,
        nivel: str = "ERROR",
    ) -> bool:
        if not self.push_enabled:
            return False
        tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        payload = {
            "tipo_excecao": type(exc).__name__,
            "mensagem": str(exc) or type(exc).__name__,
            "traceback": tb_str[:4000],
            "nivel": nivel.upper(),
            "contexto": sanitize_context(context),
        }
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._http_post, "/api/v1/ingest/exception", payload)

    def report_exception_background(
        self,
        exc: BaseException,
        context: Optional[Dict[str, Any]] = None,
        nivel: str = "ERROR",
    ) -> None:
        if not self.push_enabled:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.report_exception_async(exc, context=context, nivel=nivel))
        except RuntimeError:
            pass

    async def _probe_loop(self) -> None:
        # Executa primeiro ciclo logo na subida para popular /p2p/health imediatamente
        try:
            await self.run_probe_cycle()
        except Exception as exc:
            logger.debug(f"Erro no ciclo inicial de sondas: {exc}")

        while self._running:
            try:
                await asyncio.sleep(self.interval_sec)
                if not self._running:
                    break
                await self.run_probe_cycle()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"Erro no loop de sondas de saude: {exc}")
                await asyncio.sleep(5.0)
