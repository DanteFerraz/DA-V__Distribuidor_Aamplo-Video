# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Motor de Recepcao Modular (ReceiverWorker) — DA-V v4.6
Autor: Dante Ferraz (MonoTech)

Usa o DataPlaneReceiver unificado: Handshake PAKE (CPace-X25519), AEAD ChaCha20-Poly1305,
FEC GF(2^8), retorno de feedback SQP e suporte a multiplexacao de audio PT_AUDIO.
"""

from __future__ import annotations

import collections
import ctypes
import logging
import select
import socket
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
import numpy as np

from src.dav.modules.codec.base import BaseDecoder
from src.dav.modules.remote_desktop.protocol import (
    EvType,
    InputEventPacket,
    WsMsgType,
    unpack_input_echo,
)
from src.dav.modules.remote_desktop.security_gate import (
    KEYBOARD_EV_TYPES,
    MOUSE_EV_TYPES,
    SecurityGate,
    WorkspacePermissions,
)
from src.dav.modules.remote_desktop.workspace_agent import WorkspaceAgent
from src.dav.modules.telemetry.stage_probe import probe_send
from src.dav.modules.transport_p2p.blind_relay import (
    MAGIC_RLY2,
    MAGIC_RLY3,
    RelayPacketFramer,
    normalize_pin,
    unwrap_relay_packet,
)
from src.dav.modules.transport_p2p.candidates import is_lan_address
from src.dav.modules.transport_p2p.crypto_pake import MAGIC_PAKE_ACK
from src.dav.modules.transport_p2p.data_plane import DataPlaneReceiver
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
from src.dav.modules.universal_input.gamepad_capturer import BaseGamepadBackend, UniversalGamepadCapturer
from src.dav.modules.universal_input.keyboard_translator import detect_local_keyboard_profile
from src.dav.modules.universal_input.models import (
    GamepadStateDTO,
    RumbleAckDTO,
    RumbleRequestDTO,
)

logger = logging.getLogger("DAV.StreamEngine.Receiver")


class ReceiverWorker:
    """Controlador de streaming ativo no lado receptor sobre DataPlaneReceiver."""

    def __init__(
        self,
        sock: socket.socket,
        decoder: Optional[BaseDecoder],
        pin: str,
        candidates: Optional[List[Tuple[str, int, str]]] = None,
        relay_addr: Optional[Tuple[str, int]] = None,
        relay_http_base_url: Optional[str] = None,
        relay_token: str = "",
        on_frame: Optional[Callable[[np.ndarray], None]] = None,
        on_encoded_frame: Optional[Callable[[bytes, int, int, int, bool], None]] = None,
        on_audio: Optional[Callable[[int, int, bytes], None]] = None,
        on_route_locked: Optional[Callable[[str, int, str], None]] = None,
        on_stats: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_permissions_changed: Optional[Callable[[Dict[str, bool]], None]] = None,
        on_clipboard_rx: Optional[Callable[[str], None]] = None,
        on_file_status: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_shell_output: Optional[Callable[[str], None]] = None,
        on_input_echo: Optional[Callable[[float, float], None]] = None,
        on_rumble_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_host_cursor_state: Optional[Callable[[bool], None]] = None,
        gamepad_backend: Optional[BaseGamepadBackend] = None,
        enable_gamepad_capture: bool = True,
        routing_pin: str = "",
        relay_proto: int = 3,
        relay_canonical_host: str = "",
        relay_slot_id: int = 0,
        on_peer_bye_http: Optional[Callable[[], None]] = None,
        on_auth_rejected: Optional[Callable[[str], None]] = None,
    ):
        self.sock = sock
        self.decoder = decoder
        self.pin = pin
        # Separacao estrita D1-A: `routing_pin` vai ao Rendezvous/Relay; `pin` fica local no PAKE
        self.routing_pin = normalize_pin(routing_pin or pin)
        self.clean_pin = self.routing_pin
        self.candidates = list(candidates or [])
        self.relay_addr = (canonicalize_ip(relay_addr[0]), int(relay_addr[1])) if relay_addr else None
        self._relay_resolved_ips = resolve_host_all_ips(self.relay_addr[0]) if self.relay_addr else frozenset()
        self.relay_token: str = str(relay_token or "").strip()
        self.relay_proto: int = 3 if int(relay_proto or 3) >= 3 else 2
        self.relay_slot_id: int = max(0, int(relay_slot_id or 0))
        self._relay_canonical_host: str = str(relay_canonical_host or "").strip()
        self._relay_framer = RelayPacketFramer(
            self.routing_pin,
            b"R",
            relay_token=self.relay_token,
            proto_level=self.relay_proto,
            slot_id=self.relay_slot_id,
        )
        self._on_peer_bye_http = on_peer_bye_http
        self.on_auth_rejected = on_auth_rejected
        self._route_locked_emitted = False
        self.relay_http_base_url: Optional[str] = relay_http_base_url or (
            f"https://{format_url_host(self._relay_canonical_host)}"
            if self._relay_canonical_host
            else (f"http://{format_url_host(self.relay_addr[0])}" if self.relay_addr else None)
        )
        self._http_relay: Optional[HttpTunnelRelayClient] = None
        self._http_rx_queue: Deque[bytes] = collections.deque(maxlen=512)
        self._use_http_relay = False
        self._awaiting_clean_idr = False
        self.on_frame = on_frame
        self.on_encoded_frame = on_encoded_frame
        self.on_audio = on_audio
        self.on_route_locked = on_route_locked
        self.on_stats = on_stats
        self.on_permissions_changed = on_permissions_changed
        self.on_clipboard_rx = on_clipboard_rx
        self.on_file_status = on_file_status
        self.on_shell_output = on_shell_output
        self.on_input_echo = on_input_echo
        self.on_rumble_event = on_rumble_event
        self.on_host_cursor_state = on_host_cursor_state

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
        self._punch_locked = False
        self._sender_addr: Optional[Tuple[str, int]] = (
            (canonicalize_ip(self.candidates[0][0]), int(self.candidates[0][1])) if self.candidates else None
        )
        self._use_relay = False
        self._last_pli_time = 0.0

        self.dp = DataPlaneReceiver(pin=pin)
        self.peer_permissions = WorkspacePermissions()
        self.latest_input_rtt_ms: float = 0.0
        self.latest_input_to_photon_ms: float = 0.0
        self._last_input_sent_mono: float = 0.0
        self._last_buttons_mask: int = 0
        self._redundant_queue: Deque[Tuple[float, bytes]] = collections.deque(maxlen=32)

        self._ws_gate = SecurityGate(
            WorkspacePermissions(
                allow_input=True,
                allow_gamepad=True,
                allow_clipboard=True,
                allow_files=True,
                allow_shell=True,
            )
        )
        self.workspace_agent = WorkspaceAgent(
            gate=self._ws_gate,
            on_clipboard_rx=self.on_clipboard_rx,
            on_file_status=self.on_file_status,
            on_shell_output=self.on_shell_output,
            send_wire_fn=self.send_workspace_raw,
        )
        self._kb_profile_sent = False
        self.gamepad_capturer: Optional[UniversalGamepadCapturer] = (
            UniversalGamepadCapturer(
                on_state_changed=self._on_local_gamepad_state,
                backend=gamepad_backend,
            )
            if enable_gamepad_capture
            else None
        )

    def start(self) -> None:
        self._running = True
        if self.gamepad_capturer is not None:
            self.gamepad_capturer.start()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="DAV-Receiver-Loop")
        self._thread.start()

    def stop(self) -> None:
        if self.gamepad_capturer is not None:
            try:
                self.gamepad_capturer.set_enabled(False)
            except Exception:
                pass
        if self._running and self.dp.pake.confirmed and self.peer_permissions.allow_input:
            try:
                rel_pkt = InputEventPacket(ev_type=EvType.RELEASE_ALL)
                dgram = self.dp.build_input_datagram(rel_pkt.pack())
                if dgram:
                    self._send_to_sender(dgram)
            except Exception:
                pass
        if self._running and self.dp.pake.confirmed:
            try:
                bye_frame = self.workspace_agent.channel.send_unreliable(WsMsgType.PEER_BYE, b"bye")
                bye_dgram = self.dp.build_workspace_datagram(bye_frame)
                if bye_dgram:
                    for _ in range(3):
                        self._send_to_sender(bye_dgram)
                        time.sleep(0.005)
            except Exception:
                pass
        if self._on_peer_bye_http is not None:
            try:
                self._on_peer_bye_http()
            except Exception:
                pass
        self._running = False
        self._stop_http_relay()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.6)
        if self.gamepad_capturer is not None:
            try:
                self.gamepad_capturer.close()
            except Exception:
                pass
        try:
            self.workspace_agent.close()
        except Exception:
            pass
        if self.decoder is not None:
            try:
                self.decoder.close()
            except Exception:
                pass
        try:
            self.sock.close()
        except Exception:
            pass

    def set_gamepad_enabled(self, enabled: bool) -> bool:
        if self.gamepad_capturer is None:
            return False
        self.gamepad_capturer.set_enabled(bool(enabled))
        return self.gamepad_capturer.enabled

    @property
    def is_gamepad_enabled(self) -> bool:
        return bool(self.gamepad_capturer is not None and self.gamepad_capturer.enabled)

    def _on_local_gamepad_state(self, state: GamepadStateDTO) -> None:
        if not self._running or not self.dp.pake.confirmed or not self.peer_permissions.allow_gamepad:
            return
        b_byte, m_byte, xv, yv, kw, ts = state.to_packet_fields()
        pkt = InputEventPacket(
            ev_type=EvType.GAMEPAD_STATE,
            buttons_mask=b_byte,
            modifiers_mask=m_byte,
            x_val=xv,
            y_val=yv,
            key_or_wheel=kw,
            client_ts_us=ts,
        )
        self.send_remote_input(pkt)

    def _maybe_send_client_kb_profile(self) -> None:
        if self._kb_profile_sent or not self.dp.pake.confirmed:
            return
        self._kb_profile_sent = True
        try:
            prof = detect_local_keyboard_profile().to_dict()
            frame = self.workspace_agent.channel.send_json(WsMsgType.CLIENT_INPUT_PROFILE, prof)
            self.send_workspace_raw(frame)
        except Exception:
            pass

    def send_remote_input(self, pkt: InputEventPacket) -> bool:
        """Empacota e envia evento PT_INPUT em < 0.1 ms no mesmo socket UDP (validacao singular KBM)."""
        if not self._running or not self.dp.pake.confirmed:
            return False
        ev = pkt.ev_type
        if ev == EvType.GAMEPAD_STATE:
            if not self.peer_permissions.allow_gamepad:
                return False
        elif ev in (EvType.RELEASE_ALL, EvType.RELEASE_KEYBOARD, EvType.RELEASE_MOUSE):
            pass
        elif ev in KEYBOARD_EV_TYPES:
            if not self.peer_permissions.allow_keyboard:
                return False
        elif ev in MOUSE_EV_TYPES:
            if not self.peer_permissions.allow_mouse:
                return False
        elif ev == EvType.HEARTBEAT:
            if not (self.peer_permissions.allow_keyboard or self.peer_permissions.allow_mouse):
                return False
        elif not self.peer_permissions.allow_input:
            return False
        if pkt.client_ts_us <= 0:
            pkt.client_ts_us = int(time.perf_counter_ns() // 1000)
        raw_24b = pkt.pack()
        dgram = self.dp.build_input_datagram(raw_24b)
        if dgram is None:
            return False
        self._send_to_sender(dgram)
        self._last_input_sent_mono = time.monotonic()
        if pkt.ev_type != EvType.GAMEPAD_STATE:
            self._last_buttons_mask = int(pkt.buttons_mask)
        if pkt.is_critical_transition:
            self._redundant_queue.append((self._last_input_sent_mono + 0.002, raw_24b))
        return True

    def send_workspace_raw(self, ws_frame: bytes) -> bool:
        if not self._running or not self.dp.pake.confirmed or not ws_frame:
            return False
        dgram = self.dp.build_workspace_datagram(ws_frame)
        if dgram is None:
            return False
        self._send_to_sender(dgram)
        return True

    def send_clipboard_text(self, text: str) -> bool:
        if not self.peer_permissions.allow_clipboard or not self.dp.pake.confirmed:
            return False
        return bool(self.workspace_agent.build_clipboard_frames(text))

    def send_file(self, file_path: str) -> Optional[str]:
        if not self.peer_permissions.allow_files or not self.dp.pake.confirmed:
            return None
        tid, _ = self.workspace_agent.build_file_transfer_frames(file_path)
        return tid

    def send_shell_input(self, command_text: str) -> bool:
        if not self.peer_permissions.allow_shell or not self.dp.pake.confirmed:
            return False
        return self.workspace_agent.send_shell_input(command_text) is not None

    def _is_udp_relay_addr(self, addr: Optional[Tuple[str, int]]) -> bool:
        """Identifica datagramas oriundos do Blind Relay UDP comparando FQDN e todos os IPs A/AAAA resolvidos."""
        if not self.relay_addr or not addr:
            return False
        if int(addr[1]) != int(self.relay_addr[1]):
            return False
        ip_c = canonicalize_ip(addr[0])
        return ip_c == self.relay_addr[0] or ip_c in self._relay_resolved_ips

    def pair_peer(self, candidates: List[Tuple[str, int, str]], relay_info: Optional[Dict[str, Any]] = None) -> None:
        self.candidates = list(candidates)
        if relay_info and relay_info.get("host") and relay_info.get("port"):
            r_host = canonicalize_ip(str(relay_info["host"]))
            self.relay_addr = (r_host, int(relay_info["port"]))
            self._relay_resolved_ips = resolve_host_all_ips(r_host)
            if relay_info.get("token"):
                self.relay_token = str(relay_info["token"]).strip()
            if relay_info.get("proto"):
                self.relay_proto = 3 if int(relay_info["proto"]) >= 3 else 2
            if relay_info.get("slot_id"):
                self.relay_slot_id = max(0, int(relay_info["slot_id"]))
            if relay_info.get("canonical_host"):
                self._relay_canonical_host = str(relay_info["canonical_host"]).strip()
            self._relay_framer.update(
                routing_pin=self.routing_pin,
                relay_token=self.relay_token,
                proto_level=self.relay_proto,
                slot_id=self.relay_slot_id,
            )
            if relay_info.get("http_base_url"):
                self.relay_http_base_url = str(relay_info["http_base_url"])
            elif not self.relay_http_base_url:
                self.relay_http_base_url = f"http://{format_url_host(r_host)}"
        self._send_punch_burst()

    def _start_http_relay_if_needed(self) -> None:
        if self._http_relay is not None or not self.relay_http_base_url or not self.routing_pin:
            return

        def _on_http_pkt(raw_pkt: bytes) -> None:
            self._http_rx_queue.append(raw_pkt)

        def _on_http_conn() -> None:
            if not self.dp.pake.confirmed:
                self._use_http_relay = True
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
            role="R",
            on_packet_rx=_on_http_pkt,
            on_connected=_on_http_conn,
            relay_token=self.relay_token,
            prefer_websocket=True,
            proto_version="5.4.0",
            canonical_host=self._relay_canonical_host,
            slot_id=self.relay_slot_id,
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

    def _send_to_sender(self, payload: bytes) -> None:
        if self._use_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(payload)
        elif self._use_relay and self.relay_addr:
            sendto_dualstack(
                self.sock,
                self._relay_framer.wrap(payload),
                self.relay_addr[0],
                self.relay_addr[1],
            )
        elif self._sender_addr:
            sendto_dualstack(self.sock, payload, self._sender_addr[0], self._sender_addr[1])

    def _send_punch_burst(self) -> None:
        syn = self.dp.build_pake_syn()
        for ip, port, _ in self.candidates:
            sendto_dualstack(self.sock, syn, ip, port)

        if self.relay_addr and not self._punch_locked:
            hello = self._relay_framer.wrap(syn)
            sendto_dualstack(self.sock, hello, self.relay_addr[0], self.relay_addr[1])

        if self._use_http_relay and self._http_relay is not None:
            self._http_relay.send_datagram(syn)

    def _send_lan_upgrade_probe(self) -> None:
        """Envia sonda PAKE apenas aos candidatos LAN/Overlay/IPv6 para promover rota em quente."""
        syn = self.dp.build_pake_syn()
        for ip, port, mode in self.candidates:
            if is_lan_address(ip) or is_overlay_address(ip) or mode == "ipv6":
                sendto_dualstack(self.sock, syn, ip, port)

    def request_pli(self, force: bool = False) -> None:
        """Solicita keyframe IDR limpo exclusivamente via AEAD (`DAV_PLI1` + `WsMsgType.PLI_REQ`)."""
        now = time.perf_counter()
        min_gap = 0.06 if force else 0.14
        if now - self._last_pli_time < min_gap:
            return
        self._last_pli_time = now
        if force:
            self._awaiting_clean_idr = True
        if self.dp.pake.confirmed:
            try:
                pli_aead = self.dp.build_pli_datagram()
                if pli_aead is not None:
                    self._send_to_sender(pli_aead)
            except Exception:
                pass
            try:
                ws_pli = self.workspace_agent.channel.send_unreliable(WsMsgType.PLI_REQ, b"IDR")
                self.send_workspace_raw(ws_pli)
            except Exception:
                pass

    def _request_pli(self) -> None:
        self.request_pli(force=False)

    def _run_loop(self) -> None:
        winmm_active = False
        if sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                winmm_active = True
            except Exception:
                pass
            try:
                k32 = ctypes.windll.kernel32
                k32.SetThreadPriority(k32.GetCurrentThread(), 2)  # THREAD_PRIORITY_HIGHEST
            except Exception:
                pass
        try:
            self.sock.setblocking(False)
        except Exception:
            pass
        try:
            self._run_loop_body()
        finally:
            if winmm_active:
                try:
                    ctypes.windll.winmm.timeEndPeriod(1)
                except Exception:
                    pass

    def _run_loop_body(self) -> None:
        interval_frames = 0
        cumulative_frames = 0
        total_packets = 0
        interval_bytes = 0
        last_stat_time = time.perf_counter()
        last_punch_burst = time.perf_counter()
        last_lan_upgrade_probe = 0.0
        last_sqp_ack_sent = 0.0
        awaiting_clean_idr = False
        awaiting_idr_since = 0.0
        start_mono = time.monotonic()
        last_relay_bind = 0.0
        last_ws_housekeeping = 0.0
        last_input_hb = 0.0
        last_aead_hb = 0.0
        first_bad_ack_mono = 0.0
        bad_ack_count = 0

        while self._running:
            mono_now = time.monotonic()
            # Fallback para Hosts sem DAV_P2P_REJ1 ou quando Receptor detecta MAC invalido primeiro no ACK2
            if not self.dp.pake.confirmed and first_bad_ack_mono > 0.0 and (mono_now - first_bad_ack_mono) >= 1.2:
                self._running = False
                self._stop_http_relay()
                if self.on_auth_rejected:
                    try:
                        self.on_auth_rejected("auth_failed")
                    except Exception:
                        pass
                break
            # Envia copias redundantes de transicoes criticas (cliques/teclas) apos 2 ms
            while self._redundant_queue and mono_now >= self._redundant_queue[0][0]:
                _, raw_24b = self._redundant_queue.popleft()
                dup_dgram = self.dp.build_input_datagram(raw_24b)
                if dup_dgram:
                    self._send_to_sender(dup_dgram)

            if self.dp.pake.confirmed and (mono_now - last_aead_hb >= 1.5):
                last_aead_hb = mono_now
                hb_pkt = self.dp.build_heartbeat_datagram()
                if hb_pkt is not None:
                    self._send_to_sender(hb_pkt)

            if self.dp.pake.confirmed and (mono_now - last_ws_housekeeping >= 0.025):
                last_ws_housekeeping = mono_now
                for rf in self.workspace_agent.channel.poll_retransmits(now_mono=mono_now):
                    self.send_workspace_raw(rf)
                if (
                    self.peer_permissions.allow_input
                    and self._last_input_sent_mono > 0.0
                    and (mono_now - self._last_input_sent_mono) <= 3.0
                    and (mono_now - last_input_hb) >= 0.15
                ):
                    last_input_hb = mono_now
                    hb = InputEventPacket(
                        ev_type=EvType.HEARTBEAT,
                        buttons_mask=self._last_buttons_mask,
                        client_ts_us=int(time.perf_counter_ns() // 1000),
                    )
                    hb_dgram = self.dp.build_input_datagram(hb.pack())
                    if hb_dgram:
                        self._send_to_sender(hb_dgram)
            if (not self._punch_locked or not self.dp.pake.confirmed) and (
                time.perf_counter() - last_punch_burst >= 0.06
            ):
                self._send_punch_burst()
                last_punch_burst = time.perf_counter()
            elif (
                self.dp.pake.confirmed
                and (mono_now - start_mono <= 6.0)
                and (mono_now - last_lan_upgrade_probe >= 0.20)
                and (self._use_relay or (self._sender_addr and not is_lan_address(self._sender_addr[0])))
            ):
                self._send_lan_upgrade_probe()
                last_lan_upgrade_probe = mono_now

            if (
                not self.dp.pake.confirmed
                and self.relay_addr
                and (mono_now - start_mono >= 0.85)
                and (mono_now - last_relay_bind >= 0.30)
            ):
                sendto_dualstack(
                    self.sock,
                    self._relay_framer.wrap(b"BIND"),
                    self.relay_addr[0],
                    self.relay_addr[1],
                )
                last_relay_bind = mono_now

            if (
                not self.dp.pake.confirmed
                and not self._use_relay
                and not self._use_http_relay
                and self.relay_http_base_url
                and (mono_now - start_mono >= 1.70)
            ):
                self._start_http_relay_if_needed()

            batch_pkts: List[Tuple[bytes, Tuple[str, int], bool]] = []
            if self._http_rx_queue:
                while self._http_rx_queue and len(batch_pkts) < 32:
                    batch_pkts.append((self._http_rx_queue.popleft(), self.relay_addr or ("http-relay", 443), True))
            else:
                try:
                    rlist, _, _ = select.select([self.sock], [], [], 0.004)
                except (OSError, ValueError):
                    if not self._running:
                        break
                    time.sleep(0.001)
                    continue
                if rlist:
                    for _ in range(32):
                        try:
                            pkt_in, raw_addr = self.sock.recvfrom(65536)
                        except (BlockingIOError, socket.timeout, OSError):
                            break
                        if pkt_in:
                            batch_pkts.append((pkt_in, normalize_recv_addr(raw_addr), False))

            if not batch_pkts:
                continue

            for raw_pkt, addr, from_http_relay in batch_pkts:
                if not self._running:
                    break
                was_udp_relay = False
                total_packets += 1
                interval_bytes += len(raw_pkt)

                if raw_pkt.startswith(MAGIC_RLY3) or raw_pkt.startswith(MAGIC_RLY2) or raw_pkt.startswith(MAGIC_RLY):
                    unwrapped = unwrap_relay_packet(raw_pkt)
                    if unwrapped:
                        r_pin, _, payload = unwrapped
                        if r_pin in (self.routing_pin, self.routing_pin[:8]):
                            was_udp_relay = True
                            if payload in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY"):
                                if not self._punch_locked and self.relay_addr:
                                    self._use_relay = True
                                    self._punch_locked = True
                                    self._send_to_sender(self.dp.build_pake_syn())
                                continue
                            raw_pkt = payload

                if raw_pkt in (b"DAV_RLY_ACK", b"DAV_RLY_PEER_READY"):
                    if not self._punch_locked and self.relay_addr:
                        self._use_relay = True
                        self._punch_locked = True
                        self._send_to_sender(self.dp.build_pake_syn())
                    continue

                ev = self.dp.process_packet(raw_pkt)
                kind = ev["kind"]

                if kind == "pake_rejected":
                    reason = str(ev.get("reject_reason") or "auth_failed")
                    self._running = False
                    self._stop_http_relay()
                    if self.on_auth_rejected:
                        try:
                            self.on_auth_rejected(reason)
                        except Exception:
                            pass
                    break

                if kind == "pake_auth_mismatch":
                    if not self.dp.pake.confirmed:
                        bad_ack_count += 1
                        if first_bad_ack_mono == 0.0:
                            first_bad_ack_mono = mono_now
                        if bad_ack_count >= 2:
                            self._running = False
                            self._stop_http_relay()
                            if self.on_auth_rejected:
                                try:
                                    self.on_auth_rejected("auth_failed")
                                except Exception:
                                    pass
                            break
                    continue

                if kind == "pake_cookie":
                    if ev["reply_pake"] is not None:
                        if from_http_relay and self._http_relay is not None:
                            self._http_relay.send_datagram(ev["reply_pake"])
                        elif (was_udp_relay or self._use_relay) and self.relay_addr:
                            sendto_dualstack(
                                self.sock,
                                self._relay_framer.wrap(ev["reply_pake"]),
                                self.relay_addr[0],
                                self.relay_addr[1],
                            )
                        else:
                            sendto_dualstack(self.sock, ev["reply_pake"], addr[0], addr[1])
                    continue

                if kind == "heartbeat":
                    continue

                if kind == "rekey":
                    if ev["rekey_reply"] is not None:
                        self._send_to_sender(ev["rekey_reply"])
                    continue

                if kind == "pake":
                    from_udp_relay = bool((not from_http_relay) and (was_udp_relay or self._is_udp_relay_addr(addr)))
                    from_any_relay = from_http_relay or from_udp_relay
                    route_switched = False
                    if not self._punch_locked or ((self._use_relay or self._use_http_relay) and not from_any_relay) or (
                        not from_any_relay
                        and self._sender_addr
                        and not is_lan_address(self._sender_addr[0])
                        and is_lan_address(addr[0])
                    ):
                        if from_http_relay:
                            self._use_http_relay = True
                            self._use_relay = False
                        elif from_udp_relay:
                            self._use_relay = True
                            self._stop_http_relay()
                        else:
                            self._sender_addr = addr
                            self._use_relay = False
                            self._stop_http_relay()
                        self._punch_locked = True
                        route_switched = True

                    if ev["reply_pake"] is not None:
                        if from_http_relay and self._http_relay is not None:
                            self._http_relay.send_datagram(ev["reply_pake"])
                        elif (from_udp_relay or self._use_relay) and self.relay_addr:
                            sendto_dualstack(
                                self.sock,
                                self._relay_framer.wrap(ev["reply_pake"]),
                                self.relay_addr[0],
                                self.relay_addr[1],
                            )
                        else:
                            sendto_dualstack(self.sock, ev["reply_pake"], addr[0], addr[1])

                    if self.dp.pake.confirmed:
                        first_bad_ack_mono = 0.0
                        if (ev["newly_confirmed"] or route_switched or not self._route_locked_emitted) and self.on_route_locked:
                            self._route_locked_emitted = True
                            if self._use_http_relay:
                                mode_tag = (
                                    "Blind Relay WSS"
                                    if (self._http_relay is not None and self._http_relay.transport_mode == "ws")
                                    else "Blind Relay HTTP"
                                )
                                log_ep = self.relay_addr or addr
                            elif self._use_relay:
                                mode_tag = "Blind Relay UDP"
                                log_ep = self.relay_addr or addr
                            elif is_lan_address(addr[0]):
                                mode_tag = "LAN Direto"
                                log_ep = addr
                            elif is_ipv6_address(addr[0]):
                                mode_tag = "IPv6 P2P Direto"
                                log_ep = addr
                            else:
                                mode_tag = "WAN P2P Direto"
                                log_ep = addr
                            self.on_route_locked(log_ep[0], log_ep[1], mode_tag)
                        self._maybe_send_client_kb_profile()
                    continue

                if self.dp.pake.confirmed and not self._kb_profile_sent:
                    self._maybe_send_client_kb_profile()

                if ev["kind"] in ("video_frame", "audio_frame", "fragment", "workspace_msg") and not self._punch_locked:
                    if from_http_relay:
                        self._use_http_relay = True
                        self._use_relay = False
                    elif was_udp_relay or self._is_udp_relay_addr(addr):
                        self._use_relay = True
                    else:
                        self._sender_addr = addr
                        self._use_relay = False
                    self._punch_locked = True

                if ev["sqp_ack_pkt"] is not None and (mono_now - last_sqp_ack_sent >= 0.045):
                    self._send_to_sender(ev["sqp_ack_pkt"])
                    last_sqp_ack_sent = mono_now

                if ev["need_pli"]:
                    self._request_pli()

                if kind == "workspace_msg" and ev["workspace_payload"]:
                    delivered = self.workspace_agent.handle_incoming_wire(ev["workspace_payload"], is_host=False)
                    for msg in delivered:
                        if msg.msg_type == WsMsgType.PERM_UPDATE:
                            p_dict = msg.decode_json() or {}
                            self.peer_permissions = WorkspacePermissions.from_dict(p_dict)
                            if self.on_permissions_changed:
                                self.on_permissions_changed(self.peer_permissions.to_dict())
                        elif msg.msg_type == WsMsgType.HOST_CURSOR_STATE:
                            c_dict = msg.decode_json() or {}
                            if self.on_host_cursor_state is not None:
                                self.on_host_cursor_state(bool(c_dict.get("fps_cursor_locked", False)))
                        elif msg.msg_type == WsMsgType.GAMEPAD_RUMBLE:
                            req = RumbleRequestDTO.unpack(msg.payload)
                            if req is not None:
                                if self.gamepad_capturer is not None:
                                    ok, dev_name = self.gamepad_capturer.trigger_rumble(
                                        local_slot=req.local_slot,
                                        low_u16=req.low_freq_u16,
                                        high_u16=req.high_freq_u16,
                                        duration_ms=req.duration_ms,
                                    )
                                    b_name = self.gamepad_capturer.backend.backend_name
                                else:
                                    ok, dev_name, b_name = False, "Capturador de controles desativado", "none"
                                ack = RumbleAckDTO(
                                    local_slot=req.local_slot,
                                    ok=ok,
                                    request_id=req.request_id,
                                    sent_ts_us=req.sent_ts_us,
                                    device_name=dev_name,
                                    backend=b_name,
                                )
                                ack_frame = self.workspace_agent.channel.send_unreliable(
                                    WsMsgType.GAMEPAD_RUMBLE_ACK,
                                    ack.to_json_bytes(),
                                )
                                self.send_workspace_raw(ack_frame)
                                if self.on_rumble_event is not None:
                                    self.on_rumble_event({
                                        "local_slot": req.local_slot,
                                        "ok": ok,
                                        "device_name": dev_name,
                                        "backend": b_name,
                                        "is_test_pulse": req.is_test_pulse,
                                    })
                        elif msg.msg_type == WsMsgType.INPUT_ECHO:
                            echo_vals = unpack_input_echo(msg.payload)
                            if echo_vals is not None:
                                client_ts_us, _ = echo_vals
                                now_us = int(time.perf_counter_ns() // 1000)
                                rtt_ms = max(0.15, (now_us - client_ts_us) / 1000.0)
                                if rtt_ms < 2000.0:
                                    if self.latest_input_rtt_ms <= 0.0:
                                        self.latest_input_rtt_ms = rtt_ms
                                    else:
                                        self.latest_input_rtt_ms = 0.65 * self.latest_input_rtt_ms + 0.35 * rtt_ms
                                    vid_owd = max(1.2, self.dp.latest_latency_ms or 1.8)
                                    # Input-to-Photon = meia ida input + captura/encode/decode pipeline + volta video
                                    itp_ms = (self.latest_input_rtt_ms * 0.5) + vid_owd + 6.2
                                    self.latest_input_to_photon_ms = round(itp_ms, 2)
                                    t_now_p = time.perf_counter()
                                    probe_send(
                                        "input",
                                        t_now_p - (itp_ms / 1000.0),
                                        t_now_p,
                                        0,
                                        extra={"rtt_ms": round(self.latest_input_rtt_ms, 2)},
                                    )
                                    if self.on_input_echo:
                                        self.on_input_echo(
                                            round(self.latest_input_rtt_ms, 2),
                                            self.latest_input_to_photon_ms,
                                        )
                    continue

                if kind == "audio_frame" and ev["audio_payload"] and self.on_audio:
                    self.on_audio(ev["audio_frame_id"], ev["tx_ts_us"], ev["audio_payload"])

                elif kind == "video_frame" and ev["frame_bytes"]:
                    # Gate Zero-Ghosting: NUNCA libera P-frames orfaos apos ref_gap (fim do escape de 450 ms!)
                    if self._awaiting_clean_idr:
                        awaiting_clean_idr = True
                        self._awaiting_clean_idr = False

                    if ev["is_keyframe"]:
                        if awaiting_clean_idr and self.decoder is not None and hasattr(self.decoder, "flush"):
                            self.decoder.flush()
                        awaiting_clean_idr = False
                    elif ev.get("ref_gap"):
                        awaiting_clean_idr = True
                        awaiting_idr_since = mono_now
                        self._request_pli()
                    elif awaiting_clean_idr:
                        # Mantem o ultimo quadro integro congelado e reitera PLI autenticado ate chegar IDR limpo
                        self._request_pli()

                    if not awaiting_clean_idr:
                        if self.on_encoded_frame is not None:
                            interval_frames += 1
                            cumulative_frames += 1
                            self.on_encoded_frame(
                                ev["frame_bytes"],
                                1920,
                                1080,
                                ev["tx_ts_us"],
                                ev["is_keyframe"],
                            )
                        if self.decoder is not None:
                            decoded_frames = self.decoder.decode_all(ev["frame_bytes"])
                            if getattr(self.decoder, "last_decode_corrupted", False):
                                awaiting_clean_idr = True
                                awaiting_idr_since = mono_now
                                self._request_pli()
                            elif decoded_frames:
                                if self.on_encoded_frame is None:
                                    interval_frames += len(decoded_frames)
                                    cumulative_frames += len(decoded_frames)
                                if self.on_frame:
                                    for f in decoded_frames:
                                        self.on_frame(f)

            if not self._running:
                break

            now = time.perf_counter()
            if now - last_stat_time >= 0.5:
                dt = now - last_stat_time
                fps = interval_frames / dt if dt > 0 else 0.0
                mbps = (interval_bytes * 8.0) / (dt * 1_000_000.0) if dt > 0 else 0.0
                if self.on_stats:
                    self.on_stats({
                        "fps": round(fps, 1),
                        "bitrate_mbps": round(mbps, 2),
                        "latency_ms": round(self.dp.latest_latency_ms or 1.5, 2),
                        "frames_count": cumulative_frames,
                        "packets_count": total_packets,
                        "fec_recovered": self.dp.fec_recovered_frames,
                        "pake_confirmed": self.dp.pake.confirmed,
                        "input_rtt_ms": round(self.latest_input_rtt_ms, 2),
                        "input_to_photon_ms": round(self.latest_input_to_photon_ms, 2),
                    })
                last_stat_time = now
                interval_frames = 0
                interval_bytes = 0
