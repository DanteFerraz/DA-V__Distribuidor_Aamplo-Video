#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Environment & Hardware Detector for DA-V (Distribuidor Aamplo - Video)
Scans CPU, dedicated GPU (NVIDIA / AMD / Intel VA-API), Linux distro/compositor
(Arch Kernel 7.2 / KDE Plasma 6 / Wayland Portal / uinput), and network interfaces.
"""

import glob
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def check_nvidia_gpu():
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5
        )
        if res.returncode == 0:
            lines = res.stdout.strip().split("\n")
            gpus = []
            for line in lines:
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    gpus.append({
                        "vendor": "NVIDIA",
                        "model": parts[0],
                        "driver": parts[1],
                        "vram_mb": int(parts[2]),
                        "utilization_pct": int(parts[3])
                    })
            return gpus
    except Exception:
        pass
    return []


def detect_linux_accelerators():
    if sys.platform == "win32":
        return {"drm_nodes": [], "vaapi_available": False}
    drm_nodes = sorted(glob.glob("/dev/dri/renderD*"))
    vaapi_ok = False
    if drm_nodes and shutil.which("vainfo"):
        try:
            r = subprocess.run(["vainfo"], capture_output=True, text=True, timeout=3, check=False)
            vaapi_ok = (r.returncode == 0)
        except Exception:
            pass
    return {"drm_nodes": drm_nodes, "vaapi_available": vaapi_ok or bool(drm_nodes)}


def detect_platform_info():
    info = {
        "os": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "architecture": platform.machine(),
        "processor": platform.processor(),
        "python_version": platform.python_version(),
    }
    if sys.platform != "win32":
        try:
            from src.dav.kernel.linux_platform import (
                detect_linux_desktop_env,
                detect_linux_distro,
                inspect_uinput_status,
            )

            distro = detect_linux_distro()
            desktop = detect_linux_desktop_env()
            info["linux_distro"] = distro.distro_id
            info["linux_family"] = distro.family
            info["pkg_manager"] = distro.pkg_manager
            info["session_type"] = desktop.session_type
            info["compositor"] = desktop.compositor
            info["uinput"] = inspect_uinput_status()
        except Exception:
            pass
    return info


def detect_network_adapters():
    hostname = socket.gethostname()
    try:
        ip_addresses = socket.gethostbyname_ex(hostname)[2]
    except Exception:
        ip_addresses = ["127.0.0.1"]

    return {
        "hostname": hostname,
        "local_ips": [ip for ip in ip_addresses if not ip.startswith("127.")]
    }


def detect_environment():
    gpus = check_nvidia_gpu()
    plat = detect_platform_info()
    net = detect_network_adapters()

    has_cuda = len(gpus) > 0 and "NVIDIA" in [g["vendor"] for g in gpus]
    if plat["os"] == "Windows":
        capture_backend = "dxgi"
    elif plat.get("session_type") == "wayland":
        capture_backend = "wayland_portal_pipewire"
    else:
        capture_backend = "x11"

    capabilities = {
        "hardware_acceleration": {
            "nvenc": has_cuda,
            "qsv": False,
            "amf": False,
            "vaapi": detect_linux_accelerators(),
            "recommended_encoder": "nvenc" if has_cuda else "x264",
        },
        "capture_backend": capture_backend,
        "transport_default": "kcp",
        "crypto_backend": "libsodium_chacha20_poly1305",
    }

    report = {
        "platform": plat,
        "gpus": gpus,
        "network": net,
        "capabilities": capabilities,
        "status": "ready",
    }
    return report


if __name__ == "__main__":
    rep = detect_environment()
    print(json.dumps(rep, indent=2))
