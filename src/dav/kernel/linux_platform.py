# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Utilidades de Plataforma Linux (Arch Kernel 7.2+, Debian/Ubuntu, Fedora) — DA-V v5.4
Autor: Dante Ferraz (MonoTech)

Centraliza deteccao de distribuicao (`/etc/os-release`), compositor Wayland/X11
(KDE Plasma 6, GNOME, Hyprland, Sway), firewall (`firewalld`, `ufw`, `nftables`)
e provisionamento unico (1x) de `/dev/uinput` + regras de porta UDP.
Sem dependencias de `src.dav.modules.*` ou `src.ui.*` (invariante Kernel MonoTech).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import getpass
import os
from pathlib import Path
import re
try:
    import pwd  # type: ignore
except ImportError:
    pwd = None  # type: ignore
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]*\$?$")

UDEV_RULE_PATH = "/etc/udev/rules.d/99-dav-uinput.rules"
UDEV_RULE_CONTENT = 'KERNEL=="uinput", MODE="0660", GROUP="input", TAG+="uaccess", OPTIONS+="static_node=uinput"\n'
MODULES_LOAD_PATH = "/etc/modules-load.d/dav-uinput.conf"
MODULES_LOAD_CONTENT = "uinput\n"


@dataclass(frozen=True)
class LinuxDistroInfo:
    distro_id: str
    family: str       # "arch" | "debian" | "fedora" | "unknown"
    pkg_manager: str  # "pacman" | "apt" | "dnf" | "unknown"
    pretty_name: str
    id_like: Tuple[str, ...] = ()


@dataclass(frozen=True)
class LinuxDesktopInfo:
    session_type: str             # "wayland" | "x11" | "headless"
    compositor: str               # "kde" | "gnome" | "hyprland" | "sway" | "wlroots" | "xfce" | "other"
    expected_portal_pkg_arch: str # ex: "xdg-desktop-portal-kde"
    has_display: bool
    has_wayland_display: bool
    polkit_agent_hint: str


def _parse_os_release(content: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        parsed[k.strip()] = val
    return parsed


def detect_linux_distro(
    os_release_path: str | os.PathLike[str] = "/etc/os-release",
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> LinuxDistroInfo:
    """Identifica distribuicao e familia Linux sem depender de ferramentas externas."""
    data: Dict[str, str] = {}
    try:
        p = Path(os_release_path)
        if p.is_file():
            data = _parse_os_release(p.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        data = {}

    did = data.get("ID", "").strip().lower()
    id_like = tuple(tok.strip().lower() for tok in data.get("ID_LIKE", "").split() if tok.strip())
    pretty = data.get("PRETTY_NAME", "").strip() or (did.title() if did else "Linux")

    arch_ids = {"arch", "archarm", "arch32", "cachyos", "endeavouros", "manjaro", "garuda", "artix", "steamos"}
    debian_ids = {"debian", "ubuntu", "linuxmint", "pop", "elementary", "kali", "zorin", "neon"}
    fedora_ids = {"fedora", "rhel", "centos", "rocky", "almalinux", "ol", "nobara"}

    if did in arch_ids or any(t in arch_ids for t in id_like):
        return LinuxDistroInfo(did or "arch", "arch", "pacman", pretty, id_like)
    if did in debian_ids or any(t in debian_ids for t in id_like):
        return LinuxDistroInfo(did or "debian", "debian", "apt", pretty, id_like)
    if did in fedora_ids or any(t in fedora_ids for t in id_like):
        return LinuxDistroInfo(did or "fedora", "fedora", "dnf", pretty, id_like)

    if which_fn("pacman"):
        return LinuxDistroInfo(did or "arch", "arch", "pacman", pretty, id_like)
    if which_fn("apt-get"):
        return LinuxDistroInfo(did or "debian", "debian", "apt", pretty, id_like)
    if which_fn("dnf"):
        return LinuxDistroInfo(did or "fedora", "fedora", "dnf", pretty, id_like)
    return LinuxDistroInfo(did or "linux", "unknown", "unknown", pretty, id_like)


def detect_linux_desktop_env(env: Optional[Mapping[str, str]] = None) -> LinuxDesktopInfo:
    """Detecta servidor grafico e compositor (KDE Plasma 6, GNOME, Hyprland, Sway, etc.)."""
    e = env if env is not None else os.environ
    xdg_sess = str(e.get("XDG_SESSION_TYPE", "")).strip().lower()
    wdisp = str(e.get("WAYLAND_DISPLAY", "")).strip()
    disp = str(e.get("DISPLAY", "")).strip()

    if xdg_sess == "wayland" or wdisp:
        session_type = "wayland"
    elif xdg_sess == "x11" or disp:
        session_type = "x11"
    else:
        session_type = "headless"

    cur_desk = " ".join(
        str(e.get(k, "")).strip().lower()
        for k in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION")
    )
    if "kde" in cur_desk or "plasma" in cur_desk or str(e.get("KDE_FULL_SESSION", "")).lower() == "true":
        compositor = "kde"
        portal_pkg = "xdg-desktop-portal-kde"
        polkit_hint = "polkit-kde-agent"
    elif e.get("HYPRLAND_INSTANCE_SIGNATURE") or "hyprland" in cur_desk:
        compositor = "hyprland"
        portal_pkg = "xdg-desktop-portal-hyprland"
        polkit_hint = "hyprpolkitagent"
    elif e.get("SWAYSOCK") or "sway" in cur_desk:
        compositor = "sway"
        portal_pkg = "xdg-desktop-portal-wlr"
        polkit_hint = "polkit-gnome"
    elif "niri" in cur_desk or "river" in cur_desk or "wayfire" in cur_desk:
        compositor = "wlroots"
        portal_pkg = "xdg-desktop-portal-wlr"
        polkit_hint = "polkit-gnome"
    elif "gnome" in cur_desk:
        compositor = "gnome"
        portal_pkg = "xdg-desktop-portal-gnome"
        polkit_hint = "polkit (integrado ao GNOME Shell)"
    elif "xfce" in cur_desk:
        compositor = "xfce"
        portal_pkg = "xdg-desktop-portal-gtk"
        polkit_hint = "polkit-gnome"
    else:
        compositor = "other"
        portal_pkg = "xdg-desktop-portal-gtk"
        polkit_hint = "polkit-kde-agent"

    return LinuxDesktopInfo(
        session_type=session_type,
        compositor=compositor,
        expected_portal_pkg_arch=portal_pkg,
        has_display=bool(disp),
        has_wayland_display=bool(wdisp),
        polkit_agent_hint=polkit_hint,
    )


def build_wayland_dependency_hint(
    distro: Optional[LinuxDistroInfo] = None,
    desktop: Optional[LinuxDesktopInfo] = None,
) -> str:
    """Retorna comando exato de instalacao de dependencias Wayland/PipeWire para a distro."""
    d = distro or detect_linux_distro()
    de = desktop or detect_linux_desktop_env()
    if d.family == "arch" or d.pkg_manager == "pacman":
        return (
            "sudo pacman -S --needed python-gobject gst-plugin-pipewire gstreamer "
            f"gst-plugins-base pipewire wireplumber xdg-desktop-portal {de.expected_portal_pkg_arch} qt6-wayland"
        )
    if d.family == "fedora" or d.pkg_manager == "dnf":
        return (
            "sudo dnf install -y python3-gobject gstreamer1-plugin-pipewire "
            "gstreamer1-plugins-base pipewire wireplumber xdg-desktop-portal qt6-qtwayland"
        )
    return (
        "sudo apt install -y python3-gi gstreamer1.0-pipewire gstreamer1.0-tools "
        "gstreamer1.0-plugins-base pipewire wireplumber xdg-desktop-portal"
    )


def inspect_uinput_status(
    dev_paths: Sequence[str] = ("/dev/uinput", "/dev/input/uinput"),
) -> Dict[str, Any]:
    """Inspeciona estado detalhado de `/dev/uinput` no kernel Linux (modulo e permissao)."""
    existing = next((p for p in dev_paths if os.path.exists(p)), None)
    if existing is None:
        return {
            "exists": False,
            "writable": False,
            "needs_module": True,
            "needs_permission": True,
            "path": None,
            "status": "missing_device",
        }
    writable = bool(os.access(existing, os.W_OK))
    return {
        "exists": True,
        "writable": writable,
        "needs_module": False,
        "needs_permission": not writable,
        "path": existing,
        "status": "ready" if writable else "permission_denied",
    }


def _safe_run(
    cmd: Sequence[str],
    run_fn: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float = 4.0,
) -> Optional[subprocess.CompletedProcess]:
    try:
        return run_fn(list(cmd), capture_output=True, text=True, check=False, timeout=timeout)
    except Exception:
        return None


def detect_firewall_backend(
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Detecta o backend de firewall ativo no Linux (`firewalld`, `ufw`, `nftables`, `none`)."""
    if which_fn("firewall-cmd"):
        res = _safe_run(["firewall-cmd", "--state"], run_fn=run_fn)
        if res is not None and res.returncode == 0 and "running" in (res.stdout or "").lower():
            return "firewalld"
        if which_fn("systemctl"):
            st = _safe_run(["systemctl", "is-active", "firewalld"], run_fn=run_fn)
            if st is not None and st.returncode == 0 and (st.stdout or "").strip() == "active":
                return "firewalld"

    if which_fn("ufw"):
        if which_fn("systemctl"):
            st = _safe_run(["systemctl", "is-active", "ufw"], run_fn=run_fn)
            if st is not None and st.returncode == 0 and (st.stdout or "").strip() == "active":
                return "ufw"
        st2 = _safe_run(["sudo", "-n", "ufw", "status"], run_fn=run_fn)
        if st2 is not None and st2.returncode == 0:
            low = (st2.stdout or "").lower()
            if "inactive" not in low and "status: active" in low:
                return "ufw"

    if which_fn("nft") and which_fn("systemctl"):
        st_nft = _safe_run(["systemctl", "is-active", "nftables"], run_fn=run_fn)
        if st_nft is not None and st_nft.returncode == 0 and (st_nft.stdout or "").strip() == "active":
            return "nftables"

    return "none"


def check_dav_firewall_ports(
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Tuple[str, bool, str]:
    """
    Verifica se as portas UDP do DA-V (9000-9020, 19000-19010 e 9005) estao liberadas
    no backend ativo (`firewalld`, `ufw`, `nftables` ou `none`).
    Retorna `(backend, is_open_or_permissive, diagnostic_message)`.
    """
    backend = detect_firewall_backend(which_fn=which_fn, run_fn=run_fn)
    if backend == "firewalld":
        res = _safe_run(["firewall-cmd", "--list-ports"], run_fn=run_fn)
        if res is not None and res.returncode == 0:
            out = res.stdout or ""
            if "9000-9020/udp" in out and "9005/udp" in out:
                return backend, True, "Firewall Linux (firewalld): portas UDP 9000-9020 e 9005 liberadas."
        return (
            backend,
            False,
            "Firewall Linux (firewalld): portas UDP 9000-9020 / 9005 nao detectadas na zona ativa.",
        )

    if backend == "ufw":
        st = _safe_run(["sudo", "-n", "ufw", "status"], run_fn=run_fn)
        if st is not None and st.returncode == 0:
            out = st.stdout or ""
            if "9000:9020/udp" in out and "9005/udp" in out:
                return backend, True, "Firewall Linux (UFW): portas UDP 9000-9020 e 9005 liberadas."
            if "inactive" in out.lower():
                return backend, True, "Firewall Linux (UFW): inativo (sem bloqueio local)."
        return (
            backend,
            False,
            "Firewall Linux (UFW): ativo; use 'Liberar Portas' ou execute sudo ufw allow 9000:9020/udp && sudo ufw allow 9005/udp.",
        )

    if backend == "nftables":
        st = _safe_run(["sudo", "-n", "nft", "list", "ruleset"], run_fn=run_fn)
        if st is not None and st.returncode == 0:
            out = st.stdout or ""
            if "9000-9020" in out and "9005" in out:
                return backend, True, "Firewall Linux (nftables): regras UDP do DA-V encontradas."
            if "policy drop" not in out:
                return backend, True, "Firewall Linux (nftables): politica permissiva ativa."
            return (
                backend,
                False,
                "Firewall Linux (nftables): tabela ativa com policy drop sem portas 9000-9020/9005 liberadas.",
            )
        return backend, False, "Firewall Linux (nftables ativo): utilize 'Liberar Portas' para autorizar UDP 9000-9020 e 9005."

    # Sem firewall ativo ou utilitarios nao ativos
    has_ufw_bin = bool(which_fn("ufw"))
    has_fw_bin = bool(which_fn("firewall-cmd"))
    if not has_ufw_bin and not has_fw_bin:
        return "none", True, "Nenhum firewall restritivo ativo detectado no sistema."
    return "none", True, "Firewall instalado, porem inativo no momento (sem bloqueio UDP local)."


def build_firewall_unlock_hint(backend: Optional[str] = None) -> str:
    """Retorna comando manual correspondente ao backend de firewall ativo."""
    b = backend or detect_firewall_backend()
    if b == "firewalld":
        return (
            "sudo firewall-cmd --add-port=9000-9020/udp --add-port=19000-19010/udp --add-port=9005/udp && "
            "sudo firewall-cmd --permanent --add-port=9000-9020/udp --add-port=19000-19010/udp --add-port=9005/udp"
        )
    if b == "nftables":
        return "sudo nft add rule inet filter input udp dport '{ 9000-9020, 19000-19010, 9005 }' accept"
    return "sudo ufw allow 9000:9020/udp && sudo ufw allow 19000:19010/udp && sudo ufw allow 9005/udp"


def _resolve_target_username(username: Optional[str] = None) -> str:
    if username:
        cand = username.strip()
    else:
        cand = (os.environ.get("SUDO_USER") or os.environ.get("PKEXEC_UID") or "").strip()
        if cand.isdigit() and pwd is not None:
            cand = pwd.getpwuid(int(cand)).pw_name
        elif not cand:
            cand = pwd.getpwuid(os.getuid()).pw_name if (pwd is not None and hasattr(os, "getuid")) else getpass.getuser()
    if not _USERNAME_RE.match(cand):
        raise ValueError(f"Nome de usuario POSIX invalido: {cand!r}")
    return cand


def _apply_nftables_rules() -> Tuple[bool, str]:
    """Insere regras UDP no inicio de cadeias `input` existentes com `hook input`, sem sobrescrever `/etc/nftables.conf`."""
    if not shutil.which("nft"):
        return False, "Utilitario nft nao encontrado."
    res = subprocess.run(["nft", "list", "chains"], capture_output=True, text=True, check=False, timeout=5)
    if res.returncode != 0:
        return False, res.stderr.strip() or "Falha ao listar cadeias nftables."

    current_family = ""
    current_table = ""
    current_chain = ""
    applied = 0
    for line in (res.stdout or "").splitlines():
        s = line.strip()
        if s.startswith("table "):
            parts = s.split()
            if len(parts) >= 3:
                current_family, current_table = parts[1], parts[2].rstrip("{")
        elif s.startswith("chain "):
            parts = s.split()
            if len(parts) >= 2:
                current_chain = parts[1].rstrip("{")
        elif "hook input" in s and current_family in ("inet", "ip", "ip6") and current_table and current_chain:
            chk = subprocess.run(
                ["nft", "list", "chain", current_family, current_table, current_chain],
                capture_output=True,
                text=True,
                check=False,
                timeout=4,
            )
            if "dav_udp_ports" in (chk.stdout or ""):
                applied += 1
                continue
            r_ins = subprocess.run(
                [
                    "nft",
                    "insert",
                    "rule",
                    current_family,
                    current_table,
                    current_chain,
                    "udp",
                    "dport",
                    "{",
                    "9000-9020,",
                    "19000-19010,",
                    "9005",
                    "}",
                    "accept",
                    "comment",
                    '"dav_udp_ports"',
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=4,
            )
            if r_ins.returncode == 0:
                applied += 1
    if applied > 0:
        return True, f"nftables configurado em {applied} cadeia(s) input."
    return False, "Nenhuma cadeia nftables hook input encontrada para inserir regra."


def apply_linux_host_setup(
    username: Optional[str] = None,
    configure_uinput: bool = True,
    configure_firewall: bool = True,
) -> Tuple[bool, List[str]]:
    """
    Executa em processo ja elevado (`root` via pkexec/sudo) a configuracao unica (1x)
    de `/dev/uinput` (`modules-load.d` + `udev` + `uaccess` + `setfacl`) e firewall UDP.
    """
    if sys.platform == "win32":
        return False, ["Operacao exclusiva de Linux."]
    if os.geteuid() != 0:
        return False, ["Permissao root necessaria para gravar regras udev/firewall."]

    logs: List[str] = []
    ok_all = True
    target_user = _resolve_target_username(username)

    if configure_uinput:
        try:
            Path(MODULES_LOAD_PATH).parent.mkdir(parents=True, exist_ok=True)
            Path(MODULES_LOAD_PATH).write_text(MODULES_LOAD_CONTENT, encoding="utf-8")
            Path(UDEV_RULE_PATH).parent.mkdir(parents=True, exist_ok=True)
            Path(UDEV_RULE_PATH).write_text(UDEV_RULE_CONTENT, encoding="utf-8")

            subprocess.run(["modprobe", "uinput"], capture_output=True, check=False, timeout=5)
            grp = subprocess.run(["getent", "group", "input"], capture_output=True, check=False, timeout=3)
            if grp.returncode == 0:
                subprocess.run(["usermod", "-aG", "input", target_user], capture_output=True, check=False, timeout=5)

            if shutil.which("udevadm"):
                subprocess.run(["udevadm", "control", "--reload-rules"], capture_output=True, check=False, timeout=5)
                subprocess.run(
                    ["udevadm", "trigger", "--subsystem-match=misc", "--sysname-match=uinput"],
                    capture_output=True,
                    check=False,
                    timeout=5,
                )
            for dev in ("/dev/uinput", "/dev/input/uinput"):
                if os.path.exists(dev) and shutil.which("setfacl"):
                    subprocess.run(
                        ["setfacl", "-m", f"u:{target_user}:rw", dev],
                        capture_output=True,
                        check=False,
                        timeout=3,
                    )
            logs.append(f"uinput configurado de forma persistente (udev uaccess + modulo) para '{target_user}'.")
        except Exception as exc:
            ok_all = False
            logs.append(f"Falha ao configurar /dev/uinput: {exc}")

    if configure_firewall:
        backend = detect_firewall_backend()
        if backend == "firewalld":
            r1 = subprocess.run(
                [
                    "firewall-cmd",
                    "--add-port=9000-9020/udp",
                    "--add-port=19000-19010/udp",
                    "--add-port=9005/udp",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=6,
            )
            r2 = subprocess.run(
                [
                    "firewall-cmd",
                    "--permanent",
                    "--add-port=9000-9020/udp",
                    "--add-port=19000-19010/udp",
                    "--add-port=9005/udp",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=6,
            )
            if r1.returncode == 0 and r2.returncode == 0:
                logs.append("firewalld: portas UDP 9000-9020, 19000-19010 e 9005 liberadas (runtime + permanent).")
            else:
                ok_all = False
                logs.append(f"firewalld retornou erro: {(r1.stderr or r2.stderr).strip()}")
        elif backend == "ufw":
            cmds = (
                ["ufw", "allow", "9000:9020/udp"],
                ["ufw", "allow", "19000:19010/udp"],
                ["ufw", "allow", "9005/udp"],
            )
            fw_ok = all(subprocess.run(c, capture_output=True, check=False, timeout=5).returncode == 0 for c in cmds)
            if fw_ok:
                logs.append("UFW: portas UDP 9000-9020, 19000-19010 e 9005 liberadas.")
            else:
                ok_all = False
                logs.append("UFW: falha ao aplicar regras de porta.")
        elif backend == "nftables":
            nft_ok, nft_msg = _apply_nftables_rules()
            if not nft_ok:
                ok_all = False
            logs.append(nft_msg)
        else:
            logs.append("Firewall: nenhum servico restritivo ativo detectado.")

    return ok_all, logs


def _cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="DA-V Linux Host Platform & Permission Setup")
    parser.add_argument("--apply-host-setup", action="store_true", help="Aplica udev uinput e/ou firewall como root")
    parser.add_argument("--user", type=str, default=None, help="Usuario da sessao para acesso ao /dev/uinput")
    parser.add_argument("--uinput", action="store_true", help="Configura modulo uinput e regra udev")
    parser.add_argument("--firewall", action="store_true", help="Configura portas UDP no firewall ativo")
    args = parser.parse_args(argv)
    if args.apply_host_setup:
        do_uinput = bool(args.uinput or not args.firewall)
        do_fw = bool(args.firewall or not args.uinput)
        ok, msgs = apply_linux_host_setup(
            username=args.user,
            configure_uinput=do_uinput,
            configure_firewall=do_fw,
        )
        for m in msgs:
            print(f"[DA-V Setup] {m}")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
