# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Contrato Base de Injecao de Input, StuckKeyWatchdog e Injetor Sintetico — DA-V v5.0
Autor: Dante Ferraz (MonoTech)

Garante que nenhuma tecla modificadora (Ctrl/Alt/Shift/Win) nem botao de mouse permaneca
preso no sistema operacional hospedeiro caso a rede sofra perda abrupta, desconexao ou
revogacao de emergencia.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import collections
from dataclasses import dataclass
import threading
import time
from typing import Deque, Dict, Iterable, List, Optional, Set, Tuple

from src.dav.modules.remote_desktop.protocol import EvType, InputEventPacket, KeyMod, MouseBtn

# Codigos USB HID de modificadores (Left/Right Ctrl, Shift, Alt, Super)
MODIFIER_HID_CODES = frozenset({0xE0, 0xE1, 0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7})
_HID_TO_MOD_BIT: Dict[int, int] = {
    0xE0: int(KeyMod.CTRL),
    0xE4: int(KeyMod.CTRL),
    0xE1: int(KeyMod.SHIFT),
    0xE5: int(KeyMod.SHIFT),
    0xE2: int(KeyMod.ALT),
    0xE6: int(KeyMod.ALT),
    0xE3: int(KeyMod.META),
    0xE7: int(KeyMod.META),
}


@dataclass
class MonitorBounds:
    left: int = 0
    top: int = 0
    width: int = 1920
    height: int = 1080


class ActiveInputLease:
    """
    Arbitragem de foco de entrada KBM (Teclado + Mouse) entre multiplos peers autorizados:
    - Apenas um `peer_id` por vez detem o lease de injecao durante `lease_sec` (padrao 0.80 s);
    - Evita disputa simultanea de cursor e entrelacamento de teclas modificadoras (Modifier Splice);
    - Cede automaticamente apos `lease_sec` de inatividade ou desconexao/revogacao do condutor;
    - Gamepads virtuais nao passam por este lease e permanecem 100% simultaneos.
    """

    def __init__(self, lease_sec: float = 0.80):
        self.lease_sec = max(0.10, float(lease_sec))
        self._lock = threading.Lock()
        self._owner: Optional[str] = None
        self._last_activity: float = 0.0

    def acquire_or_check(
        self,
        peer_id: str,
        now_mono: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Verifica se `peer_id` pode injetar KBM agora.
        Retorna `(allowed, previous_owner_to_drain_or_None)`.
        """
        pid = str(peer_id or "peer:primary")
        now = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            if self._owner is None:
                self._owner = pid
                self._last_activity = now
                return True, None
            if self._owner == pid:
                self._last_activity = now
                return True, None
            if (now - self._last_activity) >= self.lease_sec:
                prev = self._owner
                self._owner = pid
                self._last_activity = now
                return True, prev
            return False, None

    def release_owner(self, peer_id: str) -> bool:
        pid = str(peer_id or "")
        with self._lock:
            if self._owner == pid:
                self._owner = None
                self._last_activity = 0.0
                return True
            return False

    def clear(self) -> None:
        with self._lock:
            self._owner = None
            self._last_activity = 0.0

    def current_owner(self, now_mono: Optional[float] = None) -> Optional[str]:
        now = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            if self._owner is not None and (now - self._last_activity) < self.lease_sec:
                return self._owner
            return None


class StuckKeyWatchdog:
    """
    Rastreador por peer (`peer_id`) de teclas e botoes pressionados com soltura automatica
    por timeout individual e drenagem cirurgica por dispositivo (teclado vs. mouse).
    """

    def __init__(self, timeout_sec: float = 0.45):
        self.timeout_sec = max(0.10, float(timeout_sec))
        self._lock = threading.Lock()
        self._peer_keys: Dict[str, Set[int]] = {}
        self._peer_buttons: Dict[str, int] = {}
        self._peer_last_activity: Dict[str, float] = {}

    @property
    def pressed_keys(self) -> Set[int]:
        with self._lock:
            out: Set[int] = set()
            for ks in self._peer_keys.values():
                out.update(ks)
            return out

    @property
    def pressed_buttons(self) -> int:
        with self._lock:
            mask = 0
            for bm in self._peer_buttons.values():
                mask |= int(bm)
            return mask

    def peer_pressed_modifier_mask(self, peer_id: str = "peer:primary") -> int:
        """Retorna a mascara `KeyMod` efetivamente pressionada por `peer_id` no momento."""
        with self._lock:
            ks = self._peer_keys.get(str(peer_id or "peer:primary"))
            if not ks:
                return 0
            mask = 0
            for hid in ks:
                bit = _HID_TO_MOD_BIT.get(hid)
                if bit:
                    mask |= bit
            return mask

    def record_event(
        self,
        pkt: InputEventPacket,
        now_mono: Optional[float] = None,
        peer_id: str = "peer:primary",
    ) -> None:
        now = now_mono if now_mono is not None else time.monotonic()
        pid = str(peer_id or "peer:primary")
        with self._lock:
            self._peer_last_activity[pid] = now
            ks = self._peer_keys.setdefault(pid, set())
            bm = self._peer_buttons.get(pid, 0)
            if pkt.ev_type == EvType.KEY_DOWN and pkt.key_or_wheel > 0:
                ks.add(int(pkt.key_or_wheel))
            elif pkt.ev_type == EvType.KEY_UP and pkt.key_or_wheel > 0:
                ks.discard(int(pkt.key_or_wheel))
            elif pkt.ev_type == EvType.BTN_DOWN:
                self._peer_buttons[pid] = bm | int(pkt.buttons_mask)
            elif pkt.ev_type == EvType.BTN_UP:
                self._peer_buttons[pid] = bm & ~int(pkt.buttons_mask)
            elif pkt.ev_type == EvType.HEARTBEAT:
                if pkt.buttons_mask == 0 and bm != 0:
                    self._peer_buttons[pid] = 0
            elif pkt.ev_type == EvType.RELEASE_ALL:
                ks.clear()
                self._peer_buttons[pid] = 0

    def _other_peers_state_unlocked(self, exclude_pid: str) -> Tuple[Set[int], int]:
        other_keys: Set[int] = set()
        other_btns = 0
        for p, ks in self._peer_keys.items():
            if p != exclude_pid:
                other_keys.update(ks)
        for p, bm in self._peer_buttons.items():
            if p != exclude_pid:
                other_btns |= int(bm)
        return other_keys, other_btns

    def drain_release_keyboard(self, peer_id: Optional[str] = None) -> List[InputEventPacket]:
        """Libera apenas teclas presas (de todos os peers ou exclusivamente de `peer_id`)."""
        with self._lock:
            if peer_id is None:
                keys_set: Set[int] = set()
                for ks in self._peer_keys.values():
                    keys_set.update(ks)
                    ks.clear()
                keys = sorted(keys_set)
            else:
                pid = str(peer_id)
                ks = self._peer_keys.pop(pid, set())
                other_keys, _ = self._other_peers_state_unlocked(pid)
                keys = sorted(ks - other_keys)
        return self._build_release_packets(keys, 0)

    def drain_release_mouse(self, peer_id: Optional[str] = None) -> List[InputEventPacket]:
        """Libera apenas botoes de mouse presos (de todos os peers ou exclusivamente de `peer_id`)."""
        with self._lock:
            if peer_id is None:
                btns = 0
                for p, bm in list(self._peer_buttons.items()):
                    btns |= int(bm)
                    self._peer_buttons[p] = 0
            else:
                pid = str(peer_id)
                bm = self._peer_buttons.pop(pid, 0)
                _, other_btns = self._other_peers_state_unlocked(pid)
                btns = int(bm) & ~int(other_btns)
        return self._build_release_packets([], btns)

    def drain_release_modifiers(self, peer_id: Optional[str] = None) -> List[InputEventPacket]:
        """Libera apenas teclas modificadoras (Ctrl/Shift/Alt/Super) na troca de condutor."""
        with self._lock:
            if peer_id is None:
                rel_mods: Set[int] = set()
                for ks in self._peer_keys.values():
                    held = ks & MODIFIER_HID_CODES
                    rel_mods.update(held)
                    ks.difference_update(held)
                keys = sorted(rel_mods)
            else:
                pid = str(peer_id)
                ks = self._peer_keys.get(pid)
                if not ks:
                    return []
                held = ks & MODIFIER_HID_CODES
                ks.difference_update(held)
                other_keys, _ = self._other_peers_state_unlocked(pid)
                keys = sorted(held - other_keys)
        return self._build_release_packets(keys, 0)

    def drain_release_peer(self, peer_id: str) -> List[InputEventPacket]:
        """Libera todas as teclas e botoes exclusivos de `peer_id` ao desconectar."""
        pid = str(peer_id)
        with self._lock:
            ks = self._peer_keys.pop(pid, set())
            bm = self._peer_buttons.pop(pid, 0)
            self._peer_last_activity.pop(pid, None)
            other_keys, other_btns = self._other_peers_state_unlocked(pid)
            keys = sorted(ks - other_keys)
            btns = int(bm) & ~int(other_btns)
        return self._build_release_packets(keys, btns)

    def drain_release_all(self) -> List[InputEventPacket]:
        """Gera eventos explicitos de soltura para todas as teclas e botoes atualmente retidos."""
        with self._lock:
            keys_set: Set[int] = set()
            btns = 0
            for ks in self._peer_keys.values():
                keys_set.update(ks)
            for bm in self._peer_buttons.values():
                btns |= int(bm)
            self._peer_keys.clear()
            self._peer_buttons.clear()
            self._peer_last_activity.clear()
        return self._build_release_packets(sorted(keys_set), btns)

    def check_timeout(self, now_mono: Optional[float] = None) -> List[InputEventPacket]:
        """Avalia timeout de 450 ms individualmente por peer (evita que Peer B mascare Peer A)."""
        now = now_mono if now_mono is not None else time.monotonic()
        keys_to_release: Set[int] = set()
        btns_to_release = 0
        with self._lock:
            expired_pids: List[str] = []
            for pid, last_ts in list(self._peer_last_activity.items()):
                has_k = bool(self._peer_keys.get(pid))
                has_b = bool(self._peer_buttons.get(pid, 0))
                if (has_k or has_b) and (now - last_ts) >= self.timeout_sec:
                    expired_pids.append(pid)
            for pid in expired_pids:
                ks = self._peer_keys.pop(pid, set())
                bm = self._peer_buttons.pop(pid, 0)
                other_keys, other_btns = self._other_peers_state_unlocked(pid)
                keys_to_release.update(ks - other_keys)
                btns_to_release |= int(bm) & ~int(other_btns)
        if not keys_to_release and btns_to_release == 0:
            return []
        return self._build_release_packets(sorted(keys_to_release), btns_to_release)

    @staticmethod
    def _build_release_packets(keys: List[int], btns_mask: int) -> List[InputEventPacket]:
        out: List[InputEventPacket] = []
        for bit in (MouseBtn.LEFT, MouseBtn.RIGHT, MouseBtn.MIDDLE, MouseBtn.BACK, MouseBtn.FORWARD):
            if btns_mask & int(bit):
                out.append(InputEventPacket(ev_type=EvType.BTN_UP, buttons_mask=int(bit)))
        for hid_key in keys:
            out.append(InputEventPacket(ev_type=EvType.KEY_UP, key_or_wheel=int(hid_key)))
        return out


class BaseInputInjector(ABC):
    """Interface comum para injetores nativos de eventos de mouse e teclado."""

    def __init__(self, bounds: Optional[MonitorBounds] = None):
        self.bounds = bounds or MonitorBounds()
        self.watchdog = StuckKeyWatchdog()
        self._protected_host_combos: Set[Tuple[int, int]] = {
            (int(KeyMod.CTRL | KeyMod.ALT | KeyMod.SHIFT), 0x29),
        }

    def set_protected_host_combos(self, combos: Iterable[Tuple[int, int]]) -> None:
        """Configura combinacoes `(modifiers_mask, hid_code)` bloqueadas contra auto-acionamento remoto."""
        cleaned = {(int(KeyMod.CTRL | KeyMod.ALT | KeyMod.SHIFT), 0x29)}
        for mods, hid in combos:
            if int(hid) > 0:
                cleaned.add((int(mods) & 0x0F, int(hid)))
        self._protected_host_combos = cleaned

    @property
    @abstractmethod
    def backend_name(self) -> str:
        ...

    @property
    def is_elevated(self) -> bool:
        return False

    def update_monitor_bounds(self, left: int, top: int, width: int, height: int) -> None:
        self.bounds = MonitorBounds(
            left=int(left),
            top=int(top),
            width=max(1, int(width)),
            height=max(1, int(height)),
        )

    def inject(self, pkt: InputEventPacket, peer_id: str = "peer:primary") -> bool:
        if pkt.ev_type == EvType.RELEASE_ALL:
            if peer_id == "peer:primary" and len(self.watchdog._peer_keys) <= 1 and len(self.watchdog._peer_buttons) <= 1:
                self.release_all()
            else:
                self.release_peer(peer_id)
            return True
        if pkt.ev_type == EvType.RELEASE_KEYBOARD:
            self.release_keyboard(peer_id=peer_id)
            return True
        if pkt.ev_type == EvType.RELEASE_MOUSE:
            self.release_mouse(peer_id=peer_id)
            return True
        if pkt.ev_type == EvType.HEARTBEAT:
            if pkt.buttons_mask == 0 and self.watchdog.pressed_buttons != 0:
                for rel in self.watchdog.drain_release_mouse(peer_id=peer_id):
                    self._inject_native(rel)
            self.watchdog.record_event(pkt, peer_id=peer_id)
            return True

        # HotkeyInputGuard: impede que cliente remoto dispare hotkeys globais do Host via SendInput/uinput
        # Verifica tanto `pkt.modifiers_mask` quanto modificadores realmente segurados pelo peer!
        if pkt.ev_type == EvType.KEY_DOWN and pkt.key_or_wheel > 0:
            eff_mods = (int(pkt.modifiers_mask) | self.watchdog.peer_pressed_modifier_mask(peer_id)) & 0x0F
            hid_k = int(pkt.key_or_wheel)
            if (eff_mods, hid_k) in self._protected_host_combos or (
                (int(pkt.modifiers_mask) & 0x0F, hid_k) in self._protected_host_combos
            ):
                return False

        self.watchdog.record_event(pkt, peer_id=peer_id)
        return self._inject_native(pkt)

    def tick_watchdog(self, now_mono: Optional[float] = None) -> int:
        releases = self.watchdog.check_timeout(now_mono=now_mono)
        for rel in releases:
            self._inject_native(rel)
        return len(releases)

    def release_keyboard(self, peer_id: Optional[str] = None) -> int:
        releases = self.watchdog.drain_release_keyboard(peer_id=peer_id)
        for rel in releases:
            self._inject_native(rel)
        return len(releases)

    def release_mouse(self, peer_id: Optional[str] = None) -> int:
        releases = self.watchdog.drain_release_mouse(peer_id=peer_id)
        for rel in releases:
            self._inject_native(rel)
        return len(releases)

    def release_modifiers(self, peer_id: Optional[str] = None) -> int:
        releases = self.watchdog.drain_release_modifiers(peer_id=peer_id)
        for rel in releases:
            self._inject_native(rel)
        return len(releases)

    def release_peer(self, peer_id: str) -> int:
        releases = self.watchdog.drain_release_peer(peer_id=peer_id)
        for rel in releases:
            self._inject_native(rel)
        return len(releases)

    def release_all(self) -> int:
        releases = self.watchdog.drain_release_all()
        for rel in releases:
            self._inject_native(rel)
        return len(releases)

    @abstractmethod
    def _inject_native(self, pkt: InputEventPacket) -> bool:
        ...

    def close(self) -> None:
        try:
            self.release_all()
        except Exception:
            pass


class NullSyntheticInjector(BaseInputInjector):
    """Injetor sintetico deterministico em memoria para CI headless e benchmarks."""

    def __init__(self, bounds: Optional[MonitorBounds] = None, elevated: bool = False):
        super().__init__(bounds=bounds)
        self._elevated = bool(elevated)
        self.events: Deque[Tuple[float, InputEventPacket]] = collections.deque(maxlen=2048)

    @property
    def backend_name(self) -> str:
        return "synthetic_memory"

    @property
    def is_elevated(self) -> bool:
        return self._elevated

    def _inject_native(self, pkt: InputEventPacket) -> bool:
        self.events.append((time.perf_counter(), pkt))
        return True
