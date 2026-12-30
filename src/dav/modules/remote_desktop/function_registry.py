# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Registro Unificado de Funcoes, Politicas e Prontidao de Plataforma — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Centraliza para UI (`SettingsSheet` / `StatsSheet -> Registros`) e telemetria:
1. Catalogo de funcoes do DA-V e estado atual no perfil ativo / nao supervisionado;
2. Prontidao do sistema operacional em paridade Windows 10/11 & Linux (Arch Kernel 7.2 / KDE Plasma 6);
3. Inventario de modulos carregados no `ModuleRegistry`.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

from src.dav.kernel.linux_platform import (
    check_dav_firewall_ports,
    detect_linux_desktop_env,
    detect_linux_distro,
    inspect_uinput_status,
)
from src.dav.kernel.registry import ModuleRegistry
from src.dav.modules.remote_desktop.autostart import is_autostart_enabled
from src.dav.modules.remote_desktop.elevation import is_process_elevated
from src.dav.modules.remote_desktop.hotkey_config import HotkeyConfigStore
from src.dav.modules.remote_desktop.security_gate import is_remote_shell_policy_enabled
from src.dav.modules.remote_desktop.unattended_store import UnattendedConfigStore


@dataclass(frozen=True)
class FunctionDescriptor:
    key: str
    title: str
    category: str
    status: str
    summary: str
    requirement: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "key": self.key,
            "title": self.title,
            "category": self.category,
            "status": self.status,
            "summary": self.summary,
            "requirement": self.requirement,
        }


def _check_wayland_restore_token_saved() -> bool:
    restore_file = Path.home() / ".local" / "share" / "dav" / "wayland_portal_restore.json"
    if not restore_file.is_file():
        return False
    try:
        import json

        data = json.loads(restore_file.read_text(encoding="utf-8"))
        return bool(isinstance(data, dict) and any(str(v).strip() for v in data.values()))
    except Exception:
        return False


def collect_platform_readiness() -> Dict[str, Any]:
    """Coleta diagnostico objetivo do ambiente Windows ou Linux para o Registro de Funcoes."""
    if sys.platform == "win32":
        has_wgc = False
        try:
            import windows_capture  # noqa: F401
            has_wgc = True
        except Exception:
            has_wgc = False

        vigem_ok = False
        try:
            from src.dav.modules.universal_input.vigem_ctypes import is_vigem_bus_ready

            vigem_ok = bool(is_vigem_bus_ready())
        except Exception:
            vigem_ok = False

        has_nv = shutil.which("nvidia-smi") is not None
        fw_open = False
        try:
            res = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule", "name=DA-V Video Streaming"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            fw_open = res.returncode == 0
        except Exception:
            fw_open = False

        return {
            "os": "windows",
            "display_backend": "WGC Direct3D 11" if has_wgc else "GDI / MSS Fallback",
            "encoder": "NVENC + libx264" if has_nv else "libx264 AVX2",
            "gamepad_driver": "ViGEmBus OK" if vigem_ok else "ViGEmBus Pendente",
            "gamepad_ready": vigem_ok,
            "input_privilege": "UAC Ativo" if is_process_elevated() else "Usuario Padrao",
            "secret_store": "Windows DPAPI (CryptProtectData)",
            "firewall": "Defender UDP OK" if fw_open else "Regra Pendente",
            "firewall_ok": fw_open,
            "wayland_restore_saved": True,
            "autostart_enabled": is_autostart_enabled(),
        }

    distro = detect_linux_distro()
    desktop = detect_linux_desktop_env()
    uinfo = inspect_uinput_status()
    fw_backend, fw_ok, fw_msg = check_dav_firewall_ports()
    has_nv = shutil.which("nvidia-smi") is not None
    restore_ok = _check_wayland_restore_token_saved() if desktop.session_type == "wayland" else True

    return {
        "os": "linux",
        "distro": f"{distro.pretty_name} ({distro.family})",
        "display_backend": f"{desktop.session_type.upper()} ({desktop.compositor.upper()})",
        "session_type": desktop.session_type,
        "compositor": desktop.compositor,
        "encoder": "NVENC + libx264" if has_nv else "libx264 AVX2",
        "gamepad_driver": "/dev/uinput OK" if uinfo["writable"] else f"/dev/uinput ({uinfo['status']})",
        "gamepad_ready": bool(uinfo["writable"]),
        "input_privilege": "uinput / uaccess ativo" if is_process_elevated() else "Usuario Padrao (Portal/XTest)",
        "secret_store": "AEAD Machine-Bound (0600)",
        "firewall": fw_msg if fw_ok else f"{fw_backend}: porta UDP pendente",
        "firewall_ok": fw_ok,
        "wayland_restore_saved": restore_ok,
        "autostart_enabled": is_autostart_enabled(),
    }


class FunctionRegistry:
    """Visao consolidada de Funcoes Ativas, Prontidao de Plataforma e Modulos MonoTech."""

    def __init__(
        self,
        store: Optional[UnattendedConfigStore] = None,
        module_registry: Optional[ModuleRegistry] = None,
    ):
        self.store = store or UnattendedConfigStore()
        self.module_registry = module_registry

    def get_snapshot(self, active_perms: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        unatt_status = self.store.get_public_status()
        plat = collect_platform_readiness()
        perms = active_perms or {}
        u_perms = unatt_status.get("permissions", {})
        unatt_enabled = bool(unatt_status.get("enabled"))
        shell_env = is_remote_shell_policy_enabled()
        hk_cfg = HotkeyConfigStore().load()
        kb_active = bool(perms.get("allow_keyboard", perms.get("allow_input", False)))
        ms_active = bool(perms.get("allow_mouse", perms.get("allow_input", False)))
        u_kb = bool(u_perms.get("allow_keyboard", u_perms.get("allow_input", False)))
        u_ms = bool(u_perms.get("allow_mouse", u_perms.get("allow_input", False)))
        hk_backend_desc = (
            "Windows RegisterHotKey (thread dedicada 0% CPU)"
            if plat.get("os") == "windows"
            else (
                "Wayland Portal GlobalShortcuts + IPC HMAC (--ctl)"
                if plat.get("session_type") == "wayland"
                else "Linux X11 XGrabKey (thread dedicada 0% CPU) + IPC HMAC"
            )
        )

        functions: List[FunctionDescriptor] = [
            FunctionDescriptor(
                key="stream_video",
                title="Transmissao de Video P2P (60-120 FPS)",
                category="Midia",
                status="Ativo",
                summary=f"Backend: {plat['display_backend']} · Codec: {plat['encoder']}",
                requirement="WGC/DXGI (Windows) ou PipeWire/X11 (Linux)",
            ),
            FunctionDescriptor(
                key="stream_audio",
                title="Audio Loopback Stereo Opus (48 kHz)",
                category="Midia",
                status="Ativo",
                summary="WASAPI Loopback no Windows / PipeWire pw-record & parec no Linux",
                requirement="Dispositivo de audio ativo",
            ),
            FunctionDescriptor(
                key="unattended_access",
                title="Acesso Nao Supervisionado (ID Fixo + Senha Scrypt)",
                category="Conectividade",
                status="Habilitado" if unatt_enabled else "Desativado",
                summary=(
                    f"ID {unatt_status['host_id']} · Bandeja: "
                    f"{'Sim' if unatt_status.get('background_tray') else 'Nao'}"
                ),
                requirement=str(plat["secret_store"]),
            ),
            FunctionDescriptor(
                key="multipeer_session",
                title="Sessao Multi-Peer Concorrente (ate 8 P2P / 4 Relay)",
                category="Conectividade",
                status="Pronto",
                summary="Slots DAV_RLY3 unicast, pacing intercalado <= 2 ms e ActiveInputLease (800 ms)",
                requirement="Rendezvous v3.7+ e clientes DA-V >= 5.4",
            ),
            FunctionDescriptor(
                key="remote_keyboard",
                title="Controle de Teclado Remoto (HID + Unicode)",
                category="Interacao",
                status="Ativo na Sessao" if kb_active else (
                    "Pre-autorizado (Nao Sup.)" if (unatt_enabled and u_kb) else "Desativado"
                ),
                summary=f"Atalho Host: {hk_cfg.host_toggle_keyboard or 'Desativado'} · HotkeyInputGuard ativo",
                requirement=f"{plat['input_privilege']} (SendInput / uinput / Portal)",
            ),
            FunctionDescriptor(
                key="remote_mouse",
                title="Controle de Mouse Remoto (Absoluto / Relativo)",
                category="Interacao",
                status="Ativo na Sessao" if ms_active else (
                    "Pre-autorizado (Nao Sup.)" if (unatt_enabled and u_ms) else "Desativado"
                ),
                summary=f"Atalho Host: {hk_cfg.host_toggle_mouse or 'Desativado'} · Nivel: {plat['input_privilege']}",
                requirement="SendInput/Broker (Win) ou /dev/uinput / Portal (Linux)",
            ),
            FunctionDescriptor(
                key="global_hotkeys",
                title="Hotkeys Globais Singulares e IPC Local (--ctl)",
                category="Interacao",
                status="Habilitado" if hk_cfg.global_hotkeys_enabled else "Somente Foco Local",
                summary=hk_backend_desc,
                requirement="QLocalServer UserAccessOption + HMAC-SHA256",
            ),
            FunctionDescriptor(
                key="virtual_gamepad",
                title="Multi-Gamepad Virtual (ate 8 controles)",
                category="Interacao",
                status="Pronto" if plat["gamepad_ready"] else "Requer Driver/Permissao",
                summary=str(plat["gamepad_driver"]),
                requirement="ViGEmBus (Windows) ou regra udev /dev/uinput 1x (Linux)",
            ),
            FunctionDescriptor(
                key="file_transfer",
                title="Transferencia P2P de Arquivos (SHA-256)",
                category="Area de Trabalho",
                status="Pre-autorizado" if (perms.get("allow_files") or (unatt_enabled and u_perms.get("allow_files"))) else "Desabilitado",
                summary="Canal confiavel PT_WORKSPACE com quarentena anti-executavel",
                requirement="Autorizacao do Host",
            ),
            FunctionDescriptor(
                key="clipboard_sync",
                title="Sincronizacao de Area de Transferencia (Clipboard)",
                category="Area de Trabalho",
                status="Pre-autorizado" if (perms.get("allow_clipboard") or (unatt_enabled and u_perms.get("allow_clipboard"))) else "Desabilitado",
                summary="Texto UTF-8 deduplicado por SHA-256 (ate 2 MB)",
                requirement="Autorizacao do Host",
            ),
            FunctionDescriptor(
                key="remote_shell_policy",
                title="Politica de Shell Remoto Oculto (Anti-RAT)",
                category="Seguranca",
                status="Bloqueado (Padrao)" if not shell_env else "Permitido via DAV_ENABLE_REMOTE_SHELL",
                summary="Sempre bloqueado em sessoes nao supervisionadas e sob privilegio Admin",
                requirement="Invariante de seguranca CRIT-05",
            ),
        ]

        modules: List[Dict[str, Any]] = []
        reg = self.module_registry
        if reg is not None:
            try:
                for mod_name in reg.list_modules():
                    rec = reg.get_record(mod_name)
                    if rec is None:
                        continue
                    modules.append({
                        "name": rec.manifest.name,
                        "version": rec.manifest.version,
                        "started": bool(rec.started),
                        "healthy": bool(rec.healthy),
                        "description": rec.manifest.description,
                    })
            except Exception:
                modules = []

        return {
            "platform": plat,
            "unattended": unatt_status,
            "functions": [f.to_dict() for f in functions],
            "modules": modules,
        }
