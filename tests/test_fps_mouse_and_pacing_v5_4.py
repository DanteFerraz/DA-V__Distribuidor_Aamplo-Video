# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Suite de Validacao — Fluidez 60 FPS (Triple-Buffer, Pacing IDR, FEC Proporcional)
e Mouse FPS 360 Sem Bloqueio de Borda — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
import types

import numpy as np
import pytest

from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.host_cursor_probe import HostCursorProbe
from src.dav.modules.remote_desktop.injector_base import MonitorBounds
from src.dav.modules.remote_desktop.protocol import (
    EvType,
    InputEventPacket,
    MouseBtn,
    WsMsgType,
)
from src.dav.modules.stream_engine.multipeer_state import TripleFrameRing
from src.dav.modules.transport_p2p.crypto_pake import PacketCipher
from src.dav.modules.transport_p2p.data_plane import DataPlaneReceiver, DataPlaneSender
from src.dav.modules.transport_p2p.fec_engine import AdaptiveFecPolicy
from src.ui.main_window import DavMainWindow
from src.ui.qt_compat import (
    QApplication,
    QEvent,
    QImage,
    QPointF,
    Qt,
    QtGui,
)
from src.ui.raw_mouse_capture import (
    AnchorWarpController,
    RIM_TYPEMOUSE,
    Win32RawMouseGrabber,
    _RAWINPUTHEADER,
    _RAWINPUT_MOUSE,
    _RAWMOUSE,
    decode_raw_mouse_struct,
)
from src.ui.widgets.canvas import VideoCanvasWidget

QKeyEvent = QtGui.QKeyEvent
QMouseEvent = QtGui.QMouseEvent
app = QApplication.instance() or QApplication([])


# =============================================================================
# 1. Protocolo: RELEASE_KEYBOARD / RELEASE_MOUSE + WsMsgType.HOST_CURSOR_STATE
# =============================================================================

def test_protocol_unpacks_singular_releases_and_host_cursor_state():
    for ev_t in (EvType.MOVE_REL, EvType.RELEASE_ALL, EvType.RELEASE_KEYBOARD, EvType.RELEASE_MOUSE):
        raw = InputEventPacket(ev_type=ev_t, x_val=-42, y_val=19).pack()
        unpacked = InputEventPacket.unpack(raw)
        assert unpacked is not None
        assert unpacked.ev_type == ev_t
        assert unpacked.x_val == -42
        assert unpacked.y_val == 19

    assert int(WsMsgType.HOST_CURSOR_STATE) == 0x0F


# =============================================================================
# 2. Triple-Buffer WGC O(1) e eliminacao de re-encode duplicado
# =============================================================================

def test_triple_frame_ring_o1_swap_and_no_duplicate_reencode():
    ring = TripleFrameRing(height=64, width=64, channels=4)

    # Sem quadros publicados ainda
    _, cid0, _, _, is_new0 = ring.acquire_latest(-1)
    assert cid0 == 0 and is_new0 is False

    # Produtor grava quadro 1 fora do lock e publica
    b1 = ring.write_buffer()
    b1.fill(111)
    c1 = ring.publish_write(1.0, 1.001)
    assert c1 == 1
    assert ring.new_frame_evt.is_set()

    # Consumidor adquire quadro 1
    out1, cid1, ts1, te1, is_new1 = ring.acquire_latest(-1)
    assert is_new1 is True and cid1 == 1 and int(out1[0, 0, 0]) == 111
    assert ts1 == 1.0 and te1 == 1.001

    # Nova leitura sem quadro novo deve sinalizar is_new=False (sem re-encode duplicado)
    _, cid1_dup, _, _, is_new_dup = ring.acquire_latest(cid1)
    assert is_new_dup is False and cid1_dup == 1

    # Produtor grava quadros 2 e 3 antes do consumidor ler -> consumidor pula direto para quadro 3
    ring.write_buffer().fill(222)
    ring.publish_write(2.0, 2.001)
    ring.write_buffer().fill(77)
    ring.publish_write(3.0, 3.001)

    out3, cid3, _, _, is_new3 = ring.acquire_latest(cid1)
    assert is_new3 is True and cid3 == 3 and int(out3[0, 0, 0]) == 77
    # O buffer anterior (out1) nao foi sobrescrito enquanto consumidor o segurava
    assert out3 is not out1


# =============================================================================
# 3. Pacing de rajadas IDR, FEC proporcional e preservacao 1:1 (4:4:4 BT.709)
# =============================================================================

def test_large_idr_micro_pacing_proportional_fec_and_5_packet_loss_recovery():
    # Verifica politica FEC proporcional em keyframes grandes (ex.: 140 fragmentos)
    m_idr_large = AdaptiveFecPolicy.choose_parity(k_data=140, is_keyframe=True, loss_rate=0.0)
    m_p_clean = AdaptiveFecPolicy.choose_parity(k_data=20, is_keyframe=False, loss_rate=0.0)
    assert m_idr_large >= 6
    assert m_p_clean == 0

    # Verifica GOP estendido (10s) preservando 4:4:4 BT.709 intacto
    enc = VideoEncoder(
        codec_type="libx264",
        width=320,
        height=180,
        fps=60,
        bitrate_kbps=12000,
        fidelity_profile="auto",
    )
    try:
        assert enc.active_pixel_format == "yuv444p"
        assert enc._av_codec.gop_size == 600
    finally:
        enc.close()

    # Verifica envio real de P-frame pequeno (cut-through) vs IDR grande (micro-paced + recuperacao de 5 perdas)
    tx_pkts: list[bytes] = []
    dp_s = DataPlaneSender(pin="554-123", send_raw_fn=tx_pkts.append, initial_bitrate_kbps=16000, fps=60)
    dp_r = DataPlaneReceiver(pin="554-123")
    key_a, key_b = os.urandom(32), os.urandom(32)
    iv_a, iv_b = os.urandom(12), os.urandom(12)
    dp_s.pake.confirmed = True
    dp_r.pake.confirmed = True
    dp_s.pake.cipher = PacketCipher(key_a, key_b, iv_a, iv_b)
    dp_r.pake.cipher = PacketCipher(key_b, key_a, iv_b, iv_a)

    # P-frame pequeno (18 KB): cut-through rapido
    tx_pkts.clear()
    t0 = time.perf_counter()
    pkts_p, _, m_p = dp_s.send_video_frame(os.urandom(18 * 1024), is_keyframe=False, frame_interval_sec=1 / 60)
    dt_p_ms = (time.perf_counter() - t0) * 1000.0
    assert pkts_p > 0 and m_p == 0 and dt_p_ms < 25.0

    # Keyframe IDR grande (180 KB ~ 142 fragmentos): recebe FEC >= 6 e suporta perda de 5 pacotes consecutivos!
    idr_payload = os.urandom(180 * 1024)
    tx_pkts.clear()
    t1 = time.perf_counter()
    pkts_kf, _, m_kf = dp_s.send_video_frame(idr_payload, is_keyframe=True, frame_interval_sec=1 / 60)
    dt_kf_ms = (time.perf_counter() - t1) * 1000.0
    assert m_kf >= 6
    assert pkts_kf == len(tx_pkts)
    assert dt_kf_ms >= 1.5  # Micro-pacing aplicado contra rajada instantanea de 6 Gbps

    # Simula perda de 5 pacotes consecutivos na cauda dos dados (antes das paridades FEC)
    drop_indices = {120, 121, 122, 123, 124}
    recovered = None
    for idx, pkt in enumerate(tx_pkts):
        if idx in drop_indices:
            continue
        ev = dp_r.process_packet(pkt)
        if ev["kind"] == "video_frame":
            recovered = ev["frame_bytes"]
            break

    assert recovered == idr_payload
    assert dp_r.fec_recovered_frames >= 1


# =============================================================================
# 4. Sonda de cursor no Host (HostCursorProbe) com histerese anti-oscilacao
# =============================================================================

def test_host_cursor_probe_debounce_transitions():
    samples = iter([False, True, False, True, True, True, False, False])
    probe = HostCursorProbe(
        monitor_bounds=MonitorBounds(0, 0, 1920, 1080),
        debounce_ticks=2,
        probe_fn=lambda: next(samples),
    )
    assert probe.is_locked is False
    assert probe.poll() is None   # False
    assert probe.poll() is None   # 1o True (pisca isolada ignorada)
    assert probe.poll() is None   # volta para False -> zera contagem
    assert probe.poll() is None   # 1o True
    assert probe.poll() is True   # 2o True -> transicao confirmada para FPS locked!
    assert probe.is_locked is True
    assert probe.poll() is None   # permanece True
    assert probe.poll() is None   # 1o False
    assert probe.poll() is False  # 2o False -> transicao confirmada para menu/desktop!
    assert probe.is_locked is False


# =============================================================================
# 5. Mouse FPS 360: Raw Input structs, AnchorWarp infinito e fail-safe de foco
# =============================================================================

def test_win32_raw_mouse_struct_layout_and_anchor_warp_infinite_360():
    # Valida alinhamento exato da estrutura C Win32 RAWMOUSE (evita leitura desalinhada de lLastX/lLastY)
    assert ctypes.sizeof(_RAWMOUSE) == 24
    assert _RAWMOUSE.lLastX.offset == 12
    assert _RAWMOUSE.lLastY.offset == 16
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(_RAWINPUTHEADER) == 24
        assert ctypes.sizeof(_RAWINPUT_MOUSE) == 48

    raw = _RAWINPUT_MOUSE()
    raw.header.dwType = RIM_TYPEMOUSE
    raw.mouse.usFlags = 0  # MOUSE_MOVE_RELATIVE
    raw.mouse.lLastX = 37
    raw.mouse.lLastY = -14
    assert decode_raw_mouse_struct(raw) == (37, -14)

    # Dispositivo absoluto (bit 0 = 1) deve ser ignorado pelo leitor relativo
    raw.mouse.usFlags = 1
    assert decode_raw_mouse_struct(raw) is None

    # AnchorWarpController: simula 300 movimentos continuos para a direita (> 12.000 px) dentro de janela 800x600
    aw = AnchorWarpController()
    aw.activate(400.0, 300.0)
    # Primeiro salto antes de centrar e descartado com recenter=True
    first = aw.process_move(120.0, 80.0)
    assert first == (0, 0, True)
    # Eco sintetico no centro (400, 300) e ignorado
    assert aw.process_move(400.0, 300.0) is None

    total_dx = 0
    for _ in range(300):
        step = aw.process_move(445.0, 298.0)
        assert step == (45, -2, True)
        total_dx += step[0]
        # Eco de recenter volta para (400, 300) -> ignorado
        assert aw.process_move(400.0, 300.0) is None
    assert total_dx == 13500  # Multiplos giros 360 graus sem bater na borda de 800 px!


def test_canvas_auto_fps_360_mode_override_clicks_and_failsafe_release(monkeypatch):
    canvas = VideoCanvasWidget()
    canvas.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    emitted: list[InputEventPacket] = []
    canvas.remote_input_event.connect(emitted.append)

    warped_pts: list[tuple[int, int]] = []
    monkeypatch.setattr(canvas, "_warp_cursor_to_local", lambda x, y: warped_pts.append((x, y)))
    monkeypatch.setattr(Win32RawMouseGrabber, "is_available", property(lambda _self: False))  # exercita AnchorWarp deterministico

    try:
        canvas.resize(800, 600)
        canvas.show()
        img = QImage(800, 600, QImage.Format.Format_RGB888)
        img.fill(Qt.GlobalColor.black)
        canvas.update_frame(img, 60.0, 12.0, 2.0, 10, 1)
        canvas.host_allows_mouse = True
        canvas.remote_mouse_enabled = True
        monkeypatch.setattr(canvas, "hasFocus", lambda: True)
        monkeypatch.setattr(canvas, "isActiveWindow", lambda: True)

        # 1. Host entra em gameplay 3D -> ativa Mouse FPS 360 automaticamente
        canvas.set_host_fps_cursor_locked(True)
        assert canvas.relative_mouse_mode is True
        assert canvas.is_pointer_lock_active is True
        assert canvas._anchor_warp.is_active is True
        assert len(warped_pts) >= 1

        # 2. Movimento no canvas gera MOVE_REL continuo e recentra sem eco
        canvas._anchor_warp._awaiting_initial_center = False
        ax, ay = canvas._anchor_warp.anchor
        mv = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(ax + 60.0, ay - 20.0),
            QPointF(ax + 60.0, ay - 20.0),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mouseMoveEvent(mv)
        canvas._flush_coalesced_move()
        rel_pkts = [p for p in emitted if p.ev_type == EvType.MOVE_REL]
        assert rel_pkts and rel_pkts[-1].x_val == 60 and rel_pkts[-1].y_val == -20

        # 3. Clique de tiro em modo FPS envia (0, 0) (nunca salto absoluto)
        emitted.clear()
        pr = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(410.0, 310.0),
            QPointF(410.0, 310.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mousePressEvent(pr)
        btn_pkts = [p for p in emitted if p.ev_type == EvType.BTN_DOWN]
        assert btn_pkts and btn_pkts[-1].x_val == 0 and btn_pkts[-1].y_val == 0

        # 4. Ctrl+Alt+M libera imediatamente o cursor mesmo com jogo 3D ativo
        ev_unlock = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_M,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
        )
        canvas.keyPressEvent(ev_unlock)
        assert canvas.relative_mouse_mode is False
        assert canvas.is_pointer_lock_active is False

        # 5. Jogo abre menu (False) e volta ao 3D (True) -> Auto FPS reengaja sozinho
        canvas.set_host_fps_cursor_locked(False)
        canvas.set_host_fps_cursor_locked(True)
        assert canvas.relative_mouse_mode is True
        assert canvas.is_pointer_lock_active is True

        # 6. Abertura de folha SettingsSheet -> libera obrigatoriamente o pointer-lock
        canvas.set_overlay_blocking_cursor(True)
        assert canvas.is_pointer_lock_active is False
        canvas.set_overlay_blocking_cursor(False)
        assert canvas.is_pointer_lock_active is True

        # 7. Perda de foco (Alt+Tab) -> libera obrigatoriamente o pointer-lock
        monkeypatch.setattr(canvas, "isActiveWindow", lambda: False)
        assert canvas.sync_pointer_lock() is False
        assert canvas.is_pointer_lock_active is False
    finally:
        canvas.close()
        canvas.deleteLater()
        app.processEvents()


def test_win32_raw_mouse_grabber_lifecycle_and_unclip_failsafe(monkeypatch):
    grabber = Win32RawMouseGrabber()
    clip_calls = []
    reg_calls = []
    setpos_calls = []

    def _fake_reg(rid_ptr, count, size):
        rid = rid_ptr._obj
        reg_calls.append((rid.usUsagePage, rid.usUsage, rid.dwFlags, rid.hwndTarget))
        return 1

    def _fake_clip(rc_ptr):
        clip_calls.append(None if rc_ptr is None else True)
        return 1

    def _fake_setpos(x, y):
        setpos_calls.append((x, y))
        return 1

    fake_u32 = types.SimpleNamespace(
        RegisterRawInputDevices=_fake_reg,
        ClipCursor=_fake_clip,
        SetCursorPos=_fake_setpos,
        GetRawInputData=lambda *a: 0xFFFFFFFF,
    )
    grabber._user32 = fake_u32
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("DAV_HEADLESS_SYNTHETIC", raising=False)

    assert grabber.acquire(hwnd=4242, clip_rect=(100, 100, 900, 700)) is True
    assert grabber.is_active is True
    assert grabber.is_clipped is True
    assert reg_calls[-1] == (1, 2, 0, 4242)
    assert clip_calls[-1] is True
    assert setpos_calls[-1] == (500, 400)

    grabber.release()
    assert grabber.is_active is False
    assert grabber.is_clipped is False
    assert clip_calls[-1] is None  # ClipCursor(None) obrigatoriamente chamado!
    assert reg_calls[-1][2] == 1   # RIDEV_REMOVE


def test_main_window_wires_host_cursor_state_and_auto_fps_checkbox():
    win = DavMainWindow(custom_pin="512-304")
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    try:
        assert win.settings_sheet.chk_auto_fps_mouse.isChecked() is True
        win.is_receiving = True
        win._on_host_cursor_state_event(True)
        assert win.video_canvas.host_fps_cursor_locked is True
        assert win.video_canvas.relative_mouse_mode is True

        win.settings_sheet.chk_auto_fps_mouse.setChecked(False)
        assert win.video_canvas.auto_fps_mouse_enabled is False
        assert win.video_canvas.relative_mouse_mode is False
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()
