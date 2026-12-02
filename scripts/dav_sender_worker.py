#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Wrapper CLI e Shim de Compatibilidade para `src.dav.modules.stream_engine.subprocess_sender`.
Autor: Dante Ferraz (MonoTech)
"""

import argparse
import multiprocessing as mp
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.dav.modules.capture.service import enumerate_system_monitors
from src.dav.modules.stream_engine.subprocess_sender import (
    SenderTransportEndpoint,
    _sender_subprocess,
    run_sender_subprocess,
)

__all__ = [
    "enumerate_system_monitors",
    "SenderTransportEndpoint",
    "run_sender_subprocess",
    "_sender_subprocess",
]


def main():
    from src.dav.modules.transport_p2p.crypto_pake import generate_secure_pin

    parser = argparse.ArgumentParser(description="DA-V — Daemon Transmissor Local de Video (Somente Loopback)")
    parser.add_argument("--ip", default="127.0.0.1", help="IP de destino loopback (127.0.0.1 ou ::1)")
    parser.add_argument("--port", type=int, default=9000, help="Porta UDP local/alvo (padrao: 9000)")
    parser.add_argument("--pin", default=None, help="PIN de 6 digitos (gerado via CSPRNG se omitido)")
    parser.add_argument("--width", type=int, default=1920, help="Largura de saida")
    parser.add_argument("--height", type=int, default=1080, help="Altura de saida")
    parser.add_argument("--fps", type=int, default=60, help="Taxa de quadros alvo")
    parser.add_argument("--bitrate", type=int, default=12000, help="Bitrate alvo em kbps")
    parser.add_argument("--monitor", type=int, default=0, help="Indice do monitor (0 = principal)")
    parser.add_argument("--codec", default="h264_nvenc", help="Codec preferencial (h264_nvenc, libx264, jpeg)")
    parser.add_argument("--no-audio", action="store_true", help="Desativa captura/transmissao de audio")
    args = parser.parse_args()

    # Blindagem Anti-RAT (CRIT-06): impede uso CLI sem GUI como transmissor remoto/WAN furtivo
    if str(args.ip).strip() not in ("127.0.0.1", "::1", "localhost"):
        print(
            "[Seguranca] Execucao CLI headless permitida apenas em loopback (127.0.0.1 / ::1). "
            "Para compartilhamento em rede, utilize a interface grafica oficial do DA-V com aprovacao do Host."
        )
        sys.exit(2)

    pin_eff = args.pin or generate_secure_pin()
    stop_evt = mp.Event()
    stats_q: "mp.Queue" = mp.Queue(maxsize=16)
    cmd_q: "mp.Queue" = mp.Queue(maxsize=16)
    evt_q: "mp.Queue" = mp.Queue(maxsize=16)

    print(f"[Daemon Local] Iniciando transmissor DA-V em loopback ({args.ip}:{args.port})...")
    try:
        run_sender_subprocess(
            args.ip,
            args.port,
            pin_eff,
            args.width,
            args.height,
            args.fps,
            args.bitrate,
            stats_q,
            stop_evt,
            codec_type=args.codec,
            monitor_index=args.monitor,
            cmd_queue=cmd_q,
            evt_queue=evt_q,
            bind_port=args.port,
            audio_enabled=not args.no_audio,
        )
    except KeyboardInterrupt:
        stop_evt.set()


if __name__ == "__main__":
    main()
