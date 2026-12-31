# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Data Plane Unificado (PAKE + AEAD + FEC GF(2^8) + SQP + Audio Mux) — DA-V v4.5
Autor: Dante Ferraz (MonoTech)

Fonte unica de verdade compartilhada entre `StreamEngineService` e os workers de producao
(`scripts/dav_sender_worker.py` e `scripts/dav_client.py`), eliminando qualquer split-brain.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import socket
import struct
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from src.dav.modules.transport_p2p.crypto_pake import (
    MAGIC_PAKE_ACK,
    MAGIC_PAKE_COOKIE,
    MAGIC_PAKE_REJECT,
    MAGIC_PAKE_SYN,
    PAKE_REJECT_AUTH_FAILED,
    PAKE_REJECT_LOCKED_OUT,
    PakeSession,
    StatelessCookieManager,
    build_pake_reject,
    parse_pake_reject,
)
from src.dav.modules.transport_p2p.dualstack import (
    DAV_RELAY_MTU,
    create_dualstack_udp_socket,
    effective_mtu_for_ip,
    sendto_dualstack,
)
from src.dav.modules.transport_p2p.fec_engine import (
    AdaptiveFecPolicy,
    FecDecoder,
    FecEncoder,
)
from src.dav.modules.transport_p2p.packetizer import (
    DAV_DEFAULT_MTU,
    FLAG_FEC,
    FLAG_KEYFRAME,
    FLAG_LAST_FRAG,
    FLAG_PIR,
    PT_AUDIO,
    PT_CONTROL,
    PT_FEC,
    PT_INPUT,
    PT_VIDEO,
    PT_WORKSPACE,
    pack_datagram,
    split_chunks,
    unpack_and_decrypt,
)
from src.dav.modules.transport_p2p.sqp_controller import (
    FrameBudget,
    MicroPacer,
    MultiPeerBitrateCoordinator,
    MultiPeerInterleavedPacer,
    SqpAckData,
    SqpReceiverTracker,
    SqpSenderController,
)


MAGIC_SALT_REQ = b"DAV_SALT_REQ0"
MAGIC_SALT_RSP = b"DAV_SALT_RSP0"
MAGIC_SALT_REQ1 = b"DAV_SALT_REQ1"
MAGIC_SALT_RSP1 = b"DAV_SALT_RSP1"

# Sub-mensagens de controle autenticadas sobre PT_CONTROL (ChaCha20-Poly1305 AEAD)
MAGIC_CTRL_HB = b"DAV_HB1\x00"          # 8B magic + 8B uint64 ts_us
MAGIC_CTRL_PLI = b"DAV_PLI1"            # 8B magic + 4B uint32 last_frame_id
MAGIC_CTRL_REKEY_OFFER = b"DAV_RK1O"    # 8B magic + 1B epoch_id + 32B X25519 pubkey
MAGIC_CTRL_REKEY_ACK = b"DAV_RK1A"      # 8B magic + 1B epoch_id + 32B X25519 pubkey


def _norm_host_id_for_probe(host_id: str) -> str:
    return "".join(ch for ch in str(host_id or "") if ch.isalnum()).upper()


class SaltProbeRateLimiter:
    """Rate limiter por IP de origem (padrao 5 req/min) para sondas DAV_SALT_REQ1."""

    def __init__(self, max_per_window: int = 5, window_sec: float = 60.0, max_tracked_ips: int = 1024):
        self._max = max(1, int(max_per_window))
        self._window = max(1.0, float(window_sec))
        self._max_ips = max(64, int(max_tracked_ips))
        self._buckets: Dict[str, Deque[float]] = collections.OrderedDict()
        self._lock = threading.Lock()

    def allow(self, src_ip: str, now_mono: Optional[float] = None) -> bool:
        ip_k = str(src_ip or "").strip() or "unknown"
        now = now_mono if now_mono is not None else time.monotonic()
        cutoff = now - self._window
        with self._lock:
            dq = self._buckets.get(ip_k)
            if dq is None:
                while len(self._buckets) >= self._max_ips:
                    self._buckets.popitem(last=False)
                dq = collections.deque()
                self._buckets[ip_k] = dq
            else:
                self._buckets.move_to_end(ip_k)
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self._max:
                return False
            dq.append(now)
            return True


def build_salt_probe_request_v1(expected_host_id: str, nonce: Optional[bytes] = None) -> Tuple[bytes, bytes]:
    """
    Constroi sonda autenticada `DAV_SALT_REQ1` (45 B):
    `13B magic + 16B nonce + 16B HMAC-SHA256(norm_host_id, "DAV-SALT-PROBE-V1|" || nonce)[:16]`.
    Impede enumeracao cega de `host_id` e reflexao UDP em hosts escaneados.
    """
    clean_id = _norm_host_id_for_probe(expected_host_id)
    if not clean_id:
        raise ValueError("expected_host_id obrigatorio para DAV_SALT_REQ1.")
    n_bytes = bytes(nonce) if (nonce is not None and len(nonce) == 16) else os.urandom(16)
    tag = hmac.new(clean_id.encode("utf-8"), b"DAV-SALT-PROBE-V1|" + n_bytes, hashlib.sha256).digest()[:16]
    return MAGIC_SALT_REQ1 + n_bytes + tag, n_bytes


def verify_salt_probe_request_v1(raw_pkt: bytes, host_id: str) -> Optional[bytes]:
    """Valida `DAV_SALT_REQ1` contra o `host_id` local. Retorna `nonce` (16B) se valido."""
    if not raw_pkt or len(raw_pkt) != (len(MAGIC_SALT_REQ1) + 32) or not raw_pkt.startswith(MAGIC_SALT_REQ1):
        return None
    clean_id = _norm_host_id_for_probe(host_id)
    if not clean_id:
        return None
    n_bytes = raw_pkt[len(MAGIC_SALT_REQ1) : len(MAGIC_SALT_REQ1) + 16]
    recv_tag = raw_pkt[len(MAGIC_SALT_REQ1) + 16 :]
    expected_tag = hmac.new(clean_id.encode("utf-8"), b"DAV-SALT-PROBE-V1|" + n_bytes, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(recv_tag, expected_tag):
        return None
    return n_bytes


def build_salt_probe_response_v1(mode: str, auth_salt: str, nonce: bytes) -> bytes:
    """Resposta `DAV_SALT_RSP1` autenticada pelo nonce da sonda — nunca ecoa `host_id`."""
    payload = {
        "mode": "unattended" if str(mode).lower() == "unattended" else "ephemeral",
        "nonce": bytes(nonce[:16]).hex(),
    }
    if payload["mode"] == "unattended" and auth_salt:
        payload["auth_salt"] = str(auth_salt).strip().lower()
    return MAGIC_SALT_RSP1 + json.dumps(payload, separators=(",", ":")).encode("utf-8")


def parse_salt_probe_response_v1(
    raw_pkt: bytes,
    expected_nonce: Optional[bytes] = None,
) -> Optional[Dict[str, str]]:
    """Decodifica `DAV_SALT_RSP1` validando o nonce ecoado contra replay/spoofing."""
    if not raw_pkt or not raw_pkt.startswith(MAGIC_SALT_RSP1):
        return None
    try:
        data = json.loads(raw_pkt[len(MAGIC_SALT_RSP1) :].decode("utf-8"))
        if not isinstance(data, dict):
            return None
        rsp_nonce = str(data.get("nonce", "")).strip().lower()
        if expected_nonce is not None and not hmac.compare_digest(rsp_nonce, bytes(expected_nonce).hex()):
            return None
        return {
            "mode": str(data.get("mode", "ephemeral")),
            "auth_salt": str(data.get("auth_salt", "")),
            "nonce": rsp_nonce,
        }
    except Exception:
        return None


def build_salt_probe_response(mode: str, host_id: str = "", auth_salt: str = "") -> bytes:
    """Constroi resposta publica pre-PAKE contendo apenas `mode`, `host_id` e `auth_salt` (compat v0)."""
    payload = {
        "mode": "unattended" if str(mode).lower() == "unattended" else "ephemeral",
        "host_id": str(host_id or ""),
    }
    if payload["mode"] == "unattended" and auth_salt:
        payload["auth_salt"] = str(auth_salt).strip().lower()
    return MAGIC_SALT_RSP + json.dumps(payload, separators=(",", ":")).encode("utf-8")


def parse_salt_probe_response(raw_pkt: bytes) -> Optional[Dict[str, str]]:
    """Decodifica resposta `MAGIC_SALT_RSP` recebida antes do handshake PAKE."""
    if not raw_pkt or not raw_pkt.startswith(MAGIC_SALT_RSP):
        return None
    try:
        data = json.loads(raw_pkt[len(MAGIC_SALT_RSP) :].decode("utf-8"))
        if not isinstance(data, dict):
            return None
        return {
            "mode": str(data.get("mode", "ephemeral")),
            "host_id": str(data.get("host_id", "")),
            "auth_salt": str(data.get("auth_salt", "")),
        }
    except Exception:
        return None


def query_direct_endpoint_mode(
    host: str,
    port: int,
    timeout_sec: float = 0.8,
    expected_host_id: str = "",
) -> Optional[Dict[str, str]]:
    """
    Sonda um Host IPv4/IPv6 direto via UDP autenticado (`DAV_SALT_REQ1`) usando o `expected_host_id`
    conhecido pelo cliente. Sem `expected_host_id`, nao dispara sonda aberta (previne enumeracao).
    """
    clean_id = _norm_host_id_for_probe(expected_host_id)
    if not clean_id:
        return None
    try:
        req_pkt, nonce = build_salt_probe_request_v1(clean_id)
        sock = create_dualstack_udp_socket(bind_port=0)
    except Exception:
        return None
    try:
        sock.settimeout(max(0.2, float(timeout_sec)))
        sendto_dualstack(sock, req_pkt, str(host).strip(), int(port))
        deadline = time.monotonic() + max(0.2, float(timeout_sec))
        while time.monotonic() < deadline:
            try:
                raw, _ = sock.recvfrom(2048)
            except socket.timeout:
                break
            except OSError:
                break
            parsed_v1 = parse_salt_probe_response_v1(raw, expected_nonce=nonce)
            if parsed_v1 is not None:
                parsed_v1["host_id"] = str(expected_host_id).strip()
                return parsed_v1
        return None
    finally:
        try:
            sock.close()
        except Exception:
            pass


@dataclass(frozen=True)
class PreparedVideoShards:
    """Fragmentos de video + paridades FEC GF(2^8) computados uma unica vez por classe de MTU."""

    max_chunk: int
    chunks: Tuple[bytes, ...]
    parity_payloads: Tuple[bytes, ...]
    is_keyframe: bool
    ts_us: int


def prepare_video_shards(
    compressed_payload: bytes,
    *,
    max_chunk: int,
    is_keyframe: bool,
    max_parity_m: int,
    ts_us: Optional[int] = None,
) -> Optional[PreparedVideoShards]:
    """Fatia o quadro H.264 e gera paridades Cauchy Reed-Solomon uma unica vez por classe de MTU."""
    if not compressed_payload:
        return None
    chunks = split_chunks(compressed_payload, max_chunk=int(max_chunk))
    if not chunks:
        return None
    eff_ts = int(ts_us) if ts_us is not None else int(time.time_ns() // 1000)
    m_par = max(0, int(max_parity_m))
    parities = FecEncoder.encode_shards(chunks, parity_count=m_par) if m_par > 0 else []
    return PreparedVideoShards(
        max_chunk=int(max_chunk),
        chunks=tuple(chunks),
        parity_payloads=tuple(parities),
        is_keyframe=bool(is_keyframe),
        ts_us=eff_ts,
    )


class DataPlaneSender:
    """Orquestrador unificado de saida: PAKE -> SQP Budget -> Video/FEC AEAD + Audio PQ."""

    def __init__(
        self,
        pin: str,
        send_raw_fn: Callable[[bytes], None],
        initial_bitrate_kbps: int = 12000,
        fps: int = 60,
        max_chunk: int = DAV_DEFAULT_MTU,
    ):
        self.pin = pin
        self.max_chunk = int(max_chunk)
        self.pake = PakeSession(role="S", pin=pin)
        self.sqp = SqpSenderController(initial_bitrate_kbps=initial_bitrate_kbps, fps=fps)
        self.pacer = MicroPacer(send_fn=send_raw_fn)

        self._video_seq = 0
        self._audio_seq = 0
        self._ctrl_seq = 0
        self._ws_seq = 0
        self._seq_lock = threading.Lock()
        self._video_frame_id = 0
        self._audio_frame_id = 0
        self._ws_frame_id = 0
        self._last_rekey_offer_mono = 0.0
        self.fec_shards_sent = 0
        self.last_fec_parity_m = 0

    def _next_video_seq(self) -> int:
        with self._seq_lock:
            self._video_seq += 1
            return self._video_seq

    def _next_audio_seq(self) -> int:
        with self._seq_lock:
            self._audio_seq += 1
            return self._audio_seq

    def _next_ctrl_seq(self) -> int:
        with self._seq_lock:
            self._ctrl_seq += 1
            return self._ctrl_seq

    def _next_ws_seq(self) -> int:
        with self._seq_lock:
            self._ws_seq += 1
            return self._ws_seq

    def set_target_mtu_for_ip(self, target_ip: str, use_relay: bool = False) -> int:
        """Ajusta MTU dinamicamente (`1150 B` em Relay ou IPv6 <= 1280 RFC 8200; `1300 B` em IPv4 direto)."""
        self.max_chunk = effective_mtu_for_ip(target_ip, use_relay=use_relay)
        return self.max_chunk

    def build_pake_syn(self, cookie: Optional[bytes] = None) -> bytes:
        return self.pake.build_syn(cookie=cookie)

    def build_pake_ack(self) -> Optional[bytes]:
        return self.pake.build_ack()

    def build_heartbeat_datagram(self) -> Optional[bytes]:
        """Constroi heartbeat leve PT_CONTROL (`DAV_HB1`, 16B plaintext) autenticado via AEAD."""
        cipher = self.pake.cipher
        if cipher is None or not self.pake.confirmed:
            return None
        epoch_snap = cipher.active_tx_epoch()
        seq = self._next_ctrl_seq()
        payload = MAGIC_CTRL_HB + struct.pack("!Q", int(time.time_ns() // 1000))
        return pack_datagram(
            PT_CONTROL,
            payload,
            frame_id=seq,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def maybe_initiate_rekey(self, force: bool = False) -> Optional[bytes]:
        """
        Verifica se a epoca AEAD atual atingiu o limite (`30 min` ou `2^26` pacotes) e gera
        oferta X25519+HKDF (`DAV_RK1O`) autenticada na epoca vigente.
        """
        cipher = self.pake.cipher
        if cipher is None or not self.pake.confirmed:
            return None
        now = time.monotonic()
        if not force:
            if not cipher.needs_rekey(now_mono=now):
                return None
            if (now - self._last_rekey_offer_mono) < 10.0:
                return None
        self._last_rekey_offer_mono = now
        epoch_snap = cipher.active_tx_epoch()
        next_epoch, pub_b = cipher.create_rekey_offer()
        seq = self._next_ctrl_seq()
        payload = MAGIC_CTRL_REKEY_OFFER + bytes([next_epoch & 0xFF]) + pub_b
        return pack_datagram(
            PT_CONTROL,
            payload,
            frame_id=seq,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def handle_incoming_packet(self, pkt: bytes) -> Tuple[str, Optional[bytes]]:
        """
        Trata pacotes de controle e area de trabalho recebidos pelo Transmissor:
        - Handshake PAKE (`SYN2`/`ACK2`)
        - Pacote AEAD `PT_CONTROL` (`DAV_SQP1` SQP_ACK, `DAV_HB1`, `DAV_PLI1`, `DAV_RK1O`/`DAV_RK1A`)
        - Pacote AEAD `PT_INPUT` (24B HID input)
        - Pacote AEAD `PT_WORKSPACE` (ARQ / Clipboard / Arquivos / PTY)
        Retorna (evento, payload_ou_resposta_opcional).
        """
        if pkt.startswith(MAGIC_PAKE_SYN) or pkt.startswith(MAGIC_PAKE_ACK):
            # Ignora eco do proprio papel (ex.: auto-loopback VirtualBox) sem disparar lockout
            if len(pkt) >= 17 and chr(pkt[16]) == self.pake.role:
                return "ignored", None
            p_nonce = pkt[17:33] if len(pkt) >= 33 else b""
            valid, reply_ack, newly_confirmed = self.pake.process_control(pkt)
            if not valid:
                if self.pake.is_locked_out:
                    rej = build_pake_reject(p_nonce, PAKE_REJECT_LOCKED_OUT) if len(p_nonce) == 16 else None
                    return "pake_locked", rej
                if len(p_nonce) == 16 and (
                    pkt.startswith(MAGIC_PAKE_ACK) or self.pake.has_failed_nonce(p_nonce)
                ):
                    return "pake_auth_failed", build_pake_reject(p_nonce, PAKE_REJECT_AUTH_FAILED)
                return "ignored", None
            if newly_confirmed:
                return "pake_confirmed", reply_ack
            return "pake_ack", reply_ack

        cipher = self.pake.cipher
        if cipher is not None and self.pake.confirmed:
            opened = unpack_and_decrypt(pkt, aead_cipher=cipher, enforce_replay=True, require_aead=True)
            if opened is not None:
                hdr, plaintext = opened
                # Renova timestamp apenas apos autenticacao AEAD ChaCha20-Poly1305 valida
                self.pake.mark_valid_rx()
                if hdr.payload_type == PT_INPUT:
                    return "remote_input", plaintext
                if hdr.payload_type == PT_WORKSPACE:
                    return "workspace_msg", plaintext
                if hdr.payload_type == PT_CONTROL:
                    if plaintext.startswith(MAGIC_CTRL_HB):
                        return "heartbeat", None
                    if plaintext.startswith(MAGIC_CTRL_PLI):
                        return "pli", plaintext[len(MAGIC_CTRL_PLI) :]
                    if plaintext.startswith(MAGIC_CTRL_REKEY_ACK) and len(plaintext) == 41:
                        ack_ep = plaintext[8]
                        peer_pub = plaintext[9:41]
                        if cipher.complete_rekey_ack(ack_ep, peer_pub):
                            return "rekey_completed", None
                        return "ignored", None
                    if plaintext.startswith(MAGIC_CTRL_REKEY_OFFER) and len(plaintext) == 41:
                        off_ep = plaintext[8]
                        peer_pub = plaintext[9:41]
                        reply_epoch = cipher.active_tx_epoch()
                        accepted = cipher.accept_rekey_offer(off_ep, peer_pub)
                        if accepted is not None:
                            new_ep_id, my_pub = accepted
                            seq = self._next_ctrl_seq()
                            ack_payload = MAGIC_CTRL_REKEY_ACK + bytes([new_ep_id & 0xFF]) + my_pub
                            ack_pkt = pack_datagram(
                                PT_CONTROL,
                                ack_payload,
                                frame_id=seq,
                                seq_num=seq,
                                frag_idx=0,
                                frag_tot=1,
                                flags=0,
                                aead_cipher=cipher,
                                epoch_snapshot=reply_epoch,
                            )
                            return "rekey_ack", ack_pkt
                        return "ignored", None
                    sqp_ack = SqpAckData.unpack(plaintext)
                    if sqp_ack is not None:
                        self.sqp.on_sqp_ack(sqp_ack)
                        return "sqp_ack", None
        return "other", None

    def send_workspace_datagram(self, ws_bytes: bytes, frame_id: int = 0) -> bool:
        """Empacota mensagem PT_WORKSPACE autenticada via AEAD na fila prioritaria."""
        cipher = self.pake.cipher
        if cipher is None or not self.pake.confirmed or not ws_bytes:
            return False
        epoch_snap = cipher.active_tx_epoch()
        with self._seq_lock:
            self._ws_frame_id += 1
            eff_fid = frame_id if frame_id > 0 else self._ws_frame_id
            seq = self._ws_seq + 1
            self._ws_seq = seq
        pkt = pack_datagram(
            PT_WORKSPACE,
            ws_bytes,
            frame_id=eff_fid,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )
        self.pacer.enqueue_high_priority(pkt)
        self.pacer.flush_high_priority()
        return True

    def allocate_budget(self, audio_reserved_bytes: int = 240) -> FrameBudget:
        return self.sqp.allocate_frame_budget(audio_reserved_bytes=audio_reserved_bytes)

    def send_audio_frame(self, encoded_audio: bytes, is_lbrr: bool = False) -> bool:
        """Empacota audio PT_AUDIO autenticado via AEAD e coloca na fila prioritaria."""
        cipher = self.pake.cipher
        if cipher is None or not self.pake.confirmed or not encoded_audio:
            return False

        epoch_snap = cipher.active_tx_epoch()
        self._audio_frame_id += 1
        seq = self._next_audio_seq()
        flags = 0x20 if is_lbrr else 0
        pkt = pack_datagram(
            PT_AUDIO,
            encoded_audio,
            frame_id=self._audio_frame_id,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=flags,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )
        self.pacer.enqueue_high_priority(pkt)
        self.pacer.flush_high_priority()
        return True

    def choose_fec_parity(self, k_data: int, is_keyframe: bool) -> int:
        eff_owd_for_fec = self.sqp.owd_gradient_ms if self.sqp.loss_rate >= 0.005 else 0.0
        return AdaptiveFecPolicy.choose_parity(
            k_data=k_data,
            is_keyframe=is_keyframe,
            loss_rate=self.sqp.loss_rate,
            owd_gradient_ms=eff_owd_for_fec,
        )

    def build_encrypted_video_datagrams(
        self,
        prepared: PreparedVideoShards,
        parity_count: Optional[int] = None,
        pir_mode: bool = False,
    ) -> Tuple[List[bytes], int, int]:
        """
        Cifra fragmentos/FEC pre-computados (`PreparedVideoShards`) com o `_CipherEpoch`
        proprio deste peer (zero recalculo de Reed-Solomon, zero lock por fragmento).
        Retorna `(datagrams, frame_id, m_parity_used)`.
        """
        cipher = self.pake.cipher
        if cipher is None or not self.pake.confirmed or not prepared.chunks:
            return [], 0, 0

        epoch_snap = cipher.active_tx_epoch()
        self._video_frame_id += 1
        frame_id = self._video_frame_id
        chunks = prepared.chunks
        k_data = len(chunks)
        want_m = self.choose_fec_parity(k_data, prepared.is_keyframe) if parity_count is None else max(0, int(parity_count))
        m_parity = min(want_m, len(prepared.parity_payloads))
        self.last_fec_parity_m = m_parity

        extra_flags = (
            (FLAG_KEYFRAME if prepared.is_keyframe else 0)
            | (FLAG_FEC if m_parity > 0 else 0)
            | (FLAG_PIR if pir_mode else 0)
        )
        datagrams: List[bytes] = []

        for frag_idx, chunk in enumerate(chunks):
            seq = self._next_video_seq()
            pkt_flags = extra_flags | (FLAG_LAST_FRAG if frag_idx == k_data - 1 else 0)
            datagrams.append(
                pack_datagram(
                    PT_VIDEO,
                    chunk,
                    frame_id=frame_id,
                    seq_num=seq,
                    frag_idx=frag_idx,
                    frag_tot=k_data,
                    flags=pkt_flags,
                    ts_us=prepared.ts_us,
                    aead_cipher=cipher,
                    epoch_snapshot=epoch_snap,
                )
            )

        if m_parity > 0:
            parities = prepared.parity_payloads[:m_parity]
            for p_idx, p_payload in enumerate(parities):
                seq = self._next_video_seq()
                datagrams.append(
                    pack_datagram(
                        PT_FEC,
                        p_payload,
                        frame_id=frame_id,
                        seq_num=seq,
                        frag_idx=p_idx,
                        frag_tot=len(parities),
                        flags=FLAG_FEC | (FLAG_KEYFRAME if prepared.is_keyframe else 0),
                        ts_us=prepared.ts_us,
                        aead_cipher=cipher,
                        epoch_snapshot=epoch_snap,
                    )
                )
            self.fec_shards_sent += len(parities)

        return datagrams, frame_id, m_parity

    def record_video_frame_dispatched(self, frame_id: int, bytes_sent: int) -> None:
        if frame_id > 0 and bytes_sent > 0:
            self.sqp.record_frame_sent(frame_id, bytes_sent)

    def send_video_frame(
        self,
        compressed_payload: bytes,
        is_keyframe: bool,
        frame_interval_sec: float,
        pir_mode: bool = False,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> Tuple[int, int, int]:
        """
        Fragmenta o quadro comprimido, gera paridade FEC adaptativa em GF(2^8),
        aplica ChaCha20-Poly1305 AEAD com snapshot `_CipherEpoch` imutavel por quadro
        (zero lock por pacote) e despacha via MicroPacer.
        Retorna `(packets_sent, bytes_sent, fec_parity_count)`.
        """
        cipher = self.pake.cipher
        if cipher is None or not self.pake.confirmed or not compressed_payload:
            return 0, 0, 0

        # Snapshot imutavel capturado uma unica vez para todos os fragmentos e FEC do quadro
        epoch_snap = cipher.active_tx_epoch()
        self._video_frame_id += 1
        frame_id = self._video_frame_id
        ts_us = int(time.time_ns() // 1000)
        chunks = split_chunks(compressed_payload, max_chunk=self.max_chunk)
        k_data = len(chunks)
        if k_data == 0:
            return 0, 0, 0

        eff_owd_for_fec = self.sqp.owd_gradient_ms if self.sqp.loss_rate >= 0.005 else 0.0
        m_parity = AdaptiveFecPolicy.choose_parity(
            k_data=k_data,
            is_keyframe=is_keyframe,
            loss_rate=self.sqp.loss_rate,
            owd_gradient_ms=eff_owd_for_fec,
        )
        self.last_fec_parity_m = m_parity

        extra_flags = (FLAG_KEYFRAME if is_keyframe else 0) | (FLAG_FEC if m_parity > 0 else 0) | (FLAG_PIR if pir_mode else 0)
        datagrams: List[bytes] = []

        for frag_idx, chunk in enumerate(chunks):
            seq = self._next_video_seq()
            pkt_flags = extra_flags | (FLAG_LAST_FRAG if frag_idx == k_data - 1 else 0)
            datagrams.append(
                pack_datagram(
                    PT_VIDEO,
                    chunk,
                    frame_id=frame_id,
                    seq_num=seq,
                    frag_idx=frag_idx,
                    frag_tot=k_data,
                    flags=pkt_flags,
                    ts_us=ts_us,
                    aead_cipher=cipher,
                    epoch_snapshot=epoch_snap,
                )
            )

        if m_parity > 0:
            parity_payloads = FecEncoder.encode_shards(chunks, parity_count=m_parity)
            for p_idx, p_payload in enumerate(parity_payloads):
                seq = self._next_video_seq()
                datagrams.append(
                    pack_datagram(
                        PT_FEC,
                        p_payload,
                        frame_id=frame_id,
                        seq_num=seq,
                        frag_idx=p_idx,
                        frag_tot=len(parity_payloads),
                        flags=FLAG_FEC | (FLAG_KEYFRAME if is_keyframe else 0),
                        ts_us=ts_us,
                        aead_cipher=cipher,
                        epoch_snapshot=epoch_snap,
                    )
                )
            self.fec_shards_sent += len(parity_payloads)

        congested = (self.sqp.loss_rate >= 0.015) or (self.sqp.owd_gradient_ms >= 5.0)
        heavy_loss_congested = (self.sqp.loss_rate >= 0.08) and (self.sqp.owd_gradient_ms >= 15.0)
        large_burst = is_keyframe or (k_data >= 28)
        use_cut_through = (not large_burst) and (not congested)
        if large_burst:
            eff_max_span = min(0.0045, max(0.0020, k_data * 0.000028))
            if is_keyframe and heavy_loss_congested and k_data >= 30:
                eff_max_span = 0.0055
        else:
            eff_max_span = 0.0020
        eff_pacing_bps = (
            max(self.sqp.min_bps, self.sqp.estimated_bps * 1.08)
            if congested
            else max(self.sqp.min_bps, self.sqp.estimated_bps * 1.45, 65_000_000.0)
        )
        bytes_sent = self.pacer.send_frame_paced(
            datagrams=datagrams,
            pacing_bps=eff_pacing_bps,
            frame_interval_sec=frame_interval_sec,
            stop_check=stop_check,
            cut_through=use_cut_through,
            max_span_sec=eff_max_span,
        )
        self.sqp.record_frame_sent(frame_id, bytes_sent)
        return len(datagrams), bytes_sent, m_parity


class DataPlaneReceiver:
    """Orquestrador unificado de entrada: PAKE -> AEAD Verify -> FEC Recover + SQP Feedback + Audio."""

    def __init__(self, pin: str):
        self.pin = pin
        self.pake = PakeSession(role="R", pin=pin)
        self.sqp_tracker = SqpReceiverTracker()

        self._pending: Dict[int, Dict[str, Any]] = collections.OrderedDict()
        self._max_pending = 40
        self._completed_ids: Deque[int] = collections.deque(maxlen=128)
        self._completed_set = set()
        self._ack_seq = 0
        self._input_seq = 0
        self._ws_seq = 0
        self._tx_lock = threading.Lock()

        self.fec_recovered_frames = 0
        self.auth_failures = 0
        self.clock_offset_us: Optional[int] = None
        self._owd_window: Deque[int] = collections.deque(maxlen=120)
        self._latency_ema_ms: float = 0.0
        self.latest_latency_ms: float = 0.0
        self.has_seen_keyframe = False
        self._last_completed_frame_id: int = 0
        self._last_cookie: Optional[bytes] = None

    def build_pake_syn(self, cookie: Optional[bytes] = None) -> bytes:
        eff_cookie = cookie if cookie is not None else self._last_cookie
        return self.pake.build_syn(cookie=eff_cookie)

    def build_pake_ack(self) -> Optional[bytes]:
        return self.pake.build_ack()

    def build_heartbeat_datagram(self) -> Optional[bytes]:
        """Constroi heartbeat leve PT_CONTROL (`DAV_HB1`) autenticado via AEAD."""
        cipher = self.pake.cipher
        if cipher is None:
            return None
        epoch_snap = cipher.active_tx_epoch()
        with self._tx_lock:
            self._ack_seq += 1
            seq = self._ack_seq
        payload = MAGIC_CTRL_HB + struct.pack("!Q", int(time.time_ns() // 1000))
        return pack_datagram(
            PT_CONTROL,
            payload,
            frame_id=seq,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def build_pli_datagram(self, last_frame_id: int = 0) -> Optional[bytes]:
        """Constroi pedido de recuperacao IDR (`DAV_PLI1`) autenticado em PT_CONTROL AEAD."""
        cipher = self.pake.cipher
        if cipher is None:
            return None
        epoch_snap = cipher.active_tx_epoch()
        with self._tx_lock:
            self._ack_seq += 1
            seq = self._ack_seq
        eff_fid = last_frame_id if last_frame_id > 0 else self._last_completed_frame_id
        payload = MAGIC_CTRL_PLI + struct.pack("!I", eff_fid & 0xFFFFFFFF)
        return pack_datagram(
            PT_CONTROL,
            payload,
            frame_id=eff_fid,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def build_input_datagram(self, input_bytes: bytes, event_id: int = 0) -> Optional[bytes]:
        """Constroi datagrama PT_INPUT autenticado via AEAD (thread-safe)."""
        cipher = self.pake.cipher
        if cipher is None or not input_bytes:
            return None
        epoch_snap = cipher.active_tx_epoch()
        with self._tx_lock:
            self._input_seq += 1
            seq = self._input_seq
            eff_fid = event_id if event_id > 0 else seq
        return pack_datagram(
            PT_INPUT,
            input_bytes,
            frame_id=eff_fid,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def build_workspace_datagram(self, ws_bytes: bytes, msg_id: int = 0) -> Optional[bytes]:
        """Constroi datagrama PT_WORKSPACE autenticado via AEAD (thread-safe)."""
        cipher = self.pake.cipher
        if cipher is None or not ws_bytes:
            return None
        epoch_snap = cipher.active_tx_epoch()
        with self._tx_lock:
            self._ws_seq += 1
            seq = self._ws_seq
            eff_fid = msg_id if msg_id > 0 else seq
        return pack_datagram(
            PT_WORKSPACE,
            ws_bytes,
            frame_id=eff_fid,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def _mark_completed(self, frame_id: int) -> None:
        if len(self._completed_ids) == self._completed_ids.maxlen:
            old = self._completed_ids.popleft()
            self._completed_set.discard(old)
        self._completed_ids.append(frame_id)
        self._completed_set.add(frame_id)

    def _build_sqp_control_datagram(self, ack_data: SqpAckData) -> Optional[bytes]:
        cipher = self.pake.cipher
        if cipher is None:
            return None
        epoch_snap = cipher.active_tx_epoch()
        with self._tx_lock:
            self._ack_seq += 1
            seq = self._ack_seq
        return pack_datagram(
            PT_CONTROL,
            ack_data.pack(),
            frame_id=ack_data.last_frame_id,
            seq_num=seq,
            frag_idx=0,
            frag_tot=1,
            flags=0,
            aead_cipher=cipher,
            epoch_snapshot=epoch_snap,
        )

    def process_packet(
        self,
        raw_pkt: bytes,
    ) -> Dict[str, Any]:
        """
        Processa datagrama recebido da rede.
        Retorna dicionario com resultado estruturado:
          kind: "pake" | "pake_cookie" | "heartbeat" | "rekey" | "video_frame" | "audio_frame" | "fragment" | "ignored"
          reply_pake: bytes | None
          rekey_reply: bytes | None
          newly_confirmed: bool
          sqp_ack_pkt: bytes | None
          need_pli: bool
          frame_bytes: bytes | None
          is_keyframe: bool
          tx_ts_us: int
          audio_payload: bytes | None
          audio_frame_id: int
          audio_lbrr: bool
        """
        res: Dict[str, Any] = {
            "kind": "ignored",
            "reply_pake": None,
            "rekey_reply": None,
            "newly_confirmed": False,
            "sqp_ack_pkt": None,
            "need_pli": False,
            "frame_bytes": None,
            "is_keyframe": False,
            "tx_ts_us": 0,
            "audio_payload": None,
            "audio_frame_id": 0,
            "audio_lbrr": False,
            "workspace_payload": None,
            "heartbeat": False,
            "pake_cookie": None,
            "reject_reason": "",
        }

        if raw_pkt.startswith(MAGIC_PAKE_REJECT):
            parsed_rej = parse_pake_reject(raw_pkt)
            if parsed_rej is not None and not self.pake.confirmed:
                r_nonce, r_code = parsed_rej
                if hmac.compare_digest(r_nonce, self.pake.local_nonce):
                    res["kind"] = "pake_rejected"
                    res["reject_reason"] = (
                        "locked_out" if r_code == PAKE_REJECT_LOCKED_OUT else "auth_failed"
                    )
            return res

        if raw_pkt.startswith(MAGIC_PAKE_COOKIE):
            parsed_ck = StatelessCookieManager.parse_cookie_challenge(raw_pkt)
            if parsed_ck is not None:
                c_nonce, cookie = parsed_ck
                if hmac.compare_digest(c_nonce, self.pake.local_nonce):
                    self._last_cookie = cookie
                    res["kind"] = "pake_cookie"
                    res["pake_cookie"] = cookie
                    res["reply_pake"] = self.pake.build_syn(cookie=cookie)
            return res

        if raw_pkt.startswith(MAGIC_PAKE_SYN) or raw_pkt.startswith(MAGIC_PAKE_ACK):
            valid, reply_ack, newly_confirmed = self.pake.process_control(raw_pkt)
            if valid:
                res["kind"] = "pake"
                res["reply_pake"] = reply_ack
                res["newly_confirmed"] = newly_confirmed
            elif (
                raw_pkt.startswith(MAGIC_PAKE_ACK)
                and len(raw_pkt) == 81
                and chr(raw_pkt[16]) != self.pake.role
                and not self.pake.confirmed
                and self.pake.has_failed_nonce(raw_pkt[17:33])
            ):
                res["kind"] = "pake_auth_mismatch"
            return res

        cipher = self.pake.cipher
        if cipher is None:
            return res

        opened = unpack_and_decrypt(raw_pkt, aead_cipher=cipher, enforce_replay=True, require_aead=True)
        if opened is None:
            self.auth_failures += 1
            return res

        hdr, plaintext = opened
        was_confirmed = self.pake.confirmed
        self.pake.mark_valid_rx()
        if not was_confirmed:
            res["newly_confirmed"] = True

        if hdr.payload_type == PT_CONTROL:
            if plaintext.startswith(MAGIC_CTRL_HB):
                res["kind"] = "heartbeat"
                res["heartbeat"] = True
                return res
            if plaintext.startswith(MAGIC_CTRL_REKEY_OFFER) and len(plaintext) == 41:
                off_ep = plaintext[8]
                peer_pub = plaintext[9:41]
                reply_epoch = cipher.active_tx_epoch()
                accepted = cipher.accept_rekey_offer(off_ep, peer_pub)
                if accepted is not None:
                    new_ep_id, my_pub = accepted
                    with self._tx_lock:
                        self._ack_seq += 1
                        seq = self._ack_seq
                    ack_payload = MAGIC_CTRL_REKEY_ACK + bytes([new_ep_id & 0xFF]) + my_pub
                    res["kind"] = "rekey"
                    res["rekey_reply"] = pack_datagram(
                        PT_CONTROL,
                        ack_payload,
                        frame_id=seq,
                        seq_num=seq,
                        frag_idx=0,
                        frag_tot=1,
                        flags=0,
                        aead_cipher=cipher,
                        epoch_snapshot=reply_epoch,
                    )
                return res
            if plaintext.startswith(MAGIC_CTRL_REKEY_ACK) and len(plaintext) == 41:
                ack_ep = plaintext[8]
                peer_pub = plaintext[9:41]
                if cipher.complete_rekey_ack(ack_ep, peer_pub):
                    res["kind"] = "rekey"
                return res
            return res

        if hdr.payload_type == PT_AUDIO:
            res["kind"] = "audio_frame"
            res["audio_payload"] = plaintext
            res["audio_frame_id"] = hdr.frame_id
            res["audio_lbrr"] = hdr.has_audio_lbrr
            res["tx_ts_us"] = hdr.timestamp_us
            return res

        if hdr.payload_type == PT_WORKSPACE:
            res["kind"] = "workspace_msg"
            res["workspace_payload"] = plaintext
            res["tx_ts_us"] = hdr.timestamp_us
            return res

        if hdr.payload_type not in (PT_VIDEO, PT_FEC):
            return res

        # Medicao de latencia sub-milissegundo via Windowed Min-OWD no 1o fragmento do video
        if hdr.payload_type == PT_VIDEO and hdr.frag_idx == 0 and hdr.timestamp_us > 0:
            now_us = int(time.time_ns() // 1000)
            raw_diff = now_us - hdr.timestamp_us
            self._owd_window.append(raw_diff)
            baseline = min(self._owd_window)
            self.clock_offset_us = baseline
            inst_lat_ms = max(0.3, ((raw_diff - baseline) / 1000.0) + 0.3)
            if self._latency_ema_ms <= 0.0:
                self._latency_ema_ms = inst_lat_ms
            else:
                self._latency_ema_ms = 0.70 * self._latency_ema_ms + 0.30 * inst_lat_ms
            self.latest_latency_ms = self._latency_ema_ms

        self.sqp_tracker.on_packet_received(
            seq_num=hdr.seq_num,
            frame_id=hdr.frame_id,
            tx_ts_us=hdr.timestamp_us,
            pkt_bytes=len(raw_pkt),
        )

        frame_id = hdr.frame_id
        if frame_id in self._completed_set:
            res["kind"] = "fragment"
            return res

        if not hdr.is_keyframe and not self.has_seen_keyframe:
            res["need_pli"] = True
            res["kind"] = "fragment"
            return res

        entry = self._pending.get(frame_id)
        if entry is None:
            while len(self._pending) >= self._max_pending:
                _, old_entry = self._pending.popitem(last=False)
                res["need_pli"] = True
            entry = {
                "data": {},
                "parity": {},
                "k_data": hdr.frag_tot if hdr.payload_type == PT_VIDEO else 0,
                "is_kf": hdr.is_keyframe,
                "ts_us": hdr.timestamp_us,
                "created_mono": time.perf_counter(),
            }
            self._pending[frame_id] = entry

        if hdr.payload_type == PT_VIDEO:
            entry["data"][hdr.frag_idx] = plaintext
            entry["k_data"] = hdr.frag_tot
            if hdr.is_keyframe:
                entry["is_kf"] = True
        else:
            parsed_fec = FecDecoder.parse_parity_payload(plaintext)
            if parsed_fec is not None:
                k_data = parsed_fec[0]
                if entry["k_data"] == 0:
                    entry["k_data"] = k_data
                entry["parity"][hdr.frag_idx] = plaintext

        # Limpeza seletiva apenas quando houver acumulo na fila de remontagem (> 8 quadros / 350 ms)
        if len(self._pending) > 8:
            now_p = time.perf_counter()
            expired = [fid for fid, e in self._pending.items() if (now_p - e["created_mono"]) > 0.350]
            for efid in expired:
                if efid != frame_id:
                    del self._pending[efid]
                    res["need_pli"] = True

        k_data = entry["k_data"]
        n_data = len(entry["data"])
        n_par = len(entry["parity"])

        if k_data > 0 and (n_data == k_data or (n_par > 0 and (n_data + n_par) >= k_data)):
            used_fec = (n_data < k_data)
            shards = FecDecoder.recover(k_data, entry["data"], entry["parity"])
            if shards is not None:
                del self._pending[frame_id]
                self._mark_completed(frame_id)
                if used_fec:
                    self.fec_recovered_frames += 1

                # Descarta fragmentos incompletos de quadros mais antigos e detecta quebra de referencia P-frame
                older_incomplete = [k for k in self._pending if k < frame_id]
                for old_fid in older_incomplete:
                    del self._pending[old_fid]

                if entry["is_kf"]:
                    self.has_seen_keyframe = True
                    res["ref_gap"] = False
                elif (
                    self._last_completed_frame_id > 0
                    and frame_id > (self._last_completed_frame_id + 1)
                ) or older_incomplete:
                    res["need_pli"] = True
                    res["ref_gap"] = True
                else:
                    res["ref_gap"] = False

                if frame_id > self._last_completed_frame_id or entry["is_kf"]:
                    self._last_completed_frame_id = frame_id

                rx_queue_ahead = sum(1 for k in self._pending if k > frame_id)
                ack_data = self.sqp_tracker.on_frame_completed(
                    frame_id=frame_id,
                    tx_ts_us=entry["ts_us"],
                    rx_queue_frames=rx_queue_ahead,
                )
                res["kind"] = "video_frame"
                res["frame_bytes"] = b"".join(shards)
                res["is_keyframe"] = bool(entry["is_kf"])
                res["tx_ts_us"] = entry["ts_us"]
                res["sqp_ack_pkt"] = self._build_sqp_control_datagram(ack_data)
                return res

        if self.sqp_tracker.should_emit_periodic_ack():
            rx_queue_ahead = sum(1 for k in self._pending if k > frame_id)
            ack_data = self.sqp_tracker.emit_periodic_snapshot(
                frame_id=frame_id,
                tx_ts_us=entry["ts_us"],
                rx_queue_frames=rx_queue_ahead,
            )
            res["sqp_ack_pkt"] = self._build_sqp_control_datagram(ack_data)

        res["kind"] = "fragment"
        return res
