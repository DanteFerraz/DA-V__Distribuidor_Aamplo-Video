# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de Regressao de Seguranca e Blindagem Anti-RAT — DA-V v5.3.0
Autor: Dante Ferraz (MonoTech)

Valida as 13 correcoes da auditoria de seguranca:
- CRIT-01: Rejeicao fail-closed de downgrade AEAD (`flags=0` -> None) e bloqueio pre-confirmacao;
- CRIT-02: Eliminacao de `pin_tag` derivavel offline, geracao CSPRNG (`secrets`), SAS visual e lockout PAKE;
- CRIT-03: Zero vazamento de PIN em payloads JSON do `LanBeaconService`;
- CRIT-04: Consentimento interativo obrigatorio no Host + `HostApprovalDialog` + `HostSessionBanner`;
- CRIT-05: Isolamento de `SecurityGate` por peer (`_extra_peers`), politica Anti-RAT do shell e override fisico;
- CRIT-06: Bloqueio de execucao CLI headless para destinos nao-loopback (`dav_sender_worker.py`);
- CRIT-07: Rendezvous v3.3 (`409 Conflict`, rate-limit `429`, `403` sem `relay_token`, `DAV_RLY2`, sem `CORS: *`);
- CRIT-08: Auto-Updater HTTPS/allowlist, anti-traversal, SHA-256 fail-closed e integridade do ViGEmBus MSI;
- HIGH-09: Transferencia P2P em streaming para disco, quarentena `.bloqueado` e limites de concorrência;
- HIGH-10: Regras de Firewall restritas a `profile=private` + `--uri "%1"`;
- MED-12 : Sanitizacao automatica de PINs, tokens e links `dav://` no `DiagnosticPackager`.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch
import zipfile

import pytest

from scripts.qt_compat import QApplication, Qt
from src.dav.modules.capture.synthetic_capturer import SyntheticCapturer
from src.dav.modules.codec.decoder import VideoDecoder
from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.protocol import (
    EvType,
    InputEventPacket,
    MouseBtn,
    WorkspaceChannel,
    WsMsgType,
)
from src.dav.modules.remote_desktop.security_gate import (
    SecurityGate,
    WorkspacePermissions,
)
from src.dav.modules.remote_desktop.workspace_agent import (
    MAX_CONCURRENT_RX_TRANSFERS,
    WorkspaceAgent,
)
from src.dav.modules.stream_engine.receiver_worker import ReceiverWorker
from src.dav.modules.stream_engine.sender_worker import SenderWorker
from src.dav.modules.telemetry.diagnostic_packager import (
    DiagnosticPackager,
    redact_sensitive_text,
)
from src.dav.modules.transport_p2p.blind_relay import (
    MAGIC_RLY1,
    MAGIC_RLY2,
    wrap_relay_packet,
)
from src.dav.modules.transport_p2p.crypto_pake import (
    MAGIC_PAKE_ACK,
    PAKE_PROTOCOL_TAG,
    PakeRateLimiter,
    PakeSession,
    generate_secure_pin,
    pin_tag,
)
from src.dav.modules.transport_p2p.data_plane import DataPlaneReceiver, DataPlaneSender
from src.dav.modules.transport_p2p.lan_beacon import (
    BEACON_MAGIC,
    PING_MAGIC,
    PONG_MAGIC,
    LanBeaconService,
)
from src.dav.modules.transport_p2p.packetizer import (
    DAV_HEADER_FORMAT,
    DAV_SSRC,
    PT_INPUT,
    PT_VIDEO,
    PT_WORKSPACE,
    unpack_and_decrypt,
)
from src.dav.modules.universal_input.gamepad_virtual_hub import (
    verify_vigembus_msi_integrity,
)
from src.dav.modules.universal_input.vigem_ctypes import find_vigem_bus_installer_msi
from src.dav.modules.updater.auto_installer import (
    AutoInstaller,
    parse_sha256sums_manifest,
    sanitize_update_asset_name,
    validate_download_url,
)
from src.signaling.server.dav_rendezvous import DavRendezvousServer
from src.ui.glass.security_ui import (
    HostApprovalDialog,
    HostSessionBanner,
    UriConnectConfirmDialog,
)

app = QApplication.instance() or QApplication([])


def _forge_plaintext_packet(payload_type: int, payload: bytes, seq_num: int = 1) -> bytes:
    """Constroi datagrama forjado com `flags = 0` (tentativa de bypass de AEAD)."""
    hdr = struct.pack(
        DAV_HEADER_FORMAT,
        1,
        payload_type,
        0,  # flags = 0 (sem FLAG_AEAD, sem FLAG_ENCRYPTED)
        0,
        seq_num,
        DAV_SSRC,
        123456,
        1,
        len(payload),
        0,
        1,
    )
    return hdr + payload


# =============================================================================
# CRIT-01: Bloqueio Fail-Closed contra Downgrade AEAD (`flags=0`)
# =============================================================================

def test_crit01_aead_downgrade_bypass_blocked():
    tx_wire = []
    dp_s = DataPlaneSender(pin="412-893", send_raw_fn=tx_wire.append)
    dp_r = DataPlaneReceiver(pin="412-893")

    # 1. Mesmo em sessao semiaberta (apos SYN2, antes de ACK2 confirmado), flags=0 e bloqueado
    ev_r = dp_r.process_packet(dp_s.build_pake_syn())
    assert ev_r["kind"] == "pake"
    # Envia SYN2 de atacante ao Sender (cria cipher derivado, mas confirmed=False)
    attacker_rx = DataPlaneReceiver(pin="999-000")
    dp_s.handle_incoming_packet(attacker_rx.build_pake_syn())
    assert dp_s.pake.confirmed is False

    forged_input = _forge_plaintext_packet(
        PT_INPUT,
        InputEventPacket(ev_type=EvType.BTN_DOWN, buttons_mask=int(MouseBtn.LEFT)).pack(),
        seq_num=1,
    )
    forged_ws = _forge_plaintext_packet(
        PT_WORKSPACE,
        WorkspaceChannel().send_reliable(WsMsgType.SHELL_STDIN, b"whoami\n"),
        seq_num=2,
    )

    assert dp_s.handle_incoming_packet(forged_input) == ("other", None)
    assert dp_s.handle_incoming_packet(forged_ws) == ("other", None)
    assert dp_s.pake.confirmed is False  # Jamais auto-confirmado por pacote forjado!

    # 2. Mesmo apos PAKE legitimamente confirmado, pacote flags=0 e rejeitado em ambos os lados
    dp_s2 = DataPlaneSender(pin="412-893", send_raw_fn=tx_wire.append)
    dp_r2 = DataPlaneReceiver(pin="412-893")
    ev1 = dp_r2.process_packet(dp_s2.build_pake_syn())
    evt_s, rep_s = dp_s2.handle_incoming_packet(ev1["reply_pake"])
    assert evt_s == "pake_confirmed"
    dp_r2.process_packet(rep_s)
    assert dp_s2.pake.confirmed and dp_r2.pake.confirmed

    assert unpack_and_decrypt(forged_input, aead_cipher=dp_s2.pake.cipher) is None
    assert dp_s2.handle_incoming_packet(forged_input) == ("other", None)
    assert dp_s2.handle_incoming_packet(forged_ws) == ("other", None)

    forged_video = _forge_plaintext_packet(PT_VIDEO, b"FAKE_FRAME_DATA" * 40, seq_num=3)
    res_rx = dp_r2.process_packet(forged_video)
    assert res_rx["kind"] == "ignored"
    assert dp_r2.auth_failures >= 1


# =============================================================================
# CRIT-02: Zero Vazamento Offline de PIN, CSPRNG, SAS e Lockout PAKE
# =============================================================================

def test_crit02_zero_pin_tag_oracle_csprng_sas_and_lockout():
    # Tag constante independe do PIN -> 0 bits de oraculo offline
    assert pin_tag("111-222") == PAKE_PROTOCOL_TAG
    assert pin_tag("999-888") == PAKE_PROTOCOL_TAG
    s1 = PakeSession("S", "111-222")
    s2 = PakeSession("S", "999-888")
    assert s1.build_syn()[12:16] == PAKE_PROTOCOL_TAG
    assert s2.build_syn()[12:16] == PAKE_PROTOCOL_TAG

    # Gerador CSPRNG
    pins = {generate_secure_pin() for _ in range(25)}
    assert len(pins) >= 20
    for p in pins:
        assert re.match(r"^\d{3}-\d{3}$", p)

    # SAS visual identico em ambos os lados apos PAKE valido
    tx = PakeSession("S", "528-914")
    rx = PakeSession("R", "528-914")
    ok1, ack_s, _ = tx.process_control(rx.build_syn())
    assert ok1 and ack_s
    ok2, ack_r, conf_r = rx.process_control(ack_s)
    assert ok2 and ack_r and conf_r
    ok3, _, conf_t = tx.process_control(ack_r)
    assert ok3 and conf_t
    assert tx.sas_code and rx.sas_code and tx.sas_code == rx.sas_code
    assert re.match(r"^[2-9A-Z]{3}-[2-9A-Z]{3}$", tx.sas_code)

    # Lockout apos 5 ACK2 invalidos
    victim = PakeSession("S", "528-914", max_failed_attempts=5, lockout_sec=120.0)
    for i in range(5):
        bad_ack = (
            MAGIC_PAKE_ACK
            + PAKE_PROTOCOL_TAG
            + b"R"
            + os.urandom(16)
            + PakeSession("R", f"{100 + i}-{200 + i}").local_share
            + os.urandom(16)
        )
        valid, reply, confirmed = victim.process_control(bad_ack)
        assert valid is False and reply is None and confirmed is False
    assert victim.is_locked_out is True
    # Mesmo um SYN2 legitimo e rejeitado durante lockout
    legit_rx = PakeSession("R", "528-914")
    assert victim.process_control(legit_rx.build_syn()) == (False, None, False)

    # Rate limiter por IP
    rl = PakeRateLimiter(max_failures=3, window_sec=60.0, lockout_sec=300.0)
    assert not rl.record_failure("10.0.0.5")
    assert not rl.record_failure("10.0.0.5")
    assert rl.record_failure("10.0.0.5") is True
    assert rl.is_blocked("10.0.0.5") is True


# =============================================================================
# CRIT-03: Zero Vazamento de PIN no LAN Beacon (UDP 9005)
# =============================================================================

def test_crit03_lan_beacon_never_exposes_pin():
    beacon = LanBeaconService("Workstation-Sec", stream_port=9000, pin="654-321")
    beacon.update_status(True, pin="654-321")
    assert beacon.pin == ""
    for magic in (BEACON_MAGIC, PING_MAGIC, PONG_MAGIC):
        raw = beacon.build_public_payload(magic, include_ts=True)
        obj = json.loads(raw.decode("utf-8"))
        assert "pin" not in obj
        obj_no_ts = {k: v for k, v in obj.items() if k != "timestamp"}
        raw_no_ts = json.dumps(obj_no_ts).encode("utf-8")
        assert b"654" not in raw_no_ts and b"321" not in raw_no_ts
    assert beacon.find_peer_by_pin("654-321") is None
    beacon.set_enabled(False)
    assert beacon.enabled is False


# =============================================================================
# CRIT-04: Aprovacao Interativa Obrigatoria no Host & Banner Persistente
# =============================================================================

def test_crit04_mandatory_host_approval_blocks_stream_until_accepted():
    sock_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock_rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock_tx.bind(("127.0.0.1", 0))
    sock_rx.bind(("127.0.0.1", 0))
    tx_port = sock_tx.getsockname()[1]
    rx_port = sock_rx.getsockname()[1]

    cap = SyntheticCapturer(width=320, height=240, fps=30)
    enc = VideoEncoder(codec_type="jpeg", width=320, height=240, fps=30, bitrate_kbps=2000)
    dec = VideoDecoder()

    approval_reqs = []
    rx_frames = []

    sender = SenderWorker(
        sock=sock_tx,
        capturer=cap,
        encoder=enc,
        pin="739-204",
        target_ip="127.0.0.1",
        target_port=rx_port,
        require_host_approval=True,
        on_remote_event=lambda kind, pl: approval_reqs.append(pl) if kind == "peer_approval_request" else None,
    )
    receiver = ReceiverWorker(
        sock=sock_rx,
        decoder=dec,
        pin="739-204",
        candidates=[("127.0.0.1", tx_port, "lan")],
        on_frame=rx_frames.append,
        enable_gamepad_capture=False,
    )
    try:
        sender.start()
        receiver.start()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not approval_reqs:
            time.sleep(0.02)

        assert approval_reqs, "Evento peer_approval_request nao foi emitido pelo Host!"
        assert approval_reqs[0]["peer_id"] == "peer:primary"
        assert approval_reqs[0]["sas_code"] == receiver.dp.pake.sas_code

        # Aguarda 300ms SEM aprovacao: ZERO quadros de video podem vazar ao cliente
        time.sleep(0.30)
        assert len(rx_frames) == 0, f"Video vazou antes da aprovacao do Host: {len(rx_frames)} quadros!"

        # Host aprova explicitamente -> video inicia imediatamente
        assert sender.approve_peer("peer:primary") is True
        deadline2 = time.monotonic() + 3.0
        while time.monotonic() < deadline2 and len(rx_frames) < 3:
            time.sleep(0.03)
        assert len(rx_frames) >= 3
    finally:
        receiver.stop()
        sender.stop()


def test_crit04_security_ui_dialogs_and_banner_headless():
    dlg = HostApprovalDialog("Laptop-Convidado", "192.168.1.50:9002", "LAN Direto", "K4M-9P2", timeout_sec=10)
    banner = HostSessionBanner()
    uri_dlg = UriConnectConfirmDialog("PIN 415-759")
    try:
        assert dlg.decision == HostApprovalDialog.DECISION_REJECT
        dlg._on_accept()
        assert dlg.decision == HostApprovalDialog.DECISION_APPROVE
        dlg._on_block()
        assert dlg.decision == HostApprovalDialog.DECISION_BLOCK

        banner.update_session_state(
            peer_count=1,
            perms={"allow_input": True, "allow_files": True, "admin_elevated": False},
            audio_enabled=True,
            peer_label="Convidado-1",
        )
        assert "CONTROLE" in banner.lbl_summary.text()
        assert "ARQUIVOS" in banner.lbl_summary.text()
        assert not banner.btn_revoke.isHidden()

        banner.update_session_state(peer_count=1, perms={}, audio_enabled=False)
        assert banner.btn_revoke.isHidden()
        assert uri_dlg.windowTitle()
    finally:
        for w in (dlg, banner, uri_dlg):
            w.close()
            w.deleteLater()
        app.processEvents()


# =============================================================================
# CRIT-05: Isolamento Multi-Peer, Politica Anti-RAT de Shell e Override Fisico
# =============================================================================

def test_crit05_per_peer_gate_isolation_shell_policy_and_host_override(monkeypatch):
    monkeypatch.delenv("DAV_ENABLE_REMOTE_SHELL", raising=False)

    # 1. Shell remoto bloqueado por padrao mesmo ao tentar ativar allow_shell=True
    gate_default = SecurityGate()
    snap = gate_default.update_permissions(allow_input=True, allow_shell=True)
    assert snap.allow_input is True
    assert snap.allow_shell is False
    assert gate_default.allow_workspace_msg(WsMsgType.SHELL_STDIN) is False

    # 2. Mesmo com politica explicita, privilegio Admin bloqueia shell remoto
    gate_optin = SecurityGate(allow_shell_policy=True)
    assert gate_optin.update_permissions(allow_shell=True).allow_shell is True
    assert gate_optin.allow_workspace_msg(WsMsgType.SHELL_STDIN) is True
    snap_adm = gate_optin.update_permissions(admin_elevated=True, allow_shell=True)
    assert snap_adm.admin_elevated is True
    assert snap_adm.allow_shell is False
    assert gate_optin.allow_workspace_msg(WsMsgType.SHELL_STDIN) is False

    # 3. Prioridade fisica do Host pausa injeção remota por 2s (mantendo RELEASE_ALL)
    gate_default.notify_local_host_activity(pause_sec=2.0)
    assert gate_default.is_host_override_active is True
    assert gate_default.allow_input_packet(InputEventPacket(ev_type=EvType.MOVE_ABS, x_val=100, y_val=100)) is False
    assert gate_default.allow_input_packet(InputEventPacket(ev_type=EvType.RELEASE_ALL)) is True

    # 4. Isolamento entre peer primario e _extra_peers no SenderWorker
    class _DummyCap:
        width, height, fps = 320, 240, 30
        def start(self): pass
        def grab_into(self, _b): return False
        def close(self): pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    enc = VideoEncoder(codec_type="raw", width=320, height=240, fps=30)
    sw = SenderWorker(
        sock=sock,
        capturer=_DummyCap(),
        encoder=enc,
        pin="333-444",
        initial_permissions={"allow_input": True, "allow_files": True, "allow_clipboard": True},
        require_host_approval=True,
    )
    try:
        # Peer v5.4+ recebe gate isolado; NUNCA herda allow_files/allow_clipboard/allow_shell/admin_elevated,
        # e com require_host_approval=True permanece bloqueado ate approve_peer()
        n_ext = os.urandom(16)
        extra = sw._create_extra_peer_entry(n_ext, ("127.0.0.1", 40001), legacy_peer=False)
        sw._extra_peers[n_ext] = extra
        assert extra["gate"] is not sw.security_gate
        assert sw.security_gate.permissions.allow_input is True
        assert extra["approved"] is False
        assert extra["gate"].permissions.allow_input is False
        assert extra["gate"].permissions.allow_files is False
        assert extra["gate"].permissions.allow_clipboard is False
        assert extra["gate"].permissions.allow_shell is False
        assert extra["gate"].permissions.admin_elevated is False

        # Apos aprovacao v5.4+ com grant_control=True, libera apenas teclado+mouse (nunca arquivos/clipboard/shell)
        assert sw.approve_peer(extra["peer_id"], grant_control=True) is True
        assert extra["gate"].permissions.allow_keyboard is True
        assert extra["gate"].permissions.allow_mouse is True
        assert extra["gate"].permissions.allow_files is False
        assert extra["gate"].permissions.allow_clipboard is False
        assert extra["gate"].permissions.allow_shell is False

        # Peer legado v5.3 permanece estritamente fail-closed mesmo em modo sem aprovacao
        extra_legacy = sw._create_extra_peer_entry(os.urandom(16), ("127.0.0.1", 40002), legacy_peer=True)
        assert extra_legacy["gate"].permissions.allow_keyboard is False
        assert extra_legacy["gate"].permissions.allow_mouse is False
        assert extra_legacy["gate"].permissions.allow_input is False
    finally:
        sw.gamepad_hub.close()
        enc.close()
        sock.close()


# =============================================================================
# CRIT-06: Bloqueio de Daemon CLI Headless para Destinos Externos
# =============================================================================

def test_crit06_headless_sender_cli_blocks_non_loopback():
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "dav_sender_worker.py"
    for bad_ip in ("8.8.8.8", ""):
        res = subprocess.run(
            [sys.executable, str(script), "--ip", bad_ip],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res.returncode == 2
        assert "loopback" in (res.stdout + res.stderr).lower()


# =============================================================================
# CRIT-07: Rendezvous v3.3 — Strict Relay Token, 409, Rate-Limit 429, Zero CORS
# =============================================================================

def test_crit07_rendezvous_strict_auth_conflict_rate_limit_and_no_cors():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as st:
        st.bind(("127.0.0.1", 0))
        http_p = st.getsockname()[1]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as su:
        su.bind(("127.0.0.1", 0))
        stun_p = su.getsockname()[1]

    stop_srv = threading.Event()
    srv = DavRendezvousServer(host="127.0.0.1", http_port=http_p, stun_port=stun_p, strict_relay_auth=True)

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _main():
            t = asyncio.create_task(srv.start())
            while not stop_srv.is_set():
                await asyncio.sleep(0.05)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        try:
            loop.run_until_complete(_main())
        finally:
            loop.close()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(0.35)
    base = f"http://127.0.0.1:{http_p}"

    try:
        # 1. Registro valido + ausencia de Access-Control-Allow-Origin: *
        req = urllib.request.Request(
            f"{base}/p2p/register",
            data=json.dumps({"pin": "321-654", "node_name": "Host-A", "local_port": 9000}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            assert resp.headers.get("Access-Control-Allow-Origin") is None
            reg = json.loads(resp.read().decode())
            assert reg["status"] == "registered"
            token = reg["token"]
            s_relay_tok = reg["relay_token"]

        # 2. Tentativa de sobrescrever PIN ativo -> 409 Conflict
        req_dup = urllib.request.Request(
            f"{base}/p2p/register",
            data=json.dumps({"pin": "321-654", "node_name": "Attacker", "local_port": 9001}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_409:
            urllib.request.urlopen(req_dup, timeout=3)
        assert exc_409.value.code == 409

        # 3. Relay HTTP sem token -> 403 Forbidden
        with pytest.raises(urllib.error.HTTPError) as exc_403_stream:
            urllib.request.urlopen(f"{base}/p2p/relay_stream?pin=321654&role=R", timeout=3)
        assert exc_403_stream.value.code == 403

        req_bad_push = urllib.request.Request(
            f"{base}/p2p/relay_push?pin=321654&role=S",
            data=struct.pack("!H", 4) + b"TEST",
            headers={"Content-Type": "application/octet-stream", "X-DAV-Relay-Token": "wrong_token"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_403_push:
            urllib.request.urlopen(req_bad_push, timeout=3)
        assert exc_403_push.value.code == 403

        # 4. Relay UDP: DAV_RLY1 sem token descartado; DAV_RLY2 com token valido aceito
        udp_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_s.settimeout(0.35)
        try:
            udp_s.sendto(wrap_relay_packet("321654", b"S", b"BIND", relay_token=None), ("127.0.0.1", stun_p))
            with pytest.raises(socket.timeout):
                udp_s.recvfrom(64)

            pkt_v2 = wrap_relay_packet("321654", b"S", b"BIND", relay_token=s_relay_tok)
            assert pkt_v2.startswith(MAGIC_RLY2)
            udp_s.sendto(pkt_v2, ("127.0.0.1", stun_p))
            ack_data, _ = udp_s.recvfrom(64)
            assert ack_data in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY")
        finally:
            udp_s.close()

        # 5. Brute-force em /p2p/resolve -> 429 Too Many Requests apos 5 falhas
        for i in range(5):
            req_miss = urllib.request.Request(
                f"{base}/p2p/resolve",
                data=json.dumps({"pin": f"000-00{i}", "local_port": 9002}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc_404:
                urllib.request.urlopen(req_miss, timeout=3)
            assert exc_404.value.code == 404

        req_rl = urllib.request.Request(
            f"{base}/p2p/resolve",
            data=json.dumps({"pin": "321-654", "local_port": 9002}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_429:
            urllib.request.urlopen(req_rl, timeout=3)
        assert exc_429.value.code == 429

        # 6. Unregister autenticado remove sessao imediatamente
        req_unreg = urllib.request.Request(
            f"{base}/p2p/unregister",
            data=json.dumps({"pin": "321-654", "token": token}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req_unreg, timeout=3) as resp_u:
            assert json.loads(resp_u.read().decode())["status"] == "unregistered"
        assert "321654" not in srv.sessions
    finally:
        stop_srv.set()
        th.join(timeout=1.5)


# =============================================================================
# CRIT-08: Supply-Chain Auto-Updater & Integridade ViGEmBus MSI
# =============================================================================

def test_crit08_updater_hardening_and_vigem_msi_sha256(tmp_path: Path):
    valid_url = "https://github.com/DanteFerraz/DA-V__Distribuidor_Aamplo-Video/releases/download/v5.3.0/DA-V_Setup.exe"
    assert validate_download_url(valid_url)[0] is True
    assert validate_download_url("http://github.com/DanteFerraz/DA-V__Distribuidor_Aamplo-Video/releases/download/v5.3.0/x.exe")[0] is False
    assert validate_download_url("https://evil.attacker.invalid/DA-V_Setup.exe")[0] is False
    assert validate_download_url("https://github.com/otheruser/evil/releases/download/v1/x.exe")[0] is False
    assert validate_download_url("file:///etc/passwd")[0] is False

    assert sanitize_update_asset_name("DA-V_Setup.exe") == "DA-V_Setup.exe"
    assert sanitize_update_asset_name("../../evil.exe") is None
    assert sanitize_update_asset_name("sub/dir.exe") is None

    # Rejeicao de URL nao confiavel, path traversal e falta de checksum
    assert AutoInstaller.download_asset("http://evil.com/a.exe", "a.exe").code == "UNTRUSTED_URL"
    assert AutoInstaller.download_asset(valid_url, "../evil.exe").code == "INVALID_ASSET_NAME"
    assert AutoInstaller.download_asset(valid_url, "DA-V_Setup.exe", require_checksum=True).code == "MISSING_CHECKSUM"

    # Parser SHA256SUMS.txt
    fake_payload = b"OFFICIAL_DAV_INSTALLER_BINARY_V53"
    good_sha = hashlib.sha256(fake_payload).hexdigest()
    manifest_txt = f"{good_sha}  DA-V_Setup.exe\n"
    assert parse_sha256sums_manifest(manifest_txt, "DA-V_Setup.exe") == good_sha

    # Download com SHA-256 divergente falha e limpa temporario; SHA-256 correto passa
    class _FakeResp:
        def __init__(self, body: bytes, url: str):
            self._bio = io.BytesIO(body)
            self._url = url
            self.headers = {"Content-Length": str(len(body))}

        def read(self, n=-1):
            return self._bio.read(n)

        def geturl(self):
            return self._url

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _FakeOpener:
        def __init__(self, body: bytes):
            self._body = body

        def open(self, req, timeout=20.0):
            return _FakeResp(self._body, req.full_url)

    with patch("urllib.request.build_opener", return_value=_FakeOpener(fake_payload)):
        bad_res = AutoInstaller.download_asset(
            valid_url,
            "DA-V_Setup.exe",
            expected_sha256="0" * 64,
            require_checksum=True,
        )
        assert not bad_res.is_success and bad_res.code == "CHECKSUM_MISMATCH"

        ok_res = AutoInstaller.download_asset(
            valid_url,
            "DA-V_Setup.exe",
            expected_sha256=good_sha,
            require_checksum=True,
        )
        assert ok_res.is_success and ok_res.value
        saved_p = Path(ok_res.value)
        assert saved_p.is_file() and saved_p.read_bytes() == fake_payload
        saved_p.unlink(missing_ok=True)
        try:
            saved_p.parent.rmdir()
        except OSError:
            pass

    # Verificacao do hash SHA-256 pinado do ViGEmBusSetup_x64.msi versionado
    msi = find_vigem_bus_installer_msi()
    assert msi is not None and msi.is_file()
    assert verify_vigembus_msi_integrity(msi) is True
    tampered = tmp_path / "fake.msi"
    tampered.write_bytes(b"tampered")
    assert verify_vigembus_msi_integrity(tampered) is False


# =============================================================================
# HIGH-09: Transferencia P2P em Disco, Quarentena de Executaveis e Limites
# =============================================================================

def test_high09_file_transfer_quarantine_and_bounds(tmp_path: Path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    script_file = src_dir / "payload_teste.ps1"
    script_file.write_bytes(b"Write-Host 'teste'\n")

    gate_tx = SecurityGate(WorkspacePermissions(allow_files=True))
    gate_rx = SecurityGate(WorkspacePermissions(allow_files=True))
    statuses = []
    agent_tx = WorkspaceAgent(gate=gate_tx, download_dir=str(dst_dir))
    agent_rx = WorkspaceAgent(gate=gate_rx, download_dir=str(dst_dir), on_file_status=statuses.append)

    try:
        # 1. Extensao executavel/script e colocada em quarentena (.bloqueado)
        _tid, frames = agent_tx.build_file_transfer_frames(str(script_file))
        for f in frames:
            agent_rx.handle_incoming_wire(f, is_host=True)
        quarantined_file = dst_dir / "payload_teste.ps1.bloqueado"
        assert quarantined_file.is_file()
        assert not (dst_dir / "payload_teste.ps1").exists()
        assert any(s.get("quarantined") is True and s.get("ok") is True for s in statuses)

        # 2. FILE_META sem SHA-256 valido e rejeitado
        bad_meta = agent_tx.channel.send_json(
            WsMsgType.FILE_META,
            {"transfer_id": "11" * 16, "filename": "a.txt", "size": 10, "sha256": "", "total_chunks": 1},
        )
        agent_rx.handle_incoming_wire(bad_meta, is_host=True)
        assert len(agent_rx._rx_transfers) == 0

        # 3. Limite de transferencias concorrentes (MAX_CONCURRENT_RX_TRANSFERS)
        for i in range(MAX_CONCURRENT_RX_TRANSFERS + 2):
            tid_hex = f"{i + 1:032x}"
            meta_f = agent_tx.channel.send_json(
                WsMsgType.FILE_META,
                {"transfer_id": tid_hex, "filename": f"doc_{i}.txt", "size": 2048, "sha256": "a" * 64, "total_chunks": 2},
            )
            agent_rx.handle_incoming_wire(meta_f, is_host=True)
        assert len(agent_rx._rx_transfers) == MAX_CONCURRENT_RX_TRANSFERS
    finally:
        agent_rx.close()
        # Confirma limpeza de arquivos .part pendentes ao fechar
        assert not list(dst_dir.glob("*.part"))


# =============================================================================
# MED-12 & HIGH-10: Redacao de Logs e Escopo Privado do Firewall
# =============================================================================

def test_med12_diagnostic_packager_redacts_secrets(tmp_path: Path):
    dirty_logs = (
        "[INFO] Chave de acesso copiada: 845-747\n"
        "[INFO] Link: dav://connect/845-747 e dav://[2804:1234::1]:9000/845-747\n"
        "[DEBUG] GET /p2p/events?pin=845747&token=supersecret999\n"
    )
    dirty_route = {
        "active_pin": "845-747",
        "relay_token": "tok_privado_abc123",
        "mode": "WAN P2P Direto",
    }
    res = DiagnosticPackager.generate_bundle(
        output_dir=str(tmp_path),
        logs_text=dirty_logs,
        route_info=dirty_route,
    )
    assert res.is_success and res.value
    with zipfile.ZipFile(res.value, "r") as zf:
        logs_out = zf.read("session_logs.txt").decode("utf-8")
        route_out = zf.read("network_routes.json").decode("utf-8")
    for secret in ("845-747", "845747", "supersecret999", "tok_privado_abc123"):
        assert secret not in logs_out
        assert secret not in route_out
    assert "[REDACTED]" in route_out
    assert redact_sensitive_text("PIN: 123-456") != "PIN: 123-456"


def test_high10_firewall_and_uri_registry_hardened():
    root = Path(__file__).resolve().parents[1]
    ps1 = (root / "scripts" / "setup_firewall.ps1").read_text(encoding="utf-8")
    iss = (root / "installer" / "windows" / "dav_setup.iss").read_text(encoding="utf-8")
    win_inst = (root / "scripts" / "dav_installer_win.py").read_text(encoding="utf-8")

    assert "profile=any" not in ps1
    assert "profile=private" in ps1
    assert "profile=any" not in iss
    assert "profile=private" in iss
    assert '--uri ""%1""' in iss
    assert "profile=any" not in win_inst
    assert "profile=private" in win_inst
    assert '--uri "%1"' in win_inst
