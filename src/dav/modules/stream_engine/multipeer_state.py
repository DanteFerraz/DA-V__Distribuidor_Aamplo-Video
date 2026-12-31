# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Primitivas Compartilhadas de Estado Multi-Peer e Broadcast Intercalado — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Centraliza entre `SenderWorker` e `SubprocessSender`:
- Limites defensivos (`MAX_EXTRA_PEERS = 7`, TTL pre-PAKE `8.0 s`, TTL aprovacao `35.0 s`);
- Maquina de estados `PendingPeerHandshake` (retry 45 ms + fallback UDP/WSS Relay por `slot_id`);
- `broadcast_video_frame_interleaved` (*Shard & FEC Once por classe de MTU, Encrypt & Interleave <= 2 ms*);
- Coleta de estado SQP para `MultiPeerBitrateCoordinator`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import numpy as np

from src.dav.modules.transport_p2p.data_plane import (
    DataPlaneSender,
    PreparedVideoShards,
    prepare_video_shards,
)
from src.dav.modules.transport_p2p.sqp_controller import (
    MicroPacer,
    MultiPeerInterleavedPacer,
)

MAX_EXTRA_PEERS = 7               # 1 primario + 7 extras = 8 clientes simultaneos em P2P/LAN
MAX_PENDING_HANDSHAKES = 16
MAX_PENDING_PER_IP = 2
PENDING_HANDSHAKE_TTL_SEC = 8.0   # Expira handshakes PAKE nao confirmados (anti-DoS de slots)
PENDING_APPROVAL_TTL_SEC = 35.0   # Expira peers aguardando HostApprovalDialog (timeout modal 30s + margem)


class TripleFrameRing:
    """
    Anel Triple-Buffer O(1) sem copia sob mutex entre thread de captura (WGC) e thread de encode.
    - Produtor grava em `write_buffer()` fora do lock e chama `publish_write()` (permutacao O(1)).
    - Consumidor chama `acquire_latest(last_cap_id)` (permutacao O(1)), recebendo flag `is_new`
      para nunca re-codificar quadros repetidos nem disputar copia de 8.3 MB com D3D11/WGC.
    """

    def __init__(self, height: int, width: int, channels: int = 4):
        self.height = int(height)
        self.width = int(width)
        self._bufs = [
            np.zeros((self.height, self.width, int(channels)), dtype=np.uint8)
            for _ in range(3)
        ]
        self._write_idx: int = 0
        self._latest_idx: int = 1
        self._read_idx: int = 2
        self._cap_id: int = 0
        self._t_cap_start: float = 0.0
        self._t_cap_end: float = 0.0
        self._lock = threading.Lock()
        self.new_frame_evt = threading.Event()

    def write_buffer(self) -> np.ndarray:
        return self._bufs[self._write_idx]

    def publish_write(self, t_cap_start: float, t_cap_end: float) -> int:
        with self._lock:
            self._write_idx, self._latest_idx = self._latest_idx, self._write_idx
            self._cap_id += 1
            self._t_cap_start = t_cap_start
            self._t_cap_end = t_cap_end
            cid = self._cap_id
        self.new_frame_evt.set()
        return cid

    def acquire_latest(self, last_encoded_cap_id: int) -> Tuple[np.ndarray, int, float, float, bool]:
        with self._lock:
            cid = self._cap_id
            if cid == 0:
                return self._bufs[self._read_idx], 0, 0.0, 0.0, False
            if cid != last_encoded_cap_id:
                self._read_idx, self._latest_idx = self._latest_idx, self._read_idx
                self.new_frame_evt.clear()
                return self._bufs[self._read_idx], cid, self._t_cap_start, self._t_cap_end, True
            return self._bufs[self._read_idx], cid, self._t_cap_start, self._t_cap_end, False

    @property
    def cap_id(self) -> int:
        return self._cap_id

    def reset(self) -> None:
        with self._lock:
            self._cap_id = 0
            self._t_cap_start = 0.0
            self._t_cap_end = 0.0
            self.new_frame_evt.clear()


@dataclass
class PendingPeerHandshake:
    """Tentativa concorrente de pareamento P2P/Relay para cliente adicional (`2..8`)."""

    candidates: List[Tuple[str, int, str]]
    dp: DataPlaneSender
    relay_slot_id: int = 0
    node_name: str = "Cliente Adicional"
    legacy_peer: bool = False
    client_version: str = ""
    created_at: float = field(default_factory=time.monotonic)
    last_punch_sent: float = 0.0
    last_relay_bind: float = 0.0
    ws_fallback_sent: bool = False
    source_ips: Set[str] = field(default_factory=set)

    @property
    def endpoint_set(self) -> Set[Tuple[str, int]]:
        return {(ip, int(p)) for ip, p, _ in self.candidates}


def broadcast_video_frame_interleaved(
    active_dps: List[DataPlaneSender],
    compressed_payload: bytes,
    *,
    is_keyframe: bool,
    frame_interval_sec: float,
    pir_mode: bool = False,
    stop_check: Optional[Callable[[], bool]] = None,
) -> Tuple[int, int, int]:
    """
    Executa *Shard & FEC Once, Encrypt & Interleave* para `1..8` peers confirmados e aprovados:
    1. Agrupa peers por `max_chunk` (`1300 B` IPv4 direto vs. `1150 B` IPv6/Relay -> max 2 grupos);
    2. Fatiamento e calculo Cauchy Reed-Solomon GF(2^8) executados uma unica vez por grupo MTU;
    3. Cifragem ChaCha20-Poly1305 independente por peer usando seu `_CipherEpoch` lock-free;
    4. Despacho intercalado round-robin em orcamento unico `<= 2.0 ms` (evita `N x pacing`).
    Retorna `(total_pkts_sent, total_bytes_sent, max_fec_parity_m)`.
    """
    if not active_dps or not compressed_payload:
        return 0, 0, 0

    # Fast-path 1 peer: preserva caminho direto zero-overhead
    if len(active_dps) == 1:
        dp0 = active_dps[0]
        return dp0.send_video_frame(
            compressed_payload,
            is_keyframe=is_keyframe,
            frame_interval_sec=frame_interval_sec,
            pir_mode=pir_mode,
            stop_check=stop_check,
        )

    ts_us = int(time.time_ns() // 1000)
    by_mtu: Dict[int, List[DataPlaneSender]] = {}
    for dp in active_dps:
        if dp.pake.cipher is None or not dp.pake.confirmed:
            continue
        by_mtu.setdefault(int(dp.max_chunk), []).append(dp)

    if not by_mtu:
        return 0, 0, 0

    peer_batches: List[Tuple[MicroPacer, List[bytes]]] = []
    peer_refs: List[Tuple[DataPlaneSender, int]] = []
    max_m_global = 0
    max_k_global = 0
    any_congested = False

    for mtu, group_dps in by_mtu.items():
        k_est = max(1, (len(compressed_payload) + mtu - 1) // mtu)
        if k_est > max_k_global:
            max_k_global = k_est
        peer_m_list: List[int] = []
        for dp in group_dps:
            m_val = dp.choose_fec_parity(k_est, is_keyframe)
            peer_m_list.append(m_val)
            if (dp.sqp.loss_rate >= 0.015) or (dp.sqp.owd_gradient_ms >= 5.0):
                any_congested = True
        grp_max_m = max(peer_m_list) if peer_m_list else 0
        if grp_max_m > max_m_global:
            max_m_global = grp_max_m

        prepared: Optional[PreparedVideoShards] = prepare_video_shards(
            compressed_payload,
            max_chunk=mtu,
            is_keyframe=is_keyframe,
            max_parity_m=grp_max_m,
            ts_us=ts_us,
        )
        if prepared is None:
            continue

        for dp, want_m in zip(group_dps, peer_m_list):
            dgrams, fid, used_m = dp.build_encrypted_video_datagrams(
                prepared,
                parity_count=want_m,
                pir_mode=pir_mode,
            )
            if dgrams:
                peer_batches.append((dp.pacer, dgrams))
                peer_refs.append((dp, fid))
                if used_m > max_m_global:
                    max_m_global = used_m

    if not peer_batches:
        return 0, 0, max_m_global

    large_burst = is_keyframe or (max_k_global >= 28)
    eff_span = min(0.0045, max(0.0020, max_k_global * 0.000028)) if large_burst else 0.0020
    sent_pkts, total_bytes, per_peer_bytes = MultiPeerInterleavedPacer.send_interleaved(
        peer_batches,
        max_span_sec=eff_span,
        cut_through=(not large_burst) and (not any_congested),
        stop_check=stop_check,
    )
    for (dp, fid), p_bytes in zip(peer_refs, per_peer_bytes):
        dp.record_video_frame_dispatched(fid, p_bytes)

    return sent_pkts, total_bytes, max_m_global
