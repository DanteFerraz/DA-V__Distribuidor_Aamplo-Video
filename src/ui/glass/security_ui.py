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

import ctypes
import os
import sys
from typing import Callable, Dict, List, Optional

from src.dav.modules.remote_desktop.unattended_store import MIN_UNATTENDED_PASSWORD_LEN
from src.ui.glass import icons as glass_icons
from src.ui.qt_compat import (
    QApplication,
    QBrush,
    QCheckBox,
    QColor,
    QDialog,
    QFont,
    QFontMetrics,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPainter,
    QPen,
    QPoint,
    QPushButton,
    QRectF,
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


_WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _format_transmission_mode_badge(route_mode: str, unattended: bool = False) -> str:
    raw = str(route_mode or "").strip().lower()
    if "wss" in raw or "http" in raw or "relay" in raw:
        return "RELAY"
    if "lan" in raw:
        return "LAN"
    if "ipv6" in raw:
        return "IPv6"
    if "p2p" in raw or "wan" in raw:
        return "P2P"
    if unattended:
        return "NAO SUP."
    return "AO VIVO"


class _PillIconButton(QPushButton):
    """Botao-icone circular compacto integrado a pilula discreta do Host."""

    def __init__(
        self,
        draw_fn: Callable[[QPainter, QRectF, float, QColor], None],
        base_color: QColor,
        hover_bg: QColor,
        tooltip: str,
        parent=None,
    ):
        super().__init__(parent)
        self._draw_fn = draw_fn
        self._base_color = QColor(base_color)
        self._hover_bg = QColor(hover_bg)
        self._hovered = False
        self.setFixedSize(22, 22)
        self.setFlat(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("QPushButton { background: transparent; border: none; padding: 0px; }")

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rc = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        if self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._hover_bg)
            p.drawEllipse(rc)
        icon_rc = QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0)
        alpha = 1.0 if self._hovered else 0.86
        self._draw_fn(p, icon_rc, alpha, self._base_color)
        p.end()


class _HostPillStatusStrip(QWidget):
    """Faixa interna desenhada em QPainter com tipo de transmissao, pares e dispositivos ativos."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.mode_badge: str = "AO VIVO"
        self.peer_count: int = 0
        self.active_devices: List[str] = []
        self._font = QFont("Segoe UI", 9, QFont.Weight.Bold)
        self.setFixedHeight(30)
        self._recompute_width()

    def set_state(self, mode_badge: str, peer_count: int, active_devices: List[str]) -> None:
        self.mode_badge = str(mode_badge or "AO VIVO")
        self.peer_count = max(0, int(peer_count))
        self.active_devices = list(active_devices)
        self._recompute_width()
        self.update()

    def _recompute_width(self) -> None:
        fm = QFontMetrics(self._font)
        mode_w = fm.horizontalAdvance(self.mode_badge)
        peer_txt = str(self.peer_count)
        peer_txt_w = fm.horizontalAdvance(peer_txt)
        # dot(12) + mode + sep(12) + peers_icon(14) + gap(4) + count
        w = 4 + 12 + mode_w + 13 + 14 + 4 + peer_txt_w
        if self.active_devices:
            w += 13 + len(self.active_devices) * 14 + max(0, len(self.active_devices) - 1) * 6
        w += 4
        self.setFixedWidth(max(86, int(w)))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cy = self.height() / 2.0
        x = 4.0

        # 1. Indicador discreto de atividade (esmeralda com peer conectado / ambar em espera)
        dot_color = QColor("#34d399") if self.peer_count > 0 else QColor("#fbbf24")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot_color)
        p.drawEllipse(QRectF(x, cy - 3.2, 6.4, 6.4))
        x += 12.0

        # 2. Tipo de transmissao (P2P / LAN / IPv6 / RELAY / NAO SUP. / AO VIVO)
        p.setFont(self._font)
        fm = QFontMetrics(self._font)
        mode_w = fm.horizontalAdvance(self.mode_badge)
        p.setPen(QColor("#e2f7f5"))
        p.drawText(QRectF(x, 0.0, mode_w + 2.0, float(self.height())), Qt.AlignmentFlag.AlignVCenter, self.mode_badge)
        x += mode_w + 6.0

        # 3. Separador vertical
        p.setPen(QPen(QColor(255, 255, 255, 65), 1.0))
        p.drawLine(int(round(x)), 7, int(round(x)), self.height() - 7)
        x += 7.0

        # 4. Icone de pares conectados + contador
        peers_box = QRectF(x, cy - 7.0, 14.0, 14.0)
        peers_col = QColor("#86efac") if self.peer_count > 0 else QColor(226, 232, 240, 210)
        glass_icons.draw_peers(p, peers_box, alpha=0.96, shadow=False, color=peers_col)
        x += 18.0

        peer_txt = str(self.peer_count)
        peer_w = fm.horizontalAdvance(peer_txt)
        p.setPen(peers_col)
        p.drawText(QRectF(x, 0.0, peer_w + 2.0, float(self.height())), Qt.AlignmentFlag.AlignVCenter, peer_txt)
        x += peer_w

        # 5. Icones dos dispositivos / interacoes habilitados no momento
        if self.active_devices:
            x += 6.0
            p.setPen(QPen(QColor(255, 255, 255, 65), 1.0))
            p.drawLine(int(round(x)), 7, int(round(x)), self.height() - 7)
            x += 7.0

            mint = QColor("#86efac")
            cyan = QColor("#7dd3fc")
            amber = QColor("#fde68a")
            for idx, dev in enumerate(self.active_devices):
                if idx > 0:
                    x += 6.0
                box = QRectF(x, cy - 7.0, 14.0, 14.0)
                if dev == "keyboard":
                    glass_icons.draw_keyboard(p, box, alpha=0.96, shadow=False, color=mint)
                elif dev == "mouse":
                    glass_icons.draw_mouse(p, box, alpha=0.96, shadow=False, color=mint)
                elif dev == "gamepad":
                    glass_icons.draw_gamepad(p, box, alpha=0.96, active=True, shadow=False, color=mint)
                elif dev == "audio":
                    glass_icons.draw_speaker(p, box, alpha=0.94, muted=False, shadow=False, color=cyan)
                elif dev == "clipboard":
                    glass_icons.draw_clipboard(p, box, alpha=0.94, shadow=False, color=mint)
                elif dev == "files":
                    glass_icons.draw_files(p, box, alpha=0.94, shadow=False, color=mint)
                elif dev == "admin":
                    glass_icons.draw_shield(p, box, alpha=0.96, checked=True, shadow=False, color=amber)
                x += 14.0
        p.end()


class HostSessionBanner(QWidget):
    """
    Pilula flutuante discreta de transparencia no topo da tela do Host.
    Segue a linguagem visual da capsula HUD do cliente, exibindo tipo de transmissao,
    pares conectados e icones dos dispositivos ativos no momento.
    No Windows aplica WDA_EXCLUDEFROMCAPTURE para permanecer visivel localmente ao Host
    sem aparecer duplicada na captura de video enviada ao cliente.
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
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedHeight(30)

        self._hovered: bool = False
        self._drag_offset: Optional[QPoint] = None
        self._user_repositioned: bool = False
        self._capture_excluded: bool = False
        self._peer_count: int = 0
        self._mode_badge: str = "AO VIVO"
        self._active_device_keys: List[str] = []

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 0, 6, 0)
        lay.setSpacing(4)

        self._status_strip = _HostPillStatusStrip(self)
        lay.addWidget(self._status_strip)

        # Mantido oculto por compatibilidade de acessibilidade/contratos de resumo textual
        self.lbl_summary = QLabel("DA-V: Compartilhando Tela (Somente Video)", self)
        self.lbl_summary.setVisible(False)

        self.btn_revoke = _PillIconButton(
            draw_fn=lambda p, b, a, c: glass_icons.draw_lock_revoke(p, b, alpha=a, shadow=False, color=c),
            base_color=QColor("#fde68a"),
            hover_bg=QColor(251, 191, 36, 56),
            tooltip="Revogar controle remoto (Ctrl+Alt+Shift+Esc)",
            parent=self,
        )
        self.btn_revoke.clicked.connect(self.revoke_requested.emit)
        lay.addWidget(self.btn_revoke)

        self.btn_stop = _PillIconButton(
            draw_fn=lambda p, b, a, c: glass_icons.draw_stop_square(p, b, alpha=a, shadow=False, color=c),
            base_color=QColor("#fca5a5"),
            hover_bg=QColor(239, 68, 68, 92),
            tooltip="Encerrar transmissao",
            parent=self,
        )
        self.btn_stop.clicked.connect(self.stop_sharing_requested.emit)
        lay.addWidget(self.btn_stop)

        self.adjustSize()

    @property
    def active_device_keys(self) -> List[str]:
        return list(self._active_device_keys)

    @property
    def transmission_type_label(self) -> str:
        return self._mode_badge

    @property
    def peer_count(self) -> int:
        return self._peer_count

    @property
    def capture_excluded(self) -> bool:
        return self._capture_excluded

    def _apply_capture_exclusion(self) -> bool:
        """Exclui a pilula da captura WGC/DWM no Windows mantendo visibilidade local ao Host."""
        if sys.platform != "win32":
            return False
        if os.environ.get("DAV_HEADLESS_SYNTHETIC") == "1":
            return False
        try:
            hwnd = int(self.winId())
            if hwnd <= 0:
                return False
            user32 = ctypes.windll.user32
            res = bool(user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE))
            self._capture_excluded = res
            return res
        except Exception:
            return False

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_capture_exclusion()
        if not self._user_repositioned:
            self.reposition_top_right()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self._drag_offset = gpos - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self.move(gpos - self._drag_offset)
            self._user_repositioned = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rc = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
        bg = QColor(8, 52, 70, 224 if self._hovered else 196)
        border = QColor(255, 255, 255, 205 if self._hovered else 175)
        p.setBrush(QBrush(bg))
        p.setPen(QPen(border, 1.25))
        radius = rc.height() / 2.0
        p.drawRoundedRect(rc, radius, radius)
        p.end()

    def update_session_state(
        self,
        peer_count: int,
        perms: Optional[Dict[str, bool]] = None,
        audio_enabled: bool = True,
        peer_label: str = "",
        route_mode: str = "",
        unattended: bool = False,
    ) -> None:
        p = perms or {}
        tags: List[str] = ["TELA"]
        active_devs: List[str] = []

        allow_kb = bool(p.get("allow_keyboard", p.get("allow_input", False)))
        allow_ms = bool(p.get("allow_mouse", p.get("allow_input", False)))
        allow_gp = bool(p.get("allow_gamepad", False))
        allow_cb = bool(p.get("allow_clipboard", False))
        allow_files = bool(p.get("allow_files", False))
        admin_on = bool(p.get("admin_elevated", False))

        if audio_enabled:
            tags.append("AUDIO")
            active_devs.append("audio")
        if allow_kb and allow_ms:
            tags.append("CONTROLE (TECLADO + MOUSE)")
        elif allow_kb:
            tags.append("CONTROLE (TECLADO)")
        elif allow_ms:
            tags.append("CONTROLE (MOUSE)")
        if allow_kb:
            active_devs.append("keyboard")
        if allow_ms:
            active_devs.append("mouse")
        if allow_gp:
            tags.append("GAMEPAD")
            active_devs.append("gamepad")
        if allow_cb:
            tags.append("CLIPBOARD")
            active_devs.append("clipboard")
        if allow_files:
            tags.append("ARQUIVOS")
            active_devs.append("files")
        if admin_on:
            tags.append("ADMIN")
            active_devs.append("admin")

        if peer_count >= 2:
            who = f"{peer_count} USUARIOS ATIVOS"
        else:
            who = peer_label if peer_label else (f"{peer_count} cliente(s)" if peer_count > 0 else "Standby")

        summary = f"DA-V [{who}]  |  {' + '.join(tags)}"
        self.lbl_summary.setText(summary)
        self.setToolTip(summary)

        self._peer_count = max(0, int(peer_count))
        self._mode_badge = _format_transmission_mode_badge(route_mode, unattended=unattended)
        self._active_device_keys = active_devs
        self._status_strip.set_state(self._mode_badge, self._peer_count, active_devs)

        any_interactive = bool(allow_kb or allow_ms or allow_gp or allow_cb or allow_files or admin_on)
        self.btn_revoke.setVisible(any_interactive)
        self.adjustSize()
        self.update()
        if not self._user_repositioned:
            self.reposition_top_right()

    def reposition_top_right(self) -> None:
        try:
            screen = QApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                x = geo.right() - self.width() - 16
                y = geo.top() + 14
                self.move(max(geo.left() + 8, x), y)
        except Exception:
            pass

    def reposition_top_center(self) -> None:
        """Mantido por retrocompatibilidade: ancora a pilula no canto superior direito."""
        self.reposition_top_right()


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
