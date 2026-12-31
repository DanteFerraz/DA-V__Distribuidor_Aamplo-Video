# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Captura de Mouse FPS 360 Continuo (Win32 Raw Input WM_INPUT + ClipCursor e Anchor-Warp)
Autor: Dante Ferraz (MonoTech)

Elimina o bloqueio de camera nas bordas da janela ou do monitor em jogos de primeira pessoa:
- No Windows: registra `WM_INPUT` (somente em primeiro plano, sem hooks globais) para ler
  deslocamentos relativos brutos do hardware (`RAWMOUSE.lLastX`, `lLastY`) imunes as bordas
  da tela e a eventos sinteticos de `SetCursorPos`, combinados com `ClipCursor` na area do video.
- No Linux / fallback: utiliza `AnchorWarpController` com ancora fixa no centro do viewport,
  descartando o eco sintetico `(0, 0)` de `QCursor.setPos`.
- Garantia fail-safe: registra limpeza `atexit` e libera `ClipCursor(None)` incondicionalmente
  ao perder foco, trocar de janela, abrir paineis ou encerrar.
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import os
import sys
from typing import Optional, Tuple

WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIM_TYPEMOUSE = 0
MOUSE_MOVE_RELATIVE = 0x00
HID_USAGE_PAGE_GENERIC = 0x01
HID_USAGE_GENERIC_MOUSE = 0x02
RIDEV_REMOVE = 0x00000001


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int32), ("y", ctypes.c_int32)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", ctypes.c_uint32),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", ctypes.c_uint32),
        ("pt", _POINT),
    ]


class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", ctypes.c_uint16),
        ("usUsage", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("hwndTarget", wintypes.HWND),
    ]


class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", ctypes.c_uint32),
        ("dwSize", ctypes.c_uint32),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class _RAWMOUSE_BTN_STRUCT(ctypes.Structure):
    _fields_ = [
        ("usButtonFlags", ctypes.c_uint16),
        ("usButtonData", ctypes.c_uint16),
    ]


class _RAWMOUSE_BTN_UNION(ctypes.Union):
    _fields_ = [
        ("ulButtons", ctypes.c_uint32),
        ("s", _RAWMOUSE_BTN_STRUCT),
    ]


class _RAWMOUSE(ctypes.Structure):
    _fields_ = [
        ("usFlags", ctypes.c_uint16),
        ("u", _RAWMOUSE_BTN_UNION),
        ("ulRawButtons", ctypes.c_uint32),
        ("lLastX", ctypes.c_int32),
        ("lLastY", ctypes.c_int32),
        ("ulExtraInformation", ctypes.c_uint32),
    ]


class _RAWINPUT_MOUSE(ctypes.Structure):
    _fields_ = [
        ("header", _RAWINPUTHEADER),
        ("mouse", _RAWMOUSE),
    ]


def decode_raw_mouse_struct(raw_input: _RAWINPUT_MOUSE) -> Optional[Tuple[int, int]]:
    """Extrai `(dx, dy)` relativo de uma estrutura `_RAWINPUT_MOUSE` valida."""
    if raw_input.header.dwType != RIM_TYPEMOUSE:
        return None
    # Bit 0 de usFlags == 0 indica MOUSE_MOVE_RELATIVE (ignora tablets absolutos)
    if (int(raw_input.mouse.usFlags) & 0x01) != MOUSE_MOVE_RELATIVE:
        return None
    dx = int(raw_input.mouse.lLastX)
    dy = int(raw_input.mouse.lLastY)
    if dx == 0 and dy == 0:
        return None
    return dx, dy


class Win32RawMouseGrabber:
    """
    Gerencia `RegisterRawInputDevices` (primeiro plano) + `ClipCursor` no Windows.
    Seguro para ambientes headless/testes: nao toca na API Win32 quando `DAV_HEADLESS_SYNTHETIC=1`.
    """

    def __init__(self):
        self._registered_hwnd: int = 0
        self._is_clipped: bool = False
        self._is_active: bool = False
        self._clip_rect: Optional[Tuple[int, int, int, int]] = None
        self._raw_buf = _RAWINPUT_MOUSE()
        self._user32 = None
        if sys.platform == "win32":
            try:
                u32 = ctypes.windll.user32
                u32.RegisterRawInputDevices.argtypes = [
                    ctypes.POINTER(_RAWINPUTDEVICE),
                    ctypes.c_uint,
                    ctypes.c_uint,
                ]
                u32.RegisterRawInputDevices.restype = wintypes.BOOL
                u32.GetRawInputData.argtypes = [
                    wintypes.HANDLE,
                    ctypes.c_uint,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_uint),
                    ctypes.c_uint,
                ]
                u32.GetRawInputData.restype = ctypes.c_uint
                u32.ClipCursor.argtypes = [ctypes.c_void_p]
                u32.ClipCursor.restype = wintypes.BOOL
                u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
                u32.SetCursorPos.restype = wintypes.BOOL
                self._user32 = u32
            except Exception:
                self._user32 = None
        atexit.register(self.release)

    @property
    def is_available(self) -> bool:
        return (
            sys.platform == "win32"
            and self._user32 is not None
            and os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1"
        )

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def is_clipped(self) -> bool:
        return self._is_clipped

    def acquire(self, hwnd: int, clip_rect: Tuple[int, int, int, int]) -> bool:
        """Registra WM_INPUT no HWND top-level e confina o ponteiro na area do video."""
        if not self.is_available or hwnd <= 0:
            return False

        left, top, right, bottom = (int(c) for c in clip_rect)
        if right - left < 8 or bottom - top < 8:
            return False
        # Recuo interno de 2 px para o cursor nunca encostar na borda externa da janela
        in_l, in_t = left + 2, top + 2
        in_r, in_b = max(in_l + 4, right - 2), max(in_t + 4, bottom - 2)
        cx, cy = (in_l + in_r) // 2, (in_t + in_b) // 2

        if self._registered_hwnd != hwnd:
            if self._registered_hwnd:
                self._unregister_raw_device()
            rid = _RAWINPUTDEVICE(
                usUsagePage=HID_USAGE_PAGE_GENERIC,
                usUsage=HID_USAGE_GENERIC_MOUSE,
                dwFlags=0,  # Estritamente foreground (desliga automaticamente ao perder foco)
                hwndTarget=hwnd,
            )
            ok_reg = bool(
                self._user32.RegisterRawInputDevices(
                    ctypes.byref(rid),
                    1,
                    ctypes.sizeof(_RAWINPUTDEVICE),
                )
            )
            if not ok_reg:
                return False
            self._registered_hwnd = hwnd

        rc = _RECT(left=in_l, top=in_t, right=in_r, bottom=in_b)
        ok_clip = bool(self._user32.ClipCursor(ctypes.byref(rc)))
        if not self._is_active:
            try:
                self._user32.SetCursorPos(cx, cy)
            except Exception:
                pass
        self._is_clipped = ok_clip
        self._clip_rect = (in_l, in_t, in_r, in_b)
        self._is_active = True
        return True

    def update_clip_rect(self, clip_rect: Tuple[int, int, int, int]) -> None:
        if not self._is_active or not self.is_available:
            return
        left, top, right, bottom = (int(c) for c in clip_rect)
        if right - left < 8 or bottom - top < 8:
            return
        in_l, in_t = left + 2, top + 2
        in_r, in_b = max(in_l + 4, right - 2), max(in_t + 4, bottom - 2)
        new_tuple = (in_l, in_t, in_r, in_b)
        if new_tuple == self._clip_rect:
            return
        rc = _RECT(left=in_l, top=in_t, right=in_r, bottom=in_b)
        self._is_clipped = bool(self._user32.ClipCursor(ctypes.byref(rc)))
        self._clip_rect = new_tuple

    def _unregister_raw_device(self) -> None:
        if self._user32 is None or not self._registered_hwnd:
            self._registered_hwnd = 0
            return
        try:
            rid = _RAWINPUTDEVICE(
                usUsagePage=HID_USAGE_PAGE_GENERIC,
                usUsage=HID_USAGE_GENERIC_MOUSE,
                dwFlags=RIDEV_REMOVE,
                hwndTarget=0,
            )
            self._user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(_RAWINPUTDEVICE))
        except Exception:
            pass
        self._registered_hwnd = 0

    def release(self) -> None:
        """Libera incondicionalmente ClipCursor e remove registro WM_INPUT."""
        was_clipped = self._is_clipped
        self._is_active = False
        self._is_clipped = False
        self._clip_rect = None
        if self._user32 is not None and (was_clipped or self._registered_hwnd):
            try:
                self._user32.ClipCursor(None)
            except Exception:
                pass
        if self._registered_hwnd:
            self._unregister_raw_device()

    def parse_native_message(self, message_ptr: int) -> Optional[Tuple[int, int]]:
        """Decodifica `MSG*` do `nativeEvent` Qt; retorna `(dx, dy)` se for `WM_INPUT` de mouse."""
        if not self._is_active or self._user32 is None or not message_ptr:
            return None
        try:
            msg = ctypes.cast(int(message_ptr), ctypes.POINTER(_MSG)).contents
        except Exception:
            return None
        if msg.message != WM_INPUT:
            return None
        buf_size = ctypes.c_uint(ctypes.sizeof(_RAWINPUT_MOUSE))
        res = self._user32.GetRawInputData(
            msg.lParam,
            RID_INPUT,
            ctypes.byref(self._raw_buf),
            ctypes.byref(buf_size),
            ctypes.sizeof(_RAWINPUTHEADER),
        )
        if res == 0xFFFFFFFF or res < ctypes.sizeof(_RAWINPUTHEADER):
            return None
        return decode_raw_mouse_struct(self._raw_buf)


class AnchorWarpController:
    """
    Fallback multiplataforma (Linux X11/Wayland e ambientes sem WM_INPUT):
    mede deslocamentos relativos a partir de uma ancora fixa no centro do viewport,
    descartando o eco sintetico `(0, 0)` gerado pelo re-centramento do cursor.
    """

    def __init__(self):
        self._active: bool = False
        self._anchor_x: float = 0.0
        self._anchor_y: float = 0.0
        self._awaiting_initial_center: bool = False

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def anchor(self) -> Tuple[float, float]:
        return (self._anchor_x, self._anchor_y)

    def activate(self, anchor_x: float, anchor_y: float) -> None:
        self._anchor_x = float(anchor_x)
        self._anchor_y = float(anchor_y)
        self._active = True
        self._awaiting_initial_center = True

    def update_anchor(self, anchor_x: float, anchor_y: float) -> None:
        self._anchor_x = float(anchor_x)
        self._anchor_y = float(anchor_y)

    def deactivate(self) -> None:
        self._active = False
        self._awaiting_initial_center = False

    def process_move(self, wx: float, wy: float) -> Optional[Tuple[int, int, bool]]:
        """
        Processa posicao local `(wx, wy)` em modo relativo por ancora fixa.
        Retorna `(dx, dy, need_recenter)` ou `None` quando o evento e o proprio eco de centragem.
        """
        if not self._active:
            return None
        dx = int(round(float(wx) - self._anchor_x))
        dy = int(round(float(wy) - self._anchor_y))
        if dx == 0 and dy == 0:
            self._awaiting_initial_center = False
            return None
        if self._awaiting_initial_center:
            # Descarta o primeiro salto antes do cursor chegar ao centro apos ativar o modo FPS
            self._awaiting_initial_center = False
            return (0, 0, True)
        return (dx, dy, True)
