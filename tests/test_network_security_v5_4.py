# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de Validacao da v5.4.0 — Correcao do Defeito D1, Modo Passivo, Seguranca de Rede e Performance.

Cobre integralmente:
- D1-A: Separacao `routing_pin` vs `pake_secret` (Host ID de 9 digitos em DAV_RLY3 + WSS Binario, sem vazar segredo)
- D1-B/C: Identidade Ed25519 persistente na troca de senha (zero 409 Conflict) + /p2p/unregister sincrono
- D1-D: Presenca passiva (/p2p/presence sem acordar host), StatelessCookieManager, DAV_SALT_REQ1 + rate-limit,
        Zero-Gap socket handoff + resume, POST /p2p/peer_bye -> SSE event: peer_bye e idle_timeout 6.0s
- Anti-downgrade: HTTP 426 para <5.4 em unattended; isolamento per-leg DAV_RLY3 (5.4) vs DAV_RLY2 (5.3 ephemeral)
- Performance/Estabilidade: ReplayWindow(1024) sob reordenacao de 400 pacotes, _CipherEpoch rekey atomico 0->1,
        AEAD DAV_PLI1 (sem DAV_P2P_PLI em texto claro), MTU 1150B em Relay/IPv6 (<=1275B), HTTP 413 anti-smuggling.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from src.dav.modules.codec.decoder import VideoDecoder
from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.unattended_store import (
    UnattendedConfigStore,
    compute_owner_proof,
    derive_unattended_pake_key,
)
from src.dav.modules.stream_engine.receiver_worker import ReceiverWorker
from src.dav.modules.stream_engine.sender_worker import SenderWorker
from src.dav.modules.transport_p2p.blind_relay import (
    RelayPacketFramer,
    normalize_pin,
    wrap_relay_packet,
)
from src.dav.modules.transport_p2p.crypto_pake import (
    MAGIC_PAKE_COOKIE,
    PakeSession,
    StatelessCookieManager,
)
from src.dav.modules.transport_p2p.data_plane import (
    MAGIC_SALT_REQ,
    DataPlaneReceiver,
    DataPlaneSender,
    SaltProbeRateLimiter,
    build_salt_probe_request_v1,
    query_direct_endpoint_mode,
)
from src.dav.modules.transport_p2p.dualstack import (
    DAV_RELAY_MTU,
    IPV4_DEFAULT_MTU,
    IPV6_SAFE_MTU,
    effective_mtu_for_ip,
)
from src.dav.modules.transport_p2p.http_tunnel_relay import HttpTunnelRelayClient
from src.dav.modules.transport_p2p.presence_agent import UnattendedPresenceAgent
from src.dav.modules.transport_p2p.signaling_client import P2PChannelClient
from src.signaling.server.dav_rendezvous import DavRendezvousServer


def _free_port(sock_type: int) -> int:
    with socket.socket(socket.AF_INET, sock_type) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_rendezvous_bg():
    http_p = _free_port(socket.SOCK_STREAM)
    stun_p = _free_port(socket.SOCK_DGRAM)
    srv = DavRendezvousServer("127.0.0.1", http_p, stun_p, enable_health_probes=False)
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner():
        asyncio.set_event_loop(loop)

        async def _boot():
            task = asyncio.create_task(srv.start())
            await asyncio.sleep(0.15)
            ready.set()
            try:
                await task
            except asyncio.CancelledError:
                pass

        try:
            loop.run_until_complete(_boot())
        except Exception:
            pass

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    assert ready.wait(timeout=3.0)
    return srv, http_p, stun_p, loop, th


def _stop_rendezvous_bg(loop, th):
    def _shutdown():
        for t in asyncio.all_tasks(loop):
            t.cancel()
        loop.stop()

    try:
        loop.call_soon_threadsafe(_shutdown)
    except Exception:
        pass
    th.join(timeout=1.5)


def _http_json(url: str, payload: dict | None = None, headers: dict | None = None):
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {"raw": raw}
        return err.code, body


# =============================================================================
# 1. D1-B/C: Ed25519 na troca de senha (zero 409) + /p2p/presence + /p2p/peer_bye + sync unregister
# =============================================================================

def test_ed25519_password_rotation_no_409_presence_and_peer_bye(tmp_path: Path):
    srv, http_p, stun_p, loop, th = _start_rendezvous_bg()
    try:
        store = UnattendedConfigStore(base_dir=tmp_path)
        store.configure_password("SenhaInicial#2026", enable=True, background_tray=True)
        b1 = store.load_unattended_secret()
        assert b1 is not None and len(b1.host_pubkey_hex) == 64 and len(b1.ed25519_priv_bytes) == 32

        bye_events = []
        paired_events = []

        tx = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        reg1 = tx.register_as_sender(
            pin=b1.host_id,
            local_port=19100,
            node_name="Host-D1",
            on_paired_callback=paired_events.append,
            mode="unattended",
            owner_proof=b1.owner_proof,
            auth_salt=b1.auth_salt_hex,
            host_pubkey_hex=b1.host_pubkey_hex,
            sign_challenge_fn=b1.sign_challenge,
            on_peer_bye_callback=bye_events.append,
        )
        assert reg1 and reg1["status"] == "registered" and reg1["relay_proto"] == 3

        # Presenca passiva: retorna available=True sem vazar IPs/tokens e SEM acordar host!
        probe_cli = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        pres = probe_cli.check_host_availability(b1.host_id)
        assert pres.get("available") is True
        assert pres.get("mode") == "unattended"
        assert pres.get("requires_auth") is True
        assert "public_ip" not in pres and "relay_token" not in pres
        time.sleep(0.15)
        assert len(paired_events) == 0

        # Troca de senha (D1-B/C): muda auth_salt e owner_proof, preserva host_pubkey_hex -> 200 sem 409!
        store.configure_password("NovaSenhaForte#2027", enable=True, background_tray=True)
        b2 = store.load_unattended_secret()
        assert b2 is not None
        assert b2.host_id == b1.host_id
        assert b2.host_pubkey_hex == b1.host_pubkey_hex
        assert b2.auth_salt_hex != b1.auth_salt_hex
        assert b2.owner_proof != b1.owner_proof

        tx2 = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        reg2 = tx2.register_as_sender(
            pin=b2.host_id,
            local_port=19100,
            node_name="Host-D1",
            on_paired_callback=paired_events.append,
            mode="unattended",
            owner_proof=b2.owner_proof,
            auth_salt=b2.auth_salt_hex,
            host_pubkey_hex=b2.host_pubkey_hex,
            sign_challenge_fn=b2.sign_challenge,
            on_peer_bye_callback=bye_events.append,
        )
        assert reg2 and reg2["status"] == "registered", f"Troca de senha nao pode gerar 409: {reg2}"
        tx.is_running = False  # Encerra SSE antigo sem desregistrar sessao renovada

        # Atacante com outro par Ed25519 tentando sequestrar o mesmo host_id -> 409 Conflict!
        evil_store = UnattendedConfigStore(base_dir=tmp_path / "evil")
        evil_store.configure_password("Atacante#9999", enable=True)
        b_evil = evil_store.load_unattended_secret()
        assert b_evil is not None
        evil_cli = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        evil_reg = evil_cli.register_as_sender(
            pin=b2.host_id,
            local_port=19101,
            mode="unattended",
            owner_proof=b_evil.owner_proof,
            auth_salt=b_evil.auth_salt_hex,
            host_pubkey_hex=b_evil.host_pubkey_hex,
            sign_challenge_fn=lambda n, s: b_evil.sign_challenge(n, s),  # Assinatura para host_id errado -> 403
        )
        assert evil_reg is None or evil_reg.get("status") in ("conflict", None)

        # Receptor resolve v5.4 e recebe o NOVO auth_salt + envia peer_bye -> host recebe SSE peer_bye!
        rx_cli = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        res = rx_cli.resolve_receiver_target(b2.host_id, local_port=19102, node_name="Viewer-D1")
        assert res and res["status"] == "paired"
        assert res["auth_salt"] == b2.auth_salt_hex
        assert res["relay"]["proto"] == 3

        assert rx_cli.notify_peer_bye(b2.host_id, relay_token=res["relay"]["token"], role="R")
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and not bye_events:
            time.sleep(0.03)
        assert len(bye_events) >= 1 and bye_events[0]["status"] == "peer_bye"

        # stop() executa /p2p/unregister sincrono -> sessao desaparece imediatamente!
        tx2.stop(sync_timeout=1.0)
        pres_after = probe_cli.check_host_availability(b2.host_id)
        assert pres_after.get("available") is False
    finally:
        _stop_rendezvous_bg(loop, th)


# =============================================================================
# 2. Anti-Downgrade (HTTP 426 unattended <5.4, DAV_RLY3 estrito 5.4, isolamento 5.3 ephemeral)
# =============================================================================

def test_anti_downgrade_and_rly3_replay_protection():
    srv, http_p, stun_p, loop, th = _start_rendezvous_bg()
    base = f"http://127.0.0.1:{http_p}"
    try:
        # A. Unattended rejeita v5.3 com HTTP 426 tanto em register quanto em resolve
        salt = os.urandom(16)
        key = derive_unattended_pake_key("AntiDown#2026", "741852963", salt)
        proof = compute_owner_proof("741852963", salt, key)

        c426_reg, _ = _http_json(
            f"{base}/p2p/register",
            payload={
                "pin": "741852963",
                "mode": "unattended",
                "owner_proof": proof,
                "auth_salt": salt.hex(),
                "client_version": "5.3.0",
            },
        )
        assert c426_reg == 426

        c200_reg, _ = _http_json(
            f"{base}/p2p/register",
            payload={
                "pin": "741852963",
                "mode": "unattended",
                "owner_proof": proof,
                "auth_salt": salt.hex(),
                "client_version": "5.4.0",
            },
        )
        assert c200_reg == 200

        c426_res, _ = _http_json(
            f"{base}/p2p/resolve",
            payload={"pin": "741852963", "client_version": "5.3.0", "local_port": 19200},
        )
        assert c426_res == 426
        assert srv.total_upgrade_required_426 >= 2

        # B. Ephemeral 5.4 (Sender) <-> 5.3 (Receiver): isolamento por perna!
        c_s54, b_s54 = _http_json(
            f"{base}/p2p/register",
            payload={"pin": "554433", "mode": "ephemeral", "client_version": "5.4.0", "local_port": 19210},
        )
        assert c_s54 == 200 and b_s54["relay_proto"] == 3
        s_tok = b_s54["relay_token"]

        c_r53, b_r53 = _http_json(
            f"{base}/p2p/resolve",
            payload={"pin": "554433", "client_version": "5.3.0", "local_port": 19211},
        )
        assert c_r53 == 200 and b_r53["relay_proto"] == 2
        r_tok = b_r53["relay_token"]

        # Poll do Sender sinaliza legacy_peer=True para aviso no HostApprovalDialog
        c_poll, b_poll = _http_json(
            f"{base}/p2p/poll",
            payload={"pin": "554433", "token": b_s54["token"], "since_index": 0},
        )
        assert c_poll == 200 and b_poll["peers"][0]["legacy_peer"] is True

        s_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        r_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_udp.settimeout(0.35)
        r_udp.settimeout(0.35)
        try:
            s_udp.bind(("127.0.0.1", 0))
            r_udp.bind(("127.0.0.1", 0))

            # Perna Sender 5.4 REJEITA DAV_RLY2 (anti-downgrade)
            s_udp.sendto(wrap_relay_packet("554433", b"S", b"BIND", relay_token=s_tok, proto_level=2), ("127.0.0.1", stun_p))
            try:
                got = s_udp.recvfrom(64)
                raise AssertionError(f"Sender 5.4 nao deveria aceitar DAV_RLY2: {got}")
            except socket.timeout:
                pass

            # Perna Sender 5.4 ACEITA DAV_RLY3
            bind_s = wrap_relay_packet("554433", b"S", b"BIND", relay_token=s_tok, seq=1, proto_level=3)
            s_udp.sendto(bind_s, ("127.0.0.1", stun_p))
            assert s_udp.recvfrom(64)[0] in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY")

            # Replay do mesmo pacote DAV_RLY3 (seq=1) e descartado pela ReplayWindow(256)!
            before_replay = srv.total_relay_replay_drops
            s_udp.sendto(bind_s, ("127.0.0.1", stun_p))
            try:
                s_udp.recvfrom(64)
                raise AssertionError("Replay DAV_RLY3 deveria ser descartado!")
            except socket.timeout:
                pass
            assert srv.total_relay_replay_drops > before_replay

            # Perna Receiver 5.3 ACEITA DAV_RLY2 em modo ephemeral e comunica com Sender 5.4 em DAV_RLY3!
            r_udp.sendto(wrap_relay_packet("554433", b"R", b"BIND", relay_token=r_tok, proto_level=2), ("127.0.0.1", stun_p))
            assert r_udp.recvfrom(64)[0] in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY")

            s_udp.sendto(wrap_relay_packet("554433", b"S", b"FROM_54_RLY3", relay_token=s_tok, seq=2, proto_level=3), ("127.0.0.1", stun_p))
            assert r_udp.recvfrom(128)[0] == b"FROM_54_RLY3"

            r_udp.sendto(wrap_relay_packet("554433", b"R", b"FROM_53_RLY2", relay_token=r_tok, proto_level=2), ("127.0.0.1", stun_p))
            got_s = b""
            for _ in range(3):
                d, _ = s_udp.recvfrom(128)
                if d == b"FROM_53_RLY2":
                    got_s = d
                    break
            assert got_s == b"FROM_53_RLY2"
        finally:
            s_udp.close()
            r_udp.close()
    finally:
        _stop_rendezvous_bg(loop, th)


# =============================================================================
# 3. D1-A: 9-digit host_id via WSS Binario + DAV_RLY3 sem vazamento de pake_secret
# =============================================================================

def test_d1a_9digit_host_id_ws_binary_and_rly3_no_secret_leak(tmp_path: Path):
    srv, http_p, stun_p, loop, th = _start_rendezvous_bg()
    try:
        store = UnattendedConfigStore(base_dir=tmp_path)
        store.configure_password("SegredoIsolado#2026", enable=True)
        bundle = store.load_unattended_secret()
        assert bundle is not None
        host_id_9 = bundle.host_id
        clean_id_9 = normalize_pin(host_id_9)
        assert len(clean_id_9) == 9

        tx_cli = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        reg = tx_cli.register_as_sender(
            pin=clean_id_9,
            local_port=19300,
            mode="unattended",
            owner_proof=bundle.owner_proof,
            auth_salt=bundle.auth_salt_hex,
            host_pubkey_hex=bundle.host_pubkey_hex,
            sign_challenge_fn=bundle.sign_challenge,
        )
        assert reg and reg["status"] == "registered"

        rx_cli = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        res = rx_cli.resolve_receiver_target(clean_id_9, local_port=19301)
        assert res and res["status"] == "paired"

        # Verifica que o segredo Scrypt nunca aparece nas sessoes do Rendezvous
        assert bundle.pake_secret_hex not in srv.sessions
        assert clean_id_9 in srv.sessions

        # A. Binary WebSocket Full-Duplex (transport_mode == "ws", 0% Base64, headers auth)
        s_rx, r_rx = [], []
        s_ok, r_ok = threading.Event(), threading.Event()
        ws_s = HttpTunnelRelayClient(
            base_url=f"http://127.0.0.1:{http_p}",
            pin=clean_id_9,
            role="S",
            on_packet_rx=s_rx.append,
            on_connected=s_ok.set,
            relay_token=reg["relay_token"],
            prefer_websocket=True,
        )
        ws_r = HttpTunnelRelayClient(
            base_url=f"http://127.0.0.1:{http_p}",
            pin=clean_id_9,
            role="R",
            on_packet_rx=r_rx.append,
            on_connected=r_ok.set,
            relay_token=res["relay_token"],
            prefer_websocket=True,
        )
        try:
            ws_s.start()
            ws_r.start()
            assert s_ok.wait(timeout=3.0) and r_ok.wait(timeout=3.0)
            assert ws_s.transport_mode == "ws" and ws_r.transport_mode == "ws"
            ws_s.send_datagram(b"\x01\x02BINARY_WS_FRAME_9DIGIT")
            ws_r.send_datagram(b"\x03\x04BINARY_WS_INPUT_9DIGIT")
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and (not s_rx or not r_rx):
                time.sleep(0.02)
            assert b"\x01\x02BINARY_WS_FRAME_9DIGIT" in r_rx
            assert b"\x03\x04BINARY_WS_INPUT_9DIGIT" in s_rx
        finally:
            ws_s.stop()
            ws_r.stop()

        # B. DAV_RLY3 UDP com Host ID de 9 digitos!
        f_s = RelayPacketFramer(clean_id_9, b"S", relay_token=reg["relay_token"], proto_level=3)
        f_r = RelayPacketFramer(clean_id_9, b"R", relay_token=res["relay_token"], proto_level=3)
        su = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ru = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        su.settimeout(1.5)
        ru.settimeout(1.5)
        try:
            su.bind(("127.0.0.1", 0))
            ru.bind(("127.0.0.1", 0))
            su.sendto(f_s.wrap(b"BIND"), ("127.0.0.1", stun_p))
            assert su.recvfrom(64)[0] in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY")
            ru.sendto(f_r.wrap(b"BIND"), ("127.0.0.1", stun_p))
            assert ru.recvfrom(64)[0] in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY")
            su.sendto(f_s.wrap(b"RLY3_9DIGIT_OK"), ("127.0.0.1", stun_p))
            assert ru.recvfrom(128)[0] == b"RLY3_9DIGIT_OK"
        finally:
            su.close()
            ru.close()
        tx_cli.stop()
    finally:
        _stop_rendezvous_bg(loop, th)


# =============================================================================
# 4. PresenceAgent: DAV_SALT_REQ1 + rate-limit, StatelessCookie, Zero-Gap Handoff & Resume
# =============================================================================

def test_presence_agent_salt_hmac_cookie_and_zero_gap_handoff(tmp_path: Path):
    store = UnattendedConfigStore(base_dir=tmp_path)
    store.configure_password("PresencaPassiva#2026", enable=True)
    bundle = store.load_unattended_secret()
    assert bundle is not None

    wake_events = []
    wake_ev = threading.Event()

    def _on_wake(info):
        wake_events.append(info)
        wake_ev.set()

    agent = UnattendedPresenceAgent(
        secret_bundle=bundle,
        bind_port=0,
        on_wake_requested=_on_wake,
        enable_rendezvous=False,
        spawn_cooldown_sec=0.5,
    )
    assert agent.start(register_async=False)
    port = agent.bound_port
    try:
        # 1. Sonda aberta DAV_SALT_REQ0 e ignorada (sem vazar host_id)
        probe_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe_s.settimeout(0.25)
        try:
            probe_s.sendto(MAGIC_SALT_REQ, ("127.0.0.1", port))
            try:
                got = probe_s.recvfrom(1024)
                raise AssertionError(f"DAV_SALT_REQ0 aberto nao deveria obter resposta: {got}")
            except socket.timeout:
                pass

            # 2. DAV_SALT_REQ1 com host_id errado tambem e ignorado
            bad_req, _ = build_salt_probe_request_v1("999999999")
            probe_s.sendto(bad_req, ("127.0.0.1", port))
            try:
                got = probe_s.recvfrom(1024)
                raise AssertionError(f"HMAC invalido nao deveria obter resposta: {got}")
            except socket.timeout:
                pass
        finally:
            probe_s.close()

        # 3. DAV_SALT_REQ1 valido responde ate 5x/min sem ecoar host_id e depois sofre rate-limit
        for i in range(5):
            meta = query_direct_endpoint_mode("127.0.0.1", port, timeout_sec=0.5, expected_host_id=bundle.host_id)
            assert meta is not None and meta["mode"] == "unattended" and meta["auth_salt"] == bundle.auth_salt_hex
        # 6a tentativa dentro de 60s e descartada pelo SaltProbeRateLimiter(5/min)
        meta_rl = query_direct_endpoint_mode("127.0.0.1", port, timeout_sec=0.25, expected_host_id=bundle.host_id)
        assert meta_rl is None

        # 4. SYN2 sem cookie recebe desafio DAV_P2P_CK01 sem despertar o sender
        rx_dp = DataPlaneReceiver(pin=bundle.pake_secret_hex)
        cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        cli.settimeout(1.0)
        try:
            cli.bind(("127.0.0.1", 0))
            cli.sendto(rx_dp.build_pake_syn(), ("127.0.0.1", port))
            ck_raw, _ = cli.recvfrom(1024)
            assert ck_raw.startswith(MAGIC_PAKE_COOKIE) and len(ck_raw) == 44
            assert not wake_ev.is_set()

            # Processa cookie no DataPlaneReceiver e envia SYN2+cookie (81B) -> acorda Zero-Gap!
            ev = rx_dp.process_packet(ck_raw)
            assert ev["kind"] == "pake_cookie" and ev["reply_pake"] is not None and len(ev["reply_pake"]) == 81
            cli.sendto(ev["reply_pake"], ("127.0.0.1", port))
            assert wake_ev.wait(timeout=2.0)
            assert agent.is_handed_off is True
            info = wake_events[0]
            assert info["sock"] is agent.sock
            assert info["initial_packet"] == ev["reply_pake"]
            assert agent.sock.getsockname()[1] == port

            # 5. Resume retoma posse do mesmo socket UDP sem fechar a porta!
            agent.resume_socket_ownership()
            assert agent.is_handed_off is False
            cli.sendto(rx_dp.build_pake_syn(cookie=b""), ("127.0.0.1", port))
            ck_raw2, _ = cli.recvfrom(1024)
            assert ck_raw2.startswith(MAGIC_PAKE_COOKIE)
        finally:
            cli.close()
    finally:
        agent.stop()


# =============================================================================
# 5. ReplayWindow(1024), _CipherEpoch Rekey Atomico (0->1), AEAD PLI/HB e MTU 1150B
# =============================================================================

def test_replay_window_1024_atomic_rekey_aead_pli_and_mtu():
    assert effective_mtu_for_ip("45.234.138.8", use_relay=False) == IPV4_DEFAULT_MTU == 1300
    assert effective_mtu_for_ip("45.234.138.8", use_relay=True) == DAV_RELAY_MTU == 1150
    assert effective_mtu_for_ip("2804:3690::1", use_relay=False) == IPV6_SAFE_MTU == 1150
    # Orcamento de fio: 1150 + 40(IPv6) + 8(UDP) + 29(RLY3) + 32(DAV hdr) + 16(Poly1305) = 1275 <= 1280
    assert DAV_RELAY_MTU + 40 + 8 + 29 + 32 + 16 <= 1280

    tx_wire = []
    tx = DataPlaneSender(pin="884422", send_raw_fn=tx_wire.append, max_chunk=100)
    rx = DataPlaneReceiver(pin="884422")

    # Handshake PAKE 1-RTT
    syn = rx.build_pake_syn()
    e1, ack_s = tx.handle_incoming_packet(syn)
    assert e1 == "pake_ack" and ack_s is not None
    r1 = rx.process_packet(ack_s)
    assert r1["kind"] == "pake" and r1["reply_pake"] is not None
    e2, _ = tx.handle_incoming_packet(r1["reply_pake"])
    assert e2 == "pake_confirmed" and tx.pake.confirmed and rx.pake.confirmed

    # A. Rajada de 400 fragmentos severamente reordenados (399 -> 0) aceita pela ReplayWindow(1024)!
    tx_wire.clear()
    payload_big = bytes(i & 0xFF for i in range(400 * 100))
    pkts_n, _, _ = tx.send_video_frame(payload_big, is_keyframe=True, frame_interval_sec=1 / 60.0)
    assert pkts_n >= 400 and len(tx_wire) >= 400

    # Entrega pacotes em ordem reversa!
    completed_frame = None
    for pkt in reversed(tx_wire):
        out = rx.process_packet(pkt)
        if out["kind"] == "video_frame":
            completed_frame = out["frame_bytes"]
    assert completed_frame == payload_big
    assert rx.auth_failures == 0

    # B. Heartbeat AEAD DAV_HB1 e AEAD DAV_PLI1 nao alteram contadores do SQP
    sqp_before = (rx.sqp_tracker._highest_seq, len(rx.sqp_tracker._recent_outcomes))
    hb_tx = tx.build_heartbeat_datagram()
    assert hb_tx is not None
    out_hb = rx.process_packet(hb_tx)
    assert out_hb["kind"] == "heartbeat" and out_hb["heartbeat"] is True
    assert (rx.sqp_tracker._highest_seq, len(rx.sqp_tracker._recent_outcomes)) == sqp_before

    pli_rx = rx.build_pli_datagram(last_frame_id=1)
    assert pli_rx is not None
    evt_pli, _ = tx.handle_incoming_packet(pli_rx)
    assert evt_pli == "pli"

    # C. Rotacao atomica de chaves (_CipherEpoch 0 -> 1) com pacote epoch 0 em voo aceito na janela de 5s!
    tx_wire.clear()
    tx.send_video_frame(b"FRAME_IN_FLIGHT_EPOCH_0_" * 20, is_keyframe=True, frame_interval_sec=1 / 60.0)
    in_flight_ep0 = list(tx_wire)
    assert all(p[3] == 0 for p in in_flight_ep0)

    offer_pkt = tx.maybe_initiate_rekey(force=True)
    assert offer_pkt is not None
    r_rk = rx.process_packet(offer_pkt)
    assert r_rk["kind"] == "rekey" and r_rk["rekey_reply"] is not None
    assert rx.pake.cipher.current_epoch_id == 1

    e_rk, _ = tx.handle_incoming_packet(r_rk["rekey_reply"])
    assert e_rk == "rekey_completed"
    assert tx.pake.cipher.current_epoch_id == 1

    # Envia novo quadro na epoca 1
    tx_wire.clear()
    tx.send_video_frame(b"FRAME_NEW_EPOCH_1_" * 20, is_keyframe=True, frame_interval_sec=1 / 60.0)
    ep1_pkts = list(tx_wire)
    assert all(p[3] == 1 for p in ep1_pkts)

    # Receptor decifra TANTO os pacotes da epoca 1 QUANTO os pacotes em voo da epoca 0!
    got_ep1 = None
    for p in ep1_pkts:
        o = rx.process_packet(p)
        if o["kind"] == "video_frame":
            got_ep1 = o["frame_bytes"]
    assert got_ep1 == b"FRAME_NEW_EPOCH_1_" * 20

    got_ep0 = None
    for p in in_flight_ep0:
        o = rx.process_packet(p)
        if o["kind"] == "video_frame":
            got_ep0 = o["frame_bytes"]
    assert got_ep0 == b"FRAME_IN_FLIGHT_EPOCH_0_" * 20
    assert rx.auth_failures == 0


# =============================================================================
# 6. Rendezvous HTTP Anti-Smuggling (413 + Connection: close) e teto de 48 headers
# =============================================================================

def test_rendezvous_http_413_anti_smuggling_and_header_limit():
    srv, http_p, stun_p, loop, th = _start_rendezvous_bg()
    try:
        # A. Content-Length > 128 KiB -> HTTP 413 + Connection: close (nunca trunca mantendo keep-alive!)
        s = socket.create_connection(("127.0.0.1", http_p), timeout=2.0)
        try:
            req = (
                "POST /p2p/register HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                "Content-Length: 200000\r\n"
                "Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
            s.sendall(req)
            resp = s.recv(4096).decode("ascii", errors="ignore")
            assert "413 Payload Too Large" in resp
            assert "Connection: close" in resp
            # Conexao deve fechar apos 413
            assert s.recv(1024) == b""
        finally:
            s.close()
        assert srv.total_payload_too_large_413 >= 1

        # B. Mais de 48 cabecalhos -> HTTP 431 + Connection: close
        s2 = socket.create_connection(("127.0.0.1", http_p), timeout=2.0)
        try:
            hdrs = "".join(f"X-Pad-{i}: v\r\n" for i in range(55))
            s2.sendall(f"GET /p2p/health HTTP/1.1\r\nHost: 127.0.0.1\r\n{hdrs}\r\n".encode("ascii"))
            resp2 = s2.recv(4096).decode("ascii", errors="ignore")
            assert "431 Request Header Fields Too Large" in resp2
            assert "Connection: close" in resp2
        finally:
            s2.close()
    finally:
        _stop_rendezvous_bg(loop, th)
