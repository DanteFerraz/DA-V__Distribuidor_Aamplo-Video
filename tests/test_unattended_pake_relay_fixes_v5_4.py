# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Testes de regressao das 5 correcoes do Acesso Nao Supervisionado, PAKE e Blind Relay (v5.4.0)
Autor: Dante Ferraz (MonoTech)

Valida:
1. Deteccao de Blind Relay UDP comparando FQDN vs. todos os IPs A/AAAA resolvidos + proveniencia DAV_RLY3
   (impede banimento do IP da VPS no PakeRateLimiter e loop de reconexoes WSS no ReceiverWorker).
2. Contagem de falhas PAKE deduplicada por `peer_nonce` (1 senha errada em rajada multi-rota conta 1x,
   sem lockout prematuro na tentativa seguinte; 5 nonces distintos aplicam lockout + throttle de eventos;
   eco do proprio papel e descartado sem lockout).
3. Notificacao compacta `DAV_P2P_REJ1` (29 B) vinculada a `client_nonce`, abortando ReceiverWorker com
   motivo explicito (`auth_failed` / `locked_out`) e ignorando rejeicoes forjadas ou pos-confirmacao.
4. Fluxo passivo `POST /p2p/presence` retornando `auth_salt` sem acordar o Host e com anti-downgrade 426.
5. Filtragem de IPs locais do proprio host em `build_peer_candidates` (evita auto-loopback VirtualBox)
   e emissao de `on_route_locked` apenas apos confirmacao criptografica PAKE.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from src.dav.modules.codec.encoder import VideoEncoder
from src.dav.modules.remote_desktop.unattended_store import (
    UnattendedConfigStore,
    derive_unattended_pake_key,
)
from src.dav.modules.stream_engine.receiver_worker import ReceiverWorker
from src.dav.modules.stream_engine.sender_worker import SenderWorker
from src.dav.modules.transport_p2p.blind_relay import RelayPacketFramer
from src.dav.modules.transport_p2p.crypto_pake import (
    MAGIC_PAKE_ACK,
    MAGIC_PAKE_REJECT,
    PAKE_REJECT_AUTH_FAILED,
    PAKE_REJECT_LOCKED_OUT,
    PakeSession,
    build_pake_reject,
    parse_pake_reject,
)
from src.dav.modules.transport_p2p.data_plane import DataPlaneReceiver, DataPlaneSender
from src.dav.modules.transport_p2p.dualstack import resolve_host_all_ips
from src.dav.modules.transport_p2p.signaling_client import (
    P2PChannelClient,
    _get_own_local_ips,
    build_peer_candidates,
)
from src.signaling.server.dav_rendezvous import DavRendezvousServer


class _DummyCap:
    width = 320
    height = 240
    fps = 30

    def start(self) -> None:
        pass

    def grab_into(self, _buf) -> bool:
        return False

    def close(self) -> None:
        pass


def _find_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_rendezvous_bg():
    http_p = _find_free_tcp_port()
    stun_p = _find_free_udp_port()
    srv = DavRendezvousServer("127.0.0.1", http_p, stun_p, enable_health_probes=False)
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run():
        asyncio.set_event_loop(loop)

        async def _boot():
            task = asyncio.create_task(srv.start())
            await asyncio.sleep(0.15)
            ready.set()
            try:
                await task
            except asyncio.CancelledError:
                pass

        try:
            loop.run_until_complete(_boot())
        except Exception:
            pass

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert ready.wait(timeout=3.0)
    return srv, http_p, stun_p, loop, th


def _stop_rendezvous_bg(loop, th):
    def _cancel_all():
        for t in asyncio.all_tasks(loop):
            t.cancel()

    try:
        loop.call_soon_threadsafe(_cancel_all)
    except Exception:
        pass
    th.join(timeout=2.0)


# =============================================================================
# 1. FQDN vs IP resolvido em from_udp_relay (zero banimento da VPS e zero WSS storm)
# =============================================================================

def test_fqdn_vs_resolved_ip_relay_detection_no_vps_ban_and_no_direct_confusion():
    ips = resolve_host_all_ips("localhost")
    assert "127.0.0.1" in ips or "::1" in ips

    s_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_sock.bind(("127.0.0.1", 0))
    s_sock.setblocking(False)
    s_port = s_sock.getsockname()[1]

    rly_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rly_sock.bind(("127.0.0.1", 0))
    rly_sock.settimeout(0.6)
    rly_port = rly_sock.getsockname()[1]

    enc = VideoEncoder(codec_type="raw", width=320, height=240, fps=30)
    sw = SenderWorker(
        sock=s_sock,
        capturer=_DummyCap(),
        encoder=enc,
        pin="secret-host-key",
        routing_pin="246634221",
        relay_addr=("localhost", rly_port),
        relay_token="tok-relay-v3",
        relay_proto=3,
        require_host_approval=False,
        auth_mode="unattended",
    )
    try:
        # 1. Sender reconhece 127.0.0.1:rly_port mesmo quando relay_addr armazena hostname "localhost"
        assert sw._is_udp_relay_addr(("127.0.0.1", rly_port)) is True

        # 2. Envia 6 tentativas distintas de ACK2 invalido embrulhadas em DAV_RLY3 vindas do Relay UDP
        framer_in = RelayPacketFramer("246634221", b"R", relay_token="tok-relay-v3", proto_level=3, slot_id=1)
        for idx in range(6):
            bad_rx = PakeSession("R", f"wrong-pwd-{idx}")
            rly_sock.sendto(framer_in.wrap(bad_rx.build_syn()), ("127.0.0.1", s_port))
            sw._poll_incoming_control()
            # Le resposta ACK2 embrulhada em DAV_RLY3 vinda do Host (se ainda nao bloqueado)
            try:
                resp_raw, _ = rly_sock.recvfrom(2048)
                assert resp_raw.startswith(b"DAV_RLY3")
            except socket.timeout:
                pass
            bad_rx._derive_from_peer("S", sw.dp.pake.local_nonce, sw.dp.pake.local_share)
            bad_ack = bad_rx.build_ack()
            assert bad_ack is not None
            rly_sock.sendto(framer_in.wrap(bad_ack), ("127.0.0.1", s_port))
            sw._poll_incoming_control()

        # O IP do servidor Relay UDP (127.0.0.1) JAMAIS pode entrar na blocklist do PakeRateLimiter!
        assert sw._rate_limiter.is_blocked("127.0.0.1") is False

        # 3. ReceiverWorker tambem reconhece FQDN "localhost" vs IP resolvido 127.0.0.1
        c_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c_sock.bind(("127.0.0.1", 0))
        rw = ReceiverWorker(
            sock=c_sock,
            decoder=None,
            pin="secret-host-key",
            routing_pin="246634221",
            relay_addr=("localhost", rly_port),
            relay_token="tok-relay-v3",
            relay_proto=3,
            enable_gamepad_capture=False,
        )
        try:
            assert rw._is_udp_relay_addr(("127.0.0.1", rly_port)) is True
            assert rw._is_udp_relay_addr(("127.0.0.1", rly_port + 1)) is False
        finally:
            c_sock.close()
    finally:
        sw.gamepad_hub.close()
        enc.close()
        s_sock.close()
        rly_sock.close()


# =============================================================================
# 2. Deduplicacao por peer_nonce: 1 senha errada multi-rota NAO trava tentativa seguinte
# =============================================================================

def test_single_wrong_password_burst_allows_immediate_correct_retry_and_ignores_self_role():
    dp_s = DataPlaneSender(pin="CorrectUnattendedKeyHex", send_raw_fn=lambda _: None)

    # Eco do proprio papel 'S' (ex.: auto-loopback VirtualBox) sempre ignorado
    evt_self, rep_self = dp_s.handle_incoming_packet(dp_s.build_pake_syn())
    assert evt_self == "ignored" and rep_self is None

    # Tentativa 1 (senha errada): envia rajada de 15 SYN2 + 15 ACK2 com o MESMO peer_nonce
    wrong_r = DataPlaneReceiver(pin="WrongPasswordKeyHex")
    syn_s = dp_s.build_pake_syn()
    res_w = wrong_r.process_packet(syn_s)
    wrong_ack = res_w["reply_pake"]
    assert wrong_ack is not None

    rej_pkts = []
    for _ in range(15):
        e_syn, rep_syn = dp_s.handle_incoming_packet(wrong_r.build_pake_syn())
        e_ack, rep_ack = dp_s.handle_incoming_packet(wrong_ack)
        assert e_ack == "pake_auth_failed"
        if rep_ack:
            rej_pkts.append(rep_ack)

    # 15 pacotes do mesmo nonce contabilizam apenas 1 tentativa falha (SEM lockout!)
    assert dp_s.pake.failed_attempts == 1
    assert dp_s.pake.is_locked_out is False
    assert len(rej_pkts) == 15
    parsed_rej = parse_pake_reject(rej_pkts[0])
    assert parsed_rej == (wrong_r.pake.local_nonce, PAKE_REJECT_AUTH_FAILED)

    # Tentativa 2 (senha CORRETA, novo nonce): autentica imediatamente no 1o RTT!
    good_r = DataPlaneReceiver(pin="CorrectUnattendedKeyHex")
    e1, ack_s = dp_s.handle_incoming_packet(good_r.build_pake_syn())
    assert e1 == "pake_ack" and ack_s is not None
    res_g = good_r.process_packet(ack_s)
    assert res_g["kind"] == "pake" and res_g["newly_confirmed"] is True and res_g["reply_pake"] is not None
    e2, _ = dp_s.handle_incoming_packet(res_g["reply_pake"])
    assert e2 == "pake_confirmed"
    assert dp_s.pake.confirmed is True and good_r.pake.confirmed is True
    assert dp_s.pake.failed_attempts == 0


def test_five_distinct_wrong_attempts_trigger_lockout_and_throttled_events():
    s_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_sock.bind(("127.0.0.1", 0))
    s_sock.setblocking(False)
    s_port = s_sock.getsockname()[1]

    c_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c_sock.bind(("127.0.0.1", 0))
    c_sock.settimeout(0.5)

    enc = VideoEncoder(codec_type="raw", width=320, height=240, fps=30)
    lockout_events: list[dict] = []
    route_events: list[tuple] = []
    sw = SenderWorker(
        sock=s_sock,
        capturer=_DummyCap(),
        encoder=enc,
        pin="real-secret-pin",
        on_route_locked=lambda ip, p, m: route_events.append((ip, p, m)),
        on_remote_event=lambda k, p: lockout_events.append(p) if k == "security_lockout" else None,
        require_host_approval=False,
        auth_mode="unattended",
    )
    try:
        # 5 tentativas DISTINTAS de senha errada (5 nonces diferentes)
        for i in range(5):
            bad_rx = PakeSession("R", f"wrong-{i}")
            c_sock.sendto(bad_rx.build_syn(), ("127.0.0.1", s_port))
            sw._poll_incoming_control()
            ack_from_s, _ = c_sock.recvfrom(256)
            assert ack_from_s.startswith(MAGIC_PAKE_ACK)
            bad_rx._derive_from_peer("S", ack_from_s[17:33], ack_from_s[33:65])
            bad_ack = bad_rx.build_ack()
            assert bad_ack is not None
            # Reenvia 4 copias do mesmo ACK2 (simula 4 interfaces)
            for _ in range(4):
                c_sock.sendto(bad_ack, ("127.0.0.1", s_port))
            sw._poll_incoming_control()
            # Drena DAV_P2P_REJ1
            c_sock.settimeout(0.05)
            got_rej = False
            while True:
                try:
                    d, _ = c_sock.recvfrom(256)
                    if d.startswith(MAGIC_PAKE_REJECT):
                        got_rej = True
                except socket.timeout:
                    break
            c_sock.settimeout(0.5)
            assert got_rej is True

        # NUNCA emitiu on_route_locked para tentativas nao autenticadas!
        assert route_events == []
        assert sw.dp.pake.is_locked_out is True
        assert sw._rate_limiter.is_blocked("127.0.0.1") is True

        # Spam adicional de 15 pacotes durante lockout NAO gera spam de SECURITY_LOCKOUT (throttle 30s)
        for _ in range(15):
            c_sock.sendto(PakeSession("R", "spam").build_syn(), ("127.0.0.1", s_port))
        sw._poll_incoming_control()
        assert len(lockout_events) == 1

        # Eco do proprio papel 'S' mesmo durante lockout continua sendo ignorado
        assert sw.dp.handle_incoming_packet(sw.dp.build_pake_syn()) == ("ignored", None)
    finally:
        sw.gamepad_hub.close()
        enc.close()
        s_sock.close()
        c_sock.close()


# =============================================================================
# 3. DAV_P2P_REJ1 notifica ReceiverWorker imediatamente e ignora nonces forjados
# =============================================================================

def test_pake_reject_notifies_receiver_and_ignores_spoofed_or_post_confirm():
    # A. Nivel DataPlaneReceiver: rejeicao forjada ignorada, valida aceita, pos-confirmacao ignorada
    dp_r = DataPlaneReceiver(pin="123456")
    spoof = build_pake_reject(os.urandom(16), PAKE_REJECT_AUTH_FAILED)
    assert dp_r.process_packet(spoof)["kind"] == "ignored"

    real_rej = build_pake_reject(dp_r.pake.local_nonce, PAKE_REJECT_LOCKED_OUT)
    res_rej = dp_r.process_packet(real_rej)
    assert res_rej["kind"] == "pake_rejected"
    assert res_rej["reject_reason"] == "locked_out"

    # Apos PAKE confirmado, DAV_P2P_REJ1 nao derruba sessao autenticada
    dp_s = DataPlaneSender(pin="123456", send_raw_fn=lambda _: None)
    _, ack_s = dp_s.handle_incoming_packet(dp_r.build_pake_syn())
    res_ok = dp_r.process_packet(ack_s)
    assert res_ok["newly_confirmed"] is True and dp_r.pake.confirmed is True
    assert dp_r.process_packet(real_rej)["kind"] == "ignored"

    # B. Integracao real ReceiverWorker <-> SenderWorker com senha errada -> aborta rapido com auth_failed
    s_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_sock.bind(("127.0.0.1", 0))
    s_port = s_sock.getsockname()[1]

    c_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c_sock.bind(("127.0.0.1", 0))

    enc = VideoEncoder(codec_type="raw", width=320, height=240, fps=30)
    rejected_reasons: list[str] = []
    rejected_evt = threading.Event()

    sw = SenderWorker(
        sock=s_sock,
        capturer=_DummyCap(),
        encoder=enc,
        pin="CorrectHostSecret",
        require_host_approval=False,
        auth_mode="unattended",
    )
    rw = ReceiverWorker(
        sock=c_sock,
        decoder=None,
        pin="WrongClientSecret",
        candidates=[("127.0.0.1", s_port, "lan")],
        on_auth_rejected=lambda r: (rejected_reasons.append(r), rejected_evt.set()),
        enable_gamepad_capture=False,
    )
    try:
        sw.start()
        rw.start()
        assert rejected_evt.wait(timeout=2.5), "ReceiverWorker deveria receber DAV_P2P_REJ1 rapidamente"
        assert rejected_reasons == ["auth_failed"]
        assert sw.dp.pake.is_locked_out is False
    finally:
        rw.stop()
        sw.stop()
        enc.close()


# =============================================================================
# 4. POST /p2p/presence retorna auth_salt sem acordar Host + anti-downgrade 426
# =============================================================================

def test_presence_returns_auth_salt_passively_and_rejects_legacy_v53(tmp_path: Path):
    srv, http_p, stun_p, loop, th = _start_rendezvous_bg()
    try:
        store = UnattendedConfigStore(base_dir=tmp_path)
        store.configure_password("SenhaPassiva#2026", enable=True, background_tray=True)
        bundle = store.load_unattended_secret()
        assert bundle is not None

        paired_events: list[dict] = []
        tx = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        reg = tx.register_as_sender(
            pin=bundle.host_id,
            local_port=19310,
            node_name="Host-Passivo",
            on_paired_callback=paired_events.append,
            mode="unattended",
            owner_proof=bundle.owner_proof,
            auth_salt=bundle.auth_salt_hex,
            host_pubkey_hex=bundle.host_pubkey_hex,
            sign_challenge_fn=bundle.sign_challenge,
        )
        assert reg and reg["status"] == "registered"

        # Cliente v5.4 consulta /p2p/presence -> obtem auth_salt SEM acordar o host e SEM vazar IPs/tokens
        probe = P2PChannelClient("127.0.0.1", http_port=http_p, stun_port=stun_p)
        pres = probe.check_host_availability(bundle.host_id)
        assert pres.get("available") is True
        assert pres.get("mode") == "unattended"
        assert pres.get("auth_salt") == bundle.auth_salt_hex
        assert "public_ip" not in pres and "relay_token" not in pres
        time.sleep(0.15)
        assert len(paired_events) == 0

        # Chave derivada a partir do auth_salt de /p2p/presence coincide bit-a-bit com o cofre do Host
        derived = derive_unattended_pake_key(
            "SenhaPassiva#2026",
            bundle.host_id,
            bytes.fromhex(str(pres["auth_salt"])),
        ).hex()
        assert derived == bundle.pake_secret_hex

        # Cliente legado v5.3 consultando host unattended em /p2p/presence -> HTTP 426
        req = urllib.request.Request(
            f"http://127.0.0.1:{http_p}/p2p/presence",
            data=json.dumps({"pin": bundle.host_id, "client_version": "5.3.0"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-DAV-Proto-Version": "5.3.0"},
        )
        got_426 = False
        try:
            urllib.request.urlopen(req, timeout=2.0)
        except urllib.error.HTTPError as err:
            got_426 = err.code == 426
        assert got_426 is True

        tx.stop(sync_timeout=1.0)
    finally:
        _stop_rendezvous_bg(loop, th)


# =============================================================================
# 5. build_peer_candidates filtra IPs locais do proprio host (evita auto-loopback VirtualBox)
# =============================================================================

def test_build_peer_candidates_excludes_own_local_ips_when_remote_exists():
    own_ips = sorted(_get_own_local_ips(force_refresh=True))
    if not own_ips:
        return
    self_ip = own_ips[0]
    remote_ip = "198.51.100.42"
    cands = build_peer_candidates({
        "local_ip": remote_ip,
        "local_port": 9000,
        "candidates": [
            {"ip": self_ip, "port": 9000, "type": "lan"},
            {"ip": remote_ip, "port": 9000, "type": "lan"},
        ],
    })
    ips_out = [ip for ip, _, _ in cands]
    assert remote_ip in ips_out
    assert self_ip not in ips_out

    # Quando o unico candidato for o proprio IP (ex.: teste local na mesma maquina), preserva fallback
    solo = build_peer_candidates({"local_ip": self_ip, "local_port": 9000})
    assert [ip for ip, _, _ in solo] == [self_ip]
