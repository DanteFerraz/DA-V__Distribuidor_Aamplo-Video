# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Blind Encrypted WebSocket (WSS Binario Full-Duplex) + Fallback HTTP-Stream Relay — DA-V v5.4
Autor: Dante Ferraz (MonoTech)

Transporte TCP/TLS cifrado ponta a ponta (ChaCha20-Poly1305) para redes institucionais que
bloqueiam UDP externo (porta 8768) ou comunicacao cross-family IPv4-only <-> IPv6-only:
1. Modo primario: WebSocket binario RFC 6455 (`wss://.../p2p/ws_relay`, stdlib pura,
   `TCP_NODELAY=1`, 0% overhead Base64, uplink assincrono continuo sem espera de 200 OK por lote);
2. Autenticacao por cabecalhos HTTP (`X-DAV-Pin`, `X-DAV-Role`, `X-DAV-Relay-Token`,
   `X-DAV-Proto-Version`), sem expor PIN ou tokens na query string da URL;
3. Validacao SNI explicita (`server_hostname=<fqdn_canonico>`) mesmo sobre conexoes NAT64 IPv6;
4. Fila TX limitada a 96 pacotes com politica drop-oldest contra bufferbloat;
5. Fallback automatico para SSE + POST keep-alive caso proxy intermediario bloqueie `Upgrade: websocket`.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import http.client
import logging
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, Deque, List, Optional, Tuple

from src.dav.modules.transport_p2p.blind_relay import normalize_pin, pack_ws_slot_frame
from src.dav.modules.transport_p2p.dualstack import (
    format_url_host,
    is_ipv6_address,
    synthesize_nat64_ipv6,
)

logger = logging.getLogger("DAV.Transport.HttpRelay")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RELAY_TX_QUEUE_MAX = 96


def _ws_xor_mask(payload: bytes, mask_key: bytes) -> bytes:
    """Aplica mascara RFC 6455 de 4 bytes em velocidade C via XOR de inteiros de precisao arbitraria."""
    n = len(payload)
    if n == 0:
        return b""
    m_full = (mask_key * ((n // 4) + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(m_full, "big")).to_bytes(n, "big")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """Le exatamente `n` bytes do socket TCP/TLS ou levanta EOFError/OSError."""
    if n <= 0:
        return b""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Conexao TCP/TLS encerrada")
        buf.extend(chunk)
    return bytes(buf)


def _build_ws_client_frame(opcode: int, payload: bytes) -> bytes:
    """Empacota frame WebSocket cliente->servidor RFC 6455 (FIN=1, MASK=1 obrigatorio)."""
    n = len(payload)
    mask_key = os.urandom(4)
    b0 = 0x80 | (opcode & 0x0F)
    if n < 126:
        hdr = bytes([b0, 0x80 | n])
    elif n < 65536:
        hdr = struct.pack("!BBH", b0, 0x80 | 126, n)
    else:
        hdr = struct.pack("!BBQ", b0, 0x80 | 127, n)
    return hdr + mask_key + _ws_xor_mask(payload, mask_key)


class _SniHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection com `server_hostname` explicito para validar certificado TLS sobre NAT64 IPv6."""

    def __init__(
        self,
        host: str,
        port: Optional[int] = None,
        *,
        sni_hostname: Optional[str] = None,
        timeout: float = 4.0,
        context: Optional[ssl.SSLContext] = None,
    ):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._sni_hostname = sni_hostname or host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        try:
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_hostname)


class _SniHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler para urllib preservando SNI canonico quando a URL usa literal IPv6 NAT64."""

    def __init__(self, sni_hostname: str, context: Optional[ssl.SSLContext] = None):
        super().__init__(context=context or ssl.create_default_context())
        self._sni_hostname = sni_hostname

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _SniHTTPSConnection(
                host,
                sni_hostname=self._sni_hostname,
                context=self._context,
                timeout=kw.get("timeout", 15.0),
            ),
            req,
        )


class HttpTunnelRelayClient:
    """
    Cliente bidirecional de Blind Relay cifrado ponta a ponta sobre WebSocket Binario (`wss://`)
    com fallback automatico para SSE + POST keep-alive (`https://` / `http://`).
    """

    def __init__(
        self,
        base_url: str,
        pin: str,
        role: str,
        on_packet_rx: Callable[[bytes], None],
        on_connected: Optional[Callable[[], None]] = None,
        relay_token: str = "",
        prefer_websocket: bool = True,
        proto_version: str = "5.4.0",
        ssl_context: Optional[ssl.SSLContext] = None,
        canonical_host: str = "",
        slot_id: int = 0,
        multiplex_slots: bool = False,
    ):
        self.base_url = base_url.rstrip("/")
        self.clean_pin = normalize_pin(pin)
        self.role = "S" if str(role).upper().startswith("S") else "R"
        self.relay_token = str(relay_token or "").strip()
        self.prefer_websocket = bool(prefer_websocket)
        self.proto_version = str(proto_version or "5.4.0").strip()
        self._ssl_context = ssl_context
        self._canonical_host = str(canonical_host or "").strip()
        self.slot_id = max(0, int(slot_id or 0))
        self.multiplex_slots = bool(multiplex_slots)
        self._on_packet_rx = on_packet_rx
        self._on_connected = on_connected

        self._running = False
        self._connected = False
        self._transport_mode = "disconnected"  # "ws" | "sse" | "disconnected"
        self._ws_fallback_to_sse = False
        self._ws_fail_streak = 0

        self._tx_queue: Deque[bytes] = collections.deque(maxlen=RELAY_TX_QUEUE_MAX)
        self._tx_cond = threading.Condition()
        self._ws_sock: Optional[socket.socket] = None
        self._ws_write_lock = threading.Lock()
        self._rx_thread: Optional[threading.Thread] = None
        self._tx_thread: Optional[threading.Thread] = None
        self._active_base_url = self.base_url
        self._host_header: Optional[str] = self._canonical_host or None
        self.tx_drops: int = 0

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def transport_mode(self) -> str:
        return self._transport_mode

    def _get_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is not None:
            return self._ssl_context
        ctx = ssl.create_default_context()
        if hasattr(ssl, "TLSVersion"):
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._rx_thread = threading.Thread(
            target=self._rx_loop, daemon=True, name=f"DAV-Relay-RX-{self.role}"
        )
        self._tx_thread = threading.Thread(
            target=self._tx_loop, daemon=True, name=f"DAV-Relay-TX-{self.role}"
        )
        self._rx_thread.start()
        self._tx_thread.start()

    def stop(self) -> None:
        self._running = False
        self._connected = False
        self._transport_mode = "disconnected"
        self._close_ws_socket()
        with self._tx_cond:
            self._tx_cond.notify_all()
        if self._tx_thread and self._tx_thread.is_alive():
            self._tx_thread.join(timeout=0.45)
        if self._rx_thread and self._rx_thread.is_alive():
            self._rx_thread.join(timeout=0.45)

    def _close_ws_socket(self) -> None:
        sock = self._ws_sock
        self._ws_sock = None
        if sock is not None:
            try:
                with self._ws_write_lock:
                    try:
                        sock.sendall(_build_ws_client_frame(0x8, b""))
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def send_datagram(self, pkt: bytes, target_slot_id: int = 0) -> bool:
        if not self._running or not pkt or len(pkt) > 65500:
            return False
        wire = pack_ws_slot_frame(target_slot_id, pkt) if (self.role == "S" and target_slot_id > 0) else pkt
        with self._tx_cond:
            if len(self._tx_queue) >= RELAY_TX_QUEUE_MAX:
                self._tx_queue.popleft()
                self.tx_drops += 1
            self._tx_queue.append(wire)
            self._tx_cond.notify()
        return True

    def _resolve_urls(self) -> List[Tuple[str, Optional[str]]]:
        urls: List[Tuple[str, Optional[str]]] = [(self._active_base_url, self._host_header)]
        if self.base_url != self._active_base_url:
            urls.append((self.base_url, self._canonical_host or None))
        parsed = urllib.parse.urlparse(self.base_url)
        host = (parsed.hostname or "").strip()
        if host and not is_ipv6_address(host) and host not in ("127.0.0.1", "localhost"):
            nat64 = synthesize_nat64_ipv6(host)
            if nat64:
                scheme = parsed.scheme or "https"
                port_part = f":{parsed.port}" if parsed.port else ""
                n64_url = f"{scheme}://{format_url_host(nat64)}{port_part}"
                sni_host = self._canonical_host or host
                if not any(u == n64_url for u, _ in urls):
                    urls.append((n64_url, sni_host))
        return urls

    def _open_ws_connection(self, b_url: str, host_hdr: Optional[str]) -> Tuple[Optional[socket.socket], bool]:
        """
        Abre conexao WebSocket binaria RFC 6455 (`/p2p/ws_relay`) autenticada via cabecalhos HTTP.
        Retorna `(sock, hard_ws_rejected)` onde `hard_ws_rejected=True` indica que um proxy HTTP
        rejeitou `Upgrade: websocket` e devemos alternar para SSE+POST.
        """
        parsed = urllib.parse.urlparse(b_url)
        connect_host = parsed.hostname or "127.0.0.1"
        is_tls = parsed.scheme.lower() in ("https", "wss")
        port = parsed.port or (443 if is_tls else 80)
        sni_host = host_hdr or self._canonical_host or connect_host
        host_header_val = (
            f"{format_url_host(sni_host)}:{port}"
            if (is_tls and port != 443) or (not is_tls and port != 80)
            else format_url_host(sni_host)
        )

        raw_sock: Optional[socket.socket] = None
        sock: Optional[socket.socket] = None
        try:
            raw_sock = socket.create_connection((connect_host, port), timeout=5.0)
            try:
                raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
            if is_tls:
                ctx = self._get_ssl_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=sni_host)
            else:
                sock = raw_sock
            sock.settimeout(6.0)

            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")

            req_lines = [
                "GET /p2p/ws_relay HTTP/1.1",
                f"Host: {host_header_val}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
                f"X-DAV-Pin: {self.clean_pin}",
                f"X-DAV-Role: {self.role}",
                f"X-DAV-Proto-Version: {self.proto_version}",
            ]
            if self.relay_token:
                req_lines.append(f"X-DAV-Relay-Token: {self.relay_token}")
            if self.slot_id > 0:
                req_lines.append(f"X-DAV-Relay-Slot: {self.slot_id}")
            if self.multiplex_slots and self.role == "S":
                req_lines.append("X-DAV-Relay-Multiplex: 1")
            req_bytes = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii")
            sock.sendall(req_bytes)

            resp_buf = bytearray()
            while b"\r\n\r\n" not in resp_buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise EOFError("Handshake WS encerrado prematuramente")
                resp_buf.extend(chunk)
                if len(resp_buf) > 16384:
                    raise ValueError("Cabecalho HTTP WS excedeu limite")

            header_block, leftover = bytes(resp_buf).split(b"\r\n\r\n", 1)
            lines = header_block.decode("iso-8859-1", errors="replace").split("\r\n")
            status_line = lines[0] if lines else ""
            parts = status_line.split()
            status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

            resp_headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    hk, hv = ln.split(":", 1)
                    resp_headers[hk.strip().lower()] = hv.strip()

            if status_code != 101:
                try:
                    sock.close()
                except Exception:
                    pass
                # 400/405/426/501/502 indicam proxy/servidor sem suporte a Upgrade WebSocket
                hard_rejected = status_code in (400, 405, 501, 502)
                return None, hard_rejected

            if resp_headers.get("sec-websocket-accept", "") != expected_accept:
                try:
                    sock.close()
                except Exception:
                    pass
                return None, False

            # Se vieram bytes extras apos \r\n\r\n, anexa num wrapper leve de leitura
            sock.settimeout(12.0)
            if leftover:
                sock._dav_leftover = bytearray(leftover)  # type: ignore[attr-defined]
            return sock, False
        except Exception as exc:
            logger.debug(f"[WsRelay] Falha handshake ({b_url}): {exc}")
            for s in (sock, raw_sock):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
            return None, False

    @staticmethod
    def _ws_read_exact(sock: socket.socket, n: int) -> bytes:
        leftover: Optional[bytearray] = getattr(sock, "_dav_leftover", None)
        if leftover:
            if len(leftover) >= n:
                out = bytes(leftover[:n])
                del leftover[:n]
                return out
            head = bytes(leftover)
            leftover.clear()
            return head + _recv_exact(sock, n - len(head))
        return _recv_exact(sock, n)

    def _run_ws_session(self, sock: socket.socket) -> None:
        self._ws_sock = sock
        self._transport_mode = "ws"
        was_conn = self._connected
        self._connected = True
        with self._tx_cond:
            self._tx_cond.notify_all()
        if not was_conn and self._on_connected is not None:
            try:
                self._on_connected()
            except Exception:
                pass

        last_ping = time.monotonic()
        try:
            while self._running and self._ws_sock is sock:
                try:
                    h2 = self._ws_read_exact(sock, 2)
                except socket.timeout:
                    now = time.monotonic()
                    if (now - last_ping) >= 10.0:
                        last_ping = now
                        with self._ws_write_lock:
                            sock.sendall(_build_ws_client_frame(0x9, b""))
                    continue

                opcode = h2[0] & 0x0F
                masked = bool(h2[1] & 0x80)
                plen = h2[1] & 0x7F
                if plen == 126:
                    plen = struct.unpack("!H", self._ws_read_exact(sock, 2))[0]
                elif plen == 127:
                    plen = struct.unpack("!Q", self._ws_read_exact(sock, 8))[0]
                if plen > 131072:
                    break
                mask_key = self._ws_read_exact(sock, 4) if masked else b""
                payload = self._ws_read_exact(sock, plen) if plen else b""
                if masked and mask_key and payload:
                    payload = _ws_xor_mask(payload, mask_key)

                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping -> Pong
                    with self._ws_write_lock:
                        sock.sendall(_build_ws_client_frame(0xA, payload[:125]))
                    continue
                if opcode == 0xA:  # Pong
                    continue
                if opcode in (0x1, 0x2) and payload:
                    self._on_packet_rx(payload)
        except Exception as exc:
            logger.debug(f"[WsRelay-RX] Encerrado ({exc})")
        finally:
            if self._ws_sock is sock:
                self._ws_sock = None
            try:
                sock.close()
            except Exception:
                pass

    def _run_sse_once(self, b_url: str, host_hdr: Optional[str]) -> bool:
        """Fallback automatico SSE downlink autenticando via cabecalhos HTTP (sem PIN/token na URL)."""
        path = "/p2p/relay_stream"
        headers = {
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-DAV-Pin": self.clean_pin,
            "X-DAV-Role": self.role,
            "X-DAV-Proto-Version": self.proto_version,
        }
        if self.relay_token:
            headers["X-DAV-Relay-Token"] = self.relay_token
        if self.slot_id > 0:
            headers["X-DAV-Relay-Slot"] = str(self.slot_id)
        if self.multiplex_slots and self.role == "S":
            headers["X-DAV-Relay-Multiplex"] = "1"
        if host_hdr:
            headers["Host"] = host_hdr

        parsed = urllib.parse.urlparse(b_url)
        is_https = parsed.scheme.lower() == "https"
        req = urllib.request.Request(f"{b_url}{path}", headers=headers)
        try:
            if is_https:
                sni_host = host_hdr or self._canonical_host or (parsed.hostname or "")
                opener = urllib.request.build_opener(
                    _SniHTTPSHandler(sni_hostname=sni_host, context=self._get_ssl_context())
                )
                resp_ctx = opener.open(req, timeout=15.0)
            else:
                resp_ctx = urllib.request.urlopen(req, timeout=15.0)

            with resp_ctx as resp:
                self._active_base_url = b_url
                self._host_header = host_hdr
                self._transport_mode = "sse"
                was_conn = self._connected
                self._connected = True
                if not was_conn and self._on_connected is not None:
                    try:
                        self._on_connected()
                    except Exception:
                        pass
                for raw_line in resp:
                    if not self._running:
                        return True
                    line = raw_line.strip()
                    if line.startswith(b"data:"):
                        b64_part = line[5:].strip()
                        if not b64_part:
                            continue
                        try:
                            pkt = base64.b64decode(b64_part)
                            if pkt:
                                self._on_packet_rx(pkt)
                        except Exception:
                            continue
            return True
        except Exception as exc:
            logger.debug(f"[HttpRelay-SSE-RX] Reconectando stream ({exc})")
            return False

    def _rx_loop(self) -> None:
        while self._running:
            opened = False
            use_ws = self.prefer_websocket and not self._ws_fallback_to_sse
            for b_url, host_hdr in self._resolve_urls():
                if not self._running:
                    return
                if use_ws:
                    ws_sock, hard_rejected = self._open_ws_connection(b_url, host_hdr)
                    if ws_sock is not None:
                        self._active_base_url = b_url
                        self._host_header = host_hdr
                        self._ws_fail_streak = 0
                        opened = True
                        self._run_ws_session(ws_sock)
                        break
                    if hard_rejected:
                        logger.info("[Relay] Proxy rejeitou WebSocket Upgrade; alternando para fallback SSE+POST.")
                        self._ws_fallback_to_sse = True
                        use_ws = False
                        if self._run_sse_once(b_url, host_hdr):
                            opened = True
                            break
                else:
                    if self._run_sse_once(b_url, host_hdr):
                        opened = True
                        break

            if use_ws and not opened:
                self._ws_fail_streak += 1
                if self._ws_fail_streak >= 2:
                    self._ws_fallback_to_sse = True

            self._connected = False
            self._transport_mode = "disconnected"
            if self._running:
                time.sleep(0.35)

    def _open_tx_conn(self) -> Optional[http.client.HTTPConnection]:
        parsed = urllib.parse.urlparse(self._active_base_url)
        host = parsed.hostname or "127.0.0.1"
        is_https = parsed.scheme.lower() == "https"
        port = parsed.port or (443 if is_https else 80)
        sni_host = self._host_header or self._canonical_host or host
        try:
            if is_https:
                conn: http.client.HTTPConnection = _SniHTTPSConnection(
                    host,
                    port,
                    sni_hostname=sni_host,
                    timeout=4.0,
                    context=self._get_ssl_context(),
                )
            else:
                conn = http.client.HTTPConnection(host, port, timeout=4.0)
            conn.connect()
            if conn.sock is not None:
                try:
                    conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            return conn
        except Exception:
            return None

    def _tx_loop(self) -> None:
        push_path = "/p2p/relay_push"
        conn: Optional[http.client.HTTPConnection] = None

        while self._running:
            batch: List[bytes] = []
            batch_bytes = 0
            with self._tx_cond:
                if not self._tx_queue:
                    self._tx_cond.wait(timeout=0.05)
                ws_active = self._ws_sock is not None
                limit_pkts = 16 if ws_active else 32
                while self._tx_queue and batch_bytes < 48000 and len(batch) < limit_pkts:
                    item = self._tx_queue.popleft()
                    batch.append(item)
                    batch_bytes += len(item) + 2

            if not batch:
                continue

            # Caminho primario: WebSocket Binario Full-Duplex (zero Base64, zero round-trip HTTP 200)
            ws_sock = self._ws_sock
            if ws_sock is not None:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                try:
                    wire_frames = b"".join(_build_ws_client_frame(0x2, p) for p in batch)
                    with self._ws_write_lock:
                        ws_sock.sendall(wire_frames)
                    continue
                except Exception as exc:
                    logger.debug(f"[WsRelay-TX] Falha envio WS ({exc})")
                    if self._ws_sock is ws_sock:
                        self._close_ws_socket()
                    continue

            # Fallback SSE+POST: envia lote binario [!H len][pkt] com credenciais nos headers
            if not self._ws_fallback_to_sse and self.prefer_websocket:
                # Aguarda reconexao WS antes de cair para HTTP POST
                continue

            wire = b"".join(struct.pack("!H", len(p)) + p for p in batch)
            headers = {
                "Content-Type": "application/octet-stream",
                "Connection": "keep-alive",
                "X-DAV-Pin": self.clean_pin,
                "X-DAV-Role": self.role,
                "X-DAV-Proto-Version": self.proto_version,
            }
            if self.relay_token:
                headers["X-DAV-Relay-Token"] = self.relay_token
            if self.slot_id > 0:
                headers["X-DAV-Relay-Slot"] = str(self.slot_id)
            if self.multiplex_slots and self.role == "S":
                headers["X-DAV-Relay-Multiplex"] = "1"
            if self._host_header:
                headers["Host"] = self._host_header

            for attempt in range(2):
                if conn is None:
                    conn = self._open_tx_conn()
                if conn is None:
                    break
                try:
                    conn.request("POST", push_path, body=wire, headers=headers)
                    resp = conn.getresponse()
                    resp.read()
                    if resp.status == 200:
                        break
                    conn.close()
                    conn = None
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                    if attempt == 0:
                        continue
            else:
                time.sleep(0.05)

        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
