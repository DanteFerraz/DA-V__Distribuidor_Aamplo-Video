#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
DA-V — Distribuidor Amplo de Vídeo (Desktop Launcher)
Autor: Dante Ferraz (MonoTech)

Ponto de entrada da interface gráfica desktop construída sobre PySide6 (Qt).
Configura afinidade de SO, timer de alta precisão (1ms), prioridade de processo
e formatação de superfície gráfica sem bloqueio de VSync antes de inicializar a janela.
"""

import sys
import os
import argparse
import multiprocessing


def _configure_os_realtime_priority():
    """Eleva prioridade de escalonamento e reduz granularidade do timer do SO para 1ms."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            ctypes.windll.winmm.timeBeginPeriod(1)
            _k32 = ctypes.windll.kernel32
            _k32.GetCurrentProcessId.restype = wintypes.DWORD
            _k32.OpenProcess.restype = wintypes.HANDLE
            _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            _k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            _k32.SetPriorityClass.restype = wintypes.BOOL
            _k32.CloseHandle.argtypes = [wintypes.HANDLE]
            _k32.CloseHandle.restype = wintypes.BOOL
            _pid = _k32.GetCurrentProcessId()
            _h = _k32.OpenProcess(0x1F0FFF, False, _pid)
            if _h:
                _k32.SetPriorityClass(_h, 0x8000)  # ABOVE_NORMAL_PRIORITY_CLASS
                _k32.CloseHandle(_h)

            _u32 = ctypes.windll.user32
            _h_desk = _u32.OpenDesktopW("Default", 0, False, 0x01FF)
            if _h_desk:
                _u32.SetThreadDesktop(_h_desk)
        except Exception:
            pass
    else:
        try:
            os.nice(-10)
        except Exception:
            pass

    try:
        sys.setswitchinterval(0.001)
    except Exception:
        pass


if getattr(sys, "frozen", False):
    PROJECT_ROOT = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
else:
    PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def main():
    if "--elevated-input-broker" in sys.argv:
        from src.dav.modules.remote_desktop.elevation import run_elevated_broker_cli

        sys.exit(run_elevated_broker_cli(sys.argv[1:]))

    if "--apply-linux-setup" in sys.argv:
        from src.dav.kernel.linux_platform import _cli_main as _linux_setup_cli

        filtered = [a for a in sys.argv[1:] if a != "--apply-linux-setup"]
        sys.exit(_linux_setup_cli(["--apply-host-setup", *filtered]))

    if "--ctl" in sys.argv:
        idx = sys.argv.index("--ctl")
        ctl_cmd = sys.argv[idx + 1] if (idx + 1) < len(sys.argv) else ""
        from src.ui.hotkey_manager import send_ctl_command

        ok, resp = send_ctl_command(ctl_cmd)
        import json as _json

        print(_json.dumps(resp, ensure_ascii=False))
        sys.exit(0 if ok else 1)

    _configure_os_realtime_priority()

    # Inicialização do Kernel MonoTech v4.0 e Descoberta de Módulos
    from src.dav.kernel.registry import ModuleRegistry
    kernel_registry = ModuleRegistry()
    kernel_registry.discover()
    kernel_registry.startup_all()

    from src.ui.qt_compat import QApplication
    from src.ui.main_window import DavMainWindow

    import re as _re

    parser = argparse.ArgumentParser(description="DA-V Video Hub")
    parser.add_argument("--port", type=int, default=None, help="Porta UDP padrao para escuta do receptor")
    parser.add_argument("--target-port", type=int, default=None, help="Porta UDP alvo padrao para o transmissor")
    parser.add_argument("--auto-recv", action="store_true", help="Inicia automaticamente o receptor ao abrir")
    parser.add_argument("--auto-send", action="store_true", help="Inicia automaticamente a transmissao em loopback (somente dev/CI)")
    parser.add_argument("--monitor", type=int, default=1, help="Indice do monitor de origem (0=Mon1, 1=Mon2)")
    parser.add_argument("--pin", type=str, default=None, help="PIN de autenticacao compartilhado")
    parser.add_argument("--self-check", action="store_true", help="Valida inicializacao do binario empacotado e encerra")
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Inicia na bandeja em standby (somente quando acesso nao supervisionado estiver configurado)",
    )
    parser.add_argument("--uri", type=str, default=None, help="URI de convite direto (ex: dav://connect/415-759)")
    parser.add_argument("uri_pos", nargs="?", default=None, help="URI posicional de convite direto")
    args, _ = parser.parse_known_args()

    # Blindagem Anti-RAT (CRIT-06): bloqueia inicio nao assistido de compartilhamento em binarios empacotados
    auto_send_allowed = bool(args.auto_send) and (not getattr(sys, "frozen", False))
    if args.auto_send and getattr(sys, "frozen", False):
        print("[Seguranca] --auto-send e bloqueado em distribuicoes empacotadas para impedir compartilhamento nao assistido.")

    start_in_tray = False
    if args.tray:
        try:
            from src.dav.modules.remote_desktop.unattended_store import UnattendedConfigStore
            if UnattendedConfigStore().load_unattended_secret() is not None:
                start_in_tray = True
            else:
                print("[Seguranca] --tray ignorado: acesso nao supervisionado nao esta configurado ou ativo.")
        except Exception as _tray_exc:
            print(f"[Seguranca] --tray ignorado ({_tray_exc}).")
            start_in_tray = False

    raw_uri = (args.uri or args.uri_pos or "").strip()
    pin_arg = args.pin
    auto_recv_arg = args.auto_recv
    p2p_uri_mode = False
    _uri_re = _re.compile(
        r"^dav://(?:connect/([0-9A-Za-z-]{4,16})|\[[0-9a-fA-F:]+\]:[0-9]{1,5}/([0-9A-Za-z-]{4,16})|([0-9A-Za-z-]{6,12}))/?$"
    )
    if raw_uri:
        m_uri = _uri_re.match(raw_uri)
        if m_uri:
            extracted_pin = next((g for g in m_uri.groups() if g), "")
            if extracted_pin:
                pin_arg = extracted_pin
                auto_recv_arg = True
                p2p_uri_mode = True

    try:
        from PySide6.QtGui import QSurfaceFormat
        fmt = QSurfaceFormat()
        fmt.setSwapInterval(0)  # Immediate unbuffered presentation without VSync coalescence
        QSurfaceFormat.setDefaultFormat(fmt)
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MonoTech.DAV.VideoHub")
        except Exception:
            pass

    app = QApplication(sys.argv)
    from src.ui.glass.qss import apply_glass_app_theme
    apply_glass_app_theme(app)
    app.setApplicationName("DA-V Video Hub")
    if sys.platform != "win32":
        try:
            app.setDesktopFileName("dav")
        except Exception:
            pass
    app.aboutToQuit.connect(kernel_registry.shutdown_all)

    try:
        from PySide6.QtGui import QIcon
        for icon_rel in (
            "installer/dav_icon.ico",
            "installer/dav_icon.png",
            "dav_icon.ico",
            "dav_icon.png",
            "design/blocks_components/DA-V.icon.ico",
            "design/blocks_components/DA-V.icon.png",
        ):
            icon_candidate = os.path.join(PROJECT_ROOT, icon_rel)
            if os.path.isfile(icon_candidate):
                app.setWindowIcon(QIcon(icon_candidate))
                break
    except Exception:
        pass

    window = DavMainWindow(
        custom_port=args.port,
        custom_target_port=args.target_port,
        auto_recv=auto_recv_arg,
        auto_send=auto_send_allowed,
        monitor_idx=args.monitor,
        custom_pin=pin_arg,
        p2p_uri_mode=p2p_uri_mode,
        start_in_tray=start_in_tray,
        kernel=kernel_registry,
    )

    if args.self_check:
        from src.ui.qt_compat import QTimer
        window._force_quit = True
        print("DAV_SELF_CHECK_OK")
        QTimer.singleShot(150, window.close)
        QTimer.singleShot(250, app.quit)

    if not start_in_tray or args.self_check:
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
