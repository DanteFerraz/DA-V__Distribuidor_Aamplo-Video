#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Capturador Nativo Wayland via XDG Desktop Portal + PipeWire + GStreamer — DA-V v4.6
Autor: Dante Ferraz (MonoTech)

Resolve o isolamento de tela preta do XWayland em sessoes modernas Linux (Ubuntu GNOME,
KDE Plasma, Fedora, Hyprland/Sway). Utiliza o Python de sistema (/usr/bin/python3) com
ambiente desacoplado do PyInstaller (_MEIPASS) para negociar a sessao ScreenCast via DBus,
extrair o descritor de arquivo Unix do PipeWire e alimentar um pipeline GStreamer de
baixa latencia com leitura assincrona em double-buffer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Optional

import numpy as np

from src.dav.kernel.linux_platform import (
    build_wayland_dependency_hint,
    detect_linux_desktop_env,
    detect_linux_distro,
)

_PORTAL_HELPER_CODE = r'''
import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid

import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

width = int(sys.argv[1])
height = int(sys.argv[2])
fps = int(sys.argv[3])
enable_rd = (len(sys.argv) > 4 and sys.argv[4] == "1")
restore_file = sys.argv[5] if len(sys.argv) > 5 else ""

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
unique_sender = bus.get_unique_name().lstrip(":").replace(".", "_")


def _load_restore_tokens(path: str) -> dict:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_restore_tokens(path: str, tokens: dict) -> None:
    if not path:
        return
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix="dav_wt_", suffix=".json", dir=parent or ".")
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(tokens, fh, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
    except Exception:
        pass


_desk_key = (os.environ.get("XDG_CURRENT_DESKTOP") or "wayland").strip().lower().split(":")[0] or "wayland"
_tokens = _load_restore_tokens(restore_file)
_rd_key = f"{_desk_key}:remotedesktop"
_sc_key = f"{_desk_key}:screencast"


def portal_request(iface_name: str, method_name: str, params: GLib.Variant, token: str, timeout_s: int = 90):
    req_path = f"/org/freedesktop/portal/desktop/request/{unique_sender}/{token}"
    loop = GLib.MainLoop()
    outcome = {"code": 2, "results": {}}

    def _on_response(_conn, _sender, _path, _iface, _sig, sig_params, _user_data):
        code, results = sig_params.unpack()
        outcome["code"] = int(code)
        outcome["results"] = results
        if loop.is_running():
            loop.quit()

    sub_id = bus.signal_subscribe(
        "org.freedesktop.portal.Desktop",
        "org.freedesktop.portal.Request",
        "Response",
        req_path,
        None,
        Gio.DBusSignalFlags.NONE,
        _on_response,
        None,
    )

    def _on_timeout():
        if loop.is_running():
            loop.quit()
        return False

    timer_id = GLib.timeout_add_seconds(timeout_s, _on_timeout)
    try:
        bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            iface_name,
            method_name,
            params,
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE,
            15000,
            None,
        )
        loop.run()
    finally:
        GLib.source_remove(timer_id)
        bus.signal_unsubscribe(sub_id)

    if outcome["code"] != 0:
        raise RuntimeError(f"Portal {iface_name}.{method_name} recusado ou expirado (code={outcome['code']})")
    return outcome["results"]


def _close_portal_session(sess_handle: str | None) -> None:
    if not sess_handle:
        return
    try:
        bus.call_sync(
            "org.freedesktop.portal.Desktop",
            sess_handle,
            "org.freedesktop.portal.Session",
            "Close",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
    except Exception:
        pass


def _select_sources_with_fallback(sess_handle: str, use_persist: bool = False, restore_tok: str = "") -> None:
    cursor_candidates = (2, 1, None)
    last_exc = None
    for cm in cursor_candidates:
        tok_src = f"dav_{uuid.uuid4().hex[:10]}"
        opts = {
            "handle_token": GLib.Variant("s", tok_src),
            "types": GLib.Variant("u", 3),
            "multiple": GLib.Variant("b", False),
        }
        if cm is not None:
            opts["cursor_mode"] = GLib.Variant("u", cm)
        if use_persist:
            opts["persist_mode"] = GLib.Variant("u", 2)
            if restore_tok:
                opts["restore_token"] = GLib.Variant("s", restore_tok)
        try:
            portal_request(SC_IFACE, "SelectSources", GLib.Variant("(oa{sv})", (sess_handle, opts)), tok_src, timeout_s=30)
            return
        except Exception as exc:
            last_exc = exc
            if use_persist and "code=" not in str(exc):
                # Fallback se o portal local nao aceitar persist_mode em SelectSources
                opts.pop("restore_token", None)
                opts.pop("persist_mode", None)
                tok_src_f = f"dav_{uuid.uuid4().hex[:10]}"
                opts["handle_token"] = GLib.Variant("s", tok_src_f)
                try:
                    portal_request(SC_IFACE, "SelectSources", GLib.Variant("(oa{sv})", (sess_handle, opts)), tok_src_f, timeout_s=30)
                    return
                except Exception as exc2:
                    last_exc = exc2
    if last_exc is not None:
        raise last_exc


SC_IFACE = "org.freedesktop.portal.ScreenCast"
RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
rd_active = False
session_handle = None
res_start = None


def _run_rd_attempt(use_restore_token: bool) -> tuple:
    tok_r1 = f"dav_{uuid.uuid4().hex[:10]}"
    sess_r = f"dav_rd_{uuid.uuid4().hex[:10]}"
    res_c = portal_request(
        RD_IFACE,
        "CreateSession",
        GLib.Variant(
            "(a{sv})",
            ({
                "handle_token": GLib.Variant("s", tok_r1),
                "session_handle_token": GLib.Variant("s", sess_r),
            },),
        ),
        tok_r1,
        timeout_s=15,
    )
    sh = res_c["session_handle"]
    try:
        tok_dev = f"dav_{uuid.uuid4().hex[:10]}"
        dev_opts = {
            "handle_token": GLib.Variant("s", tok_dev),
            "types": GLib.Variant("u", 3),  # 1=Keyboard | 2=Pointer
            "persist_mode": GLib.Variant("u", 2),
        }
        saved_tok = _tokens.get(_rd_key, "") if use_restore_token else ""
        if saved_tok:
            dev_opts["restore_token"] = GLib.Variant("s", saved_tok)
        try:
            portal_request(RD_IFACE, "SelectDevices", GLib.Variant("(oa{sv})", (sh, dev_opts)), tok_dev, timeout_s=20)
        except Exception:
            if "restore_token" in dev_opts or "persist_mode" in dev_opts:
                dev_opts.pop("restore_token", None)
                dev_opts.pop("persist_mode", None)
                tok_dev2 = f"dav_{uuid.uuid4().hex[:10]}"
                dev_opts["handle_token"] = GLib.Variant("s", tok_dev2)
                portal_request(RD_IFACE, "SelectDevices", GLib.Variant("(oa{sv})", (sh, dev_opts)), tok_dev2, timeout_s=20)
            else:
                raise

        _select_sources_with_fallback(sh, use_persist=False)

        tok_st = f"dav_{uuid.uuid4().hex[:10]}"
        rs = portal_request(
            RD_IFACE,
            "Start",
            GLib.Variant("(osa{sv})", (sh, "", {"handle_token": GLib.Variant("s", tok_st)})),
            tok_st,
            timeout_s=120,
        )
        return sh, rs
    except Exception:
        _close_portal_session(sh)
        raise


if enable_rd:
    try:
        saved_rd = str(_tokens.get(_rd_key, "") or "")
        try:
            session_handle, res_start = _run_rd_attempt(use_restore_token=bool(saved_rd))
        except Exception:
            if saved_rd:
                _tokens.pop(_rd_key, None)
                _save_restore_tokens(restore_file, _tokens)
                session_handle, res_start = _run_rd_attempt(use_restore_token=False)
            else:
                raise
        new_rd_tok = res_start.get("restore_token")
        if new_rd_tok and str(new_rd_tok) != _tokens.get(_rd_key):
            _tokens[_rd_key] = str(new_rd_tok)
            _save_restore_tokens(restore_file, _tokens)
        rd_active = True
    except Exception as rd_err:
        sys.stderr.write(f"[Portal-Wayland] RemoteDesktop indisponivel ({rd_err}); usando ScreenCast puro.\n")
        sys.stderr.flush()
        session_handle = None
        res_start = None
        rd_active = False


def _run_sc_attempt(use_restore_token: bool) -> tuple:
    tok1 = f"dav_{uuid.uuid4().hex[:10]}"
    sess_tok = f"dav_sess_{uuid.uuid4().hex[:10]}"
    res_create = portal_request(
        SC_IFACE,
        "CreateSession",
        GLib.Variant(
            "(a{sv})",
            ({
                "handle_token": GLib.Variant("s", tok1),
                "session_handle_token": GLib.Variant("s", sess_tok),
            },),
        ),
        tok1,
        timeout_s=15,
    )
    sh = res_create["session_handle"]
    try:
        saved_tok = str(_tokens.get(_sc_key, "") or "") if use_restore_token else ""
        _select_sources_with_fallback(sh, use_persist=True, restore_tok=saved_tok)
        tok3 = f"dav_{uuid.uuid4().hex[:10]}"
        rs = portal_request(
            SC_IFACE,
            "Start",
            GLib.Variant(
                "(osa{sv})",
                (sh, "", {"handle_token": GLib.Variant("s", tok3)}),
            ),
            tok3,
            timeout_s=120,
        )
        return sh, rs
    except Exception:
        _close_portal_session(sh)
        raise


if not rd_active:
    saved_sc = str(_tokens.get(_sc_key, "") or "")
    try:
        session_handle, res_start = _run_sc_attempt(use_restore_token=bool(saved_sc))
    except Exception:
        if saved_sc:
            _tokens.pop(_sc_key, None)
            _save_restore_tokens(restore_file, _tokens)
            session_handle, res_start = _run_sc_attempt(use_restore_token=False)
        else:
            raise
    new_sc_tok = res_start.get("restore_token")
    if new_sc_tok and str(new_sc_tok) != _tokens.get(_sc_key):
        _tokens[_sc_key] = str(new_sc_tok)
        _save_restore_tokens(restore_file, _tokens)

streams = res_start.get("streams", [])
if not streams:
    raise RuntimeError("Nenhum stream retornado pelo XDG Desktop Portal.")
node_id = int(streams[0][0])

if rd_active:
    def _stdin_input_bridge():
        for raw_ln in sys.stdin:
            parts = raw_ln.strip().split()
            if not parts:
                continue
            op = parts[0]
            try:
                if op == "M_ABS" and len(parts) >= 3:
                    bus.call_sync(
                        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                        RD_IFACE, "NotifyPointerMotionAbsolute",
                        GLib.Variant("(oa{sv}udd)", (session_handle, {}, node_id, float(parts[1]), float(parts[2]))),
                        None, Gio.DBusCallFlags.NONE, 2000, None,
                    )
                elif op == "M_REL" and len(parts) >= 3:
                    bus.call_sync(
                        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                        RD_IFACE, "NotifyPointerMotion",
                        GLib.Variant("(oa{sv}dd)", (session_handle, {}, float(parts[1]), float(parts[2]))),
                        None, Gio.DBusCallFlags.NONE, 2000, None,
                    )
                elif op == "BTN" and len(parts) >= 3:
                    bus.call_sync(
                        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                        RD_IFACE, "NotifyPointerButton",
                        GLib.Variant("(oa{sv}iu)", (session_handle, {}, int(parts[1]), int(parts[2]))),
                        None, Gio.DBusCallFlags.NONE, 2000, None,
                    )
                elif op == "WHEEL" and len(parts) >= 3:
                    bus.call_sync(
                        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                        RD_IFACE, "NotifyPointerAxisDiscrete",
                        GLib.Variant("(oa{sv}ui)", (session_handle, {}, int(parts[1]), int(parts[2]))),
                        None, Gio.DBusCallFlags.NONE, 2000, None,
                    )
                elif op == "KEY" and len(parts) >= 3:
                    bus.call_sync(
                        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                        RD_IFACE, "NotifyKeyboardKeycode",
                        GLib.Variant("(oa{sv}iu)", (session_handle, {}, int(parts[1]), int(parts[2]))),
                        None, Gio.DBusCallFlags.NONE, 2000, None,
                    )
                elif op == "KSYM" and len(parts) >= 3:
                    bus.call_sync(
                        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                        RD_IFACE, "NotifyKeyboardKeysym",
                        GLib.Variant("(oa{sv}iu)", (session_handle, {}, int(parts[1]), int(parts[2]))),
                        None, Gio.DBusCallFlags.NONE, 2000, None,
                    )
            except Exception:
                pass

    threading.Thread(target=_stdin_input_bridge, daemon=True).start()

fd_reply, fd_list = bus.call_with_unix_fd_list_sync(
    "org.freedesktop.portal.Desktop",
    "/org/freedesktop/portal/desktop",
    "org.freedesktop.portal.ScreenCast",
    "OpenPipeWireRemote",
    GLib.Variant("(oa{sv})", (session_handle, {})),
    GLib.VariantType.new("(h)"),
    Gio.DBusCallFlags.NONE,
    15000,
    None,
    None,
)
fd_idx = int(fd_reply.unpack()[0])
pw_fd = fd_list.get(fd_idx)
os.set_inheritable(pw_fd, True)

sys.stderr.write(f"[Portal-Wayland] Stream PipeWire autorizado (node={node_id}, fd={pw_fd}, {width}x{height}@{fps}).\n")
sys.stderr.flush()

gst_cmd = [
    "gst-launch-1.0",
    "-q",
    "pipewiresrc",
    f"fd={pw_fd}",
    f"path={node_id}",
    "do-timestamp=true",
    "keepalive-time=1000",
    "resend-last=true",
    "!",
    "videoconvert",
    "!",
    "videoscale",
    "method=0",
    "!",
    "videorate",
    "drop-only=true",
    f"max-rate={fps}",
    "!",
    f"video/x-raw,format=BGRx,width={width},height={height}",
    "!",
    "fdsink",
    "fd=1",
    "sync=false",
]
proc = subprocess.Popen(
    gst_cmd,
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout.buffer,
    stderr=sys.stderr.buffer,
    pass_fds=(pw_fd,),
    close_fds=True,
)
os.close(pw_fd)
sys.exit(proc.wait())
'''


def is_wayland_session() -> bool:
    """Detecta se o processo esta rodando sob um compositor Wayland ativo."""
    if sys.platform == "win32":
        return False
    xdg_type = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    wayland_disp = os.environ.get("WAYLAND_DISPLAY", "").strip()
    return xdg_type == "wayland" or bool(wayland_disp)


def _build_clean_host_env() -> dict:
    """
    Remove variaveis injetadas pelo PyInstaller (_MEIPASS) ou virtualenv para que
    binarios nativos do sistema (/usr/bin/python3 e gst-launch-1.0) usem as bibliotecas
    GObject/PipeWire/GStreamer originais da distribuicao Linux.
    """
    env = dict(os.environ)
    for k in ("PYTHONHOME", "PYTHONPATH", "PYINSTALLER_RESET_ENVIRONMENT"):
        env.pop(k, None)

    if "LD_LIBRARY_PATH_ORIG" in env:
        orig = env["LD_LIBRARY_PATH_ORIG"]
        if orig:
            env["LD_LIBRARY_PATH"] = orig
        else:
            env.pop("LD_LIBRARY_PATH", None)
    elif "LD_LIBRARY_PATH" in env:
        clean_parts = [
            p for p in env["LD_LIBRARY_PATH"].split(os.pathsep)
            if p and "_MEI" not in p and "_internal" not in p
        ]
        if clean_parts:
            env["LD_LIBRARY_PATH"] = os.pathsep.join(clean_parts)
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


class WaylandPortalCapturer:
    """
    Leitor assincrono de quadros BGRx via XDG Desktop Portal + PipeWire + GStreamer.
    Mantem o ultimo quadro valido em double-buffer para alimentar o loop de 60 FPS
    sem bloqueio mesmo quando o compositor Wayland nao emite danos em tela parada.
    """

    def __init__(self, width: int, height: int, fps: int = 60, enable_remote_desktop: bool = True):
        self.width = int(width)
        self.height = int(height)
        self.fps = max(1, int(fps))
        self.enable_remote_desktop = bool(enable_remote_desktop)
        self.frame_bytes = self.width * self.height * 4

        self._proc: Optional[subprocess.Popen] = None
        self._stdin_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._first_frame_evt = threading.Event()
        self._lock = threading.Lock()
        self._latest_frame = np.zeros((self.height, self.width, 4), dtype=np.uint8)
        self._has_valid_frame = False
        self._frames_received = 0
        self._last_error: str = ""
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None

    @property
    def has_valid_frame(self) -> bool:
        return self._has_valid_frame

    @property
    def last_error(self) -> str:
        return self._last_error

    @staticmethod
    def _default_restore_token_path() -> str:
        return str(Path.home() / ".local" / "share" / "dav" / "wayland_portal_restore.json")

    @classmethod
    def has_saved_restore_token(cls, desktop_key: Optional[str] = None) -> bool:
        """Retorna True se ja existir `restore_token` Wayland salvo para persistencia 1x."""
        path = Path(cls._default_restore_token_path())
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            if desktop_key:
                k = desktop_key.strip().lower()
                return any(key.startswith(f"{k}:") and str(val).strip() for key, val in data.items())
            return any(str(val).strip() for val in data.values())
        except Exception:
            return False

    @classmethod
    def preauthorize_wayland_portal(
        cls,
        width: int = 640,
        height: int = 360,
        fps: int = 30,
        enable_remote_desktop: bool = True,
        timeout_sec: float = 45.0,
    ) -> tuple[bool, str]:
        """
        Realiza autorizacao unica (1x) do Portal Wayland para gravar `restore_token`
        antes de entrar em standby nao supervisionado, encerrando o stream em seguida.
        """
        if not is_wayland_session():
            return True, "Sessao atual nao utiliza compositor Wayland."
        cap = cls(width=width, height=height, fps=fps, enable_remote_desktop=enable_remote_desktop)
        try:
            ok = cap.start(wait_first_frame_timeout=timeout_sec)
            if ok:
                saved = cls.has_saved_restore_token()
                if saved:
                    return True, "Permissao Wayland (restore_token) gravada para acesso em standby."
                return True, "Captura Wayland autorizada (compositor atual sem suporte a restore_token persistente)."
            return False, cap.last_error or "Autorizacao Wayland recusada ou expirada."
        finally:
            cap.close()

    @staticmethod
    def _check_wayland_host_prereqs(host_py: Optional[str], gst_bin: Optional[str], env: dict) -> Optional[str]:
        hint = build_wayland_dependency_hint(detect_linux_distro(), detect_linux_desktop_env())
        if not host_py or not gst_bin:
            return f"Dependencias Wayland ausentes (/usr/bin/python3 ou gst-launch-1.0). Instale: {hint}"
        try:
            gi_chk = subprocess.run(
                [host_py, "-c", "import gi; gi.require_version('Gio', '2.0'); gi.require_version('GLib', '2.0')"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=3.0,
            )
            if gi_chk.returncode != 0:
                return f"Modulo python-gobject (gi) ausente no Python do sistema. Instale: {hint}"
        except Exception:
            pass
        gst_inspect = shutil.which("gst-inspect-1.0")
        if gst_inspect:
            try:
                pw_chk = subprocess.run(
                    [gst_inspect, "pipewiresrc"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=3.0,
                )
                if pw_chk.returncode != 0:
                    return f"Plugin GStreamer 'pipewiresrc' ausente no sistema. Instale: {hint}"
            except Exception:
                pass
        return None

    def start(self, wait_first_frame_timeout: float = 45.0) -> bool:
        """Inicia o Portal ScreenCast/RemoteDesktop (com persist_mode/restore_token 1x) e aguarda o stream."""
        host_py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else shutil.which("python3")
        gst_bin = shutil.which("gst-launch-1.0")
        env = _build_clean_host_env()
        prereq_err = self._check_wayland_host_prereqs(host_py, gst_bin, env)
        if prereq_err is not None:
            self._last_error = prereq_err
            return False

        restore_file = self._default_restore_token_path()
        try:
            self._proc = subprocess.Popen(
                [
                    host_py,
                    "-u",
                    "-c",
                    _PORTAL_HELPER_CODE,
                    str(self.width),
                    str(self.height),
                    str(self.fps),
                    "1" if self.enable_remote_desktop else "0",
                    restore_file,
                ],
                stdin=subprocess.PIPE if self.enable_remote_desktop else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=max(self.frame_bytes * 2, 1048576),
                env=env,
            )
        except Exception as exc:
            self._last_error = f"Falha ao iniciar helper Wayland Portal: {exc}"
            return False

        self._reader_thread = threading.Thread(
            target=self._reader_loop, daemon=True, name="DAV-Wayland-PipeWire-Reader"
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, daemon=True, name="DAV-Wayland-Portal-Log"
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        got_first = self._first_frame_evt.wait(timeout=wait_first_frame_timeout)
        if not got_first or not self._has_valid_frame:
            if not self._last_error:
                self._last_error = "Permissao de tela Wayland recusada, expirada ou plugin pipewiresrc ausente."
            self.close()
            return False
        return True

    def _stderr_loop(self):
        proc = self._proc
        if not proc or not proc.stderr:
            return
        try:
            for raw_line in iter(proc.stderr.readline, b""):
                if self._stop_evt.is_set():
                    break
                msg = raw_line.decode("utf-8", errors="replace").strip()
                if msg:
                    self._last_error = msg
                    print(msg)
        except Exception:
            pass

    def _reader_loop(self):
        proc = self._proc
        if not proc or not proc.stdout:
            return
        scratch = bytearray(self.frame_bytes)
        mv = memoryview(scratch)
        stream = proc.stdout

        while not self._stop_evt.is_set():
            offset = 0
            while offset < self.frame_bytes and not self._stop_evt.is_set():
                try:
                    n = stream.readinto(mv[offset:])
                except Exception:
                    n = 0
                if not n:
                    self._first_frame_evt.set()
                    return
                offset += n

            if offset < self.frame_bytes:
                break

            arr = np.frombuffer(scratch, dtype=np.uint8).reshape((self.height, self.width, 4))
            with self._lock:
                np.copyto(self._latest_frame, arr)
                self._frames_received += 1
                if not self._has_valid_frame:
                    self._has_valid_frame = True
                    self._first_frame_evt.set()

        self._first_frame_evt.set()

    def grab_into(self, dst_bgra: np.ndarray) -> bool:
        """Copia o quadro mais recente em < 0.3 ms para o buffer do worker de transmissao."""
        if not self._has_valid_frame:
            return False
        if self._proc is not None and self._proc.poll() is not None and self._frames_received == 0:
            return False
        with self._lock:
            np.copyto(dst_bgra, self._latest_frame)
        return True

    def send_remote_input_cmd(self, cmd_line: str) -> bool:
        """Envia comando de ponteiro/teclado ao helper XDG RemoteDesktop via stdin."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        data = (cmd_line if cmd_line.endswith("\n") else f"{cmd_line}\n").encode("utf-8")
        with self._stdin_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except Exception:
                return False

    def close(self):
        self._stop_evt.set()
        self._first_frame_evt.set()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
