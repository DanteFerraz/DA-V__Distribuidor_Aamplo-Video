# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de Validacao Multi-Peer, Controle Padrao v5.4+ e Hotkeys Singulares — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Cobre integralmente os 10 vetores de auditoria de conexao, performance e seguranca:
1. Relay v3.7.0 unicast por slot_id (UDP DAV_RLY3 com ReplayWindow isolada + WSS sem O(N^2))
2. PendingPeerHandshake retry/fallback/TTL, peer_bye por slot_id e promocao limpa (rota + MTU)
3. Broadcast Shard & FEC Once + pacing intercalado (8 peers) + MultiPeerBitrateCoordinator
4. HotkeyInputGuard bloqueando auto-disparo remoto de hotkeys do Host e Panic Switch
5. Anti-DoS StatelessCookie em SYN2 nao-autenticado + PakeRateLimiter em _extra_peers
6. ActiveInputLease anti Modifier Key Splice + StuckKeyWatchdog isolado por peer + release cirurgico
7. Politica padrao v5.4+ (teclado+mouse=True, demais=False) e fail-closed para legados v5.3
8. Persistencia/validacao anti-conflito de HotkeyConfigStore
9. Canal IPC autenticado (--ctl) com QLocalServer UserAccessOption + HMAC + cooldown pos-Panic
10. UI headless: SettingsSheet, PeerRosterWidget, HostApprovalDialog, HostSessionBanner, VideoCanvasWidget
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import threading
import time
import urllib.request

import pytest

from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.hotkey_config import (
    DEFAULT_HOST_TOGGLE_KEYBOARD,
    DEFAULT_HOST_TOGGLE_MOUSE,
    HotkeyConfig,
    HotkeyConfigStore,
    parse_hotkey_string,
    validate_hotkey_candidate,
)
from src.dav.modules.remote_desktop.injector_base import (
    ActiveInputLease,
    BaseInputInjector,
    StuckKeyWatchdog,
)
from src.dav.modules.remote_desktop.protocol import EvType, InputEventPacket, KeyMod, MouseBtn
from src.dav.modules.remote_desktop.security_gate import (
    SecurityGate,
    WorkspacePermissions,
    default_session_permissions,
)
from src.dav.modules.stream_engine.multipeer_state import (
    PendingPeerHandshake,
    broadcast_video_frame_interleaved,
)
from src.dav.modules.stream_engine.sender_worker import SenderWorker
from src.dav.modules.transport_p2p.blind_relay import (
    RelayPacketFramer,
    unpack_ws_slot_frame,
)
from src.dav.modules.transport_p2p.crypto_pake import (
    PacketCipher,
    PakeSession,
    StatelessCookieManager,
)
from src.dav.modules.transport_p2p.data_plane import DataPlaneSender
from src.dav.modules.transport_p2p.fec_engine import FecEncoder
from src.dav.modules.transport_p2p.http_tunnel_relay import HttpTunnelRelayClient
from src.dav.modules.transport_p2p.sqp_controller import MultiPeerBitrateCoordinator
from src.signaling.server.dav_rendezvous import DavRendezvousServer


def _http_json(url: str, payload: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _make_confirmed_dp(pin: str, send_fn, max_chunk: int = 1300) -> DataPlaneSender:
    dp = DataPlaneSender(pin=pin, send_raw_fn=send_fn, max_chunk=max_chunk)
    dp.pake.confirmed = True
    dp.pake.peer_nonce = os.urandom(16)
    dp.pake.cipher = PacketCipher(os.urandom(32), os.urandom(32), os.urandom(12), os.urandom(12))
    return dp


# =============================================================================
# 1. Relay v3.7.0 Unicast por slot_id (UDP ReplayWindow isolada + WSS sem O(N^2))
# =============================================================================

def test_relay_v370_unicast_slots_udp_isolated_replay_and_ws_no_amplification():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as st:
        st.bind(("127.0.0.1", 0))
        http_p = st.getsockname()[1]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as su:
        su.bind(("127.0.0.1", 0))
        stun_p = su.getsockname()[1]

    stop_srv = threading.Event()
    srv = DavRendezvousServer(host="127.0.0.1", http_port=http_p, stun_port=stun_p, strict_relay_auth=True)

    def _run_srv():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _main():
            t = asyncio.create_task(srv.start())
            while not stop_srv.is_set():
                await asyncio.sleep(0.03)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        try:
            loop.run_until_complete(_main())
        finally:
            loop.close()

    th = threading.Thread(target=_run_srv, daemon=True)
    th.start()

    base = f"http://127.0.0.1:{http_p}"
    for _ in range(40):
        try:
            code, health = _http_json(f"{base}/p2p/health")
            if code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        stop_srv.set()
        pytest.fail("Rendezvous server did not start in time")

    try:
        assert health["version"].startswith("3.7.")
        assert health["relay_unicast_slots"] is True

        # Registra Sender
        code_s, reg_s = _http_json(
            f"{base}/p2p/register",
            {
                "pin": "777-888",
                "local_ip": "127.0.0.1",
                "local_port": 19100,
                "public_port": 19100,
                "node_name": "Host-Multi",
            },
        )
        assert code_s == 200
        sender_tok = reg_s["relay"]["token"]

        # Resolve 2 Receivers no mesmo PIN -> slots distintos e tokens distintos
        _, res_r1 = _http_json(
            f"{base}/p2p/resolve",
            {"pin": "777-888", "local_ip": "127.0.0.1", "local_port": 19101, "node_name": "Peer-1"},
        )
        _, res_r2 = _http_json(
            f"{base}/p2p/resolve",
            {"pin": "777-888", "local_ip": "127.0.0.1", "local_port": 19102, "node_name": "Peer-2"},
        )
        assert res_r1["relay_slot"] == 1
        assert res_r2["relay_slot"] == 2
        tok_r1 = res_r1["relay"]["token"]
        tok_r2 = res_r2["relay"]["token"]
        assert tok_r1 != tok_r2

        # --- Teste UDP DAV_RLY3 com ReplayWindow isolada por slot ---
        s_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        r1_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        r2_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for sk in (s_sock, r1_sock, r2_sock):
            sk.bind(("127.0.0.1", 0))
            sk.settimeout(0.8)

        try:
            f_s = RelayPacketFramer("777-888", b"S", relay_token=sender_tok, proto_level=3)
            f_r1 = RelayPacketFramer("777-888", b"R", relay_token=tok_r1, proto_level=3, slot_id=1)
            f_r2 = RelayPacketFramer("777-888", b"R", relay_token=tok_r2, proto_level=3, slot_id=2)

            # Sender registra seu endpoint UDP no relay com slot_id=1 (ativa multiplexacao de slots)
            s_sock.sendto(f_s.wrap(b"BIND", target_slot_id=1), ("127.0.0.1", stun_p))
            assert s_sock.recvfrom(64)[0] == b"DAV_RLY_ACK"

            # Peer 1 envia 305 pacotes (ultrapassa ReplayWindow(256))
            r1_received_by_s = 0
            for i in range(305):
                r1_sock.sendto(f_r1.wrap(f"P1_{i}".encode()), ("127.0.0.1", stun_p))
            s_sock.settimeout(0.25)
            while True:
                try:
                    raw, _ = s_sock.recvfrom(4096)
                    sid, unw = unpack_ws_slot_frame(raw)
                    if sid == 1 and unw.startswith(b"P1_"):
                        r1_received_by_s += 1
                except socket.timeout:
                    break
            assert r1_received_by_s >= 280

            # Peer 2 inicia com seq=1 -> NAO pode ser descartado pela ReplayWindow(256) do Peer 1
            r2_sock.sendto(f_r2.wrap(b"P2_FIRST_PKT"), ("127.0.0.1", stun_p))
            s_sock.settimeout(0.8)
            raw_p2, _ = s_sock.recvfrom(4096)
            sid_p2, unw_p2 = unpack_ws_slot_frame(raw_p2)
            assert sid_p2 == 2
            assert unw_p2 == b"P2_FIRST_PKT"

            # Sender envia unicast SOMENTE para slot 2 -> Peer 2 recebe, Peer 1 NAO recebe
            s_sock.sendto(f_s.wrap(b"UNICAST_TO_SLOT_2", target_slot_id=2), ("127.0.0.1", stun_p))
            raw_r2, _ = r2_sock.recvfrom(4096)
            assert raw_r2 == b"UNICAST_TO_SLOT_2"

            r1_sock.settimeout(0.15)
            with pytest.raises(socket.timeout):
                r1_sock.recvfrom(4096)
        finally:
            for sk in (s_sock, r1_sock, r2_sock):
                sk.close()

        # --- Teste WebSocket multiplexado unicast via HttpTunnelRelayClient real (zero O(N^2)) ---
        rx_s: list[bytes] = []
        rx_r1: list[bytes] = []
        rx_r2: list[bytes] = []
        ws_s = HttpTunnelRelayClient(
            base_url=base,
            pin="777888",
            role="S",
            relay_token=sender_tok,
            on_packet_rx=rx_s.append,
            multiplex_slots=True,
        )
        ws_r1 = HttpTunnelRelayClient(
            base_url=base,
            pin="777888",
            role="R",
            relay_token=tok_r1,
            on_packet_rx=rx_r1.append,
            slot_id=1,
        )
        ws_r2 = HttpTunnelRelayClient(
            base_url=base,
            pin="777888",
            role="R",
            relay_token=tok_r2,
            on_packet_rx=rx_r2.append,
            slot_id=2,
        )
        ws_s.start()
        ws_r1.start()
        ws_r2.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if ws_s.is_connected and ws_r1.is_connected and ws_r2.is_connected:
                    break
                time.sleep(0.02)
            assert ws_s.is_connected and ws_s.transport_mode == "ws"
            assert ws_r1.is_connected and ws_r1.transport_mode == "ws"
            assert ws_r2.is_connected and ws_r2.transport_mode == "ws"

            # Sender -> unicast apenas para slot 2
            ws_s.send_datagram(b"WS_ONLY_SLOT_2", target_slot_id=2)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not rx_r2:
                time.sleep(0.02)
            time.sleep(0.10)
            assert rx_r2 == [b"WS_ONLY_SLOT_2"]
            assert rx_r1 == []

            # Peer 1 -> Sender deve chegar envelopado com slot_id=1
            ws_r1.send_datagram(b"WS_FROM_R1")
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not rx_s:
                time.sleep(0.02)
            assert len(rx_s) == 1
            sid_rx, inner_rx = unpack_ws_slot_frame(rx_s[0])
            assert sid_rx == 1
            assert inner_rx == b"WS_FROM_R1"
        finally:
            ws_r2.stop()
            ws_r1.stop()
            ws_s.stop()

        # --- Teste peer_bye granular por slot (desconecta slot 2 mantendo slot 1) ---
        code_bye, res_bye = _http_json(
            f"{base}/p2p/peer_bye",
            {"pin": "777-888", "role": "R"},
            headers={"X-DAV-Pin": "777888", "X-DAV-Role": "R", "X-DAV-Relay-Token": tok_r2},
        )
        assert code_bye == 200
        assert res_bye["relay_slot"] == 2
        session = srv.sessions["777888"]
        assert 1 in session.receiver_slots
        assert 2 not in session.receiver_slots
    finally:
        stop_srv.set()
        th.join(timeout=2.0)


# =============================================================================
# 2. PendingPeerHandshake Retry/Fallback/TTL, peer_bye por slot e Promocao Limpa
# =============================================================================

def test_pending_handshake_retry_fallback_peer_bye_slot_and_clean_promotion():
    class _DummyCap:
        width, height, fps = 320, 240, 30
        def start(self): pass
        def grab_into(self, _b): return False
        def close(self): pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    relay_sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    relay_sink.bind(("127.0.0.1", 0))
    relay_sink.settimeout(0.3)
    enc = VideoEncoder(codec_type="raw", width=320, height=240, fps=30)
    sw = SenderWorker(
        sock=sock,
        capturer=_DummyCap(),
        encoder=enc,
        pin="444-555",
        relay_addr=("127.0.0.1", relay_sink.getsockname()[1]),
        relay_token="tok_sender_test_v370",
        relay_proto=3,
        require_host_approval=False,
    )
    try:
        # 1. PendingPeerHandshake retry (45ms) + UDP Relay fallback (0.85s) + expiracao TTL (8.0s)
        dp_ph = DataPlaneSender(pin="444-555", send_raw_fn=lambda _p: None)
        ph = PendingPeerHandshake(
            candidates=[("127.0.0.1", 59999, "LAN")],
            dp=dp_ph,
            relay_slot_id=4,
            node_name="Peer-Retry",
            created_at=100.0,
        )
        sw._pending_handshakes.append(ph)
        sw._tick_pending_handshakes(100.05)
        assert ph.last_punch_sent == 100.05
        # Em 100.90 (>= 0.85s) deve disparar BIND/SYN2 via UDP Relay com slot 4
        sw._tick_pending_handshakes(100.90)
        assert ph.last_relay_bind == 100.90
        got_relay_pkt, _ = relay_sink.recvfrom(4096)
        assert got_relay_pkt.startswith(b"DAV_RLY3")
        # Em 108.5 (> 8.0s TTL) o handshake pendente expira automaticamente
        sw._tick_pending_handshakes(108.5)
        assert len(sw._pending_handshakes) == 0

        # 2. Simula peer primario confirmado em 127.0.0.1 (slot 1)
        sw.dp.pake.confirmed = True
        sw.dp.pake.peer_nonce = os.urandom(16)
        sw.dp.pake.cipher = PacketCipher(os.urandom(32), os.urandom(32), os.urandom(12), os.urandom(12))
        sw._primary_approved = True
        sw.target_ip = "127.0.0.1"
        sw.target_port = 51001
        sw._target_ep = ("127.0.0.1", 51001)
        sw._primary_route_kind = "direct"
        sw._primary_relay_slot_id = 1

        # Adiciona Peer 2 em 127.0.0.1 (slot 2) e Peer 3 via udp_relay (slot 3, max_chunk=1150)
        n2 = os.urandom(16)
        n3 = os.urandom(16)
        ex2 = sw._create_extra_peer_entry(n2, ("127.0.0.1", 51002), route_kind="udp_relay", relay_slot_id=2)
        ex2["dp"].pake.confirmed = True
        ex2["dp"].pake.cipher = PacketCipher(os.urandom(32), os.urandom(32), os.urandom(12), os.urandom(12))
        sw._extra_peers[n2] = ex2

        ex3 = sw._create_extra_peer_entry(n3, ("127.0.0.1", 51003), route_kind="udp_relay", relay_slot_id=3)
        ex3["dp"].pake.confirmed = True
        ex3["dp"].pake.cipher = PacketCipher(os.urandom(32), os.urandom(32), os.urandom(12), os.urandom(12))
        ex3["dp"].max_chunk = 1150
        sw._extra_peers[n3] = ex3

        # peer_bye para slot 2 no mesmo IP 127.0.0.1 deve derrubar APENAS slot 2
        assert sw.disconnect_peer_by_bye("127.0.0.1", relay_slot_id=2) is True
        assert sw.dp.pake.confirmed is True
        assert sw._primary_relay_slot_id == 1
        assert len(sw._extra_peers) == 1

        # Desconectar primario deve promover ex3 preservando route_kind="udp_relay", slot=3 e max_chunk=1150
        assert sw.disconnect_peer("peer:primary", reason="test_promo") is True
        assert sw.dp.pake.confirmed is True
        assert sw._primary_route_kind == "udp_relay"
        assert sw._primary_relay_slot_id == 3
        assert sw.dp.max_chunk == 1150
        assert len(sw._extra_peers) == 0
    finally:
        sw.gamepad_hub.close()
        enc.close()
        relay_sink.close()
        sock.close()


# =============================================================================
# 3. Broadcast Shard & FEC Once + Intercalacao (8 peers) + BitrateCoordinator
# =============================================================================

def test_broadcast_shard_once_interleaved_8_peers_and_bitrate_coordinator(monkeypatch):
    fec_calls = {"count": 0}
    orig_encode = FecEncoder.encode_shards

    def _counted_encode(self, *args, **kwargs):
        fec_calls["count"] += 1
        return orig_encode(self, *args, **kwargs)

    monkeypatch.setattr(FecEncoder, "encode_shards", _counted_encode)

    sent_log: list[tuple[int, bytes]] = []
    active_dps: list[DataPlaneSender] = []
    for idx in range(8):
        mtu = 1150 if idx == 7 else 1300
        dp = _make_confirmed_dp(
            pin=f"100-{idx:03d}",
            send_fn=lambda pkt, i=idx: sent_log.append((i, pkt)),
            max_chunk=mtu,
        )
        active_dps.append(dp)

    idr_payload = os.urandom(120 * 1024)
    t0 = time.perf_counter()
    total_pkts, total_bytes, max_m = broadcast_video_frame_interleaved(
        active_dps=active_dps,
        compressed_payload=idr_payload,
        is_keyframe=True,
        frame_interval_sec=1.0 / 60.0,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # 8 peers com apenas 2 classes de MTU (1300 e 1150) -> FecEncoder executado somente 2 vezes!
    assert fec_calls["count"] == 2
    assert total_pkts == len(sent_log)
    assert total_bytes > 8 * len(idr_payload)
    assert max_m >= 2
    assert elapsed_ms < 120.0

    # Verifica intercalacao round-robin nos primeiros 16 pacotes (stride=2 -> todos os 8 peers atendidos)
    first_16_peers = {p_idx for p_idx, _ in sent_log[:16]}
    assert len(first_16_peers) == 8

    # Verifica coordenador de bitrate multi-peer (LAN + WAN + Relay)
    coord = MultiPeerBitrateCoordinator(wan_uplink_cap_kbps=16000, relay_cap_kbps=12000, min_kbps=1500)
    # 1 LAN + 2 WAN -> 2 WAN dividem 16000 kbps = 8000 kbps
    b_wan = coord.compute_target_kbps(
        [
            {"estimated_bps": 12_000_000, "is_lan": True, "is_relay": False},
            {"estimated_bps": 12_000_000, "is_lan": False, "is_relay": False},
            {"estimated_bps": 12_000_000, "is_lan": False, "is_relay": False},
        ],
        configured_kbps=12000,
    )
    assert b_wan == 8000

    # 3 peers via Relay -> 12000 / 3 = 4000 kbps
    b_rly = coord.compute_target_kbps(
        [
            {"estimated_bps": 12_000_000, "is_lan": False, "is_relay": True},
            {"estimated_bps": 12_000_000, "is_lan": False, "is_relay": True},
            {"estimated_bps": 12_000_000, "is_lan": False, "is_relay": True},
        ],
        configured_kbps=12000,
    )
    assert b_rly == 4000


# =============================================================================
# 4. HotkeyInputGuard (Gate + Injector bloqueiam auto-disparo de hotkeys/Panic)
# =============================================================================

class _RecordingInjector(BaseInputInjector):
    def __init__(self):
        super().__init__()
        self.injected: list[InputEventPacket] = []

    @property
    def backend_name(self) -> str:
        return "recording"

    def _inject_native(self, pkt: InputEventPacket) -> None:
        self.injected.append(pkt)


def test_hotkey_input_guard_blocks_remote_host_hotkeys_and_panic_switch():
    cfg = HotkeyConfig()  # Ctrl+Alt+F9 e Ctrl+Alt+F10
    protected = cfg.protected_host_hid_combos()

    gate = SecurityGate(initial_perms=default_session_permissions())
    gate.set_protected_host_combos(protected)

    # 1. Bloqueio no SecurityGate: Ctrl+Alt+F9 (HID 0x42) e Panic Ctrl+Alt+Shift+Esc (HID 0x29)
    pkt_f9 = InputEventPacket(
        ev_type=EvType.KEY_DOWN,
        key_or_wheel=0x42,
        modifiers_mask=int(KeyMod.CTRL | KeyMod.ALT),
    )
    pkt_panic = InputEventPacket(
        ev_type=EvType.KEY_DOWN,
        key_or_wheel=0x29,
        modifiers_mask=int(KeyMod.CTRL | KeyMod.ALT | KeyMod.SHIFT),
    )
    pkt_normal = InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0x04, modifiers_mask=0)  # 'A'
    assert gate.allow_input_packet(pkt_f9) is False
    assert gate.allow_input_packet(pkt_panic) is False
    assert gate.allow_input_packet(pkt_normal) is True

    # 2. Defesa em profundidade no BaseInputInjector mesmo se cliente enviar modifiers_mask=0
    # mantendo Left-Ctrl (0xE0) e Left-Alt (0xE2) pressionados separadamente!
    inj = _RecordingInjector()
    inj.set_protected_host_combos(protected)
    inj.inject(InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0xE0), peer_id="peer:evil")
    inj.inject(InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0xE2), peer_id="peer:evil")
    assert (
        inj.inject(
            InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0x42, modifiers_mask=0),
            peer_id="peer:evil",
        )
        is False
    )
    assert all(p.key_or_wheel != 0x42 for p in inj.injected)


# =============================================================================
# 5. Anti-DoS StatelessCookie em SYN2 + PakeRateLimiter em _extra_peers
# =============================================================================

def test_preauth_syn2_cookie_antidos_and_pake_rate_limiter_on_extra_peers():
    class _DummyCap:
        width, height, fps = 320, 240, 30
        def start(self): pass
        def grab_into(self, _b): return False
        def close(self): pass

    s_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_sock.bind(("127.0.0.1", 0))
    s_sock.setblocking(False)
    s_port = s_sock.getsockname()[1]

    c_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c_sock.bind(("127.0.0.1", 0))
    c_sock.settimeout(0.5)

    enc = VideoEncoder(codec_type="raw", width=320, height=240, fps=30)
    lockout_events: list[dict] = []
    sw = SenderWorker(
        sock=s_sock,
        capturer=_DummyCap(),
        encoder=enc,
        pin="654-321",
        on_remote_event=lambda k, p: lockout_events.append(p) if k == "security_lockout" else None,
        require_host_approval=False,
    )
    try:
        # Marca primario como conectado para testar ataque direcionado a _extra_peers
        sw.dp.pake.confirmed = True
        sw.dp.pake.peer_nonce = os.urandom(16)
        sw.dp.pake.cipher = PacketCipher(os.urandom(32), os.urandom(32), os.urandom(12), os.urandom(12))
        sw._primary_approved = True
        sw.target_ip = "10.99.99.99"
        sw.target_port = 52000

        # 1. Flood de 20 SYN2 nao anunciados -> exige cookie e NAO aloca _extra_peers
        for _ in range(20):
            bad_cli = PakeSession("R", "000-000")
            c_sock.sendto(bad_cli.build_syn(), ("127.0.0.1", s_port))
        sw._poll_incoming_control()
        assert len(sw._extra_peers) == 0

        # Verifica que o servidor respondeu com desafio stateless DAV_P2P_CK01
        ck_pkt, _ = c_sock.recvfrom(256)
        assert ck_pkt.startswith(b"DAV_P2P_CK01")
        # Drena desafios restantes
        c_sock.settimeout(0.05)
        while True:
            try:
                c_sock.recvfrom(256)
            except socket.timeout:
                break

        # 2. 6 tentativas com cookie valido + ACK2 de PIN errado -> aciona PakeRateLimiter
        #    com has_active_peers=True (preservando peers ativos sem rotacionar PIN)
        c_sock.settimeout(0.5)
        for _ in range(6):
            bad_cli = PakeSession("R", "000-000")
            c_sock.sendto(bad_cli.build_syn(), ("127.0.0.1", s_port))
            sw._poll_incoming_control()
            try:
                ck_rsp, _ = c_sock.recvfrom(256)
            except socket.timeout:
                break
            parsed_ck = StatelessCookieManager.parse_cookie_challenge(ck_rsp)
            if parsed_ck is None:
                break
            _ck_nonce, cookie = parsed_ck
            c_sock.sendto(bad_cli.build_syn(cookie=cookie), ("127.0.0.1", s_port))
            sw._poll_incoming_control()
            ack_from_srv, _ = c_sock.recvfrom(256)
            assert ack_from_srv.startswith(b"DAV_P2P_ACK2")
            # Processa ACK do servidor (com PIN errado gera conf invalido) e envia ACK2 forjado
            bad_cli._derive_from_peer("S", ack_from_srv[17:33], ack_from_srv[33:65])
            bad_ack = bad_cli.build_ack()
            assert bad_ack is not None
            c_sock.sendto(bad_ack, ("127.0.0.1", s_port))
            sw._poll_incoming_control()
            # Consome a notificacao DAV_P2P_REJ1 emitida pelo Host para o ACK2 invalido
            try:
                rej_rsp, _ = c_sock.recvfrom(256)
                assert rej_rsp.startswith(b"DAV_P2P_REJ1")
            except socket.timeout:
                pass

        assert sw._rate_limiter.is_blocked("127.0.0.1") is True
        assert any(e.get("ip") == "127.0.0.1" and e.get("has_active_peers") is True for e in lockout_events)
    finally:
        sw.gamepad_hub.close()
        enc.close()
        c_sock.close()
        s_sock.close()


# =============================================================================
# 6. ActiveInputLease Anti Modifier-Splice & StuckKeyWatchdog Isolado por Peer
# =============================================================================

def test_active_input_lease_and_per_peer_stuck_key_watchdog():
    lease = ActiveInputLease(lease_sec=0.80)
    ok_a, prev_a = lease.acquire_or_check("peer:A", now_mono=100.0)
    assert ok_a is True and prev_a is None
    # Peer B bloqueado durante o lease ativo de A
    ok_b, prev_b = lease.acquire_or_check("peer:B", now_mono=100.4)
    assert ok_b is False and prev_b is None
    # Apos 0.85 s de inatividade de A, B assume e recebe previous_owner="peer:A"
    ok_b2, prev_b2 = lease.acquire_or_check("peer:B", now_mono=100.85)
    assert ok_b2 is True and prev_b2 == "peer:A"

    # StuckKeyWatchdog isolado por peer + drenagem cirurgica de teclado/mouse/modificadores
    wd = StuckKeyWatchdog()
    wd.record_event(InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0xE1), now_mono=10.0, peer_id="peer:A")
    wd.record_event(InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0x04), now_mono=10.0, peer_id="peer:A")
    wd.record_event(
        InputEventPacket(ev_type=EvType.BTN_DOWN, buttons_mask=int(MouseBtn.LEFT)),
        now_mono=10.0,
        peer_id="peer:A",
    )
    wd.record_event(InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0x05), now_mono=10.0, peer_id="peer:B")

    # Drena apenas modificadores de A (anti Modifier Key Splice)
    mod_rels = wd.drain_release_modifiers("peer:A")
    assert [p.key_or_wheel for p in mod_rels] == [0xE1]

    # Drena apenas teclado de A -> libera 'A', mantem mouse de A e tecla 'B' de B
    kb_rels = wd.drain_release_keyboard("peer:A")
    assert [p.key_or_wheel for p in kb_rels] == [0x04]
    assert wd.pressed_buttons == int(MouseBtn.LEFT)
    assert 0x05 in wd.pressed_keys

    # Drena apenas mouse de A -> libera LMB sem afetar B
    ms_rels = wd.drain_release_mouse("peer:A")
    assert len(ms_rels) == 1 and ms_rels[0].buttons_mask == int(MouseBtn.LEFT)
    assert wd.pressed_buttons == 0
    assert 0x05 in wd.pressed_keys


# =============================================================================
# 7. Politica Padrao v5.4+ (Teclado + Mouse ativos) vs Legado v5.3 Fail-Closed
# =============================================================================

def test_default_permissions_v54_vs_legacy_v53_and_granular_gate():
    p_new = default_session_permissions(legacy_peer=False)
    assert p_new.allow_keyboard is True
    assert p_new.allow_mouse is True
    assert p_new.allow_input is True
    assert p_new.allow_gamepad is False
    assert p_new.allow_clipboard is False
    assert p_new.allow_files is False
    assert p_new.allow_shell is False
    assert p_new.admin_elevated is False

    p_old = default_session_permissions(legacy_peer=True)
    assert p_old.allow_keyboard is False
    assert p_old.allow_mouse is False
    assert p_old.allow_input is False

    # Gate granular: somente teclado ativo -> bloqueia mouse mas permite RELEASE_MOUSE/RELEASE_ALL
    gate = SecurityGate(initial_perms=WorkspacePermissions(allow_keyboard=True, allow_mouse=False))
    assert gate.allow_input_packet(InputEventPacket(ev_type=EvType.KEY_DOWN, key_or_wheel=0x04)) is True
    assert gate.allow_input_packet(InputEventPacket(ev_type=EvType.MOVE_ABS, x_val=100, y_val=100)) is False
    assert gate.allow_input_packet(InputEventPacket(ev_type=EvType.BTN_DOWN, buttons_mask=1)) is False
    assert gate.allow_input_packet(InputEventPacket(ev_type=EvType.RELEASE_MOUSE)) is True
    assert gate.allow_input_packet(InputEventPacket(ev_type=EvType.RELEASE_ALL)) is True


# =============================================================================
# 8. HotkeyConfigStore: Validacao Anti-Conflito e Persistencia Atomica
# =============================================================================

def test_hotkey_config_store_validation_and_persistence(tmp_path: Path):
    ok, canon, _ = validate_hotkey_candidate("control+alt+f9")
    assert ok is True and canon == "Ctrl+Alt+F9"

    # Rejeita combinacoes reservadas e teclas sem modificador
    for bad in ("Ctrl+Alt+Shift+Esc", "Ctrl+Alt+M", "Ctrl+Alt+F", "Alt+F4", "F9", "A"):
        ok_b, _, err_b = validate_hotkey_candidate(bad)
        assert ok_b is False and err_b

    store = HotkeyConfigStore(base_dir=tmp_path)
    cfg = store.load()
    assert cfg.host_toggle_keyboard == DEFAULT_HOST_TOGGLE_KEYBOARD
    assert cfg.host_toggle_mouse == DEFAULT_HOST_TOGGLE_MOUSE

    # Bloqueia colisao entre teclado e mouse do mesmo papel
    with pytest.raises(ValueError):
        store.save(HotkeyConfig(host_toggle_keyboard="Ctrl+Alt+F8", host_toggle_mouse="Ctrl+Alt+F8"))

    saved = store.save(
        HotkeyConfig(
            global_hotkeys_enabled=True,
            host_toggle_keyboard="Ctrl+Alt+K",
            host_toggle_mouse="",
            viewer_toggle_keyboard="Ctrl+Shift+K",
            viewer_toggle_mouse="Ctrl+Shift+M",
        )
    )
    reloaded = store.load()
    assert reloaded == saved
    assert reloaded.host_toggle_keyboard == "Ctrl+Alt+K"
    assert reloaded.host_toggle_mouse == ""
    pk = parse_hotkey_string("Ctrl+Alt+K")
    assert pk is not None
    assert (pk.modifiers_mask, pk.hid_code) in reloaded.protected_host_hid_combos()


# =============================================================================
# 9. Canal IPC Local Autenticado (--ctl) + HMAC + Cooldown Pos-Panic
# =============================================================================

def test_authenticated_ipc_ctl_server_hmac_and_panic_cooldown(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from src.ui.qt_compat import QApplication
    from src.ui.hotkey_manager import DavControlIpcServer, send_ctl_command

    app = QApplication.instance() or QApplication([])
    state = {"kb": True, "ms": True}

    def _on_cmd(cmd: str) -> dict:
        if cmd == "toggle-keyboard":
            state["kb"] = not state["kb"]
        elif cmd == "disable-mouse":
            state["ms"] = False
        elif cmd == "enable-keyboard":
            state["kb"] = True
        return {"ok": True, "cmd": cmd, "state": dict(state)}

    srv_name = f"dav_test_ctl_{os.getpid()}_{int(time.time() * 1000) % 100000}"
    rt_dir = tmp_path / "rt"
    srv = DavControlIpcServer(on_command=_on_cmd, runtime_dir=rt_dir, server_name=srv_name)
    assert srv.start() is True

    def _call_ctl(cmd: str, secret_override: str | None = None):
        out: dict = {}

        def _worker():
            out["res"] = send_ctl_command(
                cmd,
                runtime_dir=rt_dir,
                server_name=srv_name,
                timeout_ms=1500,
                secret_override=secret_override,
            )

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while t.is_alive() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        t.join(timeout=0.5)
        return out["res"]

    try:
        # 1. Comando autenticado valido
        ok1, resp1 = _call_ctl("toggle-keyboard")
        assert ok1 is True and resp1["state"]["kb"] is False

        # 2. Assinatura HMAC forjada deve ser rejeitada
        ok_bad, resp_bad = _call_ctl("disable-mouse", secret_override="0" * 64)
        assert ok_bad is False
        assert "hmac" in str(resp_bad.get("error", "")).lower()
        assert state["ms"] is True

        # 3. Cooldown de 3s pos-Panic Switch bloqueia reativacao via --ctl
        srv.notify_panic_triggered()
        ok_cd, resp_cd = _call_ctl("enable-keyboard")
        assert ok_cd is False
        assert "cooldown" in str(resp_cd.get("error", "")).lower()

        # Status continua liberado durante cooldown
        ok_st, _ = _call_ctl("status")
        assert ok_st is True
    finally:
        srv.stop()
        app.processEvents()


# =============================================================================
# 10. UI Headless: SettingsSheet, PeerRosterWidget, Banner, Approval & Canvas
# =============================================================================

def test_ui_v54_defaults_peer_roster_and_canvas_granular_gating():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from src.ui.qt_compat import QApplication
    from src.ui.glass.security_ui import HostApprovalDialog, HostSessionBanner
    from src.ui.glass.sheets import PeerRosterWidget, SettingsSheet
    from src.ui.widgets.canvas import VideoCanvasWidget

    app = QApplication.instance() or QApplication([])

    sheet = SettingsSheet("127.0.0.1", 9000, 9002, "123-456", "Test", "5.4.0")
    roster_w = PeerRosterWidget()
    banner = HostSessionBanner()
    dlg_v54 = HostApprovalDialog("Peer-54", "10.0.0.2:9000", "P2P", "ABC-123", legacy_peer=False)
    dlg_v53 = HostApprovalDialog("Peer-53", "10.0.0.3:9000", "P2P", "DEF-456", legacy_peer=True)
    canvas = VideoCanvasWidget()

    try:
        # Padroes v5.4+ na SettingsSheet: teclado+mouse True; demais False
        assert sheet.chk_allow_keyboard.isChecked() is True
        assert sheet.chk_allow_mouse.isChecked() is True
        assert sheet.chk_allow_gamepad.isChecked() is False
        assert sheet.chk_allow_clipboard.isChecked() is False
        assert sheet.chk_allow_clip_files.isChecked() is False
        assert sheet.chk_allow_shell.isChecked() is False

        # Approval Dialog v5.4 vs v5.3
        assert dlg_v54.grant_control is True
        assert dlg_v53.grant_control is False

        # Banner com permissoes singulares e contagem multi-peer
        banner.update_session_state(
            peer_count=3,
            perms={"allow_keyboard": True, "allow_mouse": False},
            audio_enabled=True,
        )
        assert "3 USUARIOS ATIVOS" in banner.lbl_summary.text()
        assert "CONTROLE (TECLADO)" in banner.lbl_summary.text()

        # PeerRosterWidget renderiza lista ativa
        roster_w.update_roster([
            {
                "peer_id": "peer:primary",
                "node_name": "Notebook-A",
                "ip": "192.168.1.10",
                "route_kind": "direct",
                "sas_code": "111-222",
                "is_kbm_driver": True,
                "perms": {"allow_keyboard": True, "allow_mouse": True, "allow_gamepad": False},
            }
        ])
        assert "1 usuario(s)" in roster_w.lbl_header.text()

        # VideoCanvasWidget gating singular teclado vs mouse
        canvas.host_allows_keyboard = True
        canvas.host_allows_mouse = False
        canvas.remote_keyboard_enabled = True
        canvas.remote_mouse_enabled = False
        assert canvas.host_allows_input is True
        assert canvas.remote_control_enabled is True
    finally:
        for w in (sheet, roster_w, banner, dlg_v54, dlg_v53, canvas):
            w.close()
            w.deleteLater()
        app.processEvents()
