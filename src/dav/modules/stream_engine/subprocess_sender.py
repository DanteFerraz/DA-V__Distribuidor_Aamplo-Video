# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Host de Transmissao em Subprocesso Isolado (GIL-Free Sender) — DA-V v4.6
Autor: Dante Ferraz (MonoTech)

Reside integralmente dentro da fatia `src.dav.modules.stream_engine`, consumindo
apenas as fatias `capture`, `codec`, `transport_p2p`, `audio` e `telemetry`.
"""

from __future__ import annotations

import collections
import ctypes
import json
import multiprocessing as mp
import os
import queue
import select
import socket
import sys
import threading
import time
from ctypes import wintypes
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from src.dav.modules.audio.capturer import create_audio_capturer
from src.dav.modules.audio.codec_opus import OpusAudioEncoder
from src.dav.modules.capture.service import enumerate_system_monitors
from src.dav.modules.capture.wayland_portal import WaylandPortalCapturer, is_wayland_session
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
    TripleFrameRing,
    broadcast_video_frame_interleaved,
)
from src.dav.modules.telemetry.stage_probe import probe_init, probe_send as _probe_send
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
    create_dualstack_udp_socket,
    format_endpoint_display,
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
from src.dav.modules.transport_p2p.service import disable_win_udp_connreset
from src.dav.modules.transport_p2p.signaling_client import (
    build_peer_candidates,
    discover_socket_endpoint,
    send_stun_keepalive,
)

try:
    import cv2
    cv2.setNumThreads(1)
    _HAS_CV2 = True
except Exception:
    _HAS_CV2 = False

try:
    from windows_capture import Frame, InternalCaptureControl, WindowsCapture
    _WGC_AVAILABLE = True
except ImportError:
    _WGC_AVAILABLE = False

THREAD_PRIORITY_TIME_CRITICAL = 15
THREAD_PRIORITY_HIGHEST = 2
HIGH_PRIORITY_CLASS = 0x00000080
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
PROCESS_ALL_ACCESS = 0x1F0FFF

k32 = None
if sys.platform == "win32":
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentThread.restype = wintypes.HANDLE
        k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        k32.SetThreadPriority.restype = wintypes.BOOL
        k32.SetThreadAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
        k32.SetThreadAffinityMask.restype = ctypes.c_size_t
        k32.GetCurrentProcessId.restype = wintypes.DWORD
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def _elevate_process_priority(target_class: int = HIGH_PRIORITY_CLASS) -> None:
    if sys.platform == "win32" and k32 is not None:
        try:
            pid = k32.GetCurrentProcessId()
            h_proc = k32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
            if h_proc:
                k32.SetPriorityClass(h_proc, target_class)
                k32.CloseHandle(h_proc)
        except Exception:
            pass
    else:
        try:
            os.nice(-10)
        except Exception:
            pass


def _set_thread_perf(priority: int, core_affinity_mask: int) -> None:
    if sys.platform == "win32" and k32 is not None:
        try:
            h_thread = k32.GetCurrentThread()
            k32.SetThreadPriority(h_thread, priority)
            if core_affinity_mask > 0:
                k32.SetThreadAffinityMask(h_thread, core_affinity_mask)
        except Exception:
            pass
    elif hasattr(os, "sched_setaffinity") and core_affinity_mask > 0:
        try:
            cores = {i for i in range(64) if (core_affinity_mask & (1 << i))}
            if cores:
                os.sched_setaffinity(0, cores)
        except Exception:
            pass


class SenderTransportEndpoint:
    """
    Gerencia o descritor unico de socket UDP do Transmissor sobre o DataPlaneSender v4.6:
    - Realiza descoberta STUN RFC 5389 Single-Socket antes do loop nao-bloqueante.
    - Conduz Hole-Punching autenticado via PAKE (CPace-X25519) com forward secrecy.
    - Suporta fallback automatico para Blind Encrypted UDP Relay ('DAV_RLY1').
    - Recebe feedbacks SQP (gradiente OWD e perda) + pedidos PLI em tempo real.
    """

    def __init__(
        self,
        bind_port: int,
        initial_target_ip: str,
        initial_target_port: int,
        pin: str,
        is_streaming_active: threading.Event,
        cmd_queue: Optional["mp.Queue"] = None,
        evt_queue: Optional["mp.Queue"] = None,
        bitrate_kbps: int = 12000,
        fps: int = 60,
        audio_muted_evt: Optional[threading.Event] = None,
        monitor_bounds: Optional[MonitorBounds] = None,
        initial_permissions: Optional[Dict[str, bool]] = None,
        input_wake_evt: Optional[threading.Event] = None,
        require_host_approval: bool = False,
        auth_mode: str = "interactive",
        host_id: str = "",
        auth_salt_hex: str = "",
        unattended_perms: Optional[Dict[str, bool]] = None,
        routing_pin: str = "",
        relay_proto: int = 3,
        inherited_sock: Optional[socket.socket] = None,
        initial_packet: Optional[bytes] = None,
        initial_addr: Optional[Tuple[str, int]] = None,
        inherited_endpoint_info: Optional[Dict[str, object]] = None,
    ):
        self.auth_mode = "unattended" if str(auth_mode).lower() == "unattended" else "interactive"
        self.host_id = str(host_id or "")
        # Separacao estrita D1-A: `routing_pin` vai ao Relay; `pin` fica local no PAKE
        self.routing_pin = normalize_pin(routing_pin or host_id or pin)
        self.clean_pin = self.routing_pin
        self.auth_salt_hex = str(auth_salt_hex or "")
        self._unattended_perms = sanitize_unattended_permissions(unattended_perms or initial_permissions)
        self.require_host_approval = False if self.auth_mode == "unattended" else bool(require_host_approval)
        self._primary_approved: bool = not self.require_host_approval
        self._primary_last_seen: float = time.monotonic()
        self._primary_approval_requested: bool = False
        self._primary_route_mode: str = "P2P"
        self._pending_peer_names: Dict[str, str] = {}
        self._pending_peer_meta: Dict[str, Dict[str, Any]] = {}
        self._rate_limiter = PakeRateLimiter()
        self._extra_cookies = StatelessCookieManager()
        self._salt_rl = SaltProbeRateLimiter(max_per_window=5, window_sec=60.0)
        self._input_lease = ActiveInputLease(lease_sec=0.80)
        self._bitrate_coord = MultiPeerBitrateCoordinator()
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
        self._cursor_probe = HostCursorProbe(monitor_bounds=monitor_bounds or MonitorBounds(), debounce_ticks=2)
        self._bootstrap_packets: List[Tuple[bytes, Tuple[str, int], bool]] = []
        if initial_packet and initial_addr:
            self._bootstrap_packets.append((bytes(initial_packet), normalize_recv_addr(initial_addr), False))
        self.target_ip = canonicalize_ip(str(initial_target_ip or "").strip()) if initial_target_ip else ""
        self.target_port = int(initial_target_port or bind_port or 9000)
        self._target_ep: Optional[Tuple[str, int]] = (
            (self.target_ip, self.target_port) if self.target_ip else None
        )
        self.is_streaming_active = is_streaming_active
        self.cmd_queue = cmd_queue
        self.evt_queue = evt_queue
        self.audio_muted_evt = audio_muted_evt
        self.input_wake_evt = input_wake_evt or threading.Event()
        self.monitor_bounds = monitor_bounds or MonitorBounds()

        self.candidates: List[Tuple[str, int, str]] = []
        self.relay_addr: Optional[Tuple[str, int]] = None
        self._relay_resolved_ips: frozenset[str] = frozenset()
        self.relay_token: str = ""
        self.relay_proto: int = 3 if int(relay_proto or 3) >= 3 else 2
        self._relay_canonical_host: str = ""
        self._relay_framer = RelayPacketFramer(
            self.routing_pin,
            b"S",
            relay_token=self.relay_token,
            proto_level=self.relay_proto,
        )
        self.relay_http_base_url: Optional[str] = None
        self.use_relay = False
        self.use_http_relay = False
        self._http_relay: Optional[HttpTunnelRelayClient] = None
        self._http_rx_queue: "collections.deque[bytes]" = collections.deque(maxlen=512)
        self.punch_locked = False
        self._primary_route_locked_emitted: bool = False
        self._failed_auth_pairs: "collections.OrderedDict[Tuple[str, bytes], float]" = collections.OrderedDict()
        self._last_lockout_emit: Dict[str, float] = {}
        self._last_reject_sent: Dict[Tuple[bytes, str], float] = {}
        self.punch_started_at = time.monotonic() if self.target_ip else 0.0
        self.last_punch_sent = 0.0
        self.last_lan_upgrade_sent = 0.0
        self.last_relay_bind = 0.0
        self.last_keepalive = time.monotonic()
        self._ctrl_lock = threading.Lock()
        self._active_encoder: Optional[VideoEncoder] = None
        self._echo_counter: int = 0
        self._elevating_lock = threading.Lock()
        self._elevating_in_progress = False

        self._pin_raw = pin
        self._bitrate_kbps = bitrate_kbps
        self._fps = fps
        self._extra_peers: Dict[bytes, Dict[str, Any]] = {}
        self._pending_handshakes: "collections.deque[PendingPeerHandshake]" = collections.deque(
            maxlen=MAX_PENDING_HANDSHAKES
        )
        self._pending_extra_dp: Optional[DataPlaneSender] = None
        self._pending_extra_cands: List[Tuple[str, int, str]] = []
        self._pending_extra_started: float = 0.0
        self.client_keyboard_profiles: Dict[str, Dict[str, str]] = {}

        self.dp = DataPlaneSender(
            pin=pin,
            send_raw_fn=self.send_datagram,
            initial_bitrate_kbps=bitrate_kbps,
            fps=fps,
        )
        if self.target_ip:
            self.dp.set_target_mtu_for_ip(self.target_ip)

        self.rd_service = RemoteDesktopService()
        init_perms = (
            self._unattended_perms
            if self.auth_mode == "unattended"
            else WorkspacePermissions.from_dict(initial_permissions or {})
        )
        self.security_gate = SecurityGate(
            initial_perms=init_perms,
            allow_shell_policy=False if self.auth_mode == "unattended" else None,
        )
        inj_res = self.rd_service.create_injector(bounds=self.monitor_bounds)
        self.input_injector = inj_res.data
        if self.input_injector is not None and getattr(self.input_injector, "is_elevated", False):
            self.security_gate.update_permissions(admin_elevated=True)

        self.workspace_agent = WorkspaceAgent(
            gate=self.security_gate,
            on_clipboard_rx=lambda txt: self._emit_event(("REMOTE_CLIPBOARD", txt)),
            on_file_status=lambda st: self._emit_event(("REMOTE_FILE_STATUS", st)),
            send_wire_fn=lambda wf: self.dp.send_workspace_datagram(wf),
        )
        self.gamepad_hub = VirtualGamepadHub(
            on_rumble_to_peer=self._send_rumble_to_peer,
            on_roster_changed=lambda roster: self._emit_event(("GAMEPAD_ROSTER", roster)),
        )

        desired_bind = int(bind_port or 9000)
        if inherited_sock is not None:
            self.sock = inherited_sock
            disable_win_udp_connreset(self.sock)
            self.bound_port = int(self.sock.getsockname()[1])
            ep_info_handoff = (
                dict(inherited_endpoint_info)
                if isinstance(inherited_endpoint_info, dict) and inherited_endpoint_info
                else {"local_port": self.bound_port, "public_port": self.bound_port, "nat_type": "inherited"}
            )
            if self.evt_queue is not None:
                try:
                    self.evt_queue.put_nowait(("ENDPOINT_READY", ep_info_handoff))
                except Exception:
                    pass
            print(f"[Sender P2P] Socket UDP herdado Zero-Gap na porta {self.bound_port} (NAT preservado).")
        else:
            self.sock = create_dualstack_udp_socket(bind_port=desired_bind, rcvbuf_mb=8, sndbuf_mb=32)
            self.bound_port = int(self.sock.getsockname()[1])

            if self.evt_queue is not None and not self.target_ip:
                ep_info = discover_socket_endpoint(self.sock)
                try:
                    self.evt_queue.put_nowait(("ENDPOINT_READY", ep_info))
                except Exception:
                    pass
                bind_tag = "[::]" if self.sock.family == socket.AF_INET6 else "0.0.0.0"
                v6_extra = f" | IPv6: [{ep_info.get('public_ipv6')}]:{ep_info.get('public_ipv6_port')}" if ep_info.get("public_ipv6") else ""
                print(
                    f"[Sender P2P] Socket UDP Dual-Stack vinculado em {bind_tag}:{self.bound_port} "
                    f"| STUN Publico: {ep_info.get('public_ip')}:{ep_info.get('public_port')} ({ep_info.get('nat_type')}){v6_extra}"
                )
            else:
                print(f"[Sender] Socket UDP Dual-Stack ativo na porta local {self.bound_port}.")
                if self.evt_queue is not None:
                    try:
                        self.evt_queue.put_nowait((
                            "ENDPOINT_READY",
                            {"local_port": self.bound_port, "public_port": self.bound_port, "nat_type": "direct"},
                        ))
                    except Exception:
                        pass

        self.sock.setblocking(False)

    def _emit_event(self, payload: tuple):
        if self.evt_queue is not None:
            try:
                self.evt_queue.put_nowait(payload)
            except Exception:
                pass

    def attach_wayland_portal(self, portal_cap: WaylandPortalCapturer) -> None:
        """Conecta a ponte de injecao XDG RemoteDesktop caso o processo nao esteja usando uinput elevado."""
        if self.input_injector is not None and getattr(self.input_injector, "is_elevated", False):
            return
        res = self.rd_service.create_injector(
            bounds=self.monitor_bounds,
            wayland_cmd_fn=portal_cap.send_remote_input_cmd,
        )
        if res.is_success and res.data is not None:
            self.input_injector = res.data

    def _request_admin_async(self) -> None:
        with self._elevating_lock:
            if self._elevating_in_progress:
                return
            self._elevating_in_progress = True

        def _worker():
            try:
                res = self.rd_service.request_admin_elevation(bounds=self.monitor_bounds)
                if res.is_success and res.data is not None:
                    old = self.input_injector
                    self.input_injector = res.data
                    if old is not None and old is not res.data:
                        try:
                            old.release_all()
                        except Exception:
                            pass
                    snap = self.security_gate.update_permissions(admin_elevated=True).to_dict()
                    if self.dp.pake.confirmed:
                        self.workspace_agent.broadcast_permissions()
                    self._emit_event(("REMOTE_PERMS", snap))
                    self._emit_event((
                        "log",
                        "SUCCESS",
                        "[Area Remota] Privilegio Administrativo (UAC/Polkit) ativo para injecao global.",
                    ))
                else:
                    self._emit_event((
                        "log",
                        "WARN",
                        f"[Area Remota] Elevacao Admin nao concedida ({res.error}). Mantendo modo usuario.",
                    ))
            finally:
                with self._elevating_lock:
                    self._elevating_in_progress = False

        threading.Thread(target=_worker, daemon=True, name="DAV-Admin-Elevate").start()

    def has_any_confirmed_peer(self) -> bool:
        if self.dp.pake.confirmed and self._primary_approved:
            return True
        return any(e["dp"].pake.confirmed and e.get("approved", False) for e in list(self._extra_peers.values()))

    def _is_udp_relay_addr(self, addr: Optional[Tuple[str, int]]) -> bool:
        """Identifica datagramas oriundos do Blind Relay UDP comparando FQDN e todos os IPs A/AAAA resolvidos."""
        if not self.relay_addr or not addr:
            return False
        if int(addr[1]) != int(self.relay_addr[1]):
            return False
        ip_c = canonicalize_ip(addr[0])
        return ip_c == self.relay_addr[0] or ip_c in self._relay_resolved_ips

    def _record_pake_ip_failure(self, src_ip: str, p_nonce: bytes) -> bool:
        """Registra falha PAKE por IP deduplicando retransmissoes do mesmo `p_nonce` por 60s."""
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
        """Emite evento SECURITY_LOCKOUT com throttle (1x a cada 30s por IP) para evitar flood no log."""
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
        self._emit_event(("SECURITY_LOCKOUT", {"ip": src_ip, "has_active_peers": self.has_any_confirmed_peer()}))

    def _send_pake_reject_throttled(
        self,
        rej_pkt: Optional[bytes],
        p_nonce: bytes,
        addr: Tuple[str, int],
        from_http_relay: bool,
        from_udp_relay: bool,
        rx_slot_id: int,
    ) -> None:
        """Envia notificacao compacta `DAV_P2P_REJ1` (29B) na rota de origem com throttle de 0,5s."""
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
        self._emit_event(("PEER_ROSTER", self.get_peer_roster()))

    def _start_http_relay_if_needed(self) -> None:
        if self._http_relay is not None or not self.relay_http_base_url or not self.routing_pin:
            return

        def _on_http_pkt(raw_pkt: bytes) -> None:
            self._http_rx_queue.append(raw_pkt)

        def _on_http_conn() -> None:
            if not self.dp.pake.confirmed:
                self.use_http_relay = True
                self.dp.set_target_mtu_for_ip("", use_relay=True)
                if self._primary_approved:
                    self.is_streaming_active.set()
                if self._http_relay is not None:
                    self._http_relay.send_datagram(
                        self.dp.build_pake_syn(),
                        target_slot_id=self._primary_relay_slot_id,
                    )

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
        self.use_http_relay = False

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
            pin=self._pin_raw,
            send_raw_fn=lambda raw, ep=entry: self._send_to_peer_entry(ep, raw),
            initial_bitrate_kbps=self._bitrate_kbps,
            fps=self._fps,
        )
        dp_obj.pacer._send_fn = lambda raw, ep=entry: self._send_to_peer_entry(ep, raw)
        dp_obj.set_target_mtu_for_ip(addr[0], use_relay=(route_kind != "direct"))
        ws_obj = WorkspaceAgent(
            gate=peer_gate,
            on_clipboard_rx=lambda txt: self._emit_event(("REMOTE_CLIPBOARD", txt)),
            on_file_status=lambda st: self._emit_event(("REMOTE_FILE_STATUS", st)),
            send_wire_fn=lambda wf, d=dp_obj: d.send_workspace_datagram(wf),
        )
        entry["dp"] = dp_obj
        entry["ws_agent"] = ws_obj
        return entry

    def _send_rumble_to_peer(self, peer_id: str, rumble_payload: bytes) -> None:
        if peer_id == "peer:primary":
            if self.dp.pake.confirmed and self._primary_approved:
                wf = self.workspace_agent.channel.send_unreliable(WsMsgType.GAMEPAD_RUMBLE, rumble_payload)
                self.dp.send_workspace_datagram(wf)
            return
        for entry in list(self._extra_peers.values()):
            if entry["peer_id"] == peer_id and entry["dp"].pake.confirmed and entry.get("approved"):
                wf = entry["ws_agent"].channel.send_unreliable(WsMsgType.GAMEPAD_RUMBLE, rumble_payload)
                entry["dp"].send_workspace_datagram(wf)
                return

    def _broadcast_permissions_all(self) -> None:
        if self.dp.pake.confirmed and self._primary_approved:
            self.workspace_agent.broadcast_permissions()
        for entry in list(self._extra_peers.values()):
            if entry["dp"].pake.confirmed and entry.get("approved"):
                entry["ws_agent"].broadcast_permissions()

    def broadcast_audio_frame(self, encoded_audio: bytes, is_lbrr: bool = False) -> None:
        if self.dp.pake.confirmed and self._primary_approved:
            self.dp.send_audio_frame(encoded_audio, is_lbrr=is_lbrr)
        for entry in list(self._extra_peers.values()):
            if entry["dp"].pake.confirmed and entry.get("approved"):
                entry["dp"].send_audio_frame(encoded_audio, is_lbrr=is_lbrr)

    def broadcast_video_frame(
        self,
        compressed_payload: bytes,
        is_keyframe: bool,
        frame_interval_sec: float,
        stop_check: Optional[Any] = None,
    ) -> Tuple[int, int, int]:
        active_dps: List[DataPlaneSender] = []
        if self.dp.pake.confirmed and self._primary_approved:
            active_dps.append(self.dp)
        for entry in list(self._extra_peers.values()):
            if entry["dp"].pake.confirmed and entry.get("approved"):
                active_dps.append(entry["dp"])
        res = broadcast_video_frame_interleaved(
            active_dps,
            compressed_payload,
            is_keyframe=is_keyframe,
            frame_interval_sec=frame_interval_sec,
            pir_mode=False,
            stop_check=stop_check,
        )
        self._maybe_coordinate_multipeer_bitrate()
        return res

    def _maybe_coordinate_multipeer_bitrate(self) -> None:
        if self._active_encoder is None or not hasattr(self._active_encoder, "update_rate_budget"):
            return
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
                configured_kbps=self._bitrate_kbps,
            )
            self._active_encoder.update_rate_budget(target_kbps)
        elif len(peer_states) == 1 and getattr(self._active_encoder, "bitrate_kbps", self._bitrate_kbps) < self._bitrate_kbps:
            self._active_encoder.update_rate_budget(self._bitrate_kbps)

    def _broadcast_host_cursor_state(self, fps_locked: bool) -> None:
        payload = json.dumps({"fps_cursor_locked": bool(fps_locked)}, separators=(",", ":")).encode("utf-8")
        if self.dp.pake.confirmed and self._primary_approved and self.security_gate.permissions.allow_mouse:
            wf = self.workspace_agent.channel.send_unreliable(WsMsgType.HOST_CURSOR_STATE, payload)
            self.dp.send_workspace_datagram(wf)
        for entry in list(self._extra_peers.values()):
            if entry["dp"].pake.confirmed and entry.get("approved") and entry["gate"].permissions.allow_mouse:
                wf = entry["ws_agent"].channel.send_unreliable(WsMsgType.HOST_CURSOR_STATE, payload)
                entry["dp"].send_workspace_datagram(wf)

    def _handle_host_ws_messages(self, peer_id: str, accepted_msgs: list) -> None:
        for msg in accepted_msgs:
            if msg.msg_type == WsMsgType.PLI_REQ:
                if self._active_encoder is not None:
                    self._active_encoder.request_keyframe(force=False)
            elif msg.msg_type == WsMsgType.CLIENT_INPUT_PROFILE:
                d = msg.decode_json() or {}
                prof = ClientKeyboardProfileDTO.from_dict(d).to_dict()
                self.client_keyboard_profiles[peer_id] = prof
                self._emit_event(("CLIENT_KB_PROFILE", {"peer_id": peer_id, **prof}))
            elif msg.msg_type == WsMsgType.PEER_BYE:
                self.disconnect_peer(peer_id, reason="peer_bye")
            elif msg.msg_type == WsMsgType.GAMEPAD_RUMBLE_ACK:
                ack = RumbleAckDTO.from_json_bytes(msg.payload)
                if ack is not None:
                    now_us = int(time.perf_counter_ns() // 1000)
                    rtt_ms = max(0.1, (now_us - ack.sent_ts_us) / 1000.0) if ack.sent_ts_us > 0 else 0.5
                    self._emit_event((
                        "GAMEPAD_RUMBLE_ACK",
                        {
                            "peer_id": peer_id,
                            "local_slot": ack.local_slot,
                            "ok": ack.ok,
                            "request_id": ack.request_id,
                            "rtt_ms": round(rtt_ms, 2),
                            "device_name": ack.device_name,
                            "backend": ack.backend,
                        },
                    ))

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
            self.input_wake_evt.set()

    def tick_remote_housekeeping(self, now_mono: Optional[float] = None) -> None:
        now_m = now_mono if now_mono is not None else time.monotonic()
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
            if self.has_any_confirmed_peer():
                changed_locked = self._cursor_probe.poll()
                if changed_locked is not None:
                    self._broadcast_host_cursor_state(changed_locked)
        if (now_m - self._last_hb_sent_mono) >= 1.5:
            self._last_hb_sent_mono = now_m
            if self.dp.pake.confirmed:
                hb = self.dp.build_heartbeat_datagram()
                if hb is not None:
                    self.send_datagram(hb)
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
                    self.send_datagram(rk)
            for entry in list(self._extra_peers.values()):
                if entry["dp"].pake.confirmed:
                    rk_e = entry["dp"].maybe_initiate_rekey()
                    if rk_e is not None:
                        self._send_to_peer_entry(entry, rk_e)
        self._check_stale_peers(now_m)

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

    def _active_peer_count(self) -> int:
        cnt = 1 if (self.dp.pake.confirmed and self._primary_approved) else 0
        cnt += sum(1 for v in list(self._extra_peers.values()) if v["dp"].pake.confirmed and v.get("approved"))
        return cnt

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

    def disconnect_peer(self, peer_id: str, reason: str = "disconnect") -> bool:
        """Desconecta apenas um peer, promovendo outro peer ativo (preservando rota/MTU) ou retomando standby 0%."""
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
                    self._emit_event((
                        "PEER_DISCONNECTED",
                        {"peer_id": peer_id, "ip": ip, "reason": reason, "remaining_peers": rem},
                    ))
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
            self.dp.pacer._send_fn = self.send_datagram
            self._primary_approved = True
            self._primary_route_kind = rk
            self._primary_relay_slot_id = int(ex.get("relay_slot_id") or 0)
            self._primary_legacy_peer = bool(ex.get("legacy_peer", False))
            self._primary_node_name = str(ex.get("node_name") or "Convidado Remoto")
            self._primary_client_version = str(ex.get("client_version") or "")
            self.use_relay = (rk == "udp_relay")
            self.use_http_relay = (rk == "ws_relay")
            self._target_ep = ex["addr"]
            self.target_ip, self.target_port = ex["addr"][0], int(ex["addr"][1])
            self.dp.set_target_mtu_for_ip(self.target_ip if rk == "direct" else "", use_relay=(rk != "direct"))
            self.punch_locked = True
            self._primary_last_seen = time.monotonic()
            self.security_gate = ex["gate"]
            self.workspace_agent = ex["ws_agent"]
            self.workspace_agent.set_send_wire_fn(lambda wf: self.dp.send_workspace_datagram(wf))
            rem = self._active_peer_count()
            self._emit_event((
                "PEER_DISCONNECTED",
                {"peer_id": "peer:primary", "ip": old_ip, "reason": reason, "remaining_peers": rem},
            ))
            self._emit_peer_roster()
            return True

        self._primary_approved = not self.require_host_approval
        self._primary_approval_requested = False
        self.punch_locked = False
        self._primary_route_locked_emitted = False
        self.use_relay = False
        self._primary_route_kind = "direct"
        self._primary_relay_slot_id = 0
        self._primary_legacy_peer = False
        self._stop_http_relay()
        self._target_ep = None
        self.target_ip = ""
        self.candidates.clear()
        self.is_streaming_active.clear()
        self.dp = DataPlaneSender(
            pin=self._pin_raw,
            send_raw_fn=self.send_datagram,
            initial_bitrate_kbps=self._bitrate_kbps,
            fps=self._fps,
        )
        self.workspace_agent = WorkspaceAgent(
            gate=self.security_gate,
            on_clipboard_rx=lambda txt: self._emit_event(("REMOTE_CLIPBOARD", txt)),
            on_file_status=lambda st: self._emit_event(("REMOTE_FILE_STATUS", st)),
            send_wire_fn=lambda wf: self.dp.send_workspace_datagram(wf),
        )
        self._emit_event((
            "PEER_DISCONNECTED",
            {"peer_id": "peer:primary", "ip": old_ip, "reason": reason, "remaining_peers": 0},
        ))
        self._emit_peer_roster()
        return True

    def _send_punch_burst(self):
        syn_pkt = self.dp.build_pake_syn()
        for ip, port, _ in self.candidates:
            sendto_dualstack(self.sock, syn_pkt, ip, port)
        if self.target_ip and not self.use_relay and not self.use_http_relay:
            sendto_dualstack(self.sock, syn_pkt, self.target_ip, self.target_port)
        if self.use_relay and self.relay_addr:
            sendto_dualstack(
                self.sock,
                self._relay_framer.wrap(syn_pkt, target_slot_id=self._primary_relay_slot_id),
                self.relay_addr[0],
                self.relay_addr[1],
            )
        if self.use_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(syn_pkt, target_slot_id=self._primary_relay_slot_id)
        self.last_punch_sent = time.monotonic()

    def _send_lan_upgrade_probe(self):
        syn_pkt = self.dp.build_pake_syn()
        for ip, port, mode in self.candidates:
            if self._is_lan_addr(ip) or is_overlay_address(ip) or mode == "ipv6":
                sendto_dualstack(self.sock, syn_pkt, ip, port)
        self.last_lan_upgrade_sent = time.monotonic()

    @staticmethod
    def _is_lan_addr(ip_str: str) -> bool:
        return is_lan_address(ip_str)

    def poll_control(self, encoder: Optional[VideoEncoder] = None):
        """Processa comandos IPC, handshake PAKE, feedbacks SQP, PLI e timers STUN."""
        if encoder is not None:
            self._active_encoder = encoder
        if not self._ctrl_lock.acquire(blocking=False):
            return
        try:
            self._poll_control_unlocked(encoder or self._active_encoder)
        finally:
            self._ctrl_lock.release()

    def _poll_control_unlocked(self, encoder: Optional[VideoEncoder] = None):
        if self.cmd_queue is not None:
            while True:
                try:
                    cmd = self.cmd_queue.get_nowait()
                except Exception:
                    break
                action = cmd[0]
                if action in ("UPDATE_TARGET", "START_STREAM"):
                    tip = canonicalize_ip(str(cmd[1]).strip())
                    tport = int(cmd[2])
                    self.target_ip = tip
                    self.target_port = tport
                    self._target_ep = (tip, tport) if tip else None
                    if tip:
                        self.dp.set_target_mtu_for_ip(tip)
                    self.use_relay = False
                    self._stop_http_relay()
                    self.punch_locked = False
                    self.punch_started_at = time.monotonic()
                    if tip:
                        self.is_streaming_active.set()
                        self._send_punch_burst()
                        print(f"[Sender] Destino direto configurado para {format_endpoint_display(tip, tport)}")
                elif action == "PAIR_PEER":
                    peer_dict = cmd[1] if len(cmd) > 1 and isinstance(cmd[1], dict) else {}
                    my_pub_ip = cmd[2] if len(cmd) > 2 else None
                    relay_dict = cmd[3] if len(cmd) > 3 and isinstance(cmd[3], dict) else peer_dict.get("_relay")
                    new_cands = build_peer_candidates(peer_dict, my_public_ip=my_pub_ip)
                    p_name = str(peer_dict.get("node_name") or "Convidado Remoto")[:64]
                    p_legacy = bool(peer_dict.get("legacy_peer", False))
                    p_ver = str(peer_dict.get("client_version") or "")
                    p_slot = int(peer_dict.get("relay_slot") or (relay_dict or {}).get("slot_id") or 0)
                    for cip, _, _ in new_cands:
                        self._pending_peer_names[cip] = p_name
                        self._pending_peer_meta[cip] = {
                            "legacy_peer": p_legacy,
                            "client_version": p_ver,
                            "relay_slot": p_slot,
                        }
                    if relay_dict and relay_dict.get("host") and relay_dict.get("port"):
                        r_host = canonicalize_ip(str(relay_dict["host"]))
                        self.relay_addr = (r_host, int(relay_dict["port"]))
                        self._relay_resolved_ips = resolve_host_all_ips(r_host)
                        if relay_dict.get("token"):
                            self.relay_token = str(relay_dict["token"]).strip()
                        if relay_dict.get("proto"):
                            self.relay_proto = 3 if int(relay_dict["proto"]) >= 3 else 2
                        if relay_dict.get("canonical_host"):
                            self._relay_canonical_host = str(relay_dict["canonical_host"]).strip()
                        self._relay_framer.update(
                            routing_pin=self.routing_pin,
                            relay_token=self.relay_token,
                            proto_level=self.relay_proto,
                        )
                        if relay_dict.get("http_base_url"):
                            self.relay_http_base_url = str(relay_dict["http_base_url"])
                        elif not self.relay_http_base_url:
                            self.relay_http_base_url = f"http://{format_url_host(r_host)}"

                    new_ep_set = {(ip, int(p)) for ip, p, _ in new_cands}
                    if self.dp.pake.confirmed:
                        known_eps = set()
                        if self._target_ep:
                            known_eps.add(self._target_ep)
                        for ip, p, _ in self.candidates:
                            known_eps.add((ip, int(p)))
                        for ex in list(self._extra_peers.values()):
                            known_eps.add(ex["addr"])
                        if p_slot == 0 and new_ep_set and (new_ep_set & known_eps):
                            continue
                        if p_slot > 0 and (
                            self._primary_relay_slot_id == p_slot
                            or any(int(ex.get("relay_slot_id") or 0) == p_slot for ex in self._extra_peers.values())
                        ):
                            continue
                        now_m = time.monotonic()
                        dup_ph = any(
                            (p_slot > 0 and ph.relay_slot_id == p_slot)
                            or (new_ep_set and ph.endpoint_set == new_ep_set and (now_m - ph.created_at) < 6.0)
                            for ph in self._pending_handshakes
                        )
                        if dup_ph:
                            continue
                        src_ips = {canonicalize_ip(ip) for ip, _, _ in new_cands}
                        if any(
                            sum(1 for ph in self._pending_handshakes if sip in ph.source_ips) >= MAX_PENDING_PER_IP
                            for sip in src_ips
                        ):
                            continue
                        dp_new = DataPlaneSender(
                            pin=self._pin_raw,
                            send_raw_fn=lambda _raw: None,
                            initial_bitrate_kbps=self._bitrate_kbps,
                            fps=self._fps,
                        )
                        ph = PendingPeerHandshake(
                            candidates=[(canonicalize_ip(ip), int(p), m) for ip, p, m in new_cands],
                            dp=dp_new,
                            relay_slot_id=p_slot,
                            node_name=p_name,
                            legacy_peer=p_legacy,
                            client_version=p_ver,
                            created_at=now_m,
                            last_punch_sent=now_m,
                            source_ips=src_ips,
                        )
                        self._pending_handshakes.append(ph)
                        syn_extra = dp_new.build_pake_syn()
                        for cip, cport, _ in ph.candidates:
                            sendto_dualstack(self.sock, syn_extra, cip, int(cport))
                        print(f"[Sender Multi-Peer] Sondando novo receptor adicional (slot={p_slot}) em {new_cands}")
                    else:
                        if p_slot > 0:
                            self._primary_relay_slot_id = p_slot
                        self._primary_node_name = p_name
                        self._primary_legacy_peer = p_legacy
                        self._primary_client_version = p_ver
                        cur_ep_set = {(ip, int(p)) for ip, p, _ in self.candidates}
                        if new_ep_set and new_ep_set == cur_ep_set and self.punch_started_at > 0.0 and (time.monotonic() - self.punch_started_at) < 12.0:
                            self._send_punch_burst()
                            continue
                        self.candidates = new_cands
                        self.use_relay = False
                        self._stop_http_relay()
                        self.punch_locked = False
                        self._primary_route_locked_emitted = False
                        self.punch_started_at = time.monotonic()
                        self.last_relay_bind = 0.0
                        self._send_punch_burst()
                        print(f"[Sender P2P] Hole-Punching PAKE concorrente para candidatos: {self.candidates}")
                elif action == "PEER_BYE_BY_IP":
                    bye_ip = canonicalize_ip(str(cmd[1] or "")) if len(cmd) > 1 else ""
                    bye_slot = int(cmd[2] or 0) if len(cmd) > 2 else 0
                    if bye_slot > 0:
                        hit_slot = False
                        for entry in list(self._extra_peers.values()):
                            if int(entry.get("relay_slot_id") or 0) == bye_slot:
                                self.disconnect_peer(entry["peer_id"], reason="rendezvous_peer_bye")
                                hit_slot = True
                                break
                        if (not hit_slot) and self.dp.pake.confirmed and self._primary_relay_slot_id == bye_slot:
                            self.disconnect_peer("peer:primary", reason="rendezvous_peer_bye")
                        elif (not hit_slot) and (not self.dp.pake.confirmed) and self.auth_mode == "unattended":
                            self.candidates.clear()
                            self.punch_locked = False
                            self._primary_route_locked_emitted = False
                            self.use_relay = False
                            self._stop_http_relay()
                    else:
                        disconnected_any = False
                        for entry in list(self._extra_peers.values()):
                            if bye_ip and canonicalize_ip(entry["addr"][0]) == bye_ip:
                                self.disconnect_peer(entry["peer_id"], reason="rendezvous_peer_bye")
                                disconnected_any = True
                        if self.dp.pake.confirmed and (
                            (bye_ip and canonicalize_ip(self.target_ip) == bye_ip)
                            or (not disconnected_any and not self._extra_peers)
                        ):
                            self.disconnect_peer("peer:primary", reason="rendezvous_peer_bye")
                        elif (not self.dp.pake.confirmed) and self.auth_mode == "unattended" and not self._extra_peers:
                            self.candidates.clear()
                            self.punch_locked = False
                            self._primary_route_locked_emitted = False
                            self.use_relay = False
                            self._stop_http_relay()
                elif action in ("REQUEST_KEYFRAME", "request_idr"):
                    if encoder is not None:
                        encoder.request_keyframe(force=True)
                elif action in ("PAUSE_STREAM", "STOP_STREAM"):
                    self.is_streaming_active.clear()
                    self.candidates.clear()
                    self._target_ep = None
                    self.target_ip = ""
                    self.use_relay = False
                    self.punch_locked = False
                    self.gamepad_hub.release_all_neutral()
                    print("[Sender] Transmissao em Standby (0% captura/encode).")
                elif action == "AUDIO_MUTE" and self.audio_muted_evt is not None:
                    if bool(cmd[1]):
                        self.audio_muted_evt.set()
                    else:
                        self.audio_muted_evt.clear()
                elif action == "SET_REMOTE_PERMS" and len(cmd) > 1 and isinstance(cmd[1], dict):
                    p_dict = dict(cmd[1])
                    p_dict.pop("admin_elevated", None)
                    prev = self.security_gate.permissions
                    updated = self.security_gate.update_permissions(**p_dict)
                    extra_delta: Dict[str, bool] = {}
                    if any(k in p_dict and p_dict[k] is not None for k in ("allow_keyboard", "allow_input")):
                        extra_delta["allow_keyboard"] = bool(updated.allow_keyboard)
                    if any(k in p_dict and p_dict[k] is not None for k in ("allow_mouse", "allow_input")):
                        extra_delta["allow_mouse"] = bool(updated.allow_mouse)
                    if "allow_gamepad" in p_dict and p_dict["allow_gamepad"] is not None:
                        extra_delta["allow_gamepad"] = bool(updated.allow_gamepad)
                    if extra_delta:
                        for ex_entry in list(self._extra_peers.values()):
                            ex_entry["gate"].update_permissions(**extra_delta)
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
                    self._emit_event(("REMOTE_PERMS", updated.to_dict()))
                    self._emit_peer_roster()
                elif action == "SET_PEER_PERMS" and len(cmd) > 2 and isinstance(cmd[2], dict):
                    pid = str(cmd[1])
                    p_dict = dict(cmd[2])
                    p_dict.pop("admin_elevated", None)
                    if pid == "peer:primary":
                        prev = self.security_gate.permissions
                        updated = self.security_gate.update_permissions(**p_dict)
                        if self.input_injector is not None:
                            if prev.allow_keyboard and not updated.allow_keyboard:
                                self.input_injector.release_keyboard(peer_id="peer:primary")
                            if prev.allow_mouse and not updated.allow_mouse:
                                self.input_injector.release_mouse(peer_id="peer:primary")
                        if not updated.allow_keyboard and not updated.allow_mouse:
                            self._input_lease.release_owner("peer:primary")
                        if self.dp.pake.confirmed and self._primary_approved:
                            self.workspace_agent.broadcast_permissions()
                        self._emit_event(("REMOTE_PERMS", updated.to_dict()))
                        self._emit_peer_roster()
                    else:
                        for ex_entry in list(self._extra_peers.values()):
                            if ex_entry["peer_id"] == pid:
                                prev = ex_entry["gate"].permissions
                                updated = ex_entry["gate"].update_permissions(**p_dict)
                                if self.input_injector is not None:
                                    if prev.allow_keyboard and not updated.allow_keyboard:
                                        self.input_injector.release_keyboard(peer_id=pid)
                                    if prev.allow_mouse and not updated.allow_mouse:
                                        self.input_injector.release_mouse(peer_id=pid)
                                if not updated.allow_keyboard and not updated.allow_mouse:
                                    self._input_lease.release_owner(pid)
                                if ex_entry["dp"].pake.confirmed and ex_entry.get("approved"):
                                    ex_entry["ws_agent"].broadcast_permissions()
                                self._emit_peer_roster()
                                break
                elif action == "DISCONNECT_PEER" and len(cmd) > 1:
                    self.disconnect_peer(str(cmd[1]), reason=str(cmd[2] if len(cmd) > 2 else "host_kick"))
                elif action == "SET_PROTECTED_HOST_COMBOS" and len(cmd) > 1:
                    self.set_protected_host_combos(cmd[1] or [])
                elif action == "PANIC_REVOKE_REMOTE":
                    updated = self.security_gate.panic_revoke_all()
                    for ex_entry in list(self._extra_peers.values()):
                        ex_entry["gate"].panic_revoke_all()
                    self._input_lease.clear()
                    if self.input_injector is not None:
                        self.input_injector.release_all()
                        # Encerra broker elevado imediatamente no Panic Switch (HIGH-11)
                        if getattr(self.input_injector, "is_elevated", False):
                            try:
                                self.input_injector.close()
                            except Exception:
                                pass
                            inj_fallback = self.rd_service.create_injector(bounds=self.monitor_bounds)
                            self.input_injector = inj_fallback.data
                            if self.input_injector is not None and hasattr(self.input_injector, "set_protected_host_combos"):
                                self.input_injector.set_protected_host_combos(self._protected_host_combos)
                    self.gamepad_hub.release_all_neutral()
                    self._broadcast_permissions_all()
                    self._emit_event(("REMOTE_PERMS", updated.to_dict()))
                    self._emit_peer_roster()
                    self._emit_event(("log", "WARN", "[Seguranca] Controle remoto e privilegios elevados revogados imediatamente."))
                elif action == "APPROVE_PEER" and len(cmd) > 1:
                    pid = str(cmd[1])
                    grant_ctrl = cmd[2] if len(cmd) > 2 else None
                    if pid == "peer:primary":
                        if grant_ctrl is not None:
                            self.security_gate.update_permissions(
                                allow_keyboard=bool(grant_ctrl),
                                allow_mouse=bool(grant_ctrl),
                            )
                        elif self._primary_legacy_peer:
                            self.security_gate.update_permissions(allow_keyboard=False, allow_mouse=False)
                        self._primary_approved = True
                        self.is_streaming_active.set()
                        if encoder is not None:
                            encoder.request_keyframe(force=True)
                        self.workspace_agent.broadcast_permissions()
                        if self._cursor_probe.is_locked:
                            self._broadcast_host_cursor_state(True)
                        SecurityAuditLog.record("peer_approved", {"peer_id": pid, "ip": self.target_ip})
                        self._emit_event(("REMOTE_PERMS", self.security_gate.permissions.to_dict()))
                        self._emit_peer_roster()
                        self._emit_event(("log", "SUCCESS", f"[Seguranca] Conexao aprovada pelo Host ({self.target_ip})."))
                    else:
                        for ex_entry in list(self._extra_peers.values()):
                            if ex_entry["peer_id"] == pid:
                                if grant_ctrl is not None:
                                    ex_entry["gate"].update_permissions(
                                        allow_keyboard=bool(grant_ctrl),
                                        allow_mouse=bool(grant_ctrl),
                                        allow_gamepad=bool(self.security_gate.permissions.allow_gamepad) if grant_ctrl else False,
                                    )
                                elif ex_entry.get("legacy_peer"):
                                    ex_entry["gate"].update_permissions(allow_keyboard=False, allow_mouse=False)
                                elif self._multi_peer_control_enabled:
                                    ex_entry["gate"].update_permissions(
                                        allow_keyboard=bool(self.security_gate.permissions.allow_keyboard),
                                        allow_mouse=bool(self.security_gate.permissions.allow_mouse),
                                        allow_gamepad=bool(self.security_gate.permissions.allow_gamepad),
                                    )
                                ex_entry["approved"] = True
                                self.is_streaming_active.set()
                                if encoder is not None:
                                    encoder.request_keyframe(force=True)
                                ex_entry["ws_agent"].broadcast_permissions()
                                SecurityAuditLog.record("peer_approved", {"peer_id": pid, "ip": ex_entry["addr"][0]})
                                self._emit_peer_roster()
                                break
                elif action == "REJECT_PEER" and len(cmd) > 1:
                    pid = str(cmd[1])
                    should_block = bool(cmd[2]) if len(cmd) > 2 else False
                    if pid == "peer:primary":
                        bad_ip = self.target_ip
                        if should_block and bad_ip:
                            self._rate_limiter.block_ip(bad_ip, duration_sec=600.0)
                        self._primary_approved = False
                        self._primary_approval_requested = False
                        self.punch_locked = False
                        self._target_ep = None
                        self.target_ip = ""
                        self.dp = DataPlaneSender(
                            pin=self._pin_raw,
                            send_raw_fn=self.send_datagram,
                            initial_bitrate_kbps=self._bitrate_kbps,
                            fps=self._fps,
                        )
                        SecurityAuditLog.record("peer_rejected", {"peer_id": pid, "ip": bad_ip, "blocked": should_block})
                        self._emit_event(("log", "WARN", f"[Seguranca] Conexao recusada pelo Host ({bad_ip})."))
                    else:
                        for p_k, ex_entry in list(self._extra_peers.items()):
                            if ex_entry["peer_id"] == pid:
                                bad_ip = ex_entry["addr"][0]
                                if should_block and bad_ip:
                                    self._rate_limiter.block_ip(bad_ip, duration_sec=600.0)
                                ex_entry["ws_agent"].close()
                                del self._extra_peers[p_k]
                                SecurityAuditLog.record("peer_rejected", {"peer_id": pid, "ip": bad_ip, "blocked": should_block})
                                break
                elif action == "HOST_ACTIVITY_OVERRIDE":
                    pause_s = float(cmd[1]) if len(cmd) > 1 else 2.0
                    self.security_gate.notify_local_host_activity(pause_sec=pause_s)
                    for ex_entry in list(self._extra_peers.values()):
                        ex_entry["gate"].notify_local_host_activity(pause_sec=pause_s)
                elif action == "ELEVATE_REMOTE_ADMIN":
                    self._request_admin_async()
                elif action == "TEST_GAMEPAD_RUMBLE":
                    slot_arg = cmd[1] if len(cmd) > 1 else None
                    dispatches = self.gamepad_hub.trigger_test_rumble(host_slot=slot_arg)
                    if slot_arg is None and not dispatches:
                        raw_req = RumbleRequestDTO(
                            local_slot=0xFF,
                            is_test_pulse=True,
                            low_freq_u16=52000,
                            high_freq_u16=38000,
                            duration_ms=500,
                        ).pack()
                        if self.dp.pake.confirmed:
                            self._send_rumble_to_peer("peer:primary", raw_req)
                        for entry in list(self._extra_peers.values()):
                            if entry["dp"].pake.confirmed:
                                self._send_rumble_to_peer(entry["peer_id"], raw_req)
                elif action == "SEND_CLIPBOARD" and len(cmd) > 1:
                    if self.security_gate.permissions.allow_clipboard and self.has_any_confirmed_peer():
                        self.workspace_agent.build_clipboard_frames(str(cmd[1]))
                        for entry in list(self._extra_peers.values()):
                            if entry["dp"].pake.confirmed:
                                entry["ws_agent"].build_clipboard_frames(str(cmd[1]))
                elif action == "SEND_FILE" and len(cmd) > 1:
                    if self.security_gate.permissions.allow_files and self.has_any_confirmed_peer():
                        try:
                            self.workspace_agent.build_file_transfer_frames(str(cmd[1]))
                            for entry in list(self._extra_peers.values()):
                                if entry["dp"].pake.confirmed:
                                    entry["ws_agent"].build_file_transfer_frames(str(cmd[1]))
                        except Exception as f_exc:
                            self._emit_event(("log", "WARN", f"[Arquivo P2P] Falha ao enviar: {f_exc}"))

        incoming_batch: List[Tuple[bytes, Tuple[str, int], bool, bool, int]] = []
        if self._bootstrap_packets:
            for b_pkt, b_addr, b_http in self._bootstrap_packets:
                bsid, bp = unpack_ws_slot_frame(b_pkt)
                incoming_batch.append((bp, b_addr, b_http, False, bsid))
            self._bootstrap_packets.clear()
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
                norm_addr = normalize_recv_addr(raw_addr)
                was_udp_relay = False
                if raw_pkt.startswith(MAGIC_RLY3) or raw_pkt.startswith(MAGIC_RLY2) or raw_pkt.startswith(MAGIC_RLY):
                    unwrapped = unwrap_relay_packet(raw_pkt)
                    if unwrapped and unwrapped[0] in (self.routing_pin, self.routing_pin[:8]):
                        was_udp_relay = True
                        raw_pkt = unwrapped[2]
                rx_sid, raw_pkt = unpack_ws_slot_frame(raw_pkt)
                incoming_batch.append((raw_pkt, norm_addr, False, was_udp_relay, rx_sid))

        for in_pkt, in_addr, from_http_relay, was_udp_relay, rx_slot_id in incoming_batch:
            if not in_pkt:
                continue
            from_udp_relay = bool((not from_http_relay) and (was_udp_relay or self._is_udp_relay_addr(in_addr)))
            from_any_relay = from_http_relay or from_udp_relay
            if not from_any_relay and self._rate_limiter.is_blocked(in_addr[0]):
                continue

            if in_pkt.startswith(MAGIC_SALT_REQ1):
                probe_id = self.host_id or self.routing_pin
                nonce = verify_salt_probe_request_v1(in_pkt, probe_id)
                if nonce is not None and (from_any_relay or self._salt_rl.allow(in_addr[0])):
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
                        sendto_dualstack(self.sock, rsp, in_addr[0], int(in_addr[1]))
                continue

            # Roteamento PAKE multi-peer (distingue Peer 1 vs Peers adicionais 2..8 pelo nonce CPace de 16B)
            is_pake_pkt = (
                (in_pkt.startswith(MAGIC_PAKE_SYN) and len(in_pkt) in (65, 81))
                or (in_pkt.startswith(MAGIC_PAKE_ACK) and len(in_pkt) == 81)
            )
            if is_pake_pkt:
                p_nonce = in_pkt[17:33]
                is_primary_peer = (
                    not self.dp.pake.confirmed
                    or self.dp.pake.peer_nonce is None
                    or self.dp.pake.peer_nonce == p_nonce
                )
                if not is_primary_peer:
                    if (not from_any_relay) and rx_slot_id == 0 and self._target_ep and in_addr == self._target_ep:
                        continue
                    extra_entry = self._extra_peers.get(p_nonce)
                    if extra_entry is None and len(self._extra_peers) < MAX_EXTRA_PEERS:
                        matched_ph: Optional[PendingPeerHandshake] = None
                        for ph in list(self._pending_handshakes):
                            if (rx_slot_id > 0 and ph.relay_slot_id == rx_slot_id) or (
                                (not from_any_relay) and (in_addr in ph.endpoint_set or in_addr[0] in ph.source_ips)
                            ):
                                matched_ph = ph
                                break
                        # Anti-DoS de slots: SYN2 direto nao pareado exige cookie stateless DAV_P2P_CK01
                        if matched_ph is None and (not from_any_relay) and in_pkt.startswith(MAGIC_PAKE_SYN):
                            if len(in_pkt) == 65:
                                ck = self._extra_cookies.build_cookie_challenge(in_addr[0], int(in_addr[1]), p_nonce)
                                sendto_dualstack(self.sock, ck, in_addr[0], int(in_addr[1]))
                                continue
                            if len(in_pkt) == 81 and not self._extra_cookies.verify_cookie(
                                in_addr[0], int(in_addr[1]), p_nonce, in_pkt[65:81]
                            ):
                                continue
                        dp_seed = matched_ph.dp if matched_ph is not None else None
                        if matched_ph is not None:
                            try:
                                self._pending_handshakes.remove(matched_ph)
                            except ValueError:
                                pass
                        p_meta = self._pending_peer_meta.get(in_addr[0]) or {}
                        rk_init = "ws_relay" if from_http_relay else ("udp_relay" if from_udp_relay else "direct")
                        eff_sid = (
                            rx_slot_id
                            if rx_slot_id > 0
                            else (matched_ph.relay_slot_id if matched_ph else int(p_meta.get("relay_slot") or 0))
                        )
                        extra_entry = self._create_extra_peer_entry(
                            p_nonce,
                            in_addr,
                            dp_inst=dp_seed,
                            route_kind=rk_init,
                            relay_slot_id=eff_sid,
                            legacy_peer=matched_ph.legacy_peer if matched_ph else bool(p_meta.get("legacy_peer", False)),
                            client_version=matched_ph.client_version if matched_ph else str(p_meta.get("client_version") or ""),
                            node_name=(
                                matched_ph.node_name
                                if matched_ph
                                else self._pending_peer_names.get(in_addr[0], "Cliente Adicional")
                            ),
                        )
                        self._extra_peers[p_nonce] = extra_entry
                    if extra_entry is not None:
                        if not from_any_relay:
                            extra_entry["addr"] = (in_addr[0], int(in_addr[1]))
                            extra_entry["route_kind"] = "direct"
                            extra_entry["dp"].set_target_mtu_for_ip(in_addr[0], use_relay=False)
                        else:
                            extra_entry["route_kind"] = "ws_relay" if from_http_relay else "udp_relay"
                            if rx_slot_id > 0:
                                extra_entry["relay_slot_id"] = rx_slot_id
                            extra_entry["dp"].set_target_mtu_for_ip("", use_relay=True)
                        extra_entry["last_seen"] = time.monotonic()
                        ex_evt, ex_reply = extra_entry["dp"].handle_incoming_packet(in_pkt)
                        if ex_evt == "pake_locked":
                            if not from_any_relay:
                                self._rate_limiter.block_ip(in_addr[0], duration_sec=300.0)
                            self._send_pake_reject_throttled(
                                ex_reply, p_nonce, in_addr, from_http_relay, from_udp_relay, rx_slot_id
                            )
                            self._emit_lockout_throttled(in_addr[0], peer_id=extra_entry["peer_id"])
                            extra_entry["ws_agent"].close()
                            self._extra_peers.pop(p_nonce, None)
                            continue
                        if ex_evt == "pake_auth_failed":
                            self._send_pake_reject_throttled(
                                ex_reply, p_nonce, in_addr, from_http_relay, from_udp_relay, rx_slot_id
                            )
                            if in_pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                                if self._record_pake_ip_failure(in_addr[0], p_nonce):
                                    self._emit_lockout_throttled(in_addr[0], peer_id=extra_entry["peer_id"])
                            continue
                        if ex_evt == "ignored" and in_pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                            if self._record_pake_ip_failure(in_addr[0], p_nonce):
                                self._emit_lockout_throttled(in_addr[0], peer_id=extra_entry["peer_id"])
                            continue
                        if ex_reply is not None:
                            self._send_to_peer_entry(extra_entry, ex_reply)
                        if ex_evt == "pake_confirmed":
                            extra_entry["confirmed_at"] = time.monotonic()
                            if extra_entry.get("approved"):
                                self.is_streaming_active.set()
                                if encoder is not None:
                                    encoder.request_keyframe(force=True)
                                extra_entry["ws_agent"].broadcast_permissions()
                                self._emit_peer_roster()
                                if self.auth_mode == "unattended":
                                    SecurityAuditLog.record(
                                        "unattended_session_authenticated",
                                        {"peer_id": extra_entry["peer_id"], "ip": in_addr[0]},
                                    )
                                    self._emit_event((
                                        "UNATTENDED_PEER_CONNECTED",
                                        {
                                            "peer_id": extra_entry["peer_id"],
                                            "ip": in_addr[0],
                                            "port": int(in_addr[1]),
                                            "node_name": extra_entry["node_name"],
                                            "active_peers": self._active_peer_count(),
                                            "perms": extra_entry["gate"].permissions.to_dict(),
                                        },
                                    ))
                                self._emit_event((
                                    "log",
                                    "SUCCESS",
                                    f"[Multi-Peer] Cliente adicional conectado em {format_endpoint_display(in_addr[0], in_addr[1])}.",
                                ))
                            elif not extra_entry.get("approval_requested"):
                                extra_entry["approval_requested"] = True
                                rk_lbl = (
                                    "Blind Relay WSS"
                                    if extra_entry["route_kind"] == "ws_relay"
                                    else (
                                        "Blind Relay UDP"
                                        if extra_entry["route_kind"] == "udp_relay"
                                        else ("LAN Direto" if self._is_lan_addr(in_addr[0]) else "P2P")
                                    )
                                )
                                self._emit_event((
                                    "PEER_APPROVAL_REQUEST",
                                    {
                                        "peer_id": extra_entry["peer_id"],
                                        "ip": in_addr[0],
                                        "port": int(in_addr[1]),
                                        "endpoint": format_endpoint_display(in_addr[0], in_addr[1]),
                                        "mode": rk_lbl,
                                        "sas_code": extra_entry["dp"].pake.sas_code,
                                        "node_name": extra_entry["node_name"],
                                        "legacy_peer": bool(extra_entry.get("legacy_peer", False)),
                                        "client_version": str(extra_entry.get("client_version") or ""),
                                    },
                                ))
                    continue

            # Verifica primeiro se o datagrama cifrado pertence a um peer adicional conectado
            handled_by_extra = False
            if not is_pake_pkt and self._extra_peers:
                candidate_extras: List[Dict[str, Any]] = []
                if rx_slot_id > 0:
                    for ex_e in list(self._extra_peers.values()):
                        if int(ex_e.get("relay_slot_id") or 0) == rx_slot_id:
                            candidate_extras.append(ex_e)
                else:
                    for ex_e in list(self._extra_peers.values()):
                        if ex_e["addr"] == in_addr or (from_any_relay and ex_e.get("route_kind") != "direct"):
                            candidate_extras.append(ex_e)
                for extra_entry in candidate_extras:
                    ex_evt, ex_payload = extra_entry["dp"].handle_incoming_packet(in_pkt)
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
                            if encoder is not None and (now_pli - self._last_pli_handled_mono) >= 0.20:
                                self._last_pli_handled_mono = now_pli
                                encoder.request_keyframe(force=False)
                        elif ex_evt == "rekey_ack" and ex_payload is not None:
                            self._send_to_peer_entry(extra_entry, ex_payload)
                        break
            if handled_by_extra:
                continue

            evt, reply_ack = self.dp.handle_incoming_packet(in_pkt)
            in_p_nonce = in_pkt[17:33] if is_pake_pkt else b""
            if evt == "pake_locked":
                if not from_any_relay:
                    self._rate_limiter.block_ip(in_addr[0], duration_sec=300.0)
                self._send_pake_reject_throttled(
                    reply_ack, in_p_nonce, in_addr, from_http_relay, from_udp_relay, rx_slot_id
                )
                self._emit_lockout_throttled(in_addr[0])
                continue
            if evt == "pake_auth_failed":
                self._send_pake_reject_throttled(
                    reply_ack, in_p_nonce, in_addr, from_http_relay, from_udp_relay, rx_slot_id
                )
                if in_pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                    if self._record_pake_ip_failure(in_addr[0], in_p_nonce):
                        self._emit_lockout_throttled(in_addr[0])
                continue
            if is_pake_pkt and evt == "ignored" and in_pkt.startswith(MAGIC_PAKE_ACK) and not from_any_relay:
                if self._record_pake_ip_failure(in_addr[0], in_p_nonce):
                    self._emit_lockout_throttled(in_addr[0])
                continue
            if evt != "other":
                self._primary_last_seen = time.monotonic()
            if evt in ("pake_confirmed", "pake_ack"):
                should_switch = (
                    not self.punch_locked
                    or ((self.use_relay or self.use_http_relay) and not from_any_relay)
                    or (not from_any_relay and not self._is_lan_addr(self.target_ip) and self._is_lan_addr(in_addr[0]))
                )
                route_switched = False
                if should_switch and not from_any_relay:
                    new_ip, new_port = in_addr[0], int(in_addr[1])
                    self._target_ep = (new_ip, new_port)
                    self.target_ip, self.target_port = new_ip, new_port
                    self._primary_route_kind = "direct"
                    self.dp.set_target_mtu_for_ip(new_ip, use_relay=False)
                    self.punch_locked = True
                    self.use_relay = False
                    self._stop_http_relay()
                    if self._primary_approved:
                        self.is_streaming_active.set()
                    if self._is_lan_addr(new_ip):
                        mode_tag = "LAN Direto"
                    elif is_ipv6_address(new_ip):
                        mode_tag = "IPv6 P2P Direto"
                    else:
                        mode_tag = "WAN P2P Direto"
                    self._primary_route_mode = mode_tag
                    route_switched = True
                elif from_http_relay and not self.punch_locked:
                    self.use_http_relay = True
                    self.use_relay = False
                    self.punch_locked = True
                    self._primary_route_kind = "ws_relay"
                    if rx_slot_id > 0:
                        self._primary_relay_slot_id = rx_slot_id
                    self.dp.set_target_mtu_for_ip("", use_relay=True)
                    self._primary_route_mode = (
                        "Blind Relay WSS"
                        if (self._http_relay is not None and self._http_relay.transport_mode == "ws")
                        else "Blind Relay HTTP"
                    )
                    if self._primary_approved:
                        self.is_streaming_active.set()
                    route_switched = True
                elif from_udp_relay and not self.punch_locked:
                    self.use_relay = True
                    self.punch_locked = True
                    self._primary_route_kind = "udp_relay"
                    if rx_slot_id > 0:
                        self._primary_relay_slot_id = rx_slot_id
                    self.dp.set_target_mtu_for_ip("", use_relay=True)
                    self._primary_route_mode = "Blind Relay UDP"
                    if self._primary_approved:
                        self.is_streaming_active.set()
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
                        sendto_dualstack(self.sock, reply_ack, in_addr[0], in_addr[1])

                if self.dp.pake.confirmed and (evt == "pake_confirmed" or route_switched or not self._primary_route_locked_emitted):
                    self._primary_route_locked_emitted = True
                    if self._primary_route_kind == "direct" and self._target_ep:
                        log_ip, log_port = self._target_ep
                    elif self.relay_addr:
                        log_ip, log_port = self.relay_addr
                    else:
                        log_ip, log_port = in_addr[0], int(in_addr[1])
                    print(
                        f"[Sender PAKE] Tunel autenticado ({self._primary_route_mode}) -> "
                        f"{format_endpoint_display(log_ip, log_port)}"
                    )
                    self._emit_event(("P2P_LOCKED", log_ip, int(log_port), self._primary_route_mode))

                if evt == "pake_confirmed":
                    self._primary_last_seen = time.monotonic()
                    if self._primary_approved:
                        self.is_streaming_active.set()
                        if encoder is not None:
                            encoder.request_keyframe(force=True)
                        self.workspace_agent.broadcast_permissions()
                        self._emit_peer_roster()
                        if self.auth_mode == "unattended":
                            SecurityAuditLog.record(
                                "unattended_session_authenticated",
                                {"peer_id": "peer:primary", "ip": self.target_ip or in_addr[0]},
                            )
                            self._emit_event((
                                "UNATTENDED_PEER_CONNECTED",
                                {
                                    "peer_id": "peer:primary",
                                    "ip": self.target_ip or in_addr[0],
                                    "port": int(in_addr[1]),
                                    "node_name": self._pending_peer_names.get(
                                        self.target_ip or in_addr[0], self._primary_node_name
                                    ),
                                    "active_peers": self._active_peer_count(),
                                    "perms": self.security_gate.permissions.to_dict(),
                                },
                            ))
                    elif not self._primary_approval_requested:
                        self._primary_approval_requested = True
                        peer_ip = self.target_ip or in_addr[0]
                        peer_port = self.target_port or int(in_addr[1])
                        p_meta = self._pending_peer_meta.get(peer_ip) or {}
                        self._emit_event((
                            "PEER_APPROVAL_REQUEST",
                            {
                                "peer_id": "peer:primary",
                                "ip": peer_ip,
                                "port": peer_port,
                                "endpoint": format_endpoint_display(peer_ip, peer_port),
                                "mode": self._primary_route_mode,
                                "sas_code": self.dp.pake.sas_code,
                                "node_name": self._pending_peer_names.get(peer_ip, self._primary_node_name),
                                "legacy_peer": bool(p_meta.get("legacy_peer", self._primary_legacy_peer)),
                                "client_version": str(p_meta.get("client_version", self._primary_client_version)),
                            },
                        ))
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
                if self._primary_approved and encoder is not None and (now_pli - self._last_pli_handled_mono) >= 0.20:
                    self._last_pli_handled_mono = now_pli
                    encoder.request_keyframe(force=False)
                continue
            elif evt == "rekey_ack" and reply_ack is not None:
                self.send_datagram(reply_ack)
                continue
            elif evt in ("sqp_ack", "heartbeat", "rekey_completed"):
                continue

            if in_pkt in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY"):
                if (not self.punch_locked or not self.dp.pake.confirmed) and self.relay_addr:
                    was_relay = self.use_relay
                    self.use_relay = True
                    self.dp.set_target_mtu_for_ip("", use_relay=True)
                    if self._primary_approved:
                        self.is_streaming_active.set()
                    self._send_punch_burst()
                    if not was_relay:
                        print(f"[Sender P2P] Blind Encrypted UDP Relay pronto via {format_endpoint_display(self.relay_addr[0], self.relay_addr[1])}")

        now = time.monotonic()
        if not self.dp.pake.confirmed:
            if (self.candidates or self.target_ip or self.use_relay or self.use_http_relay) and (now - self.last_punch_sent >= 0.045):
                self._send_punch_burst()

            if self.candidates and not self.punch_locked:
                elapsed_punch = now - self.punch_started_at
                if elapsed_punch >= 0.85 and self.relay_addr and not self.use_relay and (now - self.last_relay_bind >= 0.3):
                    sendto_dualstack(
                        self.sock,
                        self._relay_framer.wrap(b"BIND", target_slot_id=self._primary_relay_slot_id),
                        self.relay_addr[0],
                        self.relay_addr[1],
                    )
                    self.last_relay_bind = now
                if elapsed_punch >= 1.70 and not self.use_relay and not self.use_http_relay and self.relay_http_base_url:
                    self._start_http_relay_if_needed()
                if elapsed_punch >= 1.6 and not self.target_ip:
                    best_ip, best_port, best_mode = self.candidates[0]
                    self._target_ep = (best_ip, int(best_port))
                    self.target_ip, self.target_port = best_ip, best_port
                    self.dp.set_target_mtu_for_ip(best_ip)
                    self.is_streaming_active.set()
                    print(f"[Sender P2P] Sondando rota primaria PAKE ({best_mode}) para {format_endpoint_display(best_ip, best_port)}")
        elif (
            self.dp.pake.confirmed
            and self.candidates
            and self.punch_started_at > 0.0
            and (now - self.punch_started_at <= 6.0)
            and (self.use_relay or self.use_http_relay or not self._is_lan_addr(self.target_ip))
            and (now - self.last_lan_upgrade_sent >= 0.20)
        ):
            self._send_lan_upgrade_probe()
        elif not self.is_streaming_active.is_set() and (now - self.last_keepalive >= 15.0):
            send_stun_keepalive(self.sock)
            self.last_keepalive = now

    def send_datagram(self, pkt: bytes):
        if self.use_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(pkt, target_slot_id=self._primary_relay_slot_id)
            return

        use_rly = self.use_relay
        rly = self.relay_addr
        if use_rly and rly:
            wrapped = self._relay_framer.wrap(pkt, target_slot_id=self._primary_relay_slot_id)
            sendto_dualstack(self.sock, wrapped, rly[0], rly[1])
            return

        ep = self._target_ep
        if ep:
            if not sendto_dualstack(self.sock, pkt, ep[0], ep[1]):
                sendto_dualstack(self.sock, pkt, ep[0], ep[1])

    def close(self):
        self._stop_http_relay()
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
        self.rd_service.close()
        try:
            self.sock.close()
        except Exception:
            pass


def run_sender_subprocess(
    target_ip: str,
    target_port: int,
    pin: str,
    width: int,
    height: int,
    fps: int,
    bitrate_kbps: int,
    stats_queue: "mp.Queue",
    stop_event: "mp.Event",
    codec_type: str = "h264_nvenc",
    monitor_index: int = 0,
    cmd_queue: Optional["mp.Queue"] = None,
    evt_queue: Optional["mp.Queue"] = None,
    bind_port: Optional[int] = None,
    audio_enabled: bool = True,
    initial_permissions: Optional[Dict[str, bool]] = None,
    require_host_approval: bool = False,
    auth_mode: str = "interactive",
    host_id: str = "",
    auth_salt_hex: str = "",
    unattended_perms: Optional[Dict[str, bool]] = None,
    routing_pin: str = "",
    inherited_sock: Optional[socket.socket] = None,
    initial_packet: Optional[bytes] = None,
    initial_addr: Optional[Tuple[str, int]] = None,
    inherited_endpoint_info: Optional[Dict[str, object]] = None,
    fidelity_profile: str = "auto",
):
    """Subprocesso dedicado de captura, compressao e envio UDP a 60 FPS."""
    if sys.platform == "win32":
        try:
            ctypes.windll.winmm.timeBeginPeriod(1)
        except Exception:
            pass
        try:
            _u32_sub = ctypes.windll.user32
            _u32_sub.SetProcessDPIAware()
            _h_desk_sub = _u32_sub.OpenDesktopW("Default", 0, False, 0x01FF)
            if _h_desk_sub:
                _u32_sub.SetThreadDesktop(_h_desk_sub)
        except Exception:
            pass

    try:
        probe_init()
    except Exception:
        pass

    _elevate_process_priority(ABOVE_NORMAL_PRIORITY_CLASS)

    is_win32 = sys.platform == "win32"
    user32 = ctypes.windll.user32 if is_win32 else None
    gdi32 = ctypes.windll.gdi32 if is_win32 else None

    if is_win32 and gdi32 and user32:
        gdi32.CreateDCW.restype = wintypes.HANDLE
        gdi32.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = wintypes.HANDLE
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HANDLE]
        gdi32.CreateDIBSection.restype = wintypes.HANDLE
        gdi32.CreateDIBSection.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        gdi32.SelectObject.restype = wintypes.HANDLE
        gdi32.SelectObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        gdi32.BitBlt.restype = wintypes.BOOL
        gdi32.BitBlt.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HANDLE, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
        ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HANDLE]
        user32.GetDC.restype = wintypes.HANDLE
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HANDLE]

    all_monitors = enumerate_system_monitors()
    target_mon = all_monitors[monitor_index] if 0 <= monitor_index < len(all_monitors) else all_monitors[0]
    src_x, src_y = target_mon["left"], target_mon["top"]
    src_w, src_h = target_mon["width"], target_mon["height"]

    total_frames_captured = 0
    total_frames_encoded = 0
    total_frames_sent = 0
    total_bytes_sent = 0
    total_packets_sent = 0
    latest_payload_kb = 32
    latest_lat_ms = 0.0
    active_codec_tag = codec_type.upper()

    is_streaming_active = threading.Event()
    if target_ip and str(target_ip).strip():
        is_streaming_active.set()
    audio_muted_evt = threading.Event()
    if not audio_enabled:
        audio_muted_evt.set()
    input_wake_evt = threading.Event()
    mon_bounds = MonitorBounds(left=src_x, top=src_y, width=src_w, height=src_h)

    effective_bind_port = int(bind_port if bind_port is not None else (target_port or 9000))

    transport = SenderTransportEndpoint(
        bind_port=effective_bind_port,
        initial_target_ip=target_ip,
        initial_target_port=target_port,
        pin=pin,
        is_streaming_active=is_streaming_active,
        cmd_queue=cmd_queue,
        evt_queue=evt_queue,
        bitrate_kbps=bitrate_kbps,
        fps=fps,
        audio_muted_evt=audio_muted_evt,
        monitor_bounds=mon_bounds,
        initial_permissions=initial_permissions,
        input_wake_evt=input_wake_evt,
        require_host_approval=require_host_approval,
        auth_mode=auth_mode,
        host_id=host_id,
        auth_salt_hex=auth_salt_hex,
        unattended_perms=unattended_perms,
        routing_pin=routing_pin,
        inherited_sock=inherited_sock,
        initial_packet=initial_packet,
        initial_addr=initial_addr,
        inherited_endpoint_info=inherited_endpoint_info,
    )

    _tel_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    _tel_sock.setblocking(False)
    disable_win_udp_connreset(_tel_sock)

    use_wgc = False
    wgc_ctrl = None

    if _WGC_AVAILABLE and is_win32 and os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1":
        try:
            wgc_mon_idx = (monitor_index + 1) if monitor_index is not None and monitor_index >= 0 else 1
            if wgc_mon_idx > len(all_monitors):
                wgc_mon_idx = 1

            wgc_ring = TripleFrameRing(height=height, width=width, channels=4)
            has_first_frame = threading.Event()

            capture = WindowsCapture(
                cursor_capture=True,
                draw_border=False,
                monitor_index=wgc_mon_idx,
            )

            @capture.event
            def on_frame_arrived(frame: Frame, ctrl: InternalCaptureControl):
                nonlocal total_frames_captured
                if stop_event.is_set():
                    ctrl.stop()
                    return

                _t0 = time.perf_counter()
                dst_buf = wgc_ring.write_buffer()
                if frame.width != width or frame.height != height:
                    if _HAS_CV2:
                        interp = (
                            cv2.INTER_AREA
                            if (frame.width > width or frame.height > height)
                            else cv2.INTER_LINEAR
                        )
                        cv2.resize(
                            frame.frame_buffer, (width, height),
                            dst=dst_buf, interpolation=interp,
                        )
                else:
                    np.copyto(dst_buf, frame.frame_buffer)
                _t1 = time.perf_counter()

                total_frames_captured = wgc_ring.publish_write(_t0, _t1)
                has_first_frame.set()

            @capture.event
            def on_closed():
                pass

            def _start_wgc_capture():
                nonlocal wgc_ctrl
                if wgc_ctrl is not None:
                    return wgc_ctrl
                wgc_ring.reset()
                ctrl = capture.start_free_threaded()
                print(f"[Sender WGC] Captura Direct3D ativa no Monitor {wgc_mon_idx} ({src_w}x{src_h} -> {width}x{height} @ {fps} FPS).")
                return ctrl

            def _stop_wgc_capture():
                nonlocal wgc_ctrl
                if wgc_ctrl is not None:
                    try:
                        wgc_ctrl.stop()
                    except Exception:
                        pass
                    wgc_ctrl = None
                    wgc_ring.reset()
                    has_first_frame.clear()

            if is_streaming_active.is_set() and transport.has_any_confirmed_peer():
                wgc_ctrl = _start_wgc_capture()
            else:
                print(f"[Sender WGC] Standby 0% GPU ativo no Monitor {wgc_mon_idx} aguardando autenticacao do peer.")
            use_wgc = True
        except Exception as wgc_err:
            print(f"[Sender] WGC indisponivel ({wgc_err}); alternando para captura de contingencia.")
            use_wgc = False

    hdc_screen = None
    hdc_mems: list = []
    hbms: list = []
    NUM_BUFS = 6

    if not use_wgc:
        free_buffers: "queue.Queue[int]" = queue.Queue()
        for i in range(NUM_BUFS):
            free_buffers.put(i)
        ready_buffers: "queue.Queue[Tuple[int, int, float, float]]" = queue.Queue(maxsize=NUM_BUFS)

        if is_win32 and gdi32 and user32 and os.environ.get("DAV_HEADLESS_SYNTHETIC") != "1":
            hdc_screen = user32.GetDC(0)

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                    ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                    ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                    ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                    ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                    ("biClrImportant", ctypes.c_uint32),
                ]

            class BITMAPINFO(ctypes.Structure):
                _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0

            need_scale = (width != src_w or height != src_h)
            arrays = []
            for _ in range(NUM_BUFS):
                hdc_m = gdi32.CreateCompatibleDC(hdc_screen)
                p_b = ctypes.c_void_p()
                h_b = gdi32.CreateDIBSection(hdc_m, ctypes.byref(bmi), 0, ctypes.byref(p_b), None, 0)
                gdi32.SelectObject(hdc_m, h_b)
                arr = np.ctypeslib.as_array(
                    ctypes.cast(p_b, ctypes.POINTER(ctypes.c_uint8)), shape=(height, width, 4)
                )
                hdc_mems.append(hdc_m)
                hbms.append(h_b)
                arrays.append(arr)

            def _capture_worker():
                nonlocal total_frames_captured
                _set_thread_perf(THREAD_PRIORITY_TIME_CRITICAL, 0)
                try:
                    _u32_cap = ctypes.windll.user32
                    _h_desk_cap = _u32_cap.OpenDesktopW("Default", 0, False, 0x01FF)
                    if _h_desk_cap:
                        _u32_cap.SetThreadDesktop(_h_desk_cap)
                except Exception:
                    pass

                target_cadence_fps = (fps + 2.0) if fps >= 60 else float(fps)
                frame_interval = 1.0 / target_cadence_fps
                t_target = time.perf_counter() + frame_interval
                cap_id_gdi = 0

                while not stop_event.is_set():
                    if not is_streaming_active.is_set():
                        time.sleep(0.03)
                        t_target = time.perf_counter() + frame_interval
                        continue

                    try:
                        buf_idx = free_buffers.get(timeout=0.05)
                    except queue.Empty:
                        continue

                    _t_cap_start = time.perf_counter()
                    if need_scale:
                        gdi32.SetStretchBltMode(hdc_mems[buf_idx], 3)
                        gdi32.StretchBlt(
                            hdc_mems[buf_idx], 0, 0, width, height,
                            hdc_screen, src_x, src_y, src_w, src_h, 0x00CC0020,
                        )
                    else:
                        gdi32.BitBlt(
                            hdc_mems[buf_idx], 0, 0, width, height,
                            hdc_screen, src_x, src_y, 0x00CC0020,
                        )
                    _t_cap_end = time.perf_counter()

                    cap_id_gdi += 1
                    total_frames_captured = cap_id_gdi

                    if ready_buffers.qsize() >= 5:
                        try:
                            old_b, _, _, _ = ready_buffers.get_nowait()
                            free_buffers.put_nowait(old_b)
                        except Exception:
                            pass

                    ready_buffers.put((buf_idx, cap_id_gdi, _t_cap_start, _t_cap_end))

                    now = time.perf_counter()
                    slack = t_target - now
                    if slack > 0.003:
                        time.sleep(slack - 0.0015)
                    while time.perf_counter() < t_target:
                        pass
                    t_target = max(t_target + frame_interval, time.perf_counter())

        else:
            arrays = [np.zeros((height, width, 4), dtype=np.uint8) for _ in range(NUM_BUFS)]

            def _capture_worker():
                nonlocal total_frames_captured
                _set_thread_perf(0, 0)
                target_cadence_fps = (fps + 2.0) if fps >= 60 else float(fps)
                frame_interval = 1.0 / target_cadence_fps
                t_target = time.perf_counter() + frame_interval
                cap_id_linux = 0

                portal_cap = None
                sct = None
                mon_box = None
                cached_src_shape = None
                cached_y_idx = None
                cached_x_idx = None
                consecutive_black_mss = 0
                tried_portal_fallback = False

                is_synthetic = os.environ.get("DAV_HEADLESS_SYNTHETIC") == "1"

                def _open_linux_capture():
                    nonlocal portal_cap, sct, mon_box, tried_portal_fallback
                    if is_synthetic:
                        return
                    if is_wayland_session():
                        tried_portal_fallback = True
                        if evt_queue is not None:
                            evt_queue.put((
                                "log",
                                "INFO",
                                "[Wayland] Sessao Wayland detectada — negociando portal PipeWire (restore_token 1x)...",
                            ))
                        candidate = WaylandPortalCapturer(width=width, height=height, fps=fps, enable_remote_desktop=True)
                        if candidate.start(wait_first_frame_timeout=60.0):
                            portal_cap = candidate
                            transport.attach_wayland_portal(portal_cap)
                            if cmd_queue is not None:
                                cmd_queue.put(("request_idr",))
                            if evt_queue is not None:
                                evt_queue.put((
                                    "log",
                                    "SUCCESS",
                                    f"[Wayland] Captura PipeWire ativa em {width}x{height} @ {fps} FPS.",
                                ))
                        else:
                            if evt_queue is not None:
                                evt_queue.put((
                                    "log",
                                    "WARN",
                                    f"[Wayland] Portal PipeWire indisponivel ({candidate.last_error}). Tentando fallback X11/MSS...",
                                ))

                    if portal_cap is None:
                        try:
                            import mss
                            sct = mss.mss()
                            mon_idx = min(monitor_index + 1, len(sct.monitors) - 1) if len(sct.monitors) > 1 else 1
                            mon_box = sct.monitors[mon_idx]
                        except Exception:
                            sct = None

                def _close_linux_capture():
                    nonlocal portal_cap, sct, mon_box
                    if portal_cap is not None:
                        try:
                            portal_cap.close()
                        except Exception:
                            pass
                        portal_cap = None
                    if sct is not None:
                        try:
                            sct.close()
                        except Exception:
                            pass
                        sct = None
                    mon_box = None

                while not stop_event.is_set():
                    if not is_streaming_active.is_set() or not transport.has_any_confirmed_peer():
                        if portal_cap is not None or sct is not None:
                            _close_linux_capture()
                        time.sleep(0.03)
                        t_target = time.perf_counter() + frame_interval
                        continue

                    if not is_synthetic and portal_cap is None and sct is None:
                        _open_linux_capture()

                    try:
                        buf_idx = free_buffers.get(timeout=0.05)
                    except queue.Empty:
                        continue

                    _t_cap_start = time.perf_counter()
                    captured = False

                    if portal_cap is not None:
                        captured = portal_cap.grab_into(arrays[buf_idx])
                    elif sct and mon_box:
                        try:
                            sct_img = sct.grab(mon_box)
                            arr_src = np.asarray(sct_img, dtype=np.uint8)
                            if arr_src.shape[0] != height or arr_src.shape[1] != width:
                                if _HAS_CV2:
                                    interp = (
                                        cv2.INTER_AREA
                                        if (arr_src.shape[1] > width or arr_src.shape[0] > height)
                                        else cv2.INTER_LINEAR
                                    )
                                    cv2.resize(
                                        arr_src,
                                        (width, height),
                                        dst=arrays[buf_idx],
                                        interpolation=interp,
                                    )
                                else:
                                    if cached_src_shape != arr_src.shape[:2]:
                                        cached_src_shape = arr_src.shape[:2]
                                        cached_y_idx = np.linspace(0, arr_src.shape[0] - 1, height).astype(np.intp)
                                        cached_x_idx = np.linspace(0, arr_src.shape[1] - 1, width).astype(np.intp)
                                    np.copyto(arrays[buf_idx], arr_src[cached_y_idx][:, cached_x_idx])
                            else:
                                np.copyto(arrays[buf_idx], arr_src)
                            captured = True

                            if not tried_portal_fallback and cap_id_linux < 12:
                                if not np.any(arrays[buf_idx][::16, ::16, :3]):
                                    consecutive_black_mss += 1
                                    if consecutive_black_mss >= 8:
                                        tried_portal_fallback = True
                                        if evt_queue is not None:
                                            evt_queue.put((
                                                "log",
                                                "WARN",
                                                "[Captura Linux] XWayland bloqueou leitura X11. Migrando para PipeWire Portal...",
                                            ))
                                        candidate = WaylandPortalCapturer(width=width, height=height, fps=fps, enable_remote_desktop=True)
                                        if candidate.start(wait_first_frame_timeout=60.0):
                                            portal_cap = candidate
                                            transport.attach_wayland_portal(portal_cap)
                                            portal_cap.grab_into(arrays[buf_idx])
                                            if cmd_queue is not None:
                                                cmd_queue.put(("request_idr",))
                                            try:
                                                sct.close()
                                            except Exception:
                                                pass
                                            sct = None
                                else:
                                    consecutive_black_mss = 0
                        except Exception:
                            captured = False

                    if not captured:
                        arrays[buf_idx].fill(32)
                        arrays[buf_idx][:, :, 0] = (cap_id_linux * 5) % 255
                        arrays[buf_idx][:, :, 1] = 140
                        arrays[buf_idx][:, :, 2] = 220
                        arrays[buf_idx][:, :, 3] = 255

                    _t_cap_end = time.perf_counter()
                    cap_id_linux += 1
                    total_frames_captured = cap_id_linux

                    if ready_buffers.qsize() >= 5:
                        try:
                            old_b, _, _, _ = ready_buffers.get_nowait()
                            free_buffers.put_nowait(old_b)
                        except Exception:
                            pass

                    ready_buffers.put((buf_idx, cap_id_linux, _t_cap_start, _t_cap_end))

                    now = time.perf_counter()
                    slack = t_target - now
                    if slack > 0.003:
                        time.sleep(slack - 0.0015)
                    while time.perf_counter() < t_target:
                        pass
                    t_target = max(t_target + frame_interval, time.perf_counter())

                if portal_cap is not None:
                    portal_cap.close()
                if sct:
                    try:
                        sct.close()
                    except Exception:
                        pass

    def _encode_and_transmit_frame(
        frame_bgra: np.ndarray,
        t_cap_start: float,
        t_cap_end: float,
        encoder: VideoEncoder,
    ):
        nonlocal total_frames_encoded, total_frames_sent, total_bytes_sent, total_packets_sent, latest_payload_kb, latest_lat_ms

        if not transport.has_any_confirmed_peer():
            return

        frame_interval = 1.0 / float(max(1, fps))

        t_enc_start = time.perf_counter()
        payload = encoder.encode(frame_bgra)
        t_enc_end = time.perf_counter()

        if not payload:
            return

        total_frames_encoded += 1
        frame_id = total_frames_encoded
        latest_payload_kb = max(1, len(payload) // 1024)
        is_keyframe = encoder.last_frame_was_keyframe or (frame_id == 1)

        t_send_start = time.perf_counter()
        pkts_sent, frame_sent_bytes, _ = transport.broadcast_video_frame(
            payload,
            is_keyframe=is_keyframe,
            frame_interval_sec=frame_interval,
            stop_check=stop_event.is_set,
        )
        t_send_end = time.perf_counter()

        total_packets_sent += pkts_sent
        total_frames_sent += 1
        total_bytes_sent += frame_sent_bytes
        latest_lat_ms = (t_send_end - t_cap_start) * 1000.0

        if _probe_send is not None and frame_id % 3 == 0:
            _probe_send("capture", t_cap_start, t_cap_end, frame_id)
            _probe_send("encode", t_enc_start, t_enc_end, frame_id)
            _probe_send("send", t_send_start, t_send_end, frame_id)
            _probe_send("e2e", t_cap_start, t_send_end, frame_id)

    def _encode_send_worker_wgc():
        nonlocal active_codec_tag, wgc_ctrl
        _set_thread_perf(THREAD_PRIORITY_HIGHEST, 0)

        encoder = VideoEncoder(
            codec_type=codec_type, width=width, height=height,
            fps=fps, bitrate_kbps=bitrate_kbps,
            fidelity_profile=fidelity_profile,
        )
        active_codec_tag = encoder.active_backend_name

        frame_interval = 1.0 / float(max(1, fps))
        min_frame_spacing = frame_interval * 0.94
        static_keepalive_sec = 0.250
        last_encode_t = 0.0
        last_encoded_cap_id = -1

        while not stop_event.is_set():
            transport.poll_control(encoder)

            if not is_streaming_active.is_set() or not transport.has_any_confirmed_peer():
                if wgc_ctrl is not None:
                    _stop_wgc_capture()
                    last_encoded_cap_id = -1
                time.sleep(0.02)
                continue

            if wgc_ctrl is None:
                try:
                    wgc_ctrl = _start_wgc_capture()
                    last_encoded_cap_id = -1
                    t_wait_first = time.monotonic() + 1.2
                    while not stop_event.is_set() and not has_first_frame.is_set() and time.monotonic() < t_wait_first:
                        transport.poll_control(encoder)
                        has_first_frame.wait(timeout=0.04)
                except Exception as wgc_wake_err:
                    print(f"[Sender WGC] Aguardando area de trabalho pronta ({wgc_wake_err})...")
                    time.sleep(0.5)
                    continue

            now = time.perf_counter()
            if last_encode_t > 0.0:
                next_allowed_t = last_encode_t + min_frame_spacing
                rem = next_allowed_t - now
                if rem > 0.002:
                    time.sleep(rem - 0.001)
                while time.perf_counter() < next_allowed_t and not stop_event.is_set():
                    pass

            enc_buf, cur_cap_id, t_cap_s, t_cap_e, is_new = wgc_ring.acquire_latest(last_encoded_cap_id)
            force_idr_pending = bool(getattr(encoder, "_force_next_idr", False))
            elapsed_since_enc = (time.perf_counter() - last_encode_t) if last_encode_t > 0.0 else static_keepalive_sec

            if cur_cap_id == 0:
                wgc_ring.new_frame_evt.wait(timeout=0.016)
                continue

            # Evita re-codificar quadros duplicados durante picos de GPU 3D (elimina beat judder),
            # mantendo refresh leve em telas completamente estaticas ou IDR solicitado por PLI.
            if (not is_new) and (not force_idr_pending) and (elapsed_since_enc < static_keepalive_sec):
                wait_slice = min(0.016, max(0.002, static_keepalive_sec - elapsed_since_enc))
                wgc_ring.new_frame_evt.wait(timeout=wait_slice)
                input_wake_evt.clear()
                continue

            last_encode_t = time.perf_counter()
            last_encoded_cap_id = cur_cap_id
            input_wake_evt.clear()
            _encode_and_transmit_frame(
                enc_buf,
                t_cap_s,
                t_cap_e,
                encoder,
            )

        encoder.close()

    def _encode_send_worker_buffered():
        nonlocal active_codec_tag
        _set_thread_perf(THREAD_PRIORITY_HIGHEST, 0)

        encoder = VideoEncoder(
            codec_type=codec_type, width=width, height=height,
            fps=fps, bitrate_kbps=bitrate_kbps,
            fidelity_profile=fidelity_profile,
        )
        active_codec_tag = encoder.active_backend_name

        while not stop_event.is_set() or not ready_buffers.empty():
            transport.poll_control(encoder)

            if not is_streaming_active.is_set() or not transport.has_any_confirmed_peer():
                time.sleep(0.01)
                continue

            try:
                buf_idx, _, t_cap_start, t_cap_end = ready_buffers.get(timeout=0.03)
            except queue.Empty:
                continue

            while not ready_buffers.empty():
                try:
                    newer = ready_buffers.get_nowait()
                    free_buffers.put_nowait(buf_idx)
                    buf_idx, _, t_cap_start, t_cap_end = newer
                except queue.Empty:
                    break

            frame_view = arrays[buf_idx]
            _encode_and_transmit_frame(
                frame_view,
                t_cap_start,
                t_cap_end,
                encoder,
            )
            free_buffers.put(buf_idx)

        encoder.close()

    def _audio_tx_worker():
        while not stop_event.is_set():
            if not is_streaming_active.is_set() or not transport.has_any_confirmed_peer():
                time.sleep(0.05)
                continue
            audio_cap = None
            audio_enc = None
            try:
                audio_cap = create_audio_capturer()
                audio_enc = OpusAudioEncoder(bitrate_bps=96000, enable_lbrr_piggyback=True)
                while not stop_event.is_set():
                    if not is_streaming_active.is_set() or not transport.has_any_confirmed_peer():
                        break
                    pcm = audio_cap.read_frame(timeout=0.025)
                    if pcm is None:
                        continue
                    if audio_muted_evt.is_set():
                        continue
                    use_lbrr = transport.dp.sqp.loss_rate > 0.005
                    enc_pkt = audio_enc.encode(pcm, lbrr_active=use_lbrr)
                    if enc_pkt:
                        transport.broadcast_audio_frame(enc_pkt, is_lbrr=use_lbrr)
            except Exception as exc:
                print(f"[Audio TX] Reiniciando captura apos falha transitoria ({exc}).")
                time.sleep(0.35)
            finally:
                if audio_enc is not None:
                    try:
                        audio_enc.close()
                    except Exception:
                        pass
                if audio_cap is not None:
                    try:
                        audio_cap.close()
                    except Exception:
                        pass

    def _control_rx_worker():
        _set_thread_perf(THREAD_PRIORITY_TIME_CRITICAL, 0)
        last_hk = time.monotonic()
        while not stop_event.is_set():
            try:
                is_idle = (
                    not transport.has_any_confirmed_peer()
                    and not transport.candidates
                    and not transport.target_ip
                    and not transport._bootstrap_packets
                )
                rlist, _, _ = select.select([transport.sock], [], [], 0.05 if is_idle else 0.002)
                if (
                    rlist
                    or transport._http_rx_queue
                    or transport._bootstrap_packets
                    or not transport.dp.pake.confirmed
                    or (cmd_queue is not None and not cmd_queue.empty())
                ):
                    transport.poll_control()
                now_hk = time.monotonic()
                if (now_hk - last_hk) >= 0.025:
                    last_hk = now_hk
                    transport.tick_remote_housekeeping(now_mono=now_hk)
            except Exception:
                time.sleep(0.005)

    t_ctrl = threading.Thread(target=_control_rx_worker, daemon=True, name="DAV-Control-RX")
    t_ctrl.start()

    t_audio = threading.Thread(target=_audio_tx_worker, daemon=True, name="DAV-Audio-TX")
    t_audio.start()

    if use_wgc:
        t_capture = None
        t_encode = threading.Thread(target=_encode_send_worker_wgc, daemon=True, name="DAV-EncodeSend-WGC")
        t_encode.start()
    else:
        cap_tag = "GDI" if is_win32 else "X11"
        t_capture = threading.Thread(target=_capture_worker, daemon=True, name=f"DAV-Capture-{cap_tag}")
        t_encode = threading.Thread(target=_encode_send_worker_buffered, daemon=True, name=f"DAV-EncodeSend-{cap_tag}")
        t_capture.start()
        t_encode.start()

    last_stat_t = time.perf_counter()
    last_stat_frames = 0
    last_stat_bytes = 0

    while not stop_event.is_set():
        time.sleep(0.1)
        stat_now = time.perf_counter()
        if stat_now - last_stat_t >= 0.5:
            elapsed = stat_now - last_stat_t
            d_frames = total_frames_sent - last_stat_frames
            d_bytes = total_bytes_sent - last_stat_bytes
            cur_fps = d_frames / elapsed if elapsed > 0 else 0.0
            cur_mbps = (d_bytes * 8.0) / (elapsed * 1_000_000.0) if elapsed > 0 else 0.0
            backend_label = "WGC" if use_wgc else ("GDI" if is_win32 else "X11")
            codec_label = f"{active_codec_tag}[{backend_label}]"

            try:
                stats_queue.put_nowait((
                    total_frames_sent,
                    cur_fps,
                    cur_mbps,
                    total_packets_sent,
                    codec_label,
                    latest_payload_kb,
                ))
            except Exception:
                pass

            try:
                _tel_msg = json.dumps({
                    "role": "tx",
                    "fps": round(cur_fps, 2),
                    "mbps": round(cur_mbps, 2),
                    "lat": round(latest_lat_ms, 2),
                    "frames": total_frames_sent,
                    "packets": total_packets_sent,
                }).encode("utf-8")
                _tel_sock.sendto(_tel_msg, ("127.0.0.1", 19901))
            except Exception:
                pass

            last_stat_t = stat_now
            last_stat_frames = total_frames_sent
            last_stat_bytes = total_bytes_sent

    t_ctrl.join(timeout=0.3)
    t_audio.join(timeout=0.5)
    if use_wgc and wgc_ctrl is not None:
        try:
            wgc_ctrl.stop()
            wgc_ctrl.wait()
        except Exception:
            pass
        t_encode.join(timeout=1.0)
    else:
        if t_capture:
            t_capture.join(timeout=0.5)
        t_encode.join(timeout=1.0)
        if is_win32 and gdi32 and user32:
            for h_b in hbms:
                gdi32.DeleteObject(h_b)
            for hdc_m in hdc_mems:
                gdi32.DeleteDC(hdc_m)
            if hdc_screen:
                user32.ReleaseDC(0, hdc_screen)

    transport.close()

    try:
        _tel_sock.close()
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            ctypes.windll.winmm.timeEndPeriod(1)
        except Exception:
            pass


_sender_subprocess = run_sender_subprocess
