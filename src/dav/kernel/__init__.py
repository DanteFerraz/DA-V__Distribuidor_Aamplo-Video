# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
MonoTech Core Kernel — DA-V v4.0
Fornece infraestrutura agnóstica de transporte, registro dinâmico de módulos,
barramento de eventos assíncrono, buffers zero-copy e isolamento de falhas.
"""

from src.dav.kernel.result import ServiceResult, FrameDTO, RouteDTO, TelemetryDTO
from src.dav.kernel.registry import ModuleManifest, ModuleRegistry
from src.dav.kernel.event_bus import EventBus
from src.dav.kernel.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from src.dav.kernel.config import ConfigEngine
from src.dav.kernel.contracts import (
    EVENT_AUDIO_FRAME_RX,
    EVENT_CLIENT_KEYBOARD_PROFILE,
    EVENT_GAMEPAD_ROSTER_CHANGED,
    EVENT_GAMEPAD_RUMBLE_ACK,
    EVENT_LAN_PEERS_UPDATED,
    EVENT_LOG_MESSAGE,
    EVENT_PEER_APPROVAL_REQUEST,
    EVENT_PEER_DISCONNECTED,
    EVENT_REMOTE_CLIPBOARD,
    EVENT_REMOTE_FILE_STATUS,
    EVENT_REMOTE_INPUT_METRICS,
    EVENT_REMOTE_PERM_CHANGED,
    EVENT_REMOTE_SHELL_OUTPUT,
    EVENT_SECURITY_LOCKOUT,
    EVENT_STREAM_ROUTE_LOCKED,
    EVENT_STREAM_STATS,
    EVENT_STREAM_STOPPED,
    EVENT_TUPA_SNAPSHOT,
    EVENT_UNATTENDED_PEER_CONNECTED,
    EVENT_VIDEO_FRAME_RX,
    IAudioService,
    ICaptureService,
    ICodecService,
    IRemoteDesktopService,
    IStreamEngineService,
    ITelemetryService,
    ITransportService,
    IUniversalInputService,
)

__all__ = [
    "ServiceResult",
    "FrameDTO",
    "RouteDTO",
    "TelemetryDTO",
    "ModuleManifest",
    "ModuleRegistry",
    "EventBus",
    "L1BufferPool",
    "CircuitBreaker",
    "CircuitBreakerOpenError",
    "ConfigEngine",
    "EVENT_VIDEO_FRAME_RX",
    "EVENT_AUDIO_FRAME_RX",
    "EVENT_STREAM_ROUTE_LOCKED",
    "EVENT_STREAM_STATS",
    "EVENT_STREAM_STOPPED",
    "EVENT_LAN_PEERS_UPDATED",
    "EVENT_TUPA_SNAPSHOT",
    "EVENT_LOG_MESSAGE",
    "EVENT_PEER_APPROVAL_REQUEST",
    "EVENT_PEER_DISCONNECTED",
    "EVENT_SECURITY_LOCKOUT",
    "EVENT_UNATTENDED_PEER_CONNECTED",
    "EVENT_REMOTE_PERM_CHANGED",
    "EVENT_REMOTE_CLIPBOARD",
    "EVENT_REMOTE_FILE_STATUS",
    "EVENT_REMOTE_SHELL_OUTPUT",
    "EVENT_REMOTE_INPUT_METRICS",
    "EVENT_GAMEPAD_ROSTER_CHANGED",
    "EVENT_GAMEPAD_RUMBLE_ACK",
    "EVENT_CLIENT_KEYBOARD_PROFILE",
    "ICaptureService",
    "ICodecService",
    "ITransportService",
    "IAudioService",
    "IRemoteDesktopService",
    "IStreamEngineService",
    "ITelemetryService",
    "IUniversalInputService",
]


def __getattr__(name: str):
    # Carregamento sob demanda de L1BufferPool evita exigir NumPy ao importar apenas linux_platform
    if name == "L1BufferPool":
        from src.dav.kernel.buffer_pool import L1BufferPool

        return L1BufferPool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

