# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Sonda Leve de Captura / Ocultacao de Cursor no Host (Jogos FPS 3D) — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Detecta automaticamente quando uma aplicacao em primeiro plano no Host oculta ou
confina o cursor em uma caixa reduzida (padrao de jogos 3D em primeira pessoa)
para sinalizar ao Cliente a ativacao automatica do Mouse FPS 360 relativo,
retornando ao modo absoluto 1:1 ao abrir menus ou inventario.
"""

from __future__ import annotations

import ctypes
import os
import sys
from typing import Callable, Optional, Tuple

from src.dav.modules.remote_desktop.injector_base import MonitorBounds

_CURSOR_SHOWING = 0x00000001
_CURSOR_SUPPRESSED = 0x00000002


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int32), ("y", ctypes.c_int32)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenPos", _POINT),
    ]


def _win32_query_cursor_locked(bounds: MonitorBounds) -> bool:
    """Consulta Win32 GetCursorInfo + GetClipCursor (< 5 us por chamada)."""
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return False

    ci = _CURSORINFO()
    ci.cbSize = ctypes.sizeof(_CURSORINFO)
    ci_ok = False
    try:
        ci_ok = bool(user32.GetCursorInfo(ctypes.byref(ci)))
    except Exception:
        ci_ok = False

    # flags == 0 indica cursor ocultado explicitamente pela aplicacao (exclui CURSOR_SHOWING e CURSOR_SUPPRESSED)
    if ci_ok and ci.flags == 0:
        return True

    # Alguns jogos Unreal/Unity mantem cursor visivel porem confinado em caixa minima no centro da tela
    rc = _RECT()
    try:
        if user32.GetClipCursor(ctypes.byref(rc)):
            clip_w = int(rc.right - rc.left)
            clip_h = int(rc.bottom - rc.top)
            mon_w = max(320, int(bounds.width))
            mon_h = max(240, int(bounds.height))
            if 0 < clip_w < int(mon_w * 0.35) and 0 < clip_h < int(mon_h * 0.35):
                return True
    except Exception:
        pass

    return False


class HostCursorProbe:
    """
    Detector com histerese de estado de cursor preso/oculto no Host.
    Retorna o novo estado booleano apenas quando ocorre uma transicao estavel.
    """

    def __init__(
        self,
        monitor_bounds: Optional[MonitorBounds] = None,
        debounce_ticks: int = 2,
        probe_fn: Optional[Callable[[], bool]] = None,
    ):
        self._bounds = monitor_bounds or MonitorBounds()
        self._debounce_ticks = max(1, int(debounce_ticks))
        self._probe_fn = probe_fn
        self._stable_locked: bool = False
        self._pending_state: Optional[bool] = None
        self._pending_count: int = 0
        self._enabled: bool = (
            probe_fn is not None
            or (sys.platform == "win32" and os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1")
        )

    @property
    def is_locked(self) -> bool:
        return self._stable_locked

    def sample_raw(self) -> bool:
        if not self._enabled:
            return False
        if self._probe_fn is not None:
            try:
                return bool(self._probe_fn())
            except Exception:
                return False
        if sys.platform == "win32":
            return _win32_query_cursor_locked(self._bounds)
        return False

    def poll(self) -> Optional[bool]:
        """Executa uma amostra com debounce. Retorna novo estado booleano somente se mudou."""
        raw = self.sample_raw()
        if raw == self._stable_locked:
            self._pending_state = None
            self._pending_count = 0
            return None

        if self._pending_state != raw:
            self._pending_state = raw
            self._pending_count = 1
        else:
            self._pending_count += 1

        if self._pending_count >= self._debounce_ticks:
            self._stable_locked = raw
            self._pending_state = None
            self._pending_count = 0
            return self._stable_locked
        return None

    def reset(self) -> None:
        self._stable_locked = False
        self._pending_state = None
        self._pending_count = 0
