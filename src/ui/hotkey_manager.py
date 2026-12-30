# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Gerenciador de Hotkeys Singulares (0% CPU) e Servidor IPC Local Autenticado (--ctl) — DA-V v5.4.0
Autor: Dante Ferraz (MonoTech)

Arquitetura de performance e seguranca:
- NAO instala `QAbstractNativeEventFilter` na `QApplication` (evita aquisicao de GIL por
  `WM_MOUSEMOVE` / `WM_PAINT` / `XCB_MOTION_NOTIFY` na thread grafica 60-120 FPS).
- Windows: thread daemon `Win32HotkeyThread` com `RegisterHotKey(..., MOD_NOREPEAT)` e
  `GetMessageW` bloqueante no kernel (`0.00% CPU` em repouso).
- Linux X11: thread daemon `X11HotkeyThread` com conexao `XOpenDisplay` dedicada,
  `XSetErrorHandler` nao-fatal (evita crash `BadAccess`) e `select()` bloqueante.
- Linux Wayland & Cross-Platform CLI: `PySide6.QtNetwork.QLocalServer` configurado com
  `QLocalServer.SocketOption.UserAccessOption` antes de `listen()`, autenticado por
  `HMAC-SHA256` sobre segredo efemero `0600` em diretorio `0700` sem symlink + cooldown
  de `3.0 s` apos Panic Switch.
"""

from __future__ import annotations

import collections
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from src.dav.modules.remote_desktop.hotkey_config import (
    WIN_MOD_NOREPEAT,
    HotkeyConfig,
    ParsedHotkey,
    parse_hotkey_string,
)
from src.dav.modules.remote_desktop.security_gate import SecurityAuditLog
from src.ui.qt_compat import QKeySequence, QObject, QShortcut, Qt, QTimer, Signal

try:
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
except ImportError:
    try:
        from PyQt6.QtNetwork import QLocalServer, QLocalSocket  # type: ignore
    except ImportError:
        QLocalServer = None  # type: ignore
        QLocalSocket = None  # type: ignore

logger = logging.getLogger("DAV.UI.HotkeyManager")

ALLOWED_CTL_COMMANDS = frozenset({
    "toggle-keyboard",
    "enable-keyboard",
    "disable-keyboard",
    "toggle-mouse",
    "enable-mouse",
    "disable-mouse",
    "revoke-all",
    "status",
})

PANIC_CTL_COOLDOWN_SEC = 3.0


def default_ctl_runtime_dir() -> Path:
    """Diretorio privado de runtime para token IPC (`$XDG_RUNTIME_DIR/dav` ou `%LOCALAPPDATA%\\DA-V\\runtime`)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "DA-V" / "runtime"
        return base
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_rt and Path(xdg_rt).is_dir() and not Path(xdg_rt).is_symlink():
        return Path(xdg_rt) / "dav"
    return Path.home() / ".local" / "share" / "dav" / "runtime"


def default_ctl_server_name() -> str:
    if sys.platform == "win32":
        user = re_alnum(os.environ.get("USERNAME") or "user")
        return f"dav_ctl_{user}"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"dav_ctl_{uid}"


def re_alnum(text: str) -> str:
    return "".join(ch for ch in str(text or "") if ch.isalnum())[:24] or "user"


def _ensure_secure_runtime_dir(rt_dir: Path) -> bool:
    """Cria/valida diretorio `0700` nao-symlink contra ataques de pre-criacao / symlink hijack."""
    try:
        if rt_dir.exists() and rt_dir.is_symlink():
            logger.warning(f"[IPC] Diretorio de runtime e symlink inseguro: {rt_dir}")
            return False
        rt_dir.mkdir(parents=True, exist_ok=True)
        if rt_dir.is_symlink():
            return False
        if sys.platform != "win32":
            os.chmod(rt_dir, 0o700)
            st = os.lstat(rt_dir)
            if stat.S_ISLNK(st.st_mode) or (st.st_mode & 0o077) != 0:
                return False
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                return False
        else:
            user = os.environ.get("USERNAME", "")
            if user:
                subprocess.run(
                    ["icacls", str(rt_dir), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    timeout=3,
                )
        return True
    except Exception as exc:
        logger.debug(f"[IPC] Falha ao preparar diretorio privado {rt_dir}: {exc}")
        return False


def compute_ctl_mac(secret_hex: str, cmd: str, ts: int, nonce: str) -> str:
    msg = f"DAV-CTL-V1|{cmd}|{int(ts)}|{nonce}".encode("utf-8")
    return hmac.new(secret_hex.encode("ascii"), msg, hashlib.sha256).hexdigest()


def build_wayland_niri_snippet() -> str:
    """Gera trecho pronto para compositores Wayland (Niri / Hyprland / Sway) chamando `dav --ctl`."""
    return (
        "# Niri (~/.config/niri/config.kdl) — binds {\n"
        '    Mod+Alt+F9  { spawn "dav" "--ctl" "toggle-keyboard"; }\n'
        '    Mod+Alt+F10 { spawn "dav" "--ctl" "toggle-mouse"; }\n'
        "# }\n"
        "# Hyprland (~/.config/hypr/hyprland.conf):\n"
        "#   bind = CTRL ALT, F9, exec, dav --ctl toggle-keyboard\n"
        "#   bind = CTRL ALT, F10, exec, dav --ctl toggle-mouse"
    )


def send_ctl_command(
    cmd: str,
    *,
    runtime_dir: Optional[Path] = None,
    server_name: Optional[str] = None,
    timeout_ms: int = 1500,
    secret_override: Optional[str] = None,
) -> Tuple[bool, Dict[str, object]]:
    """
    Cliente leve IPC (`--ctl`) que assina o comando com `HMAC-SHA256` e envia ao
    `DavControlIpcServer` da instancia ativa do DA-V (Named Pipe no Windows,
    AF_UNIX no Linux — sem necessidade de inicializar loop grafico Qt).
    """
    clean_cmd = str(cmd or "").strip().lower()
    if clean_cmd not in ALLOWED_CTL_COMMANDS:
        return False, {"ok": False, "error": f"Comando invalido: {clean_cmd}"}

    rt_dir = Path(runtime_dir) if runtime_dir is not None else default_ctl_runtime_dir()
    tok_path = rt_dir / "ctl.token"
    srv_name = str(server_name or "")
    full_name = ""
    secret_hex = str(secret_override or "")

    if tok_path.is_file() and not tok_path.is_symlink():
        try:
            tok_data = json.loads(tok_path.read_text(encoding="utf-8"))
            if not secret_hex:
                secret_hex = str(tok_data.get("secret") or "")
            if not srv_name:
                srv_name = str(tok_data.get("server_name") or default_ctl_server_name())
            full_name = str(tok_data.get("full_server_name") or "")
        except Exception as exc:
            return False, {"ok": False, "error": f"Falha ao ler token IPC: {exc}"}
    elif not secret_hex or not srv_name:
        return False, {"ok": False, "error": "Instancia ativa do DA-V nao encontrada (token ausente)"}

    if len(secret_hex) < 32:
        return False, {"ok": False, "error": "Token IPC invalido"}

    ts_now = int(time.time())
    nonce = secrets.token_hex(12)
    mac = compute_ctl_mac(secret_hex, clean_cmd, ts_now, nonce)
    payload = (json.dumps({"cmd": clean_cmd, "ts": ts_now, "nonce": nonce, "mac": mac}) + "\n").encode("utf-8")

    try:
        if sys.platform == "win32":
            pipe_path = full_name if full_name.startswith("\\\\.\\pipe\\") else f"\\\\.\\pipe\\{srv_name}"
            try:
                ctypes.windll.kernel32.WaitNamedPipeW(pipe_path, max(100, int(timeout_ms)))
            except Exception:
                pass
            with open(pipe_path, "r+b", buffering=0) as fh:
                fh.write(payload)
                raw = fh.readline().decode("utf-8", errors="replace").strip()
        else:
            sock_path = full_name or str(rt_dir / f"{srv_name}.sock")
            if not os.path.exists(sock_path) and os.path.exists(f"/tmp/{srv_name}"):
                sock_path = f"/tmp/{srv_name}"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as usock:
                usock.settimeout(max(0.2, float(timeout_ms) / 1000.0))
                usock.connect(sock_path)
                usock.sendall(payload)
                chunks: List[bytes] = []
                while True:
                    data = usock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                    if b"\n" in data:
                        break
                raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return False, {"ok": False, "error": "Resposta IPC vazia"}
        resp = json.loads(raw)
        return bool(resp.get("ok", False)), resp
    except Exception as exc:
        return False, {"ok": False, "error": str(exc)}


class DavControlIpcServer(QObject):
    """
    Servidor IPC local autenticado via `QLocalServer` com `UserAccessOption` + `HMAC-SHA256`.
    Aceita comandos `--ctl` somente do usuario autenticado com acesso ao token `0600`.
    """

    def __init__(
        self,
        on_command: Callable[[str], Dict[str, object]],
        *,
        runtime_dir: Optional[Path] = None,
        server_name: Optional[str] = None,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self._on_command = on_command
        self._rt_dir = Path(runtime_dir) if runtime_dir is not None else default_ctl_runtime_dir()
        self._server_name = str(server_name or default_ctl_server_name())
        self._token_path = self._rt_dir / "ctl.token"
        self._secret_hex = secrets.token_hex(32)
        self._server: Optional[Any] = None
        self._seen_nonces: Deque[str] = collections.deque(maxlen=64)
        self._seen_set = set()
        self._active_conns: set = set()
        self._last_panic_mono: float = 0.0

    @property
    def is_listening(self) -> bool:
        return bool(self._server is not None and self._server.isListening())

    @property
    def server_name(self) -> str:
        return self._server_name

    @property
    def runtime_dir(self) -> Path:
        return self._rt_dir

    def notify_panic_triggered(self) -> None:
        self._last_panic_mono = time.monotonic()

    def start(self) -> bool:
        if QLocalServer is None:
            return False
        if not _ensure_secure_runtime_dir(self._rt_dir):
            return False

        srv = QLocalServer(self)
        # Verificado via Context7 (Qt for Python 6): chamar setSocketOptions ANTES de listen()
        try:
            srv.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        except Exception as exc:
            logger.debug(f"[IPC] Falha ao configurar UserAccessOption: {exc}")

        listen_target = self._server_name
        if sys.platform != "win32" and "/" not in listen_target:
            cand_sock = str(self._rt_dir / f"{listen_target}.sock")
            if len(cand_sock.encode("utf-8")) < 96:
                listen_target = cand_sock

        try:
            QLocalServer.removeServer(listen_target)
        except Exception:
            pass

        if not srv.listen(listen_target):
            logger.warning(f"[IPC] Falha ao escutar canal {listen_target}: {srv.errorString()}")
            return False

        # Grava token efemero atomicamente com permissao 0600
        tok_bytes = json.dumps(
            {
                "server_name": self._server_name,
                "full_server_name": srv.fullServerName(),
                "secret": self._secret_hex,
                "pid": os.getpid(),
            }
        ).encode("utf-8")
        fd, tmp_p = tempfile.mkstemp(prefix=".dav_ctl_", dir=str(self._rt_dir))
        try:
            if sys.platform != "win32":
                try:
                    os.chmod(tmp_p, 0o600)
                except OSError:
                    pass
            with os.fdopen(fd, "wb") as fh:
                fh.write(tok_bytes)
            os.replace(tmp_p, self._token_path)
            if sys.platform != "win32":
                try:
                    os.chmod(self._token_path, 0o600)
                except OSError:
                    pass
        finally:
            if os.path.exists(tmp_p):
                try:
                    os.unlink(tmp_p)
                except OSError:
                    pass

        srv.newConnection.connect(self._handle_new_connection)
        self._server = srv
        return True

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None
        try:
            if self._token_path.is_file() and not self._token_path.is_symlink():
                self._token_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _handle_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            conn = self._server.nextPendingConnection()
            if conn is None:
                break
            self._active_conns.add(conn)
            conn.readyRead.connect(lambda c=conn: self._process_socket_data(c))
            conn.disconnected.connect(lambda c=conn: self._cleanup_conn(c))
            # Em Windows Named Pipes, o cliente local ja escreveu o payload de ~150B;
            # waitForReadyRead(25) dispara o sinal readyRead ou disponibiliza bytes sem dupla execucao.
            if conn.bytesAvailable() > 0:
                self._process_socket_data(conn)
            elif conn.waitForReadyRead(25):
                if conn in self._active_conns and conn.bytesAvailable() > 0:
                    self._process_socket_data(conn)
            else:
                QTimer.singleShot(2000, lambda c=conn: self._cleanup_conn(c, force_close=True))

    def _cleanup_conn(self, conn, *, force_close: bool = False) -> None:
        if conn not in self._active_conns:
            return
        self._active_conns.discard(conn)
        if force_close:
            try:
                conn.disconnectFromServer()
                conn.close()
            except Exception:
                pass
        try:
            conn.deleteLater()
        except Exception:
            pass

    def _process_socket_data(self, conn) -> None:
        if conn not in self._active_conns:
            return
        try:
            raw = bytes(conn.readAll()).decode("utf-8", errors="replace").strip()
            if not raw:
                return
            if len(raw) > 4096:
                self._reply_and_close(conn, {"ok": False, "error": "Payload invalido"})
                return
            req = json.loads(raw)
            if not isinstance(req, dict):
                self._reply_and_close(conn, {"ok": False, "error": "JSON invalido"})
                return
            cmd = str(req.get("cmd") or "").strip().lower()
            ts = int(req.get("ts") or 0)
            nonce = str(req.get("nonce") or "").strip()
            mac = str(req.get("mac") or "").strip().lower()

            if cmd not in ALLOWED_CTL_COMMANDS:
                self._reply_and_close(conn, {"ok": False, "error": "Comando nao permitido"})
                return
            if abs(int(time.time()) - ts) > 15 or not nonce or len(nonce) > 64:
                SecurityAuditLog.record("ipc_ctl_rejected", {"cmd": cmd, "reason": "stale_or_bad_nonce"})
                self._reply_and_close(conn, {"ok": False, "error": "Timestamp ou nonce invalido"})
                return
            if nonce in self._seen_set:
                SecurityAuditLog.record("ipc_ctl_rejected", {"cmd": cmd, "reason": "replay"})
                self._reply_and_close(conn, {"ok": False, "error": "Replay detectado"})
                return

            expected = compute_ctl_mac(self._secret_hex, cmd, ts, nonce)
            if not hmac.compare_digest(mac, expected):
                SecurityAuditLog.record("ipc_ctl_rejected", {"cmd": cmd, "reason": "invalid_hmac"})
                self._reply_and_close(conn, {"ok": False, "error": "Assinatura HMAC invalida"})
                return

            if len(self._seen_nonces) == self._seen_nonces.maxlen:
                old = self._seen_nonces.popleft()
                self._seen_set.discard(old)
            self._seen_nonces.append(nonce)
            self._seen_set.add(nonce)

            # Protecao pos-Panic Switch: bloqueia reativacao por 3.0 s
            if (
                cmd in ("toggle-keyboard", "enable-keyboard", "toggle-mouse", "enable-mouse")
                and self._last_panic_mono > 0.0
                and (time.monotonic() - self._last_panic_mono) < PANIC_CTL_COOLDOWN_SEC
            ):
                SecurityAuditLog.record("ipc_ctl_blocked_panic_cooldown", {"cmd": cmd})
                self._reply_and_close(conn, {"ok": False, "error": "Bloqueado durante cooldown pos-Panic Switch"})
                return

            res = self._on_command(cmd)
            SecurityAuditLog.record("ipc_ctl_executed", {"cmd": cmd, "ok": bool(res.get("ok", True))})
            self._reply_and_close(conn, res)
        except Exception as exc:
            self._reply_and_close(conn, {"ok": False, "error": str(exc)})

    def _reply_and_close(self, conn, payload: Dict[str, object]) -> None:
        self._active_conns.discard(conn)
        try:
            conn.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            conn.flush()
            if conn.bytesToWrite() > 0:
                conn.waitForBytesWritten(300)
            conn.disconnectFromServer()
        except Exception:
            pass


class Win32HotkeyThread(threading.Thread):
    """
    Thread daemon Win32 com `RegisterHotKey` + `GetMessageW` bloqueante (0.00% CPU ocioso).
    Nao intercepta a fila de mensagens da `QApplication` (zero overhead de GIL em 60-120 FPS).
    """

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012

    def __init__(
        self,
        bindings: Dict[int, ParsedHotkey],
        on_triggered: Callable[[int], None],
    ):
        super().__init__(daemon=True, name="DAV-Win32-Hotkeys")
        self._bindings = dict(bindings)
        self._on_triggered = on_triggered
        self._thread_id: int = 0
        self._ready = threading.Event()
        self.registered_ids: List[int] = []
        self.conflict_ids: List[int] = []

    def run(self) -> None:
        if sys.platform != "win32":
            self._ready.set()
            return
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())

        # Garante criacao da fila de mensagens da thread antes do RegisterHotKey
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        for hk_id, parsed in self._bindings.items():
            ok = user32.RegisterHotKey(
                None,
                int(hk_id),
                int(parsed.win_mods | WIN_MOD_NOREPEAT),
                int(parsed.win_vk),
            )
            if ok:
                self.registered_ids.append(int(hk_id))
            else:
                self.conflict_ids.append(int(hk_id))

        self._ready.set()
        if not self.registered_ids:
            return

        try:
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == self.WM_HOTKEY:
                    try:
                        self._on_triggered(int(msg.wParam))
                    except Exception:
                        pass
        finally:
            for hk_id in self.registered_ids:
                try:
                    user32.UnregisterHotKey(None, int(hk_id))
                except Exception:
                    pass

    def wait_ready(self, timeout: float = 1.0) -> None:
        self._ready.wait(timeout=timeout)

    def stop(self) -> None:
        if sys.platform == "win32" and self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, self.WM_QUIT, 0, 0)
            except Exception:
                pass
        if self.is_alive():
            self.join(timeout=0.5)


class X11HotkeyThread(threading.Thread):
    """
    Thread daemon X11 com conexao `XOpenDisplay(None)` dedicada, `XSetErrorHandler` nao-fatal
    (protege contra crash `BadAccess` quando outro app ja ocupou o atalho) e `select()` 0% CPU.
    """

    KEY_PRESS = 2
    LOCK_MASK = 1 << 1   # CapsLock
    MOD2_MASK = 1 << 4   # NumLock
    GRAB_MODE_ASYNC = 1

    def __init__(
        self,
        bindings: Dict[int, ParsedHotkey],
        on_triggered: Callable[[int], None],
    ):
        super().__init__(daemon=True, name="DAV-X11-Hotkeys")
        self._bindings = dict(bindings)
        self._on_triggered = on_triggered
        self._ready = threading.Event()
        self._stop_evt = threading.Event()
        self._pipe_r, self._pipe_w = os.pipe()
        self.registered_ids: List[int] = []
        self.conflict_ids: List[int] = []

    def run(self) -> None:
        if sys.platform == "win32" or not os.environ.get("DISPLAY"):
            self._ready.set()
            return

        try:
            x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
        except OSError:
            self._ready.set()
            return

        err_flag = {"bad_access": False}
        ERR_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

        def _nonfatal_err_handler(_dpy, _err):
            err_flag["bad_access"] = True
            return 0

        cb_ref = ERR_CB(_nonfatal_err_handler)
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_uint
        x11.XGrabKey.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        x11.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
        x11.XConnectionNumber.argtypes = [ctypes.c_void_p]
        x11.XConnectionNumber.restype = ctypes.c_int
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XPending.restype = ctypes.c_int
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XSetErrorHandler.argtypes = [ERR_CB]
        x11.XSetErrorHandler.restype = ctypes.c_void_p

        dpy = x11.XOpenDisplay(None)
        if not dpy:
            self._ready.set()
            return

        x11.XSetErrorHandler(cb_ref)
        root = x11.XDefaultRootWindow(dpy)
        grabbed: List[Tuple[int, int, int]] = []  # (hk_id, keycode, base_mods)
        extra_masks = (0, self.LOCK_MASK, self.MOD2_MASK, self.LOCK_MASK | self.MOD2_MASK)

        for hk_id, parsed in self._bindings.items():
            kc = int(x11.XKeysymToKeycode(dpy, int(parsed.x11_keysym)))
            if kc <= 0:
                self.conflict_ids.append(int(hk_id))
                continue
            err_flag["bad_access"] = False
            for em in extra_masks:
                x11.XGrabKey(
                    dpy, kc, int(parsed.x11_mods | em), root, 0,
                    self.GRAB_MODE_ASYNC, self.GRAB_MODE_ASYNC,
                )
            x11.XSync(dpy, 0)
            if err_flag["bad_access"]:
                self.conflict_ids.append(int(hk_id))
            else:
                self.registered_ids.append(int(hk_id))
                grabbed.append((int(hk_id), kc, int(parsed.x11_mods)))

        self._ready.set()
        if not grabbed:
            x11.XCloseDisplay(dpy)
            return

        # XKeyEvent layout em x86_64: type(int @0), ..., state(uint @80), keycode(uint @84)
        class _XKeyEvent(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_int),
                ("serial", ctypes.c_ulong),
                ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p),
                ("window", ctypes.c_ulong),
                ("root", ctypes.c_ulong),
                ("subwindow", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("x", ctypes.c_int),
                ("y", ctypes.c_int),
                ("x_root", ctypes.c_int),
                ("y_root", ctypes.c_int),
                ("state", ctypes.c_uint),
                ("keycode", ctypes.c_uint),
                ("same_screen", ctypes.c_int),
                ("_pad", ctypes.c_byte * 128),
            ]

        xfd = int(x11.XConnectionNumber(dpy))
        clean_mask = ~(self.LOCK_MASK | self.MOD2_MASK) & 0xFFFF
        ev = _XKeyEvent()

        try:
            while not self._stop_evt.is_set():
                rlist, _, _ = select.select([xfd, self._pipe_r], [], [], 1.0)
                if self._pipe_r in rlist or self._stop_evt.is_set():
                    break
                if xfd in rlist:
                    while x11.XPending(dpy) > 0:
                        x11.XNextEvent(dpy, ctypes.byref(ev))
                        if ev.type == self.KEY_PRESS:
                            st = int(ev.state) & clean_mask
                            kc = int(ev.keycode)
                            for hk_id, g_kc, g_mods in grabbed:
                                if g_kc == kc and (st & g_mods) == g_mods:
                                    try:
                                        self._on_triggered(hk_id)
                                    except Exception:
                                        pass
                                    break
        finally:
            for _, kc, g_mods in grabbed:
                for em in extra_masks:
                    try:
                        x11.XUngrabKey(dpy, kc, int(g_mods | em), root)
                    except Exception:
                        pass
            x11.XSync(dpy, 0)
            x11.XCloseDisplay(dpy)

    def wait_ready(self, timeout: float = 1.0) -> None:
        self._ready.wait(timeout=timeout)

    def stop(self) -> None:
        self._stop_evt.set()
        try:
            os.write(self._pipe_w, b"x")
        except OSError:
            pass
        if self.is_alive():
            self.join(timeout=0.5)
        for fd in (self._pipe_r, self._pipe_w):
            try:
                os.close(fd)
            except OSError:
                pass


class DavHotkeyManager(QObject):
    """
    Orquestra atalhos locais (`QShortcut ApplicationShortcut`), atalhos globais 0% CPU
    (Win32 `RegisterHotKey` / Linux X11 `XGrabKey`) e IPC local autenticado (`--ctl`).
    """

    host_keyboard_toggled = Signal()
    host_mouse_toggled = Signal()
    viewer_keyboard_toggled = Signal()
    viewer_mouse_toggled = Signal()

    ID_HOST_KB = 1001
    ID_HOST_MS = 1002

    def __init__(
        self,
        parent_window,
        config: HotkeyConfig,
        on_ctl_command: Optional[Callable[[str], Dict[str, object]]] = None,
        enable_ipc: bool = True,
        enable_os_global: bool = True,
        ipc_runtime_dir: Optional[Path] = None,
        ipc_server_name: Optional[str] = None,
    ):
        super().__init__(parent_window)
        self._window = parent_window
        self._config = config
        self._enable_os_global = bool(enable_os_global)
        self._shortcuts: List[QShortcut] = []
        self._win_thread: Optional[Win32HotkeyThread] = None
        self._x11_thread: Optional[X11HotkeyThread] = None
        self._ipc_server: Optional[DavControlIpcServer] = None
        self._backend_status = "Atalhos locais Qt ativos"
        self._last_fire_mono: Dict[int, float] = {}

        if enable_ipc and on_ctl_command is not None:
            self._ipc_server = DavControlIpcServer(
                on_command=on_ctl_command,
                runtime_dir=ipc_runtime_dir,
                server_name=ipc_server_name,
                parent=self,
            )
            self._ipc_server.start()

        self.apply_config(config)

    @property
    def config(self) -> HotkeyConfig:
        return self._config

    @property
    def ipc_server(self) -> Optional[DavControlIpcServer]:
        return self._ipc_server

    def backend_status_text(self) -> str:
        return self._backend_status

    def notify_panic_triggered(self) -> None:
        if self._ipc_server is not None:
            self._ipc_server.notify_panic_triggered()

    def _clear_local_shortcuts(self) -> None:
        for sc in self._shortcuts:
            try:
                sc.setEnabled(False)
                sc.deleteLater()
            except Exception:
                pass
        self._shortcuts.clear()

    def _stop_global_threads(self) -> None:
        if self._win_thread is not None:
            self._win_thread.stop()
            self._win_thread = None
        if self._x11_thread is not None:
            self._x11_thread.stop()
            self._x11_thread = None

    def _on_global_id_triggered(self, hk_id: int) -> None:
        # Debounce 150 ms evita disparo duplo quando a janela tambem esta focada
        now = time.monotonic()
        if (now - self._last_fire_mono.get(hk_id, 0.0)) < 0.15:
            return
        self._last_fire_mono[hk_id] = now
        if hk_id == self.ID_HOST_KB:
            self.host_keyboard_toggled.emit()
        elif hk_id == self.ID_HOST_MS:
            self.host_mouse_toggled.emit()

    def _on_local_host_trigger(self, hk_id: int) -> None:
        now = time.monotonic()
        if (now - self._last_fire_mono.get(hk_id, 0.0)) < 0.15:
            return
        self._last_fire_mono[hk_id] = now
        if hk_id == self.ID_HOST_KB:
            self.host_keyboard_toggled.emit()
        elif hk_id == self.ID_HOST_MS:
            self.host_mouse_toggled.emit()

    def apply_config(self, cfg: HotkeyConfig) -> str:
        self._config = cfg
        self._clear_local_shortcuts()
        self._stop_global_threads()

        # 1. Camada local (QShortcut ApplicationShortcut) — funciona em qualquer SO/compositor
        for seq_str, slot in (
            (cfg.host_toggle_keyboard, lambda: self._on_local_host_trigger(self.ID_HOST_KB)),
            (cfg.host_toggle_mouse, lambda: self._on_local_host_trigger(self.ID_HOST_MS)),
            (cfg.viewer_toggle_keyboard, self.viewer_keyboard_toggled.emit),
            (cfg.viewer_toggle_mouse, self.viewer_mouse_toggled.emit),
        ):
            if not seq_str:
                continue
            sc = QShortcut(QKeySequence(seq_str), self._window)
            sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            sc.activated.connect(slot)
            self._shortcuts.append(sc)

        ipc_tag = " + IPC --ctl (HMAC)" if (self._ipc_server and self._ipc_server.is_listening) else ""
        if not cfg.global_hotkeys_enabled or not self._enable_os_global or os.environ.get("DAV_HEADLESS_SYNTHETIC") == "1":
            self._backend_status = f"Somente foco local (Qt ApplicationShortcut){ipc_tag}"
            return self._backend_status

        global_bindings: Dict[int, ParsedHotkey] = {}
        pk_kb = parse_hotkey_string(cfg.host_toggle_keyboard)
        if pk_kb is not None:
            global_bindings[self.ID_HOST_KB] = pk_kb
        pk_ms = parse_hotkey_string(cfg.host_toggle_mouse)
        if pk_ms is not None:
            global_bindings[self.ID_HOST_MS] = pk_ms

        if not global_bindings:
            self._backend_status = f"Nenhum atalho global de Host definido{ipc_tag}"
            return self._backend_status

        if sys.platform == "win32":
            th = Win32HotkeyThread(global_bindings, self._on_global_id_triggered)
            th.start()
            th.wait_ready(timeout=1.0)
            self._win_thread = th
            if th.conflict_ids:
                self._backend_status = (
                    f"Windows RegisterHotKey parcial ({len(th.registered_ids)} ativo(s), "
                    f"{len(th.conflict_ids)} em conflito com outro app){ipc_tag}"
                )
            else:
                self._backend_status = f"Windows RegisterHotKey ativo (thread 0% CPU){ipc_tag}"
            return self._backend_status

        session_type = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
        is_wayland = session_type == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))
        if not is_wayland and os.environ.get("DISPLAY"):
            th_x = X11HotkeyThread(global_bindings, self._on_global_id_triggered)
            th_x.start()
            th_x.wait_ready(timeout=1.0)
            self._x11_thread = th_x
            if th_x.conflict_ids:
                self._backend_status = (
                    f"Linux X11 XGrabKey parcial ({len(th_x.registered_ids)} ativo(s), "
                    f"{len(th_x.conflict_ids)} ocupado(s)){ipc_tag}"
                )
            else:
                self._backend_status = f"Linux X11 XGrabKey ativo (thread dedicada 0% CPU){ipc_tag}"
            return self._backend_status

        self._backend_status = (
            f"Linux Wayland: foco local ativo + canal IPC --ctl autenticado para atalhos do compositor{ipc_tag}"
        )
        return self._backend_status

    def shutdown(self) -> None:
        self._clear_local_shortcuts()
        self._stop_global_threads()
        if self._ipc_server is not None:
            self._ipc_server.stop()
            self._ipc_server = None
