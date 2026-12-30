# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Componentes Visuais Anti-RAT de Soberania do Host — DA-V v5.3
Autor: Dante Ferraz (MonoTech)

Fornece:
1. `HostApprovalDialog`: Modal obrigatorio de consentimento interativo exibindo
   dispositivo remoto, rota/IP, codigo SAS visual (6 caracteres) e auto-recusa
   em 30 segundos (fail-closed).
2. `HostSessionBanner`: Banner flutuante persistente (`WindowStaysOnTopHint`),
   impossivel de ocultar pelo cliente remoto, exibindo permissoes ativas e botoes
   de revogacao/encerramento em 1 clique.
3. `UriConnectConfirmDialog`: Confirmacao explicita antes de iniciar conexao
   a partir de links `dav://` acionados por navegador ou mensageiros.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from src.dav.modules.remote_desktop.unattended_store import MIN_UNATTENDED_PASSWORD_LEN
from src.ui.qt_compat import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    Qt,
    QTimer,
    QVBoxLayout,
    QWidget,
    Signal,
)


class HostApprovalDialog(QDialog):
    """Modal obrigatorio de aprovacao de conexao recebida pelo Host (fail-closed em 30s)."""

    DECISION_REJECT = 0
    DECISION_APPROVE = 1
    DECISION_BLOCK = 2

    def __init__(
        self,
        peer_name: str,
        peer_endpoint: str,
        route_mode: str,
        sas_code: str,
        timeout_sec: int = 30,
        parent=None,
        legacy_peer: bool = False,
        peer_version: str = "",
        default_grant_control: bool = True,
    ):
        super().__init__(parent)
        self.decision = self.DECISION_REJECT
        self._legacy_peer = bool(legacy_peer)
        self._remaining = max(5, int(timeout_sec))
        self.setWindowTitle("Solicitacao de Conexao — DA-V")
        self.setModal(True)
        self.setFixedWidth(480)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setStyleSheet("""
            QDialog {
                background-color: #0b161b;
                color: #ecfdf5;
                font-family: 'Segoe UI', Inter, sans-serif;
            }
            QLabel { color: #ecfdf5; }
            QFrame#card {
                background-color: rgba(20, 38, 46, 0.92);
                border: 1px solid rgba(94, 234, 212, 0.35);
                border-radius: 12px;
            }
            QPushButton {
                padding: 8px 14px;
                border-radius: 8px;
                font-weight: 700;
                font-size: 12px;
                border: 1px solid rgba(255, 255, 255, 0.22);
                background-color: rgba(255, 255, 255, 0.08);
                color: #f0fdfa;
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 0.16); }
            QPushButton#acceptBtn {
                background-color: #0d9488;
                border-color: #2dd4bf;
                color: #ffffff;
            }
            QPushButton#acceptBtn:hover { background-color: #0f766e; }
            QPushButton#blockBtn {
                background-color: #991b1b;
                border-color: #f87171;
                color: #ffffff;
            }
            QPushButton#blockBtn:hover { background-color: #7f1d1d; }
        """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(12)

        lbl_badge = QLabel("VERIFICACAO DE SEGURANCA DO HOST")
        lbl_badge.setStyleSheet(
            "font-size: 10px; font-weight: 800; letter-spacing: 1px; color: #5eead4;"
        )
        lay.addWidget(lbl_badge)

        lbl_title = QLabel("Um dispositivo remoto solicita ver sua tela")
        lbl_title.setStyleSheet("font-size: 16px; font-weight: 800;")
        lbl_title.setWordWrap(True)
        lay.addWidget(lbl_title)

        card = QFrame()
        card.setObjectName("card")
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(14, 12, 14, 12)
        c_lay.setSpacing(6)

        c_lay.addWidget(QLabel(f"<b>Dispositivo:</b> {peer_name or 'Convidado Remoto'}"))
        c_lay.addWidget(QLabel(f"<b>Origem:</b> {peer_endpoint} ({route_mode or 'P2P'})"))
        lbl_sas = QLabel(f"Codigo de Verificacao (SAS):  <b>{sas_code or '---'}</b>")
        lbl_sas.setStyleSheet(
            "font-size: 14px; color: #99f6e4; padding-top: 6px; letter-spacing: 1px;"
        )
        c_lay.addWidget(lbl_sas)
        if legacy_peer:
            ver_tag = f" ({peer_version})" if peer_version else " (v5.3)"
            lbl_legacy = QLabel(
                f"Aviso de compatibilidade: cliente legado{ver_tag} sem protocolo v5.4. "
                "Confirme o codigo SAS verbalmente antes de aprovar."
            )
            lbl_legacy.setWordWrap(True)
            lbl_legacy.setStyleSheet(
                "font-size: 11px; font-weight: 700; color: #fcd34d; "
                "background-color: rgba(180, 83, 9, 0.25); border: 1px solid rgba(251, 191, 36, 0.55); "
                "border-radius: 6px; padding: 6px 8px;"
            )
            c_lay.addWidget(lbl_legacy)
        init_grant = bool(default_grant_control) and not self._legacy_peer
        self.chk_grant_control = QCheckBox("Conceder controle de Teclado e Mouse a este convidado")
        self.chk_grant_control.setChecked(init_grant)
        self.chk_grant_control.setStyleSheet("font-size: 12px; font-weight: 600; color: #f8fafc; padding-top: 6px;")
        c_lay.addWidget(self.chk_grant_control)

        lbl_hint = QLabel(
            "Arquivos, area de transferencia (clipboard), gamepads, terminal remoto e privilegio Admin "
            "permanecem bloqueados ate liberacao manual."
        )
        lbl_hint.setWordWrap(True)
        lbl_hint.setStyleSheet("font-size: 11px; color: #94a3b8; padding-top: 4px;")
        c_lay.addWidget(lbl_hint)
        lay.addWidget(card)

        self.lbl_countdown = QLabel(
            f"Recusa automatica por seguranca em {self._remaining}s..."
        )
        self.lbl_countdown.setStyleSheet("font-size: 11px; color: #fcd34d;")
        lay.addWidget(self.lbl_countdown)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_block = QPushButton("Recusar e Bloquear IP")
        self.btn_block.setObjectName("blockBtn")
        self.btn_block.clicked.connect(self._on_block)
        btn_row.addWidget(self.btn_block)

        self.btn_reject = QPushButton("Recusar")
        self.btn_reject.clicked.connect(self._on_reject)
        btn_row.addWidget(self.btn_reject)

        self.btn_accept = QPushButton(
            "Aceitar (Teclado + Mouse)" if init_grant else "Aceitar (Somente Video)"
        )
        self.btn_accept.setObjectName("acceptBtn")
        self.btn_accept.clicked.connect(self._on_accept)
        btn_row.addWidget(self.btn_accept, stretch=1)
        lay.addLayout(btn_row)

        self.chk_grant_control.toggled.connect(
            lambda checked: self.btn_accept.setText(
                "Aceitar (Teclado + Mouse)" if checked else "Aceitar (Somente Video)"
            )
        )

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    def _on_tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._timer.stop()
            self.decision = self.DECISION_REJECT
            self.reject()
            return
        self.lbl_countdown.setText(
            f"Recusa automatica por seguranca em {self._remaining}s..."
        )

    def _on_accept(self) -> None:
        self._timer.stop()
        self.decision = self.DECISION_APPROVE
        self.accept()

    def _on_reject(self) -> None:
        self._timer.stop()
        self.decision = self.DECISION_REJECT
        self.reject()

    @property
    def grant_control(self) -> bool:
        return bool(self.chk_grant_control.isChecked())

    def _on_block(self) -> None:
        self._timer.stop()
        self.decision = self.DECISION_BLOCK
        self.reject()


class HostSessionBanner(QWidget):
    """
    Banner flutuante persistente de privacidade no topo da tela do Host.
    Permanece visivel mesmo quando a janela principal do DA-V esta minimizada.
    """

    revoke_requested = Signal()
    stop_sharing_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet("""
            QWidget#bannerRoot {
                background-color: rgba(11, 22, 27, 0.94);
                border: 1px solid rgba(248, 113, 113, 0.72);
                border-radius: 16px;
            }
            QLabel {
                color: #f8fafc;
                font-family: 'Segoe UI', Inter, sans-serif;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton {
                font-family: 'Segoe UI', Inter, sans-serif;
                font-size: 11px;
                font-weight: 700;
                padding: 4px 10px;
                border-radius: 10px;
                border: 1px solid rgba(255, 255, 255, 0.25);
                background-color: rgba(255, 255, 255, 0.10);
                color: #ffffff;
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 0.20); }
            QPushButton#panicBtn {
                background-color: #b91c1c;
                border-color: #fca5a5;
            }
            QPushButton#panicBtn:hover { background-color: #991b1b; }
        """)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        root = QFrame(self)
        root.setObjectName("bannerRoot")
        lay = QHBoxLayout(root)
        lay.setContentsMargins(14, 6, 10, 6)
        lay.setSpacing(10)

        self.lbl_dot = QLabel("AO VIVO")
        self.lbl_dot.setStyleSheet(
            "background-color: #dc2626; color: #ffffff; border-radius: 7px; "
            "padding: 2px 7px; font-size: 10px; font-weight: 800;"
        )
        lay.addWidget(self.lbl_dot)

        self.lbl_summary = QLabel("DA-V: Compartilhando Tela (Somente Video)")
        lay.addWidget(self.lbl_summary)

        self.btn_revoke = QPushButton("Revogar Controle")
        self.btn_revoke.clicked.connect(self.revoke_requested.emit)
        lay.addWidget(self.btn_revoke)

        self.btn_stop = QPushButton("Encerrar")
        self.btn_stop.setObjectName("panicBtn")
        self.btn_stop.clicked.connect(self.stop_sharing_requested.emit)
        lay.addWidget(self.btn_stop)

        outer.addWidget(root)
        self.adjustSize()

    def update_session_state(
        self,
        peer_count: int,
        perms: Optional[Dict[str, bool]] = None,
        audio_enabled: bool = True,
        peer_label: str = "",
    ) -> None:
        p = perms or {}
        tags: List[str] = ["TELA"]
        if audio_enabled:
            tags.append("AUDIO")
        allow_kb = bool(p.get("allow_keyboard", p.get("allow_input", False)))
        allow_ms = bool(p.get("allow_mouse", p.get("allow_input", False)))
        if allow_kb and allow_ms:
            tags.append("CONTROLE (TECLADO + MOUSE)")
        elif allow_kb:
            tags.append("CONTROLE (TECLADO)")
        elif allow_ms:
            tags.append("CONTROLE (MOUSE)")
        if p.get("allow_gamepad"):
            tags.append("GAMEPAD")
        if p.get("allow_clipboard"):
            tags.append("CLIPBOARD")
        if p.get("allow_files"):
            tags.append("ARQUIVOS")
        if p.get("admin_elevated"):
            tags.append("ADMIN")

        if peer_count >= 2:
            who = f"{peer_count} USUARIOS ATIVOS"
        else:
            who = peer_label if peer_label else (f"{peer_count} cliente(s)" if peer_count > 0 else "Standby")
        self.lbl_summary.setText(f"DA-V [{who}]  |  {' + '.join(tags)}")
        any_interactive = bool(
            allow_kb
            or allow_ms
            or p.get("allow_gamepad")
            or p.get("allow_clipboard")
            or p.get("allow_files")
            or p.get("admin_elevated")
        )
        self.btn_revoke.setVisible(any_interactive)
        self.adjustSize()
        self.reposition_top_center()

    def reposition_top_center(self) -> None:
        try:
            screen = QApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                x = geo.left() + (geo.width() - self.width()) // 2
                y = geo.top() + 8
                self.move(x, y)
        except Exception:
            pass


class UriConnectConfirmDialog(QDialog):
    """Confirmacao obrigatoria ao abrir o DA-V via link `dav://` (evita conexoes drive-by)."""

    def __init__(self, target_display: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Confirmar Conexao via Link — DA-V")
        self.setModal(True)
        self.setFixedWidth(440)
        self.setStyleSheet("""
            QDialog {
                background-color: #0b161b;
                color: #ecfdf5;
                font-family: 'Segoe UI', Inter, sans-serif;
            }
            QLabel { color: #ecfdf5; }
            QPushButton {
                padding: 8px 16px;
                border-radius: 8px;
                font-weight: 700;
                border: 1px solid rgba(255, 255, 255, 0.22);
                background-color: rgba(255, 255, 255, 0.08);
                color: #ffffff;
            }
            QPushButton#goBtn {
                background-color: #0d9488;
                border-color: #2dd4bf;
            }
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(12)

        lbl_h = QLabel("Abrir sessao a partir de link externo?")
        lbl_h.setStyleSheet("font-size: 15px; font-weight: 800;")
        lay.addWidget(lbl_h)

        lbl_d = QLabel(
            f"Destino solicitado: <b>{target_display}</b><br><br>"
            "Confirme apenas se voce reconhece quem enviou este convite. "
            "Ao conectar, seu endereco de rede sera usado no pareamento P2P."
        )
        lbl_d.setWordWrap(True)
        lbl_d.setStyleSheet("font-size: 12px; color: #cbd5e1;")
        lay.addWidget(lbl_d)

        row = QHBoxLayout()
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.clicked.connect(self.reject)
        row.addWidget(btn_cancel)

        btn_ok = QPushButton("Conectar Agora")
        btn_ok.setObjectName("goBtn")
        btn_ok.clicked.connect(self.accept)
        row.addWidget(btn_ok, stretch=1)
        lay.addLayout(row)


class UnattendedConfigDialog(QDialog):
    """Configuracao de acesso nao supervisionado por ID fixo, senha Scrypt e bandeja."""

    wayland_preauth_requested = Signal()

    def __init__(
        self,
        status: Dict[str, object],
        readiness: Optional[Dict[str, object]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self._has_password = bool(status.get("has_password", False))
        self._readiness = readiness or {}
        self.setWindowTitle("Acesso Nao Supervisionado — DA-V")
        self.setModal(True)
        self.setMinimumWidth(480)
        try:
            screen = QApplication.primaryScreen()
            avail_h = screen.availableGeometry().height() if screen is not None else 760
            self.resize(520, min(680, max(480, int(avail_h * 0.86))))
        except Exception:
            self.resize(520, 620)
        self.setStyleSheet("""
            QDialog {
                background-color: #0b161b;
                color: #ecfdf5;
                font-family: 'Segoe UI', Inter, sans-serif;
            }
            QLabel { color: #ecfdf5; }
            QScrollArea { background: transparent; border: none; }
            QWidget#scrollBody { background: transparent; }
            QLineEdit {
                padding: 8px 10px;
                border-radius: 8px;
                border: 1px solid rgba(255, 255, 255, 0.22);
                background-color: rgba(15, 30, 36, 0.92);
                color: #ffffff;
                font-size: 13px;
            }
            QCheckBox { color: #e2e8f0; spacing: 8px; font-size: 12px; }
            QFrame#panelBox {
                background-color: rgba(255, 255, 255, 0.05);
                border: 1px solid rgba(255, 255, 255, 0.14);
                border-radius: 10px;
            }
            QPushButton {
                padding: 8px 16px;
                border-radius: 8px;
                font-weight: 700;
                border: 1px solid rgba(255, 255, 255, 0.22);
                background-color: rgba(255, 255, 255, 0.08);
                color: #ffffff;
            }
            QPushButton#saveBtn {
                background-color: #0d9488;
                border-color: #2dd4bf;
            }
        """)

        outer_lay = QVBoxLayout(self)
        outer_lay.setContentsMargins(18, 16, 18, 16)
        outer_lay.setSpacing(10)

        lbl_title = QLabel("Configuracao de Acesso Nao Supervisionado")
        lbl_title.setStyleSheet("font-size: 16px; font-weight: 800; color: #ffffff;")
        outer_lay.addWidget(lbl_title)

        host_id = str(status.get("host_id") or "")
        seal_backend = str(status.get("seal_backend") or "")
        lbl_id = QLabel(
            f"ID Fixo do Host: <b style='color:#2dd4bf;'>{host_id}</b>"
            + (f"  |  Cofre: {seal_backend}" if seal_backend else "")
        )
        lbl_id.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl_id.setStyleSheet("font-size: 12px; color: #cbd5e1;")
        outer_lay.addWidget(lbl_id)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll_body = QWidget(scroll)
        scroll_body.setObjectName("scrollBody")
        lay = QVBoxLayout(scroll_body)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(10)

        self.chk_enabled = QCheckBox("Ativar acesso remoto com ID fixo e senha do host")
        self.chk_enabled.setChecked(bool(status.get("enabled", True)) or not self._has_password)
        lay.addWidget(self.chk_enabled)

        pwd_box = QFrame(scroll_body)
        pwd_box.setObjectName("panelBox")
        pwd_lay = QVBoxLayout(pwd_box)
        pwd_lay.setContentsMargins(12, 10, 12, 10)
        pwd_lay.setSpacing(8)

        lbl_pwd = QLabel(
            f"Senha de acesso do host (KDF Scrypt + PAKE — minimo {MIN_UNATTENDED_PASSWORD_LEN} caracteres):"
            if not self._has_password
            else "Alterar senha de acesso (deixe em branco para manter a senha atual):"
        )
        lbl_pwd.setWordWrap(True)
        lbl_pwd.setStyleSheet("font-size: 12px; font-weight: 600; color: #a7f3d0;")
        pwd_lay.addWidget(lbl_pwd)

        self.txt_password = QLineEdit()
        self.txt_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.txt_password.setPlaceholderText(
            "Deixe vazio para manter a senha configurada"
            if self._has_password
            else f"Digite uma senha forte (minimo {MIN_UNATTENDED_PASSWORD_LEN} caracteres)"
        )
        pwd_lay.addWidget(self.txt_password)

        self.txt_confirm = QLineEdit()
        self.txt_confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self.txt_confirm.setPlaceholderText("Confirme a senha")
        pwd_lay.addWidget(self.txt_confirm)

        self.chk_show_pwd = QCheckBox("Exibir caracteres da senha")
        self.chk_show_pwd.toggled.connect(self._toggle_pwd_echo)
        pwd_lay.addWidget(self.chk_show_pwd)
        lay.addWidget(pwd_box)

        perms_box = QFrame(scroll_body)
        perms_box.setObjectName("panelBox")
        perms_lay = QVBoxLayout(perms_box)
        perms_lay.setContentsMargins(12, 10, 12, 10)
        perms_lay.setSpacing(6)

        lbl_perms = QLabel("Permissoes padrao para clientes autenticados por senha (ate 8 P2P / 4 Relay):")
        lbl_perms.setWordWrap(True)
        lbl_perms.setStyleSheet("font-size: 12px; font-weight: 600; color: #e2e8f0;")
        perms_lay.addWidget(lbl_perms)

        perms = dict(status.get("permissions") or {})
        init_kb = True if not self._has_password else bool(perms.get("allow_keyboard", perms.get("allow_input", False)))
        init_ms = True if not self._has_password else bool(perms.get("allow_mouse", perms.get("allow_input", False)))

        self.chk_keyboard = QCheckBox("Permitir teclado remoto")
        self.chk_keyboard.setChecked(init_kb)
        perms_lay.addWidget(self.chk_keyboard)

        self.chk_mouse = QCheckBox("Permitir mouse remoto")
        self.chk_mouse.setChecked(init_ms)
        perms_lay.addWidget(self.chk_mouse)

        # Alias de retrocompatibilidade para testes antigos
        self.chk_input = self.chk_keyboard

        self.chk_gamepad = QCheckBox("Permitir controles / gamepads virtuais")
        self.chk_gamepad.setChecked(False if not self._has_password else bool(perms.get("allow_gamepad", False)))
        perms_lay.addWidget(self.chk_gamepad)

        self.chk_clipboard = QCheckBox("Permitir area de transferencia")
        self.chk_clipboard.setChecked(False if not self._has_password else bool(perms.get("allow_clipboard", False)))
        perms_lay.addWidget(self.chk_clipboard)

        self.chk_files = QCheckBox("Permitir transferencia de arquivos")
        self.chk_files.setChecked(bool(perms.get("allow_files", False)))
        perms_lay.addWidget(self.chk_files)

        lbl_lock = QLabel(
            "Bloqueio permanente neste modo: terminal remoto (allow_shell) e elevacao UAC/Polkit ficam desativados."
        )
        lbl_lock.setWordWrap(True)
        lbl_lock.setStyleSheet("font-size: 11px; color: #fcd34d;")
        perms_lay.addWidget(lbl_lock)
        lay.addWidget(perms_box)

        tray_box = QFrame(scroll_body)
        tray_box.setObjectName("panelBox")
        tray_lay = QVBoxLayout(tray_box)
        tray_lay.setContentsMargins(12, 10, 12, 10)
        tray_lay.setSpacing(6)

        self.chk_tray = QCheckBox("Manter DA-V na bandeja do sistema ao fechar janela (Standby 0% GPU)")
        self.chk_tray.setChecked(True if not self._has_password else bool(status.get("background_tray", False)))
        tray_lay.addWidget(self.chk_tray)

        self.chk_autostart = QCheckBox("Iniciar automaticamente na bandeja junto com o sistema (--tray)")
        self.chk_autostart.setChecked(bool(status.get("autostart_tray", False)))
        tray_lay.addWidget(self.chk_autostart)

        self.lbl_platform = QLabel(self._format_platform_summary())
        self.lbl_platform.setWordWrap(True)
        self.lbl_platform.setStyleSheet("font-size: 11px; color: #94a3b8;")
        tray_lay.addWidget(self.lbl_platform)

        self.btn_wayland_preauth = QPushButton("Pre-autorizar Captura Wayland (1x)")
        self.btn_wayland_preauth.setAutoDefault(False)
        self.btn_wayland_preauth.setDefault(False)
        self.btn_wayland_preauth.clicked.connect(self.wayland_preauth_requested.emit)
        session_type = str(self._readiness.get("session_type", "")).lower()
        import sys as _sys
        show_wayland_btn = _sys.platform != "win32" and ("wayland" in session_type or not session_type)
        self.btn_wayland_preauth.setVisible(show_wayland_btn)
        tray_lay.addWidget(self.btn_wayland_preauth)
        lay.addWidget(tray_box)
        lay.addStretch(1)

        scroll.setWidget(scroll_body)
        outer_lay.addWidget(scroll, stretch=1)

        self.lbl_error = QLabel("")
        self.lbl_error.setWordWrap(True)
        self.lbl_error.setStyleSheet("font-size: 12px; font-weight: 700; color: #fca5a5;")
        self.lbl_error.setVisible(False)
        outer_lay.addWidget(self.lbl_error)

        row = QHBoxLayout()
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.setAutoDefault(False)
        btn_cancel.setDefault(False)
        btn_cancel.clicked.connect(self.reject)
        row.addWidget(btn_cancel)

        btn_save = QPushButton("Salvar Configuracao")
        btn_save.setObjectName("saveBtn")
        btn_save.setAutoDefault(True)
        btn_save.setDefault(True)
        btn_save.clicked.connect(self.accept)
        row.addWidget(btn_save, stretch=1)
        outer_lay.addLayout(row)

    def _toggle_pwd_echo(self, show: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password
        self.txt_password.setEchoMode(mode)
        self.txt_confirm.setEchoMode(mode)

    def _format_platform_summary(self) -> str:
        r = self._readiness or {}
        if not r:
            return "Diagnostico de ambiente disponivel em Registros -> Registro de Funcoes."
        os_name = str(r.get("os", ""))
        if os_name == "windows":
            vigem = str(r.get("gamepad_driver") or ("ViGEmBus OK" if r.get("gamepad_ready") else "ViGEmBus Pendente"))
            fw = str(r.get("firewall") or "")
            return f"Ambiente Windows: Captura {r.get('display_backend', 'WGC')} | {vigem}" + (f" | {fw}" if fw else "")
        distro = str(r.get("distro", "linux"))
        disp = str(r.get("display_backend", "desktop"))
        uinput = str(r.get("gamepad_driver") or ("OK" if r.get("gamepad_ready") else "Pendente"))
        wl_tok = "OK" if r.get("wayland_restore_saved") else "Pendente"
        return f"Ambiente {distro} ({disp}): {uinput} | Wayland token: {wl_tok}"

    def set_wayland_status(self, message: str, ok: bool) -> None:
        self.lbl_platform.setText(message)
        self.lbl_platform.setStyleSheet(
            "font-size: 11px; color: #86efac;" if ok else "font-size: 11px; color: #fcd34d;"
        )

    def accept(self) -> None:
        pwd = self.txt_password.text()
        confirm = self.txt_confirm.text()
        if self.chk_enabled.isChecked() and not self._has_password and not pwd:
            self.lbl_error.setText(
                f"Defina uma senha com no minimo {MIN_UNATTENDED_PASSWORD_LEN} caracteres para ativar o modo."
            )
            self.lbl_error.setVisible(True)
            return
        if pwd or confirm:
            if len(pwd) < MIN_UNATTENDED_PASSWORD_LEN:
                self.lbl_error.setText(
                    f"A senha precisa ter no minimo {MIN_UNATTENDED_PASSWORD_LEN} caracteres."
                )
                self.lbl_error.setVisible(True)
                return
            if pwd != confirm:
                self.lbl_error.setText("A confirmacao nao confere com a senha informada.")
                self.lbl_error.setVisible(True)
                return
        self.lbl_error.setVisible(False)
        super().accept()

    def get_values(self) -> Dict[str, object]:
        kb = self.chk_keyboard.isChecked()
        ms = self.chk_mouse.isChecked()
        return {
            "enabled": self.chk_enabled.isChecked(),
            "password": self.txt_password.text(),
            "permissions": {
                "allow_input": bool(kb or ms),
                "allow_keyboard": kb,
                "allow_mouse": ms,
                "allow_gamepad": self.chk_gamepad.isChecked(),
                "allow_clipboard": self.chk_clipboard.isChecked(),
                "allow_files": self.chk_files.isChecked(),
                "allow_shell": False,
            },
            "background_tray": self.chk_tray.isChecked(),
            "autostart_tray": self.chk_autostart.isChecked(),
        }


class UnattendedPasswordPromptDialog(QDialog):
    """Prompt modal de senha para conectar a um host em modo nao supervisionado."""

    def __init__(self, target_display: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Autenticacao Nao Supervisionada — DA-V")
        self.setModal(True)
        self.setFixedWidth(440)
        self.setStyleSheet("""
            QDialog {
                background-color: #0b161b;
                color: #ecfdf5;
                font-family: 'Segoe UI', Inter, sans-serif;
            }
            QLabel { color: #ecfdf5; }
            QLineEdit {
                padding: 9px 12px;
                border-radius: 8px;
                border: 1px solid rgba(45, 212, 191, 0.45);
                background-color: rgba(15, 30, 36, 0.94);
                color: #ffffff;
                font-size: 13px;
            }
            QCheckBox { color: #cbd5e1; spacing: 8px; font-size: 12px; }
            QPushButton {
                padding: 8px 16px;
                border-radius: 8px;
                font-weight: 700;
                border: 1px solid rgba(255, 255, 255, 0.22);
                background-color: rgba(255, 255, 255, 0.08);
                color: #ffffff;
            }
            QPushButton#goBtn {
                background-color: #0d9488;
                border-color: #2dd4bf;
            }
        """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        lbl_h = QLabel("Host em Acesso Nao Supervisionado")
        lbl_h.setStyleSheet("font-size: 15px; font-weight: 800; color: #ffffff;")
        lay.addWidget(lbl_h)

        lbl_d = QLabel(
            f"O destino <b>{target_display}</b> exige a senha de acesso configurada no host "
            "(validacao zero-knowledge CPace-X25519 PAKE)."
        )
        lbl_d.setWordWrap(True)
        lbl_d.setStyleSheet("font-size: 12px; color: #cbd5e1;")
        lay.addWidget(lbl_d)

        self.txt_password = QLineEdit()
        self.txt_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.txt_password.setPlaceholderText("Senha de acesso do host")
        self.txt_password.returnPressed.connect(self.accept)
        lay.addWidget(self.txt_password)

        self.chk_show = QCheckBox("Mostrar senha")
        self.chk_show.toggled.connect(
            lambda show: self.txt_password.setEchoMode(
                QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password
            )
        )
        lay.addWidget(self.chk_show)

        self.lbl_error = QLabel("")
        self.lbl_error.setStyleSheet("font-size: 12px; font-weight: 700; color: #fca5a5;")
        self.lbl_error.setVisible(False)
        lay.addWidget(self.lbl_error)

        row = QHBoxLayout()
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.clicked.connect(self.reject)
        row.addWidget(btn_cancel)

        btn_ok = QPushButton("Autenticar e Conectar")
        btn_ok.setObjectName("goBtn")
        btn_ok.clicked.connect(self.accept)
        row.addWidget(btn_ok, stretch=1)
        lay.addLayout(row)

    def accept(self) -> None:
        if not self.txt_password.text():
            self.lbl_error.setText("Informe a senha de acesso do host.")
            self.lbl_error.setVisible(True)
            return
        self.lbl_error.setVisible(False)
        super().accept()

    def get_password(self) -> str:
        return self.txt_password.text()
