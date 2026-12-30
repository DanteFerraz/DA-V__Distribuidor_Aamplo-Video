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
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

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
    any_heavy_loss = False

    for mtu, group_dps in by_mtu.items():
        k_est = max(1, (len(compressed_payload) + mtu - 1) // mtu)
        peer_m_list: List[int] = []
        for dp in group_dps:
            m_val = dp.choose_fec_parity(k_est, is_keyframe)
            peer_m_list.append(m_val)
            if (dp.sqp.loss_rate >= 0.08) and (dp.sqp.owd_gradient_ms >= 15.0):
                any_heavy_loss = True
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

    sent_pkts, total_bytes, per_peer_bytes = MultiPeerInterleavedPacer.send_interleaved(
        peer_batches,
        max_span_sec=0.002,
        cut_through=not any_heavy_loss,
        stop_check=stop_check,
    )
    for (dp, fid), p_bytes in zip(peer_refs, per_peer_bytes):
        dp.record_video_frame_dispatched(fid, p_bytes)

    return sent_pkts, total_bytes, max_m_global
