# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Gerenciador Multiplataforma de Inicializacao Automatica na Bandeja (`--tray`) — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

- Windows 10/11: HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\DA-V
  utilizando `<caminho>\\DA-V.exe --tray` ou `<pythonw.exe> gui_app.py --tray`.
- Linux (Arch PKGBUILD / KDE Plasma 6 SNI / ELF / Fonte): ~/.config/autostart/dav-tray.desktop
  com `X-KDE-autostart-after=panel` e selecao automatica do executavel/wrapper canonico.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
from typing import Optional

_WIN_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_WIN_VALUE_NAME = "DA-V"


def resolve_tray_launch_command(
    proj_root: Optional[Path] = None,
    platform_name: Optional[str] = None,
) -> str:
    """Resolve a linha de comando canonica para iniciar o DA-V em modo `--tray`."""
    plat = platform_name or sys.platform
    root = Path(proj_root) if proj_root is not None else Path(__file__).resolve().parents[4]

    if plat == "win32":
        if getattr(sys, "frozen", False):
            return f'"{os.path.abspath(sys.executable)}" --tray'
        for rel_dir in (("Programs", "DA-V"), ("DA-V",)):
            installed_exe = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")).joinpath(
                *rel_dir, "DA-V.exe"
            )
            if installed_exe.is_file():
                return f'"{installed_exe}" --tray'
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        runner = str(pyw if pyw.is_file() else exe)
        gui_script = root / "scripts" / "gui_app.py"
        return f'"{runner}" "{gui_script}" --tray'

    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --tray'

    user_elf = Path.home() / ".local" / "share" / "dav" / "DA-V"
    if user_elf.is_file() and os.access(user_elf, os.X_OK):
        return f'"{user_elf}" --tray'

    pkg_bin = shutil.which("dav") or ("/usr/bin/dav" if os.path.exists("/usr/bin/dav") else None)
    if pkg_bin:
        return f'"{pkg_bin}" --tray'

    launch_sh = root / "launch_dav.sh"
    if launch_sh.is_file():
        return f'"{launch_sh}" --tray'

    gui_script = root / "scripts" / "gui_app.py"
    return f'"{sys.executable}" "{gui_script}" --tray'


def get_linux_autostart_file(xdg_config_home: Optional[Path] = None) -> Path:
    cfg = xdg_config_home or Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return cfg / "autostart" / "dav-tray.desktop"


def is_autostart_enabled(
    platform_name: Optional[str] = None,
    xdg_config_home: Optional[Path] = None,
) -> bool:
    plat = platform_name or sys.platform
    if plat == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, _WIN_VALUE_NAME)
                return bool(str(val).strip())
        except Exception:
            return False
    return get_linux_autostart_file(xdg_config_home=xdg_config_home).is_file()


def set_autostart_enabled(
    enabled: bool,
    proj_root: Optional[Path] = None,
    platform_name: Optional[str] = None,
    xdg_config_home: Optional[Path] = None,
) -> bool:
    """Ativa ou remove a inicializacao automatica na bandeja para Windows ou Linux."""
    plat = platform_name or sys.platform
    if plat == "win32":
        try:
            import winreg

            if enabled:
                cmd = resolve_tray_launch_command(proj_root=proj_root, platform_name="win32")
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY) as k:
                    winreg.SetValueEx(k, _WIN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY, 0, winreg.KEY_SET_VALUE) as k:
                        winreg.DeleteValue(k, _WIN_VALUE_NAME)
                except FileNotFoundError:
                    pass
            return True
        except Exception:
            return False

    desktop_file = get_linux_autostart_file(xdg_config_home=xdg_config_home)
    if not enabled:
        try:
            if desktop_file.is_file():
                desktop_file.unlink()
            return True
        except OSError:
            return False

    exec_cmd = resolve_tray_launch_command(proj_root=proj_root, platform_name="linux")
    root_dir = Path(proj_root) if proj_root is not None else Path(__file__).resolve().parents[4]
    content = f"""[Desktop Entry]
Type=Application
Version=1.0
Name=DA-V (Segundo Plano)
GenericName=Acesso Não Supervisionado e Streaming P2P
Comment=Inicia o DA-V em standby na bandeja do sistema
Exec={exec_cmd}
Path={root_dir}
Icon=dav
Terminal=false
Categories=AudioVideo;Network;RemoteAccess;
StartupWMClass=dav
X-GNOME-Autostart-enabled=true
X-KDE-autostart-after=panel
"""
    try:
        desktop_file.parent.mkdir(parents=True, exist_ok=True)
        desktop_file.write_text(content, encoding="utf-8")
        try:
            os.chmod(desktop_file, 0o755)
        except OSError:
            pass
        return True
    except OSError:
        return False
