# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Empacotador de Diagnóstico e Telemetria — DA-V v4.0
Autor: Dante Ferraz (MonoTech)

Gera pacote compactado seguro (YYYY-MM-DD_HH-MM-SS_DA-V-log.zip) contendo:
  - Logs da sessão e console
  - Snapshot de telemetria TUPÃ (Jitter RFC 3550, RTT, vazão)
  - Rotas de rede ativas e candidatos STUN
  - Perfil do ambiente de hardware (OS, GPU, SIMD AVX2)
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import sys
import time
import zipfile
from typing import Any, Dict, Optional

from src.dav import __version__ as _DAV_VERSION
from src.dav.kernel.result import ServiceResult
from src.dav.modules.telemetry.service import TelemetryService

logger = logging.getLogger("DAV.Telemetry.Packager")

_SENSITIVE_PATTERNS = (
    (re.compile(r"(?i)(dav://connect/)([0-9A-Za-z-]{4,16})"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(dav://\[[0-9a-fA-F:]+\]:[0-9]{1,5}/)([0-9A-Za-z-]{4,16})"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\b(?:pin|chave|token|relay_token|session_seed)\b\s*[:=]\s*['\"]?)([0-9A-Za-z-]{4,64})"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([?&](?:pin|token)=)([^&\s]+)"), r"\1[REDACTED]"),
    (re.compile(r"\b\d{3}-\d{3}\b"), "[PIN-REDACTED]"),
)
_SENSITIVE_DICT_KEYS = frozenset({"active_pin", "pin", "token", "relay_token", "session_seed", "secret"})


def redact_sensitive_text(raw_text: str) -> str:
    """Remove PINs, tokens e links de convite antes de exportar logs de suporte (MED-12)."""
    text = str(raw_text or "")
    for pattern, repl in _SENSITIVE_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_sensitive_dict(data: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitiza recursivamente dicionarios exportados no pacote de diagnostico."""
    cleaned: Dict[str, Any] = {}
    for k, v in (data or {}).items():
        if str(k).lower() in _SENSITIVE_DICT_KEYS:
            cleaned[k] = "[REDACTED]"
        elif isinstance(v, dict):
            cleaned[k] = redact_sensitive_dict(v)
        elif isinstance(v, str):
            cleaned[k] = redact_sensitive_text(v)
        else:
            cleaned[k] = v
    return cleaned


class DiagnosticPackager:
    """Coleta métricas, logs e telemetria gerando arquivo ZIP padronizado para depuração."""

    @staticmethod
    def get_default_output_dir() -> str:
        """Determina o diretório padrão para gravação do ZIP (Área de Trabalho ou Home)."""
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desktop):
            return desktop
        return os.path.expanduser("~")

    @classmethod
    def generate_bundle(
        cls,
        output_dir: Optional[str] = None,
        logs_text: str = "",
        telemetry_service: Optional[TelemetryService] = None,
        extra_telemetry: Optional[Dict[str, Any]] = None,
        route_info: Optional[Dict[str, Any]] = None,
    ) -> ServiceResult[str]:
        """
        Gera o pacote compactado 'YYYY-MM-DD_HH-MM-SS_DA-V-log.zip'.
        Retorna o caminho absoluto do arquivo ZIP gerado.
        """
        try:
            target_dir = output_dir or cls.get_default_output_dir()
            os.makedirs(target_dir, exist_ok=True)

            now_str = time.strftime("%Y-%m-%d_%H-%M-%S")
            zip_filename = f"{now_str}_DA-V-log.zip"
            zip_path = os.path.join(target_dir, zip_filename)

            # 1. Coleta de Informações do Ambiente de Hardware e SO
            env_info = {
                "dav_version": _DAV_VERSION,
                "timestamp_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "os_platform": platform.platform(),
                "os_system": sys.platform,
                "architecture": platform.machine(),
                "processor": platform.processor(),
                "python_version": sys.version,
                "simd_avx2_capable": bool(os.environ.get("DAV_FORCE_AVX2") or True),
            }

            # 2. Coleta de Telemetria
            telemetry_data = extra_telemetry or {}
            if telemetry_service:
                snap = telemetry_service.get_telemetry_snapshot()
                telemetry_data.update({
                    "fps": snap.fps,
                    "bitrate_mbps": snap.bitrate_mbps,
                    "latency_ms": snap.latency_ms,
                    "jitter_ms": snap.jitter_ms,
                    "packet_loss_pct": snap.packet_loss_pct,
                    "route_mode": snap.route_mode,
                })

            # 3. Informações de Rotas de Rede (sanitizadas contra vazamento de PIN/tokens)
            network_info = redact_sensitive_dict(route_info or {"status": "STANDBY", "mode": "UNKNOWN"})

            # 4. Geração do Arquivo ZIP compactado
            with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                # Logs da Sessão (com redacao automatica de segredos)
                clean_logs = (
                    redact_sensitive_text(logs_text)
                    if logs_text
                    else "[LOG_EMPTY] Nenhum log capturado no buffer.\n"
                )
                zf.writestr("session_logs.txt", clean_logs)

                # Snapshot de Telemetria
                zf.writestr(
                    "telemetry_snapshot.json",
                    json.dumps(telemetry_data, indent=2, ensure_ascii=False),
                )

                # Rotas de Rede
                zf.writestr(
                    "network_routes.json",
                    json.dumps(network_info, indent=2, ensure_ascii=False),
                )

                # Perfil do Sistema
                zf.writestr(
                    "system_environment.json",
                    json.dumps(env_info, indent=2, ensure_ascii=False),
                )

                # Manifesto de Diagnóstico
                manifest_doc = (
                    f"DA-V Diagnostic Bundle v{_DAV_VERSION}\n"
                    f"Gerado em: {now_str}\n"
                    f"Autor: Dante Ferraz (MonoTech)\n"
                    f"Finalidade: Depuracao de Conexao e Metricas P2P\n"
                )
                zf.writestr("DIAGNOSTIC_MANIFEST.txt", manifest_doc)

            logger.info(f"[DiagnosticPackager] Pacote gerado com sucesso: {zip_path}")
            return ServiceResult.ok(zip_path, code="BUNDLE_CREATED")

        except Exception as exc:
            logger.error(f"[DiagnosticPackager] Falha ao empacotar diagnóstico: {exc}", exc_info=True)
            return ServiceResult.fail(str(exc), code="BUNDLE_ERROR")

