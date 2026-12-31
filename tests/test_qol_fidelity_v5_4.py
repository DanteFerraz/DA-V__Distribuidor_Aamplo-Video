# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de Validacao — Qualidade de Vida, Fidelidade 1:1, Visao Limpa e Pilula Discreta do Host (v5.4.0)
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import os
import sys
import types

import numpy as np
import pytest

from src.dav.modules.codec.decoder import VideoDecoder
from src.dav.modules.codec.encoder import VideoEncoder, normalize_fidelity_profile
from src.ui.glass import VideoOverlayControls, icons
from src.ui.glass.security_ui import HostSessionBanner, _WDA_EXCLUDEFROMCAPTURE
from src.ui.main_window import DavMainWindow
from src.ui.qt_compat import (
    QApplication,
    QEvent,
    QImage,
    QPainter,
    QPointF,
    QRectF,
    Qt,
    QtGui,
)
QKeyEvent = QtGui.QKeyEvent
from src.ui.widgets.canvas import VideoCanvasWidget

app = QApplication.instance() or QApplication([])


# =============================================================================
# 1. Eliminacao do cursor local duplicado no cliente (modo interativo)
# =============================================================================

def test_canvas_local_cursor_hides_only_when_focused_and_interactive_inside_video(monkeypatch):
    canvas = VideoCanvasWidget()
    canvas.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    try:
        canvas.resize(1000, 600)
        canvas.show()
        img = QImage(800, 600, QImage.Format.Format_RGB888)
        img.fill(Qt.GlobalColor.darkGray)
        canvas.update_frame(img, 60.0, 12.0, 2.0, 10, 1)
        canvas.host_allows_mouse = True
        canvas.remote_mouse_enabled = True

        # Simula janela em foco e widget focado de forma deterministica em ambiente offscreen
        monkeypatch.setattr(canvas, "hasFocus", lambda: True)
        monkeypatch.setattr(canvas, "isActiveWindow", lambda: True)

        vr = canvas.video_target_rect()
        assert vr.left() > 0  # Pillarboxes laterais (800x600 dentro de 1000x600)

        # Ponteiro dentro do retangulo do video -> cursor oculto (BlankCursor)
        assert canvas.sync_local_cursor((float(vr.center().x()), float(vr.center().y()))) is True
        assert canvas.is_local_cursor_hidden is True
        assert canvas.cursor().shape() == Qt.CursorShape.BlankCursor

        # Ponteiro nas margens pretas fora do video -> cursor restaurado
        assert canvas.sync_local_cursor((2.0, float(vr.center().y()))) is False
        assert canvas.is_local_cursor_hidden is False

        # Volta ao video -> oculta novamente
        assert canvas.sync_local_cursor((float(vr.center().x()), float(vr.center().y()))) is True

        # Folha sobreposta aberta (SettingsSheet / StatsSheet) -> cursor restaurado
        canvas.set_overlay_blocking_cursor(True)
        assert canvas.is_local_cursor_hidden is False
        canvas.set_overlay_blocking_cursor(False)
        assert canvas.is_local_cursor_hidden is True

        # Desativar preferencia do usuario -> cursor restaurado
        canvas.set_hide_local_cursor(False)
        assert canvas.is_local_cursor_hidden is False
        canvas.set_hide_local_cursor(True)
        assert canvas.is_local_cursor_hidden is True

        # Perda de foco da janela -> cursor restaurado
        monkeypatch.setattr(canvas, "isActiveWindow", lambda: False)
        assert canvas.sync_local_cursor() is False
        monkeypatch.setattr(canvas, "isActiveWindow", lambda: True)
        assert canvas.sync_local_cursor() is True

        # Mouse remoto pausado ou revogado pelo Host -> cursor restaurado
        canvas.remote_mouse_enabled = False
        assert canvas.sync_local_cursor() is False
        canvas.remote_mouse_enabled = True
        assert canvas.sync_local_cursor() is True

        # Desconexao limpa -> cursor restaurado
        canvas.clear_display()
        assert canvas.is_local_cursor_hidden is False
    finally:
        canvas.close()
        canvas.deleteLater()
        app.processEvents()


# =============================================================================
# 2. Fidelidade 1:1 (Codec BT.709 4:4:4 / 4:2:0 + Fallback + Canvas HiDPI)
# =============================================================================

def test_encoder_fidelity_profiles_bt709_and_sharpness():
    assert normalize_fidelity_profile("fidelity_444") == "fidelity_444"
    assert normalize_fidelity_profile("balanced_420") == "balanced_420"
    assert normalize_fidelity_profile("auto") == "auto"

    # Quadro sintetico com bordas finas vermelhas e brancas (estressa subamostragem de croma)
    w, h = 640, 360
    frame = np.full((h, w, 4), (24, 24, 24, 255), dtype=np.uint8)
    for y in range(20, h - 20, 16):
        frame[y:y + 2, 20:300, :] = (40, 60, 255, 255)   # linhas finas vermelhas (BGRA)
        frame[y:y + 2, 320:600, :] = (245, 250, 255, 255)  # linhas finas brancas

    enc_444 = VideoEncoder(
        codec_type="libx264",
        width=w,
        height=h,
        fps=60,
        bitrate_kbps=12000,
        fidelity_profile="fidelity_444",
    )
    enc_420 = VideoEncoder(
        codec_type="libx264",
        width=w,
        height=h,
        fps=60,
        bitrate_kbps=8000,
        fidelity_profile="auto",
    )
    dec_444 = VideoDecoder()
    dec_420 = VideoDecoder()
    try:
        assert enc_444.active_pixel_format == "yuv444p"
        assert "444" in enc_444.active_backend_name
        assert enc_420.active_pixel_format == "yuv420p"
        assert "420" in enc_420.active_backend_name

        out_444 = None
        out_420 = None
        for _ in range(4):
            p444 = enc_444.encode(frame)
            p420 = enc_420.encode(frame)
            assert p444 and p420
            d444 = dec_444.decode(p444, w, h)
            d420 = dec_420.decode(p420, w, h)
            if d444 is not None:
                out_444 = d444
            if d420 is not None:
                out_420 = d420

        assert out_444 is not None and out_420 is not None
        assert out_444.shape == (h, w, 3)
        assert dec_444.last_pixel_format == "yuv444p"
        assert dec_444.last_colorspace == 1  # ITU-R BT.709
        assert dec_420.last_pixel_format == "yuv420p"
        assert dec_420.last_colorspace == 1  # ITU-R BT.709

        # Verifica ganho real de nitidez no canal vermelho (4:4:4 > 4:2:0)
        ref_bgr = frame[:, :, :3].astype(np.float64)
        mse_444_r = float(np.mean((ref_bgr[:, :, 2] - out_444[:, :, 2].astype(np.float64)) ** 2))
        mse_420_r = float(np.mean((ref_bgr[:, :, 2] - out_420[:, :, 2].astype(np.float64)) ** 2))
        psnr_444_r = 10.0 * np.log10((255.0 ** 2) / max(mse_444_r, 1e-6))
        psnr_420_r = 10.0 * np.log10((255.0 ** 2) / max(mse_420_r, 1e-6))
        assert psnr_444_r >= 34.0
        assert psnr_444_r > psnr_420_r + 3.0
    finally:
        enc_444.close()
        enc_420.close()
        dec_444.close()
        dec_420.close()


def test_encoder_transparent_fallback_when_444_rejected(monkeypatch):
    import av
    orig_create = av.CodecContext.create

    class _Reject444Proxy:
        def __init__(self, real_ctx):
            self._real = real_ctx

        def __getattr__(self, item):
            return getattr(self._real, item)

        def __setattr__(self, key, value):
            if key == "_real":
                super().__setattr__(key, value)
                return
            setattr(self._real, key, value)

        def open(self):
            if getattr(self._real, "pix_fmt", "") == "yuv444p":
                raise RuntimeError("simulated driver without 4:4:4")
            return self._real.open()

    def _patched_create(name, mode):
        ctx = orig_create(name, mode)
        if mode == "w":
            return _Reject444Proxy(ctx)
        return ctx

    monkeypatch.setattr(av.CodecContext, "create", _patched_create)

    enc = VideoEncoder(
        codec_type="libx264",
        width=320,
        height=180,
        fps=30,
        bitrate_kbps=12000,
        fidelity_profile="fidelity_444",
    )
    try:
        assert enc.active_pixel_format == "yuv420p"
        frame = np.zeros((180, 320, 4), dtype=np.uint8)
        payload = enc.encode(frame)
        assert payload and len(payload) > 8
    finally:
        enc.close()


def test_canvas_hidpi_1to1_and_smart_smooth_transform(monkeypatch):
    canvas = VideoCanvasWidget()
    canvas.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    try:
        img = QImage(1920, 1080, QImage.Format.Format_RGB888)
        img.fill(Qt.GlobalColor.black)
        canvas.current_image = img
        canvas.is_connected = True

        # Caso 1: Monitor 150% DPI (1280x720 logico = 1920x1080 fisico) -> 1:1 fisico exato sem blur
        monkeypatch.setattr(canvas, "devicePixelRatioF", lambda: 1.5)
        canvas.resize(1280, 720)
        canvas.scale_mode = "native"
        vr_native = canvas.video_target_rect()
        assert (vr_native.width(), vr_native.height()) == (1280, 720)
        assert canvas._is_physical_1to1(vr_native) is True
        canvas.grab()
        assert canvas._last_smooth_transform is False

        # Caso 2: Janela redimensionada (nao 1:1) -> ativa SmoothPixmapTransform para texto nitido
        canvas.scale_mode = "fit"
        canvas.resize(900, 500)
        vr_scaled = canvas.video_target_rect()
        assert canvas._is_physical_1to1(vr_scaled) is False
        canvas.grab()
        assert canvas._last_smooth_transform is True
    finally:
        canvas.close()
        canvas.deleteLater()
        app.processEvents()


# =============================================================================
# 3. Modo Visao Limpa no cliente (Ctrl+Alt+H, botao e SettingsSheet)
# =============================================================================

def test_client_clean_view_toggle_shortcut_and_auto_restore():
    win = DavMainWindow(custom_pin="412-908")
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    try:
        win.resize(1280, 740)
        win.show()
        app.processEvents()

        # Entrar em recepcao ao vivo com primeiro quadro
        win.is_receiving = True
        win._waiting_first_frame = True
        win.stage_stack.setCurrentIndex(win.PAGE_VIEWER_CONN)
        img = QImage(640, 360, QImage.Format.Format_RGB888)
        img.fill(Qt.GlobalColor.darkBlue)
        win.video_canvas.update_frame(img, 60.0, 12.0, 2.0, 50, 1)
        app.processEvents()

        assert win.stage_stack.currentIndex() == win.PAGE_VIDEO
        assert win.nav_pill.isVisible()
        assert win.overlay_controls.isVisible()
        assert win.video_canvas.show_hud is True
        r_cv = win.overlay_controls._zone_rect(VideoOverlayControls.ZONE_CLEAN_VIEW)
        assert win.overlay_controls._zone_at(r_cv.center()) == VideoOverlayControls.ZONE_CLEAN_VIEW

        # Ativa teclado remoto e aciona Ctrl+Alt+H direto no canvas (deve funcionar mesmo no modo interativo)
        win.video_canvas.host_allows_keyboard = True
        win.video_canvas.remote_keyboard_enabled = True
        ev = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_H,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
        )
        win.video_canvas.keyPressEvent(ev)
        app.processEvents()

        assert win._clean_view_enabled is True
        assert not win.nav_pill.isVisible()
        assert not win.overlay_controls.isVisible()
        assert win.video_canvas.show_hud is False
        assert win.settings_sheet.chk_clean_view.isChecked() is True

        # Redimensionar ou sincronizar overlay nao pode fazer a UI vazar durante Visao Limpa
        win.resize(1024, 640)
        win._sync_overlay_controls_state()
        app.processEvents()
        assert not win.nav_pill.isVisible()
        assert not win.overlay_controls.isVisible()

        # Novo Ctrl+Alt+H restaura toda a interface e o HUD previo
        ev2 = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_H,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
        )
        win.video_canvas.keyPressEvent(ev2)
        app.processEvents()
        assert win._clean_view_enabled is False
        assert win.nav_pill.isVisible()
        assert win.overlay_controls.isVisible()
        assert win.video_canvas.show_hud is True

        # Entrar novamente e desconectar -> Visao Limpa reseta automaticamente
        win._set_clean_view(True)
        assert win._clean_view_enabled is True
        win._toggle_receiver()
        app.processEvents()
        assert win._clean_view_enabled is False
        assert win.nav_pill.isVisible()
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


# =============================================================================
# 4. Pilula discreta do Host + novos icones vetoriais + WDA_EXCLUDEFROMCAPTURE
# =============================================================================

def test_discreet_host_pill_icons_modes_and_capture_exclusion(monkeypatch):
    # Valida desenho de todos os novos icones vetoriais
    img = QImage(96, 96, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    box = QRectF(16, 16, 64, 64)
    for fn in (
        lambda qp, b: icons.draw_eye(qp, b, visible=True),
        lambda qp, b: icons.draw_eye(qp, b, visible=False),
        icons.draw_peers,
        icons.draw_keyboard,
        icons.draw_mouse,
        icons.draw_clipboard,
        icons.draw_files,
        icons.draw_lock_revoke,
        icons.draw_stop_square,
    ):
        fn(p, box)
    p.end()
    assert not img.isNull()

    banner = HostSessionBanner()
    banner.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    revoked = []
    stopped = []
    banner.revoke_requested.connect(lambda: revoked.append(True))
    banner.stop_sharing_requested.connect(lambda: stopped.append(True))
    try:
        assert banner.height() == 30
        assert banner.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        # Estado 1: LAN Direto com 2 pares, teclado + mouse + audio
        banner.update_session_state(
            peer_count=2,
            perms={"allow_keyboard": True, "allow_mouse": True, "allow_gamepad": False},
            audio_enabled=True,
            peer_label="NoteBook-juli",
            route_mode="LAN Direto",
            unattended=True,
        )
        assert banner.transmission_type_label == "LAN"
        assert banner.peer_count == 2
        assert banner.active_device_keys == ["audio", "keyboard", "mouse"]
        assert not banner.btn_revoke.isHidden()
        assert not banner.grab().isNull()

        # Estado 2: Blind Relay WSS somente video (sem controle -> btn_revoke oculto)
        banner.update_session_state(
            peer_count=1,
            perms={"allow_keyboard": False, "allow_mouse": False},
            audio_enabled=False,
            route_mode="Blind Relay WSS",
        )
        assert banner.transmission_type_label == "RELAY"
        assert banner.active_device_keys == []
        assert banner.btn_revoke.isHidden()

        # Estado 3: Unattended sem rota ainda + todos dispositivos ativos
        banner.update_session_state(
            peer_count=1,
            perms={
                "allow_keyboard": True,
                "allow_mouse": True,
                "allow_gamepad": True,
                "allow_clipboard": True,
                "allow_files": True,
                "admin_elevated": True,
            },
            audio_enabled=True,
            route_mode="",
            unattended=True,
        )
        assert banner.transmission_type_label == "NAO SUP."
        assert banner.active_device_keys == [
            "audio", "keyboard", "mouse", "gamepad", "clipboard", "files", "admin"
        ]

        # Cliques nos botoes discretos disparam sinais originais
        banner.btn_revoke.click()
        banner.btn_stop.click()
        assert revoked == [True]
        assert stopped == [True]

        # Verifica chamada protegida de SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) no Windows
        if sys.platform == "win32":
            calls = []
            monkeypatch.delenv("DAV_HEADLESS_SYNTHETIC", raising=False)
            fake_u32 = types.SimpleNamespace(
                SetWindowDisplayAffinity=lambda hwnd, aff: calls.append((hwnd, aff)) or 1
            )
            fake_windll = types.SimpleNamespace(user32=fake_u32)
            monkeypatch.setattr("src.ui.glass.security_ui.ctypes.windll", fake_windll, raising=False)
            monkeypatch.setattr(banner, "winId", lambda: 123456)
            assert banner._apply_capture_exclusion() is True
            assert banner.capture_excluded is True
            assert calls == [(123456, _WDA_EXCLUDEFROMCAPTURE)]
    finally:
        banner.close()
        banner.deleteLater()
        app.processEvents()
