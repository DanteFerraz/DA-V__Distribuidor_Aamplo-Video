# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Blind Encrypted UDP Relay (DAV_RLY3 anti-replay + legado DAV_RLY2 para 5.3.x) — DA-V v5.4
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import hashlib
import hmac
import struct
import threading
from typing import Optional

MAGIC_RLY1 = b"DAV_RLY1"  # Envelope legado 17B (v5.2)
MAGIC_RLY2 = b"DAV_RLY2"  # Envelope autenticado 25B (v5.3: tag estatica 8B)
MAGIC_RLY3 = b"DAV_RLY3"  # Envelope autenticado anti-replay 29B (v5.4+: seq uint32 + HMAC[:8])

RLY3_HEADER_SIZE = 29


def normalize_pin(pin: str) -> str:
    """Remove hifens e espacos do PIN / Host ID para comparacao canonica."""
    return str(pin or "").replace("-", "").replace(" ", "").strip()


def relay_token_tag(relay_token: str) -> bytes:
    """Deriva tag curta de 8 bytes (64 bits) do `relay_token` criptografico da sessao (DAV_RLY2)."""
    return hashlib.sha256(b"DAV-RLY2-TOK|" + str(relay_token).encode("ascii", errors="ignore")).digest()[:8]


def compute_relay_v3_mac(relay_token: str, clean_pin: str, role: bytes, seq: int) -> bytes:
    """Calcula MAC truncado de 8 bytes vinculando token + pin + role + contador monotonico uint32."""
    key = str(relay_token).encode("ascii", errors="ignore")
    msg = (
        b"DAV-RLY3|"
        + normalize_pin(clean_pin).encode("ascii", errors="ignore")[:8].ljust(8, b"\x00")
        + (role[:1] if role else b"S")
        + struct.pack("!I", int(seq) & 0xFFFFFFFF)
    )
    return hmac.new(key, msg, hashlib.sha256).digest()[:8]


def wrap_relay_packet_v3(
    pin: str,
    role: bytes,
    payload: bytes,
    relay_token: str,
    seq: int,
) -> bytes:
    """
    Encapsula datagrama cifrado no envelope anti-replay compacto `DAV_RLY3` (29 bytes):
      00..07: 'DAV_RLY3' (8B)
      08..15: PIN / Host ID normalizado (8B)
      16    : 'S' ou 'R' (1B)
      17..20: relay_seq uint32 big-endian (4B)
      21..28: HMAC-SHA256(relay_token, clean_pin || role || seq)[:8] (8B)
      29..  : payload cifrado ponta a ponta
    """
    clean_pin = normalize_pin(pin)
    pin_tag_b = clean_pin.encode("ascii", errors="ignore")[:8].ljust(8, b"\x00")
    role_b = role[:1] if role else b"S"
    seq_u32 = int(seq) & 0xFFFFFFFF
    mac8 = compute_relay_v3_mac(relay_token, clean_pin, role_b, seq_u32)
    return MAGIC_RLY3 + pin_tag_b + role_b + struct.pack("!I", seq_u32) + mac8 + payload


def wrap_relay_packet(
    pin: str,
    role: bytes,
    payload: bytes,
    relay_token: Optional[str] = None,
    seq: Optional[int] = None,
    proto_level: int = 2,
) -> bytes:
    """
    Encapsula datagrama para o Blind Relay:
    - `proto_level >= 3` + `relay_token` + `seq` -> `DAV_RLY3` (29B anti-replay, padrao v5.4+).
    - `relay_token` sem `proto_level >= 3` -> `DAV_RLY2` (25B, compatibilidade v5.3.x).
    - Sem `relay_token` -> `DAV_RLY1` (17B legado).
    """
    if proto_level >= 3 and relay_token and seq is not None:
        return wrap_relay_packet_v3(pin, role, payload, relay_token=relay_token, seq=seq)
    clean_pin = normalize_pin(pin)
    pin_tag_b = clean_pin.encode("ascii", errors="ignore")[:8].ljust(8, b"\x00")
    role_b = role[:1] if role else b"S"
    if relay_token:
        return MAGIC_RLY2 + pin_tag_b + role_b + relay_token_tag(relay_token) + payload
    return MAGIC_RLY1 + pin_tag_b + role_b + payload


def unwrap_relay_packet_v3(
    data: bytes,
) -> Optional[tuple[int, str, bytes, Optional[int], Optional[bytes], bytes]]:
    """
    Extrai `(proto_level, clean_pin, role, seq_or_None, mac_or_tag_or_None, payload)`
    para `DAV_RLY3` (3), `DAV_RLY2` (2) ou `DAV_RLY1` (1).
    """
    if len(data) >= RLY3_HEADER_SIZE and data.startswith(MAGIC_RLY3):
        pin_s = data[8:16].decode("ascii", errors="ignore").rstrip("\x00")
        role_b = data[16:17]
        seq_u32 = struct.unpack("!I", data[17:21])[0]
        mac8 = data[21:29]
        return 3, pin_s, role_b, seq_u32, mac8, data[29:]
    if len(data) >= 25 and data.startswith(MAGIC_RLY2):
        pin_s = data[8:16].decode("ascii", errors="ignore").rstrip("\x00")
        role_b = data[16:17]
        tok_tag = data[17:25]
        return 2, pin_s, role_b, None, tok_tag, data[25:]
    if len(data) >= 17 and data.startswith(MAGIC_RLY1):
        pin_s = data[8:16].decode("ascii", errors="ignore").rstrip("\x00")
        role_b = data[16:17]
        return 1, pin_s, role_b, None, None, data[17:]
    return None


def unwrap_relay_packet_v2(data: bytes) -> tuple[str, bytes, Optional[bytes], bytes] | None:
    """Extrai `(clean_pin, role, token_tag_or_None, payload)` de envelopes `DAV_RLY3`/`DAV_RLY2`/`DAV_RLY1`."""
    parsed = unwrap_relay_packet_v3(data)
    if parsed is None:
        return None
    _lvl, pin_s, role_b, _seq, tag, payload = parsed
    return pin_s, role_b, tag, payload


def unwrap_relay_packet(data: bytes) -> tuple[str, bytes, bytes] | None:
    """Extrai `(clean_pin, role, payload)` de envelopes `DAV_RLY3`/`DAV_RLY2`/`DAV_RLY1`."""
    parsed = unwrap_relay_packet_v3(data)
    if parsed is None:
        return None
    _lvl, pin_s, role_b, _seq, _tag, payload = parsed
    return pin_s, role_b, payload


class RelayPacketFramer:
    """Gerador thread-safe de envelopes `DAV_RLY3` (com fallback `DAV_RLY2` apenas quando `proto_level==2`)."""

    def __init__(self, routing_pin: str, role: bytes, relay_token: str = "", proto_level: int = 3):
        self.routing_pin = normalize_pin(routing_pin)
        self.role = role[:1] if role else b"S"
        self.relay_token = str(relay_token or "").strip()
        self.proto_level = 3 if int(proto_level) >= 3 else 2
        self._seq = 0
        self._lock = threading.Lock()

    def update(self, routing_pin: Optional[str] = None, relay_token: Optional[str] = None, proto_level: Optional[int] = None) -> None:
        with self._lock:
            if routing_pin is not None:
                self.routing_pin = normalize_pin(routing_pin)
            if relay_token is not None:
                tok = str(relay_token or "").strip()
                if tok != self.relay_token:
                    self.relay_token = tok
                    self._seq = 0
            if proto_level is not None:
                self.proto_level = 3 if int(proto_level) >= 3 else 2

    def wrap(self, payload: bytes) -> bytes:
        with self._lock:
            if self.proto_level >= 3 and self.relay_token:
                self._seq = (self._seq + 1) & 0xFFFFFFFF
                seq = self._seq
                return wrap_relay_packet_v3(
                    self.routing_pin,
                    self.role,
                    payload,
                    relay_token=self.relay_token,
                    seq=seq,
                )
            return wrap_relay_packet(
                self.routing_pin,
                self.role,
                payload,
                relay_token=self.relay_token or None,
                proto_level=2,
            )
