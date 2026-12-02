# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Blind Encrypted UDP Relay (DAV_RLY1) — DA-V v4.0
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import hashlib
from typing import Optional

MAGIC_RLY1 = b"DAV_RLY1"  # Envelope legado 17B
MAGIC_RLY2 = b"DAV_RLY2"  # Envelope autenticado 25B (+8B relay_token_tag)


def normalize_pin(pin: str) -> str:
    """Remove hifens e espacos do PIN para comparacao canonica."""
    return str(pin or "").replace("-", "").replace(" ", "").strip()


def relay_token_tag(relay_token: str) -> bytes:
    """Deriva tag curta de 8 bytes (64 bits) do `relay_token` criptografico da sessao."""
    return hashlib.sha256(b"DAV-RLY2-TOK|" + str(relay_token).encode("ascii", errors="ignore")).digest()[:8]


def wrap_relay_packet(
    pin: str,
    role: bytes,
    payload: bytes,
    relay_token: Optional[str] = None,
) -> bytes:
    """
    Encapsula o datagrama cifrado para o Gateway Blind Relay:
    - Com `relay_token` (v5.3+): envelope autenticado `DAV_RLY2` (25 bytes):
      00..07: 'DAV_RLY2' (8B)
      08..15: PIN normalizado (8B)
      16    : 'S' ou 'R' (1B)
      17..24: Tag SHA-256[:8] do `relay_token` (8B)
      25..  : Payload cifrado end-to-end
    - Sem `relay_token` (legado): envelope `DAV_RLY1` (17 bytes).
    """
    clean_pin = normalize_pin(pin)
    pin_tag_b = clean_pin.encode("ascii", errors="ignore")[:8].ljust(8, b"\x00")
    role_b = role[:1] if role else b"S"
    if relay_token:
        return MAGIC_RLY2 + pin_tag_b + role_b + relay_token_tag(relay_token) + payload
    return MAGIC_RLY1 + pin_tag_b + role_b + payload


def unwrap_relay_packet(data: bytes) -> tuple[str, bytes, bytes] | None:
    """Extrai `(clean_pin, role, payload)` de envelopes `DAV_RLY2` ou `DAV_RLY1`."""
    parsed = unwrap_relay_packet_v2(data)
    if parsed is None:
        return None
    pin_s, role_b, _tok_tag, payload = parsed
    return pin_s, role_b, payload


def unwrap_relay_packet_v2(data: bytes) -> tuple[str, bytes, Optional[bytes], bytes] | None:
    """Extrai `(clean_pin, role, token_tag_or_None, payload)` de envelopes `DAV_RLY2` ou `DAV_RLY1`."""
    if len(data) >= 25 and data.startswith(MAGIC_RLY2):
        pin_s = data[8:16].decode("ascii", errors="ignore").rstrip("\x00")
        role_b = data[16:17]
        tok_tag = data[17:25]
        return pin_s, role_b, tok_tag, data[25:]
    if len(data) >= 17 and data.startswith(MAGIC_RLY1):
        pin_s = data[8:16].decode("ascii", errors="ignore").rstrip("\x00")
        role_b = data[16:17]
        return pin_s, role_b, None, data[17:]
    return None

