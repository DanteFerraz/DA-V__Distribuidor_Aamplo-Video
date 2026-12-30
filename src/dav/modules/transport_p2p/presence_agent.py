# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Agente de Presenca Passiva de Baixo Consumo (Zero GPU / Zero-Gap Socket Handoff) — DA-V v5.4
Autor: Dante Ferraz (MonoTech)

Substitui o antigo standby que mantinha o subprocesso `DAV-Sender-Engine` aberto em repouso:
1. Mantem apenas um socket UDP Dual-Stack aberto em espera `select(0.25s)` (~4 wakeups/s,
   zero `PyAV`, zero `numpy`, zero captura/encode em repouso) e registro Ed25519 no Rendezvous TLS.
2. Responde sondas autenticadas `DAV_SALT_REQ1` (HMAC do `host_id` + rate-limit 5 req/min/IP)
   sem nunca ecoar `host_id` na rede e descartando sondas abertas `DAV_SALT_REQ0`.
3. Protege o spawn sob demanda contra DoS/spoofing UDP via `StatelessCookieManager`
   (`DAV_P2P_CK01`) + rate-limit de spawn (`1 / 5 s`).
4. Realiza handoff `Zero-Gap` do socket UDP (pausa a leitura local sem fechar o descritor,
   transfere o socket vivo via `multiprocessing.reduction` ao `DAV-Sender-Engine` e reassume
   a porta assim que o ultimo peer desconectar, preservando o mapeamento NAT/STUN).
"""

from __future__ import annotations

import logging
import select
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from src.dav.modules.remote_desktop.unattended_store import UnattendedSecretBundle
from src.dav.modules.transport_p2p.blind_relay import normalize_pin
from src.dav.modules.transport_p2p.crypto_pake import (
    MAGIC_PAKE_SYN,
    StatelessCookieManager,
)
from src.dav.modules.transport_p2p.data_plane import (
    MAGIC_SALT_REQ1,
    SaltProbeRateLimiter,
    build_salt_probe_response_v1,
    verify_salt_probe_request_v1,
)
from src.dav.modules.transport_p2p.dualstack import (
    create_dualstack_udp_socket,
    format_endpoint_display,
    normalize_recv_addr,
    sendto_dualstack,
)
from src.dav.modules.transport_p2p.signaling_client import (
    DAV_SIGNALING_PROTO_VERSION,
    DEFAULT_HTTP_PORT,
    DEFAULT_RENDEZVOUS_HOST,
    DEFAULT_STUN_PORT,
    P2PChannelClient,
    discover_socket_endpoint,
    send_stun_keepalive,
)

logger = logging.getLogger("DAV.Transport.PresenceAgent")


class UnattendedPresenceAgent:
    """Agente leve de presenca passiva para acesso nao supervisionado sob demanda."""

    def __init__(
        self,
        secret_bundle: UnattendedSecretBundle,
        bind_port: int = 9000,
        node_name: str = "Host-DA-V",
        on_wake_requested: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_peer_bye: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_log: Optional[Callable[[str, str], None]] = None,
        on_registered: Optional[Callable[[Dict[str, Any]], None]] = None,
        rendezvous_host: Optional[str] = None,
        http_port: Optional[int] = None,
        stun_port: Optional[int] = None,
        spawn_cooldown_sec: float = 5.0,
        enable_rendezvous: bool = True,
    ):
        self._bundle = secret_bundle
        self._bind_port = int(bind_port or 9000)
        self._node_name = str(node_name or "Host-DA-V")[:64]
        self._on_wake_requested = on_wake_requested
        self._on_peer_bye = on_peer_bye
        self._on_log = on_log
        self._on_registered = on_registered
        self._rendezvous_host = rendezvous_host if rendezvous_host is not None else DEFAULT_RENDEZVOUS_HOST
        self._http_port = int(http_port if http_port is not None else DEFAULT_HTTP_PORT)
        self._stun_port = int(stun_port if stun_port is not None else DEFAULT_STUN_PORT)
        self._spawn_cooldown_sec = max(0.2, float(spawn_cooldown_sec))
        self._enable_rendezvous = bool(enable_rendezvous)

        self._lock = threading.Lock()
        self._running = False
        self._handed_off = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._bound_port: int = self._bind_port
        self._thread: Optional[threading.Thread] = None
        self._p2p: Optional[P2PChannelClient] = None
        self._endpoint_info: Optional[Dict[str, object]] = None
        self._public_ip: str = ""
        self._registered: bool = False
        self._reg_epoch: int = 0
        self._last_spawn_mono: float = 0.0

        self._cookies = StatelessCookieManager()
        self._salt_rl = SaltProbeRateLimiter(max_per_window=5, window_sec=60.0)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_handed_off(self) -> bool:
        return self._handed_off.is_set()

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def host_id(self) -> str:
        return self._bundle.host_id

    @property
    def bundle(self) -> UnattendedSecretBundle:
        return self._bundle

    @property
    def sock(self) -> Optional[socket.socket]:
        return self._sock

    @property
    def endpoint_info(self) -> Optional[Dict[str, object]]:
        return self._endpoint_info

    @property
    def public_ip(self) -> str:
        return self._public_ip

    @property
    def is_registered(self) -> bool:
        return self._registered

    @property
    def p2p_client(self) -> Optional[P2PChannelClient]:
        return self._p2p

    def _emit_log(self, level: str, msg: str) -> None:
        if self._on_log is not None:
            try:
                self._on_log(level, msg)
            except Exception:
                pass

    def start(self, register_async: bool = True) -> bool:
        with self._lock:
            if self._running:
                return True
            try:
                sock = create_dualstack_udp_socket(bind_port=self._bind_port, rcvbuf_mb=8, sndbuf_mb=32)
                sock.setblocking(False)
            except Exception as exc:
                self._emit_log("ERROR", f"[Presenca Passiva] Falha ao vincular porta UDP {self._bind_port}: {exc}")
                return False

            self._sock = sock
            self._bound_port = int(sock.getsockname()[1])
            self._running = True
            self._handed_off.clear()
            self._reg_epoch += 1
            cur_epoch = self._reg_epoch

            self._thread = threading.Thread(
                target=self._udp_passive_loop,
                daemon=True,
                name=f"DAV-Presence-{normalize_pin(self._bundle.host_id)}",
            )
            self._thread.start()

        if self._enable_rendezvous:
            if register_async:
                threading.Thread(
                    target=self._register_on_rendezvous,
                    args=(cur_epoch,),
                    daemon=True,
                    name=f"DAV-PresenceReg-{cur_epoch}",
                ).start()
            else:
                self._register_on_rendezvous(cur_epoch)
        return True

    def _register_on_rendezvous(self, epoch: int) -> bool:
        if not self._running or epoch != self._reg_epoch:
            return False
        sock = self._sock
        bundle = self._bundle
        if sock is None:
            return False

        # Descoberta STUN inicial executada apenas quando a porta nao foi transferida
        ep_info: Optional[Dict[str, object]] = None
        if not self._handed_off.is_set():
            try:
                ep_info = discover_socket_endpoint(
                    sock,
                    rendezvous_host=self._rendezvous_host,
                    stun_port=self._stun_port,
                )
                sock.setblocking(False)
            except Exception:
                ep_info = {"local_port": self._bound_port, "public_port": self._bound_port, "nat_type": "unknown"}
                try:
                    sock.setblocking(False)
                except Exception:
                    pass
        else:
            ep_info = self._endpoint_info or {"local_port": self._bound_port, "public_port": self._bound_port}

        if not self._running or epoch != self._reg_epoch:
            return False

        self._endpoint_info = ep_info
        p2p = P2PChannelClient(
            rendezvous_host=self._rendezvous_host,
            http_port=self._http_port,
            stun_port=self._stun_port,
        )
        old_p2p = self._p2p
        if old_p2p is not None:
            # Se o host_id mudou, desregistra o antigo; se for o mesmo, a renovacao Ed25519 substitui atomicamente
            old_pin = getattr(old_p2p, "_registered_pin", None)
            if old_pin and old_pin != normalize_pin(bundle.host_id):
                old_p2p.stop(sync_timeout=1.0)
            else:
                old_p2p.is_running = False
        self._p2p = p2p

        clean_host_id = normalize_pin(bundle.host_id)
        reg = p2p.register_as_sender(
            pin=clean_host_id,
            local_port=self._bound_port,
            node_name=self._node_name,
            on_paired_callback=self._handle_rendezvous_paired,
            endpoint_info=ep_info,
            mode="unattended",
            owner_proof=bundle.owner_proof,
            auth_salt=bundle.auth_salt_hex,
            auto_keepalive=True,
            host_pubkey_hex=bundle.host_pubkey_hex,
            sign_challenge_fn=bundle.sign_challenge if bundle.ed25519_priv_bytes else None,
            client_version=DAV_SIGNALING_PROTO_VERSION,
            on_peer_bye_callback=self._handle_rendezvous_peer_bye,
        )

        if not self._running or epoch != self._reg_epoch:
            p2p.stop(sync_timeout=0.8)
            return False

        if reg and reg.get("status") == "registered":
            self._registered = True
            self._public_ip = str(reg.get("your_public_ip") or (ep_info or {}).get("public_ip") or "")
            pub_ep_str = format_endpoint_display(
                self._public_ip,
                int((ep_info or {}).get("public_port") or self._bound_port),
            )
            nat_str = str((ep_info or {}).get("nat_type") or "auto")
            self._emit_log(
                "SUCCESS",
                f"[Presenca Passiva] Host {bundle.host_id} disponivel para descoberta sob demanda "
                f"(TLS | Endpoint: {pub_ep_str} | NAT: {nat_str} | 0% GPU).",
            )
            if self._on_registered is not None:
                try:
                    self._on_registered({
                        "host_id": bundle.host_id,
                        "endpoint_info": ep_info,
                        "public_ip": self._public_ip,
                        "reg": reg,
                    })
                except Exception:
                    pass
            return True

        self._registered = False
        err_msg = (reg or {}).get("error") if isinstance(reg, dict) else "Rendezvous indisponivel"
        self._emit_log("WARN", f"[Presenca Passiva] Falha no registro Rendezvous: {err_msg}")
        return False

    def _handle_rendezvous_paired(self, peer_dict: dict) -> None:
        if not self._running:
            return
        already_active = self._handed_off.is_set()
        if not already_active:
            self._handed_off.set()
            self._last_spawn_mono = time.monotonic()
        if self._on_wake_requested is not None:
            try:
                self._on_wake_requested({
                    "already_active": already_active,
                    "trigger": "rendezvous",
                    "sock": self._sock,
                    "peer_info": dict(peer_dict),
                    "relay_info": dict(peer_dict.get("_relay") or {}),
                    "endpoint_info": dict(self._endpoint_info or {}),
                    "my_public_ip": self._public_ip,
                    "bundle": self._bundle,
                })
            except Exception as exc:
                logger.warning(f"[PresenceAgent] Erro no callback on_wake_requested: {exc}")
                if not already_active:
                    self._handed_off.clear()

    def _handle_rendezvous_peer_bye(self, bye_evt: dict) -> None:
        if not self._running:
            return
        if self._on_peer_bye is not None:
            try:
                self._on_peer_bye(dict(bye_evt or {}))
            except Exception:
                pass

    def _udp_passive_loop(self) -> None:
        last_stun_ka = time.monotonic()
        while self._running:
            sock = self._sock
            if sock is None:
                break
            # Enquanto o DAV-Sender-Engine possui o socket duplicado, nao lemos pacotes para nao roubar datagramas
            if self._handed_off.is_set():
                time.sleep(0.12)
                continue

            try:
                rlist, _, _ = select.select([sock], [], [], 0.25)
            except (OSError, ValueError):
                if not self._running:
                    break
                time.sleep(0.1)
                continue

            if rlist and not self._handed_off.is_set():
                for _ in range(32):
                    if not self._running or self._handed_off.is_set():
                        break
                    try:
                        raw_pkt, raw_addr = sock.recvfrom(2048)
                    except (BlockingIOError, OSError):
                        break
                    if not raw_pkt:
                        continue
                    addr = normalize_recv_addr(raw_addr)
                    self._handle_udp_packet(sock, raw_pkt, addr)

            now = time.monotonic()
            if not self._handed_off.is_set() and (now - last_stun_ka) >= 25.0:
                last_stun_ka = now
                if self._rendezvous_host not in ("127.0.0.1", "localhost", "::1"):
                    send_stun_keepalive(sock)

    def _handle_udp_packet(self, sock: socket.socket, raw_pkt: bytes, addr: Tuple[str, int]) -> None:
        bundle = self._bundle

        # 1. Sonda direta autenticada DAV_SALT_REQ1 (nunca ecoa host_id, rate-limit 5/min/IP)
        if raw_pkt.startswith(MAGIC_SALT_REQ1):
            nonce = verify_salt_probe_request_v1(raw_pkt, bundle.host_id)
            if nonce is not None and self._salt_rl.allow(addr[0]):
                rsp = build_salt_probe_response_v1("unattended", bundle.auth_salt_hex, nonce)
                sendto_dualstack(sock, rsp, addr[0], int(addr[1]))
            return

        # 2. Handshake PAKE SYN2 protegido por cookie stateless anti-DoS antes do spawn
        if raw_pkt.startswith(MAGIC_PAKE_SYN):
            if len(raw_pkt) == 65:
                client_nonce = raw_pkt[17:33]
                ck_pkt = self._cookies.build_cookie_challenge(addr[0], int(addr[1]), client_nonce)
                sendto_dualstack(sock, ck_pkt, addr[0], int(addr[1]))
                return
            if len(raw_pkt) == 81:
                client_nonce = raw_pkt[17:33]
                cookie = raw_pkt[65:81]
                if not self._cookies.verify_cookie(addr[0], int(addr[1]), client_nonce, cookie):
                    return
                now = time.monotonic()
                if (now - self._last_spawn_mono) < self._spawn_cooldown_sec:
                    return
                self._last_spawn_mono = now
                self._handed_off.set()
                if self._on_wake_requested is not None:
                    try:
                        self._on_wake_requested({
                            "already_active": False,
                            "trigger": "udp_direct",
                            "sock": sock,
                            "initial_packet": raw_pkt,
                            "initial_addr": addr,
                            "endpoint_info": dict(self._endpoint_info or {}),
                            "my_public_ip": self._public_ip,
                            "bundle": bundle,
                        })
                    except Exception as exc:
                        logger.warning(f"[PresenceAgent] Falha ao acordar sender direto: {exc}")
                        self._handed_off.clear()
                return

    def resume_socket_ownership(self) -> None:
        """Retoma a leitura passiva na mesma porta UDP apos o encerramento do DAV-Sender-Engine."""
        if not self._running:
            return
        sock = self._sock
        if sock is not None:
            try:
                sock.setblocking(False)
            except Exception:
                pass
        self._handed_off.clear()
        self._emit_log(
            "INFO",
            f"[Presenca Passiva] Porta UDP {self._bound_port} reassumida em modo passivo (0% GPU).",
        )

    def reload(self, new_bundle: UnattendedSecretBundle, sync: bool = True) -> bool:
        """
        Recarrega credenciais (ex.: troca de senha ou permissoes) e atualiza o Rendezvous
        usando a identidade Ed25519 persistente do host (sem 409 Conflict).
        """
        with self._lock:
            self._bundle = new_bundle
            self._reg_epoch += 1
            cur_epoch = self._reg_epoch
            running = self._running

        if not running:
            return self.start(register_async=not sync)

        if not self._enable_rendezvous:
            return True

        if sync:
            return self._register_on_rendezvous(cur_epoch)
        threading.Thread(
            target=self._register_on_rendezvous,
            args=(cur_epoch,),
            daemon=True,
            name=f"DAV-PresenceReload-{cur_epoch}",
        ).start()
        return True

    def stop(self, sync_timeout: float = 1.2) -> None:
        with self._lock:
            self._running = False
            self._registered = False
            self._reg_epoch += 1
            self._handed_off.clear()
            p2p = self._p2p
            self._p2p = None
            sock = self._sock
            self._sock = None
            th = self._thread
            self._thread = None

        if p2p is not None:
            try:
                p2p.stop(sync_timeout=sync_timeout)
            except Exception:
                pass
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if th is not None and th.is_alive():
            th.join(timeout=0.5)
