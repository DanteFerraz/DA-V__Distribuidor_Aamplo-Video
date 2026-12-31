# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Handshake PAKE (CPace-X25519) e Criptografia Autenticada ChaCha20-Poly1305 — DA-V
Autor: Dante Ferraz (MonoTech)

Substitui a derivacao estatica direta por PIN por troca efemera autenticada por senha
(CPace sobre Curve25519 / X25519 + HKDF-SHA256 + confirmacao mutua HMAC + AEAD RFC 8439
com cabecalho de 32 bytes autenticado como AAD e janela anti-replay de 64 pacotes).
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import os
import secrets
import struct
import threading
import time
from typing import Dict, List, Optional, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC_PAKE_SYN = b"DAV_P2P_SYN2"     # 12B magic + 4B proto tag + 1B role + 16B nonce + 32B share = 65B (+16B cookie = 81B)
MAGIC_PAKE_ACK = b"DAV_P2P_ACK2"     # + 16B confirm_mac = 81B
MAGIC_PAKE_COOKIE = b"DAV_P2P_CK01"  # 12B magic + 16B client_nonce + 16B stateless cookie = 44B
MAGIC_PAKE_REJECT = b"DAV_P2P_REJ1"  # 12B magic + 16B client_nonce + 1B reason_code = 29B
PAKE_PROTOCOL_TAG = b"DAV5"          # Tag constante de protocolo (0 bits derivados do PIN -> elimina ataque offline)

PAKE_REJECT_AUTH_FAILED = 1
PAKE_REJECT_LOCKED_OUT = 2

REKEY_MAX_PACKETS = 1 << 26          # 67.108.864 pacotes por epoca (longe do limite 2^32)
REKEY_MAX_AGE_SEC = 1800.0           # 30 minutos por epoca
REKEY_GRACE_SEC = 5.0                # Janela de coexistencia na recepcao durante virada de epoca

_CURVE25519_P = (1 << 255) - 19
_CURVE25519_A = 486662
_ALL_ZERO_32 = b"\x00" * 32
_SAS_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def generate_secure_pin() -> str:
    """Gera PIN de 6 digitos no formato XXX-XXX usando CSPRNG (`secrets`)."""
    p1 = 100 + secrets.randbelow(900)
    p2 = 100 + secrets.randbelow(900)
    return f"{p1:03d}-{p2:03d}"


def normalize_pin_str(pin: str) -> str:
    return str(pin or "").replace("-", "").replace(" ", "").strip()


def pin_tag(_pin: str = "") -> bytes:
    """
    Tag constante de protocolo de 4 bytes no cabecalho PAKE.
    Nunca deriva bits do PIN para impedir quebra offline por dicionario (CRIT-02).
    """
    return PAKE_PROTOCOL_TAG


def _format_sas_code(sas_bytes: bytes) -> str:
    """Formata 6 caracteres legiveis (XXX-XXX) a partir de bytes derivados via HKDF."""
    chars = [_SAS_ALPHABET[b % len(_SAS_ALPHABET)] for b in sas_bytes[:6]]
    return f"{''.join(chars[:3])}-{''.join(chars[3:6])}"


def build_pake_reject(client_nonce: bytes, reason_code: int = PAKE_REJECT_AUTH_FAILED) -> bytes:
    """Constroi notificacao compacta (29B, anti-amplificacao) vinculada ao `client_nonce` rejeitado."""
    nonce16 = bytes(client_nonce[:16]).ljust(16, b"\x00")
    return MAGIC_PAKE_REJECT + nonce16 + bytes([int(reason_code) & 0xFF])


def parse_pake_reject(data: bytes) -> Optional[Tuple[bytes, int]]:
    """Decodifica pacote `DAV_P2P_REJ1` em `(client_nonce_16b, reason_code)`."""
    if not data or len(data) != 29 or not data.startswith(MAGIC_PAKE_REJECT):
        return None
    return data[12:28], int(data[28])


class PakeRateLimiter:
    """Limitador deslizante de falhas PAKE e blocklist temporaria por IP."""

    def __init__(
        self,
        max_failures: int = 5,
        window_sec: float = 60.0,
        lockout_sec: float = 300.0,
    ):
        self._max_failures = max(1, int(max_failures))
        self._window_sec = max(5.0, float(window_sec))
        self._lockout_sec = max(10.0, float(lockout_sec))
        self._failures: Dict[str, List[float]] = {}
        self._blocked_until: Dict[str, float] = {}
        self._lock = threading.Lock()

    def is_blocked(self, ip: str, now_mono: Optional[float] = None) -> bool:
        if not ip:
            return False
        now = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            until = self._blocked_until.get(ip, 0.0)
            if until > now:
                return True
            if until > 0.0:
                self._blocked_until.pop(ip, None)
            return False

    def block_ip(self, ip: str, duration_sec: Optional[float] = None, now_mono: Optional[float] = None) -> None:
        if not ip:
            return
        now = now_mono if now_mono is not None else time.monotonic()
        dur = self._lockout_sec if duration_sec is None else max(1.0, float(duration_sec))
        with self._lock:
            self._blocked_until[ip] = max(self._blocked_until.get(ip, 0.0), now + dur)

    def record_failure(self, ip: str, now_mono: Optional[float] = None) -> bool:
        """Registra falha de autenticacao para `ip`. Retorna True se disparou lockout."""
        if not ip:
            return False
        now = now_mono if now_mono is not None else time.monotonic()
        cutoff = now - self._window_sec
        with self._lock:
            hist = [ts for ts in self._failures.get(ip, []) if ts >= cutoff]
            hist.append(now)
            self._failures[ip] = hist
            if len(hist) >= self._max_failures:
                self._blocked_until[ip] = now + self._lockout_sec
                self._failures.pop(ip, None)
                return True
            return False

    def reset_ip(self, ip: str) -> None:
        if not ip:
            return
        with self._lock:
            self._failures.pop(ip, None)
            self._blocked_until.pop(ip, None)


class StatelessCookieManager:
    """
    Protecao anti-DoS e anti-amplificacao pre-X25519 (inspirada no WireGuard Cookie):
    gera e valida cookies HMAC-SHA256 rotativos (120s) vinculados a `(ip, porta, client_nonce)`
    sem armazenar estado por atacante nem executar multiplicacao escalar Curve25519.
    """

    def __init__(
        self,
        rotation_sec: float = 120.0,
        burst_threshold_per_10s: int = 4,
        always_require: bool = False,
    ):
        self._rotation_sec = max(15.0, float(rotation_sec))
        self._burst_threshold = max(1, int(burst_threshold_per_10s))
        self._always_require = bool(always_require)
        self._cur_secret = secrets.token_bytes(32)
        self._prev_secret = self._cur_secret
        self._last_rot = time.monotonic()
        self._ip_hits: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def _maybe_rotate_locked(self, now: float) -> None:
        if (now - self._last_rot) >= self._rotation_sec:
            self._prev_secret = self._cur_secret
            self._cur_secret = secrets.token_bytes(32)
            self._last_rot = now

    @staticmethod
    def _compute(secret: bytes, ip: str, port: int, client_nonce: bytes) -> bytes:
        msg = f"DAV-CK-V1|{ip}|{int(port)}|".encode("utf-8") + bytes(client_nonce[:16])
        return hmac.new(secret, msg, hashlib.sha256).digest()[:16]

    def should_challenge(self, ip: str, now_mono: Optional[float] = None) -> bool:
        if self._always_require:
            return True
        if not ip:
            return False
        now = now_mono if now_mono is not None else time.monotonic()
        cutoff = now - 10.0
        with self._lock:
            hist = [t for t in self._ip_hits.get(ip, []) if t >= cutoff]
            hist.append(now)
            if len(self._ip_hits) > 2048:
                self._ip_hits.clear()
            self._ip_hits[ip] = hist
            return len(hist) > self._burst_threshold

    def build_cookie_challenge(self, ip: str, port: int, client_nonce: bytes) -> bytes:
        now = time.monotonic()
        with self._lock:
            self._maybe_rotate_locked(now)
            cookie = self._compute(self._cur_secret, ip, port, client_nonce)
        return MAGIC_PAKE_COOKIE + bytes(client_nonce[:16]) + cookie

    def verify_cookie(self, ip: str, port: int, client_nonce: bytes, cookie: bytes) -> bool:
        if not cookie or len(cookie) != 16 or len(client_nonce) != 16:
            return False
        now = time.monotonic()
        with self._lock:
            self._maybe_rotate_locked(now)
            s_cur, s_prev = self._cur_secret, self._prev_secret
        c1 = self._compute(s_cur, ip, port, client_nonce)
        if hmac.compare_digest(cookie, c1):
            return True
        if s_prev != s_cur:
            c2 = self._compute(s_prev, ip, port, client_nonce)
            return hmac.compare_digest(cookie, c2)
        return False

    @staticmethod
    def parse_cookie_challenge(data: bytes) -> Optional[Tuple[bytes, bytes]]:
        if not data or len(data) != 44 or not data.startswith(MAGIC_PAKE_COOKIE):
            return None
        return data[12:28], data[28:44]


def map_pin_to_curve25519_u(pin: str) -> bytes:
    """
    Mapeia o PIN para uma coordenada u valida no subgrupo de ordem prima do Curve25519
    (o cofactor 8 e eliminado na multiplicacao pelo escalar clamped do X25519 RFC 7748).
    """
    clean = normalize_pin_str(pin)
    for ctr in range(256):
        digest = hashlib.sha512(f"DAV-CPACE-CURVE25519-v5|{clean}|{ctr}".encode("utf-8")).digest()
        u = int.from_bytes(digest[:32], "little") & ((1 << 255) - 1)
        if u <= 1:
            continue
        rhs = (pow(u, 3, _CURVE25519_P) + _CURVE25519_A * pow(u, 2, _CURVE25519_P) + u) % _CURVE25519_P
        if pow(rhs, (_CURVE25519_P - 1) // 2, _CURVE25519_P) == 1:
            return u.to_bytes(32, "little")
    raise RuntimeError("Falha ao mapear PIN para ponto Curve25519.")


class ReplayWindow:
    """Janela deslizante anti-replay O(1) baseada em mascara de bits."""

    def __init__(self, size: int = 256):
        self._size = max(1, int(size))
        self._mask_all = (1 << self._size) - 1
        self._highest: Optional[int] = None
        self._bitmap: int = 0

    def check_and_update(self, seq_num: int) -> bool:
        if seq_num < 0:
            return False
        if self._highest is None:
            self._highest = seq_num
            self._bitmap = 1
            return True
        if seq_num > self._highest:
            shift = seq_num - self._highest
            if shift >= self._size:
                self._bitmap = 1
            else:
                self._bitmap = ((self._bitmap << shift) | 1) & self._mask_all
            self._highest = seq_num
            return True
        diff = self._highest - seq_num
        if diff >= self._size:
            return False
        bit = 1 << diff
        if self._bitmap & bit:
            return False
        self._bitmap |= bit
        return True


class _CipherEpoch:
    """Snapshot imutavel de uma epoca AEAD (lock-free no caminho critico TX)."""

    __slots__ = (
        "epoch_id",
        "enc",
        "dec",
        "enc_s0",
        "enc_s1",
        "enc_s2",
        "dec_s0",
        "dec_s1",
        "dec_s2",
        "created_mono",
        "replays",
        "replay_lock",
        "replay_window_size",
    )

    def __init__(
        self,
        epoch_id: int,
        enc_key: bytes,
        dec_key: bytes,
        enc_salt: bytes,
        dec_salt: bytes,
        replay_window_size: int = 1024,
    ):
        self.epoch_id = int(epoch_id) & 0xFF
        self.enc = ChaCha20Poly1305(enc_key)
        self.dec = ChaCha20Poly1305(dec_key)
        self.enc_s0, self.enc_s1, self.enc_s2 = struct.unpack("!III", enc_salt)
        self.dec_s0, self.dec_s1, self.dec_s2 = struct.unpack("!III", dec_salt)
        self.created_mono = time.monotonic()
        self.replay_window_size = int(replay_window_size)
        self.replays: Dict[int, ReplayWindow] = {
            0: ReplayWindow(size=replay_window_size),  # Video + FEC (1024 contra reordenacao Wi-Fi/WAN)
            2: ReplayWindow(size=256),                 # Audio
            3: ReplayWindow(size=256),                 # Control (SQP_ACK / HB / PLI / Rekey)
            4: ReplayWindow(size=512),                 # Remote Input (250 Hz + 2x transitions)
            5: ReplayWindow(size=256),                 # Workspace Channel (ARQ / Echo / PTY)
        }
        self.replay_lock = threading.Lock()

    def make_enc_nonce(self, ssrc: int, frame_id: int, seq_num: int, payload_type: int = 0) -> bytes:
        domain_ssrc = (ssrc ^ ((payload_type & 0xFF) << 24) ^ (self.epoch_id << 16)) & 0xFFFFFFFF
        return struct.pack(
            "!III",
            self.enc_s0 ^ domain_ssrc,
            self.enc_s1 ^ (frame_id & 0xFFFFFFFF),
            self.enc_s2 ^ (seq_num & 0xFFFFFFFF),
        )

    def make_dec_nonce(self, ssrc: int, frame_id: int, seq_num: int, payload_type: int = 0) -> bytes:
        domain_ssrc = (ssrc ^ ((payload_type & 0xFF) << 24) ^ (self.epoch_id << 16)) & 0xFFFFFFFF
        return struct.pack(
            "!III",
            self.dec_s0 ^ domain_ssrc,
            self.dec_s1 ^ (frame_id & 0xFFFFFFFF),
            self.dec_s2 ^ (seq_num & 0xFFFFFFFF),
        )


class PacketCipher:
    """
    Motor AEAD ChaCha20-Poly1305 (RFC 8439) com chaves direcionais derivadas via PAKE,
    epocas imutaveis lock-free (`_CipherEpoch`) para rotacao de chaves HKDF/X25519 sem
    reutilizacao de nonce, janela anti-replay de 1024 pacotes em Video/FEC e AAD de 32B.
    """

    def __init__(
        self,
        enc_key: bytes,
        dec_key: bytes,
        enc_salt: bytes,
        dec_salt: bytes,
        replay_window_size: int = 1024,
        chain_key: Optional[bytes] = None,
        role: str = "S",
    ):
        if len(enc_key) != 32 or len(dec_key) != 32:
            raise ValueError("As chaves AEAD devem ter exatamente 32 bytes.")
        if len(enc_salt) != 12 or len(dec_salt) != 12:
            raise ValueError("Os salts AEAD devem ter exatamente 12 bytes.")
        self._role = "S" if str(role).upper().startswith("S") else "R"
        self._replay_window_size = int(replay_window_size)
        self._chain_key: bytes = (
            bytes(chain_key)
            if (chain_key is not None and len(chain_key) == 32)
            else hashlib.sha256(b"DAV-CHAIN-INIT|" + enc_key + dec_key).digest()
        )
        ep0 = _CipherEpoch(0, enc_key, dec_key, enc_salt, dec_salt, replay_window_size=self._replay_window_size)
        self._tx_epoch: _CipherEpoch = ep0
        self._rx_epochs: Dict[int, Tuple[_CipherEpoch, float]] = {0: (ep0, 0.0)}
        self._tx_sealed_count: int = 0
        self._rekey_lock = threading.Lock()
        self._pending_rekey_priv: Optional[X25519PrivateKey] = None
        self._pending_rekey_epoch: Optional[int] = None
        self._pending_rekey_started: float = 0.0

        # Atributos legados mantidos para compatibilidade de inspecao
        self._enc = ep0.enc
        self._dec = ep0.dec
        self._lock = ep0.replay_lock

    @property
    def current_epoch_id(self) -> int:
        return self._tx_epoch.epoch_id

    def active_tx_epoch(self) -> _CipherEpoch:
        """Retorna snapshot imutavel da epoca TX atual (capturar uma vez por quadro)."""
        return self._tx_epoch

    def needs_rekey(
        self,
        now_mono: Optional[float] = None,
        max_packets: int = REKEY_MAX_PACKETS,
        max_age_sec: float = REKEY_MAX_AGE_SEC,
    ) -> bool:
        now = now_mono if now_mono is not None else time.monotonic()
        ep = self._tx_epoch
        if self._tx_sealed_count >= max_packets:
            return True
        if (now - ep.created_mono) >= max_age_sec:
            return True
        return False

    def create_rekey_offer(self) -> Tuple[int, bytes]:
        """Inicia oferta efemera X25519 para a proxima epoca `(next_epoch, pub_bytes_32)`."""
        with self._rekey_lock:
            next_ep = (self._tx_epoch.epoch_id + 1) & 0xFF
            priv = X25519PrivateKey.generate()
            pub_b = priv.public_key().public_bytes_raw()
            self._pending_rekey_priv = priv
            self._pending_rekey_epoch = next_ep
            self._pending_rekey_started = time.monotonic()
            return next_ep, pub_b

    def _derive_epoch_from_shared(self, next_ep: int, shared_z: bytes) -> _CipherEpoch:
        info = b"DAV-REKEY-v5.4|" + bytes([next_ep & 0xFF])
        okm = HKDF(
            algorithm=hashes.SHA256(),
            length=120,
            salt=self._chain_key,
            info=info,
        ).derive(shared_z)
        key_s2r = okm[0:32]
        key_r2s = okm[32:64]
        salt_s2r = okm[64:76]
        salt_r2s = okm[76:88]
        new_chain = okm[88:120]
        self._chain_key = new_chain
        if self._role == "S":
            return _CipherEpoch(next_ep, key_s2r, key_r2s, salt_s2r, salt_r2s, self._replay_window_size)
        return _CipherEpoch(next_ep, key_r2s, key_s2r, salt_r2s, salt_s2r, self._replay_window_size)

    def _install_new_epoch_locked(self, new_ep: _CipherEpoch, activate_tx: bool = True) -> None:
        now = time.monotonic()
        old_ep = self._tx_epoch
        # Mantem a epoca anterior viva por `REKEY_GRACE_SEC` na recepcao
        new_rx: Dict[int, Tuple[_CipherEpoch, float]] = {new_ep.epoch_id: (new_ep, 0.0)}
        if old_ep.epoch_id != new_ep.epoch_id:
            new_rx[old_ep.epoch_id] = (old_ep, now + REKEY_GRACE_SEC)
        self._rx_epochs = new_rx
        if activate_tx:
            self._tx_epoch = new_ep
            self._tx_sealed_count = 0
            self._enc = new_ep.enc
            self._dec = new_ep.dec

    def accept_rekey_offer(self, offered_epoch: int, peer_pub_bytes: bytes) -> Optional[Tuple[int, bytes]]:
        """Responde oferta de rekey do peer, deriva a nova epoca e ativa TX/RX atomicamente."""
        if len(peer_pub_bytes) != 32 or peer_pub_bytes == _ALL_ZERO_32:
            return None
        with self._rekey_lock:
            expected_ep = (self._tx_epoch.epoch_id + 1) & 0xFF
            if (offered_epoch & 0xFF) != expected_ep:
                return None
            try:
                peer_pub = X25519PublicKey.from_public_bytes(peer_pub_bytes)
                my_priv = X25519PrivateKey.generate()
                shared_z = my_priv.exchange(peer_pub)
            except Exception:
                return None
            if not shared_z or shared_z == _ALL_ZERO_32:
                return None
            new_ep = self._derive_epoch_from_shared(expected_ep, shared_z)
            self._install_new_epoch_locked(new_ep, activate_tx=True)
            return expected_ep, my_priv.public_key().public_bytes_raw()

    def complete_rekey_ack(self, ack_epoch: int, peer_pub_bytes: bytes) -> bool:
        """Conclui oferta de rekey iniciada localmente ao receber o ACK do peer."""
        if len(peer_pub_bytes) != 32 or peer_pub_bytes == _ALL_ZERO_32:
            return False
        with self._rekey_lock:
            if self._pending_rekey_priv is None or self._pending_rekey_epoch is None:
                return False
            if (ack_epoch & 0xFF) != self._pending_rekey_epoch:
                return False
            try:
                peer_pub = X25519PublicKey.from_public_bytes(peer_pub_bytes)
                shared_z = self._pending_rekey_priv.exchange(peer_pub)
            except Exception:
                return False
            if not shared_z or shared_z == _ALL_ZERO_32:
                return False
            new_ep = self._derive_epoch_from_shared(self._pending_rekey_epoch, shared_z)
            self._pending_rekey_priv = None
            self._pending_rekey_epoch = None
            self._install_new_epoch_locked(new_ep, activate_tx=True)
            return True

    def seal_packet(
        self,
        header_bytes: bytes,
        plaintext: bytes,
        ssrc: int,
        frame_id: int,
        seq_num: int,
        epoch: Optional[_CipherEpoch] = None,
    ) -> bytes:
        ep = epoch if epoch is not None else self._tx_epoch
        pt_byte = header_bytes[1] if len(header_bytes) >= 2 else 0
        nonce = ep.make_enc_nonce(ssrc, frame_id, seq_num, payload_type=pt_byte)
        ct_and_tag = ep.enc.encrypt(nonce, plaintext, header_bytes)
        self._tx_sealed_count += 1
        return header_bytes + ct_and_tag

    def open_packet(
        self,
        header_bytes: bytes,
        ct_and_tag: bytes,
        ssrc: int,
        frame_id: int,
        seq_num: int,
        enforce_replay: bool = True,
        key_epoch: Optional[int] = None,
    ) -> Optional[bytes]:
        pt_byte = header_bytes[1] if len(header_bytes) >= 2 else 0
        eff_epoch = (
            int(key_epoch) & 0xFF
            if key_epoch is not None
            else (header_bytes[3] if len(header_bytes) >= 4 else 0)
        )
        rx_entry = self._rx_epochs.get(eff_epoch)
        if rx_entry is None:
            return None
        ep, expire_at = rx_entry
        if expire_at > 0.0 and time.monotonic() > expire_at:
            self._rx_epochs.pop(eff_epoch, None)
            return None

        nonce = ep.make_dec_nonce(ssrc, frame_id, seq_num, payload_type=pt_byte)
        try:
            plaintext = ep.dec.decrypt(nonce, ct_and_tag, header_bytes)
        except Exception:
            return None

        if enforce_replay:
            stream_key = 0 if pt_byte in (0, 1) else pt_byte
            with ep.replay_lock:
                rw = ep.replays.get(stream_key)
                if rw is None:
                    rw = ReplayWindow(size=ep.replay_window_size)
                    ep.replays[stream_key] = rw
                if not rw.check_and_update(seq_num):
                    return None
        return plaintext


class PakeSession:
    """
    Maquina de estados PAKE (CPace sobre X25519) para canal UDP Single-Socket.
    Opera em 1 RTT sobre os proprios pacotes SYN2 / ACK2 de Hole-Punching sem expor o PIN.
    """

    def __init__(
        self,
        role: str,
        pin: str,
        max_failed_attempts: int = 5,
        lockout_sec: float = 300.0,
    ):
        if role not in ("S", "R"):
            raise ValueError("role deve ser 'S' (Sender) ou 'R' (Receiver).")
        self.role = role
        self.pin = normalize_pin_str(pin)
        self.tag = PAKE_PROTOCOL_TAG

        self._g_bytes = map_pin_to_curve25519_u(self.pin)
        self._g_pub = X25519PublicKey.from_public_bytes(self._g_bytes)
        self._priv = X25519PrivateKey.generate()
        self.local_nonce = os.urandom(16)
        self.local_share = self._priv.exchange(self._g_pub)

        self.peer_nonce: Optional[bytes] = None
        self.peer_share: Optional[bytes] = None
        self._shared_z: Optional[bytes] = None
        self._derived: Optional[dict] = None
        self.confirmed: bool = False
        self.cipher: Optional[PacketCipher] = None
        self.sas_code: str = ""
        self.confirmed_at_mono: float = 0.0
        self.last_valid_rx_mono: float = 0.0
        self.failed_attempts: int = 0
        self.max_failed_attempts: int = max(1, int(max_failed_attempts))
        self.lockout_sec: float = max(5.0, float(lockout_sec))
        self.lockout_until_mono: float = 0.0
        self._failed_nonces: "collections.OrderedDict[bytes, float]" = collections.OrderedDict()
        self._lock = threading.Lock()

    @property
    def is_locked_out(self) -> bool:
        return time.monotonic() < self.lockout_until_mono

    def has_failed_nonce(self, peer_nonce: bytes, now_mono: Optional[float] = None) -> bool:
        """Retorna True se `peer_nonce` ja falhou autenticacao PAKE nos ultimos 60s."""
        if not peer_nonce or len(peer_nonce) != 16:
            return False
        now_m = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            ts = self._failed_nonces.get(peer_nonce)
            if ts is None:
                return False
            if (now_m - ts) > 60.0:
                self._failed_nonces.pop(peer_nonce, None)
                return False
            return True

    def mark_valid_rx(self, now_mono: Optional[float] = None) -> None:
        """Registra trafego AEAD autenticado valido para blindar a sessao contra SYN2 espurio."""
        ts = now_mono if now_mono is not None else time.monotonic()
        with self._lock:
            self.last_valid_rx_mono = ts
            if not self.confirmed:
                self.confirmed = True
                self.confirmed_at_mono = ts

    def build_syn(self, cookie: Optional[bytes] = None) -> bytes:
        base = MAGIC_PAKE_SYN + self.tag + self.role.encode("ascii") + self.local_nonce + self.local_share
        if cookie is not None and len(cookie) == 16:
            return base + bytes(cookie)
        return base

    def build_ack(self) -> Optional[bytes]:
        with self._lock:
            if not self._derived:
                return None
            my_conf = self._derived["conf_tx"] if self.role == "S" else self._derived["conf_rx"]
            return (
                MAGIC_PAKE_ACK
                + self.tag
                + self.role.encode("ascii")
                + self.local_nonce
                + self.local_share
                + my_conf
            )

    def _derive_from_peer(self, peer_role: str, peer_nonce: bytes, peer_share: bytes) -> bool:
        if peer_share == _ALL_ZERO_32 or len(peer_share) != 32 or len(peer_nonce) != 16:
            return False
        try:
            peer_pub = X25519PublicKey.from_public_bytes(peer_share)
            z = self._priv.exchange(peer_pub)
        except Exception:
            return False
        if not z or z == _ALL_ZERO_32:
            return False

        if self.role == "S":
            tx_part = self.local_nonce + self.local_share
            rx_part = peer_nonce + peer_share
        else:
            tx_part = peer_nonce + peer_share
            rx_part = self.local_nonce + self.local_share

        transcript = b"DAV-CPACE-v5.3|" + tx_part + rx_part + self.tag
        pin_hash = hashlib.sha256(b"DAV-PIN-IKM-v5|" + self.pin.encode("utf-8")).digest()

        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=160,
            salt=b"DAV-HKDF-SALT-v5",
            info=transcript,
        )
        okm = hkdf.derive(z + pin_hash)
        key_tx = okm[0:32]
        key_rx = okm[32:64]
        salt_tx = okm[64:76]
        salt_rx = okm[76:88]
        conf_tx = okm[88:104]
        conf_rx = okm[104:120]
        sas_raw = okm[120:128]
        chain_key = okm[128:160]

        self.peer_nonce = peer_nonce
        self.peer_share = peer_share
        self._shared_z = z
        self.sas_code = _format_sas_code(sas_raw)
        self._derived = {
            "key_tx": key_tx,
            "key_rx": key_rx,
            "salt_tx": salt_tx,
            "salt_rx": salt_rx,
            "conf_tx": conf_tx,
            "conf_rx": conf_rx,
            "sas_code": self.sas_code,
            "chain_key": chain_key,
        }
        if self.role == "S":
            self.cipher = PacketCipher(key_tx, key_rx, salt_tx, salt_rx, chain_key=chain_key, role="S")
        else:
            self.cipher = PacketCipher(key_rx, key_tx, salt_rx, salt_tx, chain_key=chain_key, role="R")
        return True

    def process_control(self, data: bytes) -> Tuple[bool, Optional[bytes], bool]:
        """
        Processa pacote MAGIC_PAKE_SYN ou MAGIC_PAKE_ACK recebido do peer.
        Retorna (valido, ack_para_responder, recem_confirmado).
        Aplica lockout apos `max_failed_attempts` tentativas DISTINTAS (por `peer_nonce`)
        invalidas de ACK2, evitando que retransmissoes multi-rota de 1 erro disparem lockout.
        """
        if not data:
            return False, None, False

        is_syn = data.startswith(MAGIC_PAKE_SYN) and len(data) in (65, 81)
        is_ack = data.startswith(MAGIC_PAKE_ACK) and len(data) == 81
        if not is_syn and not is_ack:
            return False, None, False

        hdr_len = len(MAGIC_PAKE_SYN)
        p_tag = data[hdr_len : hdr_len + 4]
        p_role = chr(data[hdr_len + 4])
        p_nonce = data[hdr_len + 5 : hdr_len + 21]
        p_share = data[hdr_len + 21 : hdr_len + 53]
        p_conf = data[hdr_len + 53 : hdr_len + 69] if is_ack else None

        # Descarta quadros do mesmo papel (ex.: auto-loopback VirtualBox) antes do lockout
        if p_tag != self.tag or p_role not in ("S", "R") or p_role == self.role:
            return False, None, False

        with self._lock:
            now_m = time.monotonic()
            if now_m < self.lockout_until_mono:
                return False, None, False

            # Deduplicacao por peer_nonce: retransmissoes da mesma tentativa ja rejeitada
            # nao reexecutam X25519 nem inflam failed_attempts
            prev_fail_ts = self._failed_nonces.get(p_nonce)
            if prev_fail_ts is not None:
                if (now_m - prev_fail_ts) <= 60.0:
                    return False, None, False
                self._failed_nonces.pop(p_nonce, None)

            if self.peer_nonce != p_nonce or self.peer_share != p_share or self._derived is None:
                # Rejeita SYN2/ACK2 espurios durante sessao ativa confirmada (ex: polls duplicados)
                if self.confirmed and self.peer_nonce is not None:
                    active_anchor = max(self.last_valid_rx_mono, self.confirmed_at_mono)
                    if (now_m - active_anchor) < 4.0:
                        return False, None, False
                if not self._derive_from_peer(p_role, p_nonce, p_share):
                    return False, None, False
                self.confirmed = False

            newly_confirmed = False
            if is_ack and p_conf is not None and self._derived is not None:
                expected_peer_conf = self._derived["conf_rx"] if self.role == "S" else self._derived["conf_tx"]
                if not hmac.compare_digest(p_conf, expected_peer_conf):
                    self._failed_nonces[p_nonce] = now_m
                    self._failed_nonces.move_to_end(p_nonce)
                    while len(self._failed_nonces) > 64:
                        self._failed_nonces.popitem(last=False)
                    self.failed_attempts += 1
                    # Descarta estado derivado invalido para impedir sessao semiaberta
                    if not self.confirmed:
                        self.cipher = None
                        self._derived = None
                        self.peer_nonce = None
                        self.peer_share = None
                        self.sas_code = ""
                    if self.failed_attempts >= self.max_failed_attempts:
                        self.lockout_until_mono = now_m + self.lockout_sec
                    return False, None, False
                if not self.confirmed:
                    self.confirmed = True
                    self.failed_attempts = 0
                    self.confirmed_at_mono = now_m
                    self.last_valid_rx_mono = max(self.last_valid_rx_mono, now_m)
                    newly_confirmed = True

            my_conf = self._derived["conf_tx"] if self.role == "S" else self._derived["conf_rx"]
            reply_ack = (
                MAGIC_PAKE_ACK
                + self.tag
                + self.role.encode("ascii")
                + self.local_nonce
                + self.local_share
                + my_conf
            )
            return True, reply_ack, newly_confirmed
