# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
DA-V Glass Design System - Overlay Sheets
Autor: Dante Ferraz (MonoTech)

Folhas tecnicas sobrepostas em vidro escuro translucido:
- SettingsSheet: Configuracoes de Receptor, Transmissor e Sistema
- StatsSheet: Telemetria TUPA, Dispositivos LAN e Registros / Diagnostico
"""

from __future__ import annotations

from typing import List, Optional

from src.dav.modules.capture.service import enumerate_system_monitors
from src.dav.modules.remote_desktop.hotkey_config import (
    DEFAULT_HOST_TOGGLE_KEYBOARD,
    DEFAULT_HOST_TOGGLE_MOUSE,
    DEFAULT_VIEWER_TOGGLE_KEYBOARD,
    DEFAULT_VIEWER_TOGGLE_MOUSE,
    HotkeyConfig,
    validate_hotkey_candidate,
)
from src.dav.modules.remote_desktop.security_gate import is_remote_shell_policy_enabled
from src.ui.qt_compat import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QKeySequence,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
    Qt,
    Signal,
)
from src.ui.glass import qss
from src.ui.glass import tokens as T
from src.ui.glass.widgets import (
    CardPage,
    GlassButton,
    GlassScrollArea,
    GlassSegmented,
)
from src.ui.views.discovery_view import DiscoveryView
from src.ui.views.troubleshoot_view import TroubleshootView
from src.ui.views.tupa_view import TupaView


class BaseOverlaySheet(CardPage):
    """Base de folha modal translucida com abas segmentadas e area rolavel."""

    close_requested = Signal()

    def __init__(self, tabs: List[str], parent=None):
        super().__init__(parent, dark=True, frac=T.SHEET_FRAC)
        self._last_qss_scale = -1.0

        lay = self.card.content_layout
        lay.setSpacing(T.px(18, 1.0, 6))

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        self.btn_close = GlassButton(
            "Fechar",
            design_w=138,
            design_h=54,
            design_font=T.FONT_HINT,
            parent=self.card,
        )
        self.btn_close.setToolTip("Fechar painel (Esc)")
        self.btn_close.clicked.connect(self.close_requested.emit)

        self._left_balance = QWidget(self.card)
        self._left_balance.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._left_balance.setStyleSheet("background: transparent;")
        self._left_balance.setFixedWidth(self.btn_close.width())

        self.segmented = GlassSegmented(tabs, parent=self.card)

        header_row.addWidget(self._left_balance)
        header_row.addStretch(1)
        header_row.addWidget(self.segmented, alignment=Qt.AlignmentFlag.AlignCenter)
        header_row.addStretch(1)
        header_row.addWidget(self.btn_close, alignment=Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(header_row)

        self.scroll = GlassScrollArea(self.card)
        self.stack = QStackedWidget(self.scroll.body)
        self.scroll.body_layout.addWidget(self.stack, stretch=1)
        lay.addWidget(self.scroll, stretch=1)

        self.segmented.selected.connect(self.stack.setCurrentIndex)

    def set_tab(self, index: int) -> None:
        if 0 <= index < self.stack.count():
            self.segmented.set_current(index)
            self.stack.setCurrentIndex(index)

    def set_ui_scale(self, scale: float) -> None:
        super().set_ui_scale(scale)
        self.card.content_layout.setSpacing(T.px(18, scale, 6))
        self._left_balance.setFixedWidth(self.btn_close.width())
        if abs(scale - self._last_qss_scale) >= 0.02:
            self._last_qss_scale = scale
            self.stack.setStyleSheet(qss.sheet_qss(scale))

    def mousePressEvent(self, event):
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        if not self.card.geometry().contains(pos):
            self.close_requested.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _refresh_button_style(btn: QPushButton) -> None:
    style = btn.style()
    style.unpolish(btn)
    style.polish(btn)
    btn.update()


def _compact_field(widget: QWidget) -> QWidget:
    widget.setMinimumWidth(0)
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    if isinstance(widget, QComboBox):
        widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        widget.setMinimumContentsLength(10)
    return widget


class SettingsSheet(BaseOverlaySheet):
    """Folha de configuracoes: Receptor, Transmissor e Sistema."""

    connect_toggled = Signal()
    send_toggled = Signal()
    hud_toggled = Signal(bool)
    hud_mode_changed = Signal(str)
    clean_view_toggled = Signal(bool)
    hide_local_cursor_toggled = Signal(bool)
    auto_fps_mouse_toggled = Signal(bool)
    audio_rx_toggled = Signal(bool)
    audio_tx_toggled = Signal(bool)
    fullscreen_requested = Signal()
    scale_mode_requested = Signal()
    screenshot_requested = Signal()
    copy_pin_requested = Signal()
    copy_invite_requested = Signal()
    regenerate_pin_requested = Signal()
    check_firewall_requested = Signal()
    fix_firewall_requested = Signal()
    loopback_requested = Signal()
    export_logs_requested = Signal()
    check_update_requested = Signal()
    about_requested = Signal()
    remote_perms_changed = Signal(dict)
    admin_elevation_requested = Signal()
    panic_revoke_requested = Signal()
    open_gamepad_tester_requested = Signal()
    lan_beacon_toggled = Signal(bool)
    unattended_config_requested = Signal()
    copy_host_id_requested = Signal()
    tray_mode_toggled = Signal(bool)
    autostart_toggled = Signal(bool)
    hotkeys_saved = Signal(dict)
    hotkeys_reset_requested = Signal()
    copy_wayland_hotkey_snippet_requested = Signal()

    def __init__(
        self,
        local_ip: str,
        default_port: int,
        target_default_port: int,
        initial_pin: str,
        engine_tag: str,
        version_str: str,
        parent=None,
    ):
        super().__init__(["Receptor", "Transmissor", "Sistema"], parent=parent)
        self._local_ip = local_ip
        self._default_port = default_port
        self._target_default_port = target_default_port
        self._initial_pin = initial_pin
        self._engine_tag = engine_tag
        self._version_str = version_str
        self._is_sending = False

        self.stack.addWidget(self._build_receiver_tab())
        self.stack.addWidget(self._build_sender_tab())
        self.stack.addWidget(self._build_system_tab())
        self.set_ui_scale(1.0)

    def _build_receiver_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(14)

        conn_group = QGroupBox("Conexão Manual do Receptor")
        grid = QGridLayout(conn_group)
        grid.setSpacing(10)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        grid.addWidget(QLabel("IP do Transmissor:"), 0, 0)
        self.txt_recv_ip = QLineEdit("")
        self.txt_recv_ip.setPlaceholderText("Vazio p/ PIN P2P, IPv4 ou [IPv6]:porta")
        grid.addWidget(_compact_field(self.txt_recv_ip), 0, 1)

        grid.addWidget(QLabel("Porta UDP:"), 0, 2)
        self.spn_recv_port = QSpinBox()
        self.spn_recv_port.setRange(1024, 65535)
        self.spn_recv_port.setValue(self._default_port)
        grid.addWidget(_compact_field(self.spn_recv_port), 0, 3)

        grid.addWidget(QLabel("PIN de Acesso:"), 1, 0)
        self.txt_recv_pin = QLineEdit(self._initial_pin)
        self.txt_recv_pin.setPlaceholderText("PIN ex: 845-747")
        self.txt_recv_pin.textChanged.connect(self._on_recv_pin_changed)
        grid.addWidget(_compact_field(self.txt_recv_pin), 1, 1)

        self.btn_recv_toggle = QPushButton("Conectar e Assistir")
        self.btn_recv_toggle.clicked.connect(self.connect_toggled.emit)
        grid.addWidget(self.btn_recv_toggle, 1, 2, 1, 2)

        lay.addWidget(conn_group)

        display_group = QGroupBox("Exibição e Atalhos do Player")
        disp_lay = QVBoxLayout(display_group)
        disp_lay.setSpacing(10)

        row_hud = QHBoxLayout()
        row_hud.setSpacing(12)
        self.chk_hud = QCheckBox("Exibir HUD de telemetria sobre o vídeo")
        self.chk_hud.setChecked(True)
        self.chk_hud.toggled.connect(self.hud_toggled.emit)
        row_hud.addWidget(self.chk_hud)

        row_hud.addStretch(1)
        row_hud.addWidget(QLabel("Estilo do HUD:"))
        self.cmb_hud_mode = QComboBox()
        self.cmb_hud_mode.addItems(["Pílula Compacta (Padrão)", "Painel Completo (F2)"])
        self.cmb_hud_mode.currentIndexChanged.connect(
            lambda idx: self.hud_mode_changed.emit("pill" if idx == 0 else "full")
        )
        row_hud.addWidget(_compact_field(self.cmb_hud_mode))
        disp_lay.addLayout(row_hud)

        self.chk_audio_rx = QCheckBox("Reproduzir áudio do sistema remoto (Opus Low-Delay)")
        self.chk_audio_rx.setChecked(True)
        self.chk_audio_rx.toggled.connect(self.audio_rx_toggled.emit)
        disp_lay.addWidget(self.chk_audio_rx)

        self.chk_hide_local_cursor = QCheckBox(
            "Ocultar cursor local do cliente no modo interativo (evita cursor duplicado)"
        )
        self.chk_hide_local_cursor.setChecked(True)
        self.chk_hide_local_cursor.toggled.connect(self.hide_local_cursor_toggled.emit)
        disp_lay.addWidget(self.chk_hide_local_cursor)

        self.chk_auto_fps_mouse = QCheckBox(
            "Mouse FPS 360° automático em jogos 3D (Ctrl+Alt+M alterna ou libera cursor)"
        )
        self.chk_auto_fps_mouse.setChecked(True)
        self.chk_auto_fps_mouse.toggled.connect(self.auto_fps_mouse_toggled.emit)
        disp_lay.addWidget(self.chk_auto_fps_mouse)

        self.chk_clean_view = QCheckBox(
            "Modo Visão Limpa — ocultar toda a interface sobre o vídeo (Ctrl+Alt+H)"
        )
        self.chk_clean_view.setChecked(False)
        self.chk_clean_view.toggled.connect(self.clean_view_toggled.emit)
        disp_lay.addWidget(self.chk_clean_view)

        act_grid = QGridLayout()
        act_grid.setSpacing(8)
        act_grid.setColumnStretch(0, 1)
        act_grid.setColumnStretch(1, 1)

        btn_fs = QPushButton("Tela Cheia (F11)")
        btn_fs.clicked.connect(self.fullscreen_requested.emit)
        act_grid.addWidget(btn_fs, 0, 0)

        btn_hud_cycle = QPushButton("Alternar HUD (F2 / H)")
        btn_hud_cycle.clicked.connect(lambda: self.cmb_hud_mode.setCurrentIndex(1 - self.cmb_hud_mode.currentIndex()))
        act_grid.addWidget(btn_hud_cycle, 0, 1)

        btn_scale = QPushButton("Ajustar / Preencher (F3 / M)")
        btn_scale.clicked.connect(self.scale_mode_requested.emit)
        act_grid.addWidget(btn_scale, 1, 0)

        btn_shot = QPushButton("Capturar Quadro (F12)")
        btn_shot.clicked.connect(self.screenshot_requested.emit)
        act_grid.addWidget(btn_shot, 1, 1)
        disp_lay.addLayout(act_grid)

        lbl_shortcuts = QLabel(
            "Atalhos na transmissão ao vivo: F11 / Ctrl+Alt+F Tela cheia · Ctrl+Alt+H Modo Visão Limpa · "
            "F2 / H Alternar HUD · F3 / M Proporção 1:1 · F12 Capturar quadro · Esc Sair da tela cheia"
        )
        lbl_shortcuts.setWordWrap(True)
        lbl_shortcuts.setStyleSheet(f"color: {T.SHEET_TEXT_DIM};")
        disp_lay.addWidget(lbl_shortcuts)

        lay.addWidget(display_group)
        lay.addStretch(1)
        return page

    def _build_sender_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(14)

        opts_group = QGroupBox("Parâmetros da Transmissão de Vídeo e Hardware")
        grid = QGridLayout(opts_group)
        grid.setSpacing(10)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        grid.addWidget(QLabel("IP Alvo (Destino):"), 0, 0)
        self.txt_send_ip = QLineEdit("")
        self.txt_send_ip.setPlaceholderText("Vazio p/ PIN P2P, IPv4 ou [IPv6]")
        grid.addWidget(_compact_field(self.txt_send_ip), 0, 1)

        grid.addWidget(QLabel("Porta UDP Alvo:"), 0, 2)
        self.spn_send_port = QSpinBox()
        self.spn_send_port.setRange(1024, 65535)
        self.spn_send_port.setValue(self._target_default_port)
        grid.addWidget(_compact_field(self.spn_send_port), 0, 3)

        grid.addWidget(QLabel("Monitor de Origem:"), 1, 0)
        self.cmb_monitor = QComboBox()
        try:
            mons = enumerate_system_monitors()
        except Exception:
            mons = []
        self.monitors = mons
        if mons:
            for i, m in enumerate(mons):
                prim = " (Principal)" if m.get("is_primary") else " (Secundário)"
                self.cmb_monitor.addItem(f"Monitor {i + 1}{prim} — {m['width']}x{m['height']}")
        else:
            self.cmb_monitor.addItem("Monitor 1 (Principal) — 1920x1080")
        grid.addWidget(_compact_field(self.cmb_monitor), 1, 1)

        grid.addWidget(QLabel("Codec de Vídeo:"), 1, 2)
        self.cmb_codec = QComboBox()
        self.cmb_codec.addItems([
            "H.264 Ultra-Low Latency (Auto: NVENC GPU / libx264 SIMD)",
            "HEVC / H.265 Alta Compressão (Auto: NVENC GPU / H.264)",
            "JPEG SIMD Vetorizado (Compatibilidade Universal)",
            "RAW Sem Compressão (Rede Local Gigabit)",
        ])
        grid.addWidget(_compact_field(self.cmb_codec), 1, 3)

        grid.addWidget(QLabel("Resolução de Saída:"), 2, 0)
        self.cmb_res = QComboBox()
        res_items: List[str] = []
        if mons:
            nat_w = max(640, int(mons[0].get("width", 1920)) & ~1)
            nat_h = max(360, int(mons[0].get("height", 1080)) & ~1)
            if (nat_w, nat_h) not in ((1920, 1080), (1280, 720), (640, 360)):
                res_items.append(f"{nat_w}x{nat_h} (Nativa do Monitor - 60 FPS Zero Escala)")
        res_items.extend([
            "1920x1080 (Full HD - 60 FPS)",
            "1280x720 (HD - 60 FPS Otimizado)",
            "640x360 (Baixo Consumo)",
        ])
        self.cmb_res.addItems(res_items)
        grid.addWidget(_compact_field(self.cmb_res), 2, 1)

        grid.addWidget(QLabel("Taxa de Quadros (FPS):"), 2, 2)
        self.cmb_fps = QComboBox()
        self.cmb_fps.addItems(["60 FPS (Ultra-Fluido)", "30 FPS (Econômico)"])
        grid.addWidget(_compact_field(self.cmb_fps), 2, 3)

        grid.addWidget(QLabel("Taxa de Bits (Bitrate):"), 3, 0)
        self.cmb_bitrate = QComboBox()
        self.cmb_bitrate.addItems([
            "12000 kbps (12 Mbps - 1080p 60 FPS)",
            "8000 kbps (8 Mbps)",
            "16000 kbps (16 Mbps)",
            "25000 kbps (25 Mbps Ultra HD)",
        ])
        grid.addWidget(_compact_field(self.cmb_bitrate), 3, 1)

        grid.addWidget(QLabel("PIN de Autenticação:"), 3, 2)
        self.txt_send_pin = QLineEdit(self._initial_pin)
        grid.addWidget(_compact_field(self.txt_send_pin), 3, 3)

        grid.addWidget(QLabel("Fidelidade de Cor / Croma:"), 4, 0)
        self.cmb_fidelity = QComboBox()
        self.cmb_fidelity.addItem("Automático (4:4:4 >= 10 Mbps · 4:2:0 BT.709 abaixo)", "auto")
        self.cmb_fidelity.addItem("Fidelidade 1:1 (Croma 4:4:4 BT.709)", "fidelity_444")
        self.cmb_fidelity.addItem("Leve / Estável (Croma 4:2:0 BT.709)", "balanced_420")
        grid.addWidget(_compact_field(self.cmb_fidelity), 4, 1, 1, 3)

        self.chk_audio_tx = QCheckBox("Transmitir áudio do computador (WASAPI / PipeWire · Opus 48 kHz)")
        self.chk_audio_tx.setChecked(True)
        self.chk_audio_tx.toggled.connect(self.audio_tx_toggled.emit)
        grid.addWidget(self.chk_audio_tx, 5, 0, 1, 4)

        lay.addWidget(opts_group)

        perm_group = QGroupBox("Compartilhamento de Área de Trabalho (Permissões do Convidado)")
        perm_lay = QVBoxLayout(perm_group)
        perm_lay.setSpacing(8)

        self.chk_allow_keyboard = QCheckBox(
            "Permitir Teclado Remoto (Traducao Universal — Ativo por padrao na v5.4+)"
        )
        self.chk_allow_keyboard.setChecked(True)
        self.chk_allow_keyboard.toggled.connect(self._emit_remote_perms)
        perm_lay.addWidget(self.chk_allow_keyboard)

        self.chk_allow_mouse = QCheckBox(
            "Permitir Mouse Remoto (Absoluto e Relativo FPS — Ativo por padrao na v5.4+)"
        )
        self.chk_allow_mouse.setChecked(True)
        self.chk_allow_mouse.toggled.connect(self._emit_remote_perms)
        perm_lay.addWidget(self.chk_allow_mouse)

        # Alias de retrocompatibilidade para callers antigos
        self.chk_allow_input = self.chk_allow_keyboard

        self.chk_allow_gamepad = QCheckBox(
            "Permitir Controles / Gamepads Remotos (DualShock 4, DualSense, Xbox e Genéricos)"
        )
        self.chk_allow_gamepad.setChecked(False)
        self.chk_allow_gamepad.toggled.connect(self._emit_remote_perms)
        perm_lay.addWidget(self.chk_allow_gamepad)

        self.chk_allow_clip_files = QCheckBox("Permitir Envio de Arquivos P2P (Executaveis em Quarentena Automatica)")
        self.chk_allow_clip_files.setChecked(False)
        self.chk_allow_clip_files.toggled.connect(self._emit_remote_perms)
        perm_lay.addWidget(self.chk_allow_clip_files)

        self.chk_allow_clipboard = QCheckBox("Permitir Sincronizacao de Area de Transferencia (Clipboard)")
        self.chk_allow_clipboard.setChecked(False)
        self.chk_allow_clipboard.setToolTip(
            "Desativado por padrao para evitar vazamento acidental de senhas copiadas."
        )
        self.chk_allow_clipboard.toggled.connect(self._emit_remote_perms)
        perm_lay.addWidget(self.chk_allow_clipboard)

        shell_policy_on = is_remote_shell_policy_enabled()
        self.chk_allow_shell = QCheckBox(
            "Permitir Terminal Remoto (Desativado por Politica Anti-RAT)"
            if not shell_policy_on
            else "Permitir Terminal Remoto Persistente (PTY / PowerShell — Auditado)"
        )
        self.chk_allow_shell.setChecked(False)
        self.chk_allow_shell.setEnabled(shell_policy_on)
        if not shell_policy_on:
            self.chk_allow_shell.setToolTip(
                "Bloqueado por padrao para impedir execucao oculta de comandos. "
                "Use o terminal visivel na propria tela compartilhada."
            )
        self.chk_allow_shell.toggled.connect(self._emit_remote_perms)
        perm_lay.addWidget(self.chk_allow_shell)

        perm_btns = QHBoxLayout()
        perm_btns.setSpacing(10)
        self.btn_sheet_admin = QPushButton("Autorizar Privilégio Admin (UAC / Polkit)")
        self.btn_sheet_admin.clicked.connect(self.admin_elevation_requested.emit)
        perm_btns.addWidget(self.btn_sheet_admin, stretch=1)

        self.btn_open_gamepad_tester = QPushButton("Testador de Controles (Vibrar)")
        self.btn_open_gamepad_tester.clicked.connect(self.open_gamepad_tester_requested.emit)
        perm_btns.addWidget(self.btn_open_gamepad_tester, stretch=1)

        self.btn_panic_revoke = QPushButton("Revogar Controle Agora (Ctrl+Alt+Shift+Esc)")
        self.btn_panic_revoke.setObjectName("stopBtn")
        self.btn_panic_revoke.clicked.connect(self.panic_revoke_requested.emit)
        perm_btns.addWidget(self.btn_panic_revoke, stretch=1)
        perm_lay.addLayout(perm_btns)

        lay.addWidget(perm_group)

        ctrl_group = QGroupBox("Estado e Estatísticas de Saída")
        ctrl_lay = QVBoxLayout(ctrl_group)
        ctrl_lay.setSpacing(10)

        top_row = QHBoxLayout()
        self.lbl_send_status = QLabel("Status: Transmissor Inativo")
        self.lbl_send_status.setStyleSheet(f"font-weight: 700; color: {T.SHEET_TEXT_DIM};")
        top_row.addWidget(self.lbl_send_status)
        top_row.addStretch(1)
        self.btn_send_toggle = QPushButton("Iniciar Transmissão")
        self.btn_send_toggle.clicked.connect(self.send_toggled.emit)
        top_row.addWidget(self.btn_send_toggle)
        ctrl_lay.addLayout(top_row)

        stats_grid = QGridLayout()
        stats_grid.setSpacing(10)
        self.lbl_stat_fps = QLabel("FPS: 0.0")
        self.lbl_stat_mbps = QLabel("Vazão: 0.00 Mbps")
        self.lbl_stat_frames = QLabel("Quadros: 0")
        self.lbl_stat_packets = QLabel("Pacotes: 0")
        for col, lbl in enumerate(
            (self.lbl_stat_fps, self.lbl_stat_mbps, self.lbl_stat_frames, self.lbl_stat_packets)
        ):
            lbl.setStyleSheet("font-weight: 600;")
            stats_grid.addWidget(lbl, 0, col)
        ctrl_lay.addLayout(stats_grid)

        lay.addWidget(ctrl_group)
        lay.addStretch(1)
        return page

    def _build_system_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(14)

        id_group = QGroupBox("Sessão e Chave de Acesso P2P")
        id_lay = QVBoxLayout(id_group)
        id_lay.setSpacing(10)

        info_grid = QGridLayout()
        info_grid.setSpacing(8)
        self.lbl_my_pin = QLabel(f"Meu PIN P2P: {self._initial_pin}")
        self.lbl_my_pin.setStyleSheet("font-weight: 700; color: #a7f3d0;")
        self.lbl_local_ip = QLabel(f"Endereço LAN: {self._local_ip}:{self._default_port}")
        self.lbl_engine = QLabel(f"Motor: {self._engine_tag}")
        self.lbl_version = QLabel(f"Versão: v{self._version_str}")

        info_grid.addWidget(self.lbl_my_pin, 0, 0)
        info_grid.addWidget(self.lbl_local_ip, 0, 1)
        info_grid.addWidget(self.lbl_engine, 1, 0)
        info_grid.addWidget(self.lbl_version, 1, 1)
        id_lay.addLayout(info_grid)

        pin_btns = QHBoxLayout()
        pin_btns.setSpacing(10)
        for text, sig in (
            ("Copiar PIN", self.copy_pin_requested),
            ("Copiar Convite (dav://)", self.copy_invite_requested),
            ("Gerar Novo PIN", self.regenerate_pin_requested),
        ):
            btn = QPushButton(text)
            btn.setMinimumWidth(0)
            btn.clicked.connect(sig.emit)
            pin_btns.addWidget(btn, stretch=1)
        id_lay.addLayout(pin_btns)

        lay.addWidget(id_group)

        unattended_group = QGroupBox("Acesso Não Supervisionado e Segundo Plano")
        unatt_lay = QVBoxLayout(unattended_group)
        unatt_lay.setSpacing(8)

        self.lbl_unattended_host_id = QLabel("ID Fixo do Host: ---- (Desativado)")
        self.lbl_unattended_host_id.setStyleSheet("font-weight: 700; color: #cbd5e1;")
        unatt_lay.addWidget(self.lbl_unattended_host_id)

        self.lbl_unattended_platform = QLabel("Prontidão de ambiente em diagnóstico...")
        self.lbl_unattended_platform.setWordWrap(True)
        self.lbl_unattended_platform.setStyleSheet(f"font-size: 11px; color: {T.SHEET_TEXT_DIM};")
        unatt_lay.addWidget(self.lbl_unattended_platform)

        unatt_btns = QHBoxLayout()
        unatt_btns.setSpacing(10)
        self.btn_unattended_config = QPushButton("Configurar / Alterar Senha...")
        self.btn_unattended_config.setMinimumWidth(0)
        self.btn_unattended_config.clicked.connect(self.unattended_config_requested.emit)
        unatt_btns.addWidget(self.btn_unattended_config, stretch=1)

        self.btn_copy_host_id = QPushButton("Copiar ID Fixo")
        self.btn_copy_host_id.setMinimumWidth(0)
        self.btn_copy_host_id.clicked.connect(self.copy_host_id_requested.emit)
        unatt_btns.addWidget(self.btn_copy_host_id)
        unatt_lay.addLayout(unatt_btns)

        self.chk_background_tray = QCheckBox("Manter DA-V na Bandeja ao fechar janela (Standby 0% GPU)")
        self.chk_background_tray.toggled.connect(self.tray_mode_toggled.emit)
        unatt_lay.addWidget(self.chk_background_tray)

        self.chk_autostart_tray = QCheckBox("Iniciar automaticamente na Bandeja com o sistema (--tray)")
        self.chk_autostart_tray.toggled.connect(self.autostart_toggled.emit)
        unatt_lay.addWidget(self.chk_autostart_tray)

        lay.addWidget(unattended_group)

        hk_group = QGroupBox("Atalhos de Controle Remoto (Teclado e Mouse Singulares)")
        hk_lay = QVBoxLayout(hk_group)
        hk_lay.setSpacing(8)

        self.chk_global_hotkeys = QCheckBox(
            "Ativar atalhos globais do Host em segundo plano (Win32 / Linux X11 · 0% CPU)"
        )
        self.chk_global_hotkeys.setChecked(True)
        hk_lay.addWidget(self.chk_global_hotkeys)

        hk_grid = QGridLayout()
        hk_grid.setSpacing(8)
        hk_grid.setColumnStretch(1, 1)

        def _make_seq_edit(default_seq: str) -> QKeySequenceEdit:
            ed = QKeySequenceEdit(QKeySequence(default_seq))
            if hasattr(ed, "setMaximumSequenceLength"):
                try:
                    ed.setMaximumSequenceLength(1)
                except Exception:
                    pass
            return _compact_field(ed)  # type: ignore[return-value]

        self.edit_hk_host_kb = _make_seq_edit(DEFAULT_HOST_TOGGLE_KEYBOARD)
        self.edit_hk_host_ms = _make_seq_edit(DEFAULT_HOST_TOGGLE_MOUSE)
        self.edit_hk_viewer_kb = _make_seq_edit(DEFAULT_VIEWER_TOGGLE_KEYBOARD)
        self.edit_hk_viewer_ms = _make_seq_edit(DEFAULT_VIEWER_TOGGLE_MOUSE)

        hk_rows = [
            ("Host — Alternar Teclado Remoto:", self.edit_hk_host_kb),
            ("Host — Alternar Mouse Remoto:", self.edit_hk_host_ms),
            ("Espectador — Alternar Teclado Local:", self.edit_hk_viewer_kb),
            ("Espectador — Alternar Mouse Local:", self.edit_hk_viewer_ms),
        ]
        for row_idx, (lbl_text, editor) in enumerate(hk_rows):
            hk_grid.addWidget(QLabel(lbl_text), row_idx, 0)
            hk_grid.addWidget(editor, row_idx, 1)
            btn_clr = QPushButton("Limpar")
            btn_clr.setMinimumWidth(0)
            btn_clr.clicked.connect(lambda _c=False, ed=editor: ed.clear())
            hk_grid.addWidget(btn_clr, row_idx, 2)
        hk_lay.addLayout(hk_grid)

        hk_btns = QHBoxLayout()
        hk_btns.setSpacing(8)
        self.btn_save_hotkeys = QPushButton("Salvar Atalhos")
        self.btn_save_hotkeys.setMinimumWidth(0)
        self.btn_save_hotkeys.clicked.connect(self._on_save_hotkeys_clicked)
        hk_btns.addWidget(self.btn_save_hotkeys, stretch=1)

        self.btn_reset_hotkeys = QPushButton("Restaurar Padrao")
        self.btn_reset_hotkeys.setMinimumWidth(0)
        self.btn_reset_hotkeys.clicked.connect(self.hotkeys_reset_requested.emit)
        hk_btns.addWidget(self.btn_reset_hotkeys, stretch=1)

        self.btn_copy_wayland_hk = QPushButton("Copiar Snippet Wayland/Niri")
        self.btn_copy_wayland_hk.setMinimumWidth(0)
        self.btn_copy_wayland_hk.setToolTip(
            "Copia atalhos prontos para Niri / Hyprland usando o comando autenticado 'dav --ctl'"
        )
        self.btn_copy_wayland_hk.clicked.connect(self.copy_wayland_hotkey_snippet_requested.emit)
        hk_btns.addWidget(self.btn_copy_wayland_hk, stretch=1)
        hk_lay.addLayout(hk_btns)

        self.lbl_hotkey_status = QLabel("Atalhos locais Qt ativos.")
        self.lbl_hotkey_status.setWordWrap(True)
        self.lbl_hotkey_status.setStyleSheet(f"font-size: 11px; color: {T.SHEET_TEXT_DIM};")
        hk_lay.addWidget(self.lbl_hotkey_status)

        lay.addWidget(hk_group)

        tools_group = QGroupBox("Rede, Diagnóstico e Atualizações")
        tools_grid = QGridLayout(tools_group)
        tools_grid.setSpacing(10)
        tools_grid.setColumnStretch(0, 1)
        tools_grid.setColumnStretch(1, 1)

        actions = [
            ("Verificar Firewall", self.check_firewall_requested),
            ("Liberar Portas UDP (9000-9020)", self.fix_firewall_requested),
            ("Testar Loopback Local", self.loopback_requested),
            ("Exportar Diagnóstico (.zip)", self.export_logs_requested),
            ("Buscar Atualizações", self.check_update_requested),
            ("Sobre o Autor (MonoTech)", self.about_requested),
        ]
        for idx, (label, sig) in enumerate(actions):
            btn = QPushButton(label)
            btn.setMinimumWidth(0)
            btn.clicked.connect(sig.emit)
            tools_grid.addWidget(btn, idx // 2, idx % 2)

        self.chk_lan_beacon = QCheckBox("Descoberta na Rede Local (Beacon LAN UDP 9005 — sem exposicao de PIN)")
        self.chk_lan_beacon.setChecked(True)
        self.chk_lan_beacon.setToolTip(
            "Desative em redes corporativas ou Wi-Fi publico para nao anunciar presenca na sub-rede."
        )
        self.chk_lan_beacon.toggled.connect(self.lan_beacon_toggled.emit)
        tools_grid.addWidget(self.chk_lan_beacon, (len(actions) + 1) // 2, 0, 1, 2)

        lay.addWidget(tools_group)
        lay.addStretch(1)
        return page

    def _on_recv_pin_changed(self, text: str) -> None:
        if "/" in text or "dav:" in text.lower():
            extracted = text.strip().rstrip("/").split("/")[-1].strip()
            if extracted and extracted != text:
                self.txt_recv_pin.blockSignals(True)
                self.txt_recv_pin.setText(extracted)
                self.txt_recv_pin.blockSignals(False)

    def set_connection_state(self, connected: bool) -> None:
        if connected:
            self.btn_recv_toggle.setText("Desconectar")
            self.btn_recv_toggle.setObjectName("stopBtn")
        else:
            self.btn_recv_toggle.setText("Conectar e Assistir")
            self.btn_recv_toggle.setObjectName("")
        _refresh_button_style(self.btn_recv_toggle)

    def set_target(self, ip: str, port: int, pin: str = "") -> None:
        self.txt_recv_ip.setText(ip)
        self.spn_recv_port.setValue(port)
        if pin:
            self.txt_recv_pin.setText(pin)

    def set_sending_state(self, is_sending: bool, details: str = "") -> None:
        self._is_sending = is_sending
        if is_sending:
            self.btn_send_toggle.setText("Parar Transmissão")
            self.btn_send_toggle.setObjectName("stopBtn")
            self.lbl_send_status.setText(f"Status: Transmitindo ao Vivo ({details})")
            self.lbl_send_status.setStyleSheet("font-weight: 700; color: #a7f3d0;")
        else:
            self.btn_send_toggle.setText("Iniciar Transmissão")
            self.btn_send_toggle.setObjectName("")
            self.lbl_send_status.setText("Status: Transmissor Inativo")
            self.lbl_send_status.setStyleSheet(f"font-weight: 700; color: {T.SHEET_TEXT_DIM};")
        _refresh_button_style(self.btn_send_toggle)

    def update_stats(self, fps: float, mbps: float, frames: int, packets: int) -> None:
        self.lbl_stat_fps.setText(f"FPS: {fps:.1f}")
        self.lbl_stat_mbps.setText(f"Vazão: {mbps:.2f} Mbps")
        self.lbl_stat_frames.setText(f"Quadros: {frames:,}")
        self.lbl_stat_packets.setText(f"Pacotes: {packets:,}")

    def update_pin(self, pin: str) -> None:
        self.lbl_my_pin.setText(f"Meu PIN P2P: {pin}")
        self.txt_send_pin.setText(pin)

    def _emit_remote_perms(self, _checked: bool = False) -> None:
        kb = self.chk_allow_keyboard.isChecked()
        ms = self.chk_allow_mouse.isChecked()
        self.remote_perms_changed.emit({
            "allow_input": bool(kb or ms),
            "allow_keyboard": kb,
            "allow_mouse": ms,
            "allow_gamepad": self.chk_allow_gamepad.isChecked(),
            "allow_clipboard": self.chk_allow_clipboard.isChecked(),
            "allow_files": self.chk_allow_clip_files.isChecked(),
            "allow_shell": self.chk_allow_shell.isChecked() and is_remote_shell_policy_enabled(),
        })

    def sync_remote_permissions(self, perms: dict) -> None:
        allow_kb = bool(perms.get("allow_keyboard", perms.get("allow_input", False)))
        allow_ms = bool(perms.get("allow_mouse", perms.get("allow_input", False)))
        for chk, val in (
            (self.chk_allow_keyboard, allow_kb),
            (self.chk_allow_mouse, allow_ms),
            (self.chk_allow_gamepad, bool(perms.get("allow_gamepad", False))),
            (self.chk_allow_clip_files, bool(perms.get("allow_files", False))),
            (self.chk_allow_clipboard, bool(perms.get("allow_clipboard", False))),
            (self.chk_allow_shell, bool(perms.get("allow_shell", False)) and is_remote_shell_policy_enabled()),
        ):
            chk.blockSignals(True)
            chk.setChecked(val)
            chk.blockSignals(False)
        is_admin = bool(perms.get("admin_elevated", False))
        if is_admin:
            self.btn_sheet_admin.setText("Privilégio Admin Ativo (UAC / Polkit)")
            self.btn_sheet_admin.setEnabled(False)
        else:
            self.btn_sheet_admin.setText("Autorizar Privilégio Admin (UAC / Polkit)")
            self.btn_sheet_admin.setEnabled(True)

    def load_hotkey_config(self, cfg: HotkeyConfig, status_text: str = "") -> None:
        self.chk_global_hotkeys.blockSignals(True)
        self.chk_global_hotkeys.setChecked(bool(cfg.global_hotkeys_enabled))
        self.chk_global_hotkeys.blockSignals(False)
        self.edit_hk_host_kb.setKeySequence(QKeySequence(cfg.host_toggle_keyboard or ""))
        self.edit_hk_host_ms.setKeySequence(QKeySequence(cfg.host_toggle_mouse or ""))
        self.edit_hk_viewer_kb.setKeySequence(QKeySequence(cfg.viewer_toggle_keyboard or ""))
        self.edit_hk_viewer_ms.setKeySequence(QKeySequence(cfg.viewer_toggle_mouse or ""))
        if status_text:
            self.set_hotkey_status(status_text, error=False)

    def set_hotkey_status(self, text: str, error: bool = False) -> None:
        self.lbl_hotkey_status.setText(text)
        self.lbl_hotkey_status.setStyleSheet(
            "font-size: 11px; font-weight: 600; color: #fca5a5;"
            if error
            else f"font-size: 11px; color: {T.SHEET_TEXT_DIM};"
        )

    def _on_save_hotkeys_clicked(self) -> None:
        raw_map = {
            "host_toggle_keyboard": self.edit_hk_host_kb.keySequence().toString(),
            "host_toggle_mouse": self.edit_hk_host_ms.keySequence().toString(),
            "viewer_toggle_keyboard": self.edit_hk_viewer_kb.keySequence().toString(),
            "viewer_toggle_mouse": self.edit_hk_viewer_ms.keySequence().toString(),
        }
        cleaned: dict = {"global_hotkeys_enabled": self.chk_global_hotkeys.isChecked()}
        for k, raw in raw_map.items():
            ok, canon, err = validate_hotkey_candidate(raw)
            if not ok:
                self.set_hotkey_status(f"Atalho invalido ({k}): {err}", error=True)
                return
            cleaned[k] = canon
        if cleaned["host_toggle_keyboard"] and cleaned["host_toggle_keyboard"] == cleaned["host_toggle_mouse"]:
            self.set_hotkey_status("Os atalhos de Teclado e Mouse do Host nao podem ser iguais.", error=True)
            return
        if cleaned["viewer_toggle_keyboard"] and cleaned["viewer_toggle_keyboard"] == cleaned["viewer_toggle_mouse"]:
            self.set_hotkey_status("Os atalhos de Teclado e Mouse do Espectador nao podem ser iguais.", error=True)
            return
        self.hotkeys_saved.emit(cleaned)

    def update_unattended_status(self, status: dict, readiness: dict | None = None) -> None:
        host_id = str((status or {}).get("host_id") or "----")
        enabled = bool((status or {}).get("enabled", False))
        has_pwd = bool((status or {}).get("has_password", False))
        if enabled and has_pwd:
            self.lbl_unattended_host_id.setText(f"ID Fixo do Host: {host_id} (Ativo — Senha Protegida)")
            self.lbl_unattended_host_id.setStyleSheet("font-weight: 700; color: #86efac;")
        elif has_pwd:
            self.lbl_unattended_host_id.setText(f"ID Fixo do Host: {host_id} (Pausado — Senha Configurada)")
            self.lbl_unattended_host_id.setStyleSheet("font-weight: 700; color: #fcd34d;")
        else:
            self.lbl_unattended_host_id.setText(f"ID Fixo do Host: {host_id} (Não configurado)")
            self.lbl_unattended_host_id.setStyleSheet(f"font-weight: 700; color: {T.SHEET_TEXT_DIM};")

        self.chk_background_tray.blockSignals(True)
        self.chk_background_tray.setChecked(bool((status or {}).get("background_tray", True)))
        self.chk_background_tray.blockSignals(False)

        self.chk_autostart_tray.blockSignals(True)
        self.chk_autostart_tray.setChecked(bool((status or {}).get("autostart_tray", False)))
        self.chk_autostart_tray.blockSignals(False)

        if readiness:
            if readiness.get("os") == "windows":
                vigem = str(readiness.get("gamepad_driver") or ("ViGEmBus OK" if readiness.get("gamepad_ready") else "ViGEmBus Pendente"))
                seal = str((status or {}).get("seal_backend") or readiness.get("secret_store") or "DPAPI")
                self.lbl_unattended_platform.setText(
                    f"Windows: {readiness.get('display_backend', 'WGC Direct3D 11')} sob demanda | {vigem} | Cofre: {seal}"
                )
            else:
                distro = str(readiness.get("distro", "linux"))
                desktop = str(readiness.get("display_backend", "desktop"))
                uinput = str(readiness.get("gamepad_driver") or ("OK" if readiness.get("gamepad_ready") else "Pendente"))
                wl_tok = "OK" if readiness.get("wayland_restore_saved") else "Pendente"
                self.lbl_unattended_platform.setText(
                    f"Linux ({distro} / {desktop}): {uinput} | Wayland token: {wl_tok}"
                )


class GamepadTesterWidget(QGroupBox):
    """
    Painel Universalizador e Testador de Controles (Slots 1..8 + Vibracao Remota P2P):
    - Exibe os controles conectados por acessos remotos (DualShock 4, DualSense, Xbox, Switch Pro e Genericos);
    - Ao clicar em 'Testar Controle (Vibrar Cliente)', envia pulso Force-Feedback P2P que vibra
      fisicamente o controle do cliente conectado e exibe o ACK + RTT em tempo real.
    """

    test_remote_rumble_requested = Signal(object)
    test_local_rumble_requested = Signal()
    install_driver_requested = Signal()

    def __init__(self, parent=None):
        super().__init__("Universalizador e Testador de Controles (Multi-Gamepad & Vibração Remota)", parent)
        self._roster: list = []
        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        drv_row = QHBoxLayout()
        drv_row.setSpacing(10)
        self.lbl_driver_status = QLabel("Barramento Virtual: Verificando suporte a controles virtuais...")
        self.lbl_driver_status.setStyleSheet(f"color: {T.SHEET_TEXT_DIM}; font-weight: 600;")
        drv_row.addWidget(self.lbl_driver_status, stretch=1)

        self.lbl_kb_profile = QLabel("Teclado Remoto: Aguardando cliente")
        self.lbl_kb_profile.setStyleSheet(f"color: {T.SHEET_TEXT_DIM};")
        drv_row.addWidget(self.lbl_kb_profile)

        self.btn_install_driver = QPushButton("Instalar Driver ViGEmBus (UAC)")
        self.btn_install_driver.setVisible(False)
        self.btn_install_driver.clicked.connect(self.install_driver_requested.emit)
        drv_row.addWidget(self.btn_install_driver)
        lay.addLayout(drv_row)

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        ctrl_row.addWidget(QLabel("Alvo do Teste:"))
        self.cmb_slot_target = QComboBox()
        self.cmb_slot_target.addItem("Todos os Controles Conectados (Broadcast)", None)
        ctrl_row.addWidget(_compact_field(self.cmb_slot_target), stretch=1)

        self.btn_test_remote_rumble = QPushButton("Testar Controle (Vibrar Cliente)")
        self.btn_test_remote_rumble.setToolTip(
            "Envia comando de vibração bimotor pelo túnel P2P para vibrar o controle físico do cliente conectado"
        )
        self.btn_test_remote_rumble.clicked.connect(self._on_test_remote_clicked)
        ctrl_row.addWidget(self.btn_test_remote_rumble)

        self.btn_test_local_rumble = QPushButton("Vibrar Local")
        self.btn_test_local_rumble.setToolTip("Testa a vibração de controles conectados localmente nesta máquina")
        self.btn_test_local_rumble.clicked.connect(self.test_local_rumble_requested.emit)
        ctrl_row.addWidget(self.btn_test_local_rumble)
        lay.addLayout(ctrl_row)

        self.lbl_slots_telemetry = QLabel(
            "Slots Virtuais (0/8 ativos): Conecte controles DualShock 4, DualSense, Xbox ou Genéricos nos clientes remotos."
        )
        self.lbl_slots_telemetry.setWordWrap(True)
        self.lbl_slots_telemetry.setStyleSheet(f"color: {T.SHEET_TEXT};")
        lay.addWidget(self.lbl_slots_telemetry)

        self.lbl_rumble_ack = QLabel(
            "Pronto para teste: clique em 'Testar Controle (Vibrar Cliente)' para acionar os motores do controle remoto."
        )
        self.lbl_rumble_ack.setWordWrap(True)
        self.lbl_rumble_ack.setStyleSheet(f"color: {T.SHEET_TEXT_DIM};")
        lay.addWidget(self.lbl_rumble_ack)

    def _on_test_remote_clicked(self) -> None:
        slot_data = self.cmb_slot_target.currentData()
        self.lbl_rumble_ack.setText("Enviando pulso de vibração bimotor ao cliente remoto...")
        self.lbl_rumble_ack.setStyleSheet("color: #93c5fd; font-weight: 600;")
        self.test_remote_rumble_requested.emit(slot_data)

    def update_driver_status(self, info: dict) -> None:
        drv_name = info.get("driver_name", "Gamepad Virtual")
        ready = bool(info.get("driver_ready", False))
        is_win = info.get("platform") == "windows"
        if ready:
            self.lbl_driver_status.setText(f"Barramento Virtual Pronto: {drv_name} (Xbox 360 + DualShock 4)")
            self.lbl_driver_status.setStyleSheet("color: #86efac; font-weight: 600;")
            self.btn_install_driver.setVisible(False)
        else:
            hint = "Instale o ViGEmBus para emular XInput/DS4" if is_win else "Autorize Polkit Admin (/dev/uinput)"
            self.lbl_driver_status.setText(f"Barramento Virtual em Diagnóstico: {hint}")
            self.lbl_driver_status.setStyleSheet("color: #fcd34d; font-weight: 600;")
            self.btn_install_driver.setVisible(is_win)

    def update_client_keyboard_profile(self, info: dict) -> None:
        layout_code = info.get("layout_code", "auto")
        variant = info.get("variant", "standard")
        self.lbl_kb_profile.setText(f"Teclado Cliente: {layout_code} ({variant})")
        self.lbl_kb_profile.setStyleSheet("color: #a7f3d0; font-weight: 600;")

    @staticmethod
    def _format_buttons(mask: int) -> str:
        names = []
        for bit, lbl in (
            (0x0001, "A/Cross"),
            (0x0002, "B/Circle"),
            (0x0004, "X/Square"),
            (0x0008, "Y/Triangle"),
            (0x0010, "LB/L1"),
            (0x0020, "RB/R1"),
            (0x0040, "Select/Share"),
            (0x0080, "Start/Options"),
            (0x0100, "L3"),
            (0x0200, "R3"),
            (0x0400, "Guide/PS"),
            (0x0800, "Touchpad"),
            (0x1000, "Up"),
            (0x2000, "Down"),
            (0x4000, "Left"),
            (0x8000, "Right"),
        ):
            if mask & bit:
                names.append(lbl)
        return "+".join(names) if names else "Repouso"

    def update_roster(self, roster: list) -> None:
        self._roster = list(roster or [])
        prev_data = self.cmb_slot_target.currentData()
        self.cmb_slot_target.blockSignals(True)
        self.cmb_slot_target.clear()
        self.cmb_slot_target.addItem("Todos os Controles Conectados (Broadcast)", None)
        lines = []
        for item in self._roster:
            h_slot = int(item.get("host_slot", 0))
            dev_name = item.get("device_name") or item.get("kind_label", "Gamepad")
            prof = str(item.get("emulated_profile", "x360")).upper()
            peer_tag = str(item.get("peer_id", "cliente"))[-8:]
            self.cmb_slot_target.addItem(f"Slot #{h_slot + 1}: {dev_name} [{prof} · {peer_tag}]", h_slot)
            btns_txt = self._format_buttons(int(item.get("buttons_mask", 0)))
            lt = int(item.get("lt_u8", 0))
            rt = int(item.get("rt_u8", 0))
            lx = int(item.get("lx_i16", 0))
            ly = int(item.get("ly_i16", 0))
            lines.append(
                f"Slot #{h_slot + 1} [{prof}] {dev_name} ({peer_tag}) — Botões: {btns_txt} | "
                f"L2:{lt:3d} R2:{rt:3d} | LX:{lx:6d} LY:{ly:6d}"
            )
        idx = self.cmb_slot_target.findData(prev_data)
        self.cmb_slot_target.setCurrentIndex(idx if idx >= 0 else 0)
        self.cmb_slot_target.blockSignals(False)

        if lines:
            self.lbl_slots_telemetry.setText(
                f"Slots Virtuais ({len(lines)}/8 ativos):\n" + "\n".join(lines)
            )
            self.lbl_slots_telemetry.setStyleSheet("color: #e2e8f0; font-weight: 600;")
        else:
            self.lbl_slots_telemetry.setText(
                "Slots Virtuais (0/8 ativos): Conecte controles DualShock 4, DualSense, Xbox ou Genéricos nos clientes remotos."
            )
            self.lbl_slots_telemetry.setStyleSheet(f"color: {T.SHEET_TEXT};")

    def show_rumble_ack(self, ack: dict) -> None:
        ok = bool(ack.get("ok", False))
        dev = ack.get("device_name") or "Controle Remoto"
        rtt = float(ack.get("rtt_ms", 0.0))
        backend = ack.get("backend", "")
        if ok:
            b_tag = f" · {backend}" if backend else ""
            self.lbl_rumble_ack.setText(
                f"Vibração confirmada no cliente: {dev} (RTT {rtt:.1f} ms{b_tag})."
            )
            self.lbl_rumble_ack.setStyleSheet("color: #86efac; font-weight: 700;")
        else:
            self.lbl_rumble_ack.setText(
                f"Aviso do cliente remoto: {dev} (conecte um controle físico USB/Bluetooth no cliente)."
            )
            self.lbl_rumble_ack.setStyleSheet("color: #fcd34d; font-weight: 600;")


class PeerRosterWidget(QGroupBox):
    """Lista ativa de hosts remotos conectados na sessao multi-peer (permissoes por peer e desconexao)."""

    peer_perms_changed = Signal(str, dict)
    peer_disconnect_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__("Usuarios Remotos Conectados (Sessao Multi-Peer)", parent)
        self._roster: list = []
        self._rows_lay = QVBoxLayout(self)
        self._rows_lay.setSpacing(6)

        self.lbl_header = QLabel(
            "Nenhum usuario remoto conectado no momento (ate 8 P2P/LAN ou 4 via Relay)."
        )
        self.lbl_header.setWordWrap(True)
        self.lbl_header.setStyleSheet(f"color: {T.SHEET_TEXT_DIM}; font-weight: 600;")
        self._rows_lay.addWidget(self.lbl_header)

        self._list_container = QWidget(self)
        self._list_lay = QVBoxLayout(self._list_container)
        self._list_lay.setContentsMargins(0, 0, 0, 0)
        self._list_lay.setSpacing(6)
        self._rows_lay.addWidget(self._list_container)

    def update_roster(self, roster: list) -> None:
        self._roster = list(roster or [])
        while self._list_lay.count() > 0:
            item = self._list_lay.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()

        if not self._roster:
            self.lbl_header.setText(
                "Nenhum usuario remoto conectado no momento (ate 8 P2P/LAN ou 4 via Relay)."
            )
            self.lbl_header.setStyleSheet(f"color: {T.SHEET_TEXT_DIM}; font-weight: 600;")
            return

        self.lbl_header.setText(
            f"{len(self._roster)} usuario(s) remoto(s) autenticado(s) na sessao ativa:"
        )
        self.lbl_header.setStyleSheet("color: #86efac; font-weight: 700;")

        for entry in self._roster:
            pid = str(entry.get("peer_id") or "")
            name = str(entry.get("node_name") or pid or "Convidado")
            ip = str(entry.get("ip") or "")
            rk = str(entry.get("route_kind") or "direct").upper()
            sas = str(entry.get("sas_code") or "---")
            driver_tag = " [DRIVER KBM]" if entry.get("is_kbm_driver") else ""
            legacy_tag = " [v5.3]" if entry.get("legacy_peer") else ""
            perms = dict(entry.get("perms") or {})

            row_w = QWidget(self._list_container)
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(6, 4, 6, 4)
            row_l.setSpacing(8)

            lbl = QLabel(f"{name}{legacy_tag}{driver_tag} · {ip} ({rk} · SAS {sas})")
            lbl.setStyleSheet("color: #f8fafc; font-weight: 600;")
            row_l.addWidget(lbl, stretch=1)

            chk_kb = QCheckBox("Teclado")
            chk_kb.setChecked(bool(perms.get("allow_keyboard", perms.get("allow_input", False))))
            chk_ms = QCheckBox("Mouse")
            chk_ms.setChecked(bool(perms.get("allow_mouse", perms.get("allow_input", False))))
            chk_gp = QCheckBox("Gamepad")
            chk_gp.setChecked(bool(perms.get("allow_gamepad", False)))

            def _make_cb(target_pid: str, c_kb: QCheckBox, c_ms: QCheckBox, c_gp: QCheckBox):
                def _on_toggled(_v: bool = False):
                    kb_on = c_kb.isChecked()
                    ms_on = c_ms.isChecked()
                    self.peer_perms_changed.emit(target_pid, {
                        "allow_input": bool(kb_on or ms_on),
                        "allow_keyboard": kb_on,
                        "allow_mouse": ms_on,
                        "allow_gamepad": c_gp.isChecked(),
                    })
                return _on_toggled

            cb_fn = _make_cb(pid, chk_kb, chk_ms, chk_gp)
            chk_kb.toggled.connect(cb_fn)
            chk_ms.toggled.connect(cb_fn)
            chk_gp.toggled.connect(cb_fn)

            row_l.addWidget(chk_kb)
            row_l.addWidget(chk_ms)
            row_l.addWidget(chk_gp)

            btn_kick = QPushButton("Desconectar")
            btn_kick.setObjectName("stopBtn")
            btn_kick.clicked.connect(lambda _c=False, target_pid=pid: self.peer_disconnect_requested.emit(target_pid))
            row_l.addWidget(btn_kick)

            self._list_lay.addWidget(row_w)


class RemoteWorkspaceView(QWidget):
    """Painel de Area de Trabalho Remota (Envio P2P de Arquivos e Terminal Persistente)."""

    shell_command_submitted = Signal(str)
    send_file_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(12)

        status_group = QGroupBox("Estado da Sessão Interativa e Transferência Direta P2P")
        st_lay = QVBoxLayout(status_group)
        st_lay.setSpacing(8)

        top_row = QHBoxLayout()
        self.lbl_perm_summary = QLabel("Permissões do Host: Somente Visualização (View-Only)")
        self.lbl_perm_summary.setStyleSheet(f"font-weight: 700; color: {T.SHEET_TEXT_DIM};")
        top_row.addWidget(self.lbl_perm_summary)
        top_row.addStretch(1)

        self.btn_send_file = QPushButton("Enviar Arquivo P2P...")
        self.btn_send_file.setEnabled(False)
        self.btn_send_file.clicked.connect(self._pick_file)
        top_row.addWidget(self.btn_send_file)
        st_lay.addLayout(top_row)

        self.lbl_file_status = QLabel(
            "Dica: Você também pode arrastar e soltar arquivos diretamente sobre o vídeo quando autorizado."
        )
        self.lbl_file_status.setWordWrap(True)
        self.lbl_file_status.setStyleSheet(f"color: {T.SHEET_TEXT_DIM};")
        st_lay.addWidget(self.lbl_file_status)
        lay.addWidget(status_group)

        self.peer_roster_widget = PeerRosterWidget(self)
        lay.addWidget(self.peer_roster_widget)

        self.gamepad_tester = GamepadTesterWidget(self)
        lay.addWidget(self.gamepad_tester)

        term_group = QGroupBox("Terminal Remoto Persistente (LTSP PTY / PowerShell)")
        term_lay = QVBoxLayout(term_group)
        term_lay.setSpacing(8)

        self.txt_shell_out = QPlainTextEdit()
        self.txt_shell_out.setReadOnly(True)
        self.txt_shell_out.setPlaceholderText(
            "O terminal remoto fica disponível assim que o Transmissor habilitar 'Permitir Terminal Remoto Persistente'."
        )
        term_lay.addWidget(self.txt_shell_out, stretch=1)

        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(8)
        self.txt_shell_in = QLineEdit()
        self.txt_shell_in.setPlaceholderText("Digite um comando remoto e pressione Enter...")
        self.txt_shell_in.setEnabled(False)
        self.txt_shell_in.returnPressed.connect(self._submit_cmd)
        cmd_row.addWidget(self.txt_shell_in, stretch=1)

        self.btn_shell_run = QPushButton("Executar")
        self.btn_shell_run.setEnabled(False)
        self.btn_shell_run.clicked.connect(self._submit_cmd)
        cmd_row.addWidget(self.btn_shell_run)
        term_lay.addLayout(cmd_row)

        lay.addWidget(term_group, stretch=1)

    def _pick_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Selecionar Arquivo para Enviar via P2P")
        if path:
            self.send_file_requested.emit(path)

    def _submit_cmd(self) -> None:
        cmd = self.txt_shell_in.text()
        if not cmd.strip():
            return
        self.txt_shell_in.clear()
        self.append_shell_output(f"$ {cmd}\n")
        self.shell_command_submitted.emit(cmd + "\n")

    def update_peer_permissions(self, perms: dict) -> None:
        parts = []
        allow_kb = bool(perms.get("allow_keyboard", perms.get("allow_input", False)))
        allow_ms = bool(perms.get("allow_mouse", perms.get("allow_input", False)))
        if allow_kb and allow_ms:
            parts.append("Teclado + Mouse")
        elif allow_kb:
            parts.append("Teclado")
        elif allow_ms:
            parts.append("Mouse")
        if perms.get("allow_gamepad"):
            parts.append("Controles")
        if perms.get("allow_files") or perms.get("allow_clipboard"):
            parts.append("Clipboard/Arquivos")
        if perms.get("allow_shell"):
            parts.append("Terminal PTY")
        if perms.get("admin_elevated"):
            parts.append("Admin")
        if parts:
            self.lbl_perm_summary.setText(f"Permissões Ativas: {' · '.join(parts)}")
            self.lbl_perm_summary.setStyleSheet("font-weight: 700; color: #86efac;")
        else:
            self.lbl_perm_summary.setText("Permissões do Host: Somente Visualização (View-Only)")
            self.lbl_perm_summary.setStyleSheet(f"font-weight: 700; color: {T.SHEET_TEXT_DIM};")

        allow_files = bool(perms.get("allow_files"))
        allow_shell = bool(perms.get("allow_shell"))
        self.btn_send_file.setEnabled(allow_files)
        self.txt_shell_in.setEnabled(allow_shell)
        self.btn_shell_run.setEnabled(allow_shell)

    def update_file_status(self, info: dict) -> None:
        stage = info.get("stage", "")
        fname = info.get("filename", "arquivo")
        if stage == "completed":
            self.lbl_file_status.setText(f"Transferência concluída com verificação SHA-256: ~/Downloads/DA-V/{fname}")
            self.lbl_file_status.setStyleSheet("color: #86efac; font-weight: 600;")
        elif stage == "error":
            self.lbl_file_status.setText(f"Erro na transferência de {fname}: {info.get('error', 'falha')}")
            self.lbl_file_status.setStyleSheet("color: #fca5a5; font-weight: 600;")
        else:
            pct = info.get("progress", 0.0)
            self.lbl_file_status.setText(f"Transferindo {fname}... ({pct:.0f}%)")
            self.lbl_file_status.setStyleSheet(f"color: {T.SHEET_TEXT};")

    def append_shell_output(self, text: str) -> None:
        if not text:
            return
        self.txt_shell_out.moveCursor(self.txt_shell_out.textCursor().MoveOperation.End)
        self.txt_shell_out.insertPlainText(text)
        self.txt_shell_out.moveCursor(self.txt_shell_out.textCursor().MoveOperation.End)


class StatsSheet(BaseOverlaySheet):
    """Folha de telemetria, dispositivos, controles/area remota e diagnostico."""

    def __init__(self, parent=None):
        super().__init__(["Telemetria", "Dispositivos", "Controles", "Registros"], parent=parent)
        self.view_tupa = TupaView(self.stack)
        self.view_discovery = DiscoveryView(self.stack)
        self.view_workspace = RemoteWorkspaceView(self.stack)
        self.view_troubleshoot = TroubleshootView(self.stack)

        self.stack.addWidget(self.view_tupa)
        self.stack.addWidget(self.view_discovery)
        self.stack.addWidget(self.view_workspace)
        self.stack.addWidget(self.view_troubleshoot)
        self.set_ui_scale(1.0)

    def set_peer_count(self, count: int) -> None:
        label = f"Dispositivos ({count})" if count > 0 else "Dispositivos"
        self.segmented.set_item_text(1, label)
