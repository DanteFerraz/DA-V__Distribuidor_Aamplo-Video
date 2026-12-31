# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
DA-V — Janela Principal da Aplicacao (v4.1 Glass UI)
Autor: Dante Ferraz (MonoTech)

Shell principal de tela unica em vidro translucido sobre gradiente mint-teal:
- Pilula flutuante superior (Configuracoes | Troca de Modo | Telemetria/Estatisticas)
- Tela de entrada minima (Modo Espectador / Conectando... / Video em tela cheia / Modo Transmissor)
- Folhas sobrepostas translucidas com todos os controles avancados, TUPA, LAN e Diagnosticos
"""

import collections
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Optional, Tuple

from src.dav.kernel.contracts import (
    EVENT_AUTH_REJECTED,
    EVENT_CLIENT_KEYBOARD_PROFILE,
    EVENT_GAMEPAD_ROSTER_CHANGED,
    EVENT_GAMEPAD_RUMBLE_ACK,
    EVENT_HOST_CURSOR_STATE,
    EVENT_PEER_APPROVAL_REQUEST,
    EVENT_PEER_DISCONNECTED,
    EVENT_PEER_ROSTER_CHANGED,
    EVENT_REMOTE_CLIPBOARD,
    EVENT_REMOTE_FILE_STATUS,
    EVENT_REMOTE_INPUT_METRICS,
    EVENT_REMOTE_PERM_CHANGED,
    EVENT_REMOTE_SHELL_OUTPUT,
    EVENT_SECURITY_LOCKOUT,
    EVENT_UNATTENDED_PEER_CONNECTED,
)
from src.dav.kernel.registry import ModuleRegistry
from src.dav.modules.audio.service import AudioService
from src.dav.modules.remote_desktop.autostart import set_autostart_enabled
from src.dav.modules.remote_desktop.function_registry import FunctionRegistry
from src.dav.modules.remote_desktop.hotkey_config import HotkeyConfig, HotkeyConfigStore
from src.dav.modules.remote_desktop.unattended_store import (
    UnattendedConfigStore,
    UnattendedSecretBundle,
    derive_unattended_pake_key,
    sanitize_unattended_permissions,
)
from src.dav.modules.stream_engine.service import StreamEngineService
from src.dav.modules.telemetry.service import TelemetryService
from src.dav.modules.telemetry.tupa_checker import TupaMetricsSnapshot
from src.dav.modules.transport_p2p.blind_relay import normalize_pin
from src.dav.modules.transport_p2p.crypto_pake import generate_secure_pin
from src.dav.modules.transport_p2p.data_plane import query_direct_endpoint_mode
from src.dav.modules.transport_p2p.dualstack import (
    canonicalize_ip,
    format_endpoint_display,
    get_local_ipv6,
    is_valid_ip,
    parse_host_port,
    resolve_host_dualstack,
)
from src.dav.modules.transport_p2p.presence_agent import UnattendedPresenceAgent
from src.dav.modules.transport_p2p.service import TransportService
from src.dav.modules.transport_p2p.signaling_client import P2PChannelClient
from src.dav.modules.universal_input.service import UniversalInputService
from src.ui.audio_sink import DesktopAudioPlayer
from src.ui.bridge import DecodeWorker, EngineBridge, find_available_port
from src.ui.hotkey_manager import DavHotkeyManager, build_wayland_niri_snippet
from src.ui.glass import paint as glass_paint
from src.ui.glass import tokens as T
from src.ui.glass.nav_pill import FloatingNavPill
from src.ui.glass.security_ui import (
    HostApprovalDialog,
    HostSessionBanner,
    UnattendedConfigDialog,
    UnattendedPasswordPromptDialog,
    UriConnectConfirmDialog,
)
from src.ui.glass.sheets import SettingsSheet, StatsSheet
from src.ui.glass.views import (
    SenderHomePage,
    ViewerConnectingPage,
    ViewerIdlePage,
    parse_access_input,
)
from src.ui.glass.widgets import VideoOverlayControls
from src.ui.qt_compat import (
    QAction,
    QApplication,
    QEvent,
    QIcon,
    QKeySequence,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPainter,
    QShortcut,
    QStackedWidget,
    QStyle,
    QSystemTrayIcon,
    Qt,
    QTimer,
    QWidget,
    Signal,
    Slot,
)
from src.ui.widgets.canvas import VideoCanvasWidget

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _detect_engine_badge(is_native: bool) -> str:
    if is_native:
        return "Nativo C-ABI (dav_core)"
    os_tag = "Windows" if sys.platform == "win32" else f"Linux ({platform.machine()})"
    return f"SQP + FEC GF(2^8) + PAKE · {os_tag}"


def _is_valid_ipv4(ip_str: str) -> bool:
    parts = ip_str.split(".")
    return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


class DavMainWindow(QMainWindow):
    """Shell principal da interface desktop do DA-V no sistema visual vidro."""

    PAGE_VIEWER_IDLE = 0
    PAGE_VIEWER_CONN = 1
    PAGE_VIDEO = 2
    PAGE_SENDER = 3

    peers_updated_signal = Signal(list)
    tupa_metrics_signal = Signal(object)
    target_updated_signal = Signal(str, int, str)
    update_checked_signal = Signal(object, bool)
    remote_perms_signal = Signal(dict)
    remote_clipboard_signal = Signal(str)
    remote_file_signal = Signal(dict)
    remote_shell_signal = Signal(str)
    remote_metrics_signal = Signal(dict)
    gamepad_roster_signal = Signal(list)
    gamepad_rumble_ack_signal = Signal(dict)
    client_kb_profile_signal = Signal(dict)
    peer_approval_signal = Signal(dict)
    security_lockout_signal = Signal(dict)
    auth_rejected_signal = Signal(str)
    unattended_peer_connected_signal = Signal(dict)
    peer_disconnected_signal = Signal(dict)
    peer_roster_signal = Signal(list)
    presence_wake_signal = Signal(dict)
    presence_peer_bye_signal = Signal(dict)
    host_cursor_state_signal = Signal(bool)

    def __init__(
        self,
        custom_port: Optional[int] = None,
        custom_target_port: Optional[int] = None,
        auto_recv: bool = False,
        auto_send: bool = False,
        monitor_idx: int = 1,
        custom_pin: Optional[str] = None,
        p2p_uri_mode: bool = False,
        start_in_tray: bool = False,
        kernel: Optional[ModuleRegistry] = None,
        parent=None,
    ):
        super().__init__(parent)
        if kernel is None:
            kernel = ModuleRegistry()
            kernel.discover()
        self.kernel = kernel
        self.transport_service: TransportService = self.kernel.get_service("transport_p2p") or TransportService()
        self.audio_service: AudioService = self.kernel.get_service("audio") or AudioService()
        self.telemetry_service: TelemetryService = self.kernel.get_service("telemetry") or TelemetryService()
        self.universal_input_service: UniversalInputService = (
            self.kernel.get_service("universal_input") or UniversalInputService()
        )

        self.version_str = self._load_version()
        self.setWindowTitle(f"DA-V v{self.version_str} — Distribuidor Amplo de Vídeo")
        self._apply_window_icon()
        self.setMinimumSize(1120, 740)
        self.resize(1280, 740)

        self.local_ip = self.transport_service.get_local_ip()
        self.hostname = socket.gethostname()
        self.default_port = custom_port if custom_port else find_available_port(9000)
        self.target_default_port = custom_target_port if custom_target_port else (
            9002 if self.default_port == 9000 else 9000
        )

        if custom_pin:
            self.my_pin = custom_pin
        else:
            self.my_pin = generate_secure_pin()

        self.mode = "viewer"
        self.active_sheet: Optional[str] = None
        self.is_receiving = False
        self.is_sending = False
        self._waiting_first_frame = False
        self.cur_fps = 0.0
        self.cur_mbps = 0.0
        self.cur_lat = 0.0
        self.pkts_count = 0
        self.frames_count = 0
        self._last_rx_log_time = 0.0
        self._last_rx_log_frames = 0
        self._last_tx_log_time = 0.0
        self._last_tx_log_frames = 0
        self._tx_mbps_sum = 0.0
        self._tx_mbps_samples = 0
        self._active_p2p_client: Optional[P2PChannelClient] = None
        self._sender_session_epoch: int = 0
        self._active_peer_endpoint: Optional[tuple[str, int]] = None
        self._is_closing: bool = False
        self._admin_prompted_once: bool = False
        self._applying_remote_clipboard: bool = False
        self._client_gamepad_enabled: bool = False
        self._host_gamepad_count: int = 0
        self._approved_peer_count: int = 0
        self._approved_peer_label: str = ""
        self._pending_uri_target: Optional[str] = None
        self._force_quit: bool = False
        self._start_in_tray: bool = bool(start_in_tray)
        self._tray_icon: Optional[QSystemTrayIcon] = None
        self._tray_menu: Optional[QMenu] = None
        self._tray_action_standby: Optional[QAction] = None
        self._tray_action_toggle_kb: Optional[QAction] = None
        self._tray_action_toggle_ms: Optional[QAction] = None
        self._unattended_session_active: bool = False
        self._presence_agent: Optional[UnattendedPresenceAgent] = None
        self._approval_queue: collections.deque = collections.deque(maxlen=8)
        self._active_approval_dlg: Optional[HostApprovalDialog] = None
        self._pending_approval_ips: set = set()
        self.unattended_store = UnattendedConfigStore()
        self.hotkey_store = HotkeyConfigStore()
        self.hotkey_config: HotkeyConfig = self.hotkey_store.load()
        self.hotkey_manager: Optional[DavHotkeyManager] = None
        self.function_registry = FunctionRegistry(
            store=self.unattended_store,
            module_registry=self.kernel,
        )

        self._active_route_mode: str = ""
        self._clean_view_enabled: bool = False
        self._hud_visible_before_clean_view: bool = True

        self._conn_hint_timer = QTimer(self)
        self._conn_hint_timer.setSingleShot(True)
        self._conn_hint_timer.timeout.connect(self._on_conn_wait_timeout)

        self._unattended_wake_timeout_timer = QTimer(self)
        self._unattended_wake_timeout_timer.setSingleShot(True)
        self._unattended_wake_timeout_timer.timeout.connect(self._on_unattended_wake_timeout)

        self.engine: StreamEngineService = self.kernel.get_service("stream_engine") or StreamEngineService()
        self.bridge = EngineBridge()
        self.bridge.frame_ready.connect(self._on_frame_rendered)
        self.bridge.telemetry_ready.connect(self._on_telemetry_updated)
        self.bridge.sender_stats.connect(self._on_sender_stats_updated)
        self.bridge.log_message.connect(self._append_log)

        self._decode_worker = DecodeWorker(
            self.bridge,
            on_pli_needed=self.engine.request_receiver_pli,
        )
        self._decode_worker.decoded.connect(self._on_decoded_frame)
        self._decode_worker.start()
        self._sender_global_ipv6: Optional[str] = get_local_ipv6()
        self._sender_global_ipv6_port: int = self.default_port
        self._rendezvous_online: bool = True
        self.audio_player = DesktopAudioPlayer(
            parent=self,
            jitter_buffer=self.audio_service.create_jitter_buffer(),
        )

        self.peers_updated_signal.connect(self._on_peers_discovered)
        # PIN nunca e entregue ao LAN Beacon (CRIT-03)
        self.beacon_service = self.transport_service.create_lan_beacon(
            self.hostname, stream_port=self.default_port, pin=""
        )
        self.beacon_service.on_peers_updated = lambda peers: self.peers_updated_signal.emit(peers)
        self.beacon_service.start()

        self.tupa_checker = self.telemetry_service.create_tupa_checker(sample_interval_sec=1.0)
        self.tupa_metrics_signal.connect(self._on_tupa_metrics_updated)
        self.target_updated_signal.connect(self._on_target_updated)
        self.remote_perms_signal.connect(self._on_remote_perms_event)
        self.remote_clipboard_signal.connect(self._on_remote_clipboard_event)
        self.remote_file_signal.connect(self._on_remote_file_event)
        self.remote_shell_signal.connect(self._on_remote_shell_event)
        self.remote_metrics_signal.connect(self._on_remote_metrics_event)
        self.gamepad_roster_signal.connect(self._on_gamepad_roster_event)
        self.gamepad_rumble_ack_signal.connect(self._on_gamepad_rumble_ack_event)
        self.client_kb_profile_signal.connect(self._on_client_kb_profile_event)
        self.peer_approval_signal.connect(self._on_peer_approval_request)
        self.security_lockout_signal.connect(self._on_security_lockout)
        self.auth_rejected_signal.connect(self._on_auth_rejected)
        self.unattended_peer_connected_signal.connect(self._on_unattended_peer_connected)
        self.peer_disconnected_signal.connect(self._on_peer_disconnected_event)
        self.peer_roster_signal.connect(self._on_peer_roster_event)
        self.presence_wake_signal.connect(self._on_presence_wake_requested)
        self.presence_peer_bye_signal.connect(self._on_presence_peer_bye)
        self.host_cursor_state_signal.connect(self._on_host_cursor_state_event)
        self.tupa_checker.start(lambda snap: self.tupa_metrics_signal.emit(snap))

        self.engine.bus.subscribe(EVENT_REMOTE_PERM_CHANGED, lambda p: self.remote_perms_signal.emit(dict(p or {})))
        self.engine.bus.subscribe(EVENT_REMOTE_CLIPBOARD, lambda t: self.remote_clipboard_signal.emit(str(t or "")))
        self.engine.bus.subscribe(EVENT_REMOTE_FILE_STATUS, lambda s: self.remote_file_signal.emit(dict(s or {})))
        self.engine.bus.subscribe(EVENT_REMOTE_SHELL_OUTPUT, lambda o: self.remote_shell_signal.emit(str(o or "")))
        self.engine.bus.subscribe(EVENT_REMOTE_INPUT_METRICS, lambda m: self.remote_metrics_signal.emit(dict(m or {})))
        self.engine.bus.subscribe(EVENT_GAMEPAD_ROSTER_CHANGED, lambda r: self.gamepad_roster_signal.emit(list(r or [])))
        self.engine.bus.subscribe(EVENT_GAMEPAD_RUMBLE_ACK, lambda a: self.gamepad_rumble_ack_signal.emit(dict(a or {})))
        self.engine.bus.subscribe(EVENT_CLIENT_KEYBOARD_PROFILE, lambda p: self.client_kb_profile_signal.emit(dict(p or {})))
        self.engine.bus.subscribe(EVENT_PEER_APPROVAL_REQUEST, lambda req: self.peer_approval_signal.emit(dict(req or {})))
        self.engine.bus.subscribe(EVENT_SECURITY_LOCKOUT, lambda info: self.security_lockout_signal.emit(dict(info or {})))
        self.engine.bus.subscribe(
            EVENT_AUTH_REJECTED,
            lambda reason: self.auth_rejected_signal.emit(str(reason or "auth_failed")),
        )
        self.engine.bus.subscribe(
            EVENT_UNATTENDED_PEER_CONNECTED,
            lambda info: self.unattended_peer_connected_signal.emit(dict(info or {})),
        )
        self.engine.bus.subscribe(
            EVENT_PEER_DISCONNECTED,
            lambda info: self.peer_disconnected_signal.emit(dict(info or {})),
        )
        self.engine.bus.subscribe(
            EVENT_PEER_ROSTER_CHANGED,
            lambda roster: self.peer_roster_signal.emit(list(roster or [])),
        )
        self.engine.bus.subscribe(
            EVENT_HOST_CURSOR_STATE,
            lambda locked: self.host_cursor_state_signal.emit(bool(locked)),
        )

        self._init_ui()
        self.host_banner = HostSessionBanner()
        self.host_banner.revoke_requested.connect(self._on_panic_revoke_remote)
        self.host_banner.stop_sharing_requested.connect(self._toggle_sender)
        self.host_banner.hide()
        self._refresh_unattended_ui()
        self._init_tray_icon()

        if self._start_in_tray:
            app = QApplication.instance()
            if app is not None:
                app.setQuitOnLastWindowClosed(False)
            QTimer.singleShot(250, self._start_passive_unattended_presence)
            QTimer.singleShot(2500, self._ensure_tray_icon)
        elif (
            os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1"
            and self.unattended_store.load_unattended_secret() is not None
        ):
            # D1-C: disponibiliza presenca passiva (0% GPU / sem DAV-Sender-Engine) tambem na abertura normal
            QTimer.singleShot(350, self._start_passive_unattended_presence)

        self.updater_service = None
        try:
            from src.dav.modules.updater.service import UpdaterService
            self.updater_service = UpdaterService(current_version=self.version_str)
        except Exception as exc:
            self._append_log("WARN", f"Módulo de atualização não inicializado: {exc}")

        self.update_checked_signal.connect(self._handle_update_check_result)

        backend_tag = _detect_engine_badge(self.engine.is_native_backend)
        self._append_log(
            "INFO",
            f"DA-V v{self.version_str} pronto em {self.local_ip}:{self.default_port} ({backend_tag}).",
        )
        self._fw_init_timer = QTimer(self)
        self._fw_init_timer.setSingleShot(True)
        self._fw_init_timer.timeout.connect(self._check_firewall_status)
        self._fw_init_timer.start(1000)

        self._upd_init_timer = QTimer(self)
        self._upd_init_timer.setSingleShot(True)
        self._upd_init_timer.timeout.connect(self._check_updates_on_startup)
        self._upd_init_timer.start(2500)

        if auto_recv:
            recv_auto_ip = "" if p2p_uri_mode else "127.0.0.1"
            self.settings_sheet.set_target(recv_auto_ip, self.default_port, self.my_pin)
            disp_target = f"PIN {self.my_pin}" if p2p_uri_mode else f"127.0.0.1:{self.default_port}"
            self.page_viewer_idle.set_access_key(self.my_pin if p2p_uri_mode else f"127.0.0.1:{self.default_port}")
            self._set_mode("viewer")
            if p2p_uri_mode and os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1":
                self._pending_uri_target = disp_target
                QTimer.singleShot(350, self._confirm_pending_uri_connect)
            else:
                QTimer.singleShot(600, self._toggle_receiver)

        if auto_send and (not getattr(sys, "frozen", False)):
            self.settings_sheet.txt_send_ip.setText("127.0.0.1")
            self.settings_sheet.spn_send_port.setValue(self.target_default_port)
            self.settings_sheet.txt_send_pin.setText(self.my_pin)
            if 0 <= monitor_idx < self.settings_sheet.cmb_monitor.count():
                self.settings_sheet.cmb_monitor.setCurrentIndex(monitor_idx)
            self._set_mode("sender")
            QTimer.singleShot(800, self._toggle_sender)

    def _load_version(self) -> str:
        from src.dav import get_version
        return get_version()

    def _apply_window_icon(self) -> None:
        try:
            from PySide6.QtGui import QIcon
            root_dir = getattr(sys, "_MEIPASS", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
            for icon_rel in (
                "installer/dav_icon.ico",
                "installer/dav_icon.png",
                "dav_icon.ico",
                "dav_icon.png",
                "design/blocks_components/DA-V.icon.ico",
                "design/blocks_components/DA-V.icon.png",
            ):
                icon_candidate = os.path.join(root_dir, icon_rel)
                if os.path.isfile(icon_candidate):
                    self.setWindowIcon(QIcon(icon_candidate))
                    break
        except Exception:
            pass

    def _init_ui(self):
        self.central_host = QWidget(self)
        self.central_host.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCentralWidget(self.central_host)

        # Pilha principal de telas focais (edge-to-edge)
        self.stage_stack = QStackedWidget(self.central_host)
        self.stage_stack.setStyleSheet("QStackedWidget { background: transparent; border: none; }")

        self.page_viewer_idle = ViewerIdlePage(self.stage_stack)
        self.page_viewer_idle.connect_submitted.connect(self._on_viewer_key_submitted)
        self.stage_stack.addWidget(self.page_viewer_idle)

        self.page_viewer_conn = ViewerConnectingPage(self.stage_stack)
        self.page_viewer_conn.cancel_requested.connect(self._cancel_connecting)
        self.stage_stack.addWidget(self.page_viewer_conn)

        self.video_canvas = VideoCanvasWidget(self.stage_stack)
        self.video_canvas.first_frame_received.connect(self._on_first_video_frame)
        self.video_canvas.remote_input_event.connect(self._on_canvas_remote_input)
        self.video_canvas.files_dropped.connect(self._on_files_dropped)
        self.video_canvas.clean_view_toggle_requested.connect(self._toggle_clean_view)
        self.stage_stack.addWidget(self.video_canvas)

        self.page_sender = SenderHomePage(self.stage_stack)
        self.page_sender.copy_key_clicked.connect(self._copy_sender_access_key)
        self.page_sender.copy_ipv6_link_clicked.connect(self._copy_ipv6_direct_link)
        self.page_sender.set_ipv6_direct_available(bool(self._sender_global_ipv6), self._sender_global_ipv6 or "")
        self.page_sender.toggle_send_clicked.connect(self._toggle_sender)
        self.page_sender.interactive_toggled.connect(self._on_sender_interactive_toggled)
        self.page_sender.admin_elevation_requested.connect(lambda: self._request_admin_elevation(auto_triggered=False))
        self.stage_stack.addWidget(self.page_sender)

        # Folhas sobrepostas translucidas (ocultas ate acionadas pela pilula)
        backend_desc = _detect_engine_badge(self.engine.is_native_backend)
        self.settings_sheet = SettingsSheet(
            local_ip=self.local_ip,
            default_port=self.default_port,
            target_default_port=self.target_default_port,
            initial_pin=self.my_pin,
            engine_tag=backend_desc,
            version_str=self.version_str,
            parent=self.central_host,
        )
        self.settings_sheet.hide()
        self.settings_sheet.close_requested.connect(self._close_sheets)
        self.settings_sheet.connect_toggled.connect(self._toggle_receiver)
        self.settings_sheet.send_toggled.connect(self._toggle_sender)
        self.settings_sheet.hud_toggled.connect(self._on_hud_toggled)
        self.settings_sheet.hud_mode_changed.connect(self._on_hud_mode_changed)
        self.settings_sheet.clean_view_toggled.connect(self._set_clean_view)
        self.settings_sheet.hide_local_cursor_toggled.connect(self.video_canvas.set_hide_local_cursor)
        self.settings_sheet.auto_fps_mouse_toggled.connect(self.video_canvas.set_auto_fps_mouse)
        self.settings_sheet.audio_rx_toggled.connect(self._on_audio_rx_toggled)
        self.settings_sheet.audio_tx_toggled.connect(self._on_audio_tx_toggled)
        self.settings_sheet.fullscreen_requested.connect(self._toggle_fullscreen)
        self.settings_sheet.scale_mode_requested.connect(self.video_canvas.toggle_scale_mode)
        self.settings_sheet.screenshot_requested.connect(self._take_screenshot)
        self.settings_sheet.copy_pin_requested.connect(self._copy_sender_access_key)
        self.settings_sheet.copy_invite_requested.connect(self._copy_invite_uri)
        self.settings_sheet.regenerate_pin_requested.connect(self._regenerate_pin)
        self.settings_sheet.check_firewall_requested.connect(self._check_firewall_status)
        self.settings_sheet.fix_firewall_requested.connect(self._fix_firewall)
        self.settings_sheet.loopback_requested.connect(self._run_loopback_diagnostic)
        self.settings_sheet.export_logs_requested.connect(self._export_diagnostic_bundle)
        self.settings_sheet.check_update_requested.connect(self._manual_check_updates)
        self.settings_sheet.about_requested.connect(self._show_author_showcase)
        self.settings_sheet.remote_perms_changed.connect(self._on_granular_perms_changed)
        self.settings_sheet.admin_elevation_requested.connect(lambda: self._request_admin_elevation(auto_triggered=False))
        self.settings_sheet.panic_revoke_requested.connect(self._on_panic_revoke_remote)
        self.settings_sheet.open_gamepad_tester_requested.connect(self._open_gamepad_tester_sheet)
        self.settings_sheet.lan_beacon_toggled.connect(self._on_lan_beacon_toggled)
        self.settings_sheet.unattended_config_requested.connect(self._open_unattended_config_dialog)
        self.settings_sheet.copy_host_id_requested.connect(self._copy_unattended_host_id)
        self.settings_sheet.tray_mode_toggled.connect(self._on_tray_mode_toggled)
        self.settings_sheet.autostart_toggled.connect(self._on_autostart_toggled)
        self.settings_sheet.hotkeys_saved.connect(self._on_hotkeys_saved)
        self.settings_sheet.hotkeys_reset_requested.connect(self._on_hotkeys_reset)
        self.settings_sheet.copy_wayland_hotkey_snippet_requested.connect(self._copy_wayland_hotkey_snippet)

        self.stats_sheet = StatsSheet(parent=self.central_host)
        self.stats_sheet.hide()
        self.stats_sheet.close_requested.connect(self._close_sheets)

        self.view_tupa = self.stats_sheet.view_tupa
        self.view_discovery = self.stats_sheet.view_discovery
        self.view_workspace = self.stats_sheet.view_workspace
        self.view_troubleshoot = self.stats_sheet.view_troubleshoot
        self.peer_roster_widget = self.view_workspace.peer_roster_widget
        self.gamepad_tester = self.view_workspace.gamepad_tester

        self.peer_roster_widget.peer_perms_changed.connect(self._on_peer_granular_perms_changed)
        self.peer_roster_widget.peer_disconnect_requested.connect(self._on_peer_disconnect_requested)
        self.view_workspace.send_file_requested.connect(self._send_p2p_file)
        self.view_workspace.shell_command_submitted.connect(self._send_remote_shell_cmd)
        self.gamepad_tester.test_remote_rumble_requested.connect(self._on_test_remote_rumble_clicked)
        self.gamepad_tester.test_local_rumble_requested.connect(self._on_test_local_rumble_clicked)
        self.gamepad_tester.install_driver_requested.connect(self._on_install_gamepad_driver_clicked)
        self.gamepad_tester.update_driver_status(self.universal_input_service.check_host_gamepad_driver())

        self.view_discovery.connect_peer_requested.connect(self._quick_connect_peer)
        self.view_discovery.refresh_requested.connect(self._manual_refresh_peers)
        self.view_troubleshoot.loopback_requested.connect(self._run_loopback_diagnostic)
        self.view_troubleshoot.fix_firewall_requested.connect(self._fix_firewall)
        self.view_troubleshoot.check_firewall_requested.connect(self._check_firewall_status)
        self.view_troubleshoot.export_logs_requested.connect(self._export_diagnostic_bundle)
        self.view_troubleshoot.check_update_requested.connect(self._manual_check_updates)

        # Controles flutuantes no canto inferior direito (Controle Remoto, Controles/Gamepads, Visao Limpa, Audio & Tela Cheia)
        self.overlay_controls = VideoOverlayControls(self.central_host)
        self.overlay_controls.remote_toggled.connect(self._on_overlay_remote_clicked)
        self.overlay_controls.gamepad_toggled.connect(self._on_overlay_gamepad_clicked)
        self.overlay_controls.clean_view_toggled.connect(self._toggle_clean_view)
        self.overlay_controls.audio_toggled.connect(self._on_overlay_audio_clicked)
        self.overlay_controls.fullscreen_toggled.connect(self._toggle_fullscreen)
        self.overlay_controls.hide()

        # Pilula flutuante de navegacao no topo central
        self.nav_pill = FloatingNavPill(self.central_host)
        self.nav_pill.settings_clicked.connect(lambda: self._toggle_sheet("settings"))
        self.nav_pill.swap_clicked.connect(self._swap_mode)
        self.nav_pill.stats_clicked.connect(lambda: self._toggle_sheet("stats"))
        self.nav_pill.set_swap_tooltip("Alternar para Modo Transmissor")
        self.nav_pill.raise_()

        # Atalhos globais de seguranca e diagnostico
        try:
            self.shortcut_diag = QShortcut(QKeySequence("Ctrl+Shift+L"), self)
            self.shortcut_diag.activated.connect(self._export_diagnostic_bundle)
            self.shortcut_panic = QShortcut(QKeySequence("Ctrl+Alt+Shift+Esc"), self)
            self.shortcut_panic.activated.connect(self._on_panic_revoke_remote)
            self.shortcut_clean_view = QShortcut(QKeySequence("Ctrl+Alt+H"), self)
            self.shortcut_clean_view.activated.connect(self._toggle_clean_view)
        except Exception:
            pass

        # Gerenciador de hotkeys singulares (0% CPU) + IPC autenticado (--ctl)
        try:
            self.hotkey_manager = DavHotkeyManager(
                self,
                self.hotkey_config,
                on_ctl_command=self._handle_ipc_ctl_command,
                enable_ipc=(os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1"),
            )
            self.hotkey_manager.host_keyboard_toggled.connect(self._toggle_host_keyboard_permission)
            self.hotkey_manager.host_mouse_toggled.connect(self._toggle_host_mouse_permission)
            self.hotkey_manager.viewer_keyboard_toggled.connect(self._toggle_viewer_keyboard_control)
            self.hotkey_manager.viewer_mouse_toggled.connect(self._toggle_viewer_mouse_control)
            self.engine.set_protected_host_combos(list(self.hotkey_config.protected_host_hid_combos()))
            self.settings_sheet.load_hotkey_config(
                self.hotkey_config,
                status_text=self.hotkey_manager.backend_status_text(),
            )
        except Exception as exc:
            self._append_log("WARN", f"[Hotkeys] Falha ao iniciar gerenciador de atalhos: {exc}")

        cb = QApplication.clipboard()
        if cb is not None:
            try:
                cb.dataChanged.connect(self._on_local_clipboard_changed)
            except Exception:
                pass

        init_perms = self.engine.get_remote_permissions()
        self.settings_sheet.sync_remote_permissions(init_perms)
        init_interactive = bool(
            init_perms.get("allow_keyboard")
            or init_perms.get("allow_mouse")
            or init_perms.get("allow_input")
        )
        self.page_sender.set_interactive_state(init_interactive, admin_elevated=bool(init_perms.get("admin_elevated")))

        self._set_mode("viewer")
        self._sync_layout_geometry()

    def paintEvent(self, event):
        w, h = self.width(), self.height()
        if w > 0 and h > 0:
            pix = glass_paint.background_pixmap(w, h, self.devicePixelRatioF())
            p = QPainter(self)
            p.drawPixmap(0, 0, pix)
            p.end()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_layout_geometry()
        if hasattr(self, "video_canvas"):
            self.video_canvas.sync_pointer_lock()

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "video_canvas") and self.video_canvas.is_pointer_lock_active:
            self.video_canvas.sync_pointer_lock()

    def nativeEvent(self, eventType, message):
        if (
            sys.platform == "win32"
            and hasattr(self, "video_canvas")
            and self.video_canvas.is_pointer_lock_active
        ):
            try:
                et_bytes = bytes(eventType) if not isinstance(eventType, (bytes, str)) else eventType
                if et_bytes in (b"windows_generic_MSG", "windows_generic_MSG"):
                    self.video_canvas.handle_win32_raw_input_msg(int(message))
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _sync_layout_geometry(self):
        w = self.central_host.width() or self.width()
        h = self.central_host.height() or self.height()
        if w < 10 or h < 10:
            return
        scale = T.ui_scale(w, h)
        self.stage_stack.setGeometry(0, 0, w, h)
        self.settings_sheet.setGeometry(0, 0, w, h)
        self.stats_sheet.setGeometry(0, 0, w, h)

        self.page_viewer_idle.set_ui_scale(scale)
        self.page_viewer_conn.set_ui_scale(scale)
        self.page_sender.set_ui_scale(scale)
        self.settings_sheet.set_ui_scale(scale)
        self.stats_sheet.set_ui_scale(scale)
        self.nav_pill.set_ui_scale(scale)
        self.nav_pill.reposition()
        self.overlay_controls.set_ui_scale(scale)
        self.overlay_controls.reposition()

        if self._clean_view_enabled and self.stage_stack.currentIndex() == self.PAGE_VIDEO and self.mode == "viewer":
            self.overlay_controls.hide()
            self.nav_pill.hide()
            return

        self.overlay_controls.raise_()
        if self.active_sheet == "settings":
            self.settings_sheet.raise_()
        elif self.active_sheet == "stats":
            self.stats_sheet.raise_()
        self.nav_pill.raise_()

    def changeEvent(self, event):
        super().changeEvent(event)
        ev_type = event.type()
        if ev_type == QEvent.Type.WindowStateChange and hasattr(self, "overlay_controls"):
            self.overlay_controls.set_fullscreen(self.isFullScreen())
        if ev_type in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange) and hasattr(self, "video_canvas"):
            self.video_canvas.sync_pointer_lock()
            self.video_canvas.sync_local_cursor()

    def _toggle_clean_view(self):
        self._set_clean_view(not self._clean_view_enabled)

    def _set_clean_view(self, enabled: bool):
        want = bool(enabled)
        is_viewer_live = (
            self.mode == "viewer"
            and self.is_receiving
            and (not self._waiting_first_frame)
            and self.stage_stack.currentIndex() == self.PAGE_VIDEO
        )
        if want and not is_viewer_live:
            self._clean_view_enabled = False
            self.settings_sheet.chk_clean_view.blockSignals(True)
            self.settings_sheet.chk_clean_view.setChecked(False)
            self.settings_sheet.chk_clean_view.blockSignals(False)
            if hasattr(self, "overlay_controls"):
                self.overlay_controls.set_clean_view_active(False)
            return

        if want == self._clean_view_enabled:
            return

        if want:
            self._hud_visible_before_clean_view = bool(self.settings_sheet.chk_hud.isChecked())
            self._clean_view_enabled = True
            self._close_sheets()
            self.video_canvas.show_hud = False
            self.nav_pill.hide()
            self.overlay_controls.hide()
            self.overlay_controls.set_clean_view_active(True)
            self.settings_sheet.chk_clean_view.blockSignals(True)
            self.settings_sheet.chk_clean_view.setChecked(True)
            self.settings_sheet.chk_clean_view.blockSignals(False)
            self.video_canvas.show_transient_hint(
                "Visao Limpa ativa · Ctrl+Alt+H para restaurar interface",
                duration_ms=1800,
            )
            self.video_canvas.setFocus()
            self.video_canvas.sync_local_cursor()
        else:
            self._clean_view_enabled = False
            self.video_canvas.show_hud = bool(self._hud_visible_before_clean_view)
            self.video_canvas.show_transient_hint("", duration_ms=0)
            self.overlay_controls.set_clean_view_active(False)
            self.settings_sheet.chk_clean_view.blockSignals(True)
            self.settings_sheet.chk_clean_view.setChecked(False)
            self.settings_sheet.chk_clean_view.blockSignals(False)
            self.nav_pill.show()
            self._sync_overlay_controls_state()
            self.nav_pill.raise_()
            self.video_canvas.update()
            self.video_canvas.sync_local_cursor()

    def _toggle_fullscreen(self):
        self.video_canvas.toggle_fullscreen()
        if hasattr(self, "overlay_controls"):
            self.overlay_controls.set_fullscreen(self.isFullScreen())

    def _sync_overlay_controls_state(self):
        if not hasattr(self, "overlay_controls"):
            return
        cur_page = self.stage_stack.currentIndex()
        show_overlay = (
            cur_page == self.PAGE_VIDEO
            or (cur_page == self.PAGE_SENDER and self.is_sending)
        )
        muted = (
            not self.settings_sheet.chk_audio_tx.isChecked()
            if self.mode == "sender"
            else not self.settings_sheet.chk_audio_rx.isChecked()
        )
        is_viewer_live = cur_page == self.PAGE_VIDEO and self.mode == "viewer"
        is_sender_live = cur_page == self.PAGE_SENDER and self.is_sending
        self.overlay_controls.set_remote_visible(is_viewer_live)
        self.overlay_controls.set_remote_state(
            self.video_canvas.remote_control_enabled,
            self.video_canvas.host_allows_input,
        )
        self.overlay_controls.set_gamepad_visible(is_viewer_live or is_sender_live)
        self.overlay_controls.set_clean_view_visible(is_viewer_live)
        self.overlay_controls.set_clean_view_active(self._clean_view_enabled)
        if is_sender_live:
            self.overlay_controls.set_gamepad_state(
                self.settings_sheet.chk_allow_gamepad.isChecked(),
                True,
                count=self._host_gamepad_count,
            )
        else:
            local_gp_cnt = len(self.engine.get_local_gamepads()) if self.is_receiving else 0
            self.overlay_controls.set_gamepad_state(
                self._client_gamepad_enabled,
                self.video_canvas.host_allows_gamepad,
                count=local_gp_cnt,
            )
        self.overlay_controls.set_audio_muted(muted)
        self.overlay_controls.set_fullscreen(self.isFullScreen())
        if self._clean_view_enabled and is_viewer_live:
            self.overlay_controls.hide()
            self.nav_pill.hide()
            return
        if not self.nav_pill.isVisible():
            self.nav_pill.show()
        self.overlay_controls.setVisible(show_overlay)
        if show_overlay:
            self.overlay_controls.reposition()
            self.overlay_controls.raise_()
            if self.active_sheet == "settings":
                self.settings_sheet.raise_()
            elif self.active_sheet == "stats":
                self.stats_sheet.raise_()
            self.nav_pill.raise_()

    def _on_overlay_audio_clicked(self):
        if self.mode == "sender":
            self.settings_sheet.chk_audio_tx.setChecked(
                not self.settings_sheet.chk_audio_tx.isChecked()
            )
        else:
            self.settings_sheet.chk_audio_rx.setChecked(
                not self.settings_sheet.chk_audio_rx.isChecked()
            )

    def _on_overlay_remote_clicked(self):
        if not self.video_canvas.host_allows_input:
            self._append_log("WARN", "O Transmissor ainda não habilitou o Modo Interativo nesta sessão.")
            return
        turning_on = not self.video_canvas.remote_control_enabled
        if turning_on:
            self.video_canvas.remote_keyboard_enabled = bool(self.video_canvas.host_allows_keyboard)
            self.video_canvas.remote_mouse_enabled = bool(self.video_canvas.host_allows_mouse)
            self.video_canvas.setFocus()
        else:
            self.video_canvas.remote_keyboard_enabled = False
            self.video_canvas.remote_mouse_enabled = False
            from src.dav.modules.remote_desktop.protocol import EvType, InputEventPacket

            self.engine.send_remote_input(InputEventPacket(ev_type=EvType.RELEASE_ALL))
        self._sync_overlay_controls_state()
        self.video_canvas.sync_pointer_lock()
        self.video_canvas.sync_local_cursor()
        self.video_canvas.update()
        state_lbl = "ATIVADO" if turning_on else "PAUSADO"
        self._append_log("INFO", f"Controle remoto de teclado e mouse {state_lbl}.")

    def _on_overlay_gamepad_clicked(self):
        if self.mode == "sender":
            new_allow = not self.settings_sheet.chk_allow_gamepad.isChecked()
            self.settings_sheet.chk_allow_gamepad.setChecked(new_allow)
            self._sync_overlay_controls_state()
            self._append_log(
                "INFO",
                f"Controles / gamepads remotos no Host {'ATIVADOS' if new_allow else 'DESATIVADOS'}.",
            )
            return

        if not self.video_canvas.host_allows_gamepad:
            self._append_log("WARN", "O Transmissor ainda não habilitou controles / gamepads nesta sessão.")
            return
        self._client_gamepad_enabled = not self._client_gamepad_enabled
        self.engine.set_client_gamepad_enabled(self._client_gamepad_enabled)
        self._sync_overlay_controls_state()
        st_lbl = "ATIVADO" if self._client_gamepad_enabled else "PAUSADO"
        self._append_log("INFO", f"Envio de controles locais (DualShock / DualSense / Xbox / Genéricos) {st_lbl}.")

    def _open_gamepad_tester_sheet(self):
        self.gamepad_tester.update_driver_status(self.universal_input_service.check_host_gamepad_driver())
        self.settings_sheet.hide()
        self.active_sheet = "stats"
        scale = T.ui_scale(self.width(), self.height())
        self.stats_sheet.set_ui_scale(scale)
        self.stats_sheet.setGeometry(0, 0, self.central_host.width(), self.central_host.height())
        self.stats_sheet.set_tab(2)
        self.stats_sheet.show()
        self.stats_sheet.raise_()
        self.nav_pill.set_active("stats")
        self.nav_pill.raise_()

    def _on_test_remote_rumble_clicked(self, host_slot):
        if not self.is_sending:
            self.gamepad_tester.show_rumble_ack({
                "ok": False,
                "device_name": "Inicie a transmissão e conecte um cliente remoto antes de testar a vibração",
            })
            return
        if not self.settings_sheet.chk_allow_gamepad.isChecked():
            self.settings_sheet.chk_allow_gamepad.setChecked(True)
        sent = self.engine.trigger_remote_gamepad_rumble_test(host_slot=host_slot)
        if sent:
            self._append_log("INFO", "[Controles] Comando de vibração enviado ao controle do cliente remoto.")
        else:
            self.gamepad_tester.show_rumble_ack({
                "ok": False,
                "device_name": "Nenhum cliente P2P autenticado no momento",
            })

    def _on_test_local_rumble_clicked(self):
        ok, dev_name = self.engine.test_local_gamepad_rumble()
        self.gamepad_tester.show_rumble_ack({
            "ok": ok,
            "device_name": dev_name,
            "rtt_ms": 0.1,
            "backend": "local",
        })
        self._append_log(
            "SUCCESS" if ok else "WARN",
            f"[Controles Locais] Teste de vibração local: {dev_name}.",
        )

    def _on_install_gamepad_driver_clicked(self):
        ok, msg = self.universal_input_service.install_host_gamepad_driver()
        self._append_log("INFO" if ok else "WARN", f"[ViGEmBus] {msg}")
        QTimer.singleShot(
            6000,
            lambda: self.gamepad_tester.update_driver_status(
                self.universal_input_service.check_host_gamepad_driver()
            ),
        )

    def _on_canvas_remote_input(self, pkt):
        self.engine.send_remote_input(pkt)

    def _on_lan_beacon_toggled(self, enabled: bool):
        if hasattr(self, "beacon_service") and self.beacon_service:
            self.beacon_service.set_enabled(enabled)
        self._append_log(
            "INFO",
            f"[Privacidade] Descoberta LAN (UDP 9005) {'ativada' if enabled else 'desativada'}.",
        )

    def _confirm_pending_uri_connect(self):
        target = self._pending_uri_target
        self._pending_uri_target = None
        if not target or self._is_closing or self.is_receiving:
            return
        dlg = UriConnectConfirmDialog(target, parent=self)
        if dlg.exec() == dlg.DialogCode.Accepted:
            self._toggle_receiver()
        else:
            self._append_log("INFO", "Conexao via link dav:// cancelada pelo usuario.")

    def _sync_host_banner(self):
        if not hasattr(self, "host_banner") or self.host_banner is None:
            return
        headless_mode = (
            os.environ.get("DAV_HEADLESS_SYNTHETIC") == "1"
            or self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        )
        should_show_banner = self.is_sending and not self._is_closing and (
            not self._unattended_session_active or self._approved_peer_count > 0
        )
        if should_show_banner:
            perms = self.engine.get_remote_permissions()
            self.host_banner.update_session_state(
                peer_count=self._approved_peer_count,
                perms=perms,
                audio_enabled=self.settings_sheet.chk_audio_tx.isChecked(),
                peer_label=self._approved_peer_label,
                route_mode=self._active_route_mode,
                unattended=self._unattended_session_active,
            )
            if not headless_mode:
                self.host_banner.show()
                self.host_banner.raise_()
        else:
            self.host_banner.hide()

    # ------------------------------------------------------------------------
    # BANDEJA DO SISTEMA (TRAY / KDE SNI), REGISTRO E ACESSO NAO SUPERVISIONADO
    # ------------------------------------------------------------------------
    def _ensure_tray_icon(self) -> bool:
        if self._tray_icon is not None:
            try:
                if not self._tray_icon.isVisible():
                    self._tray_icon.show()
            except Exception:
                pass
            return True
        self._init_tray_icon()
        return self._tray_icon is not None

    def _init_tray_icon(self):
        if os.environ.get("DAV_HEADLESS_SYNTHETIC") == "1":
            return
        if self._tray_icon is not None:
            return
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        try:
            icon = self.windowIcon()
            if icon.isNull():
                icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
            tray = QSystemTrayIcon(icon, self)
            menu = QMenu(self)

            act_open = menu.addAction("Abrir DA-V")
            act_open.triggered.connect(self._restore_from_tray)

            act_standby = menu.addAction("Ativar Standby Nao Supervisionado")
            act_standby.triggered.connect(self._toggle_tray_standby)

            act_copy_id = menu.addAction("Copiar ID Fixo do Host")
            act_copy_id.triggered.connect(self._copy_unattended_host_id)

            act_cfg = menu.addAction("Configurar Acesso Nao Supervisionado...")
            act_cfg.triggered.connect(self._open_unattended_config_dialog)

            menu.addSeparator()
            kb_hk = self.hotkey_config.host_toggle_keyboard or "Sem atalho"
            ms_hk = self.hotkey_config.host_toggle_mouse or "Sem atalho"
            act_kb = menu.addAction(f"Teclado Remoto ({kb_hk})")
            act_kb.setCheckable(True)
            act_kb.triggered.connect(lambda checked: self._set_host_keyboard_permission(bool(checked)))

            act_ms = menu.addAction(f"Mouse Remoto ({ms_hk})")
            act_ms.setCheckable(True)
            act_ms.triggered.connect(lambda checked: self._set_host_mouse_permission(bool(checked)))

            menu.addSeparator()
            act_quit = menu.addAction("Sair Completamente")
            act_quit.triggered.connect(self._quit_from_tray)

            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()

            self._tray_icon = tray
            self._tray_menu = menu
            self._tray_action_standby = act_standby
            self._tray_action_toggle_kb = act_kb
            self._tray_action_toggle_ms = act_ms
            if bool(self.unattended_store.get_public_status().get("background_tray", False)):
                app = QApplication.instance()
                if app is not None:
                    app.setQuitOnLastWindowClosed(False)
            self._update_tray_visuals()
        except Exception as exc:
            self._append_log("DEBUG", f"[Tray] Bandeja do sistema nao iniciada: {exc}")

    def _update_tray_visuals(self):
        status = self.unattended_store.get_public_status()
        host_id = status.get("host_id") or "----"
        passive_on = bool(self._presence_agent is not None and self._presence_agent.is_running)
        if self._tray_action_standby is not None:
            if (self.is_sending and self._unattended_session_active) or passive_on:
                self._tray_action_standby.setText("Pausar Presenca Nao Supervisionada")
            elif self.is_sending:
                self._tray_action_standby.setText("Encerrar Transmissao Ativa")
            else:
                self._tray_action_standby.setText("Ativar Presenca Nao Supervisionada")
        if self._tray_action_toggle_kb is not None or self._tray_action_toggle_ms is not None:
            perms_now = self.engine.get_remote_permissions()
            kb_hk = self.hotkey_config.host_toggle_keyboard or "Sem atalho"
            ms_hk = self.hotkey_config.host_toggle_mouse or "Sem atalho"
            if self._tray_action_toggle_kb is not None:
                self._tray_action_toggle_kb.setText(f"Teclado Remoto ({kb_hk})")
                self._tray_action_toggle_kb.setChecked(
                    bool(perms_now.get("allow_keyboard", perms_now.get("allow_input", False)))
                )
            if self._tray_action_toggle_ms is not None:
                self._tray_action_toggle_ms.setText(f"Mouse Remoto ({ms_hk})")
                self._tray_action_toggle_ms.setChecked(
                    bool(perms_now.get("allow_mouse", perms_now.get("allow_input", False)))
                )
        if self._tray_icon is not None:
            if self.is_sending and self._unattended_session_active and self._approved_peer_count > 0:
                tip = f"DA-V: Sessao Ativa ({self._approved_peer_count} cliente(s) · ID {host_id})"
            elif passive_on or (self.is_sending and self._unattended_session_active):
                tip = f"DA-V: Presenca Passiva (0% GPU) · ID Fixo {host_id}"
            elif self.is_sending:
                tip = f"DA-V: Transmitindo ao Vivo (PIN {self.my_pin})"
            elif status.get("enabled"):
                tip = f"DA-V: ID Fixo {host_id} (Presenca Pausada)"
            else:
                tip = f"DA-V v{self.version_str}"
            self._tray_icon.setToolTip(tip)

    def _on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_from_tray(self):
        self._force_quit = True
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(True)
        self.close()
        if app is not None:
            QTimer.singleShot(0, app.quit)

    def _should_minimize_to_tray_on_close(self) -> bool:
        if self._force_quit:
            return False
        if not self._ensure_tray_icon() or not QSystemTrayIcon.isSystemTrayAvailable():
            return False
        status = self.unattended_store.get_public_status()
        if bool(status.get("background_tray", False)):
            return True
        if self._presence_agent is not None and self._presence_agent.is_running:
            return True
        return bool(self._unattended_session_active)

    def _refresh_unattended_ui(self):
        status = self.unattended_store.get_public_status()
        snap = self.function_registry.get_snapshot(active_perms=self.engine.get_remote_permissions())
        self.settings_sheet.update_unattended_status(status, readiness=snap.get("platform"))
        self.view_troubleshoot.refresh_function_registry(
            self.function_registry,
            active_perms=self.engine.get_remote_permissions(),
        )
        self._update_tray_visuals()

    def _copy_unattended_host_id(self):
        host_id = str(self.unattended_store.get_public_status().get("host_id") or "")
        if not host_id:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(host_id)
        self._append_log("INFO", f"[Acesso Nao Supervisionado] ID Fixo do Host {host_id} copiado.")

    def _on_tray_mode_toggled(self, enabled: bool):
        self.unattended_store.set_tray_preferences(background_tray=enabled)
        if enabled:
            self._ensure_tray_icon()
        app = QApplication.instance()
        if app is not None and self._tray_icon is not None:
            app.setQuitOnLastWindowClosed(not bool(enabled))
        self._refresh_unattended_ui()
        self._append_log(
            "INFO",
            f"[Bandeja] Minimizar para bandeja ao fechar janela: {'ativado' if enabled else 'desativado'}.",
        )

    def _on_autostart_toggled(self, enabled: bool):
        if enabled and not self.unattended_store.load_unattended_secret():
            self._append_log(
                "WARN",
                "[Autostart] Configure e ative uma senha de acesso nao supervisionado antes do --tray automatico.",
            )
            self.settings_sheet.chk_autostart_tray.blockSignals(True)
            self.settings_sheet.chk_autostart_tray.setChecked(False)
            self.settings_sheet.chk_autostart_tray.blockSignals(False)
            self._open_unattended_config_dialog()
            return
        ok = bool(set_autostart_enabled(bool(enabled), proj_root=_PROJECT_ROOT))
        self.unattended_store.set_tray_preferences(autostart_tray=bool(enabled and ok))
        self._refresh_unattended_ui()
        if ok:
            self._append_log(
                "INFO",
                f"[Autostart] Inicializacao automatica na bandeja {'ativada' if enabled else 'desativada'}.",
            )
        else:
            self._append_log("WARN", "[Autostart] Nao foi possivel atualizar a inicializacao automatica.")

    def _open_unattended_config_dialog(self):
        app = QApplication.instance()
        if app is not None and (not self.isVisible()) and self._ensure_tray_icon():
            app.setQuitOnLastWindowClosed(False)
        status = self.unattended_store.get_public_status()
        snap = self.function_registry.get_snapshot(active_perms=self.engine.get_remote_permissions())
        dlg = UnattendedConfigDialog(status=status, readiness=snap.get("platform"), parent=self)

        def _preauth_wl():
            try:
                from src.dav.modules.capture.wayland_portal import WaylandPortalCapturer
                ok, detail = WaylandPortalCapturer.preauthorize_wayland_portal()
                dlg.set_wayland_status(detail, ok)
                self._append_log("SUCCESS" if ok else "WARN", f"[Wayland] {detail}")
                self._refresh_unattended_ui()
            except Exception as exc:
                dlg.set_wayland_status(f"Falha ao pre-autorizar Wayland: {exc}", False)

        dlg.wayland_preauth_requested.connect(_preauth_wl)
        if dlg.exec() != dlg.DialogCode.Accepted:
            return

        vals = dlg.get_values()
        pwd = str(vals.get("password") or "")
        enabled = bool(vals.get("enabled", True))
        perms = dict(vals.get("permissions") or {})
        bg_tray = bool(vals.get("background_tray", True))
        auto_tray = bool(vals.get("autostart_tray", False))
        try:
            if pwd:
                self.unattended_store.configure_password(
                    new_password=pwd,
                    allowed_functions=perms,
                    enable=enabled,
                    background_tray=bg_tray,
                    autostart_tray=auto_tray,
                )
            else:
                self.unattended_store.update_permissions(perms)
                self.unattended_store.set_tray_preferences(background_tray=bg_tray, autostart_tray=auto_tray)
                if enabled or self.unattended_store.get_public_status().get("has_password"):
                    self.unattended_store.set_enabled(enabled)

            if enabled and auto_tray:
                ok_as = bool(set_autostart_enabled(True, proj_root=_PROJECT_ROOT))
                if not ok_as:
                    self._append_log("WARN", "[Autostart] Falha ao registrar --tray na inicializacao automatica.")
            else:
                set_autostart_enabled(False, proj_root=_PROJECT_ROOT)

            if bg_tray:
                self._ensure_tray_icon()
            if app is not None and self._tray_icon is not None:
                app.setQuitOnLastWindowClosed(not bg_tray)

            self._refresh_unattended_ui()
            self.view_troubleshoot.refresh_audit_log()
            new_st = self.unattended_store.get_public_status()
            self._append_log(
                "SUCCESS",
                f"[Acesso Nao Supervisionado] Configuracao salva para ID Fixo {new_st.get('host_id')} "
                f"({'Ativo' if new_st.get('enabled') else 'Pausado'} | Bandeja: {'Sim' if bg_tray else 'Nao'}).",
            )
            # D1-B: recarga/re-registro obrigatorio em qualquer alteracao (Bandeja ou Janela Principal),
            # derrubando sessoes nao supervisionadas antigas caso a senha ou estado tenha mudado.
            if self.is_sending and self._unattended_session_active:
                self._stop_active_unattended_engine_only()
            if enabled:
                self._start_passive_unattended_presence(force_reload=True)
            else:
                self._stop_passive_unattended_presence()
            if self._tray_icon is not None and bg_tray:
                try:
                    self._tray_icon.showMessage(
                        "Acesso Nao Supervisionado Atualizado",
                        f"ID Fixo {new_st.get('host_id')} salvo e sincronizado ({'Presenca Passiva ativa' if enabled else 'Pausado'}).",
                        QSystemTrayIcon.MessageIcon.Information,
                        2500,
                    )
                except Exception:
                    pass
        except Exception as exc:
            err_msg = str(exc)
            self._append_log("ERROR", f"[Acesso Nao Supervisionado] Erro ao salvar: {err_msg}")
            if os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1":
                try:
                    QMessageBox.critical(
                        self,
                        "Erro ao Salvar — Acesso Nao Supervisionado",
                        f"Nao foi possivel salvar a configuracao:\n\n{err_msg}",
                    )
                except Exception:
                    pass

    def _toggle_tray_standby(self):
        if self.is_sending:
            self._toggle_sender()
            if self._presence_agent is not None:
                self._stop_passive_unattended_presence()
            return
        if self._presence_agent is not None and self._presence_agent.is_running:
            self._stop_passive_unattended_presence()
            self._append_log("INFO", "[Presenca Passiva] Acesso nao supervisionado pausado pela bandeja.")
            self._update_tray_visuals()
            return
        if not self._start_passive_unattended_presence():
            self._restore_from_tray()
            self._open_unattended_config_dialog()

    def _stop_active_unattended_engine_only(self) -> None:
        """Encerra apenas o subprocesso DAV-Sender-Engine ativo sem derrubar o PresenceAgent."""
        self._unattended_wake_timeout_timer.stop()
        self._sender_session_epoch += 1
        self._active_peer_endpoint = None
        self._active_route_mode = ""
        if self._active_p2p_client:
            self._active_p2p_client.stop()
            self._active_p2p_client = None
        self.engine.stop()
        self.is_sending = False
        self._unattended_session_active = False
        self._approved_peer_count = 0
        self._approved_peer_label = ""
        self._clear_pending_approvals()
        if hasattr(self, "peer_roster_widget"):
            self.peer_roster_widget.update_roster([])
        self.settings_sheet.set_sending_state(False)
        self.page_sender.set_sending_state(False)
        self.nav_pill.set_live(False)
        self.beacon_service.update_status(False)
        self._sync_overlay_controls_state()
        self._sync_host_banner()
        self._update_tray_visuals()

    def _start_passive_unattended_presence(
        self,
        secret: Optional[UnattendedSecretBundle] = None,
        force_reload: bool = False,
    ) -> bool:
        """
        Ativa presenca passiva leve (socket UDP em select 250 ms + registro Ed25519 TLS):
        - Zero subprocesso DAV-Sender-Engine e zero TELEMETRY-TX em repouso;
        - Nao acende AO VIVO nem estabelece sessao automaticamente.
        """
        bundle = secret or self.unattended_store.load_unattended_secret()
        if bundle is None:
            self._stop_passive_unattended_presence()
            self._append_log(
                "WARN",
                "[Presenca Passiva] Credencial nao configurada ou desativada.",
            )
            return False

        if self._presence_agent is not None and self._presence_agent.is_running:
            if force_reload:
                self._presence_agent.resume_socket_ownership()
                self._presence_agent.reload(bundle, sync=True)
            self._update_tray_visuals()
            return True

        def _on_presence_reg(reg_info: dict):
            ep = reg_info.get("endpoint_info") or {}
            pub_v6 = ep.get("public_ipv6")
            if pub_v6:
                self._sender_global_ipv6 = str(pub_v6)
                self._sender_global_ipv6_port = int(ep.get("public_ipv6_port") or self.default_port)
                QTimer.singleShot(
                    0,
                    lambda v6=str(pub_v6): self.page_sender.set_ipv6_direct_available(True, v6),
                )

        agent = UnattendedPresenceAgent(
            secret_bundle=bundle,
            bind_port=self.default_port,
            node_name=self.hostname,
            on_wake_requested=lambda info: self.presence_wake_signal.emit(info),
            on_peer_bye=lambda info: self.presence_peer_bye_signal.emit(info),
            on_log=lambda lvl, msg: self.bridge.log_message.emit(lvl, msg),
            on_registered=_on_presence_reg,
            enable_rendezvous=(os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1"),
        )
        ok = agent.start(register_async=not force_reload)
        if not ok:
            return False
        self._presence_agent = agent
        if agent.bound_port != self.beacon_service.stream_port:
            self.beacon_service.stream_port = agent.bound_port
        if not self.isVisible():
            self._ensure_tray_icon()
            app = QApplication.instance()
            if app is not None:
                app.setQuitOnLastWindowClosed(False)
        self._update_tray_visuals()
        return True

    def _stop_passive_unattended_presence(self) -> None:
        agent = self._presence_agent
        self._presence_agent = None
        if agent is not None:
            try:
                agent.stop(sync_timeout=1.2)
            except Exception:
                pass
        self._update_tray_visuals()

    @Slot(dict)
    def _on_presence_wake_requested(self, info: dict) -> None:
        if self._is_closing:
            return
        peer_info = info.get("peer_info")
        relay_info = info.get("relay_info")
        my_pub_ip = info.get("my_public_ip")

        if self.is_sending and self._unattended_session_active:
            if isinstance(peer_info, dict) and peer_info:
                self._append_log(
                    "INFO",
                    f"[Acesso Nao Supervisionado] Novo peer '{peer_info.get('node_name', 'Remoto')}' solicitou entrada na sessao ativa.",
                )
                self.engine.pair_sender_peer(
                    peer_info=peer_info,
                    my_public_ip=str(my_pub_ip) if my_pub_ip else None,
                    relay_info=relay_info if isinstance(relay_info, dict) else None,
                )
                if self._approved_peer_count == 0:
                    self._unattended_wake_timeout_timer.start(25000)
            return

        secret = self.unattended_store.load_unattended_secret()
        if secret is None:
            if self._presence_agent is not None:
                self._presence_agent.resume_socket_ownership()
            return

        self._append_log(
            "INFO",
            f"[Presenca Passiva] Solicitacao de autenticacao recebida ({info.get('trigger', 'p2p')}). "
            "Iniciando DAV-Sender-Engine sob demanda (Zero-Gap)...",
        )
        ok = self._launch_sender_session(
            unattended_secret=secret,
            inherited_sock=info.get("sock"),
            initial_packet=info.get("initial_packet"),
            initial_addr=info.get("initial_addr"),
            inherited_endpoint_info=info.get("endpoint_info"),
            initial_peer_info=peer_info if isinstance(peer_info, dict) else None,
            initial_relay_info=relay_info if isinstance(relay_info, dict) else None,
            initial_my_pub_ip=str(my_pub_ip) if my_pub_ip else None,
            skip_rendezvous_register=True,
        )
        if not ok and self._presence_agent is not None:
            self._presence_agent.resume_socket_ownership()
        elif ok:
            self._unattended_wake_timeout_timer.start(25000)

    def _on_unattended_wake_timeout(self) -> None:
        if self._is_closing:
            return
        if self.is_sending and self._unattended_session_active and self._approved_peer_count == 0:
            if self._presence_agent is not None and self._presence_agent.is_running:
                self._stop_active_unattended_engine_only()
                self._presence_agent.resume_socket_ownership()
                self._append_log(
                    "INFO",
                    "[Presenca Passiva] Nenhum cliente concluiu autenticacao PAKE em 25s. "
                    "Retornando ao modo passivo (0% GPU).",
                )

    @Slot(dict)
    def _on_presence_peer_bye(self, evt: dict) -> None:
        if self._is_closing:
            return
        if self.is_sending:
            peer_ip = str(evt.get("peer_ip") or "")
            relay_slot_id = int(evt.get("relay_slot") or 0)
            self.engine.notify_peer_bye_by_ip(peer_ip, relay_slot_id=relay_slot_id)

    def _start_unattended_standby_sender(self) -> bool:
        """Mantido por retrocompatibilidade: ativa a presenca passiva leve sem subprocesso ocioso."""
        return self._start_passive_unattended_presence()

    def _prompt_unattended_password(self, target_display: str) -> Optional[str]:
        dlg = UnattendedPasswordPromptDialog(target_display, parent=self)
        if dlg.exec() == dlg.DialogCode.Accepted:
            return dlg.get_password()
        return None

    @Slot(dict)
    def _on_unattended_peer_connected(self, info: dict):
        if self._is_closing or not self.is_sending:
            return
        self._unattended_wake_timeout_timer.stop()
        peer_name = str(info.get("node_name") or info.get("peer_id") or "Usuario Remoto")
        active_peers = int(info.get("active_peers") or (self._approved_peer_count + 1))
        self._approved_peer_count = active_peers
        self._approved_peer_label = peer_name
        perms = dict(info.get("perms") or self.engine.get_remote_permissions())
        self.settings_sheet.sync_remote_permissions(perms)
        self._sync_host_banner()
        self._update_tray_visuals()
        self.view_troubleshoot.refresh_audit_log()
        self.view_troubleshoot.refresh_function_registry(self.function_registry, active_perms=perms)
        self._append_log(
            "SUCCESS",
            f"[Acesso Nao Supervisionado] Peer autenticado via PAKE: '{peer_name}' ({active_peers} usuario(s) ativo(s)).",
        )

    @Slot(dict)
    def _on_peer_disconnected_event(self, info: dict):
        if self._is_closing or not self.is_sending:
            return
        remaining = int(info.get("remaining_peers", 0))
        reason = str(info.get("reason") or "bye")
        self._approved_peer_count = max(0, remaining)
        if self._approved_peer_count == 0:
            self._approved_peer_label = ""
            if self._unattended_session_active:
                if self._presence_agent is not None and self._presence_agent.is_running:
                    # Retorno Zero-Gap ao PresenceAgent passivo (0% GPU / sem DAV-Sender-Engine)
                    self._stop_active_unattended_engine_only()
                    self._presence_agent.resume_socket_ownership()
                    self._append_log(
                        "INFO",
                        f"[P2P] Ultimo cliente desconectado ({reason}). Retornando a presenca passiva (0% GPU).",
                    )
                    return
                host_id = str(self.unattended_store.get_public_status().get("host_id") or "")
                details = f"Standby 0% GPU · ID Fixo {host_id} (Aguardando)"
                self.settings_sheet.set_sending_state(True, details)
                self.page_sender.set_sending_state(True, details)
        self._sync_host_banner()
        self._update_tray_visuals()
        self.view_troubleshoot.refresh_audit_log()
        self._append_log(
            "INFO",
            f"[P2P] Cliente desconectado ({reason}). Usuarios restantes na sessao: {self._approved_peer_count}.",
        )

    def _clear_pending_approvals(self) -> None:
        self._approval_queue.clear()
        self._pending_approval_ips.clear()
        dlg = self._active_approval_dlg
        self._active_approval_dlg = None
        if dlg is not None:
            try:
                dlg.close()
                dlg.deleteLater()
            except Exception:
                pass

    @Slot(dict)
    def _on_peer_approval_request(self, info: dict):
        if self._is_closing or not self.is_sending:
            return
        peer_id = str(info.get("peer_id") or "peer:primary")
        src_ip = str(info.get("ip") or info.get("endpoint") or "unknown").split(":")[0]
        legacy_peer = bool(info.get("legacy_peer", False))

        if os.environ.get("DAV_HEADLESS_SYNTHETIC") == "1":
            perms = self.engine.get_remote_permissions()
            default_grant = (not legacy_peer) and bool(
                perms.get("allow_keyboard") or perms.get("allow_mouse") or perms.get("allow_input")
            )
            self.engine.approve_peer(peer_id, grant_control=default_grant)
            return

        # Anti-flood: 1 solicitacao pendente por IP e teto de 8 na fila
        if src_ip in self._pending_approval_ips or len(self._approval_queue) >= 8:
            self.engine.reject_peer(peer_id, block_ip=False)
            self._append_log("WARN", f"[Seguranca] Solicitacao duplicada/excedente recusada ({src_ip}).")
            return

        self._pending_approval_ips.add(src_ip)
        req_copy = dict(info)
        req_copy["_src_ip"] = src_ip
        self._approval_queue.append(req_copy)
        self._process_next_approval_dialog()

    def _process_next_approval_dialog(self) -> None:
        if self._is_closing or not self.is_sending:
            self._clear_pending_approvals()
            return
        if self._active_approval_dlg is not None or not self._approval_queue:
            return

        info = self._approval_queue.popleft()
        peer_id = str(info.get("peer_id") or "peer:primary")
        peer_name = str(info.get("node_name") or "Convidado Remoto")
        endpoint = str(info.get("endpoint") or info.get("ip") or "desconhecido")
        src_ip = str(info.get("_src_ip") or "")
        mode = str(info.get("mode") or "P2P")
        sas_code = str(info.get("sas_code") or "---")
        legacy_peer = bool(info.get("legacy_peer", False))
        perms = self.engine.get_remote_permissions()
        default_grant = (not legacy_peer) and bool(
            perms.get("allow_keyboard") or perms.get("allow_mouse") or perms.get("allow_input")
        )

        dlg = HostApprovalDialog(
            peer_name=peer_name,
            peer_endpoint=endpoint,
            route_mode=mode,
            sas_code=sas_code,
            timeout_sec=30,
            parent=self,
            legacy_peer=legacy_peer,
            peer_version=str(info.get("client_version") or ""),
            default_grant_control=default_grant,
        )
        self._active_approval_dlg = dlg

        def _on_finished(_result: int) -> None:
            if self._active_approval_dlg is dlg:
                self._active_approval_dlg = None
            self._pending_approval_ips.discard(src_ip)
            if not self._is_closing and self.is_sending:
                if dlg.decision == HostApprovalDialog.DECISION_APPROVE:
                    grant_ctl = bool(dlg.grant_control)
                    self.engine.approve_peer(peer_id, grant_control=grant_ctl)
                    self._approved_peer_count += 1
                    self._approved_peer_label = peer_name
                    self._sync_host_banner()
                    self._update_tray_visuals()
                    ctl_txt = "Teclado + Mouse" if grant_ctl else "Somente Video"
                    self._append_log(
                        "SUCCESS",
                        f"[Seguranca] Acesso aprovado pelo Host para '{peer_name}' "
                        f"({endpoint} | SAS {sas_code} | {ctl_txt}).",
                    )
                else:
                    block_ip = dlg.decision == HostApprovalDialog.DECISION_BLOCK
                    self.engine.reject_peer(peer_id, block_ip=block_ip)
                    self._append_log(
                        "WARN",
                        f"[Seguranca] Acesso recusado para '{peer_name}' ({endpoint})"
                        + (" — IP bloqueado temporariamente." if block_ip else "."),
                    )
            dlg.deleteLater()
            QTimer.singleShot(0, self._process_next_approval_dialog)

        dlg.finished.connect(_on_finished)
        dlg.open()

    @Slot(dict)
    def _on_security_lockout(self, info: dict):
        if self._is_closing:
            return
        src_ip = str(info.get("ip") or "desconhecido")
        has_active_peers = bool(info.get("has_active_peers") or self._approved_peer_count > 0)
        if not self._unattended_session_active and not has_active_peers:
            self._append_log(
                "WARN",
                f"[Seguranca] Multiplas falhas de autenticacao PAKE de {src_ip}. "
                "IP bloqueado por 5 minutos e PIN rotacionado.",
            )
            self._regenerate_pin()
        else:
            self._append_log(
                "WARN",
                f"[Seguranca] Multiplas falhas de autenticacao PAKE de {src_ip}. "
                "IP bloqueado por 5 minutos; sessoes ja autenticadas preservadas.",
            )

    @Slot(str)
    def _on_auth_rejected(self, reason: str):
        if self._is_closing or not self.is_receiving:
            return
        if reason == "locked_out":
            msg = "Acesso temporariamente bloqueado pelo Host (5 min) após múltiplas tentativas incorretas."
        else:
            msg = "Falha na autenticação: senha ou PIN incorreto. Verifique e tente novamente."
        self._toggle_receiver()
        self._append_log("WARN", f"[Seguranca] {msg}")
        self._fail_receiver(msg)

    @Slot(list)
    def _on_peer_roster_event(self, roster: list):
        if self._is_closing:
            return
        self.peer_roster_widget.update_roster(roster)
        self._approved_peer_count = len(roster)
        if roster:
            self._approved_peer_label = str(roster[0].get("node_name") or "")
        else:
            self._approved_peer_label = ""
        self._sync_host_banner()
        self._update_tray_visuals()

    def _on_peer_granular_perms_changed(self, peer_id: str, perms: dict):
        self.engine.set_peer_permissions(peer_id, **perms)
        self._append_log("INFO", f"[Multi-Peer] Permissoes atualizadas para {peer_id}.")

    def _on_peer_disconnect_requested(self, peer_id: str):
        self.engine.disconnect_peer(peer_id, reason="host_kick")
        self._append_log("WARN", f"[Multi-Peer] Peer {peer_id} desconectado manualmente pelo Host.")

    # ------------------------------------------------------------------------
    # HOTKEYS SINGULARES (TECLADO / MOUSE) & IPC --ctl
    # ------------------------------------------------------------------------
    def _set_host_keyboard_permission(self, enabled: bool) -> Dict[str, bool]:
        snap = self.engine.set_remote_permissions(allow_keyboard=bool(enabled))
        self._apply_host_perm_snapshot_to_ui(snap)
        state = "ATIVADO" if snap.get("allow_keyboard") else "DESATIVADO"
        self.page_sender.flash_message(f"Teclado remoto {state}", error=not snap.get("allow_keyboard"))
        self._append_log("INFO", f"[Atalho Host] Teclado remoto {state}.")
        return snap

    def _toggle_host_keyboard_permission(self) -> None:
        cur = bool(self.engine.get_remote_permissions().get("allow_keyboard", False))
        self._set_host_keyboard_permission(not cur)

    def _set_host_mouse_permission(self, enabled: bool) -> Dict[str, bool]:
        snap = self.engine.set_remote_permissions(allow_mouse=bool(enabled))
        self._apply_host_perm_snapshot_to_ui(snap)
        state = "ATIVADO" if snap.get("allow_mouse") else "DESATIVADO"
        self.page_sender.flash_message(f"Mouse remoto {state}", error=not snap.get("allow_mouse"))
        self._append_log("INFO", f"[Atalho Host] Mouse remoto {state}.")
        return snap

    def _toggle_host_mouse_permission(self) -> None:
        cur = bool(self.engine.get_remote_permissions().get("allow_mouse", False))
        self._set_host_mouse_permission(not cur)

    def _apply_host_perm_snapshot_to_ui(self, snap: Dict[str, bool]) -> None:
        self.settings_sheet.sync_remote_permissions(snap)
        any_interactive = bool(
            snap.get("allow_keyboard")
            or snap.get("allow_mouse")
            or snap.get("allow_input")
            or snap.get("allow_gamepad")
            or snap.get("allow_clipboard")
            or snap.get("allow_files")
            or snap.get("allow_shell")
        )
        self.page_sender.set_interactive_state(any_interactive, admin_elevated=bool(snap.get("admin_elevated")))
        self._sync_overlay_controls_state()
        self._sync_host_banner()
        self._update_tray_visuals()

    def _toggle_viewer_keyboard_control(self) -> None:
        if not self.is_receiving:
            return
        if not self.video_canvas.host_allows_keyboard:
            self._append_log("WARN", "[Atalho Espectador] O Host bloqueou o teclado remoto nesta sessao.")
            return
        new_state = not self.video_canvas.remote_keyboard_enabled
        self.video_canvas.remote_keyboard_enabled = new_state
        if not new_state:
            from src.dav.modules.remote_desktop.protocol import EvType, InputEventPacket

            self.engine.send_remote_input(InputEventPacket(ev_type=EvType.RELEASE_KEYBOARD))
        self._sync_overlay_controls_state()
        self.video_canvas.update()
        self._append_log("INFO", f"[Atalho Espectador] Envio de teclado remoto {'ATIVADO' if new_state else 'PAUSADO'}.")

    def _toggle_viewer_mouse_control(self) -> None:
        if not self.is_receiving:
            return
        if not self.video_canvas.host_allows_mouse:
            self._append_log("WARN", "[Atalho Espectador] O Host bloqueou o mouse remoto nesta sessao.")
            return
        new_state = not self.video_canvas.remote_mouse_enabled
        self.video_canvas.remote_mouse_enabled = new_state
        if not new_state:
            from src.dav.modules.remote_desktop.protocol import EvType, InputEventPacket

            self.engine.send_remote_input(InputEventPacket(ev_type=EvType.RELEASE_MOUSE))
        self._sync_overlay_controls_state()
        self.video_canvas.sync_pointer_lock()
        self.video_canvas.sync_local_cursor()
        self.video_canvas.update()
        self._append_log("INFO", f"[Atalho Espectador] Envio de mouse remoto {'ATIVADO' if new_state else 'PAUSADO'}.")

    def _handle_ipc_ctl_command(self, cmd: str) -> Dict[str, object]:
        if cmd == "toggle-keyboard":
            perms = self._set_host_keyboard_permission(
                not bool(self.engine.get_remote_permissions().get("allow_keyboard", False))
            )
        elif cmd == "enable-keyboard":
            perms = self._set_host_keyboard_permission(True)
        elif cmd == "disable-keyboard":
            perms = self._set_host_keyboard_permission(False)
        elif cmd == "toggle-mouse":
            perms = self._set_host_mouse_permission(
                not bool(self.engine.get_remote_permissions().get("allow_mouse", False))
            )
        elif cmd == "enable-mouse":
            perms = self._set_host_mouse_permission(True)
        elif cmd == "disable-mouse":
            perms = self._set_host_mouse_permission(False)
        elif cmd == "revoke-all":
            self._on_panic_revoke_remote()
            perms = self.engine.get_remote_permissions()
        else:
            perms = self.engine.get_remote_permissions()
        return {
            "ok": True,
            "cmd": cmd,
            "is_sending": self.is_sending,
            "peers": self._approved_peer_count,
            "permissions": perms,
        }

    def _on_hotkeys_saved(self, payload: dict) -> None:
        try:
            cfg = HotkeyConfig.from_dict(payload)
            saved = self.hotkey_store.save(cfg)
            self.hotkey_config = saved
            status_txt = ""
            if self.hotkey_manager is not None:
                status_txt = self.hotkey_manager.apply_config(saved)
            self.engine.set_protected_host_combos(list(saved.protected_host_hid_combos()))
            self.settings_sheet.load_hotkey_config(saved, status_text=status_txt or "Atalhos salvos.")
            self._update_tray_visuals()
            self._append_log("SUCCESS", f"[Hotkeys] Atalhos salvos e aplicados ({status_txt}).")
        except Exception as exc:
            self.settings_sheet.set_hotkey_status(f"Erro ao salvar atalhos: {exc}", error=True)
            self._append_log("ERROR", f"[Hotkeys] Erro ao salvar configuracao: {exc}")

    def _on_hotkeys_reset(self) -> None:
        saved = self.hotkey_store.reset_defaults()
        self.hotkey_config = saved
        status_txt = self.hotkey_manager.apply_config(saved) if self.hotkey_manager is not None else ""
        self.engine.set_protected_host_combos(list(saved.protected_host_hid_combos()))
        self.settings_sheet.load_hotkey_config(saved, status_text=status_txt or "Atalhos restaurados.")
        self._update_tray_visuals()
        self._append_log("INFO", "[Hotkeys] Atalhos restaurados para os valores padrao da v5.4.")

    def _copy_wayland_hotkey_snippet(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(build_wayland_niri_snippet())
        self.settings_sheet.set_hotkey_status(
            "Snippet Wayland/Niri/Hyprland ('dav --ctl') copiado para a area de transferencia.",
            error=False,
        )
        self._append_log("INFO", "[Hotkeys] Snippet Wayland/Niri/Hyprland copiado.")

    def _on_sender_interactive_toggled(self, enabled: bool):
        # Politica v5.4+: toggle principal controla APENAS Teclado e Mouse.
        # Arquivos, Clipboard, Gamepads, Shell e Admin permanecem bloqueados ate liberacao manual.
        if enabled:
            snap = self.engine.set_remote_permissions(
                allow_input=True,
                allow_keyboard=True,
                allow_mouse=True,
            )
        else:
            snap = self.engine.set_remote_permissions(
                allow_input=False,
                allow_keyboard=False,
                allow_mouse=False,
                allow_gamepad=False,
                allow_files=False,
                allow_clipboard=False,
            )
        self._apply_host_perm_snapshot_to_ui(snap)
        if enabled:
            self._append_log(
                "SUCCESS",
                "[Controle Remoto] Teclado e mouse remotos ativados "
                "(arquivos, clipboard, gamepads e Admin permanecem bloqueados ate liberacao manual; "
                "Ctrl+Alt+Shift+Esc revoga tudo).",
            )
        else:
            self._append_log("INFO", "[Controle Remoto] Sessao retornou para Somente Visualizacao.")

    def _on_granular_perms_changed(self, perms: dict):
        snap = self.engine.set_remote_permissions(**perms)
        self._apply_host_perm_snapshot_to_ui(snap)

    def _request_admin_elevation(self, auto_triggered: bool = False):
        if self.engine.is_remote_admin_elevated():
            snap = self.engine.get_remote_permissions()
            snap["admin_elevated"] = True
            self.settings_sheet.sync_remote_permissions(snap)
            self.page_sender.set_interactive_state(self.page_sender.switch_interactive.isChecked(), True)
            return

        self._append_log(
            "INFO",
            "[Segurança] Solicitando autorização de Administrador (Windows UAC / Linux Polkit)...",
        )

        def _elev_worker():
            res = self.engine.request_remote_admin_elevation()
            if not res.is_success and not auto_triggered and not self._is_closing:
                self.bridge.log_message.emit(
                    "WARN",
                    f"[Segurança] Elevação Admin não concedida ({res.error}). Operando em modo usuário.",
                )

        threading.Thread(target=_elev_worker, daemon=True, name="DAV-UI-AdminElevate").start()

    def _on_panic_revoke_remote(self):
        snap = self.engine.panic_revoke_remote()
        if self.hotkey_manager is not None:
            self.hotkey_manager.notify_panic_triggered()
        self.settings_sheet.sync_remote_permissions(snap)
        self.page_sender.set_interactive_state(False, admin_elevated=bool(snap.get("admin_elevated")))
        self._sync_overlay_controls_state()
        self._sync_host_banner()
        self._update_tray_visuals()
        self.page_sender.flash_warning("Controle remoto e privilegios elevados revogados imediatamente.")
        self._append_log("WARN", "[PANIC SWITCH] Todas as permissoes remotas foram revogadas pelo Host.")

    @Slot(bool)
    def _on_host_cursor_state_event(self, fps_locked: bool):
        if self._is_closing or not self.is_receiving:
            return
        self.video_canvas.set_host_fps_cursor_locked(bool(fps_locked))

    @Slot(dict)
    def _on_remote_perms_event(self, perms: dict):
        if self._is_closing:
            return
        if self.mode == "sender" or self.is_sending:
            self._apply_host_perm_snapshot_to_ui(perms)
        if self.is_receiving:
            allow_kb = bool(perms.get("allow_keyboard", perms.get("allow_input", False)))
            allow_ms = bool(perms.get("allow_mouse", perms.get("allow_input", False)))
            allow_gp = bool(perms.get("allow_gamepad"))
            was_kb = self.video_canvas.host_allows_keyboard
            was_ms = self.video_canvas.host_allows_mouse
            was_gp_allowed = self.video_canvas.host_allows_gamepad
            self.video_canvas.host_allows_keyboard = allow_kb
            self.video_canvas.host_allows_mouse = allow_ms
            self.video_canvas.host_allows_gamepad = allow_gp
            self.video_canvas.host_allows_files = bool(perms.get("allow_files"))

            if allow_kb and not was_kb:
                self.video_canvas.remote_keyboard_enabled = True
                self._append_log("SUCCESS", "[Área Remota] O Transmissor liberou o teclado remoto.")
            elif not allow_kb and was_kb:
                self.video_canvas.remote_keyboard_enabled = False
                self._append_log("WARN", "[Área Remota] O Transmissor desativou o teclado remoto.")

            if allow_ms and not was_ms:
                self.video_canvas.remote_mouse_enabled = True
                self._append_log("SUCCESS", "[Área Remota] O Transmissor liberou o mouse remoto.")
            elif not allow_ms and was_ms:
                self.video_canvas.remote_mouse_enabled = False
                self._append_log("WARN", "[Área Remota] O Transmissor desativou o mouse remoto.")

            if allow_gp and not was_gp_allowed:
                self._client_gamepad_enabled = True
                self.engine.set_client_gamepad_enabled(True)
                self._append_log("SUCCESS", "[Controles] O Transmissor habilitou controles / gamepads remotos.")
            elif not allow_gp and was_gp_allowed:
                self._client_gamepad_enabled = False
                self.engine.set_client_gamepad_enabled(False)
                self._append_log("WARN", "[Controles] O Transmissor desativou controles / gamepads remotos.")
            self.view_workspace.update_peer_permissions(perms)
            self._sync_overlay_controls_state()
            self.video_canvas.sync_pointer_lock()
            self.video_canvas.sync_local_cursor()
            self.video_canvas.update()

    @Slot(list)
    def _on_gamepad_roster_event(self, roster: list):
        if self._is_closing:
            return
        self._host_gamepad_count = len(roster)
        self.gamepad_tester.update_roster(roster)
        self._sync_overlay_controls_state()

    @Slot(dict)
    def _on_gamepad_rumble_ack_event(self, ack: dict):
        if self._is_closing:
            return
        self.gamepad_tester.show_rumble_ack(ack)
        lvl = "SUCCESS" if ack.get("ok") else "WARN"
        self._append_log(
            lvl,
            f"[Testador de Controles] Vibração no cliente: {ack.get('device_name')} (RTT {ack.get('rtt_ms', 0.0):.1f} ms).",
        )

    @Slot(dict)
    def _on_client_kb_profile_event(self, prof: dict):
        if self._is_closing:
            return
        self.gamepad_tester.update_client_keyboard_profile(prof)
        self._append_log(
            "INFO",
            f"[Teclado Universal] Layout do cliente conectado: {prof.get('layout_code')} ({prof.get('variant')}).",
        )

    @Slot(str)
    def _on_remote_clipboard_event(self, text: str):
        if not text or self._is_closing:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            self._applying_remote_clipboard = True
            try:
                cb.setText(text)
            finally:
                self._applying_remote_clipboard = False

    def _on_local_clipboard_changed(self):
        if self._applying_remote_clipboard or self._is_closing:
            return
        if not (self.is_receiving or self.is_sending):
            return
        cb = QApplication.clipboard()
        if cb is None:
            return
        txt = cb.text()
        if txt and len(txt) <= 2 * 1024 * 1024:
            self.engine.send_clipboard_text(txt)

    @Slot(dict)
    def _on_remote_file_event(self, info: dict):
        if self._is_closing:
            return
        self.view_workspace.update_file_status(info)
        if info.get("stage") == "completed":
            if info.get("quarantined"):
                self._append_log(
                    "WARN",
                    f"[Seguranca] Arquivo executavel/script recebido em quarentena (.bloqueado): {info.get('filename')}",
                )
            else:
                self._append_log("SUCCESS", f"[Arquivo P2P] Arquivo recebido com sucesso: {info.get('filename')}")

    @Slot(str)
    def _on_remote_shell_event(self, out_text: str):
        if not self._is_closing:
            self.view_workspace.append_shell_output(out_text)

    @Slot(dict)
    def _on_remote_metrics_event(self, metrics: dict):
        if self._is_closing:
            return
        itp = float(metrics.get("input_to_photon_ms", 0.0))
        if itp > 0.0:
            self.video_canvas.input_to_photon_ms = itp

    def _on_files_dropped(self, file_paths: list):
        for fp in file_paths:
            self._send_p2p_file(fp)

    def _send_p2p_file(self, file_path: str):
        try:
            tid = self.engine.send_file(file_path)
            if tid:
                fname = os.path.basename(file_path)
                self.view_workspace.update_file_status({"stage": "sending", "filename": fname, "progress": 100.0})
                self._append_log("INFO", f"[Arquivo P2P] Enviando '{fname}' ao par conectado...")
            else:
                self._append_log("WARN", "[Arquivo P2P] Envio não permitido ou par ainda não conectado.")
        except Exception as exc:
            self._append_log("ERROR", f"[Arquivo P2P] Erro ao enviar arquivo: {exc}")

    def _send_remote_shell_cmd(self, cmd_with_nl: str):
        if not self.engine.send_shell_input(cmd_with_nl):
            self.view_workspace.append_shell_output("[Aviso] Terminal remoto desabilitado pelo Transmissor.\n")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.active_sheet is not None:
                self._close_sheets()
                event.accept()
                return
            if self.isFullScreen():
                self.showNormal()
                event.accept()
                return
            if self.mode == "viewer" and self.is_receiving and self._waiting_first_frame:
                self._cancel_connecting()
                event.accept()
                return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------------
    # NAVEGACAO POR MODOS E FOLHAS
    # ------------------------------------------------------------------------
    def _set_mode(self, mode: str):
        self.mode = mode
        if mode == "sender":
            if self._clean_view_enabled:
                self._set_clean_view(False)
            self.stage_stack.setCurrentIndex(self.PAGE_SENDER)
            self.nav_pill.set_swap_tooltip(
                "Encerre a transmissão antes de alternar de modo"
                if self.is_sending
                else "Alternar para Modo Espectador"
            )
            self.nav_pill.set_over_video(False)
            self.nav_pill.set_live(self.is_sending)
            self.settings_sheet.set_tab(1)
        else:
            if self.is_receiving and not self._waiting_first_frame:
                self.stage_stack.setCurrentIndex(self.PAGE_VIDEO)
                self.nav_pill.set_over_video(True)
            elif self.is_receiving:
                self.stage_stack.setCurrentIndex(self.PAGE_VIEWER_CONN)
                self.nav_pill.set_over_video(False)
            else:
                self.stage_stack.setCurrentIndex(self.PAGE_VIEWER_IDLE)
                self.nav_pill.set_over_video(False)
            self.nav_pill.set_swap_tooltip("Alternar para Modo Transmissor")
            self.nav_pill.set_live(self.is_receiving)
            self.settings_sheet.set_tab(0)
        self._sync_overlay_controls_state()
        self.nav_pill.raise_()

    def _swap_mode(self):
        self._close_sheets()
        if self.mode == "viewer":
            if self.is_receiving:
                self._toggle_receiver()
            self._set_mode("sender")
            self._append_log("INFO", "Alternado para Modo Transmissor.")
        else:
            if self.is_sending:
                # Protege transmissao ativa: evita interrupcao acidental no botao central da barra
                self.page_sender.flash_warning(
                    "Transmissão em andamento. Clique em 'Parar Transmissão' antes de alternar de modo."
                )
                self._append_log(
                    "WARN",
                    "Alternância de modo bloqueada enquanto a transmissão está ativa.",
                )
                return
            self._set_mode("viewer")
            self.page_viewer_idle.focus_input()
            self._append_log("INFO", "Alternado para Modo Espectador.")

    def _toggle_sheet(self, which: str):
        if self.active_sheet == which:
            self._close_sheets()
            return
        self.settings_sheet.hide()
        self.stats_sheet.hide()
        self.active_sheet = which
        scale = T.ui_scale(self.width(), self.height())
        if which == "settings":
            self.settings_sheet.set_ui_scale(scale)
            self.settings_sheet.setGeometry(0, 0, self.central_host.width(), self.central_host.height())
            self.settings_sheet.show()
            self.settings_sheet.raise_()
            self.settings_sheet.setFocus()
        else:
            self.stats_sheet.set_ui_scale(scale)
            self.stats_sheet.setGeometry(0, 0, self.central_host.width(), self.central_host.height())
            self.view_troubleshoot.refresh_audit_log()
            self.view_troubleshoot.refresh_function_registry(
                self.function_registry,
                active_perms=self.engine.get_remote_permissions(),
            )
            self.stats_sheet.show()
            self.stats_sheet.raise_()
            self.stats_sheet.setFocus()
        self.nav_pill.set_active(which)
        self.nav_pill.raise_()
        self.video_canvas.set_overlay_blocking_cursor(True)

    def _close_sheets(self):
        self.active_sheet = None
        self.settings_sheet.hide()
        self.stats_sheet.hide()
        self.nav_pill.set_active(None)
        self.video_canvas.set_overlay_blocking_cursor(False)
        if self.mode == "viewer" and self.is_receiving and not self._waiting_first_frame:
            self.video_canvas.setFocus()
            self.video_canvas.sync_local_cursor()

    # ------------------------------------------------------------------------
    # ACOES DA TELA FOCAL DE ESPECTADOR & TRANSMISSOR
    # ------------------------------------------------------------------------
    def _on_viewer_key_submitted(self, raw: str):
        target_ip, target_port, pin = parse_access_input(raw)
        if not target_ip and not pin:
            self.page_viewer_idle.set_status(
                "Chave inválida. Informe um PIN (6 dígitos), link dav://, IPv4 ou [IPv6]:porta.",
                error=True,
            )
            return
        if target_ip and not is_valid_ip(target_ip):
            resolved_ip = resolve_host_dualstack(target_ip, prefer_ipv6=bool(self._sender_global_ipv6))
            if resolved_ip and is_valid_ip(resolved_ip):
                target_ip = resolved_ip
            else:
                self.page_viewer_idle.set_status(
                    f"Endereço '{target_ip}' inválido ou não resolvido.",
                    error=True,
                )
                return

        self.settings_sheet.txt_recv_ip.setText(target_ip)
        if target_port is not None:
            self.settings_sheet.spn_recv_port.setValue(target_port)
        if pin:
            self.settings_sheet.txt_recv_pin.setText(pin)

        if self.is_receiving:
            self._toggle_receiver()
        self._toggle_receiver()

    def _cancel_connecting(self):
        if self.is_receiving:
            self._toggle_receiver()
        else:
            self._conn_hint_timer.stop()
            self._waiting_first_frame = False
            self.stage_stack.setCurrentIndex(self.PAGE_VIEWER_IDLE)
            self._sync_overlay_controls_state()

    def _on_conn_wait_timeout(self):
        if self.is_receiving and self._waiting_first_frame:
            self.page_viewer_conn.set_detail("Aguardando primeiro quadro de vídeo... (Esc para cancelar)")

    def _on_first_video_frame(self):
        if self.mode == "viewer" and self.is_receiving:
            self._conn_hint_timer.stop()
            self._waiting_first_frame = False
            self.stage_stack.setCurrentIndex(self.PAGE_VIDEO)
            self.nav_pill.set_over_video(True)
            self._sync_overlay_controls_state()
            self.nav_pill.raise_()
            if self.active_sheet is None:
                self.video_canvas.setFocus()

    def _on_hud_toggled(self, checked: bool):
        self.video_canvas.show_hud = checked
        self.video_canvas.update()

    def _on_hud_mode_changed(self, mode_name: str):
        self.video_canvas.hud_mode = mode_name
        self.video_canvas.show_hud = True
        self.settings_sheet.chk_hud.blockSignals(True)
        self.settings_sheet.chk_hud.setChecked(True)
        self.settings_sheet.chk_hud.blockSignals(False)
        self.video_canvas.update()

    def _on_audio_rx_toggled(self, enabled: bool):
        self.audio_player.set_muted(not enabled)
        self._sync_overlay_controls_state()
        self._append_log("INFO", f"Audio remoto {'ativado' if enabled else 'silenciado'}.")

    def _on_audio_tx_toggled(self, enabled: bool):
        if self.is_sending:
            self.engine.set_sender_audio_muted(not enabled)
        self._sync_overlay_controls_state()
        self._append_log("INFO", f"Captura de audio do sistema {'ativada' if enabled else 'mutada'}.")

    def _take_screenshot(self):
        path = self.video_canvas.save_screenshot()
        if path:
            self._append_log("SUCCESS", f"Captura salva em: {path}")
        else:
            self._append_log("WARN", "Nenhum quadro de vídeo disponível para captura.")

    def _copy_sender_access_key(self):
        # Em rede IPv6-only sem Rendezvous disponivel, copia o link direto IPv6 + PIN automaticamente
        if not self._rendezvous_online and self._sender_global_ipv6:
            self._copy_ipv6_direct_link()
            return
        cb = QApplication.clipboard()
        if cb:
            cb.setText(self.my_pin)
        self.page_sender.flash_copied("Chave copiada para a area de transferencia")
        self._append_log("INFO", "Chave de acesso copiada (oculta nos registros por privacidade).")

    def _copy_ipv6_direct_link(self):
        v6 = self._sender_global_ipv6 or get_local_ipv6()
        if not v6:
            self.page_sender.flash_warning("Nenhum endereço IPv6 global detectado nesta rede.")
            return
        self._sender_global_ipv6 = v6
        v6_port = self._sender_global_ipv6_port or self.default_port
        uri = f"dav://[{v6}]:{v6_port}/{self.my_pin}"
        cb = QApplication.clipboard()
        if cb:
            cb.setText(uri)
        self.page_sender.flash_copied("Link Direto IPv6 copiado!")
        self._append_log("INFO", f"[IPv6 Direto] Link P2P copiado para [{v6}]:{v6_port} (PIN oculto no log).")

    def _copy_invite_uri(self):
        uri = f"dav://connect/{self.my_pin}"
        cb = QApplication.clipboard()
        if cb:
            cb.setText(uri)
        self.page_sender.flash_copied("Convite dav:// copiado!")
        self._append_log("INFO", "Link de convite dav:// copiado (PIN oculto nos registros).")

    # ------------------------------------------------------------------------
    # AUXILIARES DE DIAGNOSTICO E ATUALIZACAO
    # ------------------------------------------------------------------------
    def _show_author_showcase(self):
        """Abre o dialogo institucional de apresentacao de Dante Ferraz e MonoTech."""
        try:
            from src.dav.modules.presentation.author_dialog import AuthorShowcaseDialog
            dlg = AuthorShowcaseDialog(self)
            dlg.exec()
        except Exception as exc:
            self._append_log("WARN", f"Falha ao abrir diálogo institucional: {exc}")

    def _export_diagnostic_bundle(self):
        """Coleta logs, telemetria e estado de rede gerando 'data-hora_DA-V-log.zip'."""
        try:
            from src.dav.modules.telemetry.diagnostic_packager import DiagnosticPackager
            logs_text = self.view_troubleshoot.txt_logs.toPlainText()
            extra_telem = {
                "fps": getattr(self, "cur_fps", 0.0),
                "bitrate_mbps": getattr(self, "cur_mbps", 0.0),
                "latency_ms": getattr(self, "cur_lat", 0.0),
                "frames_count": getattr(self, "frames_count", 0),
                "packets_count": getattr(self, "pkts_count", 0),
            }
            route_info = {
                "pin_configured": bool(getattr(self, "my_pin", "")),
                "local_ip": getattr(self, "local_ip", ""),
                "default_port": getattr(self, "default_port", 9000),
                "is_receiving": getattr(self, "is_receiving", False),
                "is_sending": getattr(self, "is_sending", False),
            }
            res = DiagnosticPackager.generate_bundle(
                logs_text=logs_text,
                extra_telemetry=extra_telem,
                route_info=route_info,
            )
            if res.is_success:
                self._append_log("SUCCESS", f"Pacote de diagnóstico gerado com sucesso: {res.value}")
                try:
                    QMessageBox.information(
                        self,
                        "Diagnóstico Exportado",
                        f"Pacote compactado gerado com sucesso em:\n\n{res.value}\n\n"
                        "Você pode compartilhar este arquivo para suporte técnico ou análise de rede.",
                    )
                except Exception:
                    pass
            else:
                self._append_log("ERROR", f"Falha ao gerar pacote de diagnóstico: {res.error}")
        except Exception as exc:
            self._append_log("ERROR", f"Exceção ao gerar diagnóstico: {exc}")

    def _check_updates_on_startup(self):
        """Verifica atualizacoes em segundo plano sem travar a interface inicial."""
        if not self.updater_service:
            return
        self._append_log("INFO", "Verificando se há atualizações disponíveis no repositório...")
        self.updater_service.start_background_check(
            on_complete=lambda res: self.update_checked_signal.emit(res, False)
        )

    def _manual_check_updates(self):
        """Dispara verificacao manual solicitada pelo usuario."""
        if not self.updater_service:
            self._append_log("WARN", "Serviço de atualização indisponível.")
            return
        self._append_log("INFO", "Buscando novas atualizações do DA-V no GitHub...")
        started = self.updater_service.start_background_check(
            on_complete=lambda res: self.update_checked_signal.emit(res, True)
        )
        if not started:
            self._append_log("WARN", "Verificação de atualizações já em andamento.")

    @Slot(object, bool)
    def _handle_update_check_result(self, result, is_manual: bool):
        """Processa o resultado da verificacao de atualizacoes na thread da UI."""
        if not result.is_success:
            if is_manual:
                self._append_log("WARN", f"Não foi possível verificar atualizações: {result.error}")
                try:
                    QMessageBox.warning(
                        self,
                        "Verificação de Atualizações",
                        f"Não foi possível consultar os servidores do DA-V no momento.\n\nDetalhe: {result.error}",
                    )
                except Exception:
                    pass
            return

        info = result.value
        if info.has_update:
            self._append_log("INFO", f"Nova versão encontrada: v{info.latest_version} (atual: v{info.current_version}).")
            self._prompt_update_consent(info)
        else:
            self._append_log("INFO", f"DA-V está atualizado (v{info.current_version}).")
            if is_manual:
                try:
                    QMessageBox.information(
                        self,
                        "DA-V Atualizado",
                        f"Você já está utilizando a versão mais recente do DA-V (v{info.current_version}).\n\n"
                        "Nenhuma atualização necessária.",
                    )
                except Exception:
                    pass

    def _prompt_update_consent(self, update_info):
        """Abre o dialogo modal de consentimento com notas de versao e instalacao."""
        try:
            from src.dav.modules.updater.update_dialog import UpdateConsentDialog
            dlg = UpdateConsentDialog(update_info=update_info, parent=self)
            dlg.exec()
        except Exception as exc:
            self._append_log("ERROR", f"Falha ao exibir diálogo de atualização: {exc}")

    # ------------------------------------------------------------------------
    # CONTROLADOR DO RECEPTOR (VIEWER) — P2P SINGLE-SOCKET & LAN DIRETO
    # ------------------------------------------------------------------------
    def _fail_receiver(self, message: str):
        self._conn_hint_timer.stop()
        if self._clean_view_enabled:
            self._set_clean_view(False)
        if hasattr(self, "host_banner") and self.host_banner:
            self.host_banner.close()
        if hasattr(self, "audio_player") and self.audio_player:
            self.audio_player.stop()
        self._waiting_first_frame = False
        if self.mode == "viewer":
            self.stage_stack.setCurrentIndex(self.PAGE_VIEWER_IDLE)
            self.page_viewer_idle.set_status(message, error=True)
        self.nav_pill.set_over_video(False)
        self.nav_pill.set_live(False)
        self._sync_overlay_controls_state()

    def _toggle_receiver(self):
        if self.is_receiving:
            self._conn_hint_timer.stop()
            if self._clean_view_enabled:
                self._set_clean_view(False)
            self.audio_player.stop()
            self.engine.stop()
            self.is_receiving = False
            self._waiting_first_frame = False
            self.settings_sheet.set_connection_state(False)
            self._client_gamepad_enabled = False
            self.engine.set_client_gamepad_enabled(False)
            self.video_canvas.remote_control_enabled = False
            self.video_canvas.host_allows_input = False
            self.video_canvas.host_allows_gamepad = False
            self.video_canvas.host_allows_files = False
            self.view_workspace.update_peer_permissions({})
            self.video_canvas.clear_display()
            self.nav_pill.set_over_video(False)
            self.nav_pill.set_live(False)
            if self.mode == "viewer":
                self.stage_stack.setCurrentIndex(self.PAGE_VIEWER_IDLE)
            self._sync_overlay_controls_state()
            self._append_log("INFO", "Receptor desconectado pelo usuário.")
            return

        raw_recv_ip = self.settings_sheet.txt_recv_ip.text().strip()
        port = self.settings_sheet.spn_recv_port.value()
        target_ip, inline_port = parse_host_port(raw_recv_ip)
        if inline_port is not None:
            port = inline_port
            self.settings_sheet.spn_recv_port.setValue(port)
        pin = self.settings_sheet.txt_recv_pin.text().strip()
        clean_pin = normalize_pin(pin)

        if target_ip and not is_valid_ip(target_ip):
            resolved_ip = resolve_host_dualstack(target_ip, prefer_ipv6=bool(self._sender_global_ipv6))
            if resolved_ip and is_valid_ip(resolved_ip):
                target_ip = resolved_ip
            elif clean_pin:
                self._append_log(
                    "WARN",
                    f"[P2P] Endereço '{target_ip}' inválido ou incompleto. Alternando para Modo PIN Universal ('{pin}')...",
                )
                target_ip = ""
                self.settings_sheet.txt_recv_ip.setText("")
            else:
                msg = f"O endereço '{target_ip}' é inválido. Informe um IPv4, [IPv6]:porta ou PIN."
                self._append_log("ERROR", msg)
                self._fail_receiver(msg)
                return

        if not target_ip and not clean_pin:
            msg = "Informe o PIN de Acesso (6 dígitos) ou o IP do Transmissor."
            self._append_log("ERROR", msg)
            self._fail_receiver(msg)
            return

        # Exibe "Conectando..." imediatamente enquanto resolve P2P/STUN
        self._close_sheets()
        self.page_viewer_idle.set_status("")
        self.page_viewer_conn.reset()
        self.mode = "viewer"
        self.stage_stack.setCurrentIndex(self.PAGE_VIEWER_CONN)
        self.nav_pill.set_over_video(False)
        self._sync_overlay_controls_state()
        self.nav_pill.raise_()
        QApplication.processEvents()

        target_peer = None
        peer_info = None
        my_pub_ip = None
        relay_info = None
        eff_bind_port = port
        auth_pin = pin
        routing_pin_rx = clean_pin
        p2p_for_bye: Optional[P2PChannelClient] = None

        if not target_ip:
            p2p = P2PChannelClient()
            p2p_for_bye = p2p
            pre_pwd: Optional[str] = None
            pre_auth_salt_hex: str = ""

            # Consulta passiva (POST /p2p/presence) antes de acordar o Host: coleta a senha
            # enquanto o Host permanece em 0% GPU, evitando fallback prematuro de Relay e fila de SYN2.
            pres = p2p.check_host_availability(clean_pin, timeout=3.0)
            if pres.get("upgrade_required"):
                msg = "Este host exige DA-V versao 5.4.0 ou superior."
                self._append_log("WARN", f"[P2P] {msg}")
                self._fail_receiver(msg)
                return
            if pres.get("rate_limited"):
                msg = "Muitas tentativas de resolucao de PIN. Aguarde antes de tentar novamente."
                self._append_log("WARN", f"[P2P] {msg}")
                self._fail_receiver(msg)
                return
            if pres.get("available") and pres.get("mode") == "unattended" and pres.get("auth_salt"):
                pre_auth_salt_hex = str(pres.get("auth_salt") or "")
                pre_pwd = self._prompt_unattended_password(f"ID Fixo {pin}")
                if pre_pwd is None:
                    msg = "Conexao cancelada: senha de acesso nao informada."
                    self._append_log("INFO", msg)
                    self._fail_receiver(msg)
                    return
                auth_pin = derive_unattended_pake_key(
                    pre_pwd,
                    clean_pin,
                    bytes.fromhex(pre_auth_salt_hex),
                ).hex()

            self._append_log("INFO", f"[P2P] Alocando socket UDP e consultando STUN RFC 5389 para o PIN '{pin}'...")
            recv_ep = self.engine.prepare_receiver_socket(
                port, rendezvous_host=p2p.rendezvous_host, stun_port=p2p.stun_port
            )
            eff_bind_port = int(recv_ep.get("local_port") or port)
            my_pub_ip = str(recv_ep.get("public_ip") or "")

            res = p2p.resolve_receiver_target(
                clean_pin,
                eff_bind_port,
                node_name=self.hostname,
                endpoint_info=recv_ep,
            )

            if res and res.get("status") == "upgrade_required":
                self.engine._close_prepared_recv_sock()
                msg = "Este host exige DA-V versao 5.4.0 ou superior."
                self._append_log("WARN", f"[P2P] {msg}")
                self._fail_receiver(msg)
                return
            if res and res.get("status") == "rate_limited":
                self.engine._close_prepared_recv_sock()
                msg = "Muitas tentativas de resolucao de PIN. Aguarde antes de tentar novamente."
                self._append_log("WARN", f"[P2P] {msg}")
                self._fail_receiver(msg)
                return

            if res and res.get("status") == "paired":
                peer_info = res["peer"]
                relay_info = res.get("relay")
                my_pub_ip = str(res.get("your_public_ip") or my_pub_ip or "")
                peer_name = peer_info.get("node_name", "Transmissor")
                res_mode = str(res.get("mode") or peer_info.get("mode") or "ephemeral")
                auth_salt_hex = str(res.get("auth_salt") or "")
                if res_mode == "unattended" and auth_salt_hex:
                    if pre_pwd is not None:
                        if auth_salt_hex != pre_auth_salt_hex:
                            auth_pin = derive_unattended_pake_key(
                                pre_pwd,
                                clean_pin,
                                bytes.fromhex(auth_salt_hex),
                            ).hex()
                    else:
                        pwd = self._prompt_unattended_password(f"ID Fixo {pin}")
                        if pwd is None:
                            self.engine._close_prepared_recv_sock()
                            msg = "Conexao cancelada: senha de acesso nao informada."
                            self._append_log("INFO", msg)
                            self._fail_receiver(msg)
                            return
                        auth_pin = derive_unattended_pake_key(
                            pwd,
                            clean_pin,
                            bytes.fromhex(auth_salt_hex),
                        ).hex()
                self._append_log(
                    "SUCCESS",
                    f"[P2P] PIN '{pin}' pareado com '{peer_name}' "
                    f"(WAN {peer_info.get('public_ip')}:{peer_info.get('public_port')} | "
                    f"LAN {peer_info.get('local_ip')}:{peer_info.get('local_port')}).",
                )
            else:
                local_peer = self.beacon_service.find_peer_by_pin(clean_pin)
                if local_peer:
                    peer_target_ip = local_peer["ip"]
                    peer_target_port = int(local_peer.get("port", port))
                    target_peer = (peer_target_ip, peer_target_port)
                    meta = query_direct_endpoint_mode(
                        peer_target_ip,
                        peer_target_port,
                        timeout_sec=0.45,
                        expected_host_id=clean_pin,
                    )
                    if meta and meta.get("mode") == "unattended" and meta.get("auth_salt"):
                        host_id_meta = meta.get("host_id") or clean_pin
                        pwd = self._prompt_unattended_password(format_endpoint_display(peer_target_ip, peer_target_port))
                        if pwd is None:
                            self.engine._close_prepared_recv_sock()
                            msg = "Conexao cancelada: senha de acesso nao informada."
                            self._append_log("INFO", msg)
                            self._fail_receiver(msg)
                            return
                        auth_pin = derive_unattended_pake_key(
                            pwd,
                            host_id_meta,
                            bytes.fromhex(meta["auth_salt"]),
                        ).hex()
                    self._append_log(
                        "SUCCESS",
                        f"[P2P Local] Transmissor localizado via Beacon LAN: "
                        f"{local_peer.get('node_name')} em {peer_target_ip}:{peer_target_port}",
                    )
                else:
                    self.engine._close_prepared_recv_sock()
                    msg = f"PIN '{pin}' não encontrado. Confirme se o Transmissor está ativo."
                    self._append_log("WARN", f"[P2P] {msg}")
                    self._fail_receiver(msg)
                    return
        else:
            meta = query_direct_endpoint_mode(
                target_ip,
                port,
                timeout_sec=0.45,
                expected_host_id=clean_pin,
            )
            if meta and meta.get("mode") == "unattended" and meta.get("auth_salt"):
                target_host_id = meta.get("host_id") or clean_pin
                if target_host_id:
                    pwd = self._prompt_unattended_password(format_endpoint_display(target_ip, port))
                    if pwd is None:
                        msg = "Conexao cancelada: senha de acesso nao informada."
                        self._append_log("INFO", msg)
                        self._fail_receiver(msg)
                        return
                    auth_pin = derive_unattended_pake_key(
                        pwd,
                        target_host_id,
                        bytes.fromhex(meta["auth_salt"]),
                    ).hex()
            target_peer = (target_ip, port)

        self._decode_worker.reset_stream_state()

        def _on_raw_frame(frame_data, width, height, ts, is_kf):
            if isinstance(frame_data, bytes):
                self._decode_worker.submit(frame_data, width, height, is_keyframe=bool(is_kf))

        def _on_telem(fps, mbps, lat, pkts, frames):
            self.cur_fps = fps
            self.cur_mbps = mbps
            self.cur_lat = lat
            self.pkts_count = pkts
            self.frames_count = frames
            self.bridge.telemetry_ready.emit(fps, mbps, lat, pkts, frames)

        def _on_rx_p2p_status(remote_ip: str, remote_port: int, route_label: str):
            self.bridge.log_message.emit(
                "SUCCESS",
                f"[{route_label}] Fluxo estabelecido com {format_endpoint_display(remote_ip, remote_port)}.",
            )

        def _on_audio_pkt(audio_fid: int, tx_ts_us: int, audio_payload: bytes):
            self.audio_player.push_network_packet(audio_fid, tx_ts_us, audio_payload)

        if self.settings_sheet.chk_audio_rx.isChecked():
            self.audio_player.set_muted(False)
        else:
            self.audio_player.set_muted(True)
        self.audio_player.start()

        def _on_peer_bye_http_cb():
            if p2p_for_bye is not None and routing_pin_rx:
                r_tok = str((relay_info or {}).get("token") or "")
                p2p_for_bye.notify_peer_bye(routing_pin_rx, relay_token=r_tok, role="R", timeout=0.6)

        success = self.engine.start_receiver(
            eff_bind_port,
            auth_pin,
            _on_raw_frame,
            _on_telem,
            target_peer=target_peer,
            peer_info=peer_info,
            my_public_ip=my_pub_ip or None,
            relay_info=relay_info,
            on_p2p_status=_on_rx_p2p_status,
            on_audio_ready=_on_audio_pkt,
            routing_pin=routing_pin_rx,
            on_peer_bye_http=_on_peer_bye_http_cb,
        )
        if success:
            self.is_receiving = True
            self._last_rx_log_time = 0.0
            self._last_rx_log_frames = 0
            self._waiting_first_frame = True
            self.video_canvas.is_connected = True
            self.settings_sheet.set_connection_state(True)
            self.nav_pill.set_live(True)
            self._conn_hint_timer.start(3000)
            mode_str = (
                f"PIN Universal {pin}"
                if not target_ip
                else f"Direto {format_endpoint_display(target_ip, port)}"
            )
            self._append_log("INFO", f"Receptor ativo na porta UDP {eff_bind_port} ({mode_str}).")
        else:
            self.audio_player.stop()
            msg = f"Não foi possível iniciar o Receptor na porta UDP {eff_bind_port}."
            self._append_log("ERROR", msg)
            self._fail_receiver(msg)

    # ------------------------------------------------------------------------
    # CONTROLADOR DO TRANSMISSOR (SENDER) — P2P SINGLE-SOCKET & STANDBY
    # ------------------------------------------------------------------------
    def _toggle_sender(self):
        if self.is_sending:
            if self._unattended_session_active and self._presence_agent is not None and self._presence_agent.is_running:
                self._stop_active_unattended_engine_only()
                self._presence_agent.resume_socket_ownership()
                self._append_log(
                    "INFO",
                    "Sessao nao supervisionada encerrada; retornando a presenca passiva (0% GPU).",
                )
                return
            self._unattended_wake_timeout_timer.stop()
            self._sender_session_epoch += 1
            self._active_peer_endpoint = None
            if self._active_p2p_client:
                self._active_p2p_client.stop()
                self._active_p2p_client = None
            self.engine.stop()
            self.is_sending = False
            self._unattended_session_active = False
            self._approved_peer_count = 0
            self._approved_peer_label = ""
            self._clear_pending_approvals()
            if hasattr(self, "peer_roster_widget"):
                self.peer_roster_widget.update_roster([])
            self.settings_sheet.set_sending_state(False)
            self.page_sender.set_sending_state(False)
            self.nav_pill.set_live(False)
            if self.mode == "sender":
                self.nav_pill.set_swap_tooltip("Alternar para Modo Espectador")
            self.beacon_service.update_status(False)
            self._sync_overlay_controls_state()
            self._sync_host_banner()
            self._update_tray_visuals()
            self._append_log("INFO", "Compartilhamento de tela encerrado.")
            return

        self._launch_sender_session(unattended_secret=None)

    def _launch_sender_session(
        self,
        unattended_secret: Optional[UnattendedSecretBundle] = None,
        inherited_sock: Optional[object] = None,
        initial_packet: Optional[bytes] = None,
        initial_addr: Optional[Tuple[str, int]] = None,
        inherited_endpoint_info: Optional[Dict[str, object]] = None,
        initial_peer_info: Optional[dict] = None,
        initial_relay_info: Optional[dict] = None,
        initial_my_pub_ip: Optional[str] = None,
        skip_rendezvous_register: bool = False,
    ) -> bool:
        if self.is_receiving:
            self._toggle_receiver()

        is_unattended = unattended_secret is not None
        if not is_unattended and self._presence_agent is not None and self._presence_agent.is_running:
            # Libera a porta 9000 caso o usuario inicie compartilhamento efemero manual
            self._stop_passive_unattended_presence()

        if is_unattended and unattended_secret is not None:
            target_ip = ""
            target_port = self.default_port
            pake_pin = unattended_secret.pake_secret_hex
            reg_pin = unattended_secret.host_id
            display_pin = unattended_secret.host_id
        else:
            raw_send_ip = self.settings_sheet.txt_send_ip.text().strip()
            target_port = self.settings_sheet.spn_send_port.value()
            target_ip, send_inline_port = parse_host_port(raw_send_ip)
            if send_inline_port is not None:
                target_port = send_inline_port
                self.settings_sheet.spn_send_port.setValue(target_port)
            if target_ip and not is_valid_ip(target_ip):
                resolved_tx = resolve_host_dualstack(target_ip, prefer_ipv6=bool(self._sender_global_ipv6))
                if resolved_tx:
                    target_ip = resolved_tx
            pake_pin = self.settings_sheet.txt_send_pin.text().strip()
            reg_pin = pake_pin
            display_pin = pake_pin

        res_text = self.settings_sheet.cmb_res.currentText()
        m_res = re.search(r"(\d{3,5})x(\d{3,5})", res_text)
        if m_res:
            w = max(320, int(m_res.group(1)) & ~1)
            h = max(240, int(m_res.group(2)) & ~1)
        else:
            w, h = 1280, 720
        fps = 60 if "60 FPS" in self.settings_sheet.cmb_fps.currentText() else 30

        bitrate_text = self.settings_sheet.cmb_bitrate.currentText()
        bitrate_kbps = 12000
        if "25000" in bitrate_text:
            bitrate_kbps = 25000
        elif "16000" in bitrate_text:
            bitrate_kbps = 16000
        elif "8000" in bitrate_text:
            bitrate_kbps = 8000

        codec_text = self.settings_sheet.cmb_codec.currentText()
        codec_type = (
            "h264_nvenc"
            if "H.264" in codec_text
            else ("hevc_nvenc" if "HEVC" in codec_text else ("raw" if "RAW" in codec_text else "jpeg"))
        )
        monitor_index = self.settings_sheet.cmb_monitor.currentIndex()
        sender_bind_port = self.default_port if not target_ip else target_port

        def _on_sender_stats(frames_sent, cur_fps, cur_mbps, packets, codec="NVENC", frame_kb=24):
            self.bridge.sender_stats.emit(frames_sent, cur_fps, cur_mbps, packets, 75, frame_kb)

        def _on_tx_p2p_locked(remote_ip: str, remote_port: int, mode_tag: str):
            self.bridge.log_message.emit(
                "SUCCESS",
                f"[{mode_tag}] Túnel de transmissão confirmado -> {format_endpoint_display(remote_ip, remote_port)}",
            )
            self.target_updated_signal.emit(remote_ip, remote_port, mode_tag)

        unattended_perms_dict = (
            sanitize_unattended_permissions(unattended_secret.permissions).to_dict()
            if (is_unattended and unattended_secret is not None)
            else None
        )
        fidelity_profile = (
            str(self.settings_sheet.cmb_fidelity.currentData() or "auto")
            if hasattr(self.settings_sheet, "cmb_fidelity")
            else "auto"
        )
        success = self.engine.start_sender(
            target_ip,
            target_port,
            pake_pin,
            width=w,
            height=h,
            fps=fps,
            bitrate_kbps=bitrate_kbps,
            on_sender_stats=_on_sender_stats,
            codec_type=codec_type,
            monitor_index=monitor_index,
            bind_port=sender_bind_port,
            on_p2p_event=_on_tx_p2p_locked,
            on_log=lambda lvl, msg: self.bridge.log_message.emit(lvl, msg),
            audio_enabled=self.settings_sheet.chk_audio_tx.isChecked(),
            require_host_approval=False if is_unattended else (os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1"),
            auth_mode="unattended" if is_unattended else "interactive",
            host_id=unattended_secret.host_id if (is_unattended and unattended_secret is not None) else "",
            auth_salt_hex=unattended_secret.auth_salt_hex if (is_unattended and unattended_secret is not None) else "",
            unattended_perms=unattended_perms_dict,
            routing_pin=reg_pin,
            inherited_sock=inherited_sock,  # type: ignore[arg-type]
            initial_packet=initial_packet,
            initial_addr=initial_addr,
            inherited_endpoint_info=inherited_endpoint_info,
            fidelity_profile=fidelity_profile,
        )
        if not success:
            err = f"Falha ao iniciar o Transmissor ({target_ip}:{target_port})."
            self._append_log("ERROR", err)
            self.page_sender.set_status(err, error=True)
            return False

        self._sender_session_epoch += 1
        session_epoch = self._sender_session_epoch
        self._active_peer_endpoint = None
        self._active_route_mode = ""
        self.is_sending = True
        self._unattended_session_active = is_unattended
        self._last_tx_log_time = 0.0
        self._last_tx_log_frames = 0
        self._tx_mbps_sum = 0.0
        self._tx_mbps_samples = 0
        if is_unattended:
            details = f"Standby 0% GPU · ID Fixo {display_pin} (Aguardando)"
            card_status = details
            if unattended_perms_dict is not None:
                self.settings_sheet.sync_remote_permissions(unattended_perms_dict)
        elif target_ip:
            details = f"{w}x{h} @ {fps}fps [{codec_type.upper()}] -> {target_ip}:{target_port}"
            card_status = f"Transmitindo para {target_ip}:{target_port}"
        else:
            details = f"{w}x{h} @ {fps}fps [{codec_type.upper()}] (Standby · Aguardando PIN {display_pin})"
            card_status = f"Transmissão pronta · Chave {display_pin}"

        self.settings_sheet.set_sending_state(True, details)
        self.page_sender.set_sending_state(True, card_status)
        self.nav_pill.set_live(True)
        if self.mode == "sender":
            self.nav_pill.set_swap_tooltip("Encerre a transmissão antes de alternar de modo")
        self._sync_overlay_controls_state()
        self._sync_host_banner()
        self._update_tray_visuals()
        self.beacon_service.update_status(True)
        dest_str = (
            f"Standby Nao Supervisionado (ID Fixo {display_pin})"
            if is_unattended
            else (f"{target_ip}:{target_port}" if target_ip else "Modo P2P Universal (PIN protegido)")
        )
        self._append_log("INFO", f"Transmissor iniciado ({dest_str}).")

        if initial_peer_info:
            self.engine.pair_sender_peer(
                peer_info=initial_peer_info,
                my_public_ip=initial_my_pub_ip,
                relay_info=initial_relay_info or initial_peer_info.get("_relay"),
            )

        if skip_rendezvous_register:
            return True

        def _bg_register_sender():
            def _emit_log(level: str, msg: str):
                if not self._is_closing:
                    try:
                        self.bridge.log_message.emit(level, msg)
                    except RuntimeError:
                        pass

            try:
                ep_info = self.engine.wait_sender_endpoint(timeout=3.0)
                if self._is_closing or not self.is_sending or session_epoch != self._sender_session_epoch:
                    return

                p2p = P2PChannelClient()
                if self._is_closing or not self.is_sending or session_epoch != self._sender_session_epoch:
                    p2p.stop()
                    return
                self._active_p2p_client = p2p
                clean_pin = normalize_pin(reg_pin)
                eff_local_port = int((ep_info or {}).get("local_port") or sender_bind_port)
                if eff_local_port != self.beacon_service.stream_port:
                    self.beacon_service.stream_port = eff_local_port

                reg_holder = {}

                def _on_receiver_paired(peer: dict):
                    if self._is_closing or not self.is_sending or session_epoch != self._sender_session_epoch:
                        return
                    my_pub_ip = reg_holder.get("your_public_ip") or (ep_info or {}).get("public_ip")
                    node_name = peer.get("node_name", "Receptor Remoto")
                    _emit_log(
                        "INFO",
                        f"[P2P] Receptor '{node_name}' solicitou conexao via PIN. Aguardando handshake e aprovacao do Host...",
                    )
                    self.engine.pair_sender_peer(
                        peer_info=peer,
                        my_public_ip=str(my_pub_ip) if my_pub_ip else None,
                        relay_info=peer.get("_relay"),
                    )

                reg = p2p.register_as_sender(
                    clean_pin,
                    eff_local_port,
                    node_name=self.hostname,
                    on_paired_callback=_on_receiver_paired,
                    endpoint_info=ep_info,
                    mode="unattended" if is_unattended else "ephemeral",
                    owner_proof=unattended_secret.owner_proof if (is_unattended and unattended_secret is not None) else "",
                    auth_salt=unattended_secret.auth_salt_hex if (is_unattended and unattended_secret is not None) else "",
                    auto_keepalive=is_unattended,
                    host_pubkey_hex=unattended_secret.host_pubkey_hex if (is_unattended and unattended_secret is not None) else "",
                    sign_challenge_fn=(
                        unattended_secret.sign_challenge
                        if (is_unattended and unattended_secret is not None and unattended_secret.ed25519_priv_bytes)
                        else None
                    ),
                    on_peer_bye_callback=lambda evt: self.presence_peer_bye_signal.emit(dict(evt or {})),
                )
                if self._is_closing or not self.is_sending or session_epoch != self._sender_session_epoch:
                    p2p.stop()
                    return
                if reg and reg.get("status") == "conflict":
                    _emit_log(
                        "WARN",
                        "[P2P] Identificador selecionado ja esta em uso no Rendezvous.",
                    )
                    self._rendezvous_online = True
                    return
                if reg:
                    self._rendezvous_online = True
                    reg_holder.update(reg)
                    pub_ep_str = format_endpoint_display(
                        str(reg.get("your_public_ip") or ""),
                        int((ep_info or {}).get("public_port", eff_local_port)),
                    )
                    nat_str = (ep_info or {}).get("nat_type", "auto")
                    pub_v6 = (ep_info or {}).get("public_ipv6")
                    pub_v6_p = int((ep_info or {}).get("public_ipv6_port") or eff_local_port)
                    if pub_v6:
                        self._sender_global_ipv6 = str(pub_v6)
                        self._sender_global_ipv6_port = pub_v6_p
                        QTimer.singleShot(
                            0,
                            lambda v6=str(pub_v6): self.page_sender.set_ipv6_direct_available(True, v6),
                        )
                        _emit_log(
                            "INFO",
                            f"[IPv6 Direto] Endereco global ativo em [{pub_v6}]:{pub_v6_p}.",
                        )
                    _emit_log(
                        "SUCCESS",
                        f"[P2P] Sessao ativa no Rendezvous (Endpoint Publico: {pub_ep_str} · NAT: {nat_str}).",
                    )
                else:
                    self._rendezvous_online = False
                    pub_v6 = (ep_info or {}).get("public_ipv6") or get_local_ipv6()
                    pub_v6_p = int((ep_info or {}).get("public_ipv6_port") or eff_local_port)
                    if pub_v6:
                        self._sender_global_ipv6 = str(pub_v6)
                        self._sender_global_ipv6_port = pub_v6_p
                        QTimer.singleShot(
                            0,
                            lambda v6=str(pub_v6): self.page_sender.set_ipv6_direct_available(True, v6),
                        )
                        _emit_log(
                            "WARN",
                            f"[P2P] Rendezvous indisponivel; use 'Copiar Link Direto IPv6' ([{pub_v6}]:{pub_v6_p}).",
                        )
                    else:
                        _emit_log(
                            "WARN",
                            "[P2P] Servidor Rendezvous indisponivel no momento; use IP direto na rede local + PIN.",
                        )
            except Exception as exc:
                _emit_log("DEBUG", f"[P2P] Aviso no registro assíncrono: {exc}")

        threading.Thread(target=_bg_register_sender, daemon=True, name=f"P2P-Reg-{display_pin}").start()
        return True

    # ------------------------------------------------------------------------
    # SINAIS E ATUALIZACOES DE TELEMETRIA DA INTERFACE
    # ------------------------------------------------------------------------
    @Slot(object, float, float, float, int, int)
    def _on_frame_rendered(self, img, fps: float, mbps: float, lat: float, pkts: int, frames: int):
        self.cur_fps = fps
        self.cur_mbps = mbps
        self.cur_lat = lat
        self.pkts_count = pkts
        self.frames_count = frames
        self.video_canvas.update_frame(img, fps, mbps, lat, pkts, frames)
        self.view_tupa.cur_fps = fps

    @Slot(object)
    def _on_decoded_frame(self, img):
        self.video_canvas.update_frame(
            img,
            self.cur_fps,
            self.cur_mbps,
            self.cur_lat,
            self.pkts_count,
            self.frames_count,
        )

    @Slot(str, int, str)
    def _on_target_updated(self, ip: str, port: int, mode_tag: str):
        if not self.is_sending:
            return
        # Preserva txt_send_ip e spn_send_port intactos para que reinicios futuros em Modo PIN
        # continuem executando descoberta STUN e registro limpo na porta padrao.
        self._active_peer_endpoint = (ip, int(port))
        self._active_route_mode = str(mode_tag or "")
        res_txt = self.settings_sheet.cmb_res.currentText().split()[0]
        fps_txt = self.settings_sheet.cmb_fps.currentText().split()[0]
        ep_disp = format_endpoint_display(ip, int(port))
        details = f"{res_txt} @ {fps_txt} [{mode_tag} -> {ep_disp}]"
        self.settings_sheet.set_sending_state(True, details)
        self.page_sender.set_sending_state(True, f"Transmitindo -> {ep_disp}")
        self._sync_host_banner()

    @Slot(float, float, float, int, int)
    def _on_telemetry_updated(self, fps: float, mbps: float, lat: float, pkts: int, frames: int):
        self.cur_fps = fps
        self.cur_mbps = mbps
        self.cur_lat = lat
        self.pkts_count = pkts
        self.frames_count = frames
        self.video_canvas.update_telemetry_only(fps, mbps, lat, pkts, frames)
        self.view_tupa.cur_fps = fps

        now = time.perf_counter()
        if now - self._last_rx_log_time >= 2.0:
            elapsed = now - self._last_rx_log_time
            d_frames = frames - self._last_rx_log_frames
            smooth_fps = d_frames / elapsed if elapsed > 0 else fps
            self._last_rx_log_time = now
            self._last_rx_log_frames = frames
            self._append_log(
                "TELEMETRY-RX",
                f"Recepção: {smooth_fps:.1f} FPS | {mbps:.2f} Mbps | Latência: {lat:.2f} ms | "
                f"Quadros: {frames} | Pacotes: {pkts}",
            )

    @Slot(int, float, float, int, int, int)
    def _on_sender_stats_updated(
        self,
        frames: int,
        fps: float,
        mbps: float,
        packets: int,
        quality: int = 75,
        frame_kb: int = 32,
    ):
        self.cur_fps = fps
        self.cur_mbps = mbps
        self.frames_count = frames
        self.pkts_count = packets

        self.settings_sheet.update_stats(fps, mbps, frames, packets)
        self.page_sender.update_live_stats(fps, mbps)
        self.video_canvas.sender_quality = quality
        self.video_canvas.sender_frame_kb = frame_kb
        self.view_tupa.cur_fps = fps

        now = time.perf_counter()
        if self._last_tx_log_time == 0.0:
            self._last_tx_log_time = now
            self._last_tx_log_frames = frames
            self._tx_mbps_sum = 0.0
            self._tx_mbps_samples = 0
            return

        if frames > 0:
            self._tx_mbps_sum += mbps
            self._tx_mbps_samples += 1

        if now - self._last_tx_log_time >= 2.0:
            elapsed = now - self._last_tx_log_time
            d_frames = max(0, frames - self._last_tx_log_frames)
            smooth_fps = d_frames / elapsed if elapsed > 0 else fps
            avg_mbps = (
                (self._tx_mbps_sum / self._tx_mbps_samples)
                if self._tx_mbps_samples > 0
                else mbps
            )
            self._last_tx_log_time = now
            self._last_tx_log_frames = frames
            self._tx_mbps_sum = 0.0
            self._tx_mbps_samples = 0
            # D1-D: silencia spam TELEMETRY-TX em repouso (0.0 FPS / 0 quadros)
            if frames > 0 or d_frames > 0:
                self._append_log(
                    "TELEMETRY-TX",
                    f"Envio: {smooth_fps:.1f} FPS | {avg_mbps:.2f} Mbps | {frame_kb} KB/quadro | "
                    f"Quadros: {frames} | Pacotes: {packets}",
                )

    @Slot(object)
    def _on_tupa_metrics_updated(self, snap: TupaMetricsSnapshot):
        self.view_tupa.update_tupa_metrics(snap)

    @Slot(list)
    def _on_peers_discovered(self, peers: list):
        self.view_discovery.update_peers(peers)
        self.stats_sheet.set_peer_count(len(peers))

    def _quick_connect_peer(self, ip: str, port: int):
        # D1-D: nunca estabelece conexao automaticamente ao detectar/selecionar host conhecido;
        # preenche o destino e exige confirmacao explicita com chave de acesso pelo usuario.
        if self.is_sending:
            self._toggle_sender()
        if self.is_receiving:
            self._toggle_receiver()
        ep_disp = format_endpoint_display(ip, int(port))
        self.settings_sheet.set_target(ip, port)
        self.page_viewer_idle.set_access_key(ep_disp)
        self._set_mode("viewer")
        self._close_sheets()
        self.page_viewer_idle.set_status(
            f"Host {ep_disp} selecionado — informe o PIN ou ID Fixo/senha e clique em Conectar."
        )
        self._append_log(
            "INFO",
            f"Host {ep_disp} selecionado para conexao manual (requer chave de acesso).",
        )

    def _manual_refresh_peers(self):
        self._append_log("INFO", "Executando varredura ativa na sub-rede local (Beacon UDP 9005)...")
        self.beacon_service.trigger_subnet_sweep()
        peers = self.beacon_service.get_peers()
        self._on_peers_discovered(peers)
        if not peers:
            self._append_log("WARN", "Nenhum host ativo respondeu na sub-rede local.")

    def _regenerate_pin(self):
        self.my_pin = generate_secure_pin()
        self.settings_sheet.update_pin(self.my_pin)
        self.settings_sheet.txt_recv_pin.setText(self.my_pin)
        self.beacon_service.update_status(self.is_sending)
        self.page_sender.flash_copied("Novo PIN criptografico gerado")
        self._append_log("INFO", "Novo codigo PIN criptografico gerado (oculto nos registros).")

    def _check_firewall_status(self):
        try:
            import subprocess
            if sys.platform == "win32":
                res = subprocess.run(
                    'netsh advfirewall firewall show rule name="DA-V Video Streaming"',
                    shell=True,
                    capture_output=True,
                    text=True,
                )
                if res.returncode == 0:
                    self._append_log(
                        "SUCCESS",
                        "Windows Firewall: Regras de entrada UDP (9000-9020 / 9005) ativas.",
                    )
                else:
                    self._append_log(
                        "WARN",
                        "Windows Firewall: Regra UDP não encontrada. Use 'Liberar Portas' na aba Sistema ou Registros.",
                    )
            else:
                from src.dav.kernel.linux_platform import check_dav_firewall_ports

                backend, fw_ok, fw_msg = check_dav_firewall_ports()
                self._append_log("SUCCESS" if fw_ok else "INFO", fw_msg)
        except Exception as exc:
            self._append_log("WARN", f"Verificação de Firewall ignorada: {exc}")

    def _fix_firewall(self):
        if sys.platform == "win32":
            self._append_log("INFO", "Solicitando elevação UAC para liberar portas UDP 9000-9020 e 9005...")
            try:
                import ctypes
                ps_script = os.path.join(_PROJECT_ROOT, "scripts", "setup_firewall.ps1")
                if os.path.isfile(ps_script):
                    params = f'-NoProfile -ExecutionPolicy Bypass -File "{ps_script}"'
                else:
                    exe_scope = (
                        f' program="{os.path.abspath(sys.executable)}"'
                        if getattr(sys, "frozen", False)
                        else ""
                    )
                    inline_cmd = (
                        'netsh advfirewall firewall delete rule name="DA-V Video Streaming" | Out-Null; '
                        'netsh advfirewall firewall delete rule name="DA-V LAN Beacon" | Out-Null; '
                        f'netsh advfirewall firewall add rule name="DA-V Video Streaming" dir=in action=allow protocol=UDP localport=9000-9020,19000-19010 profile=private{exe_scope} | Out-Null; '
                        f'netsh advfirewall firewall add rule name="DA-V LAN Beacon" dir=in action=allow protocol=UDP localport=9005 profile=private remoteip=localsubnet{exe_scope} | Out-Null'
                    )
                    params = f'-NoProfile -ExecutionPolicy Bypass -Command "{inline_cmd}"'
                ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe", params, None, 1)
                self._append_log("SUCCESS", "Confirme a janela de Administrador para concluir a liberação.")
                QTimer.singleShot(4000, self._check_firewall_status)
            except Exception as exc:
                self._append_log("ERROR", f"Falha ao abrir configurador de Firewall: {exc}")
        else:
            from src.dav.kernel.linux_platform import build_firewall_unlock_hint, inspect_uinput_status
            from src.dav.modules.remote_desktop.elevation import _build_pkexec_command

            pkexec_bin = shutil.which("pkexec")
            uinfo = inspect_uinput_status()
            hint = build_firewall_unlock_hint()
            if pkexec_bin:
                try:
                    import getpass
                    user_name = getpass.getuser()
                    if getattr(sys, "frozen", False):
                        cmd_args = ["--apply-linux-setup", "--firewall"]
                        if uinfo.get("needs_permission"):
                            cmd_args.append("--uinput")
                        cmd_args.extend(["--user", user_name])
                        exe = os.path.abspath(sys.executable)
                    else:
                        exe = sys.executable
                        cmd_args = ["-m", "src.dav.kernel.linux_platform", "--apply-host-setup", "--firewall"]
                        if uinfo.get("needs_permission"):
                            cmd_args.append("--uinput")
                        cmd_args.extend(["--user", user_name])
                    full_cmd = _build_pkexec_command(pkexec_bin, exe, cmd_args)
                    self._append_log("INFO", "Solicitando autorização única via Polkit para liberar firewall e /dev/uinput...")
                    subprocess.Popen(full_cmd, cwd=_PROJECT_ROOT, stdin=subprocess.DEVNULL, close_fds=True)
                    QTimer.singleShot(4500, self._check_firewall_status)
                    return
                except Exception as exc:
                    self._append_log("WARN", f"Polkit indisponível ({exc}). Comando manual abaixo:")
            self._append_log("INFO", f"No Linux, execute: {hint}")

    def _run_loopback_diagnostic(self):
        self._append_log("INFO", "Iniciando autodiagnóstico de Loopback em 127.0.0.1...")
        self.settings_sheet.set_target("127.0.0.1", self.default_port, self.my_pin)
        self.settings_sheet.txt_send_ip.setText("127.0.0.1")
        self.settings_sheet.spn_send_port.setValue(self.default_port)
        self.settings_sheet.txt_send_pin.setText(self.my_pin)
        self._toggle_receiver()
        time.sleep(0.1)
        self._toggle_sender()

    def _append_log(self, level: str, text: str):
        self.view_troubleshoot.append_log(level, text)

    def closeEvent(self, event):
        if hasattr(self, "video_canvas"):
            self.video_canvas.release_pointer_lock()
        if self._should_minimize_to_tray_on_close():
            # D1-D: encerra obrigatoriamente qualquer sessao receptora (enviando 3x PEER_BYE + HTTP peer_bye)
            # antes de ocultar a janela na bandeja do sistema.
            if self.is_receiving:
                self._toggle_receiver()
            app = QApplication.instance()
            if app is not None:
                app.setQuitOnLastWindowClosed(False)
            event.ignore()
            self.hide()
            if not self.is_sending and self.unattended_store.load_unattended_secret() is not None:
                self._start_passive_unattended_presence()
            self._update_tray_visuals()
            try:
                if self._tray_icon is not None:
                    status_tray = self.unattended_store.get_public_status()
                    host_id = status_tray.get("host_id", "")
                    if status_tray.get("enabled") and status_tray.get("has_password"):
                        tray_msg = f"Presenca Passiva (0% GPU) ativa para ID Fixo {host_id}. Use o icone da bandeja para abrir ou sair."
                    else:
                        tray_msg = "DA-V minimizado na bandeja. Configure uma senha em Acesso Nao Supervisionado quando quiser aceitar conexoes."
                    self._tray_icon.showMessage(
                        "DA-V em Segundo Plano",
                        tray_msg,
                        QSystemTrayIcon.MessageIcon.Information,
                        3000,
                    )
            except Exception:
                pass
            return

        self._is_closing = True
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(True)
        self._sender_session_epoch += 1
        if hasattr(self, "_fw_init_timer"):
            self._fw_init_timer.stop()
        if hasattr(self, "_upd_init_timer"):
            self._upd_init_timer.stop()
        self._conn_hint_timer.stop()
        self._clear_pending_approvals()
        if getattr(self, "hotkey_manager", None) is not None:
            try:
                self.hotkey_manager.shutdown()
            except Exception:
                pass
        self._stop_passive_unattended_presence()
        if self._active_p2p_client:
            self._active_p2p_client.stop()
        if hasattr(self, "tupa_checker") and self.tupa_checker:
            self.tupa_checker.stop()
        if hasattr(self, "view_tupa") and self.view_tupa and hasattr(self.view_tupa, "stop"):
            self.view_tupa.stop()
        if hasattr(self, "_decode_worker") and self._decode_worker:
            self._decode_worker.stop()
        if hasattr(self, "beacon_service") and self.beacon_service:
            self.beacon_service.on_peers_updated = None
            self.beacon_service.stop()
        if hasattr(self, "host_banner") and self.host_banner:
            self.host_banner.close()
        if hasattr(self, "audio_player") and self.audio_player:
            self.audio_player.stop()
        if hasattr(self, "engine") and self.engine:
            self.engine.stop()
        if self._tray_icon is not None:
            try:
                self._tray_icon.hide()
            except Exception:
                pass
        event.accept()
