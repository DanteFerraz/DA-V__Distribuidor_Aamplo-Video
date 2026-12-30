# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Cofre Criptografico de Acesso Nao Supervisionado — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Responsabilidades:
- Gerar e persistir o ID Fixo do Host (9 digitos: XXX-XXX-XXX);
- Derivar chave PAKE de 256 bits via Scrypt (RFC 7914) a partir da senha (>= 8 chars) + auth_salt;
- Selar o material PAKE em repouso:
  - Windows 10/11: DPAPI (`CryptProtectData` / `CryptUnprotectData` via `crypt32.dll`) + ACL privada;
  - Linux (Arch / KDE / Ubuntu / Fedora): Envelope AEAD `ChaCha20-Poly1305` vinculado a `/etc/machine-id`,
    UID POSIX e chave local `0o600` (`~/.local/share/dav/.seal_key`);
- Jamais armazenar a senha do usuario em texto claro nem habilitar `allow_shell`/`admin_elevated`.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from src.dav.modules.remote_desktop.security_gate import SecurityAuditLog, WorkspacePermissions

MIN_UNATTENDED_PASSWORD_LEN = 8
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_LEN = 32


def normalize_host_id(raw: str) -> str:
    """Normaliza ID de Host (6 ou 9 digitos alfanumericos) removendo separadores."""
    return re.sub(r"[^0-9A-Za-z]", "", str(raw or "")).strip().upper()


def format_host_id(clean_id: str) -> str:
    """Formata IDs de 6 ou 9 digitos no padrao legivel XXX-XXX ou XXX-XXX-XXX."""
    c = normalize_host_id(clean_id)
    if len(c) == 9:
        return f"{c[0:3]}-{c[3:6]}-{c[6:9]}"
    if len(c) == 6:
        return f"{c[0:3]}-{c[3:6]}"
    return c


def generate_host_id() -> str:
    """Gera ID estavel CSPRNG de 9 digitos (XXX-XXX-XXX) para acesso nao supervisionado."""
    groups = [f"{100 + secrets.randbelow(900)}" for _ in range(3)]
    return "-".join(groups)


def derive_unattended_pake_key(password: str, host_id: str, auth_salt: bytes) -> bytes:
    """
    Deriva chave PAKE de 32 bytes via Scrypt (RFC 7914) com sal estruturado por Host ID + auth_salt.
    """
    if not isinstance(password, str) or len(password) < 1:
        raise ValueError("Senha vazia nao permitida na derivacao Scrypt.")
    if not isinstance(auth_salt, (bytes, bytearray)) or len(auth_salt) < 16:
        raise ValueError("auth_salt deve conter ao menos 16 bytes.")
    clean_id = normalize_host_id(host_id).encode("utf-8")
    salt = b"DAV-UNATTENDED-V1|" + clean_id + b"|" + bytes(auth_salt)
    kdf = Scrypt(salt=salt, length=_SCRYPT_LEN, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return kdf.derive(password.encode("utf-8"))


def compute_owner_proof(host_id: str, auth_salt: bytes, pake_key: bytes) -> str:
    """Gera prova SHA-256 hex (64 chars) para o Rendezvous validar posse sem ver o segredo PAKE."""
    clean_id = normalize_host_id(host_id).encode("utf-8")
    return hashlib.sha256(b"DAV-OWNER-PROOF-V1|" + clean_id + b"|" + bytes(auth_salt) + pake_key).hexdigest()


def _compute_local_verifier(pake_key: bytes) -> str:
    return hashlib.sha256(b"DAV-LOCAL-VERIFY-V1|" + pake_key).hexdigest()


def sanitize_unattended_permissions(perms: Optional[Any] = None) -> WorkspacePermissions:
    """Aplica invariante estrita de seguranca: shell remoto e admin elevado ficam sempre False."""
    if isinstance(perms, WorkspacePermissions):
        src: Dict[str, Any] = perms.to_dict()
    elif isinstance(perms, dict):
        src = perms
    else:
        src = {}
    return WorkspacePermissions(
        allow_input=bool(src.get("allow_input", False)),
        allow_gamepad=bool(src.get("allow_gamepad", False)),
        allow_clipboard=bool(src.get("allow_clipboard", False)),
        allow_files=bool(src.get("allow_files", False)),
        allow_shell=False,
        admin_elevated=False,
    )


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_protect(plain: bytes, entropy: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    k32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]

    in_buf = ctypes.create_string_buffer(plain, len(plain))
    ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
    in_blob = _DataBlob(len(plain), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    ent_blob = _DataBlob(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DataBlob()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "DA-V Unattended Host Key",
        ctypes.byref(ent_blob),
        None,
        None,
        0x1,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptProtectData falhou (winerr={ctypes.GetLastError()}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            k32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(cipher: bytes, entropy: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    k32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]

    in_buf = ctypes.create_string_buffer(cipher, len(cipher))
    ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
    in_blob = _DataBlob(len(cipher), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    ent_blob = _DataBlob(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DataBlob()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        0x1,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData falhou (winerr={ctypes.GetLastError()}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            k32.LocalFree(out_blob.pbData)


def _read_machine_binding_bytes() -> bytes:
    for cand in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            p = Path(cand)
            if p.is_file():
                val = p.read_text(encoding="utf-8", errors="ignore").strip()
                if val:
                    return val.encode("utf-8")
        except OSError:
            pass
    return (platform.node() or "dav-linux-host").encode("utf-8")


def build_rendezvous_register_message(
    host_id: str,
    nonce_hex: str,
    auth_salt_hex: str = "",
) -> bytes:
    """Payload canonico assinado por Ed25519 para provar posse do Host ID sem replay."""
    clean_id = normalize_host_id(host_id)
    return (
        f"DAV-RDV-REG-V1|{clean_id}|{str(nonce_hex).strip().lower()}|{str(auth_salt_hex).strip().lower()}"
    ).encode("utf-8")


def verify_rendezvous_ed25519_signature(
    pubkey_hex: str,
    signature_hex: str,
    host_id: str,
    nonce_hex: str,
    auth_salt_hex: str = "",
) -> bool:
    """Valida assinatura Ed25519 de registro no Rendezvous em tempo seguro."""
    try:
        pub_b = bytes.fromhex(str(pubkey_hex).strip())
        sig_b = bytes.fromhex(str(signature_hex).strip())
        if len(pub_b) != 32 or len(sig_b) != 64:
            return False
        pub = Ed25519PublicKey.from_public_bytes(pub_b)
        msg = build_rendezvous_register_message(host_id, nonce_hex, auth_salt_hex)
        pub.verify(sig_b, msg)
        return True
    except Exception:
        return False


@dataclass(frozen=True)
class UnattendedSecretBundle:
    host_id: str
    owner_proof: str
    auth_salt_hex: str
    pake_secret_hex: str
    permissions: WorkspacePermissions
    background_tray: bool
    autostart_tray: bool
    host_pubkey_hex: str = ""
    ed25519_priv_bytes: bytes = b""

    def sign_challenge(self, nonce_hex: str, auth_salt_hex: str = "") -> str:
        """Assina desafio anti-replay do Rendezvous usando a chave privada Ed25519 do host."""
        if not self.ed25519_priv_bytes or len(self.ed25519_priv_bytes) != 32:
            return ""
        priv = Ed25519PrivateKey.from_private_bytes(self.ed25519_priv_bytes)
        salt_eff = auth_salt_hex if auth_salt_hex else self.auth_salt_hex
        msg = build_rendezvous_register_message(self.host_id, nonce_hex, salt_eff)
        return priv.sign(msg).hex()


class UnattendedConfigStore:
    """
    Persiste configuracao e credencial protegida de acesso nao supervisionado por usuario local.
    """

    def __init__(self, base_dir: Optional[Path] = None):
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        elif sys.platform == "win32":
            self.base_dir = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "DA-V"
        else:
            self.base_dir = Path.home() / ".local" / "share" / "dav"
        self.config_path = self.base_dir / "unattended_host.json"
        self.seal_key_path = self.base_dir / ".seal_key"

    def _ensure_private_dir(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            try:
                os.chmod(self.base_dir, 0o700)
            except OSError:
                pass
        else:
            try:
                user = os.environ.get("USERNAME", "")
                if user:
                    subprocess.run(
                        ["icacls", str(self.base_dir), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F"],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                        timeout=3,
                    )
            except Exception:
                pass

    def _get_or_create_linux_seal_key(self, host_id: str) -> bytes:
        self._ensure_private_dir()
        if self.seal_key_path.is_file():
            raw_key = self.seal_key_path.read_bytes()
        else:
            raw_key = secrets.token_bytes(32)
            fd, tmp_p = tempfile.mkstemp(prefix=".dav_sk_", dir=str(self.base_dir))
            try:
                if sys.platform != "win32":
                    try:
                        os.chmod(tmp_p, 0o600)
                    except OSError:
                        pass
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw_key)
                os.replace(tmp_p, self.seal_key_path)
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.unlink(tmp_p)
                    except OSError:
                        pass

        uid_str = str(os.getuid()) if hasattr(os, "getuid") else "0"
        salt = hashlib.sha256(_read_machine_binding_bytes() + b"|" + uid_str.encode("ascii")).digest()
        info = b"DAV-LINUX-SEAL-V1|" + normalize_host_id(host_id).encode("utf-8")
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(raw_key)

    def _seal_secret(self, secret_bytes: bytes, host_id: str) -> Dict[str, str]:
        aad = b"DAV-UNATTENDED-SEAL-V1|" + normalize_host_id(host_id).encode("utf-8")
        if sys.platform == "win32":
            ct = _dpapi_protect(secret_bytes, aad)
            return {
                "backend": "win32_dpapi",
                "blob_b64": base64.b64encode(ct).decode("ascii"),
            }
        key = self._get_or_create_linux_seal_key(host_id)
        nonce = os.urandom(12)
        ct = ChaCha20Poly1305(key).encrypt(nonce, secret_bytes, aad)
        return {
            "backend": "linux_aead_machine_bound",
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "blob_b64": base64.b64encode(ct).decode("ascii"),
        }

    def _unseal_secret(self, sealed: Dict[str, Any], host_id: str) -> bytes:
        aad = b"DAV-UNATTENDED-SEAL-V1|" + normalize_host_id(host_id).encode("utf-8")
        backend = str(sealed.get("backend", ""))
        blob = base64.b64decode(str(sealed.get("blob_b64", "")).encode("ascii"))
        if backend == "win32_dpapi":
            if sys.platform != "win32":
                raise RuntimeError("Segredo selado por DPAPI pertence ao Windows.")
            return _dpapi_unprotect(blob, aad)
        if backend == "linux_aead_machine_bound":
            nonce = base64.b64decode(str(sealed.get("nonce_b64", "")).encode("ascii"))
            key = self._get_or_create_linux_seal_key(host_id)
            return ChaCha20Poly1305(key).decrypt(nonce, blob, aad)
        raise ValueError(f"Backend de selagem desconhecido: {backend!r}")

    def _read_raw(self) -> Dict[str, Any]:
        if not self.config_path.is_file():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_raw(self, data: Dict[str, Any]) -> None:
        self._ensure_private_dir()
        fd, tmp_p = tempfile.mkstemp(prefix="dav_unatt_", suffix=".json", dir=str(self.base_dir))
        try:
            if sys.platform != "win32":
                try:
                    os.chmod(tmp_p, 0o600)
                except OSError:
                    pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
            os.replace(tmp_p, self.config_path)
        finally:
            if os.path.exists(tmp_p):
                try:
                    os.unlink(tmp_p)
                except OSError:
                    pass

    def _ensure_ed25519_identity_in_raw(self, raw: Dict[str, Any], host_id: str, force_new: bool = False) -> Tuple[str, bytes]:
        """Garante par Ed25519 estavel por host_id (preservado em trocas de senha para evitar 409)."""
        if not force_new and raw.get("host_pubkey_hex") and isinstance(raw.get("sealed_ed25519"), dict):
            try:
                priv_b = self._unseal_secret(raw["sealed_ed25519"], host_id)
                if len(priv_b) == 32:
                    pub_hex = str(raw["host_pubkey_hex"]).strip().lower()
                    return pub_hex, priv_b
            except Exception:
                pass
        priv = Ed25519PrivateKey.generate()
        priv_b = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        raw["host_pubkey_hex"] = pub_hex
        raw["sealed_ed25519"] = self._seal_secret(priv_b, host_id)
        return pub_hex, priv_b

    def get_public_status(self) -> Dict[str, Any]:
        """Retorna metadados nao sigilosos para exibicao na GUI (sem nunca incluir segredos)."""
        raw = self._read_raw()
        host_id = str(raw.get("host_id") or "")
        dirty = False
        if not host_id:
            host_id = generate_host_id()
            raw["host_id"] = host_id
            raw.setdefault("enabled", False)
            raw.setdefault("background_tray", False)
            raw.setdefault("autostart_tray", False)
            raw.setdefault("permissions", sanitize_unattended_permissions().to_dict())
            dirty = True
        if not raw.get("host_pubkey_hex") or not raw.get("sealed_ed25519"):
            self._ensure_ed25519_identity_in_raw(raw, host_id, force_new=False)
            dirty = True
        if dirty:
            self._write_raw(raw)
        perms = sanitize_unattended_permissions(raw.get("permissions"))
        return {
            "host_id": format_host_id(host_id),
            "enabled": bool(raw.get("enabled", False) and raw.get("sealed_pake")),
            "has_password": bool(raw.get("sealed_pake")),
            "background_tray": bool(raw.get("background_tray", False)),
            "autostart_tray": bool(raw.get("autostart_tray", False)),
            "permissions": perms.to_dict(),
            "seal_backend": str((raw.get("sealed_pake") or {}).get("backend") or "none"),
            "host_pubkey_hex": str(raw.get("host_pubkey_hex") or ""),
        }

    def set_tray_preferences(
        self,
        background_tray: Optional[bool] = None,
        autostart_tray: Optional[bool] = None,
    ) -> Dict[str, Any]:
        raw = self._read_raw()
        if not raw.get("host_id"):
            raw["host_id"] = generate_host_id()
        if background_tray is not None:
            raw["background_tray"] = bool(background_tray)
        if autostart_tray is not None:
            raw["autostart_tray"] = bool(autostart_tray)
        self._write_raw(raw)
        return self.get_public_status()

    def update_permissions(self, allowed_functions: Dict[str, Any]) -> WorkspacePermissions:
        raw = self._read_raw()
        if not raw.get("host_id"):
            raw["host_id"] = generate_host_id()
        perms = sanitize_unattended_permissions(allowed_functions)
        raw["permissions"] = perms.to_dict()
        self._write_raw(raw)
        SecurityAuditLog.record("host_function_profile_updated", perms.to_dict())
        return perms

    def configure_password(
        self,
        new_password: str,
        allowed_functions: Optional[Dict[str, Any]] = None,
        enable: bool = True,
        background_tray: Optional[bool] = None,
        autostart_tray: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if not isinstance(new_password, str) or len(new_password) < MIN_UNATTENDED_PASSWORD_LEN:
            raise ValueError(f"A senha de acesso nao supervisionado deve ter no minimo {MIN_UNATTENDED_PASSWORD_LEN} caracteres.")

        raw = self._read_raw()
        host_id = format_host_id(str(raw.get("host_id") or generate_host_id()))
        # Preserva a identidade Ed25519 do host ao trocar a senha (elimina 409 Conflict no Rendezvous)
        self._ensure_ed25519_identity_in_raw(raw, host_id, force_new=False)
        auth_salt = secrets.token_bytes(16)
        pake_key = derive_unattended_pake_key(new_password, host_id, auth_salt)
        owner_proof = compute_owner_proof(host_id, auth_salt, pake_key)
        verifier_sha256 = _compute_local_verifier(pake_key)
        sealed = self._seal_secret(pake_key, host_id)
        perms = sanitize_unattended_permissions(allowed_functions if allowed_functions is not None else raw.get("permissions"))

        raw["host_id"] = host_id
        raw["enabled"] = bool(enable)
        raw["auth_salt_hex"] = auth_salt.hex()
        raw["owner_proof"] = owner_proof
        raw["verifier_sha256"] = verifier_sha256
        raw["sealed_pake"] = sealed
        raw["permissions"] = perms.to_dict()
        if background_tray is not None:
            raw["background_tray"] = bool(background_tray)
        if autostart_tray is not None:
            raw["autostart_tray"] = bool(autostart_tray)

        self._write_raw(raw)
        SecurityAuditLog.record(
            "unattended_password_configured",
            {"host_id": host_id, "enabled": bool(enable), "seal_backend": sealed.get("backend")},
        )
        return self.get_public_status()

    def verify_local_password(self, password: str) -> bool:
        raw = self._read_raw()
        host_id = str(raw.get("host_id") or "")
        salt_hex = str(raw.get("auth_salt_hex") or "")
        expected = str(raw.get("verifier_sha256") or "")
        if not host_id or not salt_hex or not expected or not password:
            return False
        try:
            salt = bytes.fromhex(salt_hex)
            cand_key = derive_unattended_pake_key(password, host_id, salt)
            cand_ver = _compute_local_verifier(cand_key)
            return hmac.compare_digest(cand_ver, expected)
        except Exception:
            return False

    def rotate_host_id(self, current_password: str) -> Dict[str, Any]:
        if not self.verify_local_password(current_password):
            raise ValueError("Senha atual invalida para rotacionar o ID Fixo.")
        raw = self._read_raw()
        new_id = generate_host_id()
        auth_salt = secrets.token_bytes(16)
        pake_key = derive_unattended_pake_key(current_password, new_id, auth_salt)
        raw["host_id"] = new_id
        self._ensure_ed25519_identity_in_raw(raw, new_id, force_new=True)
        raw["auth_salt_hex"] = auth_salt.hex()
        raw["owner_proof"] = compute_owner_proof(new_id, auth_salt, pake_key)
        raw["verifier_sha256"] = _compute_local_verifier(pake_key)
        raw["sealed_pake"] = self._seal_secret(pake_key, new_id)
        self._write_raw(raw)
        SecurityAuditLog.record("unattended_host_id_rotated", {"host_id": new_id})
        return self.get_public_status()

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        raw = self._read_raw()
        if enabled and not raw.get("sealed_pake"):
            raise ValueError("Configure uma senha de acesso antes de ativar o modo nao supervisionado.")
        raw["enabled"] = bool(enabled)
        if not enabled:
            raw["autostart_tray"] = False
        self._write_raw(raw)
        SecurityAuditLog.record(
            "unattended_enabled" if enabled else "unattended_disabled",
            {"host_id": raw.get("host_id", "")},
        )
        return self.get_public_status()

    def disable_unattended(self) -> Dict[str, Any]:
        return self.set_enabled(False)

    def load_unattended_secret(self) -> Optional[UnattendedSecretBundle]:
        raw = self._read_raw()
        if not raw.get("enabled") or not raw.get("sealed_pake"):
            return None
        host_id = str(raw.get("host_id") or "")
        salt_hex = str(raw.get("auth_salt_hex") or "")
        owner_proof = str(raw.get("owner_proof") or "")
        if not host_id or not salt_hex or not owner_proof:
            return None
        try:
            pake_bytes = self._unseal_secret(raw["sealed_pake"], host_id)
            if len(pake_bytes) != _SCRYPT_LEN:
                return None
            had_ed25519 = bool(raw.get("host_pubkey_hex") and isinstance(raw.get("sealed_ed25519"), dict))
            pub_hex, ed_priv = self._ensure_ed25519_identity_in_raw(raw, host_id, force_new=False)
            if not had_ed25519:
                self._write_raw(raw)
            perms = sanitize_unattended_permissions(raw.get("permissions"))
            return UnattendedSecretBundle(
                host_id=format_host_id(host_id),
                owner_proof=owner_proof,
                auth_salt_hex=salt_hex,
                pake_secret_hex=pake_bytes.hex(),
                permissions=perms,
                background_tray=bool(raw.get("background_tray", False)),
                autostart_tray=bool(raw.get("autostart_tray", False)),
                host_pubkey_hex=pub_hex,
                ed25519_priv_bytes=ed_priv,
            )
        except Exception:
            return None
