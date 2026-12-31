# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Motor de Transmissao Modular em Thread (SenderWorker) — DA-V v4.6
Autor: Dante Ferraz (MonoTech)

Usa o DataPlaneSender unificado: Handshake PAKE (CPace-X25519), AEAD ChaCha20-Poly1305,
FEC sistematico GF(2^8), controle de congestionamento SQP+Salsify, MicroPacer e Audio TX.
"""

from __future__ import annotations

import collections
import json
import logging
import select
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import numpy as np

from src.dav.modules.capture.base import BaseCapturer
from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.host_cursor_probe import HostCursorProbe
from src.dav.modules.remote_desktop.injector_base import ActiveInputLease, MonitorBounds
from src.dav.modules.remote_desktop.protocol import (
    EvType,
    InputEventPacket,
    WsMsgType,
    pack_input_echo,
)
from src.dav.modules.remote_desktop.security_gate import (
    DEFAULT_PROTECTED_HOST_COMBOS,
    SecurityAuditLog,
    SecurityGate,
    WorkspacePermissions,
)
from src.dav.modules.remote_desktop.service import RemoteDesktopService
from src.dav.modules.remote_desktop.unattended_store import sanitize_unattended_permissions
from src.dav.modules.remote_desktop.workspace_agent import WorkspaceAgent
from src.dav.modules.stream_engine.multipeer_state import (
    MAX_EXTRA_PEERS,
    MAX_PENDING_HANDSHAKES,
    MAX_PENDING_PER_IP,
    PENDING_APPROVAL_TTL_SEC,
    PENDING_HANDSHAKE_TTL_SEC,
    PendingPeerHandshake,
    broadcast_video_frame_interleaved,
)
from src.dav.modules.transport_p2p.blind_relay import (
    MAGIC_RLY2,
    MAGIC_RLY3,
    RelayPacketFramer,
    normalize_pin,
    unpack_ws_slot_frame,
    unwrap_relay_packet,
)
from src.dav.modules.transport_p2p.candidates import is_lan_address
from src.dav.modules.transport_p2p.crypto_pake import (
    MAGIC_PAKE_ACK,
    MAGIC_PAKE_SYN,
    PakeRateLimiter,
    StatelessCookieManager,
)
from src.dav.modules.transport_p2p.data_plane import (
    MAGIC_SALT_REQ1,
    DataPlaneSender,
    SaltProbeRateLimiter,
    build_salt_probe_response_v1,
    verify_salt_probe_request_v1,
)
from src.dav.modules.transport_p2p.dualstack import (
    canonicalize_ip,
    format_url_host,
    is_ipv6_address,
    is_overlay_address,
    normalize_recv_addr,
    resolve_host_all_ips,
    sendto_dualstack,
)
from src.dav.modules.transport_p2p.http_tunnel_relay import HttpTunnelRelayClient
from src.dav.modules.transport_p2p.packetizer import MAGIC_RLY
from src.dav.modules.transport_p2p.sqp_controller import MultiPeerBitrateCoordinator
from src.dav.modules.universal_input.gamepad_virtual_hub import VirtualGamepadHub
from src.dav.modules.universal_input.models import (
    ClientKeyboardProfileDTO,
    GamepadStateDTO,
    RumbleAckDTO,
    RumbleRequestDTO,
)

logger = logging.getLogger("DAV.StreamEngine.Sender")


class SenderWorker:
    """Controlador de streaming ativo no lado transmissor sobre o Data Plane v4.6."""

    def __init__(
        self,
        sock: socket.socket,
        capturer: BaseCapturer,
        encoder: VideoEncoder,
        pin: str,
        target_ip: str = "",
        target_port: int = 9000,
        candidates: Optional[List[Tuple[str, int, str]]] = None,
        relay_addr: Optional[Tuple[str, int]] = None,
        on_route_locked: Optional[Callable[[str, int, str], None]] = None,
        on_stats: Optional[Callable[[Dict[str, Any]], None]] = None,
        audio_capturer: Optional[Any] = None,
        audio_encoder: Optional[Any] = None,
        audio_enabled: bool = False,
        input_injector: Optional[Any] = None,
        security_gate: Optional[SecurityGate] = None,
        workspace_agent: Optional[WorkspaceAgent] = None,
        initial_permissions: Optional[Dict[str, bool]] = None,
        on_remote_event: Optional[Callable[[str, Any], None]] = None,
        require_host_approval: bool = False,
        relay_token: str = "",
        auth_mode: str = "interactive",
        host_id: str = "",
        auth_salt_hex: str = "",
        unattended_perms: Optional[Dict[str, bool]] = None,
        standby_capture: bool = False,
        routing_pin: str = "",
        relay_proto: int = 3,
    ):
        self.sock = sock
        self.capturer = capturer
        self.encoder = encoder
        self.pin = pin
        self.auth_mode = "unattended" if str(auth_mode).lower() == "unattended" else "interactive"
        self.host_id = str(host_id or "")
        # Separacao estrita D1-A: `routing_pin` vai ao Relay; `pin` fica local no PAKE
        self.routing_pin = normalize_pin(routing_pin or host_id or pin)
        self.clean_pin = self.routing_pin
        self.auth_salt_hex = str(auth_salt_hex or "")
        self._unattended_perms = sanitize_unattended_permissions(unattended_perms or initial_permissions)
        self._standby_capture = bool(standby_capture or (self.auth_mode == "unattended" and not target_ip))
        self._capturer_started = False
        self.require_host_approval = False if self.auth_mode == "unattended" else bool(require_host_approval)
        self._primary_approved: bool = not self.require_host_approval
        self._primary_approval_requested: bool = False
        self._rate_limiter = PakeRateLimiter()
        self._extra_cookies = StatelessCookieManager()
        self._salt_rl = SaltProbeRateLimiter(max_per_window=5, window_sec=60.0)
        self._input_lease = ActiveInputLease(lease_sec=0.80)
        self._bitrate_coord = MultiPeerBitrateCoordinator()
        self._configured_bitrate_kbps = int(getattr(encoder, "bitrate_kbps", 12000) or 12000)
        self._last_bitrate_coord_mono: float = 0.0
        self._multi_peer_control_enabled: bool = True
        self._protected_host_combos = set(DEFAULT_PROTECTED_HOST_COMBOS)
        self._primary_relay_slot_id: int = 0
        self._primary_route_kind: str = "direct"
        self._primary_legacy_peer: bool = False
        self._primary_node_name: str = "Convidado Remoto"
        self._primary_client_version: str = ""
        self._last_pli_handled_mono: float = 0.0
        self._last_hb_sent_mono: float = 0.0
        self._last_rekey_check_mono: float = 0.0
        self._last_cursor_probe_mono: float = 0.0
        self._cursor_probe = HostCursorProbe(
            monitor_bounds=MonitorBounds(
                width=int(getattr(capturer, "width", 1920) or 1920),
                height=int(getattr(capturer, "height", 1080) or 1080),
            ),
            debounce_ticks=2,
        )
        self.target_ip = canonicalize_ip(target_ip) if target_ip else ""
        self.target_port = target_port
        self._target_ep: Optional[Tuple[str, int]] = (
            (self.target_ip, int(target_port)) if self.target_ip else None
        )
        self.candidates = list(candidates or [])
        self.relay_addr = (canonicalize_ip(relay_addr[0]), int(relay_addr[1])) if relay_addr else None
        self._relay_resolved_ips = resolve_host_all_ips(self.relay_addr[0]) if self.relay_addr else frozenset()
        self.relay_token: str = str(relay_token or "").strip()
        self.relay_proto: int = 3 if int(relay_proto or 3) >= 3 else 2
        self._relay_canonical_host: str = ""
        self._relay_framer = RelayPacketFramer(
            self.routing_pin,
            b"S",
            relay_token=self.relay_token,
            proto_level=self.relay_proto,
        )
        self.relay_http_base_url: Optional[str] = None
        self._http_relay: Optional[HttpTunnelRelayClient] = None
        self._http_rx_queue: "collections.deque[bytes]" = collections.deque(maxlen=512)
        self._use_http_relay = False
        self._last_relay_bind = 0.0
        self._primary_route_locked_emitted = False
        self._failed_auth_pairs: "collections.OrderedDict[Tuple[str, bytes], float]" = collections.OrderedDict()
        self._last_lockout_emit: Dict[str, float] = {}
        self._last_reject_sent: Dict[Tuple[bytes, str], float] = {}
        self._pending_extra_cands: List[Tuple[str, int, str]] = []
        self._pending_extra_started: float = 0.0
        self.on_route_locked = on_route_locked
        self.on_stats = on_stats
        self.on_remote_event = on_remote_event

        self.audio_capturer = audio_capturer
        self.audio_encoder = audio_encoder
        self._audio_muted = not bool(audio_enabled)

        try:
            self.sock.setblocking(False)
        except Exception:
            pass
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
        except Exception:
            pass
        if hasattr(socket, "SO_PRIORITY"):
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, 6)
            except Exception:
                pass

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._ctrl_thread: Optional[threading.Thread] = None
        self._audio_thread: Optional[threading.Thread] = None
        self._ctrl_lock = threading.Lock()
        self._input_wake_evt = threading.Event()
        self._punch_locked = False
        self._use_relay = False
        self._is_streaming_active = bool(target_ip)
        self._frame_buffer = np.zeros((capturer.height, capturer.width, 4), dtype=np.uint8)
        self._last_pake_probe = 0.0
        self._last_frame_sent_mono = 0.0
        self._echo_counter = 0
        self._pair_started_mono = time.monotonic() if candidates else 0.0
        self._extra_peers: Dict[bytes, Dict[str, Any]] = {}
        self._pending_handshakes: "collections.deque[PendingPeerHandshake]" = collections.deque(
            maxlen=MAX_PENDING_HANDSHAKES
        )
        self._pending_extra_dp: Optional[DataPlaneSender] = None
        self.client_keyboard_profiles: Dict[str, Dict[str, str]] = {}

        self.dp = DataPlaneSender(
            pin=pin,
            send_raw_fn=self._send_packet,
            initial_bitrate_kbps=encoder.bitrate_kbps,
            fps=capturer.fps,
        )
        if self.target_ip:
            self.dp.set_target_mtu_for_ip(self.target_ip)

        init_perms = (
            self._unattended_perms
            if self.auth_mode == "unattended"
            else WorkspacePermissions.from_dict(initial_permissions or {})
        )
        self.security_gate = security_gate or SecurityGate(
            initial_perms=init_perms,
            allow_shell_policy=False if self.auth_mode == "unattended" else None,
        )
        self._primary_last_seen = time.monotonic()
        if input_injector is not None:
            self.input_injector = input_injector
        else:
            rd_svc = RemoteDesktopService()
            inj_res = rd_svc.create_injector()
            self.input_injector = inj_res.data
        if self.input_injector is not None and getattr(self.input_injector, "is_elevated", False):
            self.security_gate.update_permissions(admin_elevated=True)

        self.workspace_agent = workspace_agent or WorkspaceAgent(
            gate=self.security_gate,
            on_clipboard_rx=lambda txt: self._emit_remote("clipboard", txt),
            on_file_status=lambda st: self._emit_remote("file_status", st),
            send_wire_fn=lambda wf: self.dp.send_workspace_datagram(wf),
        )
        if self.workspace_agent._send_wire is None:
            self.workspace_agent.set_send_wire_fn(lambda wf: self.dp.send_workspace_datagram(wf))

        self.gamepad_hub = VirtualGamepadHub(
            on_rumble_to_peer=self._send_rumble_to_peer,
            on_roster_changed=lambda roster: self._emit_remote("gamepad_roster", roster),
        )

    def start(self) -> None:
        self._running = True
        if not self._standby_capture:
            self.capturer.start()
            self._capturer_started = True
        self._ctrl_thread = threading.Thread(target=self._control_rx_loop, daemon=True, name="DAV-Sender-CtrlRX")
        self._ctrl_thread.start()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="DAV-Sender-Loop")
        self._thread.start()
        if self.audio_capturer is not None and self.audio_encoder is not None:
            self._audio_thread = threading.Thread(target=self._audio_tx_loop, daemon=True, name="DAV-Sender-Audio")
            self._audio_thread.start()

    def stop(self) -> None:
        self._running = False
        self._stop_http_relay()
        try:
            self.sock.close()
        except Exception:
            pass
        if self._ctrl_thread and self._ctrl_thread.is_alive():
            self._ctrl_thread.join(timeout=0.3)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.6)
        if self._audio_thread and self._audio_thread.is_alive():
            self._audio_thread.join(timeout=0.4)
        try:
            self.gamepad_hub.close()
        except Exception:
            pass
        for entry in list(self._extra_peers.values()):
            try:
                entry["ws_agent"].close()
            except Exception:
                pass
        self._extra_peers.clear()
        try:
            self.workspace_agent.close()
        except Exception:
            pass
        if self.input_injector is not None:
            try:
                self.input_injector.close()
            except Exception:
                pass
        self.capturer.close()
        self._capturer_started = False
        self.encoder.close()
        if self.audio_encoder is not None:
            try:
                self.audio_encoder.close()
            except Exception:
                pass
        if self.audio_capturer is not None:
            try:
                self.audio_capturer.close()
            except Exception:
                pass

    def set_audio_muted(self, muted: bool) -> None:
        self._audio_muted = bool(muted)

    def _emit_remote(self, kind: str, payload: Any) -> None:
        if self.on_remote_event is not None:
            try:
                self.on_remote_event(kind, payload)
            except Exception:
                pass

    def has_any_confirmed_peer(self) -> bool:
        if self.dp.pake.confirmed and self._primary_approved:
            return True
        return any(e["dp"].pake.confirmed and e.get("approved", False) for e in list(self._extra_peers.values()))

    def approve_peer(self, peer_id: str, grant_control: Optional[bool] = None) -> bool:
        if peer_id == "peer:primary":
            if grant_control is not None:
                self.security_gate.update_permissions(
                    allow_keyboard=bool(grant_control),
                    allow_mouse=bool(grant_control),
                )
            elif self._primary_legacy_peer:
                self.security_gate.update_permissions(allow_keyboard=False, allow_mouse=False)
            self._primary_approved = True
            self._is_streaming_active = True
            self.request_keyframe()
            if self.dp.pake.confirmed:
                self.workspace_agent.broadcast_permissions()
            SecurityAuditLog.record("peer_approved", {"peer_id": peer_id, "ip": self.target_ip})
            self._emit_peer_roster()
            return True
        for ex in list(self._extra_peers.values()):
            if ex["peer_id"] == peer_id:
                if grant_control is not None:
                    ex["gate"].update_permissions(
                        allow_keyboard=bool(grant_control),
                        allow_mouse=bool(grant_control),
                        allow_gamepad=bool(self.security_gate.permissions.allow_gamepad) if grant_control else False,
                    )
                elif ex.get("legacy_peer"):
                    ex["gate"].update_permissions(allow_keyboard=False, allow_mouse=False)
                elif self._multi_peer_control_enabled:
                    ex["gate"].update_permissions(
                        allow_keyboard=bool(self.security_gate.permissions.allow_keyboard),
                        allow_mouse=bool(self.security_gate.permissions.allow_mouse),
                        allow_gamepad=bool(self.security_gate.permissions.allow_gamepad),
                    )
                ex["approved"] = True
                self._is_streaming_active = True
                self.request_keyframe()
                if ex["dp"].pake.confirmed:
                    ex["ws_agent"].broadcast_permissions()
                SecurityAuditLog.record("peer_approved", {"peer_id": peer_id, "ip": ex["addr"][0]})
                self._emit_peer_roster()
                return True
        return False

    def reject_peer(self, peer_id: str, block_ip: bool = False) -> bool:
        if peer_id == "peer:primary":
            bad_ip = self.target_ip
            if block_ip and bad_ip:
                self._rate_limiter.block_ip(bad_ip, duration_sec=600.0)
            self._primary_approved = False
            self._primary_approval_requested = False
            self._punch_locked = False
            self._target_ep = None
            self.target_ip = ""
            self.dp = DataPlaneSender(
                pin=self.pin,
                send_raw_fn=self._send_packet,
                initial_bitrate_kbps=self.encoder.bitrate_kbps,
                fps=self.capturer.fps,
            )
            SecurityAuditLog.record("peer_rejected", {"peer_id": peer_id, "ip": bad_ip, "blocked": block_ip})
            return True
        for p_k, ex in list(self._extra_peers.items()):
            if ex["peer_id"] == peer_id:
                bad_ip = ex["addr"][0]
                if block_ip and bad_ip:
                    self._rate_limiter.block_ip(bad_ip, duration_sec=600.0)
                ex["ws_agent"].close()
                del self._extra_peers[p_k]
                SecurityAuditLog.record("peer_rejected", {"peer_id": peer_id, "ip": bad_ip, "blocked": block_ip})
                return True
        return False

    def _is_udp_relay_addr(self, addr: Optional[Tuple[str, int]]) -> bool:
        """Identifica datagramas oriundos do Blind Relay UDP comparando FQDN e todos os IPs A/AAAA resolvidos."""
        if not self.relay_addr or not addr:
            return False
        if int(addr[1]) != int(self.relay_addr[1]):
            return False
        ip_c = canonicalize_ip(addr[0])
        return ip_c == self.relay_addr[0] or ip_c in self._relay_resolved_ips

    def _record_pake_ip_failure(self, src_ip: str, p_nonce: bytes) -> bool:
        if not src_ip:
            return False
        now_m = time.monotonic()
        key = (src_ip, bytes(p_nonce[:16]))
        prev_ts = self._failed_auth_pairs.get(key)
        if prev_ts is not None and (now_m - prev_ts) <= 60.0:
            return False
        self._failed_auth_pairs[key] = now_m
        self._failed_auth_pairs.move_to_end(key)
        while len(self._failed_auth_pairs) > 128:
            self._failed_auth_pairs.popitem(last=False)
        return self._rate_limiter.record_failure(src_ip, now_mono=now_m)

    def _emit_lockout_throttled(self, src_ip: str, peer_id: Optional[str] = None) -> None:
        now_m = time.monotonic()
        last_ts = self._last_lockout_emit.get(src_ip, 0.0)
        if (now_m - last_ts) < 30.0:
            return
        self._last_lockout_emit[src_ip] = now_m
        if len(self._last_lockout_emit) > 256:
            self._last_lockout_emit.clear()
        ev_name = "unattended_auth_failed" if self.auth_mode == "unattended" else "pake_lockout"
        audit_payload: Dict[str, Any] = {"ip": src_ip}
        if peer_id:
            audit_payload["peer_id"] = peer_id
        SecurityAuditLog.record(ev_name, audit_payload)
        self._emit_remote("security_lockout", {"ip": src_ip, "has_active_peers": self.has_any_confirmed_peer()})

    def _send_pake_reject_throttled(
        self,
        rej_pkt: Optional[bytes],
        p_nonce: bytes,
        addr: Tuple[str, int],
        from_http_relay: bool,
        from_udp_relay: bool,
        rx_slot_id: int,
    ) -> None:
        if not rej_pkt or len(p_nonce) != 16:
            return
        now_m = time.monotonic()
        r_key = "ws" if from_http_relay else ("udp_rly" if from_udp_relay else f"dir:{addr[0]}")
        tk = (p_nonce, r_key)
        if (now_m - self._last_reject_sent.get(tk, 0.0)) < 0.5:
            return
        self._last_reject_sent[tk] = now_m
        if len(self._last_reject_sent) > 256:
            self._last_reject_sent.clear()
        if from_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(rej_pkt, target_slot_id=rx_slot_id)
        elif from_udp_relay and self.relay_addr:
            sendto_dualstack(
                self.sock,
                self._relay_framer.wrap(rej_pkt, target_slot_id=rx_slot_id),
                self.relay_addr[0],
                self.relay_addr[1],
            )
        else:
            sendto_dualstack(self.sock, rej_pkt, addr[0], int(addr[1]))

    def _send_to_addr(self, pkt: bytes, addr: Optional[Tuple[str, int]], relay_slot_id: int = 0) -> None:
        if not addr:
            return
        if addr[0] == "http-relay":
            if self._http_relay is not None:
                self._http_relay.send_datagram(pkt, target_slot_id=int(relay_slot_id or 0))
            return
        if self._is_udp_relay_addr(addr) and self.relay_addr:
            sendto_dualstack(
                self.sock,
                self._relay_framer.wrap(pkt, target_slot_id=int(relay_slot_id or 0)),
                self.relay_addr[0],
                self.relay_addr[1],
            )
            return
        sendto_dualstack(self.sock, pkt, addr[0], int(addr[1]))

    def _send_to_peer_entry(self, entry: Dict[str, Any], pkt: bytes) -> None:
        rk = str(entry.get("route_kind") or "direct")
        sid = int(entry.get("relay_slot_id") or 0)
        if rk == "ws_relay" and self._http_relay is not None:
            self._http_relay.send_datagram(pkt, target_slot_id=sid)
            return
        if rk == "udp_relay" and self.relay_addr:
            sendto_dualstack(
                self.sock,
                self._relay_framer.wrap(pkt, target_slot_id=sid),
                self.relay_addr[0],
                self.relay_addr[1],
            )
            return
        self._send_to_addr(pkt, entry.get("addr"), relay_slot_id=sid)

    def set_protected_host_combos(self, combos) -> None:
        cleaned = set(DEFAULT_PROTECTED_HOST_COMBOS)
        for mods, hid in combos:
            if int(hid) > 0:
                cleaned.add((int(mods) & 0x0F, int(hid)))
        self._protected_host_combos = cleaned
        self.security_gate.set_protected_host_combos(cleaned)
        for ex in list(self._extra_peers.values()):
            ex["gate"].set_protected_host_combos(cleaned)
        if self.input_injector is not None and hasattr(self.input_injector, "set_protected_host_combos"):
            self.input_injector.set_protected_host_combos(cleaned)

    def get_peer_roster(self) -> List[Dict[str, Any]]:
        roster: List[Dict[str, Any]] = []
        driver = self._input_lease.current_owner()
        if self.dp.pake.confirmed and self._primary_approved:
            roster.append({
                "peer_id": "peer:primary",
                "node_name": self._primary_node_name,
                "ip": self.target_ip,
                "port": int(self.target_port or 0),
                "route_kind": self._primary_route_kind,
                "relay_slot_id": self._primary_relay_slot_id,
                "sas_code": self.dp.pake.sas_code,
                "legacy_peer": self._primary_legacy_peer,
                "client_version": self._primary_client_version,
                "is_kbm_driver": driver == "peer:primary",
                "perms": self.security_gate.permissions.to_dict(),
            })
        for ex in list(self._extra_peers.values()):
            if ex["dp"].pake.confirmed and ex.get("approved"):
                roster.append({
                    "peer_id": ex["peer_id"],
                    "node_name": str(ex.get("node_name") or "Cliente Adicional"),
                    "ip": ex["addr"][0],
                    "port": int(ex["addr"][1]),
                    "route_kind": str(ex.get("route_kind") or "direct"),
                    "relay_slot_id": int(ex.get("relay_slot_id") or 0),
                    "sas_code": ex["dp"].pake.sas_code,
                    "legacy_peer": bool(ex.get("legacy_peer", False)),
                    "client_version": str(ex.get("client_version") or ""),
                    "is_kbm_driver": driver == ex["peer_id"],
                    "perms": ex["gate"].permissions.to_dict(),
                })
        return roster

    def _emit_peer_roster(self) -> None:
        self._emit_remote("peer_roster", self.get_peer_roster())

    def _start_http_relay_if_needed(self) -> None:
        if self._http_relay is not None or not self.relay_http_base_url or not self.routing_pin:
            return

        def _on_http_pkt(raw_pkt: bytes) -> None:
            self._http_rx_queue.append(raw_pkt)

        def _on_http_conn() -> None:
            if not self.dp.pake.confirmed:
                self._use_http_relay = True
                self.dp.set_target_mtu_for_ip("", use_relay=True)
                if self._primary_approved:
                    self._is_streaming_active = True
                if self._http_relay is not None:
                    self._http_relay.send_datagram(self.dp.build_pake_syn())
                if self.on_route_locked:
                    h = self.relay_addr[0] if self.relay_addr else (self.relay_http_base_url or "relay")
                    p = self.relay_addr[1] if self.relay_addr else 443
                    mode_lbl = (
                        "Blind Relay WSS"
                        if (self._http_relay is not None and self._http_relay.transport_mode == "ws")
                        else "Blind Relay HTTP"
                    )
                    self.on_route_locked(str(h), int(p), mode_lbl)

        self._http_relay = HttpTunnelRelayClient(
            base_url=self.relay_http_base_url,
            pin=self.routing_pin,
            role="S",
            on_packet_rx=_on_http_pkt,
            on_connected=_on_http_conn,
            relay_token=self.relay_token,
            prefer_websocket=True,
            proto_version="5.4.0",
            canonical_host=self._relay_canonical_host,
            multiplex_slots=True,
        )
        self._http_relay.start()

    def _stop_http_relay(self) -> None:
        if self._http_relay is not None:
            try:
                self._http_relay.stop()
            except Exception:
                pass
            self._http_relay = None
        self._use_http_relay = False

    def _create_extra_peer_entry(
        self,
        peer_nonce: bytes,
        addr: Tuple[str, int],
        dp_inst: Optional[DataPlaneSender] = None,
        *,
        route_kind: str = "direct",
        relay_slot_id: int = 0,
        legacy_peer: bool = False,
        client_version: str = "",
        node_name: str = "Cliente Adicional",
    ) -> Dict[str, Any]:
        host_perms = self.security_gate.permissions
        if self.auth_mode == "unattended":
            peer_gate = SecurityGate(
                initial_perms=sanitize_unattended_permissions(host_perms.to_dict()),
                allow_shell_policy=False,
            )
            approved_init = True
        else:
            # Isolamento Zero-Trust (CRIT-05): peer adicional recebe SecurityGate proprio.
            # Arquivos, clipboard, shell e admin NUNCA sao herdados do peer primario;
            # clientes legados v5.3 iniciam sempre sem teclado/mouse por padrao.
            approved_init = not self.require_host_approval
            if approved_init and self._multi_peer_control_enabled and not legacy_peer:
                allow_k = bool(host_perms.allow_keyboard)
                allow_m = bool(host_perms.allow_mouse)
                allow_gp = bool(host_perms.allow_gamepad)
            else:
                allow_k = False
                allow_m = False
                allow_gp = False
            peer_gate = SecurityGate(
                initial_perms=WorkspacePermissions(
                    allow_keyboard=allow_k,
                    allow_mouse=allow_m,
                    allow_gamepad=allow_gp,
                )
            )
        peer_gate.set_protected_host_combos(self._protected_host_combos)
        now_m = time.monotonic()
        entry: Dict[str, Any] = {
            "peer_id": f"peer:{peer_nonce.hex()[:12]}",
            "addr": (addr[0], int(addr[1])),
            "route_kind": str(route_kind or "direct"),
            "relay_slot_id": int(relay_slot_id or 0),
            "legacy_peer": bool(legacy_peer),
            "client_version": str(client_version or ""),
            "node_name": str(node_name or "Cliente Adicional"),
            "created_at": now_m,
            "confirmed_at": 0.0,
            "last_seen": now_m,
            "gate": peer_gate,
            "approved": approved_init,
            "approval_requested": False,
        }
        dp_obj = dp_inst or DataPlaneSender(
            pin=self.pin,
            send_raw_fn=lambda raw, ep=entry: self._send_to_peer_entry(ep, raw),
            initial_bitrate_kbps=self.encoder.bitrate_kbps,
            fps=self.capturer.fps,
        )
        dp_obj.pacer._send_fn = lambda raw, ep=entry: self._send_to_peer_entry(ep, raw)
        dp_obj.set_target_mtu_for_ip(addr[0], use_relay=(route_kind != "direct"))
        ws_obj = WorkspaceAgent(
            gate=peer_gate,
            on_clipboard_rx=lambda txt: self._emit_remote("clipboard", txt),
            on_file_status=lambda st: self._emit_remote("file_status", st),
            send_wire_fn=lambda wf, d=dp_obj: d.send_workspace_datagram(wf),
        )
        entry["dp"] = dp_obj
        entry["ws_agent"] = ws_obj
        return entry

    def _send_rumble_to_peer(self, peer_id: str, rumble_payload: bytes) -> None:
        if peer_id == "peer:primary":
            if self.dp.pake.confirmed:
                wf = self.workspace_agent.channel.send_unreliable(WsMsgType.GAMEPAD_RUMBLE, rumble_payload)
                self.dp.send_workspace_datagram(wf)
            return
        for entry in list(self._extra_peers.values()):
            if entry["peer_id"] == peer_id and entry["dp"].pake.confirmed:
                wf = entry["ws_agent"].channel.send_unreliable(WsMsgType.GAMEPAD_RUMBLE, rumble_payload)
                entry["dp"].send_workspace_datagram(wf)
                return

    def _broadcast_permissions_all(self) -> None:
        if self.dp.pake.confirmed:
            self.workspace_agent.broadcast_permissions()
        for entry in list(self._extra_peers.values()):
            if entry["dp"].pake.confirmed:
                entry["ws_agent"].broadcast_permissions()

    def trigger_gamepad_rumble_test(self, host_slot: Optional[int] = None) -> bool:
        dispatches = self.gamepad_hub.trigger_test_rumble(host_slot=host_slot)
        if host_slot is None and not dispatches:
            raw_req = RumbleRequestDTO(
                local_slot=0xFF,
                is_test_pulse=True,
                low_freq_u16=52000,
                high_freq_u16=38000,
                duration_ms=500,
            ).pack()
            sent_any = False
            if self.dp.pake.confirmed:
                self._send_rumble_to_peer("peer:primary", raw_req)
                sent_any = True
            for entry in list(self._extra_peers.values()):
                if entry["dp"].pake.confirmed:
                    self._send_rumble_to_peer(entry["peer_id"], raw_req)
                    sent_any = True
            return sent_any
        return bool(dispatches)

    def set_remote_permissions(self, **perms: bool) -> Dict[str, bool]:
        prev = self.security_gate.permissions
        updated = self.security_gate.update_permissions(**perms)
        # Propaga alteracoes globais de controle (teclado, mouse, gamepad) aos peers extras
        # mantendo arquivos, clipboard, shell e admin isolados no gate de cada peer.
        extra_delta: Dict[str, bool] = {}
        if any(k in perms and perms[k] is not None for k in ("allow_keyboard", "allow_input")):
            extra_delta["allow_keyboard"] = bool(updated.allow_keyboard)
        if any(k in perms and perms[k] is not None for k in ("allow_mouse", "allow_input")):
            extra_delta["allow_mouse"] = bool(updated.allow_mouse)
        if "allow_gamepad" in perms and perms["allow_gamepad"] is not None:
            extra_delta["allow_gamepad"] = bool(updated.allow_gamepad)
        if extra_delta:
            for ex in list(self._extra_peers.values()):
                ex["gate"].update_permissions(**extra_delta)
        if self.input_injector is not None:
            if prev.allow_keyboard and not updated.allow_keyboard:
                self.input_injector.release_keyboard()
            if prev.allow_mouse and not updated.allow_mouse:
                self.input_injector.release_mouse()
        if not updated.allow_keyboard and not updated.allow_mouse:
            self._input_lease.clear()
        if not updated.allow_gamepad:
            self.gamepad_hub.release_all_neutral()
        self._broadcast_permissions_all()
        snap = updated.to_dict()
        self._emit_remote("permissions", snap)
        self._emit_peer_roster()
        return snap

    def set_peer_permissions(self, peer_id: str, **perms: bool) -> Optional[Dict[str, bool]]:
        if peer_id == "peer:primary":
            prev = self.security_gate.permissions
            updated = self.security_gate.update_permissions(**perms)
            if self.input_injector is not None:
                if prev.allow_keyboard and not updated.allow_keyboard:
                    self.input_injector.release_keyboard(peer_id="peer:primary")
                if prev.allow_mouse and not updated.allow_mouse:
                    self.input_injector.release_mouse(peer_id="peer:primary")
            if not updated.allow_keyboard and not updated.allow_mouse:
                self._input_lease.release_owner("peer:primary")
            if self.dp.pake.confirmed and self._primary_approved:
                self.workspace_agent.broadcast_permissions()
            snap = updated.to_dict()
            self._emit_remote("permissions", snap)
            self._emit_peer_roster()
            return snap
        for ex in list(self._extra_peers.values()):
            if ex["peer_id"] == peer_id:
                prev = ex["gate"].permissions
                updated = ex["gate"].update_permissions(**perms)
                if self.input_injector is not None:
                    if prev.allow_keyboard and not updated.allow_keyboard:
                        self.input_injector.release_keyboard(peer_id=peer_id)
                    if prev.allow_mouse and not updated.allow_mouse:
                        self.input_injector.release_mouse(peer_id=peer_id)
                if not updated.allow_keyboard and not updated.allow_mouse:
                    self._input_lease.release_owner(peer_id)
                snap = updated.to_dict()
                if ex["dp"].pake.confirmed and ex.get("approved"):
                    ex["ws_agent"].broadcast_permissions()
                self._emit_peer_roster()
                return snap
        return None

    def panic_revoke_remote(self) -> Dict[str, bool]:
        updated = self.security_gate.panic_revoke_all()
        for ex in list(self._extra_peers.values()):
            ex["gate"].panic_revoke_all()
        self._input_lease.clear()
        if self.input_injector is not None:
            self.input_injector.release_all()
            if getattr(self.input_injector, "is_elevated", False):
                try:
                    self.input_injector.close()
                except Exception:
                    pass
                rd_svc = RemoteDesktopService()
                self.input_injector = rd_svc.create_injector().data
                if self.input_injector is not None and hasattr(self.input_injector, "set_protected_host_combos"):
                    self.input_injector.set_protected_host_combos(self._protected_host_combos)
        self.gamepad_hub.release_all_neutral()
        self._broadcast_permissions_all()
        snap = updated.to_dict()
        self._emit_remote("permissions", snap)
        self._emit_peer_roster()
        return snap

    def set_input_injector(self, new_injector: Any) -> None:
        old = self.input_injector
        self.input_injector = new_injector
        if old is not None and old is not new_injector:
            try:
                old.release_all()
            except Exception:
                pass
        is_elev = bool(new_injector is not None and getattr(new_injector, "is_elevated", False))
        self.set_remote_permissions(admin_elevated=is_elev)

    def send_clipboard_text(self, text: str) -> bool:
        if not self.security_gate.permissions.allow_clipboard or not self.dp.pake.confirmed:
            return False
        return bool(self.workspace_agent.build_clipboard_frames(text))

    def send_file(self, file_path: str) -> Optional[str]:
        if not self.security_gate.permissions.allow_files or not self.dp.pake.confirmed:
            return None
        tid, _ = self.workspace_agent.build_file_transfer_frames(file_path)
        return tid

    def update_target(self, new_ip: str, new_port: int) -> None:
        clean_ip = canonicalize_ip(str(new_ip).strip())
        port_i = int(new_port)
        self.target_ip = clean_ip
        self.target_port = port_i
        self._target_ep = (clean_ip, port_i) if clean_ip else None
        if clean_ip:
            self.dp.set_target_mtu_for_ip(clean_ip)
        self._use_relay = False
        self._stop_http_relay()
        self._punch_locked = False
        if clean_ip:
            self._is_streaming_active = True
            self._send_punch_burst()

    def request_keyframe(self) -> None:
        self.encoder.request_keyframe()

    def pair_peer(
        self,
        candidates: List[Tuple[str, int, str]],
        relay_info: Optional[Dict[str, Any]] = None,
        peer_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        meta = peer_meta or {}
        relay_slot_id = int(meta.get("relay_slot") or (relay_info or {}).get("slot_id") or 0)
        if relay_info and relay_info.get("host") and relay_info.get("port"):
            r_host = canonicalize_ip(str(relay_info["host"]))
            self.relay_addr = (r_host, int(relay_info["port"]))
            self._relay_resolved_ips = resolve_host_all_ips(r_host)
            if relay_info.get("token"):
                self.relay_token = str(relay_info["token"]).strip()
            if relay_info.get("proto"):
                self.relay_proto = 3 if int(relay_info["proto"]) >= 3 else 2
            if relay_info.get("canonical_host"):
                self._relay_canonical_host = str(relay_info["canonical_host"]).strip()
            self._relay_framer.update(
                routing_pin=self.routing_pin,
                relay_token=self.relay_token,
                proto_level=self.relay_proto,
            )
            if relay_info.get("http_base_url"):
                self.relay_http_base_url = str(relay_info["http_base_url"])
            elif not self.relay_http_base_url:
                self.relay_http_base_url = f"http://{format_url_host(r_host)}"

        new_ep_set = {(canonicalize_ip(ip), int(p)) for ip, p, _ in candidates}
        if self.dp.pake.confirmed:
            known_eps = set()
            if self._target_ep:
                known_eps.add(self._target_ep)
            for ip, p, _ in self.candidates:
                known_eps.add((canonicalize_ip(ip), int(p)))
            for ex in list(self._extra_peers.values()):
                known_eps.add(ex["addr"])
            if relay_slot_id == 0 and new_ep_set and (new_ep_set & known_eps):
                return
            if relay_slot_id > 0 and (
                self._primary_relay_slot_id == relay_slot_id
                or any(int(ex.get("relay_slot_id") or 0) == relay_slot_id for ex in self._extra_peers.values())
            ):
                return
            now_m = time.monotonic()
            for ph in list(self._pending_handshakes):
                if (relay_slot_id > 0 and ph.relay_slot_id == relay_slot_id) or (
                    new_ep_set and ph.endpoint_set == new_ep_set and (now_m - ph.created_at) < 6.0
                ):
                    return
            src_ips = {canonicalize_ip(ip) for ip, _, _ in candidates}
            # Limite anti-DoS por IP na fila de handshakes pendentes
            for sip in src_ips:
                if sum(1 for ph in self._pending_handshakes if sip in ph.source_ips) >= MAX_PENDING_PER_IP:
                    return
            dp_new = DataPlaneSender(
                pin=self.pin,
                send_raw_fn=lambda _raw: None,
                initial_bitrate_kbps=self.encoder.bitrate_kbps,
                fps=self.capturer.fps,
            )
            ph = PendingPeerHandshake(
                candidates=[(canonicalize_ip(ip), int(p), m) for ip, p, m in candidates],
                dp=dp_new,
                relay_slot_id=relay_slot_id,
                node_name=str(meta.get("node_name") or "Cliente Adicional")[:64],
                legacy_peer=bool(meta.get("legacy_peer", False)),
                client_version=str(meta.get("client_version") or ""),
                created_at=now_m,
                last_punch_sent=now_m,
                source_ips=src_ips,
            )
            self._pending_handshakes.append(ph)
            syn_ex = dp_new.build_pake_syn()
            for cip, cport, _ in ph.candidates:
                sendto_dualstack(self.sock, syn_ex, cip, int(cport))
            return

        if relay_slot_id > 0:
            self._primary_relay_slot_id = relay_slot_id
        if meta.get("node_name"):
            self._primary_node_name = str(meta["node_name"])[:64]
        self._primary_legacy_peer = bool(meta.get("legacy_peer", False))
        self._primary_client_version = str(meta.get("client_version") or "")
        cur_ep_set = {(canonicalize_ip(ip), int(p)) for ip, p, _ in self.candidates}
        if new_ep_set and new_ep_set == cur_ep_set and self._pair_started_mono > 0.0 and (time.monotonic() - self._pair_started_mono) < 12.0:
            self._send_punch_burst()
            return
        self.candidates = list(candidates)
        self._pair_started_mono = time.monotonic()
        self._last_relay_bind = 0.0
        self._send_punch_burst()

    def _send_lan_upgrade_probe(self) -> None:
        syn = self.dp.build_pake_syn()
        for ip, port, mode in self.candidates:
            if is_lan_address(ip) or is_overlay_address(ip) or mode == "ipv6":
                sendto_dualstack(self.sock, syn, ip, port)
        self._last_pake_probe = time.monotonic()

    def _send_punch_burst(self) -> None:
        syn = self.dp.build_pake_syn()
        for ip, port, _ in self.candidates:
            sendto_dualstack(self.sock, syn, ip, port)
        if self._use_relay and self.relay_addr:
            sendto_dualstack(
                self.sock,
                self._relay_framer.wrap(syn, target_slot_id=self._primary_relay_slot_id),
                self.relay_addr[0],
                self.relay_addr[1],
            )
        if self._use_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(syn, target_slot_id=self._primary_relay_slot_id)
        self._last_pake_probe = time.monotonic()

    def _audio_tx_loop(self) -> None:
        while self._running:
            try:
                pcm = self.audio_capturer.read_frame(timeout=0.025)
                if pcm is None:
                    continue
                if self._audio_muted or not self._is_streaming_active or not self.has_any_confirmed_peer():
                    continue
                use_lbrr = self.dp.sqp.loss_rate > 0.002
                enc_pkt = self.audio_encoder.encode(pcm, lbrr_active=use_lbrr)
                if enc_pkt:
                    if self.dp.pake.confirmed and self._primary_approved:
                        self.dp.send_audio_frame(enc_pkt, is_lbrr=use_lbrr)
                    for entry in list(self._extra_peers.values()):
                        if entry["dp"].pake.confirmed and entry.get("approved"):
                            entry["dp"].send_audio_frame(enc_pkt, is_lbrr=use_lbrr)
            except Exception:
                time.sleep(0.05)

    def _run_loop(self) -> None:
        frame_interval = 1.0 / float(max(1, self.capturer.fps))
        t_target = time.perf_counter() + frame_interval
        total_frames = 0
        total_packets = 0
        total_bytes = 0
        last_stat_time = time.perf_counter()

        while self._running:
            self._poll_incoming_control()

            now_m = time.monotonic()
            if not self.dp.pake.confirmed:
                if (now_m - self._last_pake_probe >= 0.04):
                    if self.target_ip:
                        self._send_packet(self.dp.build_pake_syn())
                        self._last_pake_probe = now_m
                    elif self.candidates or self._use_relay or self._use_http_relay:
                        self._send_punch_burst()
                if self.candidates and not self._punch_locked and self._pair_started_mono > 0.0:
                    elapsed_pair = now_m - self._pair_started_mono
                    if elapsed_pair >= 0.85 and self.relay_addr and not self._use_relay and (now_m - self._last_relay_bind >= 0.30):
                        sendto_dualstack(
                            self.sock,
                            self._relay_framer.wrap(b"BIND", target_slot_id=self._primary_relay_slot_id),
                            self.relay_addr[0],
                            self.relay_addr[1],
                        )
                        self._last_relay_bind = now_m
                    if elapsed_pair >= 1.70 and not self._use_relay and not self._use_http_relay and self.relay_http_base_url:
                        self._start_http_relay_if_needed()
            elif (
                self.dp.pake.confirmed
                and self.candidates
                and (now_m - getattr(self, "_pair_started_mono", 0.0) <= 6.0)
                and (self._use_relay or self._use_http_relay or not is_lan_address(self.target_ip))
                and (now_m - self._last_pake_probe >= 0.20)
            ):
                self._send_lan_upgrade_probe()

            if self.has_any_confirmed_peer() and self._is_streaming_active:
                if not self._capturer_started:
                    if self.capturer.start():
                        self._capturer_started = True
                    else:
                        time.sleep(0.05)
                        continue
                if self.capturer.grab_into(self._frame_buffer):
                    payload = self.encoder.encode(self._frame_buffer)
                    if payload:
                        total_frames += 1
                        is_kf = self.encoder.last_frame_was_keyframe or (total_frames == 1)
                        active_dps: List[DataPlaneSender] = []
                        if self.dp.pake.confirmed and self._primary_approved:
                            active_dps.append(self.dp)
                        for entry in list(self._extra_peers.values()):
                            if entry["dp"].pake.confirmed and entry.get("approved"):
                                active_dps.append(entry["dp"])
                        pkts, f_bytes, _ = broadcast_video_frame_interleaved(
                            active_dps,
                            payload,
                            is_keyframe=is_kf,
                            frame_interval_sec=frame_interval,
                            pir_mode=False,
                            stop_check=lambda: not self._running,
                        )
                        self._last_frame_sent_mono = time.perf_counter()
                        total_packets += pkts
                        total_bytes += f_bytes
                        self._maybe_coordinate_multipeer_bitrate()
            elif self._standby_capture and self._capturer_started:
                try:
                    self.capturer.close()
                except Exception:
                    pass
                self._capturer_started = False

            now = time.perf_counter()
            if now - last_stat_time >= 0.5:
                dt = now - last_stat_time
                fps = total_frames / dt if dt > 0 else 0.0
                mbps = (total_bytes * 8.0) / (dt * 1_000_000.0) if dt > 0 else 0.0
                if self.on_stats:
                    self.on_stats({
                        "fps": round(fps, 1),
                        "bitrate_mbps": round(mbps, 2),
                        "frames_count": total_frames,
                        "packets_count": total_packets,
                        "sqp_bps": int(self.dp.sqp.estimated_bps),
                        "fec_shards": self.dp.fec_shards_sent,
                        "pake_confirmed": self.dp.pake.confirmed,
                    })
                last_stat_time = now
                total_frames = 0
                total_bytes = 0

            min_next_t = self._last_frame_sent_mono + (frame_interval * 0.96)
            eff_target = max(t_target, min_next_t)
            slack = eff_target - time.perf_counter()
            if slack > 0.002:
                woke = self._input_wake_evt.wait(timeout=slack - 0.001)
                if woke:
                    self._input_wake_evt.clear()
                    if time.perf_counter() >= min_next_t:
                        eff_target = time.perf_counter()
            while time.perf_counter() < eff_target:
                pass
            self._input_wake_evt.clear()
            t_target = max(t_target + frame_interval, self._last_frame_sent_mono + frame_interval, time.perf_counter())

    def _control_rx_loop(self) -> None:
        last_housekeeping = time.monotonic()
        while self._running:
            try:
                idle_wait = 0.05 if (not self.has_any_confirmed_peer() and not self.candidates and not self.target_ip) else 0.002
                rlist, _, _ = select.select([self.sock], [], [], idle_wait)
                if rlist or self._http_rx_queue or not self.dp.pake.confirmed:
                    self._poll_incoming_control()
                now_m = time.monotonic()
                if (now_m - last_housekeeping) >= 0.025:
                    last_housekeeping = now_m
                    if self.input_injector is not None:
                        self.input_injector.tick_watchdog(now_mono=now_m)
                    if self.dp.pake.confirmed:
                        for rf in self.workspace_agent.channel.poll_retransmits(now_mono=now_m):
                            self.dp.send_workspace_datagram(rf)
                    for entry in list(self._extra_peers.values()):
                        if entry["dp"].pake.confirmed:
                            for rf in entry["ws_agent"].channel.poll_retransmits(now_mono=now_m):
                                entry["dp"].send_workspace_datagram(rf)
                    # Heartbeat AEAD leve a cada 1.5s + sonda cursor FPS 40ms + rekey + retry handshakes
                    self._tick_pending_handshakes(now_m)
                    if (now_m - self._last_cursor_probe_mono) >= 0.040:
                        self._last_cursor_probe_mono = now_m
                        if self._active_peer_count() > 0:
                            changed_locked = self._cursor_probe.poll()
                            if changed_locked is not None:
                                self._broadcast_host_cursor_state(changed_locked)
                    if (now_m - self._last_hb_sent_mono) >= 1.5:
                        self._last_hb_sent_mono = now_m
                        if self.dp.pake.confirmed:
                            hb = self.dp.build_heartbeat_datagram()
                            if hb is not None:
                                self._send_packet(hb)
                        for entry in list(self._extra_peers.values()):
                            if entry["dp"].pake.confirmed:
                                hb_e = entry["dp"].build_heartbeat_datagram()
                                if hb_e is not None:
                                    self._send_to_peer_entry(entry, hb_e)
                    if (now_m - self._last_rekey_check_mono) >= 10.0:
                        self._last_rekey_check_mono = now_m
                        if self.dp.pake.confirmed:
                            rk = self.dp.maybe_initiate_rekey()
                            if rk is not None:
                                self._send_packet(rk)
                        for entry in list(self._extra_peers.values()):
                            if entry["dp"].pake.confirmed:
                                rk_e = entry["dp"].maybe_initiate_rekey()
                                if rk_e is not None:
                                    self._send_to_peer_entry(entry, rk_e)
                    self._check_stale_peers(now_m)
            except Exception:
                time.sleep(0.005)

    def _poll_incoming_control(self) -> None:
        if not self._ctrl_lock.acquire(blocking=False):
            return
        try:
            self._poll_incoming_control_unlocked()
        finally:
            self._ctrl_lock.release()

    def _handle_host_ws_messages(self, peer_id: str, accepted_msgs: list) -> None:
        for msg in accepted_msgs:
            if msg.msg_type == WsMsgType.PLI_REQ:
                try:
                    self.encoder.request_keyframe(force=False)
                except TypeError:
                    self.encoder.request_keyframe()
            elif msg.msg_type == WsMsgType.CLIENT_INPUT_PROFILE:
                d = msg.decode_json() or {}
                prof = ClientKeyboardProfileDTO.from_dict(d).to_dict()
                self.client_keyboard_profiles[peer_id] = prof
                self._emit_remote("client_kb_profile", {"peer_id": peer_id, **prof})
            elif msg.msg_type == WsMsgType.PEER_BYE:
                self.disconnect_peer(peer_id, reason="peer_bye")
            elif msg.msg_type == WsMsgType.GAMEPAD_RUMBLE_ACK:
                ack = RumbleAckDTO.from_json_bytes(msg.payload)
                if ack is not None:
                    now_us = int(time.perf_counter_ns() // 1000)
                    rtt_ms = max(0.1, (now_us - ack.sent_ts_us) / 1000.0) if ack.sent_ts_us > 0 else 0.5
                    self._emit_remote(
                        "gamepad_rumble_ack",
                        {
                            "peer_id": peer_id,
                            "local_slot": ack.local_slot,
                            "ok": ack.ok,
                            "request_id": ack.request_id,
                            "rtt_ms": round(rtt_ms, 2),
                            "device_name": ack.device_name,
                            "backend": ack.backend,
                        },
                    )

    def _broadcast_host_cursor_state(self, fps_locked: bool) -> None:
        payload = json.dumps({"fps_cursor_locked": bool(fps_locked)}, separators=(",", ":")).encode("utf-8")
        if self.dp.pake.confirmed and self._primary_approved and self.security_gate.permissions.allow_mouse:
            wf = self.workspace_agent.channel.send_unreliable(WsMsgType.HOST_CURSOR_STATE, payload)
            self.dp.send_workspace_datagram(wf)
        for entry in list(self._extra_peers.values()):
            if entry["dp"].pake.confirmed and entry.get("approved") and entry["gate"].permissions.allow_mouse:
                wf = entry["ws_agent"].channel.send_unreliable(WsMsgType.HOST_CURSOR_STATE, payload)
                entry["dp"].send_workspace_datagram(wf)

    def _maybe_coordinate_multipeer_bitrate(self) -> None:
        now = time.monotonic()
        if (now - self._last_bitrate_coord_mono) < 0.25:
            return
        self._last_bitrate_coord_mono = now
        peer_states: List[Dict[str, object]] = []
        any_congested = False
        if self.dp.pake.confirmed and self._primary_approved:
            if self.dp.sqp.loss_rate >= 0.02 or self.dp.sqp.owd_gradient_ms >= 8.0:
                any_congested = True
            peer_states.append({
                "estimated_bps": self.dp.sqp.estimated_bps,
                "is_lan": (self._primary_route_kind == "direct" and is_lan_address(self.target_ip)),
                "is_relay": self._primary_route_kind != "direct",
                "loss_rate": self.dp.sqp.loss_rate,
            })
        for ex in list(self._extra_peers.values()):
            if ex["dp"].pake.confirmed and ex.get("approved"):
                rk = str(ex.get("route_kind") or "direct")
                if ex["dp"].sqp.loss_rate >= 0.02 or ex["dp"].sqp.owd_gradient_ms >= 8.0:
                    any_congested = True
                peer_states.append({
                    "estimated_bps": ex["dp"].sqp.estimated_bps,
                    "is_lan": (rk == "direct" and is_lan_address(ex["addr"][0])),
                    "is_relay": rk != "direct",
                    "loss_rate": ex["dp"].sqp.loss_rate,
                })
        if len(peer_states) >= 2 or any(bool(s["is_relay"]) for s in peer_states) or any_congested:
            target_kbps = self._bitrate_coord.compute_target_kbps(
                peer_states,
                configured_kbps=self._configured_bitrate_kbps,
            )
            if hasattr(self.encoder, "update_rate_budget"):
                self.encoder.update_rate_budget(target_kbps)
        elif len(peer_states) == 1 and hasattr(self.encoder, "update_rate_budget") and getattr(self.encoder, "bitrate_kbps", self._configured_bitrate_kbps) < self._configured_bitrate_kbps:
            self.encoder.update_rate_budget(self._configured_bitrate_kbps)

    def _tick_pending_handshakes(self, now_mono: float) -> None:
        if not self._pending_handshakes:
            return
        for ph in list(self._pending_handshakes):
            elapsed = now_mono - ph.created_at
            if elapsed >= PENDING_HANDSHAKE_TTL_SEC:
                try:
                    self._pending_handshakes.remove(ph)
                except ValueError:
                    pass
                continue
            if (now_mono - ph.last_punch_sent) >= 0.045:
                syn = ph.dp.build_pake_syn()
                for cip, cport, _ in ph.candidates:
                    sendto_dualstack(self.sock, syn, cip, int(cport))
                if elapsed >= 0.85 and self.relay_addr and ph.relay_slot_id > 0:
                    sendto_dualstack(
                        self.sock,
                        self._relay_framer.wrap(syn, target_slot_id=ph.relay_slot_id),
                        self.relay_addr[0],
                        self.relay_addr[1],
                    )
                if ph.ws_fallback_sent and self._http_relay is not None and ph.relay_slot_id > 0:
                    self._http_relay.send_datagram(syn, target_slot_id=ph.relay_slot_id)
                ph.last_punch_sent = now_mono
            if elapsed >= 0.85 and self.relay_addr and ph.relay_slot_id > 0 and (now_mono - ph.last_relay_bind) >= 0.30:
                sendto_dualstack(
                    self.sock,
                    self._relay_framer.wrap(b"BIND", target_slot_id=ph.relay_slot_id),
                    self.relay_addr[0],
                    self.relay_addr[1],
                )
                ph.last_relay_bind = now_mono
            if elapsed >= 1.70 and not ph.ws_fallback_sent and self.relay_http_base_url and ph.relay_slot_id > 0:
                self._start_http_relay_if_needed()
                if self._http_relay is not None:
                    self._http_relay.send_datagram(ph.dp.build_pake_syn(), target_slot_id=ph.relay_slot_id)
                ph.ws_fallback_sent = True

    def _process_remote_input_bytes(
        self,
        peer_id: str,
        dp_ref: DataPlaneSender,
        raw_24b: bytes,
        gate: Optional[SecurityGate] = None,
    ) -> None:
        in_pkt = InputEventPacket.unpack(raw_24b)
        eff_gate = gate or self.security_gate
        if in_pkt is None or not eff_gate.allow_input_packet(in_pkt):
            return
        if in_pkt.ev_type == EvType.GAMEPAD_STATE:
            gp_state = GamepadStateDTO.from_packet_fields(
                in_pkt.buttons_mask,
                in_pkt.modifiers_mask,
                in_pkt.x_val,
                in_pkt.y_val,
                in_pkt.key_or_wheel,
                in_pkt.client_ts_us,
            )
            self.gamepad_hub.handle_gamepad_state(peer_id, gp_state)
        elif in_pkt.ev_type == EvType.RELEASE_ALL:
            self._input_lease.release_owner(peer_id)
            if self.input_injector is not None:
                self.input_injector.release_peer(peer_id)
        elif in_pkt.ev_type == EvType.RELEASE_KEYBOARD:
            if self.input_injector is not None:
                self.input_injector.release_keyboard(peer_id=peer_id)
        elif in_pkt.ev_type == EvType.RELEASE_MOUSE:
            if self.input_injector is not None:
                self.input_injector.release_mouse(peer_id=peer_id)
        else:
            allowed, prev_owner = self._input_lease.acquire_or_check(peer_id)
            if not allowed:
                return
            if prev_owner is not None and self.input_injector is not None:
                self.input_injector.release_modifiers(peer_id=prev_owner)
            if self.input_injector is not None:
                self.input_injector.inject(in_pkt, peer_id=peer_id)

        self._echo_counter += 1
        if (
            in_pkt.is_critical_transition
            or in_pkt.ev_type == EvType.HEARTBEAT
            or (self._echo_counter & 0x07) == 0
        ) and in_pkt.client_ts_us > 0:
            dp_ref.send_workspace_datagram(pack_input_echo(in_pkt.client_ts_us))
        if in_pkt.is_critical_transition:
            self._input_wake_evt.set()

    def _active_peer_count(self) -> int:
        cnt = 1 if (self.dp.pake.confirmed and self._primary_approved) else 0
        cnt += sum(1 for v in list(self._extra_peers.values()) if v["dp"].pake.confirmed and v.get("approved"))
        return cnt

    def _poll_incoming_control_unlocked(self) -> None:
        incoming_batch: List[Tuple[bytes, Tuple[str, int], bool, bool, int]] = []
        while self._http_rx_queue:
            try:
                hpkt = self._http_rx_queue.popleft()
                rx_sid, inner_hpkt = unpack_ws_slot_frame(hpkt)
                r_ep = self.relay_addr or ("http-relay", 443)
                incoming_batch.append((inner_hpkt, r_ep, True, False, rx_sid))
            except IndexError:
                break

        while True:
            try:
                raw_pkt, raw_addr = self.sock.recvfrom(4096)
            except (BlockingIOError, OSError):
                break
            if raw_pkt:
                addr = normalize_recv_addr(raw_addr)
                was_udp_relay = False
                if raw_pkt.startswith(MAGIC_RLY3) or raw_pkt.startswith(MAGIC_RLY2) or raw_pkt.startswith(MAGIC_RLY):
                    unwrapped = unwrap_relay_packet(raw_pkt)
                    if unwrapped and unwrapped[0] in (self.routing_pin, self.routing_pin[:8]):
                        was_udp_relay = True
                        raw_pkt = unwrapped[2]
                rx_sid, raw_pkt = unpack_ws_slot_frame(raw_pkt)
                incoming_batch.append((raw_pkt, addr, False, was_udp_relay, rx_sid))

        for pkt, addr, from_http_relay, was_udp_relay, rx_slot_id in incoming_batch:
            if not pkt:
                continue
            from_udp_relay = bool((not from_http_relay) and (was_udp_relay or self._is_udp_relay_addr(addr)))
            from_any_relay = from_http_relay or from_udp_relay
            if not from_any_relay and self._rate_limiter.is_blocked(addr[0]):
                continue

            if pkt.startswith(MAGIC_SALT_REQ1):
                probe_id = self.host_id or self.routing_pin
                nonce = verify_salt_probe_request_v1(pkt, probe_id)
                if nonce is not None and (from_any_relay or self._salt_rl.allow(addr[0])):
                    rsp = build_salt_probe_response_v1(self.auth_mode, self.auth_salt_hex, nonce)
                    if from_http_relay and self._http_relay is not None:
                        self._http_relay.send_datagram(rsp, target_slot_id=rx_slot_id)
                    elif from_udp_relay and self.relay_addr:
                        sendto_dualstack(
                            self.sock,
                            self._relay_framer.wrap(rsp, target_slot_id=rx_slot_id),
                            self.relay_addr[0],
                            self.relay_addr[1],
                        )
                    else:
                        sendto_dualstack(self.sock, rsp, addr[0], int(addr[1]))
                continue

            is_pake_pkt = (
                (pkt.startswith(MAGIC_PAKE_SYN) and len(pkt) in (65, 81))
                or (pkt.startswith(MAGIC_PAKE_ACK) and len(pkt) == 81)
            )
            if is_pake_pkt:
                p_nonce = pkt[17:33]
                is_primary_peer = (
                    not self.dp.pake.confirmed
                    or self.dp.pake.peer_nonce is None
                    or self.dp.pake.peer_nonce == p_nonce
                )
                if not is_primary_peer:
                    # Apenas ignora SYN2 espurio se vier do endpoint DIRETO do primario (nunca em Relay!)
                    if (not from_any_relay) and rx_slot_id == 0 and self._target_ep and addr == self._target_ep:
                        continue
                    extra_entry = self._extra_peers.get(p_nonce)
                    if extra_entry is None and len(self._extra_peers) < MAX_EXTRA_PEERS:
                        matched_ph: Optional[PendingPeerHandshake] = None
                        for ph in list(self._pending_handshakes):
                            if (rx_slot_id > 0 and ph.relay_slot_id == rx_slot_id) or (
                                (not from_any_relay) and (addr in ph.endpoint_set or addr[0] in ph.source_ips)
                            ):
                                matched_ph = ph
                                break
                        # Anti-DoS de slots: SYN2 direto nao pareado exige cookie stateless DAV_P2P_CK01
                        if matched_ph is None and (not from_any_relay) and pkt.startswith(MAGIC_PAKE_SYN):
                            if len(pkt) == 65:
                                ck = self._extra_cookies.build_cookie_challenge(addr[0], int(addr[1]), p_nonce)
                                sendto_dualstack(self.sock, ck, addr[0], int(addr[1]))
                                continue
                            if len(pkt) == 81 and not self._extra_cookies.verify_cookie(
                                addr[0], int(addr[1]), p_nonce, pkt[65:81]
                            ):
                                continue
                        dp_seed = matched_ph.dp if matched_ph is not None else None
                        if matched_ph is not None:
                            try:
                                self._pending_handshakes.remove(matched_ph)
                            except ValueError:
                                pass
                        rk_init = "ws_relay" if from_http_relay else ("udp_relay" if from_udp_relay else "direct")
                        eff_sid = rx_slot_id if rx_slot_id > 0 else (matched_ph.relay_slot_id if matched_ph else 0)
                        extra_entry = self._create_extra_peer_entry(
                            p_nonce,
                            addr,
                            dp_inst=dp_seed,
                            route_kind=rk_init,
                            relay_slot_id=eff_sid,
                            legacy_peer=matched_ph.legacy_peer if matched_ph else False,
                            client_version=matched_ph.client_version if matched_ph else "",
                            node_name=matched_ph.node_name if matched_ph else "Cliente Adicional",
                        )
                        self._extra_peers[p_nonce] = extra_entry
                    if extra_entry is not None:
                        if not from_any_relay:
                            extra_entry["addr"] = (addr[0], int(addr[1]))
                            extra_entry["route_kind"] = "direct"
                            extra_entry["dp"].set_target_mtu_for_ip(addr[0], use_relay=False)
                        else:
                            extra_entry["route_kind"] = "ws_relay" if from_http_relay else "udp_relay"
                            if rx_slot_id > 0:
                                extra_entry["relay_slot_id"] = rx_slot_id
                            extra_entry["dp"].set_target_mtu_for_ip("", use_relay=True)
                        extra_entry["last_seen"] = time.monotonic()
                        ex_evt, ex_reply = extra_entry["dp"].handle_incoming_packet(pkt)
                        if ex_evt == "pake_locked":
                            if not from_any_relay:
                                self._rate_limiter.block_ip(addr[0], duration_sec=300.0)
                            self._send_pake_reject_throttled(
                                ex_reply, p_nonce, addr, from_http_relay, from_udp_relay, rx_slot_id
                            )
                            self._emit_lockout_throttled(addr[0], peer_id=extra_entry["peer_id"])
                            extra_entry["ws_agent"].close()
                            self._extra_peers.pop(p_nonce, None)
                            continue
                        if ex_evt == "pake_auth_failed":
                            self._send_pake_reject_throttled(
                                ex_reply, p_nonce, addr, from_http_relay, from_udp_relay, rx_slot_id
                            )
                            if pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                                if self._record_pake_ip_failure(addr[0], p_nonce):
                                    self._emit_lockout_throttled(addr[0], peer_id=extra_entry["peer_id"])
                            continue
                        if ex_evt == "ignored" and pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                            if self._record_pake_ip_failure(addr[0], p_nonce):
                                self._emit_lockout_throttled(addr[0], peer_id=extra_entry["peer_id"])
                            continue
                        if ex_reply is not None:
                            self._send_to_peer_entry(extra_entry, ex_reply)
                        if ex_evt == "pake_confirmed":
                            extra_entry["confirmed_at"] = time.monotonic()
                            if extra_entry.get("approved"):
                                self._is_streaming_active = True
                                try:
                                    self.encoder.request_keyframe(force=True)
                                except TypeError:
                                    self.encoder.request_keyframe()
                                extra_entry["ws_agent"].broadcast_permissions()
                                self._emit_peer_roster()
                                if self.auth_mode == "unattended":
                                    SecurityAuditLog.record(
                                        "unattended_session_authenticated",
                                        {"peer_id": extra_entry["peer_id"], "ip": addr[0]},
                                    )
                                    self._emit_remote(
                                        "unattended_peer_connected",
                                        {
                                            "peer_id": extra_entry["peer_id"],
                                            "ip": addr[0],
                                            "port": int(addr[1]),
                                            "node_name": extra_entry["node_name"],
                                            "active_peers": self._active_peer_count(),
                                            "perms": extra_entry["gate"].permissions.to_dict(),
                                        },
                                    )
                            elif not extra_entry.get("approval_requested"):
                                extra_entry["approval_requested"] = True
                                rk_lbl = (
                                    "Blind Relay WSS"
                                    if extra_entry["route_kind"] == "ws_relay"
                                    else (
                                        "Blind Relay UDP"
                                        if extra_entry["route_kind"] == "udp_relay"
                                        else ("LAN Direto" if is_lan_address(addr[0]) else "P2P")
                                    )
                                )
                                self._emit_remote(
                                    "peer_approval_request",
                                    {
                                        "peer_id": extra_entry["peer_id"],
                                        "ip": addr[0],
                                        "port": int(addr[1]),
                                        "endpoint": f"{addr[0]}:{addr[1]}",
                                        "mode": rk_lbl,
                                        "sas_code": extra_entry["dp"].pake.sas_code,
                                        "node_name": extra_entry["node_name"],
                                        "legacy_peer": bool(extra_entry.get("legacy_peer", False)),
                                        "client_version": str(extra_entry.get("client_version") or ""),
                                    },
                                )
                    continue

            handled_by_extra = False
            if not is_pake_pkt and self._extra_peers:
                # 1. Roteamento O(1) por slot_id quando multiplexado pelo Relay v3.7
                candidate_extras: List[Dict[str, Any]] = []
                if rx_slot_id > 0:
                    for ex_e in list(self._extra_peers.values()):
                        if int(ex_e.get("relay_slot_id") or 0) == rx_slot_id:
                            candidate_extras.append(ex_e)
                else:
                    for ex_e in list(self._extra_peers.values()):
                        if ex_e["addr"] == addr or (from_any_relay and ex_e.get("route_kind") != "direct"):
                            candidate_extras.append(ex_e)
                for extra_entry in candidate_extras:
                    ex_evt, ex_payload = extra_entry["dp"].handle_incoming_packet(pkt)
                    if ex_evt != "other":
                        extra_entry["last_seen"] = time.monotonic()
                        handled_by_extra = True
                        if not extra_entry.get("approved"):
                            break
                        if ex_evt == "remote_input" and ex_payload is not None:
                            self._process_remote_input_bytes(
                                extra_entry["peer_id"],
                                extra_entry["dp"],
                                ex_payload,
                                gate=extra_entry["gate"],
                            )
                        elif ex_evt == "workspace_msg" and ex_payload is not None:
                            msgs = extra_entry["ws_agent"].handle_incoming_wire(ex_payload, is_host=True)
                            self._handle_host_ws_messages(extra_entry["peer_id"], msgs)
                        elif ex_evt == "pli":
                            now_pli = time.monotonic()
                            if (now_pli - self._last_pli_handled_mono) >= 0.20:
                                self._last_pli_handled_mono = now_pli
                                try:
                                    self.encoder.request_keyframe(force=False)
                                except TypeError:
                                    self.encoder.request_keyframe()
                        elif ex_evt == "rekey_ack" and ex_payload is not None:
                            self._send_to_peer_entry(extra_entry, ex_payload)
                        break
            if handled_by_extra:
                continue

            evt, reply_ack = self.dp.handle_incoming_packet(pkt)
            in_p_nonce = pkt[17:33] if is_pake_pkt else b""
            if evt == "pake_locked":
                if not from_any_relay:
                    self._rate_limiter.block_ip(addr[0], duration_sec=300.0)
                self._send_pake_reject_throttled(
                    reply_ack, in_p_nonce, addr, from_http_relay, from_udp_relay, rx_slot_id
                )
                self._emit_lockout_throttled(addr[0])
                continue
            if evt == "pake_auth_failed":
                self._send_pake_reject_throttled(
                    reply_ack, in_p_nonce, addr, from_http_relay, from_udp_relay, rx_slot_id
                )
                if pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                    if self._record_pake_ip_failure(addr[0], in_p_nonce):
                        self._emit_lockout_throttled(addr[0])
                continue
            if is_pake_pkt and evt == "ignored" and pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                if self._record_pake_ip_failure(addr[0], in_p_nonce):
                    self._emit_lockout_throttled(addr[0])
                continue
            if evt != "other":
                self._primary_last_seen = time.monotonic()
            if evt in ("pake_confirmed", "pake_ack"):
                route_switched = False
                if not from_any_relay and (
                    not self._punch_locked
                    or self._use_relay
                    or self._use_http_relay
                    or (self.target_ip and not is_lan_address(self.target_ip) and is_lan_address(addr[0]))
                ):
                    new_ip, new_port = addr[0], int(addr[1])
                    self._target_ep = (new_ip, new_port)
                    self.target_ip, self.target_port = new_ip, new_port
                    self._primary_route_kind = "direct"
                    self.dp.set_target_mtu_for_ip(new_ip, use_relay=False)
                    self._punch_locked = True
                    self._use_relay = False
                    self._stop_http_relay()
                    if self._primary_approved:
                        self._is_streaming_active = True
                    route_switched = True
                elif from_http_relay and not self._punch_locked:
                    self._use_http_relay = True
                    self._use_relay = False
                    self._punch_locked = True
                    self._primary_route_kind = "ws_relay"
                    if rx_slot_id > 0:
                        self._primary_relay_slot_id = rx_slot_id
                    self.dp.set_target_mtu_for_ip("", use_relay=True)
                    if self._primary_approved:
                        self._is_streaming_active = True
                    route_switched = True
                elif from_udp_relay and not self._punch_locked:
                    self._use_relay = True
                    self._punch_locked = True
                    self._primary_route_kind = "udp_relay"
                    if rx_slot_id > 0:
                        self._primary_relay_slot_id = rx_slot_id
                    self.dp.set_target_mtu_for_ip("", use_relay=True)
                    if self._primary_approved:
                        self._is_streaming_active = True
                    route_switched = True

                if reply_ack is not None:
                    if from_http_relay and self._http_relay is not None:
                        self._http_relay.send_datagram(reply_ack, target_slot_id=self._primary_relay_slot_id)
                    elif from_udp_relay and self.relay_addr:
                        sendto_dualstack(
                            self.sock,
                            self._relay_framer.wrap(reply_ack, target_slot_id=self._primary_relay_slot_id),
                            self.relay_addr[0],
                            self.relay_addr[1],
                        )
                    else:
                        sendto_dualstack(self.sock, reply_ack, addr[0], addr[1])
                if self.dp.pake.confirmed and (evt == "pake_confirmed" or route_switched or not self._primary_route_locked_emitted):
                    self._primary_route_locked_emitted = True
                    if self.on_route_locked:
                        if self._primary_route_kind == "direct" and self._target_ep:
                            rip, rport = self._target_ep
                            mode_tag = (
                                "LAN Direto"
                                if is_lan_address(rip)
                                else ("IPv6 P2P Direto" if is_ipv6_address(rip) else "WAN P2P Direto")
                            )
                        elif self._primary_route_kind == "ws_relay":
                            rip, rport = self.relay_addr or addr
                            mode_tag = (
                                "Blind Relay WSS"
                                if (self._http_relay is not None and self._http_relay.transport_mode == "ws")
                                else "Blind Relay HTTP"
                            )
                        else:
                            rip, rport = self.relay_addr or addr
                            mode_tag = "Blind Relay UDP"
                        self.on_route_locked(rip, int(rport), mode_tag)
                if evt == "pake_confirmed":
                    self._primary_last_seen = time.monotonic()
                    if self._primary_approved:
                        self._is_streaming_active = True
                        try:
                            self.encoder.request_keyframe(force=True)
                        except TypeError:
                            self.encoder.request_keyframe()
                        self.workspace_agent.broadcast_permissions()
                        self._emit_peer_roster()
                        if self.auth_mode == "unattended":
                            SecurityAuditLog.record(
                                "unattended_session_authenticated",
                                {"peer_id": "peer:primary", "ip": self.target_ip or addr[0]},
                            )
                            self._emit_remote(
                                "unattended_peer_connected",
                                {
                                    "peer_id": "peer:primary",
                                    "ip": self.target_ip or addr[0],
                                    "port": int(addr[1]),
                                    "node_name": self._primary_node_name,
                                    "active_peers": self._active_peer_count(),
                                    "perms": self.security_gate.permissions.to_dict(),
                                },
                            )
                    elif not self._primary_approval_requested:
                        self._primary_approval_requested = True
                        self._emit_remote(
                            "peer_approval_request",
                            {
                                "peer_id": "peer:primary",
                                "ip": addr[0],
                                "port": int(addr[1]),
                                "endpoint": f"{addr[0]}:{addr[1]}",
                                "mode": "LAN Direto" if is_lan_address(addr[0]) else "P2P",
                                "sas_code": self.dp.pake.sas_code,
                                "node_name": self._primary_node_name,
                                "legacy_peer": self._primary_legacy_peer,
                                "client_version": self._primary_client_version,
                            },
                        )
                continue
            elif evt == "remote_input" and reply_ack is not None:
                if self._primary_approved:
                    self._process_remote_input_bytes("peer:primary", self.dp, reply_ack, gate=self.security_gate)
                continue
            elif evt == "workspace_msg" and reply_ack is not None:
                if self._primary_approved:
                    msgs = self.workspace_agent.handle_incoming_wire(reply_ack, is_host=True)
                    self._handle_host_ws_messages("peer:primary", msgs)
                continue
            elif evt == "pli":
                now_pli = time.monotonic()
                if self._primary_approved and (now_pli - self._last_pli_handled_mono) >= 0.20:
                    self._last_pli_handled_mono = now_pli
                    try:
                        self.encoder.request_keyframe(force=False)
                    except TypeError:
                        self.encoder.request_keyframe()
                continue
            elif evt == "rekey_ack" and reply_ack is not None:
                self._send_packet(reply_ack)
                continue
            elif evt in ("sqp_ack", "heartbeat", "rekey_completed"):
                continue

            if pkt in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY"):
                if (not self._punch_locked or not self.dp.pake.confirmed) and self.relay_addr:
                    self._use_relay = True
                    self.dp.set_target_mtu_for_ip("", use_relay=True)
                    if self._primary_approved:
                        self._is_streaming_active = True
                    self._send_punch_burst()
                    if self.on_route_locked:
                        self.on_route_locked(self.relay_addr[0], self.relay_addr[1], "Blind Relay UDP")

    def _send_packet(self, pkt: bytes) -> None:
        if self._use_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(pkt, target_slot_id=self._primary_relay_slot_id)
            return
        if self._use_relay and self.relay_addr:
            wrapped = self._relay_framer.wrap(pkt, target_slot_id=self._primary_relay_slot_id)
            sendto_dualstack(self.sock, wrapped, self.relay_addr[0], self.relay_addr[1])
            return

        ep = self._target_ep
        if ep:
            sendto_dualstack(self.sock, pkt, ep[0], ep[1])

    def _check_stale_peers(self, now_mono: float, idle_timeout: float = 6.0) -> None:
        for p_k, entry in list(self._extra_peers.items()):
            confirmed = entry["dp"].pake.confirmed
            if not confirmed:
                if (now_mono - float(entry.get("created_at", now_mono))) >= PENDING_HANDSHAKE_TTL_SEC:
                    try:
                        entry["ws_agent"].close()
                    except Exception:
                        pass
                    self._extra_peers.pop(p_k, None)
            elif not entry.get("approved"):
                ref_ts = float(entry.get("confirmed_at") or entry.get("created_at") or now_mono)
                if (now_mono - ref_ts) >= PENDING_APPROVAL_TTL_SEC:
                    self.disconnect_peer(entry["peer_id"], reason="approval_timeout")
            elif (now_mono - float(entry.get("last_seen", now_mono))) >= idle_timeout:
                self.disconnect_peer(entry["peer_id"], reason="timeout")
        if self.dp.pake.confirmed and (now_mono - float(self._primary_last_seen)) >= idle_timeout:
            self.disconnect_peer("peer:primary", reason="timeout")

    def disconnect_peer_by_bye(self, bye_ip: str = "", relay_slot_id: int = 0) -> bool:
        """Desconecta apenas o peer encerrado pelo slot_id (fallback por IP apenas se slot_id==0)."""
        sid = int(relay_slot_id or 0)
        if sid > 0:
            for ex in list(self._extra_peers.values()):
                if int(ex.get("relay_slot_id") or 0) == sid:
                    return self.disconnect_peer(ex["peer_id"], reason="rendezvous_peer_bye")
            if self.dp.pake.confirmed and self._primary_relay_slot_id == sid:
                return self.disconnect_peer("peer:primary", reason="rendezvous_peer_bye")
            return False
        norm_ip = canonicalize_ip(str(bye_ip or ""))
        disconnected = False
        for ex in list(self._extra_peers.values()):
            if norm_ip and canonicalize_ip(ex["addr"][0]) == norm_ip:
                if self.disconnect_peer(ex["peer_id"], reason="rendezvous_peer_bye"):
                    disconnected = True
        if self.dp.pake.confirmed and (
            (norm_ip and canonicalize_ip(self.target_ip) == norm_ip)
            or (not disconnected and not self._extra_peers)
        ):
            return self.disconnect_peer("peer:primary", reason="rendezvous_peer_bye")
        return disconnected

    def disconnect_peer(self, peer_id: str, reason: str = "disconnect") -> bool:
        """Desconecta apenas um peer especifico, promovendo outro ativo (preservando rota/MTU) ou retomando standby."""
        if peer_id != "peer:primary":
            for p_k, ex_entry in list(self._extra_peers.items()):
                if ex_entry["peer_id"] == peer_id:
                    ip = ex_entry["addr"][0]
                    self._input_lease.release_owner(peer_id)
                    if self.input_injector is not None:
                        try:
                            self.input_injector.release_peer(peer_id)
                        except Exception:
                            pass
                    try:
                        ex_entry["ws_agent"].close()
                    except Exception:
                        pass
                    self.gamepad_hub.remove_peer(peer_id)
                    del self._extra_peers[p_k]
                    rem = self._active_peer_count()
                    SecurityAuditLog.record("session_peer_disconnected", {"peer_id": peer_id, "ip": ip, "reason": reason})
                    self._emit_remote(
                        "peer_disconnected",
                        {"peer_id": peer_id, "ip": ip, "reason": reason, "remaining_peers": rem},
                    )
                    self._emit_peer_roster()
                    return True
            return False

        old_ip = self.target_ip
        self._input_lease.release_owner("peer:primary")
        if self.input_injector is not None:
            try:
                self.input_injector.release_peer("peer:primary")
            except Exception:
                pass
        self.gamepad_hub.remove_peer("peer:primary")
        try:
            self.workspace_agent.close()
        except Exception:
            pass
        SecurityAuditLog.record("session_peer_disconnected", {"peer_id": "peer:primary", "ip": old_ip, "reason": reason})

        promoted_key = next(
            (k for k, v in list(self._extra_peers.items()) if v["dp"].pake.confirmed and v.get("approved")),
            None,
        )
        if promoted_key is not None:
            ex = self._extra_peers.pop(promoted_key)
            rk = str(ex.get("route_kind") or "direct")
            self.dp = ex["dp"]
            self.dp.pacer._send_fn = self._send_packet
            self._primary_approved = True
            self._primary_route_kind = rk
            self._primary_relay_slot_id = int(ex.get("relay_slot_id") or 0)
            self._primary_legacy_peer = bool(ex.get("legacy_peer", False))
            self._primary_node_name = str(ex.get("node_name") or "Convidado Remoto")
            self._primary_client_version = str(ex.get("client_version") or "")
            self._use_relay = (rk == "udp_relay")
            self._use_http_relay = (rk == "ws_relay")
            if rk == "direct":
                self._target_ep = ex["addr"]
                self.target_ip, self.target_port = ex["addr"][0], int(ex["addr"][1])
                self.dp.set_target_mtu_for_ip(self.target_ip, use_relay=False)
            else:
                self._target_ep = ex["addr"]
                self.target_ip, self.target_port = ex["addr"][0], int(ex["addr"][1])
                self.dp.set_target_mtu_for_ip("", use_relay=True)
            self._punch_locked = True
            self._primary_last_seen = time.monotonic()
            self.security_gate = ex["gate"]
            self.workspace_agent = ex["ws_agent"]
            self.workspace_agent.set_send_wire_fn(lambda wf: self.dp.send_workspace_datagram(wf))
            rem = self._active_peer_count()
            self._emit_remote(
                "peer_disconnected",
                {"peer_id": "peer:primary", "ip": old_ip, "reason": reason, "remaining_peers": rem},
            )
            self._emit_peer_roster()
            return True

        self._primary_approved = not self.require_host_approval
        self._primary_approval_requested = False
        self._punch_locked = False
        self._use_relay = False
        self._primary_route_kind = "direct"
        self._primary_relay_slot_id = 0
        self._primary_legacy_peer = False
        self._stop_http_relay()
        self._target_ep = None
        self.target_ip = ""
        self.candidates.clear()
        self._is_streaming_active = False
        self._input_wake_evt.set()
        self.dp = DataPlaneSender(
            pin=self.pin,
            send_raw_fn=self._send_packet,
            initial_bitrate_kbps=self.encoder.bitrate_kbps,
            fps=self.capturer.fps,
        )
        self.workspace_agent = WorkspaceAgent(
            gate=self.security_gate,
            on_clipboard_rx=lambda txt: self._emit_remote("clipboard", txt),
            on_file_status=lambda st: self._emit_remote("file_status", st),
            send_wire_fn=lambda wf: self.dp.send_workspace_datagram(wf),
        )
        self._emit_remote(
            "peer_disconnected",
            {"peer_id": "peer:primary", "ip": old_ip, "reason": reason, "remaining_peers": 0},
        )
        self._emit_peer_roster()
        return True
