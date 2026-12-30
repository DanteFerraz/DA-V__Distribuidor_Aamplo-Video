# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Portao de Seguranca Zero-Trust e Limitador de Taxa para Area de Trabalho Remota — DA-V v5.0
Autor: Dante Ferraz (MonoTech)

Invariante de Seguranca:
- Toda sessao inicia estritamente em modo Somente Visualizacao (`allow_input=False`,
  `allow_clipboard=False`, `allow_files=False`, `allow_shell=False`).
- Eventos criticos duplicados (envio redundante 2x de cliques/teclas contra perda UDP) sao
  deduplicados de forma idempotente por `(ev_type, key_or_wheel, buttons_mask, client_ts_us)`.
- `panic_revoke_all()` bloqueia instantaneamente todos os canais interativos.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

from src.dav.modules.remote_desktop.protocol import EvType, InputEventPacket, KeyMod, WsMsgType

KEYBOARD_EV_TYPES = frozenset({EvType.KEY_DOWN, EvType.KEY_UP, EvType.KEY_UNICODE})
MOUSE_EV_TYPES = frozenset({EvType.MOVE_ABS, EvType.MOVE_REL, EvType.BTN_DOWN, EvType.BTN_UP, EvType.WHEEL})

# Combinacoes de atalho do Host protegidas por padrao (Panic Switch: Ctrl+Alt+Shift+Esc)
DEFAULT_PROTECTED_HOST_COMBOS: Set[Tuple[int, int]] = {
    (int(KeyMod.CTRL | KeyMod.ALT | KeyMod.SHIFT), 0x29),
}


def is_remote_shell_policy_enabled() -> bool:
    """
    Politica Anti-RAT (CRIT-05): Terminal remoto oculto desativado por padrao na distribuicao.
    Pode ser habilitado apenas via variavel de ambiente explicita `DAV_ENABLE_REMOTE_SHELL=1`.
    """
    return os.environ.get("DAV_ENABLE_REMOTE_SHELL", "").strip() == "1"


class SecurityAuditLog:
    """Trilha local imutavel de eventos de seguranca do Host (JSONL, sem PINs ou segredos)."""

    _lock = threading.Lock()

    @classmethod
    def default_log_path(cls) -> Path:
        if sys.platform == "win32":
            base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "DA-V"
        else:
            base = Path.home() / ".local" / "share" / "dav"
        return base / "security_audit.log"

    @classmethod
    def record(
        cls,
        event: str,
        details: Optional[Dict[str, Any]] = None,
        log_path: Optional[Path] = None,
    ) -> None:
        try:
            target = log_path or cls.default_log_path()
            target.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "event": str(event),
                "details": details or {},
            }
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with cls._lock:
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(line)
                if sys.platform != "win32":
                    try:
                        os.chmod(target, 0o600)
                    except OSError:
                        pass
        except Exception:
            pass

    @classmethod
    def read_recent(
        cls,
        limit: int = 200,
        log_path: Optional[Path] = None,
    ) -> List[Dict[str, Any]]:
        """Le as entradas mais recentes do log de auditoria JSONL sem expor excecoes de I/O."""
        target = log_path or cls.default_log_path()
        max_items = max(1, min(1000, int(limit)))
        if not target.is_file():
            return []
        items: collections.deque = collections.deque(maxlen=max_items)
        try:
            with cls._lock:
                with open(target, "r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict):
                                items.append(obj)
                        except Exception:
                            continue
        except Exception:
            return []
        return list(items)


@dataclass
class WorkspacePermissions:
    allow_input: bool = False
    allow_keyboard: Optional[bool] = None
    allow_mouse: Optional[bool] = None
    allow_gamepad: bool = False
    allow_clipboard: bool = False
    allow_files: bool = False
    allow_shell: bool = False
    admin_elevated: bool = False

    def __post_init__(self) -> None:
        if self.allow_keyboard is None and self.allow_mouse is None:
            k_val = bool(self.allow_input)
            m_val = bool(self.allow_input)
        else:
            k_val = bool(self.allow_keyboard) if self.allow_keyboard is not None else False
            m_val = bool(self.allow_mouse) if self.allow_mouse is not None else False
        self.allow_keyboard = k_val
        self.allow_mouse = m_val
        self.allow_input = bool(k_val or m_val)
        self.allow_gamepad = bool(self.allow_gamepad)
        self.allow_clipboard = bool(self.allow_clipboard)
        self.allow_files = bool(self.allow_files)
        self.allow_shell = bool(self.allow_shell)
        self.admin_elevated = bool(self.admin_elevated)

    @property
    def is_interactive(self) -> bool:
        return bool(
            self.allow_input
            or self.allow_keyboard
            or self.allow_mouse
            or self.allow_gamepad
            or self.allow_clipboard
            or self.allow_files
            or self.allow_shell
        )

    def to_dict(self) -> Dict[str, bool]:
        k_val = bool(self.allow_keyboard)
        m_val = bool(self.allow_mouse)
        return {
            "allow_input": bool(k_val or m_val),
            "allow_keyboard": k_val,
            "allow_mouse": m_val,
            "allow_gamepad": bool(self.allow_gamepad),
            "allow_clipboard": bool(self.allow_clipboard),
            "allow_files": bool(self.allow_files),
            "allow_shell": bool(self.allow_shell),
            "admin_elevated": bool(self.admin_elevated),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WorkspacePermissions":
        has_k = "allow_keyboard" in data and data.get("allow_keyboard") is not None
        has_m = "allow_mouse" in data and data.get("allow_mouse") is not None
        if has_k or has_m:
            k_val: Optional[bool] = bool(data.get("allow_keyboard", False))
            m_val: Optional[bool] = bool(data.get("allow_mouse", False))
            in_val = bool(k_val or m_val)
        else:
            in_val = bool(data.get("allow_input", False))
            k_val = in_val
            m_val = in_val
        return cls(
            allow_input=in_val,
            allow_keyboard=k_val,
            allow_mouse=m_val,
            allow_gamepad=bool(data.get("allow_gamepad", False)),
            allow_clipboard=bool(data.get("allow_clipboard", False)),
            allow_files=bool(data.get("allow_files", False)),
            allow_shell=bool(data.get("allow_shell", False)),
            admin_elevated=bool(data.get("admin_elevated", False)),
        )


def default_session_permissions(*, legacy_peer: bool = False) -> WorkspacePermissions:
    """
    Politica padrao DA-V v5.4+: somente teclado e mouse ativos inicialmente para clientes >= 5.4.
    Clientes legados (`legacy_peer=True`, v5.3.x) permanecem fail-closed (somente visualizacao).
    Arquivos, clipboard, gamepads, shell remoto e elevacao Admin iniciam sempre desativados.
    """
    allow_kbm = not bool(legacy_peer)
    return WorkspacePermissions(
        allow_input=allow_kbm,
        allow_keyboard=allow_kbm,
        allow_mouse=allow_kbm,
        allow_gamepad=False,
        allow_clipboard=False,
        allow_files=False,
        allow_shell=False,
        admin_elevated=False,
    )


class SecurityGate:
    """
    Validador O(1) de permissoes por peer, deduplicador de transicoes 2x,
    pausa por prioridade fisica do Host e limitador Token-Bucket.
    """

    def __init__(
        self,
        initial_perms: Optional[WorkspacePermissions] = None,
        max_events_per_sec: float = 2400.0,
        burst_capacity: float = 240.0,
        on_revoke: Optional[Callable[[], None]] = None,
        allow_shell_policy: Optional[bool] = None,
    ):
        self._lock = threading.Lock()
        self._allow_shell_policy = (
            is_remote_shell_policy_enabled()
            if allow_shell_policy is None
            else bool(allow_shell_policy)
        )
        perms = initial_perms or WorkspacePermissions()
        if not self._allow_shell_policy or perms.admin_elevated:
            perms.allow_shell = False
        self._perms = perms
        self._rate = max(50.0, float(max_events_per_sec))
        self._capacity = max(20.0, float(burst_capacity))
        self._tokens = self._capacity
        self._last_refill = time.monotonic()
        self._host_override_until: float = 0.0
        self._recent_transitions: Deque[Tuple[int, int, int, int]] = collections.deque(maxlen=128)
        self._recent_set = set()
        self._on_revoke = on_revoke
        self._protected_host_combos: Set[Tuple[int, int]] = set(DEFAULT_PROTECTED_HOST_COMBOS)
        self.blocked_packets: int = 0
        self.accepted_packets: int = 0
        self.revoke_count: int = 0

    def set_protected_host_combos(self, combos: Iterable[Tuple[int, int]]) -> None:
        """Registra combinacoes `(modifiers_mask, hid_code)` do Host bloqueadas para injecao remota."""
        cleaned = set(DEFAULT_PROTECTED_HOST_COMBOS)
        for mods, hid in combos:
            if int(hid) > 0:
                cleaned.add((int(mods) & 0x0F, int(hid)))
        with self._lock:
            self._protected_host_combos = cleaned

    def is_protected_host_combo(self, modifiers_mask: int, hid_code: int) -> bool:
        with self._lock:
            return ((int(modifiers_mask) & 0x0F), int(hid_code)) in self._protected_host_combos

    @property
    def shell_policy_enabled(self) -> bool:
        return self._allow_shell_policy

    @property
    def permissions(self) -> WorkspacePermissions:
        with self._lock:
            return WorkspacePermissions(**self._perms.to_dict())

    @property
    def is_host_override_active(self) -> bool:
        return time.monotonic() < self._host_override_until

    def notify_local_host_activity(self, pause_sec: float = 2.0, now_mono: Optional[float] = None) -> None:
        """Pausa injeção remota de mouse/teclado ao detectar ação física local do Host."""
        now = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            self._host_override_until = max(self._host_override_until, now + max(0.2, float(pause_sec)))

    def update_permissions(self, **kwargs: Any) -> WorkspacePermissions:
        with self._lock:
            has_k = "allow_keyboard" in kwargs and kwargs["allow_keyboard"] is not None
            has_m = "allow_mouse" in kwargs and kwargs["allow_mouse"] is not None
            has_in = "allow_input" in kwargs and kwargs["allow_input"] is not None

            if has_k:
                self._perms.allow_keyboard = bool(kwargs["allow_keyboard"])
            if has_m:
                self._perms.allow_mouse = bool(kwargs["allow_mouse"])
            if has_in and not (has_k or has_m):
                v = bool(kwargs["allow_input"])
                self._perms.allow_keyboard = v
                self._perms.allow_mouse = v
            self._perms.allow_input = bool(self._perms.allow_keyboard or self._perms.allow_mouse)

            for key in (
                "allow_gamepad",
                "allow_clipboard",
                "allow_files",
                "allow_shell",
                "admin_elevated",
            ):
                if key in kwargs and kwargs[key] is not None:
                    setattr(self._perms, key, bool(kwargs[key]))
            # Invariante Anti-RAT: shell remoto bloqueado por politica padrao ou sob privilegio Admin
            if not self._allow_shell_policy or self._perms.admin_elevated:
                self._perms.allow_shell = False
            return WorkspacePermissions(**self._perms.to_dict())

    def panic_revoke_all(self) -> WorkspacePermissions:
        """Revoga imediatamente todas as permissoes interativas e desativa privilegio elevado."""
        with self._lock:
            self._perms.allow_input = False
            self._perms.allow_keyboard = False
            self._perms.allow_mouse = False
            self._perms.allow_gamepad = False
            self._perms.allow_clipboard = False
            self._perms.allow_files = False
            self._perms.allow_shell = False
            self._perms.admin_elevated = False
            self.revoke_count += 1
            snap = WorkspacePermissions(**self._perms.to_dict())
        SecurityAuditLog.record("panic_revoke_all", {"revoke_count": self.revoke_count})
        if self._on_revoke is not None:
            try:
                self._on_revoke()
            except Exception:
                pass
        return snap

    def allow_input_packet(self, pkt: InputEventPacket) -> bool:
        with self._lock:
            ev = pkt.ev_type
            if ev == EvType.GAMEPAD_STATE:
                if not self._perms.allow_gamepad:
                    self.blocked_packets += 1
                    return False
            elif ev in (EvType.RELEASE_ALL, EvType.RELEASE_KEYBOARD, EvType.RELEASE_MOUSE):
                # Sempre permitido para higienizacao de teclas/botoes apos desativacao seletiva
                pass
            elif ev in KEYBOARD_EV_TYPES:
                if not self._perms.allow_keyboard:
                    self.blocked_packets += 1
                    return False
                if time.monotonic() < self._host_override_until:
                    self.blocked_packets += 1
                    return False
                if ev == EvType.KEY_DOWN and (
                    (int(pkt.modifiers_mask) & 0x0F, int(pkt.key_or_wheel)) in self._protected_host_combos
                ):
                    self.blocked_packets += 1
                    return False
            elif ev in MOUSE_EV_TYPES:
                if not self._perms.allow_mouse:
                    self.blocked_packets += 1
                    return False
                if time.monotonic() < self._host_override_until:
                    self.blocked_packets += 1
                    return False
            elif ev == EvType.HEARTBEAT:
                if not (self._perms.allow_keyboard or self._perms.allow_mouse):
                    self.blocked_packets += 1
                    return False
            else:
                if not self._perms.allow_input:
                    self.blocked_packets += 1
                    return False
                if time.monotonic() < self._host_override_until:
                    self.blocked_packets += 1
                    return False

            # Deduplicacao de pacotes criticos enviados 2x pelo cliente contra perda UDP
            if pkt.is_critical_transition and pkt.client_ts_us > 0:
                sig = (int(pkt.ev_type), int(pkt.key_or_wheel), int(pkt.buttons_mask), int(pkt.client_ts_us))
                if sig in self._recent_set:
                    return False
                if len(self._recent_transitions) == self._recent_transitions.maxlen:
                    old = self._recent_transitions.popleft()
                    self._recent_set.discard(old)
                self._recent_transitions.append(sig)
                self._recent_set.add(sig)

            now = time.monotonic()
            dt = max(0.0, now - self._last_refill)
            self._last_refill = now
            self._tokens = min(self._capacity, self._tokens + dt * self._rate)
            if self._tokens < 1.0:
                self.blocked_packets += 1
                return False
            self._tokens -= 1.0
            self.accepted_packets += 1
            return True

    def allow_workspace_msg(self, msg_type: int) -> bool:
        with self._lock:
            if msg_type in (
                WsMsgType.ACK,
                WsMsgType.PERM_UPDATE,
                WsMsgType.INPUT_ECHO,
                WsMsgType.CLIENT_INPUT_PROFILE,
                WsMsgType.GAMEPAD_ROSTER,
                WsMsgType.GAMEPAD_RUMBLE_ACK,
                WsMsgType.PLI_REQ,
                WsMsgType.PEER_BYE,
            ):
                return True
            if msg_type == WsMsgType.GAMEPAD_RUMBLE:
                ok = self._perms.allow_gamepad
            elif msg_type == WsMsgType.CLIPBOARD_TEXT:
                ok = self._perms.allow_clipboard
            elif msg_type in (WsMsgType.FILE_META, WsMsgType.FILE_CHUNK, WsMsgType.FILE_DONE):
                ok = self._perms.allow_files
            elif msg_type in (WsMsgType.SHELL_STDIN, WsMsgType.SHELL_STDOUT, WsMsgType.SHELL_RESIZE):
                ok = bool(self._allow_shell_policy and self._perms.allow_shell and not self._perms.admin_elevated)
            else:
                ok = False
            if not ok:
                self.blocked_packets += 1
            return ok
