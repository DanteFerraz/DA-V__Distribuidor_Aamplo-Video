# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de Testes — Acesso Nao Supervisionado, Bandeja (--tray) e Registro de Funcoes (v5.4.0)
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

from src.dav.modules.codec.decoder import VideoDecoder
from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.autostart import (
    get_linux_autostart_file,
    is_autostart_enabled,
    resolve_tray_launch_command,
    set_autostart_enabled,
)
from src.dav.modules.remote_desktop.function_registry import (
    FunctionRegistry,
    collect_platform_readiness,
)
from src.dav.modules.remote_desktop.security_gate import SecurityAuditLog
from src.dav.modules.remote_desktop.unattended_store import (
    UnattendedConfigStore,
    compute_owner_proof,
    derive_unattended_pake_key,
    format_host_id,
    generate_host_id,
    sanitize_unattended_permissions,
)
from src.dav.modules.stream_engine.receiver_worker import ReceiverWorker
from src.dav.modules.stream_engine.sender_worker import SenderWorker
from src.dav.modules.transport_p2p.data_plane import (
    build_salt_probe_response,
    parse_salt_probe_response,
    query_direct_endpoint_mode,
)
from src.signaling.server.dav_rendezvous import UNATTENDED_TTL_SEC, DavRendezvousServer


def _http_json(url: str, method: str = "GET", payload: dict | None = None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _free_tcp_and_udp_ports() -> tuple[int, int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as st:
        st.bind(("127.0.0.1", 0))
        http_p = st.getsockname()[1]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as su:
        su.bind(("127.0.0.1", 0))
        stun_p = su.getsockname()[1]
    return http_p, stun_p


# =============================================================================
# 1. Cofre de Credenciais, Scrypt KDF, DPAPI / Linux AEAD e Politica
# =============================================================================

def test_unattended_store_scrypt_seal_permissions_and_rotation(tmp_path: Path):
    store = UnattendedConfigStore(base_dir=tmp_path / "vault")
    st0 = store.get_public_status()
    clean_id = st0["host_id"].replace("-", "")
    assert len(clean_id) == 9 and clean_id.isdigit()
    assert len(st0["host_id"]) == 11
    assert st0["enabled"] is False
    assert st0["has_password"] is False
    assert store.load_unattended_secret() is None

    # Senha fraca rejeitada (< 8 chars) e senha de 8 chars aceita
    with pytest.raises(ValueError):
        store.configure_password("sete123")

    st8 = store.configure_password("Oito1234", enable=True, background_tray=True)
    assert st8["enabled"] is True and st8["has_password"] is True
    assert store.verify_local_password("Oito1234") is True

    # Mesmo solicitando allow_shell=True, politica nao supervisionada força allow_shell=False
    st1 = store.configure_password(
        "Senha@Forte#2026",
        allowed_functions={
            "allow_input": True,
            "allow_gamepad": True,
            "allow_clipboard": True,
            "allow_files": True,
            "allow_shell": True,
        },
        enable=True,
        background_tray=True,
        autostart_tray=False,
    )
    assert st1["enabled"] is True
    assert st1["has_password"] is True
    assert st1["permissions"]["allow_shell"] is False
    assert store.verify_local_password("Senha@Forte#2026") is True
    assert store.verify_local_password("SenhaErrada#2026") is False

    bundle = store.load_unattended_secret()
    assert bundle is not None
    assert bundle.host_id == st1["host_id"]
    assert bundle.permissions.allow_shell is False
    expected_key = derive_unattended_pake_key(
        "Senha@Forte#2026",
        bundle.host_id,
        bytes.fromhex(bundle.auth_salt_hex),
    )
    assert bundle.pake_secret_hex == expected_key.hex()
    assert len(expected_key) == 32

    if sys.platform != "win32":
        mode_cfg = stat.S_IMODE(store.config_path.stat().st_mode)
        assert (mode_cfg & 0o077) == 0, f"Permissao insegura em config_path: {oct(mode_cfg)}"
        if store.seal_key_path.exists():
            mode_seal = stat.S_IMODE(store.seal_key_path.stat().st_mode)
            assert (mode_seal & 0o077) == 0

    # Desabilitar / Reabilitar mantendo senha
    st_off = store.disable_unattended()
    assert st_off["enabled"] is False
    assert store.load_unattended_secret() is None

    st_on = store.set_enabled(True)
    assert st_on["enabled"] is True
    assert store.load_unattended_secret() is not None

    # Rotacao de ID Fixo preserva acesso com a mesma senha e invalida ID anterior
    old_id = st1["host_id"]
    st_rot = store.rotate_host_id("Senha@Forte#2026")
    assert st_rot["host_id"] != old_id
    with pytest.raises(ValueError):
        store.rotate_host_id("errada")

    # Sanitizador de formato de Host ID
    assert format_host_id("482-917-304") == "482-917-304"
    assert len(generate_host_id().replace("-", "")) == 9
    assert sanitize_unattended_permissions({"allow_input": True, "allow_shell": True}).allow_shell is False


def test_unattended_linux_aead_seal_fallback_roundtrip(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    store = UnattendedConfigStore(base_dir=tmp_path / "linux_vault")
    st = store.configure_password("LinuxArchKDE72!", enable=True)
    assert st["seal_backend"] == "linux_aead_machine_bound"
    bundle = store.load_unattended_secret()
    assert bundle is not None
    assert len(bytes.fromhex(bundle.pake_secret_hex)) == 32


# =============================================================================
# 2. Autostart Multiplataforma (--tray Windows Registry & Linux XDG KDE)
# =============================================================================

def test_autostart_linux_xdg_and_windows_command_resolution(tmp_path: Path):
    cmd_win = resolve_tray_launch_command(platform_name="win32")
    assert "--tray" in cmd_win
    cmd_lin = resolve_tray_launch_command(platform_name="linux")
    assert "--tray" in cmd_lin

    xdg_cfg = tmp_path / "xdg_config"
    assert is_autostart_enabled(platform_name="linux", xdg_config_home=xdg_cfg) is False
    ok = set_autostart_enabled(True, proj_root=tmp_path, platform_name="linux", xdg_config_home=xdg_cfg)
    assert ok is True
    desktop_file = get_linux_autostart_file(xdg_config_home=xdg_cfg)
    assert desktop_file.is_file()
    txt = desktop_file.read_text(encoding="utf-8")
    assert "--tray" in txt
    assert "X-KDE-autostart-after=panel" in txt
    assert is_autostart_enabled(platform_name="linux", xdg_config_home=xdg_cfg) is True

    assert set_autostart_enabled(False, platform_name="linux", xdg_config_home=xdg_cfg) is True
    assert not desktop_file.exists()


def test_autostart_windows_registry_mocked(tmp_path: Path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Teste especifico de registro Windows HKCU.")
    import winreg

    fake_storage = {}

    class _FakeKey:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_create_key(root, subkey):
        return _FakeKey()

    def _fake_open_key(root, subkey, reserved=0, access=0):
        if "DA-V" not in fake_storage:
            raise FileNotFoundError()
        return _FakeKey()

    def _fake_set_val(key, name, reserved, vtype, val):
        fake_storage[name] = val

    def _fake_query_val(key, name):
        if name not in fake_storage:
            raise FileNotFoundError()
        return fake_storage[name], winreg.REG_SZ

    def _fake_del_val(key, name):
        fake_storage.pop(name, None)

    monkeypatch.setattr(winreg, "CreateKey", _fake_create_key)
    monkeypatch.setattr(winreg, "OpenKey", _fake_open_key)
    monkeypatch.setattr(winreg, "SetValueEx", _fake_set_val)
    monkeypatch.setattr(winreg, "QueryValueEx", _fake_query_val)
    monkeypatch.setattr(winreg, "DeleteValue", _fake_del_val)

    assert is_autostart_enabled(platform_name="win32") is False
    assert set_autostart_enabled(True, proj_root=tmp_path, platform_name="win32") is True
    assert "--tray" in fake_storage["DA-V"]
    assert is_autostart_enabled(platform_name="win32") is True
    assert set_autostart_enabled(False, platform_name="win32") is True
    assert "DA-V" not in fake_storage


# =============================================================================
# 3. Registro de Funcoes e Leitura de Auditoria JSONL
# =============================================================================

def test_function_registry_and_audit_log_reader(tmp_path: Path):
    audit_path = tmp_path / "audit_test.jsonl"
    audit_path.write_text('{"ts":"2026-12-25T10:00:00","event":"boot"}\n{linha-corrompida\n', encoding="utf-8")
    SecurityAuditLog.record("unit_test_event", {"peer": "127.0.0.1", "ok": True}, log_path=audit_path)
    recent = SecurityAuditLog.read_recent(limit=10, log_path=audit_path)
    assert len(recent) == 2
    assert recent[-1]["event"] == "unit_test_event"
    assert recent[-1]["details"]["peer"] == "127.0.0.1"

    store = UnattendedConfigStore(base_dir=tmp_path / "reg_vault")
    store.configure_password("Registro@2026!", enable=True)
    reg = FunctionRegistry(store=store)
    snap = reg.get_snapshot(active_perms={"allow_input": True, "allow_shell": True})
    assert "platform" in snap and "unattended" in snap and "functions" in snap
    plat = collect_platform_readiness()
    assert plat["os"] in ("windows", "linux")

    keys = {item["key"]: item for item in snap["functions"]}
    assert "unattended_access" in keys
    assert "remote_shell_policy" in keys
    assert "Bloqueado" in keys["remote_shell_policy"]["status"]


# =============================================================================
# 4. Rendezvous v3.4.0 — Owner Proof (409), Heartbeat (900s TTL) & Resolve Meta
# =============================================================================

def test_rendezvous_v34_unattended_owner_proof_heartbeat_and_since_index():
    http_p, stun_p = _free_tcp_and_udp_ports()
    stop_srv = threading.Event()
    srv = DavRendezvousServer(host="127.0.0.1", http_port=http_p, stun_port=stun_p)

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _runner():
            task = asyncio.create_task(srv.start())
            while not stop_srv.is_set():
                await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        try:
            loop.run_until_complete(_runner())
        finally:
            loop.close()

    threading.Thread(target=_run, daemon=True).start()
    time.sleep(0.4)
    base = f"http://127.0.0.1:{http_p}"

    try:
        host_id = "482917304"
        salt = os.urandom(16)
        key = derive_unattended_pake_key("HostSecret#2026", host_id, salt)
        proof = compute_owner_proof(host_id, salt, key)

        # 1. Registro inicial em modo unattended
        code, body = _http_json(
            f"{base}/p2p/register",
            method="POST",
            payload={
                "pin": host_id,
                "local_ip": "127.0.0.1",
                "local_port": 19001,
                "public_port": 19001,
                "node_name": "Host-Unattended",
                "mode": "unattended",
                "owner_proof": proof,
                "auth_salt": salt.hex(),
            },
        )
        assert code == 200
        assert body["ttl_sec"] == UNATTENDED_TTL_SEC == 900

        # 2. Tentativa de sequestro do mesmo Host ID com owner_proof incorreto -> 409
        c_hijack, _ = _http_json(
            f"{base}/p2p/register",
            method="POST",
            payload={
                "pin": host_id,
                "local_ip": "127.0.0.2",
                "local_port": 19002,
                "mode": "unattended",
                "owner_proof": "0" * 64,
                "auth_salt": salt.hex(),
            },
        )
        assert c_hijack == 409

        # 3. Renovacao legitima com mesmo owner_proof -> 200
        c_renew, b_renew = _http_json(
            f"{base}/p2p/register",
            method="POST",
            payload={
                "pin": host_id,
                "local_ip": "127.0.0.1",
                "local_port": 19001,
                "mode": "unattended",
                "owner_proof": proof,
                "auth_salt": salt.hex(),
            },
        )
        assert c_renew == 200
        reg_token = b_renew["token"]

        # 4. Heartbeat validando token de sessao (rejeita token invalido com 403)
        c_hb_bad, _ = _http_json(
            f"{base}/p2p/heartbeat",
            method="POST",
            payload={"pin": host_id, "token": "f" * 32},
        )
        assert c_hb_bad == 403

        c_hb_ok, b_hb = _http_json(
            f"{base}/p2p/heartbeat",
            method="POST",
            payload={"pin": host_id, "token": reg_token},
        )
        assert c_hb_ok == 200 and b_hb["ttl_sec"] == UNATTENDED_TTL_SEC

        # 5. Resolve v5.3 rejeitado em unattended (HTTP 426); v5.4 expoe mode e auth_salt sem vazar owner_proof
        c_res_legacy, _ = _http_json(
            f"{base}/p2p/resolve",
            method="POST",
            payload={"pin": host_id, "local_ip": "127.0.0.1", "local_port": 19011, "node_name": "Peer-Legacy", "client_version": "5.3.0"},
        )
        assert c_res_legacy == 426

        c_res1, b_res1 = _http_json(
            f"{base}/p2p/resolve",
            method="POST",
            payload={"pin": host_id, "local_ip": "127.0.0.1", "local_port": 19011, "node_name": "Peer-A", "client_version": "5.4.0"},
        )
        assert c_res1 == 200
        assert b_res1["mode"] == "unattended"
        assert b_res1["auth_salt"] == salt.hex()
        assert "owner_proof" not in json.dumps(b_res1)

        # 6. Polling incremental com since_index permitindo reconexao imediata
        c_ev1, b_ev1 = _http_json(
            f"{base}/p2p/poll",
            method="POST",
            payload={"pin": host_id, "token": reg_token, "since_index": 0},
        )
        assert c_ev1 == 200 and len(b_ev1["peers"]) == 1
        next_cursor = b_ev1["next_index"]

        c_res2, _ = _http_json(
            f"{base}/p2p/resolve",
            method="POST",
            payload={"pin": host_id, "local_ip": "127.0.0.1", "local_port": 19012, "node_name": "Peer-B", "client_version": "5.4.0"},
        )
        assert c_res2 == 200
        c_ev2, b_ev2 = _http_json(
            f"{base}/p2p/poll",
            method="POST",
            payload={"pin": host_id, "token": reg_token, "since_index": next_cursor},
        )
        assert c_ev2 == 200 and len(b_ev2["peers"]) == 1
        assert b_ev2["peers"][0]["node_name"] == "Peer-B"

        # 7. Cliente Python P2PChannelClient registra e resolve modo unattended ponta a ponta
        from src.dav.modules.transport_p2p.signaling_client import P2PChannelClient

        host_id_cli = "591823047"
        salt_cli = os.urandom(16)
        key_cli = derive_unattended_pake_key("ClientSdk#2026", host_id_cli, salt_cli)
        proof_cli = compute_owner_proof(host_id_cli, salt_cli, key_cli)
        tx_cli = P2PChannelClient(rendezvous_host="127.0.0.1", http_port=http_p, stun_port=stun_p)
        rx_cli = P2PChannelClient(rendezvous_host="127.0.0.1", http_port=http_p, stun_port=stun_p)
        try:
            ep_info = {"local_ip": "127.0.0.1", "local_port": 19155, "public_port": 19155, "nat_type": "cone", "candidates": [("127.0.0.1", 19155, "lan")]}
            reg_cli = tx_cli.register_as_sender(
                host_id_cli,
                19155,
                node_name="Host-SDK",
                endpoint_info=ep_info,
                mode="unattended",
                owner_proof=proof_cli,
                auth_salt=salt_cli.hex(),
                auto_keepalive=False,
            )
            assert reg_cli is not None and reg_cli.get("mode") == "unattended"
            rx_ep = {"local_ip": "127.0.0.1", "local_port": 19156, "public_port": 19156, "nat_type": "cone", "candidates": [("127.0.0.1", 19156, "lan")]}
            res_cli = rx_cli.resolve_receiver_target(host_id_cli, 19156, node_name="Client-SDK", endpoint_info=rx_ep)
            assert res_cli is not None
            assert res_cli.get("mode") == "unattended"
            assert res_cli.get("auth_salt") == salt_cli.hex()
        finally:
            tx_cli.stop()
            rx_cli.stop()
    finally:
        stop_srv.set()


# =============================================================================
# 5. Sonda Direta MAGIC_SALT + E2E Unattended (Standby 0% -> 2 Peers -> PEER_BYE)
# =============================================================================

class _CountingStandbyCapturer:
    def __init__(self, width: int = 320, height: int = 240, fps: int = 30):
        self.width = width
        self.height = height
        self.fps = fps
        self.starts = 0
        self.closes = 0
        self.grabs = 0
        self._active = False

    def start(self) -> bool:
        self.starts += 1
        self._active = True
        return True

    def stop(self):
        self._active = False

    def grab_into(self, out_buf: np.ndarray) -> bool:
        if not self._active:
            return False
        self.grabs += 1
        out_buf[:, :, 0] = (self.grabs * 11) % 250
        out_buf[:, :, 1] = 120
        out_buf[:, :, 2] = 180
        return True

    def close(self):
        self.closes += 1
        self._active = False


def test_direct_salt_probe_and_e2e_unattended_multi_peer_standby():
    # Valida formato binario do probe antes de abrir sockets
    raw_rsp = build_salt_probe_response("unattended", "482917304", "aa" * 16)
    parsed = parse_salt_probe_response(raw_rsp)
    assert parsed == {"mode": "unattended", "host_id": "482917304", "auth_salt": "aa" * 16}

    sock_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock_rx1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock_rx2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock_tx.bind(("127.0.0.1", 0))
    sock_rx1.bind(("127.0.0.1", 0))
    sock_rx2.bind(("127.0.0.1", 0))
    tx_port = sock_tx.getsockname()[1]

    host_id = "482917304"
    salt = os.urandom(16)
    secret_hex = derive_unattended_pake_key("MultiPeer#2026!", host_id, salt).hex()

    cap = _CountingStandbyCapturer(width=320, height=240, fps=30)
    enc = VideoEncoder(codec_type="jpeg", width=320, height=240, fps=30, bitrate_kbps=2000)
    dec1 = VideoDecoder()
    dec2 = VideoDecoder()

    rx1_frames = []
    rx2_frames = []
    sender_events = []

    sender = SenderWorker(
        sock=sock_tx,
        capturer=cap,
        encoder=enc,
        pin=secret_hex,
        target_ip="",
        target_port=0,
        auth_mode="unattended",
        host_id=host_id,
        auth_salt_hex=salt.hex(),
        initial_permissions={"allow_input": True, "allow_gamepad": True, "allow_shell": True},
        unattended_perms={"allow_input": True, "allow_gamepad": True, "allow_shell": True},
        standby_capture=True,
        on_remote_event=lambda kind, pl: sender_events.append((kind, pl)),
    )

    rx1 = ReceiverWorker(
        sock=sock_rx1,
        decoder=dec1,
        pin=secret_hex,
        candidates=[("127.0.0.1", tx_port, "lan")],
        on_frame=rx1_frames.append,
        enable_gamepad_capture=False,
    )
    rx2 = ReceiverWorker(
        sock=sock_rx2,
        decoder=dec2,
        pin=secret_hex,
        candidates=[("127.0.0.1", tx_port, "lan")],
        on_frame=rx2_frames.append,
        enable_gamepad_capture=False,
    )

    try:
        sender.start()
        # 1. Standby 0% GPU: nenhum capturer iniciado sem peers conectados
        time.sleep(0.25)
        assert cap.starts == 0 and cap.grabs == 0

        # 2. Sonda direta autenticada DAV_SALT_REQ1 (sem expected_host_id nao vaza nada!)
        assert query_direct_endpoint_mode("127.0.0.1", tx_port, timeout_sec=0.3) is None
        meta = query_direct_endpoint_mode("127.0.0.1", tx_port, timeout_sec=1.0, expected_host_id=host_id)
        assert meta is not None
        assert meta["mode"] == "unattended"
        assert meta["host_id"] == host_id
        assert meta["auth_salt"] == salt.hex()
        assert cap.starts == 0

        # 3. Primeiro cliente autenticado via Scrypt+PAKE aciona captura sob demanda e bloqueia allow_shell
        rx1.start()
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline and len(rx1_frames) < 3:
            time.sleep(0.03)
        assert len(rx1_frames) >= 3
        assert cap.starts >= 1
        assert sender.security_gate.permissions.allow_shell is False

        # 4. Segundo cliente simultaneo com mesma senha do servidor entra na sessao concorrente
        rx2.start()
        deadline2 = time.monotonic() + 3.5
        while time.monotonic() < deadline2 and len(rx2_frames) < 3:
            time.sleep(0.03)
        assert len(rx2_frames) >= 3

        # 5. Primeiro cliente desconecta (PEER_BYE); Peer 2 e promovido e continua recebendo
        rx1.stop()
        count_before = len(rx2_frames)
        deadline3 = time.monotonic() + 2.5
        while time.monotonic() < deadline3 and len(rx2_frames) < count_before + 3:
            time.sleep(0.03)
        assert len(rx2_frames) >= count_before + 3

        # 6. Segundo cliente desconecta -> retorno ao modo Standby 0% GPU
        rx2.stop()
        deadline4 = time.monotonic() + 2.5
        while time.monotonic() < deadline4 and (
            cap._active
            or cap.closes < 1
            or not any(
                int(pl.get("remaining_peers", -1)) == 0 for k, pl in sender_events if k == "peer_disconnected"
            )
        ):
            time.sleep(0.03)
        disconnect_events = [pl for k, pl in sender_events if k == "peer_disconnected"]
        assert any(int(pl.get("remaining_peers", -1)) == 0 for pl in disconnect_events)
        assert cap._active is False and cap.closes >= 1
    finally:
        rx1.stop()
        rx2.stop()
        sender.stop()


# =============================================================================
# 6. CLI --tray Fail-Closed e Glass UI / Tray Headless
# =============================================================================

def test_gui_tray_cli_unconfigured_does_not_enable_unattended_streaming(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["DAV_HEADLESS_SYNTHETIC"] = "1"
    env["HOME"] = str(tmp_path)
    env["LOCALAPPDATA"] = str(tmp_path)

    res = subprocess.run(
        [sys.executable, str(root / "scripts" / "gui_app.py"), "--tray", "--self-check"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert res.returncode == 0
    combined = res.stdout + res.stderr
    assert "DAV_SELF_CHECK_OK" in combined
    assert "--tray ignorado" in combined


def test_unattended_dialogs_troubleshoot_and_tray_window_headless(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DAV_HEADLESS_SYNTHETIC", "1")
    from src.ui.glass.security_ui import (
        UnattendedConfigDialog,
        UnattendedPasswordPromptDialog,
    )
    from src.ui.glass.sheets import SettingsSheet
    from src.ui.main_window import DavMainWindow
    from src.ui.qt_compat import QApplication
    from src.ui.views.troubleshoot_view import TroubleshootView

    app = QApplication.instance() or QApplication([])
    store = UnattendedConfigStore(base_dir=tmp_path / "ui_vault")
    st = store.configure_password("Interface#2026!", enable=True, background_tray=True)
    snap = FunctionRegistry(store=store).get_snapshot()

    dlg = UnattendedConfigDialog(status=st, readiness=snap["platform"])
    pwd_dlg = UnattendedPasswordPromptDialog("ID Fixo 123456789")
    view = TroubleshootView()
    sheet = SettingsSheet("127.0.0.1", 9000, 9000, "123456", "Test", "5.4.0")
    win = DavMainWindow()
    dlg_first = UnattendedConfigDialog(
        status=UnattendedConfigStore(base_dir=tmp_path / "ui_persist_vault").get_public_status(),
        readiness=snap["platform"],
    )
    dlg_reopen = None
    try:
        vals = dlg.get_values()
        assert vals["permissions"]["allow_shell"] is False

        # Verifica envio com Enter / validacao minima de 8 caracteres e persistencia real ao reabrir
        dlg_first.txt_password.setText("1234567")
        dlg_first.txt_confirm.setText("1234567")
        dlg_first.accept()
        assert not dlg_first.lbl_error.isHidden()
        assert "no minimo 8" in dlg_first.lbl_error.text()

        dlg_first.txt_password.setText("Senha8Ch")
        dlg_first.txt_confirm.setText("Senha8Ch")
        dlg_first.chk_tray.setChecked(True)
        dlg_first.chk_files.setChecked(True)
        dlg_first.accept()
        assert dlg_first.result() == dlg_first.DialogCode.Accepted
        vals_first = dlg_first.get_values()

        persist_store = UnattendedConfigStore(base_dir=tmp_path / "ui_persist_vault")
        persist_store.configure_password(
            new_password=str(vals_first["password"]),
            allowed_functions=dict(vals_first["permissions"]),
            enable=bool(vals_first["enabled"]),
            background_tray=bool(vals_first["background_tray"]),
            autostart_tray=bool(vals_first["autostart_tray"]),
        )
        reloaded_store = UnattendedConfigStore(base_dir=tmp_path / "ui_persist_vault")
        reloaded_st = reloaded_store.get_public_status()
        assert reloaded_st["enabled"] is True
        assert reloaded_st["has_password"] is True
        assert reloaded_st["background_tray"] is True
        assert reloaded_st["permissions"]["allow_files"] is True
        assert reloaded_store.load_unattended_secret() is not None

        dlg_reopen = UnattendedConfigDialog(status=reloaded_st, readiness=snap["platform"])
        assert dlg_reopen.chk_enabled.isChecked() is True
        assert dlg_reopen.chk_tray.isChecked() is True
        assert dlg_reopen.chk_files.isChecked() is True
        dlg_reopen.chk_files.setChecked(False)
        dlg_reopen.accept()
        assert dlg_reopen.result() == dlg_reopen.DialogCode.Accepted

        pwd_dlg.txt_password.setText("Segredo123")
        assert pwd_dlg.get_password() == "Segredo123"

        view.set_subview(1)
        view.set_subview(2)
        view.refresh_function_registry(FunctionRegistry(store=store))
        assert view.tbl_registry.rowCount() >= 5

        sheet.update_unattended_status(st, readiness=snap["platform"])
        assert st["host_id"] in sheet.lbl_unattended_host_id.text()

        # Simula fluxo de dialogo + fechamento para bandeja sem sair da aplicacao
        from src.ui.qt_compat import QSystemTrayIcon

        win.unattended_store = UnattendedConfigStore(base_dir=tmp_path / "win_tray_vault")
        monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
        tray_dummy = type("_DummyTray", (), {"isVisible": lambda self: True, "show": lambda self: None, "setToolTip": lambda self, t: None, "showMessage": lambda *a, **kw: None})()
        win._tray_icon = tray_dummy
        win.unattended_store.configure_password("Senha8Ch", enable=True, background_tray=True)
        win._force_quit = False
        assert win._should_minimize_to_tray_on_close() is True

        from PySide6.QtGui import QCloseEvent
        ev = QCloseEvent()
        win.show()
        win.closeEvent(ev)
        assert ev.isAccepted() is False
        assert win.isVisible() is False

        win._force_quit = True
        ev2 = QCloseEvent()
        win.closeEvent(ev2)
        assert ev2.isAccepted() is True
        app.processEvents()
    finally:
        win._tray_icon = None
        for w in (dlg, dlg_first, dlg_reopen, pwd_dlg, view, sheet, win):
            if w is not None:
                w.close()
                w.deleteLater()
        app.processEvents()
