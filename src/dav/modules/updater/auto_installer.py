# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Motor de Download e Instalação Automatizada — DA-V v4.0
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Callable, Optional, Tuple
import urllib.parse
import urllib.request

from src.dav.kernel.result import ServiceResult

logger = logging.getLogger("DAV.Updater.Installer")

ALLOWED_UPDATE_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
ALLOWED_GITHUB_REPO_PREFIX = "/DanteFerraz/DA-V__Distribuidor_Aamplo-Video/releases/download/"
_SAFE_ASSET_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_UPDATE_BYTES = 512 * 1024 * 1024  # 512 MB


def validate_download_url(url: str) -> Tuple[bool, str]:
    """Valida estritamente HTTPS + allowlist de hosts oficiais do GitHub Releases (CRIT-08)."""
    raw = str(url or "").strip()
    if not raw:
        return False, "URL de download ausente ou invalida"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https":
        return False, "Somente downloads HTTPS sao permitidos no Auto-Updater"
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPDATE_HOSTS:
        return False, f"Host de download nao confiavel: {host}"
    if host == "github.com" and not parsed.path.startswith(ALLOWED_GITHUB_REPO_PREFIX):
        return False, "Caminho de release fora do repositorio oficial do DA-V"
    return True, "ok"


def sanitize_update_asset_name(asset_name: str) -> Optional[str]:
    """Impede Path Traversal (`../`, barras, caracteres invalidos) no nome do instalador."""
    raw = str(asset_name or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        return None
    if not _SAFE_ASSET_RE.match(raw):
        return None
    return raw


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Valida cada redirecionamento HTTP contra a allowlist oficial antes de seguir."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ok, err = validate_download_url(newurl)
        if not ok:
            raise ValueError(f"Redirecionamento bloqueado por seguranca: {err}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def parse_sha256sums_manifest(manifest_text: str, asset_name: str) -> Optional[str]:
    """Extrai o digest SHA-256 esperado para `asset_name` a partir de `SHA256SUMS.txt`."""
    target_base = os.path.basename(str(asset_name or "").strip())
    if not target_base:
        return None
    for line in str(manifest_text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest = parts[0].strip().lower()
        fname = parts[1].strip().lstrip("*").strip()
        if os.path.basename(fname) == target_base and _HEX64_RE.match(digest):
            return digest
    return None


class AutoInstaller:
    """Efetua o download verificado (HTTPS + SHA-256) do binario de atualizacao."""

    @staticmethod
    def fetch_expected_sha256(checksums_url: str, asset_name: str, timeout: float = 10.0) -> Optional[str]:
        ok, _ = validate_download_url(checksums_url)
        if not ok:
            return None
        try:
            opener = urllib.request.build_opener(_TrustedRedirectHandler())
            req = urllib.request.Request(
                checksums_url,
                headers={"User-Agent": "DA-V-AutoUpdater/5.3 (MonoTech)"},
                method="GET",
            )
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(256 * 1024).decode("utf-8", errors="ignore")
            return parse_sha256sums_manifest(raw, asset_name)
        except Exception as exc:
            logger.warning(f"[Updater] Falha ao obter SHA256SUMS.txt: {exc}")
            return None

    @staticmethod
    def download_asset(
        download_url: str,
        asset_name: str,
        on_progress: Optional[Callable[[int, int], None]] = None,
        expected_sha256: str = "",
        checksums_url: str = "",
        require_checksum: bool = True,
    ) -> ServiceResult[str]:
        """
        Baixa o instalador oficial em diretorio privado (`0o700`), validando HTTPS,
        allowlist de dominio, nome seguro e integridade criptografica SHA-256 (fail-closed).
        """
        if not download_url:
            return ServiceResult.fail("URL de download ausente ou invalida", code="INVALID_URL")

        url_ok, url_err = validate_download_url(download_url)
        if not url_ok:
            return ServiceResult.fail(url_err, code="UNTRUSTED_URL")

        safe_filename = sanitize_update_asset_name(asset_name or "DA-V_Update_Setup.exe")
        if not safe_filename:
            return ServiceResult.fail("Nome de arquivo de atualizacao invalido ou inseguro", code="INVALID_ASSET_NAME")

        eff_sha = str(expected_sha256 or "").strip().lower()
        if not eff_sha and checksums_url:
            eff_sha = AutoInstaller.fetch_expected_sha256(checksums_url, safe_filename) or ""

        if require_checksum and not _HEX64_RE.match(eff_sha):
            return ServiceResult.fail(
                "Assinatura/checksum SHA-256 oficial ausente. Atualizacao abortada por seguranca.",
                code="MISSING_CHECKSUM",
            )

        private_dir = tempfile.mkdtemp(prefix="dav_upd_")
        try:
            if sys.platform != "win32":
                try:
                    os.chmod(private_dir, 0o700)
                except OSError:
                    pass
            target_path = str((Path(private_dir) / safe_filename).resolve())
            if not Path(target_path).is_relative_to(Path(private_dir).resolve()):
                shutil.rmtree(private_dir, ignore_errors=True)
                return ServiceResult.fail("Tentativa de path traversal bloqueada", code="INVALID_ASSET_NAME")

            opener = urllib.request.build_opener(_TrustedRedirectHandler())
            req = urllib.request.Request(
                download_url,
                headers={"User-Agent": "DA-V-AutoUpdater/5.3 (MonoTech)"},
                method="GET",
            )

            hasher = hashlib.sha256()
            with opener.open(req, timeout=20.0) as resp:
                final_url = resp.geturl()
                f_ok, f_err = validate_download_url(final_url)
                if not f_ok:
                    shutil.rmtree(private_dir, ignore_errors=True)
                    return ServiceResult.fail(f_err, code="UNTRUSTED_URL")

                total_size = int(resp.headers.get("Content-Length", 0) or 0)
                if total_size > MAX_UPDATE_BYTES:
                    shutil.rmtree(private_dir, ignore_errors=True)
                    return ServiceResult.fail("Pacote de atualizacao excede o tamanho maximo permitido", code="DOWNLOAD_ERROR")
                downloaded = 0
                chunk_size = 64 * 1024

                with open(target_path, "wb") as out_file:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_UPDATE_BYTES:
                            out_file.close()
                            shutil.rmtree(private_dir, ignore_errors=True)
                            return ServiceResult.fail("Pacote excede o teto de 512 MB", code="DOWNLOAD_ERROR")
                        out_file.write(chunk)
                        hasher.update(chunk)
                        if on_progress:
                            on_progress(downloaded, total_size)

            actual_sha = hasher.hexdigest().lower()
            if eff_sha and not hmac.compare_digest(actual_sha, eff_sha):
                shutil.rmtree(private_dir, ignore_errors=True)
                return ServiceResult.fail(
                    f"Integridade SHA-256 falhou (esperado {eff_sha[:12]}..., obtido {actual_sha[:12]}...).",
                    code="CHECKSUM_MISMATCH",
                )

            logger.info(f"[Updater] Download verificado com SHA-256 concluido: {safe_filename} ({downloaded} bytes)")
            return ServiceResult.ok(target_path, code="DOWNLOAD_COMPLETE")

        except Exception as exc:
            shutil.rmtree(private_dir, ignore_errors=True)
            logger.error(f"[Updater] Falha no download do instalador: {exc}", exc_info=True)
            return ServiceResult.fail(str(exc), code="DOWNLOAD_ERROR")

    @staticmethod
    def launch_installer_and_exit(installer_path: str, silent: bool = False) -> ServiceResult[bool]:
        """Dispara o executavel verificado do instalador em processo desacoplado."""
        if not os.path.isfile(installer_path):
            return ServiceResult.fail(f"Arquivo do instalador nao encontrado: {installer_path}", code="FILE_NOT_FOUND")

        try:
            if sys.platform == "win32":
                args = [installer_path]
                if silent:
                    args.append("/SILENT")
                subprocess.Popen(
                    args,
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                    close_fds=True,
                )
            else:
                # Linux: apenas permissao rwx ao proprietario (nunca world-executable)
                os.chmod(installer_path, stat.S_IRWXU)
                subprocess.Popen(
                    [installer_path],
                    start_new_session=True,
                    close_fds=True,
                )

            logger.info("[Updater] Instalador verificado iniciado. Aguardando encerramento do app.")
            return ServiceResult.ok(True, code="INSTALLER_LAUNCHED")

        except Exception as exc:
            logger.error(f"[Updater] Falha ao disparar instalador: {exc}", exc_info=True)
            return ServiceResult.fail(str(exc), code="LAUNCH_ERROR")

