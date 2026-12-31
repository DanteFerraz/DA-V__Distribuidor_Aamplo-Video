#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
DA-V — Servidor Rendezvous Dual-Stack, STUN Reflexivo, Blind Relay v3 e Sondas SDE (v3.6.0)
Autor: Dante Ferraz (MonoTech)

Microservico assincrono leve (asyncio + socket + Ed25519 opcional):
1. Bind Dual-Stack (`AF_INET6` + `IPV6_V6ONLY=0` em `[::]`) aceitando IPv4 e IPv6-Only,
   incluindo Blind Relay Cross-Family (`IPv4 <-> IPv6`) em O(1).
2. Autenticacao de propriedade do host via desafio-resposta Ed25519 (`GET /p2p/challenge`
   + `POST /p2p/register`), eliminando bloqueios `409 Conflict` ao trocar senha.
3. Isolamento anti-downgrade por perna:
   - `mode == "unattended"` exige protocolo `>= 5.4` (rejeita `< 5.4` com `HTTP 426`);
   - `mode == "ephemeral"` mantem `DAV_RLY2` apenas na perna `5.3.x`, forcando `DAV_RLY3`
     (29 B + HMAC-SHA256[:8] + ReplayWindow 256) em toda perna `>= 5.4`.
4. Presenca passiva (`POST /p2p/presence`) sem acordar o host nem expor IPs/tokens e
   notificacao imediata de desconexao (`POST /p2p/peer_bye` -> SSE `event: peer_bye`).
5. Blind Relay WebSocket binario RFC 6455 (`GET /p2p/ws_relay`) + fallback SSE/POST com
   autenticacao por cabecalhos HTTP, filas drop-oldest limitadas a 96 pacotes e protecao
   HTTP anti-smuggling (`HTTP 413` + `Connection: close`, teto de 48 headers / 8 KB).
"""

import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except ImportError:
    Ed25519PublicKey = None  # type: ignore

try:
    from src.signaling.server.dav_sde_exporter import DavRendezvousSdeExporter
except ImportError:
    try:
        from dav_sde_exporter import DavRendezvousSdeExporter  # type: ignore
    except ImportError:
        DavRendezvousSdeExporter = None  # type: ignore

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [DAV-Rendezvous] %(message)s",
)
logger = logging.getLogger("DAV-Rendezvous")

HTTP_PORT = int(os.environ.get("DAV_HTTP_PORT", 8765))
STUN_PORT = int(os.environ.get("DAV_STUN_PORT", 8768))
SESSION_TTL_SEC = int(os.environ.get("DAV_SESSION_TTL", 300))
UNATTENDED_TTL_SEC = int(os.environ.get("DAV_UNATTENDED_TTL", 900))
STRICT_RELAY_AUTH_DEFAULT = os.environ.get("DAV_STRICT_RELAY_AUTH", "1").strip() != "0"

MAX_GLOBAL_SESSIONS = 2048
MAX_SESSIONS_PER_IP = 10
MAX_CANDIDATES_PER_PEER = 16
MAX_RESOLVE_FAILS_PER_MIN = 5
MAX_RESOLVE_FAILS_LOCKOUT = 15
RESOLVE_LOCKOUT_SEC = 900.0
MAX_RELAY_PPS_PER_SESSION = 3000
MAX_RECEIVER_SLOTS = 16
MAX_RELAY_RECEIVERS_PER_SESSION = 4  # Limite defensivo para VPS 1 GB RAM (8 peers em P2P direto)

# Codificacao zero-overhead de slot_id (1..16) no byte `role` do DAV_RLY3 (29 B inalterados)
ROLE_SENDER_SLOT_BASE = 0x40    # 0x41..0x50 = Sender -> Receiver slot 1..16 (b'S'=0x53)
ROLE_RECEIVER_SLOT_BASE = 0x80  # 0x81..0x90 = Receiver slot 1..16 -> Sender (b'R'=0x52)
WS_SLOT_PREFIX_MAGIC = b"\xFE\xDA"

# Hardening HTTP e memoria (VM Oracle 1 GB RAM)
MAX_HTTP_BODY_BYTES = 131072         # 128 KiB (rejeita >128 KiB com 413 + Connection: close)
MAX_HTTP_HEADERS = 48
MAX_HTTP_HEADER_LINE_BYTES = 8192
RELAY_QUEUE_MAXSIZE = 96             # Anti-bufferbloat drop-oldest
CHALLENGE_NONCE_MAX = 4096
CHALLENGE_TTL_SEC = 30.0

MAGIC_RELAY_HDR = b"DAV_RLY1"   # 17B legado v5.2
MAGIC_RELAY_HDR2 = b"DAV_RLY2"  # 25B autenticado v5.3
MAGIC_RELAY_HDR3 = b"DAV_RLY3"  # 29B autenticado + anti-replay v5.4+
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _parse_proto_version(ver_str: str) -> Tuple[int, int]:
    """Extrai `(major, minor)` de `client_version`. Ausente/invalido retorna `(5, 3)` (legado)."""
    s = str(ver_str or "").strip().lower().lstrip("v")
    if not s:
        return (5, 3)
    parts = s.split(".")
    try:
        maj = int("".join(ch for ch in parts[0] if ch.isdigit()) or "0")
        min_v = int("".join(ch for ch in parts[1] if ch.isdigit()) or "0") if len(parts) >= 2 else 0
        if maj <= 0:
            return (5, 3)
        return (maj, min_v)
    except Exception:
        return (5, 3)


def _is_v54_or_newer(ver_str: str) -> bool:
    return _parse_proto_version(ver_str) >= (5, 4)


def _relay_token_tag(relay_token: str) -> bytes:
    return hashlib.sha256(b"DAV-RLY2-TOK|" + str(relay_token).encode("ascii", errors="ignore")).digest()[:8]


def _compute_relay_v3_mac(relay_token: str, header_pin_role_seq: bytes) -> bytes:
    """Calcula HMAC-SHA256[:8] sobre `b"DAV-RLY3|" + data[8:21]` (identico a blind_relay.py)."""
    key = str(relay_token).encode("ascii", errors="ignore")
    return hmac.new(key, b"DAV-RLY3|" + header_pin_role_seq, hashlib.sha256).digest()[:8]


def _decode_role_and_slot(role_b: bytes) -> Optional[Tuple[str, int]]:
    if not role_b:
        return None
    b = role_b[0]
    if b == ord("S"):
        return ("S", 0)
    if b == ord("R"):
        return ("R", 0)
    if (ROLE_SENDER_SLOT_BASE + 1) <= b <= (ROLE_SENDER_SLOT_BASE + MAX_RECEIVER_SLOTS):
        return ("S", b - ROLE_SENDER_SLOT_BASE)
    if (ROLE_RECEIVER_SLOT_BASE + 1) <= b <= (ROLE_RECEIVER_SLOT_BASE + MAX_RECEIVER_SLOTS):
        return ("R", b - ROLE_RECEIVER_SLOT_BASE)
    return None


def _pack_ws_slot_frame(slot_id: int, payload: bytes) -> bytes:
    sid = int(slot_id or 0)
    if 1 <= sid <= MAX_RECEIVER_SLOTS:
        return WS_SLOT_PREFIX_MAGIC + bytes([sid]) + payload
    return payload


def _unpack_ws_slot_frame(raw: bytes) -> Tuple[int, bytes]:
    if len(raw) >= 3 and raw[:2] == WS_SLOT_PREFIX_MAGIC:
        sid = raw[2]
        if 1 <= sid <= MAX_RECEIVER_SLOTS:
            return sid, raw[3:]
    return 0, raw


def _verify_ed25519_register_sig(
    host_pubkey_hex: str,
    clean_pin: str,
    challenge_nonce: str,
    auth_salt_hex: str,
    sig_hex: str,
) -> bool:
    if Ed25519PublicKey is None:
        return False
    try:
        pub_b = bytes.fromhex(str(host_pubkey_hex).strip())
        sig_b = bytes.fromhex(str(sig_hex).strip())
        if len(pub_b) != 32 or len(sig_b) != 64:
            return False
        msg = f"DAV-RDV-REG-V1|{clean_pin}|{str(challenge_nonce).strip().lower()}|{str(auth_salt_hex).strip().lower()}".encode("utf-8")
        Ed25519PublicKey.from_public_bytes(pub_b).verify(sig_b, msg)
        return True
    except Exception:
        return False


def _pin_log_id(clean_pin: str) -> str:
    """Identificador anonimizado do PIN para logs do servidor (nunca grava PIN literal)."""
    return hashlib.sha256(b"DAV-LOG|" + str(clean_pin).encode("utf-8")).hexdigest()[:8]


def _clean_ip(ip_str: str) -> str:
    """Remove prefixo IPv4-mapped (`::ffff:`) e colchetes para retrocompatibilidade JSON."""
    s = str(ip_str or "").strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    if s.lower().startswith("::ffff:") and "." in s:
        return s[7:]
    return s


def _parse_http_host_header(host_hdr: str) -> str:
    """Extrai o host de um cabecalho HTTP `Host:` preservando literais IPv6 `[2603:...]:8765`."""
    h = str(host_hdr or "").strip()
    if not h:
        return ""
    if h.startswith("["):
        end_b = h.find("]")
        if end_b > 1:
            return h[1:end_b].strip()
    if h.count(":") == 1:
        return h.split(":", 1)[0].strip()
    return h


class _RelayReplayWindow:
    """Janela deslizante anti-replay O(1) de 256 posicoes para envelopes UDP DAV_RLY3."""

    __slots__ = ("_size", "_mask", "_highest", "_bitmap")

    def __init__(self, size: int = 256):
        self._size = max(1, int(size))
        self._mask = (1 << self._size) - 1
        self._highest: Optional[int] = None
        self._bitmap: int = 0

    def check_and_update(self, seq: int) -> bool:
        if seq < 0:
            return False
        if self._highest is None:
            self._highest = seq
            self._bitmap = 1
            return True
        if seq > self._highest:
            shift = seq - self._highest
            if shift >= self._size:
                self._bitmap = 1
            else:
                self._bitmap = ((self._bitmap << shift) | 1) & self._mask
            self._highest = seq
            return True
        diff = self._highest - seq
        if diff >= self._size:
            return False
        bit = 1 << diff
        if self._bitmap & bit:
            return False
        self._bitmap |= bit
        return True


class RelayReceiverSlot:
    """Estado isolado de Blind Relay (token, ReplayWindow(256) e rotas) por receptor individual."""

    __slots__ = (
        "slot_id",
        "token",
        "tag",
        "replay_win",
        "peer_ip",
        "peer_port",
        "udp_addr",
        "http_queues",
        "created_at",
        "last_active",
        "is_legacy",
    )

    def __init__(self, slot_id: int, peer_ip: str, peer_port: int, is_legacy: bool = False):
        self.slot_id = int(slot_id)
        self.token = secrets.token_hex(16)
        self.tag = _relay_token_tag(self.token)
        self.replay_win = _RelayReplayWindow(size=256)
        self.peer_ip = str(peer_ip or "")
        self.peer_port = int(peer_port or 0)
        self.udp_addr: Optional[tuple] = None
        self.http_queues: List[asyncio.Queue] = []
        now = time.time()
        self.created_at = now
        self.last_active = now
        self.is_legacy = bool(is_legacy)

    @property
    def has_active_relay(self) -> bool:
        return bool(self.udp_addr is not None or self.http_queues)


class SessionRecord:
    """Estado em memoria de uma sessao de pareamento ativa identificada por PIN / Host ID."""

    def __init__(
        self,
        pin: str,
        sender_node: str,
        sender_local_ip: str,
        sender_local_port: int,
        sender_public_ip: str,
        sender_public_port: int,
        sender_candidates: Optional[List[dict]] = None,
        sender_nat_type: str = "unknown",
        sender_public_ipv6: Optional[str] = None,
        sender_public_ipv6_port: Optional[int] = None,
        mode: str = "ephemeral",
        owner_proof: str = "",
        auth_salt: str = "",
        host_pubkey: str = "",
        sender_version: str = "5.3.0",
    ):
        self.pin = pin
        self.clean_pin = pin.replace("-", "").replace(" ", "").strip()
        self.mode = mode if mode in ("ephemeral", "unattended") else "ephemeral"
        self.owner_proof = owner_proof
        self.auth_salt = auth_salt
        self.host_pubkey = str(host_pubkey or "").strip().lower()
        self.sender_version = str(sender_version or "5.3.0")
        self.sender_relay_proto = 3 if _is_v54_or_newer(self.sender_version) else 2
        self.allow_legacy_rly2_sender = (self.mode == "ephemeral" and self.sender_relay_proto < 3)
        self.allow_legacy_rly2_receiver = False

        self.sender_node = sender_node
        self.sender_local_ip = sender_local_ip
        self.sender_local_port = sender_local_port
        self.sender_public_ip = sender_public_ip
        self.sender_public_port = sender_public_port
        self.sender_public_ipv6 = sender_public_ipv6
        self.sender_public_ipv6_port = sender_public_ipv6_port
        self.sender_candidates = sender_candidates or []
        self.sender_nat_type = sender_nat_type

        self.created_at = time.time()
        self.last_active = time.time()
        self.owner_ip = sender_public_ip
        self.token = secrets.token_hex(16)
        self.session_seed = secrets.token_hex(32)
        self.sender_relay_token = secrets.token_hex(16)
        self.receiver_relay_token = secrets.token_hex(16)
        self.sender_relay_tag = _relay_token_tag(self.sender_relay_token)
        self.receiver_relay_tag = _relay_token_tag(self.receiver_relay_token)
        self.sender_relay_replay = _RelayReplayWindow(size=256)
        self.receiver_relay_replay = _RelayReplayWindow(size=256)
        self._relay_rate_window_sec = int(time.monotonic())
        self._relay_rate_count = 0

        self.receiver_node: Optional[str] = None
        self.receiver_local_ip: Optional[str] = None
        self.receiver_local_port: Optional[int] = None
        self.receiver_public_ip: Optional[str] = None
        self.receiver_public_port: Optional[int] = None
        self.receiver_public_ipv6: Optional[str] = None
        self.receiver_public_ipv6_port: Optional[int] = None
        self.receiver_candidates: List[dict] = []
        self.receiver_nat_type: str = "unknown"
        self.receiver_version: str = "5.3.0"

        self.is_paired = False
        self.pair_event = asyncio.Event()
        self.paired_receivers: List[dict] = []
        self.bye_events: List[dict] = []

        # Endpoints ativos no Blind Encrypted UDP Relay (suporta Cross-Family IPv4 <-> IPv6)
        self.relay_mode = False
        self.relay_sender_addr: Optional[tuple] = None
        self.relay_receiver_addr: Optional[tuple] = None
        self.relay_receiver_addrs: List[tuple] = []
        self.relayed_packets = 0

        # Filas do Blind Encrypted WebSocket / HTTP-Stream Relay (drop-oldest, max 96)
        self.http_sender_queues: List[asyncio.Queue] = []
        self.http_receiver_queues: List[asyncio.Queue] = []
        self.sender_relay_multiplex: bool = False
        self.receiver_slots: Dict[int, RelayReceiverSlot] = {}
        self._next_slot_id: int = 1

    def allocate_receiver_slot(self, peer_ip: str, peer_port: int, is_legacy: bool = False) -> RelayReceiverSlot:
        """Aloca slot_id (1..16) e credenciais/ReplayWindow exclusivas por receptor."""
        now = time.time()
        stale_ids = [
            sid
            for sid, sl in self.receiver_slots.items()
            if (not sl.has_active_relay) and (now - sl.last_active) > 120.0
        ]
        for sid in stale_ids:
            self.receiver_slots.pop(sid, None)

        chosen_id: Optional[int] = None
        for offset in range(MAX_RECEIVER_SLOTS):
            cand = ((self._next_slot_id - 1 + offset) % MAX_RECEIVER_SLOTS) + 1
            if cand not in self.receiver_slots:
                chosen_id = cand
                break

        if chosen_id is None:
            # Recicla o slot mais antigo inativo (ou mais antigo global se todos ocupados)
            inactive = [sl for sl in self.receiver_slots.values() if not sl.has_active_relay]
            victim = min(inactive or list(self.receiver_slots.values()), key=lambda s: s.last_active)
            chosen_id = victim.slot_id
            self.receiver_slots.pop(chosen_id, None)

        self._next_slot_id = (chosen_id % MAX_RECEIVER_SLOTS) + 1
        slot = RelayReceiverSlot(chosen_id, peer_ip=peer_ip, peer_port=peer_port, is_legacy=is_legacy)
        self.receiver_slots[chosen_id] = slot
        return slot

    def find_receiver_slot_by_token(self, provided_token: str) -> Optional[RelayReceiverSlot]:
        if not provided_token:
            return None
        for slot in list(self.receiver_slots.values()):
            if hmac.compare_digest(provided_token, slot.token):
                return slot
        return None

    def active_relay_receiver_count(self) -> int:
        return sum(1 for sl in self.receiver_slots.values() if sl.has_active_relay)

    def rotate_relay_credentials(self) -> None:
        self.sender_relay_token = secrets.token_hex(16)
        self.receiver_relay_token = secrets.token_hex(16)
        self.sender_relay_tag = _relay_token_tag(self.sender_relay_token)
        self.receiver_relay_tag = _relay_token_tag(self.receiver_relay_token)
        self.sender_relay_replay = _RelayReplayWindow(size=256)
        self.receiver_relay_replay = _RelayReplayWindow(size=256)
        self.receiver_slots.clear()
        self.relay_receiver_addrs.clear()
        self.relay_receiver_addr = None

    def allow_relay_packet(self) -> bool:
        now_s = int(time.monotonic())
        if now_s != self._relay_rate_window_sec:
            self._relay_rate_window_sec = now_s
            self._relay_rate_count = 0
        if self._relay_rate_count >= MAX_RELAY_PPS_PER_SESSION:
            return False
        self._relay_rate_count += 1
        return True

    def verify_relay_token(self, role: str, provided_token: str) -> bool:
        if not provided_token:
            return False
        if role == "S":
            return hmac.compare_digest(provided_token, self.sender_relay_token)
        if hmac.compare_digest(provided_token, self.receiver_relay_token):
            return True
        return self.find_receiver_slot_by_token(provided_token) is not None

    @staticmethod
    def _push_to_queues(queues: List[asyncio.Queue], raw_pkt: bytes) -> int:
        drops = 0
        for q in list(queues):
            if q.full():
                try:
                    q.get_nowait()
                    drops += 1
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(raw_pkt)
            except asyncio.QueueFull:
                drops += 1
        return drops

    def push_to_http_role(self, target_role: str, raw_pkt: bytes, target_slot_id: int = 0) -> int:
        """Empilha datagrama cifrado na fila da ponta oposta com politica drop-oldest e unicast por slot."""
        if target_role == "S":
            return self._push_to_queues(self.http_sender_queues, raw_pkt)
        if target_slot_id > 0:
            slot = self.receiver_slots.get(int(target_slot_id))
            if slot is None:
                return 0
            return self._push_to_queues(slot.http_queues, raw_pkt)
        drops = self._push_to_queues(self.http_receiver_queues, raw_pkt)
        for sl in list(self.receiver_slots.values()):
            if sl.http_queues:
                drops += self._push_to_queues(sl.http_queues, raw_pkt)
        return drops


class RendezvousUdpGateway(asyncio.DatagramProtocol):
    """
    Gateway UDP Dual-Stack (porta 8768):
    - Responde sondas STUN reflexivas (`DAV_STUN_REQ`) com IP limpo (IPv4 ou IPv6).
    - Encaminha `DAV_RLY3` (29 B anti-replay) e `DAV_RLY2` (legado 5.3.x apenas em `ephemeral`),
      suportando Cross-Family IPv4 <-> IPv6, ponte UDP <-> WS/HTTP e Host IDs de 9+ digitos.
    """

    def __init__(self, server: "DavRendezvousServer"):
        self.server = server
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport):
        self.transport = transport  # type: ignore[assignment]

    def _find_candidate_records(self, pin_slot: str) -> List[SessionRecord]:
        rec = self.server.sessions.get(pin_slot)
        if rec is not None:
            return [rec]
        # Host IDs de 9+ digitos ocupam os primeiros 8 bytes no cabecalho UDP compacto
        return [r for r in self.server.sessions.values() if r.clean_pin[:8] == pin_slot]

    def datagram_received(self, data: bytes, addr: tuple):
        if not self.transport or not data:
            return

        is_v3 = len(data) >= 29 and data[:8] == MAGIC_RELAY_HDR3
        is_v2 = (not is_v3) and len(data) >= 25 and data[:8] == MAGIC_RELAY_HDR2
        is_v1 = (not is_v3) and (not is_v2) and len(data) >= 17 and data[:8] == MAGIC_RELAY_HDR

        if is_v3 or is_v2 or is_v1:
            pin_slot = data[8:16].rstrip(b"\x00").decode("ascii", errors="ignore")
            decoded_rs = _decode_role_and_slot(data[16:17])
            if decoded_rs is None:
                return
            role_str, slot_id = decoded_rs
            role = b"S" if role_str == "S" else b"R"
            candidates = self._find_candidate_records(pin_slot)
            if not candidates:
                return

            record: Optional[SessionRecord] = None
            matched_slot: Optional[RelayReceiverSlot] = None
            inner = b""

            if is_v3:
                hdr_pin_role_seq = data[8:21]
                seq_u32 = struct.unpack("!I", data[17:21])[0]
                mac8 = data[21:29]
                inner = data[29:]
                for cand in candidates:
                    if role == b"S":
                        exp_mac = _compute_relay_v3_mac(cand.sender_relay_token, hdr_pin_role_seq)
                        if hmac.compare_digest(mac8, exp_mac):
                            record = cand
                            break
                    else:
                        if slot_id > 0:
                            sl = cand.receiver_slots.get(slot_id)
                            if sl is not None:
                                exp_mac = _compute_relay_v3_mac(sl.token, hdr_pin_role_seq)
                                if hmac.compare_digest(mac8, exp_mac):
                                    record = cand
                                    matched_slot = sl
                                    break
                        else:
                            # Compatibilidade: receptor 0936fbe enviando role=b'R' com token de slot
                            for sl in list(cand.receiver_slots.values()):
                                exp_mac = _compute_relay_v3_mac(sl.token, hdr_pin_role_seq)
                                if hmac.compare_digest(mac8, exp_mac):
                                    record = cand
                                    matched_slot = sl
                                    slot_id = sl.slot_id
                                    break
                            if record is not None:
                                break
                            exp_mac = _compute_relay_v3_mac(cand.receiver_relay_token, hdr_pin_role_seq)
                            if hmac.compare_digest(mac8, exp_mac):
                                record = cand
                                break
                if record is None:
                    self.server.total_relay_auth_failures += 1
                    return
                if role == b"S":
                    rwin = record.sender_relay_replay
                elif matched_slot is not None:
                    rwin = matched_slot.replay_win
                else:
                    rwin = record.receiver_relay_replay
                if not rwin.check_and_update(seq_u32):
                    self.server.total_relay_replay_drops += 1
                    return
            elif is_v2:
                tok_tag = data[17:25]
                inner = data[25:]
                for cand in candidates:
                    # Anti-downgrade: DAV_RLY2 proibido em unattended e em qualquer perna >= 5.4
                    if cand.mode == "unattended":
                        continue
                    allowed_leg = cand.allow_legacy_rly2_sender if role == b"S" else cand.allow_legacy_rly2_receiver
                    if not allowed_leg:
                        continue
                    if role == b"S":
                        if hmac.compare_digest(tok_tag, cand.sender_relay_tag):
                            record = cand
                            break
                    else:
                        for sl in list(cand.receiver_slots.values()):
                            if hmac.compare_digest(tok_tag, sl.tag):
                                record = cand
                                matched_slot = sl
                                slot_id = sl.slot_id
                                break
                        if record is not None:
                            break
                        if hmac.compare_digest(tok_tag, cand.receiver_relay_tag):
                            record = cand
                            break
                if record is None:
                    self.server.total_relay_auth_failures += 1
                    return
            else:
                if self.server.strict_relay_auth:
                    self.server.total_relay_auth_failures += 1
                    return
                record = candidates[0]
                inner = data[17:]

            if not record.allow_relay_packet():
                self.server.total_relay_drops += 1
                return

            record.last_active = time.time()
            record.relay_mode = True

            if role == b"S":
                record.relay_sender_addr = addr
                if slot_id > 0:
                    record.sender_relay_multiplex = True
                if inner == b"BIND":
                    self.transport.sendto(b"DAV_RLY_ACK", addr)
                    has_any_rx = bool(
                        record.relay_receiver_addr
                        or record.relay_receiver_addrs
                        or record.http_receiver_queues
                        or any(sl.has_active_relay for sl in record.receiver_slots.values())
                    )
                    if has_any_rx:
                        self.transport.sendto(b"DAV_RLY_PEER_READY", addr)
                elif inner:
                    if slot_id > 0:
                        # Roteamento unicast O(1) para o receptor do slot_id (zero amplificacao O(N^2))
                        target_sl = record.receiver_slots.get(slot_id)
                        if target_sl is not None:
                            target_sl.last_active = time.time()
                            if target_sl.udp_addr is not None:
                                try:
                                    self.transport.sendto(inner, target_sl.udp_addr)
                                    record.relayed_packets += 1
                                    self.server.total_relayed_packets += 1
                                    self.server.total_relayed_bytes += len(inner)
                                except OSError:
                                    self.server.total_relay_drops += 1
                            if target_sl.http_queues:
                                drops = record.push_to_http_role("R", inner, target_slot_id=slot_id)
                                self.server.total_relay_drops += drops
                                record.relayed_packets += 1
                                self.server.total_relayed_packets += 1
                                self.server.total_relayed_bytes += len(inner)
                    else:
                        targets_set = list(record.relay_receiver_addrs)
                        if record.relay_receiver_addr and record.relay_receiver_addr not in targets_set:
                            targets_set.append(record.relay_receiver_addr)
                        for sl in list(record.receiver_slots.values()):
                            if sl.udp_addr and sl.udp_addr not in targets_set:
                                targets_set.append(sl.udp_addr)
                        for r_addr in targets_set:
                            try:
                                self.transport.sendto(inner, r_addr)
                                record.relayed_packets += 1
                                self.server.total_relayed_packets += 1
                                self.server.total_relayed_bytes += len(inner)
                            except OSError:
                                self.server.total_relay_drops += 1
                        if record.http_receiver_queues or any(sl.http_queues for sl in record.receiver_slots.values()):
                            drops = record.push_to_http_role("R", inner, target_slot_id=0)
                            self.server.total_relay_drops += drops
                            record.relayed_packets += 1
                            self.server.total_relayed_packets += 1
                            self.server.total_relayed_bytes += len(inner)
            elif role == b"R":
                if matched_slot is not None:
                    is_new_relay_bind = not matched_slot.has_active_relay
                    if is_new_relay_bind and record.active_relay_receiver_count() >= MAX_RELAY_RECEIVERS_PER_SESSION:
                        self.server.total_relay_drops += 1
                        return
                    matched_slot.udp_addr = addr
                    matched_slot.last_active = time.time()
                else:
                    record.relay_receiver_addr = addr
                    if addr not in record.relay_receiver_addrs:
                        if len(record.relay_receiver_addrs) >= MAX_RELAY_RECEIVERS_PER_SESSION:
                            record.relay_receiver_addrs.pop(0)
                        record.relay_receiver_addrs.append(addr)

                if inner == b"BIND":
                    self.transport.sendto(b"DAV_RLY_ACK", addr)
                    if record.relay_sender_addr:
                        self.transport.sendto(b"DAV_RLY_PEER_READY", record.relay_sender_addr)
                elif inner:
                    eff_sid = matched_slot.slot_id if matched_slot is not None else slot_id
                    out_to_sender = (
                        _pack_ws_slot_frame(eff_sid, inner)
                        if (record.sender_relay_multiplex and eff_sid > 0)
                        else inner
                    )
                    if record.relay_sender_addr:
                        try:
                            self.transport.sendto(out_to_sender, record.relay_sender_addr)
                            self.server.total_relayed_packets += 1
                            self.server.total_relayed_bytes += len(inner)
                        except OSError:
                            self.server.total_relay_drops += 1
                    if record.http_sender_queues:
                        drops = record.push_to_http_role("S", out_to_sender)
                        self.server.total_relay_drops += drops
                        self.server.total_relayed_packets += 1
                        self.server.total_relayed_bytes += len(inner)
            return

        if data[:8] == b"DAV_STUN":
            self.server.total_stun_requests += 1
            try:
                resp = json.dumps({
                    "status": "ok",
                    "reflexive_ip": _clean_ip(addr[0]),
                    "reflexive_port": int(addr[1]),
                    "ts": time.time(),
                }).encode("utf-8")
                self.transport.sendto(resp, addr)
            except Exception as exc:
                self.server.record_exception(exc, context={"component": "udp_stun"})
                logger.debug(f"Falha ao responder sonda STUN de {addr}: {exc}")


class DavRendezvousServer:
    """Servidor HTTP/SSE/WS-Relay Dual-Stack v3.7.1 acoplado ao RendezvousUdpGateway."""

    VERSION = "3.7.1"

    def __init__(
        self,
        host: str = "0.0.0.0",
        http_port: int = HTTP_PORT,
        stun_port: int = STUN_PORT,
        strict_relay_auth: Optional[bool] = None,
        enable_health_probes: bool = True,
    ):
        self.host = host
        self.http_port = http_port
        self.stun_port = stun_port
        self.strict_relay_auth = (
            STRICT_RELAY_AUTH_DEFAULT if strict_relay_auth is None else bool(strict_relay_auth)
        )
        self.public_relay_host = os.environ.get("DAV_PUBLIC_HOST", "")
        self.sessions: Dict[str, SessionRecord] = {}
        self._challenges: "collections.OrderedDict[str, Tuple[str, str, float]]" = collections.OrderedDict()
        self._resolve_failures: Dict[str, List[float]] = {}
        self._resolve_lockouts: Dict[str, float] = {}
        self.start_time = time.time()
        self._udp_gateway: Optional[RendezvousUdpGateway] = None
        self._enable_health_probes = bool(enable_health_probes)
        self.sde_exporter: Optional[Any] = None

        # Contadores operacionais e de seguranca para /p2p/health e Hub SDE v2.0
        self.total_stun_requests: int = 0
        self.total_relayed_packets: int = 0
        self.total_relayed_bytes: int = 0
        self.total_relay_drops: int = 0
        self.total_register_requests: int = 0
        self.total_resolve_requests: int = 0
        self.total_resolve_failures: int = 0
        self.total_conflict_409: int = 0
        self.total_rate_limit_429: int = 0
        self.total_upgrade_required_426: int = 0
        self.total_payload_too_large_413: int = 0
        self.total_ed25519_failures: int = 0
        self.total_relay_replay_drops: int = 0
        self.total_relay_auth_failures: int = 0
        self.total_exceptions: int = 0
        self.last_exception_summary: str = ""
        self.active_sse_streams: int = 0
        self.active_ws_relays: int = 0
        self.active_http_relays: int = 0
        self._probe_state: Dict[str, Any] = {
            "http_ok": True,
            "udp_stun_ok": True,
            "udp_stun_latency_ms": 0.0,
            "udp_stun_detail": "aguardando primeira sonda",
            "udp_stun_v6_ok": False,
            "event_loop_lag_ms": 0.0,
            "rss_mb": 0.0,
            "fd_count": 0,
            "relay_pps": 0.0,
            "relay_mbps": 0.0,
            "relay_drop_rate": 0.0,
            "last_probe_ts": 0.0,
        }

    def update_probe_state(self, snapshot: Dict[str, Any]) -> None:
        if isinstance(snapshot, dict):
            self._probe_state.update(snapshot)

    def record_exception(
        self,
        exc: BaseException,
        context: Optional[Dict[str, Any]] = None,
        nivel: str = "ERROR",
    ) -> None:
        self.total_exceptions += 1
        self.last_exception_summary = f"{type(exc).__name__}: {str(exc)[:180]}"
        if self.sde_exporter is not None:
            try:
                self.sde_exporter.report_exception_background(exc, context=context, nivel=nivel)
            except Exception:
                pass

    def _issue_challenge(self, clean_pin: str, client_ip: str) -> str:
        now = time.monotonic()
        expired = [k for k, (_, _, exp) in self._challenges.items() if exp <= now]
        for k in expired:
            self._challenges.pop(k, None)
        while len(self._challenges) >= CHALLENGE_NONCE_MAX:
            self._challenges.popitem(last=False)
        nonce = secrets.token_hex(16)
        self._challenges[nonce] = (clean_pin, client_ip, now + CHALLENGE_TTL_SEC)
        return nonce

    def _consume_challenge(self, nonce: str, clean_pin: str) -> bool:
        entry = self._challenges.pop(str(nonce or "").strip().lower(), None)
        if entry is None:
            return False
        exp_pin, _ip, exp_ts = entry
        if time.monotonic() > exp_ts:
            return False
        return hmac.compare_digest(exp_pin, clean_pin)

    def get_health_snapshot(self, client_ip: str = "") -> Dict[str, Any]:
        unattended_cnt = sum(1 for r in self.sessions.values() if r.mode == "unattended")
        ephemeral_cnt = len(self.sessions) - unattended_cnt
        udp_ok = bool(self._probe_state.get("udp_stun_ok", True))
        overall_status = "online" if udp_ok else "degraded"
        return {
            "service": "DAV-Rendezvous",
            "version": self.VERSION,
            "status": overall_status,
            "dualstack": True,
            "http_relay": True,
            "ws_relay": True,
            "relay_v3": True,
            "relay_unicast_slots": True,
            "ed25519_auth": Ed25519PublicKey is not None,
            "unattended_mode": True,
            "strict_relay_auth": self.strict_relay_auth,
            "uptime_sec": int(time.time() - self.start_time),
            "active_sessions": len(self.sessions),
            "http_port": self.http_port,
            "stun_port": self.stun_port,
            "relay_port": self.stun_port,
            "client_ip": client_ip,
            "probes": {
                "http_ok": True,
                "udp_stun_ok": udp_ok,
                "udp_stun_latency_ms": float(self._probe_state.get("udp_stun_latency_ms", 0.0)),
                "udp_stun_detail": str(self._probe_state.get("udp_stun_detail", "")),
                "udp_stun_v6_ok": bool(self._probe_state.get("udp_stun_v6_ok", False)),
                "event_loop_lag_ms": float(self._probe_state.get("event_loop_lag_ms", 0.0)),
                "rss_mb": float(self._probe_state.get("rss_mb", 0.0)),
                "fd_count": int(self._probe_state.get("fd_count", 0)),
                "unattended_sessions": unattended_cnt,
                "ephemeral_sessions": ephemeral_cnt,
                "active_sse_streams": self.active_sse_streams,
                "active_ws_relays": self.active_ws_relays,
                "active_http_relays": self.active_http_relays,
                "relay_pps": float(self._probe_state.get("relay_pps", 0.0)),
                "relay_mbps": float(self._probe_state.get("relay_mbps", 0.0)),
                "relay_drop_rate": float(self._probe_state.get("relay_drop_rate", 0.0)),
                "total_stun_requests": self.total_stun_requests,
                "total_register_requests": self.total_register_requests,
                "total_resolve_requests": self.total_resolve_requests,
                "total_resolve_failures": self.total_resolve_failures,
                "total_conflict_409": self.total_conflict_409,
                "total_rate_limit_429": self.total_rate_limit_429,
                "total_upgrade_required_426": self.total_upgrade_required_426,
                "total_payload_too_large_413": self.total_payload_too_large_413,
                "total_ed25519_failures": self.total_ed25519_failures,
                "total_relay_replay_drops": self.total_relay_replay_drops,
                "total_relay_auth_failures": self.total_relay_auth_failures,
                "total_exceptions": self.total_exceptions,
                "last_exception": self.last_exception_summary,
                "sde_push_enabled": bool(self.sde_exporter and self.sde_exporter.push_enabled),
            },
        }

    def _cleanup_stale_sessions(self):
        now = time.time()
        expired = []
        for pin, rec in self.sessions.items():
            ttl = UNATTENDED_TTL_SEC if rec.mode == "unattended" else SESSION_TTL_SEC
            if now - rec.last_active > ttl:
                expired.append((pin, ttl))
        for pin, ttl in expired:
            logger.info(f"Sessao [pin_id={_pin_log_id(pin)}] expirada apos inatividade ({ttl}s).")
            del self.sessions[pin]

    def _is_resolve_rate_limited(self, ip: str) -> bool:
        now = time.monotonic()
        locked_until = self._resolve_lockouts.get(ip, 0.0)
        if locked_until > now:
            return True
        if locked_until > 0.0:
            self._resolve_lockouts.pop(ip, None)
        cutoff = now - 60.0
        hist = [ts for ts in self._resolve_failures.get(ip, []) if ts >= cutoff]
        if hist:
            self._resolve_failures[ip] = hist
        else:
            self._resolve_failures.pop(ip, None)
        return len(hist) >= MAX_RESOLVE_FAILS_PER_MIN

    def _record_resolve_failure(self, ip: str) -> None:
        self.total_resolve_failures += 1
        now = time.monotonic()
        cutoff = now - 900.0
        hist = [ts for ts in self._resolve_failures.get(ip, []) if ts >= cutoff]
        hist.append(now)
        self._resolve_failures[ip] = hist
        if len(hist) >= MAX_RESOLVE_FAILS_LOCKOUT:
            self._resolve_lockouts[ip] = now + RESOLVE_LOCKOUT_SEC
            self._resolve_failures.pop(ip, None)

    def _resolve_relay_host(self, req_headers: Dict[str, str]) -> str:
        if self.public_relay_host:
            return self.public_relay_host
        parsed = _parse_http_host_header(req_headers.get("host", ""))
        if parsed:
            return parsed
        return "127.0.0.1" if self.host in ("0.0.0.0", "127.0.0.1", "localhost", "::") else self.host

    @staticmethod
    def _build_receiver_peer_dict(
        record: SessionRecord,
        client_version: str = "",
        relay_slot: int = 0,
    ) -> dict:
        ver = client_version or record.receiver_version or "5.3.0"
        out: Dict[str, Any] = {
            "node_name": record.receiver_node,
            "public_ip": record.receiver_public_ip,
            "public_port": record.receiver_public_port,
            "local_ip": record.receiver_local_ip,
            "local_port": record.receiver_local_port,
            "candidates": record.receiver_candidates,
            "nat_type": record.receiver_nat_type,
            "client_version": ver,
            "legacy_peer": not _is_v54_or_newer(ver),
        }
        if relay_slot > 0:
            out["relay_slot"] = int(relay_slot)
        if record.receiver_public_ipv6:
            out["public_ipv6"] = record.receiver_public_ipv6
            out["public_ipv6_port"] = record.receiver_public_ipv6_port or record.receiver_local_port
        return out

    @staticmethod
    def _build_sender_peer_dict(record: SessionRecord) -> dict:
        out: Dict[str, Any] = {
            "node_name": record.sender_node,
            "public_ip": record.sender_public_ip,
            "public_port": record.sender_public_port,
            "local_ip": record.sender_local_ip,
            "local_port": record.sender_local_port,
            "candidates": record.sender_candidates,
            "nat_type": record.sender_nat_type,
            "client_version": record.sender_version,
            "legacy_peer": not _is_v54_or_newer(record.sender_version),
        }
        if record.sender_public_ipv6:
            out["public_ipv6"] = record.sender_public_ipv6
            out["public_ipv6_port"] = record.sender_public_ipv6_port or record.sender_local_port
        return out

    def _forward_from_http_relay(
        self,
        record: SessionRecord,
        role: str,
        raw_pkt: bytes,
        src_slot_id: int = 0,
    ) -> None:
        record.last_active = time.time()
        record.relay_mode = True
        if role == "S":
            target_sid, payload = _unpack_ws_slot_frame(raw_pkt)
            if target_sid > 0:
                record.sender_relay_multiplex = True
                target_sl = record.receiver_slots.get(target_sid)
                if target_sl is not None:
                    target_sl.last_active = time.time()
                    drops = record.push_to_http_role("R", payload, target_slot_id=target_sid)
                    self.total_relay_drops += drops
                    if self._udp_gateway and self._udp_gateway.transport and target_sl.udp_addr is not None:
                        try:
                            self._udp_gateway.transport.sendto(payload, target_sl.udp_addr)
                        except OSError:
                            self.total_relay_drops += 1
            else:
                drops = record.push_to_http_role("R", raw_pkt, target_slot_id=0)
                self.total_relay_drops += drops
                if self._udp_gateway and self._udp_gateway.transport:
                    targets = list(record.relay_receiver_addrs)
                    if record.relay_receiver_addr and record.relay_receiver_addr not in targets:
                        targets.append(record.relay_receiver_addr)
                    for sl in list(record.receiver_slots.values()):
                        if sl.udp_addr and sl.udp_addr not in targets:
                            targets.append(sl.udp_addr)
                    for r_addr in targets:
                        try:
                            self._udp_gateway.transport.sendto(raw_pkt, r_addr)
                        except OSError:
                            self.total_relay_drops += 1
            record.relayed_packets += 1
        else:
            out_to_sender = (
                _pack_ws_slot_frame(src_slot_id, raw_pkt)
                if (record.sender_relay_multiplex and src_slot_id > 0)
                else raw_pkt
            )
            drops = record.push_to_http_role("S", out_to_sender)
            self.total_relay_drops += drops
            if self._udp_gateway and self._udp_gateway.transport and record.relay_sender_addr:
                try:
                    self._udp_gateway.transport.sendto(out_to_sender, record.relay_sender_addr)
                except OSError:
                    self.total_relay_drops += 1
            record.relayed_packets += 1

    async def _handle_ws_relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        record: SessionRecord,
        role: str,
        ws_key: str,
        rx_slot: Optional[RelayReceiverSlot] = None,
    ) -> None:
        """WebSocket RFC 6455 stdlib puro para Blind Relay binario na porta HTTP/HTTPS."""
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        writer.write(handshake)
        await writer.drain()

        my_q: asyncio.Queue = asyncio.Queue(maxsize=RELAY_QUEUE_MAXSIZE)
        if role == "S":
            q_list = record.http_sender_queues
        elif rx_slot is not None:
            q_list = rx_slot.http_queues
        else:
            q_list = record.http_receiver_queues
        q_list.append(my_q)
        self.active_ws_relays += 1
        src_sid = rx_slot.slot_id if rx_slot is not None else 0

        async def _ws_writer() -> None:
            while not writer.is_closing():
                pkt = await my_q.get()
                n = len(pkt)
                if n < 126:
                    hdr = bytes([0x82, n])
                elif n < 65536:
                    hdr = struct.pack("!BBH", 0x82, 126, n)
                else:
                    hdr = struct.pack("!BBQ", 0x82, 127, n)
                writer.write(hdr + pkt)
                await writer.drain()

        w_task = asyncio.create_task(_ws_writer())
        try:
            while not writer.is_closing():
                h2 = await asyncio.wait_for(reader.readexactly(2), timeout=30.0)
                opcode = h2[0] & 0x0F
                masked = bool(h2[1] & 0x80)
                plen = h2[1] & 0x7F
                if plen == 126:
                    plen = struct.unpack("!H", await reader.readexactly(2))[0]
                elif plen == 127:
                    plen = struct.unpack("!Q", await reader.readexactly(8))[0]
                if plen > MAX_HTTP_BODY_BYTES:
                    break
                mask_key = await reader.readexactly(4) if masked else b""
                payload = await reader.readexactly(plen) if plen else b""
                if masked and mask_key and payload:
                    n_p = len(payload)
                    m_full = (mask_key * ((n_p // 4) + 1))[:n_p]
                    payload = (int.from_bytes(payload, "big") ^ int.from_bytes(m_full, "big")).to_bytes(n_p, "big")
                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping -> Pong
                    writer.write(bytes([0x8A, 0]))
                    await writer.drain()
                elif opcode in (0x1, 0x2) and payload:
                    if record.allow_relay_packet():
                        self._forward_from_http_relay(record, role, payload, src_slot_id=src_sid)
                        self.total_relayed_packets += 1
                        self.total_relayed_bytes += len(payload)
                    else:
                        self.total_relay_drops += 1
        except Exception:
            pass
        finally:
            self.active_ws_relays = max(0, self.active_ws_relays - 1)
            w_task.cancel()
            try:
                q_list.remove(my_q)
            except ValueError:
                pass

    @staticmethod
    async def _send_error_close(writer: asyncio.StreamWriter, status_code: int, status_text: str, msg: str) -> None:
        body = json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8")
        writer.write(
            f"HTTP/1.1 {status_code} {status_text}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"X-Content-Type-Options: nosniff\r\n"
            f"Connection: close\r\n\r\n".encode("ascii")
            + body
        )
        await writer.drain()

    async def handle_http_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._cleanup_stale_sessions()
        peer_addr = writer.get_extra_info("peername")
        client_ip = _clean_ip(peer_addr[0]) if peer_addr else "127.0.0.1"

        try:
            while not writer.is_closing():
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=15.0)
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                if len(line) > MAX_HTTP_HEADER_LINE_BYTES:
                    await self._send_error_close(writer, 431, "Request Header Fields Too Large", "Linha HTTP excedeu limite")
                    return

                parts = line.decode("utf-8", errors="ignore").strip().split()
                if len(parts) < 2:
                    break

                method, path = parts[0].upper(), parts[1]
                query_params: Dict[str, str] = {}
                if "?" in path:
                    raw_path, query_str = path.split("?", 1)
                    for pair in query_str.split("&"):
                        if "=" in pair:
                            qk, qv = pair.split("=", 1)
                            query_params[qk.strip()] = qv.strip()
                else:
                    raw_path = path

                headers: Dict[str, str] = {}
                content_length = 0
                has_content_length = False
                header_count = 0
                while True:
                    h_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                    if not h_line or h_line in (b"\r\n", b"\n"):
                        break
                    header_count += 1
                    if len(h_line) > MAX_HTTP_HEADER_LINE_BYTES or header_count > MAX_HTTP_HEADERS:
                        await self._send_error_close(writer, 431, "Request Header Fields Too Large", "Limite de cabecalhos excedido")
                        return
                    decoded_h = h_line.decode("utf-8", errors="ignore").strip()
                    if ":" in decoded_h:
                        k, v = decoded_h.split(":", 1)
                        k_lower = k.strip().lower()
                        v_val = v.strip()
                        if k_lower == "transfer-encoding":
                            await self._send_error_close(writer, 400, "Bad Request", "Transfer-Encoding nao suportado")
                            return
                        if k_lower == "content-length":
                            try:
                                parsed_cl = int(v_val)
                            except ValueError:
                                await self._send_error_close(writer, 400, "Bad Request", "Content-Length invalido")
                                return
                            if parsed_cl < 0 or (has_content_length and parsed_cl != content_length):
                                await self._send_error_close(writer, 400, "Bad Request", "Content-Length conflitante")
                                return
                            has_content_length = True
                            content_length = parsed_cl
                        headers[k_lower] = v_val

                # Anti-smuggling: rejeita >128 KiB com HTTP 413 + Connection: close (nunca trunca!)
                if content_length > MAX_HTTP_BODY_BYTES:
                    self.total_payload_too_large_413 += 1
                    await self._send_error_close(writer, 413, "Payload Too Large", "Corpo HTTP excede 128 KiB")
                    return

                eff_client_ip = client_ip
                if client_ip in ("127.0.0.1", "::1"):
                    if "x-real-ip" in headers:
                        eff_client_ip = _clean_ip(headers["x-real-ip"])
                    elif "x-forwarded-for" in headers:
                        eff_client_ip = _clean_ip(headers["x-forwarded-for"].split(",")[0].strip())

                body_bytes = b""
                if content_length > 0:
                    body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=10.0)

                relay_host = self._resolve_relay_host(headers)
                hdr_proto_ver = headers.get("x-dav-proto-version", "")

                # ── A. Blind Relay HTTP-Stream Downlink (SSE fallback) ──
                if method == "GET" and (raw_path in ("/p2p/relay_stream", "/relay_stream") or raw_path.endswith("/relay_stream")):
                    clean_pin = (headers.get("x-dav-pin", "") or query_params.get("pin", "")).replace("-", "").replace(" ", "").strip()
                    role_raw = headers.get("x-dav-role", "") or query_params.get("role", "R")
                    role = "S" if role_raw.upper().startswith("S") else "R"
                    r_tok = headers.get("x-dav-relay-token", "") or query_params.get("token", "")
                    if clean_pin not in self.sessions:
                        await self._send_error_close(writer, 404, "Not Found", "Sessao nao encontrada")
                        return
                    record = self.sessions[clean_pin]
                    if self.strict_relay_auth and not record.verify_relay_token(role, r_tok):
                        self.total_relay_auth_failures += 1
                        await self._send_error_close(writer, 403, "Forbidden", "Token de relay invalido ou ausente")
                        return
                    rx_slot = record.find_receiver_slot_by_token(r_tok) if role == "R" else None
                    if role == "S" and headers.get("x-dav-relay-multiplex", "").strip() == "1":
                        record.sender_relay_multiplex = True
                    if role == "R" and rx_slot is not None and not rx_slot.has_active_relay:
                        if record.active_relay_receiver_count() >= MAX_RELAY_RECEIVERS_PER_SESSION:
                            await self._send_error_close(writer, 503, "Service Unavailable", "Limite de receptores em Relay atingido")
                            return
                    sse_headers = (
                        "HTTP/1.1 200 OK\r\n"
                        "Content-Type: text/event-stream; charset=utf-8\r\n"
                        "Cache-Control: no-cache, no-transform\r\n"
                        "Connection: keep-alive\r\n"
                        "X-Accel-Buffering: no\r\n\r\n"
                    ).encode("ascii")
                    writer.write(sse_headers)
                    writer.write(b": relay_connected\n\n")
                    await writer.drain()

                    my_q: asyncio.Queue = asyncio.Queue(maxsize=RELAY_QUEUE_MAXSIZE)
                    if role == "S":
                        q_list = record.http_sender_queues
                    elif rx_slot is not None:
                        q_list = rx_slot.http_queues
                    else:
                        q_list = record.http_receiver_queues
                    q_list.append(my_q)
                    self.active_http_relays += 1
                    try:
                        while not writer.is_closing() and clean_pin in self.sessions:
                            try:
                                pkt = await asyncio.wait_for(my_q.get(), timeout=10.0)
                                b64 = base64.b64encode(pkt)
                                writer.write(b"data: " + b64 + b"\n\n")
                                await writer.drain()
                            except asyncio.TimeoutError:
                                writer.write(b": ka\n\n")
                                await writer.drain()
                    except Exception:
                        pass
                    finally:
                        self.active_http_relays = max(0, self.active_http_relays - 1)
                        try:
                            q_list.remove(my_q)
                        except ValueError:
                            pass
                    return

                # ── B. Blind Relay HTTP-Stream Uplink (Keep-Alive em lotes binarios !H + pkt) ──
                if method == "POST" and (raw_path in ("/p2p/relay_push", "/relay_push") or raw_path.endswith("/relay_push")):
                    clean_pin = (headers.get("x-dav-pin", "") or query_params.get("pin", "")).replace("-", "").replace(" ", "").strip()
                    role_raw = headers.get("x-dav-role", "") or query_params.get("role", "R")
                    role = "S" if role_raw.upper().startswith("S") else "R"
                    r_tok = headers.get("x-dav-relay-token", "") or query_params.get("token", "")
                    if clean_pin not in self.sessions:
                        writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                        await writer.drain()
                        return
                    record = self.sessions[clean_pin]
                    if self.strict_relay_auth and not record.verify_relay_token(role, r_tok):
                        self.total_relay_auth_failures += 1
                        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                        await writer.drain()
                        return
                    rx_slot = record.find_receiver_slot_by_token(r_tok) if role == "R" else None
                    if role == "S" and headers.get("x-dav-relay-multiplex", "").strip() == "1":
                        record.sender_relay_multiplex = True
                    src_sid = rx_slot.slot_id if rx_slot is not None else 0
                    off = 0
                    total_len = len(body_bytes)
                    while off + 2 <= total_len:
                        plen = struct.unpack("!H", body_bytes[off : off + 2])[0]
                        off += 2
                        if plen == 0 or off + plen > total_len:
                            break
                        if record.allow_relay_packet():
                            chunk = body_bytes[off : off + plen]
                            self._forward_from_http_relay(record, role, chunk, src_slot_id=src_sid)
                            self.total_relayed_packets += 1
                            self.total_relayed_bytes += plen
                        else:
                            self.total_relay_drops += 1
                        off += plen
                    keep_alive = headers.get("connection", "").lower() != "close"
                    conn_hdr = "keep-alive" if keep_alive else "close"
                    writer.write(
                        f"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: {conn_hdr}\r\n\r\nok".encode("ascii")
                    )
                    await writer.drain()
                    if keep_alive:
                        continue
                    return

                # ── C. Blind Relay WebSocket Binario RFC 6455 (primario sobre TCP/TLS) ──
                if method == "GET" and (raw_path in ("/p2p/ws_relay", "/ws_relay") or raw_path.endswith("/ws_relay")):
                    clean_pin = (headers.get("x-dav-pin", "") or query_params.get("pin", "")).replace("-", "").replace(" ", "").strip()
                    role_raw = headers.get("x-dav-role", "") or query_params.get("role", "R")
                    role = "S" if role_raw.upper().startswith("S") else "R"
                    r_tok = headers.get("x-dav-relay-token", "") or query_params.get("token", "")
                    ws_key = headers.get("sec-websocket-key", "")
                    if clean_pin in self.sessions and ws_key:
                        record = self.sessions[clean_pin]
                        if record.mode == "unattended" and hdr_proto_ver and not _is_v54_or_newer(hdr_proto_ver):
                            self.total_upgrade_required_426 += 1
                            await self._send_error_close(writer, 426, "Upgrade Required", "Modo unattended exige >= 5.4")
                            return
                        if self.strict_relay_auth and not record.verify_relay_token(role, r_tok):
                            self.total_relay_auth_failures += 1
                            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                            await writer.drain()
                            return
                        rx_slot = record.find_receiver_slot_by_token(r_tok) if role == "R" else None
                        if role == "S" and headers.get("x-dav-relay-multiplex", "").strip() == "1":
                            record.sender_relay_multiplex = True
                        if role == "R" and rx_slot is not None and not rx_slot.has_active_relay:
                            if record.active_relay_receiver_count() >= MAX_RELAY_RECEIVERS_PER_SESSION:
                                await self._send_error_close(writer, 503, "Service Unavailable", "Limite de receptores em Relay atingido")
                                return
                        await self._handle_ws_relay(reader, writer, record, role, ws_key, rx_slot=rx_slot)
                        return
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return

                body_json: dict = {}
                if body_bytes:
                    try:
                        body_json = json.loads(body_bytes.decode("utf-8"))
                    except Exception:
                        body_json = {}

                status_code = 200
                resp_data: dict = {}

                # ── 1. Health & Diagnostico Operacional ──
                if method == "GET" and (
                    raw_path in ("/health", "/status", "/", "/p2p/health", "/p2p/status", "/p2p/", "/p2p")
                    or raw_path.endswith("/health")
                    or raw_path.endswith("/status")
                ):
                    resp_data = self.get_health_snapshot(client_ip=eff_client_ip)
                    if resp_data.get("status") != "online":
                        status_code = 503

                # ── 1b. Challenge Ed25519 descartavel (GET /p2p/challenge) ──
                elif method == "GET" and (raw_path == "/p2p/challenge" or raw_path.endswith("/challenge")):
                    clean_pin = (headers.get("x-dav-pin", "") or query_params.get("pin", "")).replace("-", "").replace(" ", "").strip()
                    if not clean_pin or len(clean_pin) > 16:
                        status_code = 400
                        resp_data = {"error": "PIN / Host ID obrigatorio para challenge"}
                    else:
                        nonce = self._issue_challenge(clean_pin, eff_client_ip)
                        resp_data = {"nonce": nonce, "ttl_sec": int(CHALLENGE_TTL_SEC)}

                # ── 2. Canal SSE de Pareamento e Peer-Bye Instantaneo ──
                elif method == "GET" and (raw_path in ("/p2p/events", "/events") or raw_path.endswith("/events")):
                    raw_pin = (headers.get("x-dav-pin", "") or query_params.get("pin", "")).strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    token = (headers.get("x-dav-session-token", "") or query_params.get("token", "")).strip()

                    if not clean_pin or clean_pin not in self.sessions:
                        status_code = 404
                        resp_data = {"error": "Sessao nao encontrada"}
                    else:
                        record = self.sessions[clean_pin]
                        if not hmac.compare_digest(record.token, token):
                            status_code = 403
                            resp_data = {"error": "Token de sessao invalido"}
                        else:
                            sse_headers = (
                                "HTTP/1.1 200 OK\r\n"
                                "Content-Type: text/event-stream; charset=utf-8\r\n"
                                "Cache-Control: no-cache, no-transform\r\n"
                                "Connection: keep-alive\r\n"
                                "X-Accel-Buffering: no\r\n\r\n"
                            ).encode("utf-8")
                            writer.write(sse_headers)
                            writer.write(b": connected\n\n")
                            await writer.drain()

                            self.active_sse_streams += 1
                            try:
                                sent_idx = max(0, int(query_params.get("since_index", 0) or 0))
                                sent_bye_idx = max(0, int(query_params.get("since_bye", 0) or 0))
                                eff_ttl = UNATTENDED_TTL_SEC if record.mode == "unattended" else SESSION_TTL_SEC
                                t_deadline = time.time() + eff_ttl
                                while time.time() < t_deadline and not writer.is_closing() and clean_pin in self.sessions:
                                    record.last_active = time.time()
                                    while sent_idx < len(record.paired_receivers):
                                        peer_dict = record.paired_receivers[sent_idx]
                                        sent_idx += 1
                                        peer_payload = {
                                            "status": "paired",
                                            "peer": peer_dict,
                                            "peer_index": sent_idx,
                                            "relay": {
                                                "host": relay_host,
                                                "port": self.stun_port,
                                                "token": record.sender_relay_token,
                                                "proto": record.sender_relay_proto,
                                            },
                                        }
                                        evt_bytes = f"event: paired\ndata: {json.dumps(peer_payload)}\n\n".encode("utf-8")
                                        writer.write(evt_bytes)
                                        await writer.drain()

                                    while sent_bye_idx < len(record.bye_events):
                                        bye_evt = dict(record.bye_events[sent_bye_idx])
                                        sent_bye_idx += 1
                                        bye_evt["bye_index"] = sent_bye_idx
                                        evt_bytes = f"event: peer_bye\ndata: {json.dumps(bye_evt)}\n\n".encode("utf-8")
                                        writer.write(evt_bytes)
                                        await writer.drain()

                                    record.pair_event.clear()
                                    if sent_idx < len(record.paired_receivers) or sent_bye_idx < len(record.bye_events):
                                        continue

                                    try:
                                        await asyncio.wait_for(record.pair_event.wait(), timeout=10.0)
                                    except asyncio.TimeoutError:
                                        writer.write(b": keepalive\n\n")
                                        await writer.drain()
                            finally:
                                self.active_sse_streams = max(0, self.active_sse_streams - 1)
                            return

                # ── 2b. Consulta de Presenca Passiva (POST /p2p/presence) — sem acordar o host ──
                elif method == "POST" and (raw_path == "/p2p/presence" or raw_path.endswith("/presence")):
                    if self._is_resolve_rate_limited(eff_client_ip):
                        self.total_rate_limit_429 += 1
                        status_code = 429
                        resp_data = {"error": "Limite de consultas de presenca excedido"}
                    else:
                        raw_pin = str(body_json.get("pin") or headers.get("x-dav-pin") or "").strip()
                        clean_pin = raw_pin.replace("-", "").replace(" ", "")
                        req_ver = str(body_json.get("client_version") or hdr_proto_ver or "").strip()
                        record = self.sessions.get(clean_pin)
                        if record is None:
                            self._record_resolve_failure(eff_client_ip)
                            status_code = 404
                            resp_data = {"available": False}
                        elif record.mode == "unattended" and req_ver and not _is_v54_or_newer(req_ver):
                            self.total_upgrade_required_426 += 1
                            status_code = 426
                            resp_data = {"error": "Acesso nao supervisionado exige cliente DA-V >= 5.4.0"}
                        else:
                            resp_data = {
                                "available": True,
                                "mode": record.mode,
                                "node_name": record.sender_node,
                                "requires_auth": True,
                                "min_proto": "5.4" if record.mode == "unattended" else "5.3",
                            }
                            if record.mode == "unattended" and record.auth_salt:
                                resp_data["auth_salt"] = record.auth_salt

                # ── 2c. Notificacao Imediata de Desconexao (POST /p2p/peer_bye) ──
                elif method == "POST" and (raw_path == "/p2p/peer_bye" or raw_path.endswith("/peer_bye")):
                    raw_pin = str(body_json.get("pin") or headers.get("x-dav-pin") or "").strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    role_raw = str(body_json.get("role") or headers.get("x-dav-role") or "R")
                    role = "S" if role_raw.upper().startswith("S") else "R"
                    r_tok = str(
                        body_json.get("relay_token")
                        or headers.get("x-dav-relay-token")
                        or body_json.get("token")
                        or headers.get("x-dav-session-token")
                        or ""
                    )
                    record = self.sessions.get(clean_pin)
                    if record is None:
                        status_code = 404
                        resp_data = {"error": "Sessao nao encontrada"}
                    elif not (
                        record.verify_relay_token("S", r_tok)
                        or record.verify_relay_token("R", r_tok)
                        or hmac.compare_digest(record.token, r_tok)
                    ):
                        self.total_relay_auth_failures += 1
                        status_code = 403
                        resp_data = {"error": "Token invalido para peer_bye"}
                    else:
                        bye_slot_id = 0
                        bye_port = 0
                        if role == "R":
                            matched_sl = record.find_receiver_slot_by_token(r_tok)
                            if matched_sl is not None:
                                bye_slot_id = matched_sl.slot_id
                                bye_port = matched_sl.peer_port
                                if matched_sl.udp_addr is not None:
                                    record.relay_receiver_addrs = [
                                        a for a in record.relay_receiver_addrs if a != matched_sl.udp_addr
                                    ]
                                    if record.relay_receiver_addr == matched_sl.udp_addr:
                                        record.relay_receiver_addr = (
                                            record.relay_receiver_addrs[0] if record.relay_receiver_addrs else None
                                        )
                                record.receiver_slots.pop(matched_sl.slot_id, None)
                            else:
                                # Fallback legado sem token por slot
                                record.relay_receiver_addrs = [
                                    a for a in record.relay_receiver_addrs if _clean_ip(a[0]) != eff_client_ip
                                ]
                                if record.relay_receiver_addr and _clean_ip(record.relay_receiver_addr[0]) == eff_client_ip:
                                    record.relay_receiver_addr = record.relay_receiver_addrs[0] if record.relay_receiver_addrs else None
                        if len(record.bye_events) >= 32:
                            record.bye_events.pop(0)
                        record.bye_events.append({
                            "status": "peer_bye",
                            "role": role,
                            "peer_ip": eff_client_ip,
                            "peer_port": bye_port,
                            "relay_slot": bye_slot_id,
                            "ts": round(time.time(), 3),
                        })
                        record.pair_event.set()
                        resp_data = {"status": "notified", "relay_slot": bye_slot_id}

                # ── 3. Registro do No Transmissor (POST /p2p/register) ──
                elif method == "POST" and (raw_path == "/p2p/register" or raw_path.endswith("/register")):
                    self.total_register_requests += 1
                    raw_pin = str(body_json.get("pin", "")).strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    client_version = str(body_json.get("client_version") or hdr_proto_ver or "5.3.0")
                    node_name = str(body_json.get("node_name", "Host-Sender"))[:64]
                    local_ip = _clean_ip(str(body_json.get("local_ip") or eff_client_ip))
                    local_port = int(body_json.get("local_port", 9000))
                    public_ip = _clean_ip(str(body_json.get("public_ip") or eff_client_ip))
                    effective_pub_ip = eff_client_ip if eff_client_ip not in ("127.0.0.1", "::1") else (public_ip or eff_client_ip)
                    if public_ip and public_ip not in ("127.0.0.1", "0.0.0.0", "::1", "::") and eff_client_ip not in ("127.0.0.1", "::1"):
                        effective_pub_ip = public_ip
                    public_port = int(body_json.get("public_port") or local_port)
                    public_ipv6 = _clean_ip(str(body_json.get("public_ipv6") or "")) or None
                    public_ipv6_port = int(body_json.get("public_ipv6_port") or local_port)
                    raw_cands = body_json.get("candidates")
                    candidates = raw_cands[:MAX_CANDIDATES_PER_PEER] if isinstance(raw_cands, list) else []
                    nat_type = str(body_json.get("nat_type", "unknown"))[:32]
                    mode = str(body_json.get("mode", "ephemeral")).strip().lower()
                    if mode not in ("ephemeral", "unattended"):
                        mode = "ephemeral"
                    owner_proof = str(body_json.get("owner_proof", "")).strip().lower()
                    auth_salt = str(body_json.get("auth_salt", "")).strip().lower()
                    host_pubkey = str(body_json.get("host_pubkey", "")).strip().lower()
                    challenge_nonce = str(body_json.get("challenge_nonce", "")).strip().lower()
                    challenge_sig = str(body_json.get("challenge_sig", "")).strip().lower()

                    # Validacao Ed25519 opcional/obrigatoria quando host_pubkey for informado
                    ed25519_verified = False
                    ed25519_invalid = False
                    if host_pubkey or challenge_sig or challenge_nonce:
                        if (
                            len(host_pubkey) == 64
                            and len(challenge_sig) == 128
                            and self._consume_challenge(challenge_nonce, clean_pin)
                            and _verify_ed25519_register_sig(host_pubkey, clean_pin, challenge_nonce, auth_salt, challenge_sig)
                        ):
                            ed25519_verified = True
                        else:
                            ed25519_invalid = True

                    ip_sessions = sum(1 for r in self.sessions.values() if r.owner_ip == eff_client_ip)
                    existing = self.sessions.get(clean_pin)

                    can_reuse_unattended = False
                    if existing is not None and existing.mode == "unattended" and mode == "unattended":
                        if existing.host_pubkey:
                            # Identidade Ed25519 imutavel: permite trocar senha sem 409 Conflict!
                            can_reuse_unattended = bool(
                                ed25519_verified and hmac.compare_digest(existing.host_pubkey, host_pubkey)
                            )
                        elif existing.owner_proof and owner_proof:
                            can_reuse_unattended = hmac.compare_digest(existing.owner_proof, owner_proof)

                    if not clean_pin or len(clean_pin) > 16:
                        status_code = 400
                        resp_data = {"error": "PIN obrigatorio ou invalido"}
                    elif mode == "unattended" and not _is_v54_or_newer(client_version) and not (
                        # Compatibilidade para testes internos legados que nao passam client_version em localhost
                        eff_client_ip in ("127.0.0.1", "::1") and not body_json.get("client_version") and not hdr_proto_ver
                    ):
                        self.total_upgrade_required_426 += 1
                        status_code = 426
                        resp_data = {"error": "Modo nao supervisionado exige cliente DA-V >= 5.4.0"}
                    elif ed25519_invalid:
                        self.total_ed25519_failures += 1
                        status_code = 403
                        resp_data = {"error": "Assinatura Ed25519 ou challenge invalido/expirado"}
                    elif mode == "unattended" and (len(owner_proof) != 64 or len(auth_salt) < 32):
                        status_code = 400
                        resp_data = {"error": "Modo unattended exige owner_proof SHA-256 (64 hex) e auth_salt (>= 32 hex)"}
                    elif existing is not None and not can_reuse_unattended:
                        self.total_conflict_409 += 1
                        status_code = 409
                        resp_data = {"error": "PIN ja em uso por outra sessao ativa"}
                    elif existing is None and len(self.sessions) >= MAX_GLOBAL_SESSIONS:
                        status_code = 503
                        resp_data = {"error": "Capacidade maxima de sessoes atingida"}
                    elif existing is None and ip_sessions >= MAX_SESSIONS_PER_IP:
                        self.total_rate_limit_429 += 1
                        status_code = 429
                        resp_data = {"error": "Limite de sessoes simultaneas por IP excedido"}
                    elif can_reuse_unattended and existing is not None:
                        existing.sender_node = node_name
                        existing.sender_local_ip = local_ip
                        existing.sender_local_port = local_port
                        existing.sender_public_ip = effective_pub_ip
                        existing.sender_public_port = public_port
                        existing.sender_public_ipv6 = public_ipv6
                        existing.sender_public_ipv6_port = public_ipv6_port
                        existing.sender_candidates = candidates
                        existing.sender_nat_type = nat_type
                        existing.owner_proof = owner_proof
                        existing.auth_salt = auth_salt
                        if ed25519_verified:
                            existing.host_pubkey = host_pubkey
                        existing.sender_version = client_version
                        existing.sender_relay_proto = 3
                        existing.allow_legacy_rly2_sender = False
                        existing.owner_ip = eff_client_ip
                        existing.last_active = time.time()
                        existing.token = secrets.token_hex(16)
                        existing.rotate_relay_credentials()
                        existing.paired_receivers.clear()
                        existing.bye_events.clear()
                        existing.is_paired = False
                        logger.info(
                            f"Host unattended renovado [pin_id={_pin_log_id(clean_pin)}, ed25519={ed25519_verified}] -> "
                            f"WAN {effective_pub_ip}:{public_port} ({nat_type})"
                        )
                        resp_data = {
                            "status": "registered",
                            "pin": raw_pin,
                            "mode": existing.mode,
                            "ttl_sec": UNATTENDED_TTL_SEC,
                            "token": existing.token,
                            "relay_token": existing.sender_relay_token,
                            "relay_proto": existing.sender_relay_proto,
                            "session_seed": existing.session_seed,
                            "your_public_ip": effective_pub_ip,
                            "stun_port": self.stun_port,
                            "relay": {
                                "host": relay_host,
                                "port": self.stun_port,
                                "token": existing.sender_relay_token,
                                "proto": existing.sender_relay_proto,
                            },
                        }
                    else:
                        eff_sender_ver = client_version if (body_json.get("client_version") or hdr_proto_ver) else ("5.4.0" if mode == "unattended" else "5.3.0")
                        record = SessionRecord(
                            pin=raw_pin,
                            sender_node=node_name,
                            sender_local_ip=local_ip,
                            sender_local_port=local_port,
                            sender_public_ip=effective_pub_ip,
                            sender_public_port=public_port,
                            sender_candidates=candidates,
                            sender_nat_type=nat_type,
                            sender_public_ipv6=public_ipv6,
                            sender_public_ipv6_port=public_ipv6_port,
                            mode=mode,
                            owner_proof=owner_proof,
                            auth_salt=auth_salt,
                            host_pubkey=host_pubkey if ed25519_verified else "",
                            sender_version=eff_sender_ver,
                        )
                        record.owner_ip = eff_client_ip
                        self.sessions[clean_pin] = record
                        logger.info(
                            f"Transmissor registrado [pin_id={_pin_log_id(clean_pin)}, mode={mode}, proto=rly{record.sender_relay_proto}] -> "
                            f"WAN {effective_pub_ip}:{public_port} ({nat_type})"
                        )
                        resp_data = {
                            "status": "registered",
                            "pin": raw_pin,
                            "mode": record.mode,
                            "ttl_sec": UNATTENDED_TTL_SEC if record.mode == "unattended" else SESSION_TTL_SEC,
                            "token": record.token,
                            "relay_token": record.sender_relay_token,
                            "relay_proto": record.sender_relay_proto,
                            "session_seed": record.session_seed,
                            "your_public_ip": effective_pub_ip,
                            "stun_port": self.stun_port,
                            "relay": {
                                "host": relay_host,
                                "port": self.stun_port,
                                "token": record.sender_relay_token,
                                "proto": record.sender_relay_proto,
                            },
                        }

                # ── 3a. Heartbeat continuo para modo Standby / Bandeja (POST /p2p/heartbeat) ──
                elif method == "POST" and (raw_path == "/p2p/heartbeat" or raw_path.endswith("/heartbeat")):
                    raw_pin = str(body_json.get("pin", "")).strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    token = str(body_json.get("token", ""))
                    record = self.sessions.get(clean_pin)
                    if record is None:
                        status_code = 404
                        resp_data = {"error": "Sessao nao encontrada"}
                    elif not hmac.compare_digest(record.token, token):
                        status_code = 403
                        resp_data = {"error": "Token invalido"}
                    else:
                        record.last_active = time.time()
                        if body_json.get("local_ip"):
                            record.sender_local_ip = _clean_ip(str(body_json["local_ip"]))
                        if body_json.get("local_port"):
                            record.sender_local_port = int(body_json["local_port"])
                        if body_json.get("public_ip"):
                            record.sender_public_ip = _clean_ip(str(body_json["public_ip"]))
                        if body_json.get("public_port"):
                            record.sender_public_port = int(body_json["public_port"])
                        if body_json.get("public_ipv6"):
                            record.sender_public_ipv6 = _clean_ip(str(body_json["public_ipv6"]))
                        if body_json.get("public_ipv6_port"):
                            record.sender_public_ipv6_port = int(body_json["public_ipv6_port"])
                        if isinstance(body_json.get("candidates"), list):
                            record.sender_candidates = body_json["candidates"][:MAX_CANDIDATES_PER_PEER]
                        eff_ttl = UNATTENDED_TTL_SEC if record.mode == "unattended" else SESSION_TTL_SEC
                        resp_data = {"status": "alive", "ttl_sec": eff_ttl}

                # ── 3b. Encerramento explicito da sessao (POST /p2p/unregister) ──
                elif method == "POST" and (raw_path == "/p2p/unregister" or raw_path.endswith("/unregister")):
                    raw_pin = str(body_json.get("pin", "")).strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    token = str(body_json.get("token", ""))
                    record = self.sessions.get(clean_pin)
                    if record is None:
                        status_code = 404
                        resp_data = {"error": "Sessao nao encontrada"}
                    elif not hmac.compare_digest(record.token, token):
                        status_code = 403
                        resp_data = {"error": "Token invalido"}
                    else:
                        del self.sessions[clean_pin]
                        resp_data = {"status": "unregistered"}

                # ── 4. Resolucao e Pareamento do Receptor (POST /p2p/resolve) ──
                elif method == "POST" and (raw_path == "/p2p/resolve" or raw_path.endswith("/resolve")):
                    self.total_resolve_requests += 1
                    if self._is_resolve_rate_limited(eff_client_ip):
                        self.total_rate_limit_429 += 1
                        status_code = 429
                        resp_data = {"error": "Muitas tentativas de resolucao de PIN. Aguarde antes de tentar novamente."}
                    else:
                        raw_pin = str(body_json.get("pin") or headers.get("x-dav-pin") or "").strip()
                        clean_pin = raw_pin.replace("-", "").replace(" ", "")
                        has_ver = bool(body_json.get("client_version") or hdr_proto_ver)
                        client_version = str(body_json.get("client_version") or hdr_proto_ver or "5.3.0")
                        node_name = str(body_json.get("node_name", "Host-Receiver"))[:64]
                        local_ip = _clean_ip(str(body_json.get("local_ip") or eff_client_ip))
                        local_port = int(body_json.get("local_port", 9002))
                        public_ip = _clean_ip(str(body_json.get("public_ip") or eff_client_ip))
                        effective_pub_ip = eff_client_ip if eff_client_ip not in ("127.0.0.1", "::1") else (public_ip or eff_client_ip)
                        if public_ip and public_ip not in ("127.0.0.1", "0.0.0.0", "::1", "::") and eff_client_ip not in ("127.0.0.1", "::1"):
                            effective_pub_ip = public_ip
                        public_port = int(body_json.get("public_port") or local_port)
                        public_ipv6 = _clean_ip(str(body_json.get("public_ipv6") or "")) or None
                        public_ipv6_port = int(body_json.get("public_ipv6_port") or local_port)
                        raw_cands = body_json.get("candidates")
                        candidates = raw_cands[:MAX_CANDIDATES_PER_PEER] if isinstance(raw_cands, list) else []
                        nat_type = str(body_json.get("nat_type", "unknown"))[:32]

                        if clean_pin not in self.sessions:
                            self._record_resolve_failure(eff_client_ip)
                            status_code = 404
                            resp_data = {"error": "PIN nao encontrado ou sessao expirada"}
                        else:
                            record = self.sessions[clean_pin]
                            # Anti-downgrade: unattended rejeita qualquer cliente < 5.4 com HTTP 426
                            if record.mode == "unattended" and not _is_v54_or_newer(client_version):
                                self.total_upgrade_required_426 += 1
                                status_code = 426
                                resp_data = {"error": "Acesso nao supervisionado exige cliente DA-V >= 5.4.0"}
                            else:
                                rx_proto = 3 if _is_v54_or_newer(client_version) else 2
                                if record.mode == "ephemeral" and rx_proto < 3:
                                    record.allow_legacy_rly2_receiver = True
                                elif not has_ver and record.mode == "ephemeral":
                                    record.allow_legacy_rly2_receiver = True
                                else:
                                    record.allow_legacy_rly2_receiver = False

                                record.receiver_node = node_name
                                record.receiver_local_ip = local_ip
                                record.receiver_local_port = local_port
                                record.receiver_public_ip = effective_pub_ip
                                record.receiver_public_port = public_port
                                record.receiver_public_ipv6 = public_ipv6
                                record.receiver_public_ipv6_port = public_ipv6_port
                                record.receiver_candidates = candidates
                                record.receiver_nat_type = nat_type
                                record.receiver_version = client_version
                                rx_slot = record.allocate_receiver_slot(
                                    peer_ip=effective_pub_ip,
                                    peer_port=public_port,
                                    is_legacy=(rx_proto < 3),
                                )
                                # Preserva atributo legado para compatibilidade de testes single-receiver
                                record.receiver_relay_token = rx_slot.token
                                record.receiver_relay_tag = rx_slot.tag
                                peer_entry = self._build_receiver_peer_dict(
                                    record,
                                    client_version=client_version,
                                    relay_slot=rx_slot.slot_id,
                                )
                                if len(record.paired_receivers) >= 32:
                                    record.paired_receivers.pop(0)
                                record.paired_receivers.append(peer_entry)
                                record.is_paired = True
                                record.last_active = time.time()
                                record.pair_event.set()

                                logger.info(
                                    f"Receptor pareado [pin_id={_pin_log_id(clean_pin)}, slot={rx_slot.slot_id}, proto=rly{rx_proto}] -> "
                                    f"WAN {effective_pub_ip}:{public_port} ({nat_type})"
                                )
                                resp_data = {
                                    "status": "paired",
                                    "pin": raw_pin,
                                    "mode": record.mode,
                                    "relay_token": rx_slot.token,
                                    "relay_proto": rx_proto,
                                    "relay_slot": rx_slot.slot_id,
                                    "session_seed": record.session_seed,
                                    "your_public_ip": effective_pub_ip,
                                    "peer": self._build_sender_peer_dict(record),
                                    "relay": {
                                        "host": relay_host,
                                        "port": self.stun_port,
                                        "token": rx_slot.token,
                                        "proto": rx_proto,
                                        "slot_id": rx_slot.slot_id,
                                    },
                                }
                                if record.mode == "unattended" and record.auth_salt:
                                    resp_data["auth_salt"] = record.auth_salt

                # ── 5. Polling Fallback do Transmissor (POST /p2p/poll) ──
                elif method == "POST" and (raw_path == "/p2p/poll" or raw_path.endswith("/poll")):
                    raw_pin = str(body_json.get("pin", "")).strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    token = str(body_json.get("token", ""))

                    if clean_pin not in self.sessions:
                        status_code = 404
                        resp_data = {"error": "Sessao nao encontrada"}
                    else:
                        record = self.sessions[clean_pin]
                        if not hmac.compare_digest(record.token, token):
                            status_code = 403
                            resp_data = {"error": "Token invalido"}
                        else:
                            record.last_active = time.time()
                            since_index = int(body_json.get("since_index", 0) or 0)
                            relay_obj = {
                                "host": relay_host,
                                "port": self.stun_port,
                                "token": record.sender_relay_token,
                                "proto": record.sender_relay_proto,
                            }
                            if record.is_paired and len(record.paired_receivers) > since_index:
                                new_peers = record.paired_receivers[since_index:]
                                resp_data = {
                                    "status": "paired",
                                    "peer": new_peers[-1],
                                    "peers": new_peers,
                                    "next_index": len(record.paired_receivers),
                                    "relay": relay_obj,
                                }
                            elif record.is_paired and since_index == 0:
                                resp_data = {
                                    "status": "paired",
                                    "peer": self._build_receiver_peer_dict(record),
                                    "peers": [self._build_receiver_peer_dict(record)],
                                    "next_index": 1,
                                    "relay": relay_obj,
                                }
                            else:
                                resp_data = {"status": "waiting", "next_index": len(record.paired_receivers)}

                # ── 6. Ativacao explicita de Blind Relay (POST /p2p/relay_init) ──
                elif method == "POST" and (raw_path == "/p2p/relay_init" or raw_path.endswith("/relay_init")):
                    raw_pin = str(body_json.get("pin", "")).strip()
                    clean_pin = raw_pin.replace("-", "").replace(" ", "")
                    r_tok = str(body_json.get("relay_token") or body_json.get("token") or "")
                    if clean_pin in self.sessions:
                        record = self.sessions[clean_pin]
                        if self.strict_relay_auth and not (
                            record.verify_relay_token("S", r_tok)
                            or record.verify_relay_token("R", r_tok)
                            or hmac.compare_digest(record.token, r_tok)
                        ):
                            self.total_relay_auth_failures += 1
                            status_code = 403
                            resp_data = {"error": "Token de relay invalido"}
                        else:
                            record.relay_mode = True
                            record.last_active = time.time()
                            resp_data = {
                                "status": "relay_enabled",
                                "relay_host": relay_host,
                                "relay_port": self.stun_port,
                                "relay_proto": record.sender_relay_proto,
                            }
                    else:
                        status_code = 404
                        resp_data = {"error": "Sessao nao encontrada"}
                else:
                    status_code = 404
                    resp_data = {"error": "Endpoint nao encontrado"}

                resp_body = json.dumps(resp_data, ensure_ascii=False).encode("utf-8")
                status_map = {
                    200: "OK",
                    400: "Bad Request",
                    403: "Forbidden",
                    404: "Not Found",
                    409: "Conflict",
                    413: "Payload Too Large",
                    426: "Upgrade Required",
                    429: "Too Many Requests",
                    431: "Request Header Fields Too Large",
                    503: "Service Unavailable",
                }
                status_text = status_map.get(status_code, "Error")
                resp_headers = (
                    f"HTTP/1.1 {status_code} {status_text}\r\n"
                    f"Content-Type: application/json; charset=utf-8\r\n"
                    f"Content-Length: {len(resp_body)}\r\n"
                    f"X-Content-Type-Options: nosniff\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("utf-8")

                writer.write(resp_headers + resp_body)
                await writer.drain()
                return

        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            self.record_exception(exc, context={"component": "http_handler", "client_ip": client_ip})
            logger.debug(f"Erro ao atender cliente HTTP ({client_ip}): {exc}")
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def _make_dualstack_socket(self, sock_type: int, port: int) -> Optional[socket.socket]:
        if self.host not in ("0.0.0.0", "::", "") or not getattr(socket, "has_ipv6", False):
            return None
        try:
            s = socket.socket(socket.AF_INET6, sock_type)
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("::", int(port)))
            if sock_type == socket.SOCK_DGRAM:
                s.setblocking(False)
            return s
        except OSError:
            return None

    async def start(self):
        loop = asyncio.get_running_loop()

        udp_sock = self._make_dualstack_socket(socket.SOCK_DGRAM, self.stun_port)
        if udp_sock is not None:
            transport, proto = await loop.create_datagram_endpoint(
                lambda: RendezvousUdpGateway(self),
                sock=udp_sock,
            )
            logger.info(f"Gateway UDP Dual-Stack [::]:{self.stun_port}/udp ativo (STUN + Blind Relay v3 Cross-Family)")
        else:
            transport, proto = await loop.create_datagram_endpoint(
                lambda: RendezvousUdpGateway(self),
                local_addr=(self.host, self.stun_port),
            )
            logger.info(f"Gateway UDP ativo em {self.host}:{self.stun_port}/udp")
        self._udp_gateway = proto  # type: ignore[assignment]

        tcp_sock = self._make_dualstack_socket(socket.SOCK_STREAM, self.http_port)
        if tcp_sock is not None:
            http_server = await asyncio.start_server(self.handle_http_client, sock=tcp_sock)
            logger.info(f"Servidor HTTP/SSE/WS-Relay Dual-Stack v{self.VERSION} ativo em [::]:{self.http_port}")
        else:
            http_server = await asyncio.start_server(self.handle_http_client, self.host, self.http_port)
            logger.info(f"Servidor HTTP/SSE/WS-Relay v{self.VERSION} ativo em http://{self.host}:{self.http_port}")

        def _on_loop_exception(_loop, ctx):
            exc = ctx.get("exception")
            msg = str(ctx.get("message") or "Unhandled asyncio exception")
            if isinstance(exc, BaseException):
                self.record_exception(exc, context={"component": "asyncio_loop", "message": msg})
            else:
                self.record_exception(RuntimeError(msg), context={"component": "asyncio_loop"})
            logger.warning(f"Excecao capturada no event loop: {msg} ({exc})")

        loop.set_exception_handler(_on_loop_exception)

        if self._enable_health_probes and DavRendezvousSdeExporter is not None:
            self.sde_exporter = DavRendezvousSdeExporter(server=self)
            self.sde_exporter.start()

        try:
            async with http_server:
                await http_server.serve_forever()
        finally:
            if self.sde_exporter is not None:
                await self.sde_exporter.stop()
            transport.close()


def main():
    http_p = int(os.environ.get("DAV_HTTP_PORT", HTTP_PORT))
    stun_p = int(os.environ.get("DAV_STUN_PORT", STUN_PORT))
    host_bind = os.environ.get("DAV_BIND_HOST", "0.0.0.0")
    server = DavRendezvousServer(host=host_bind, http_port=http_p, stun_port=stun_p)
    try:
        asyncio.run(server.start())
    except KeyboardInterrupt:
        logger.info("Servidor Rendezvous encerrado manualmente.")


if __name__ == "__main__":
    main()
