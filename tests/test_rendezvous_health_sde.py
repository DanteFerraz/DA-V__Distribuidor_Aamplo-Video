# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# -*- coding: utf-8 -*-
"""Testes das sondas de saude do DA-V Rendezvous v3.5.0 e exportacao para o SDE v2.0."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from src.signaling.server.dav_rendezvous import DavRendezvousServer
from src.signaling.server.dav_sde_exporter import (
    DavRendezvousSdeExporter,
    probe_udp_stun,
    sanitize_context,
)


def _find_free_port(sock_type: int) -> int:
    s = socket.socket(socket.AF_INET, sock_type)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


def test_sanitize_context_redacts_secrets():
    dirty = {
        "pin": "246634221",
        "token": "abc123",
        "owner_proof": "deadbeef",
        "nested": {"auth_salt": "salt123", "safe_metric": 42},
        "client_ip": "127.0.0.1",
    }
    clean = sanitize_context(dirty)
    assert clean["pin"] == "[REDACTED]"
    assert clean["token"] == "[REDACTED]"
    assert clean["owner_proof"] == "[REDACTED]"
    assert clean["nested"]["auth_salt"] == "[REDACTED]"
    assert clean["nested"]["safe_metric"] == 42
    assert clean["client_ip"] == "127.0.0.1"


def test_rendezvous_health_probes_and_sde_exporter_end_to_end():
    received = []

    class _MockSdeHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append({
                "path": self.path,
                "api_key": self.headers.get("X-SDE-API-Key"),
                "body": json.loads(raw.decode("utf-8")) if raw else {},
            })
            resp = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format, *args):
            return

    mock_sde_port = _find_free_port(socket.SOCK_STREAM)
    sde_srv = HTTPServer(("127.0.0.1", mock_sde_port), _MockSdeHandler)
    sde_thread = threading.Thread(target=sde_srv.serve_forever, daemon=True)
    sde_thread.start()

    http_port = _find_free_port(socket.SOCK_STREAM)
    stun_port = _find_free_port(socket.SOCK_DGRAM)
    rv = DavRendezvousServer(
        host="127.0.0.1",
        http_port=http_port,
        stun_port=stun_port,
        enable_health_probes=False,
    )

    async def _run():
        loop = asyncio.get_running_loop()
        srv_task = asyncio.create_task(rv.start())
        await asyncio.sleep(0.15)
        try:
            # 1. Sonda UDP STUN direta (em thread executor para nao bloquear o event loop local)
            ok_stun, lat_ms, detail = await loop.run_in_executor(
                None, probe_udp_stun, "127.0.0.1", stun_port, 1.5
            )
            assert ok_stun is True
            assert lat_ms >= 0.0
            assert "STUN UDP OK" in detail
            assert rv.total_stun_requests >= 1

            # 2. Ciclo completo do exportador para o Mock SDE
            exporter = DavRendezvousSdeExporter(
                server=rv,
                sde_url=f"http://127.0.0.1:{mock_sde_port}",
                api_key="sde_test_dav_key_123",
                push_enabled=True,
                interval_sec=30.0,
                rss_warn_mb=4096.0,
                fd_warn_limit=8192,
            )
            rv.sde_exporter = exporter
            snap = await exporter.run_probe_cycle()
            assert snap["udp_stun_ok"] is True
            assert snap["http_ok"] is True
            assert snap["event_loop_lag_ms"] >= 0.0

            # 3. GET /p2p/health enriquecido
            def _fetch_health():
                with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/p2p/health", timeout=3.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            st_code, health = await loop.run_in_executor(None, _fetch_health)
            assert st_code == 200
            assert health["version"] == DavRendezvousServer.VERSION
            assert health["status"] == "online"
            assert health["probes"]["udp_stun_ok"] is True
            assert health["probes"]["sde_push_enabled"] is True

            # 4. Excecao reportada ao SDE com redacao de segredos
            await exporter.report_exception_async(
                ValueError("erro de teste"),
                context={"pin": "999888777", "component": "unit_test"},
                nivel="ERROR",
            )

            # 5. Estado degradado quando STUN falha -> /p2p/health retorna 503
            rv.update_probe_state({"udp_stun_ok": False, "udp_stun_detail": "simulado"})

            def _fetch_degraded():
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{http_port}/p2p/health", timeout=3.0)
                    return 200, {}
                except urllib.error.HTTPError as he:
                    return he.code, json.loads(he.read().decode("utf-8"))

            deg_code, degraded_body = await loop.run_in_executor(None, _fetch_degraded)
            assert deg_code == 503
            assert degraded_body["status"] == "degraded"
            assert degraded_body["probes"]["udp_stun_ok"] is False
        finally:
            srv_task.cancel()
            try:
                await srv_task
            except asyncio.CancelledError:
                pass

    try:
        asyncio.run(_run())
    finally:
        sde_srv.shutdown()
        sde_srv.server_close()

    paths = [item["path"] for item in received]
    assert "/api/v1/ingest/heartbeat" in paths
    assert "/api/v1/ingest/metrics/network" in paths
    assert "/api/v1/ingest/exception" in paths
    assert all(item["api_key"] == "sde_test_dav_key_123" for item in received)

    exc_item = next(
        item
        for item in received
        if item["path"] == "/api/v1/ingest/exception"
        and item["body"].get("tipo_excecao") == "ValueError"
    )
    assert exc_item["body"]["contexto"]["pin"] == "[REDACTED]"
    assert exc_item["body"]["contexto"]["component"] == "unit_test"
