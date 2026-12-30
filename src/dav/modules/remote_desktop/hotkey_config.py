# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Persistencia, Validacao Anti-Conflito e Parser Portavel de Hotkeys Singulares — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Dominio puro sem dependencia de PySide6:
- Armazena atalhos configuraveis de Teclado e Mouse (Host e Espectador) em `hotkeys.json` (`0600`);
- Normaliza strings de atalho no padrao canonico Qt (`Ctrl+Alt+F9`);
- Bloqueia combinacoes reservadas ao sistema ou ao DA-V (`Ctrl+Alt+Shift+Esc`, `Ctrl+Alt+M`,
  `Ctrl+Alt+F`, `Alt+F4`, teclas sem modificador);
- Traduz atalhos para USB HID Usage ID (para o `HotkeyInputGuard`), Win32 VK/Modificadores
  (`RegisterHotKey`) e X11 KeySym/Modificadores (`XGrabKey`).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Dict, Optional, Set, Tuple

from src.dav.modules.remote_desktop.protocol import KeyMod

# Flags Win32 RegisterHotKey
WIN_MOD_ALT = 0x0001
WIN_MOD_CONTROL = 0x0002
WIN_MOD_SHIFT = 0x0004
WIN_MOD_WIN = 0x0008
WIN_MOD_NOREPEAT = 0x4000

# Mascaras X11 (X.h)
X11_SHIFT_MASK = 1 << 0
X11_CONTROL_MASK = 1 << 2
X11_MOD1_MASK = 1 << 3  # Alt
X11_MOD4_MASK = 1 << 6  # Super / Meta

DEFAULT_HOST_TOGGLE_KEYBOARD = "Ctrl+Alt+F9"
DEFAULT_HOST_TOGGLE_MOUSE = "Ctrl+Alt+F10"
DEFAULT_VIEWER_TOGGLE_KEYBOARD = "Ctrl+Shift+F9"
DEFAULT_VIEWER_TOGGLE_MOUSE = "Ctrl+Shift+F10"

RESERVED_HOTKEYS: Set[str] = {
    "Ctrl+Alt+Shift+Esc",  # Panic Switch DA-V
    "Ctrl+Alt+M",          # Mouse relativo no VideoCanvasWidget
    "Ctrl+Alt+F",          # Fullscreen no VideoCanvasWidget
    "Alt+F4",              # Fechar janela do SO
    "Ctrl+Alt+Del",        # SAS do sistema operacional
    "Ctrl+Alt+Delete",
}

# Tabela canonica: token_normalizado -> (hid_code, win32_vk, x11_keysym)
_KEY_TABLE: Dict[str, Tuple[int, int, int]] = {}
for _i in range(26):
    _ch = chr(ord("A") + _i)
    _KEY_TABLE[_ch] = (0x04 + _i, 0x41 + _i, ord(_ch.lower()))
for _d in range(1, 10):
    _KEY_TABLE[str(_d)] = (0x1E + (_d - 1), 0x30 + _d, ord(str(_d)))
_KEY_TABLE["0"] = (0x27, 0x30, ord("0"))
for _fn in range(1, 13):
    _KEY_TABLE[f"F{_fn}"] = (0x3A + (_fn - 1), 0x70 + (_fn - 1), 0xFFBE + (_fn - 1))

_KEY_TABLE.update({
    "Esc": (0x29, 0x1B, 0xFF1B),
    "Tab": (0x2B, 0x09, 0xFF09),
    "Space": (0x2C, 0x20, 0x0020),
    "Return": (0x28, 0x0D, 0xFF0D),
    "Backspace": (0x2A, 0x08, 0xFF08),
    "Insert": (0x49, 0x2D, 0xFF63),
    "Delete": (0x4C, 0x2E, 0xFFFF),
    "Home": (0x4A, 0x24, 0xFF50),
    "End": (0x4D, 0x23, 0xFF57),
    "PgUp": (0x4B, 0x21, 0xFF55),
    "PgDown": (0x4E, 0x22, 0xFF56),
    "Pause": (0x48, 0x13, 0xFF13),
    "ScrollLock": (0x47, 0x91, 0xFF14),
    "Up": (0x52, 0x26, 0xFF52),
    "Down": (0x51, 0x28, 0xFF54),
    "Left": (0x50, 0x25, 0xFF51),
    "Right": (0x4F, 0x27, 0xFF53),
})

_KEY_ALIASES: Dict[str, str] = {
    "ESCAPE": "Esc",
    "ESC": "Esc",
    "ENTER": "Return",
    "RETURN": "Return",
    "DEL": "Delete",
    "DELETE": "Delete",
    "INS": "Insert",
    "INSERT": "Insert",
    "PAGEUP": "PgUp",
    "PGUP": "PgUp",
    "PAGEDOWN": "PgDown",
    "PGDOWN": "PgDown",
    "SPACE": "Space",
    "BACKSPACE": "Backspace",
    "TAB": "Tab",
    "HOME": "Home",
    "END": "End",
    "PAUSE": "Pause",
    "SCROLLLOCK": "ScrollLock",
    "UP": "Up",
    "DOWN": "Down",
    "LEFT": "Left",
    "RIGHT": "Right",
}

_MOD_ALIASES: Dict[str, str] = {
    "CTRL": "Ctrl",
    "CONTROL": "Ctrl",
    "ALT": "Alt",
    "SHIFT": "Shift",
    "META": "Meta",
    "SUPER": "Meta",
    "WIN": "Meta",
    "WINDOWS": "Meta",
    "CMD": "Meta",
}


@dataclass(frozen=True)
class ParsedHotkey:
    canonical: str
    modifiers_mask: int
    key_token: str
    hid_code: int
    win_vk: int
    win_mods: int
    x11_keysym: int
    x11_mods: int


def parse_hotkey_string(raw: str, *, allow_reserved: bool = False) -> Optional[ParsedHotkey]:
    """
    Analisa uma string de atalho (ex.: `'Ctrl+Alt+F9'`) em `ParsedHotkey`.
    Rejeita strings vazias, teclas sem modificador, teclas desconhecidas e atalhos reservados.
    """
    text = str(raw or "").strip()
    if not text:
        return None

    # Caso multi-sequencia Qt (ex.: "Ctrl+Alt+F9, A"): considera apenas a 1a combinacao
    if "," in text:
        text = text.split(",", 1)[0].strip()

    parts = [p.strip() for p in text.split("+") if p.strip()]
    if len(parts) < 2:
        return None

    mods_found: Set[str] = set()
    key_part: Optional[str] = None
    for part in parts:
        up = part.upper()
        if up in _MOD_ALIASES:
            mods_found.add(_MOD_ALIASES[up])
        else:
            if key_part is not None:
                return None  # Mais de uma tecla principal
            key_part = part

    if not mods_found or not key_part:
        return None

    up_key = key_part.upper()
    canon_key = _KEY_ALIASES.get(up_key, up_key if up_key in _KEY_TABLE else key_part)
    if canon_key not in _KEY_TABLE:
        return None

    ordered_mods = [m for m in ("Ctrl", "Alt", "Shift", "Meta") if m in mods_found]
    canonical = "+".join(ordered_mods + [canon_key])
    if not allow_reserved and canonical in RESERVED_HOTKEYS:
        return None

    mod_mask = 0
    win_mods = 0
    x11_mods = 0
    if "Shift" in mods_found:
        mod_mask |= int(KeyMod.SHIFT)
        win_mods |= WIN_MOD_SHIFT
        x11_mods |= X11_SHIFT_MASK
    if "Ctrl" in mods_found:
        mod_mask |= int(KeyMod.CTRL)
        win_mods |= WIN_MOD_CONTROL
        x11_mods |= X11_CONTROL_MASK
    if "Alt" in mods_found:
        mod_mask |= int(KeyMod.ALT)
        win_mods |= WIN_MOD_ALT
        x11_mods |= X11_MOD1_MASK
    if "Meta" in mods_found:
        mod_mask |= int(KeyMod.META)
        win_mods |= WIN_MOD_WIN
        x11_mods |= X11_MOD4_MASK

    hid_code, win_vk, x11_ks = _KEY_TABLE[canon_key]
    return ParsedHotkey(
        canonical=canonical,
        modifiers_mask=mod_mask,
        key_token=canon_key,
        hid_code=hid_code,
        win_vk=win_vk,
        win_mods=win_mods,
        x11_keysym=x11_ks,
        x11_mods=x11_mods,
    )


def validate_hotkey_candidate(raw: str) -> Tuple[bool, str, str]:
    """
    Valida uma combinacao informada na UI.
    Retorna `(ok, canonical_or_empty, error_message)`.
    String vazia e valida e significa atalho desativado/limpo.
    """
    text = str(raw or "").strip()
    if not text:
        return True, "", ""
    parsed_any = parse_hotkey_string(text, allow_reserved=True)
    if parsed_any is None:
        return False, "", "Use ao menos um modificador (Ctrl/Alt/Shift/Meta) + tecla valida (ex.: Ctrl+Alt+F9)."
    if parsed_any.canonical in RESERVED_HOTKEYS:
        return False, "", f"Atalho '{parsed_any.canonical}' e reservado ao sistema ou ao DA-V."
    return True, parsed_any.canonical, ""


@dataclass
class HotkeyConfig:
    global_hotkeys_enabled: bool = True
    host_toggle_keyboard: str = DEFAULT_HOST_TOGGLE_KEYBOARD
    host_toggle_mouse: str = DEFAULT_HOST_TOGGLE_MOUSE
    viewer_toggle_keyboard: str = DEFAULT_VIEWER_TOGGLE_KEYBOARD
    viewer_toggle_mouse: str = DEFAULT_VIEWER_TOGGLE_MOUSE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "global_hotkeys_enabled": bool(self.global_hotkeys_enabled),
            "host_toggle_keyboard": str(self.host_toggle_keyboard or ""),
            "host_toggle_mouse": str(self.host_toggle_mouse or ""),
            "viewer_toggle_keyboard": str(self.viewer_toggle_keyboard or ""),
            "viewer_toggle_mouse": str(self.viewer_toggle_mouse or ""),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HotkeyConfig":
        def _clean(key: str, default_val: str) -> str:
            if key not in data:
                return default_val
            raw = str(data.get(key) or "").strip()
            if not raw:
                return ""
            ok, canon, _ = validate_hotkey_candidate(raw)
            return canon if ok else default_val

        return cls(
            global_hotkeys_enabled=bool(data.get("global_hotkeys_enabled", True)),
            host_toggle_keyboard=_clean("host_toggle_keyboard", DEFAULT_HOST_TOGGLE_KEYBOARD),
            host_toggle_mouse=_clean("host_toggle_mouse", DEFAULT_HOST_TOGGLE_MOUSE),
            viewer_toggle_keyboard=_clean("viewer_toggle_keyboard", DEFAULT_VIEWER_TOGGLE_KEYBOARD),
            viewer_toggle_mouse=_clean("viewer_toggle_mouse", DEFAULT_VIEWER_TOGGLE_MOUSE),
        )

    def protected_host_hid_combos(self) -> Set[Tuple[int, int]]:
        """
        Retorna combinacoes `(modifiers_mask, hid_code)` que NUNCA podem ser injetadas por
        clientes remotos no Host (Panic Switch + hotkeys globais configuradas do Host).
        """
        combos: Set[Tuple[int, int]] = {
            (int(KeyMod.CTRL | KeyMod.ALT | KeyMod.SHIFT), 0x29),
        }
        for raw in (self.host_toggle_keyboard, self.host_toggle_mouse):
            parsed = parse_hotkey_string(raw)
            if parsed is not None:
                combos.add((parsed.modifiers_mask, parsed.hid_code))
        return combos


class HotkeyConfigStore:
    """Armazena e carrega `hotkeys.json` de forma atomica no perfil do usuario local."""

    def __init__(self, base_dir: Optional[Path] = None):
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        elif sys.platform == "win32":
            self.base_dir = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "DA-V"
        else:
            self.base_dir = Path.home() / ".local" / "share" / "dav"
        self.config_path = self.base_dir / "hotkeys.json"

    def load(self) -> HotkeyConfig:
        if not self.config_path.is_file():
            return HotkeyConfig()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return HotkeyConfig.from_dict(raw)
        except Exception:
            pass
        return HotkeyConfig()

    def save(self, cfg: HotkeyConfig) -> HotkeyConfig:
        # Impede colisoes internas entre atalhos do mesmo papel
        host_set = [s for s in (cfg.host_toggle_keyboard, cfg.host_toggle_mouse) if s]
        if len(host_set) == 2 and host_set[0] == host_set[1]:
            raise ValueError("Os atalhos de Teclado e Mouse do Host nao podem ser identicos.")
        viewer_set = [s for s in (cfg.viewer_toggle_keyboard, cfg.viewer_toggle_mouse) if s]
        if len(viewer_set) == 2 and viewer_set[0] == viewer_set[1]:
            raise ValueError("Os atalhos de Teclado e Mouse do Espectador nao podem ser identicos.")

        for field_name, val in (
            ("host_toggle_keyboard", cfg.host_toggle_keyboard),
            ("host_toggle_mouse", cfg.host_toggle_mouse),
            ("viewer_toggle_keyboard", cfg.viewer_toggle_keyboard),
            ("viewer_toggle_mouse", cfg.viewer_toggle_mouse),
        ):
            ok, canon, err = validate_hotkey_candidate(val)
            if not ok:
                raise ValueError(f"Atalho invalido em {field_name}: {err}")
            setattr(cfg, field_name, canon)

        self.base_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp_p = tempfile.mkstemp(prefix=".dav_hk_", dir=str(self.base_dir))
        try:
            if sys.platform != "win32":
                try:
                    os.chmod(tmp_p, 0o600)
                except OSError:
                    pass
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
            os.replace(tmp_p, self.config_path)
            if sys.platform != "win32":
                try:
                    os.chmod(self.config_path, 0o600)
                except OSError:
                    pass
        finally:
            if os.path.exists(tmp_p):
                try:
                    os.unlink(tmp_p)
                except OSError:
                    pass
        return cfg

    def reset_defaults(self) -> HotkeyConfig:
        return self.save(HotkeyConfig())
