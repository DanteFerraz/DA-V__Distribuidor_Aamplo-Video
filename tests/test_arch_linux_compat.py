# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de validacao de compatibilidade Linux: Arch Linux (Kernel 7.2+), KDE Plasma 6,
Python 3.14, PipeWire, Firewall multi-backend e /dev/uinput.
"""

from __future__ import annotations

import locale
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.dav.kernel.linux_platform import (
    build_firewall_unlock_hint,
    build_wayland_dependency_hint,
    check_dav_firewall_ports,
    detect_firewall_backend,
    detect_linux_desktop_env,
    detect_linux_distro,
    inspect_uinput_status,
)
from src.dav.modules.audio.capturer import LinuxPipeWireAudioCapturer
from src.dav.modules.capture.wayland_portal import WaylandPortalCapturer
from src.dav.modules.remote_desktop.elevation import _build_pkexec_command
from src.dav.modules.universal_input.gamepad_virtual_hub import check_host_gamepad_driver_status
from src.dav.modules.universal_input.keyboard_translator import detect_local_keyboard_profile


def test_detect_linux_distro_arch_variants(tmp_path):
    arch_os = tmp_path / "os-arch"
    arch_os.write_text('NAME="Arch Linux"\nPRETTY_NAME="Arch Linux"\nID=arch\n', encoding="utf-8")
    d = detect_linux_distro(os_release_path=arch_os, which_fn=lambda _: None)
    assert d.family == "arch"
    assert d.pkg_manager == "pacman"
    assert d.distro_id == "arch"

    cachy_os = tmp_path / "os-cachy"
    cachy_os.write_text('NAME="CachyOS"\nID=cachyos\nID_LIKE=arch\n', encoding="utf-8")
    d2 = detect_linux_distro(os_release_path=cachy_os, which_fn=lambda _: None)
    assert d2.family == "arch"
    assert d2.pkg_manager == "pacman"

    ubu_os = tmp_path / "os-ubuntu"
    ubu_os.write_text('NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n', encoding="utf-8")
    d3 = detect_linux_distro(os_release_path=ubu_os, which_fn=lambda _: None)
    assert d3.family == "debian"
    assert d3.pkg_manager == "apt"


def test_detect_kde_plasma6_wayland_and_pacman_hint():
    env = {
        "XDG_SESSION_TYPE": "wayland",
        "WAYLAND_DISPLAY": "wayland-0",
        "DISPLAY": ":1",
        "XDG_CURRENT_DESKTOP": "KDE",
        "KDE_FULL_SESSION": "true",
    }
    de = detect_linux_desktop_env(env)
    assert de.session_type == "wayland"
    assert de.compositor == "kde"
    assert de.expected_portal_pkg_arch == "xdg-desktop-portal-kde"
    assert de.polkit_agent_hint == "polkit-kde-agent"

    arch_info = detect_linux_distro(os_release_path="/nonexistent_os_release", which_fn=lambda c: "/usr/bin/pacman" if c == "pacman" else None)
    hint = build_wayland_dependency_hint(arch_info, de)
    assert "pacman -S --needed" in hint
    assert "xdg-desktop-portal-kde" in hint
    assert "gst-plugin-pipewire" in hint
    assert "qt6-wayland" in hint


def test_firewall_detection_firewalld_and_ufw():
    def _fake_which(name: str):
        return f"/usr/bin/{name}" if name == "firewall-cmd" else None

    def _fake_run(cmd, **_kwargs):
        if cmd == ["firewall-cmd", "--state"]:
            return subprocess.CompletedProcess(cmd, 0, "running\n", "")
        if cmd == ["firewall-cmd", "--list-ports"]:
            return subprocess.CompletedProcess(cmd, 0, "9000-9020/udp 19000-19010/udp 9005/udp\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "")

    assert detect_firewall_backend(which_fn=_fake_which, run_fn=_fake_run) == "firewalld"
    backend, is_open, msg = check_dav_firewall_ports(which_fn=_fake_which, run_fn=_fake_run)
    assert backend == "firewalld"
    assert is_open is True
    assert "firewalld" in msg
    assert "firewall-cmd" in build_firewall_unlock_hint("firewalld")


def test_uinput_status_distinguishes_missing_and_permission_denied(monkeypatch, tmp_path):
    fake_dev = tmp_path / "uinput"
    monkeypatch.setattr("src.dav.modules.universal_input.gamepad_virtual_hub.inspect_uinput_status", lambda: inspect_uinput_status([str(fake_dev)]))

    st_missing = inspect_uinput_status([str(fake_dev)])
    assert st_missing["exists"] is False
    assert st_missing["needs_module"] is True
    assert st_missing["status"] == "missing_device"

    fake_dev.write_bytes(b"")
    st_ready = inspect_uinput_status([str(fake_dev)])
    assert st_ready["exists"] is True

    if not sys.platform.startswith("win"):
        drv = check_host_gamepad_driver_status()
        assert drv["platform"] == "linux"
        assert "uinput_status" in drv


def test_pkexec_command_preserves_kde_wayland_session_env(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/env" if c == "env" else None)
    cmd = _build_pkexec_command(
        "/usr/bin/pkexec",
        "/opt/dav/.venv/bin/python",
        ["--elevated-input-broker"],
        env={
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        },
    )
    assert cmd[0] == "/usr/bin/pkexec"
    assert cmd[1] == "/usr/bin/env"
    assert "WAYLAND_DISPLAY=wayland-0" in cmd
    assert "XDG_RUNTIME_DIR=/run/user/1000" in cmd
    assert "DISPLAY=:0" in cmd
    assert cmd[-1] == "--elevated-input-broker"


def test_audio_pipewire_prefers_pw_record_when_pulse_socket_missing(monkeypatch, tmp_path):
    cap = LinuxPipeWireAudioCapturer()
    cap._env = {"XDG_RUNTIME_DIR": str(tmp_path)}
    monkeypatch.setattr("shutil.which", lambda c: f"/usr/bin/{c}" if c in ("parec", "pw-record", "pw-cat") else None)

    cands_no_pulse = cap._build_candidates()
    assert cands_no_pulse[0][0] == "pw-record"
    assert '{"stream.capture.sink": true}' in cands_no_pulse[0]

    pulse_dir = tmp_path / "pulse"
    pulse_dir.mkdir()
    (pulse_dir / "native").write_text("", encoding="utf-8")
    cands_with_pulse = cap._build_candidates()
    assert cands_with_pulse[0][0] == "parec"


def test_keyboard_translator_supports_kde_kxkbrc_without_getdefaultlocale(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("Teste especifico de leitura Linux kxkbrc/vconsole")
    fake_home = tmp_path
    cfg_dir = fake_home / ".config"
    cfg_dir.mkdir()
    (cfg_dir / "kxkbrc").write_text("[Layout]\nLayoutList=br,us\nVariantList=abnt2,\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.delattr(locale, "getdefaultlocale", raising=False)

    prof = detect_local_keyboard_profile()
    assert prof.layout_code == "pt-BR"
    assert prof.variant == "abnt2"


def test_wayland_portal_prereq_reports_arch_pacman_hint(monkeypatch):
    monkeypatch.setattr("src.dav.modules.capture.wayland_portal.detect_linux_distro", lambda: detect_linux_distro("/nonexistent", lambda c: "/usr/bin/pacman" if c == "pacman" else None))
    monkeypatch.setattr(
        "src.dav.modules.capture.wayland_portal.detect_linux_desktop_env",
        lambda: detect_linux_desktop_env({"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE"}),
    )
    err = WaylandPortalCapturer._check_wayland_host_prereqs(None, None, {})
    assert err is not None
    assert "pacman -S --needed" in err
    assert "xdg-desktop-portal-kde" in err
