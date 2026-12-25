#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# ==============================================================================
# DA-V v5.4.0 — Desempacotador e Inicializador Unificado (Linux: Arch/KDE/Debian/Fedora)
# Autor: Dante Ferraz (MonoTech)
#
# Fluxo automatizado com no maximo 1 autorizacao administrativa (1x sudo):
#   1. Identifica distribuicao (pacman/apt/dnf) e compositor (KDE Plasma 6/GNOME/Hyprland/Sway);
#   2. Localiza pacote .tar.gz, diretorio local ou baixa a ultima release oficial;
#   3. Instala dependencias faltantes, configura regra udev 1x (/dev/uinput + module load)
#      e libera portas UDP no firewall ativo (firewalld/ufw/nftables) em UMA unica chamada sudo;
#   4. Abre o Instalador Grafico Glassmorphism sem exigir novos prompts repetidos.
# ==============================================================================

set -euo pipefail

REPO_SLUG="DanteFerraz/DA-V__Distribuidor_Aamplo-Video"
INSTALL_HOME="${HOME}/.local/share/dav"
STAGE_TMP=""
CONFIGURE_SYSTEM=1
ARG_PACKAGE=""

for arg in "$@"; do
    case "${arg}" in
        --no-system-setup) CONFIGURE_SYSTEM=0 ;;
        -h|--help)
            echo "Uso: $0 [--no-system-setup] [caminho/para/DA-V_Linux.tar.gz]"
            exit 0
            ;;
        *)
            if [ -z "${ARG_PACKAGE}" ]; then
                ARG_PACKAGE="${arg}"
            fi
            ;;
    esac
done

cleanup() {
    if [ -n "${STAGE_TMP}" ] && [ -d "${STAGE_TMP}" ]; then
        rm -rf "${STAGE_TMP}" || true
    fi
}
trap cleanup EXIT

log_info() { printf "\033[1;36m[DA-V]\033[0m %s\n" "$*"; }
log_ok()   { printf "\033[1;32m[OK]\033[0m   %s\n" "$*"; }
log_warn() { printf "\033[1;33m[AVISO]\033[0m %s\n" "$*"; }
log_err()  { printf "\033[1;31m[ERRO]\033[0m  %s\n" "$*" >&2; }

echo "======================================================================"
echo "  DA-V — Assistente Linux (Arch 7.2 / KDE Plasma / Debian / Fedora)"
echo "======================================================================"

if [ "$(id -u)" -eq 0 ]; then
    log_err "Execute este script com seu usuário normal (sem sudo)."
    log_err "O instalador solicitará sudo apenas 1 vez se precisar configurar pacotes, /dev/uinput ou firewall."
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="$(id -un)"

# ------------------------------------------------------------------------------
# 1. Validar sessão gráfica e detectar compositor (KDE Plasma 6 / GNOME / Hyprland)
# ------------------------------------------------------------------------------
IS_WAYLAND=0
if [ -n "${WAYLAND_DISPLAY:-}" ] || [ "${XDG_SESSION_TYPE:-}" = "wayland" ]; then
    IS_WAYLAND=1
    log_info "Sessão gráfica detectada: Wayland (${WAYLAND_DISPLAY:-wayland-0} | DE=${XDG_CURRENT_DESKTOP:-desconhecido})"
    if [ -n "${DISPLAY:-}" ]; then
        export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb;wayland}"
    else
        export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-wayland;xcb}"
    fi
elif [ -n "${DISPLAY:-}" ]; then
    log_info "Sessão gráfica detectada: X11 (${DISPLAY} | DE=${XDG_CURRENT_DESKTOP:-desconhecido})"
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
else
    log_err "Nenhuma sessão gráfica (DISPLAY / WAYLAND_DISPLAY) encontrada."
    log_err "Execute este script dentro do seu desktop Linux (KDE Plasma, GNOME, Hyprland, XFCE, etc.)."
    exit 1
fi

detect_distro_family() {
    local did=""
    local id_like=""
    if [ -f /etc/os-release ]; then
        # shellcheck disable=SC1091
        . /etc/os-release || true
        did="${ID:-}"
        id_like="${ID_LIKE:-}"
    fi
    did="${did,,}"
    id_like="${id_like,,}"
    case " ${did} ${id_like} " in
        *" arch "*|*" cachyos "*|*" endeavouros "*|*" manjaro "*|*" garuda "*|*" artix "*)
            echo "arch"
            return
            ;;
        *" debian "*|*" ubuntu "*|*" linuxmint "*|*" pop "*)
            echo "debian"
            return
            ;;
        *" fedora "*|*" rhel "*|*" centos "*|*" rocky "*|*" nobara "*)
            echo "fedora"
            return
            ;;
    esac
    if command -v pacman >/dev/null 2>&1; then
        echo "arch"
    elif command -v apt-get >/dev/null 2>&1; then
        echo "debian"
    elif command -v dnf >/dev/null 2>&1; then
        echo "fedora"
    else
        echo "unknown"
    fi
}

detect_arch_portal_pkg() {
    local desk="${XDG_CURRENT_DESKTOP:-} ${XDG_SESSION_DESKTOP:-} ${DESKTOP_SESSION:-}"
    desk="${desk,,}"
    if [[ "${desk}" == *"kde"* ]] || [[ "${desk}" == *"plasma"* ]] || [ "${KDE_FULL_SESSION:-}" = "true" ]; then
        echo "xdg-desktop-portal-kde"
    elif [ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ] || [[ "${desk}" == *"hyprland"* ]]; then
        echo "xdg-desktop-portal-hyprland"
    elif [ -n "${SWAYSOCK:-}" ] || [[ "${desk}" == *"sway"* ]]; then
        echo "xdg-desktop-portal-wlr"
    elif [[ "${desk}" == *"gnome"* ]]; then
        echo "xdg-desktop-portal-gnome"
    else
        echo "xdg-desktop-portal-gtk"
    fi
}

# ------------------------------------------------------------------------------
# 2. Provisionamento único (1x sudo): Dependências + udev (/dev/uinput) + Firewall
# ------------------------------------------------------------------------------
ensure_system_ready_once() {
    local need_source_deps="$1"
    local family
    family="$(detect_distro_family)"
    local missing_pkgs=()

    if [ "${family}" = "arch" ] && command -v pacman >/dev/null 2>&1; then
        local arch_candidates=(
            "xcb-util-cursor"
            "libxkbcommon-x11"
            "libx11"
            "libxext"
            "libxfixes"
            "libxrandr"
            "libxtst"
            "mesa"
            "polkit"
            "desktop-file-utils"
            "hicolor-icon-theme"
            "gtk-update-icon-cache"
        )
        # Evita conflito se o host já possui `sdl2` legado ou `sdl2-compat`
        if ! pacman -Qq sdl2-compat >/dev/null 2>&1 && ! pacman -Qq sdl2 >/dev/null 2>&1; then
            arch_candidates+=("sdl2-compat")
        fi
        # Suporte Wayland/PipeWire + Audio
        if [ "${IS_WAYLAND}" -eq 1 ] || [ "${need_source_deps}" -eq 1 ]; then
            arch_candidates+=(
                "pipewire"
                "wireplumber"
                "pipewire-pulse"
                "gstreamer"
                "gst-plugins-base"
                "gst-plugin-pipewire"
                "python-gobject"
                "xdg-desktop-portal"
                "$(detect_arch_portal_pkg)"
                "qt6-wayland"
            )
        fi
        if [ "${need_source_deps}" -eq 1 ]; then
            arch_candidates+=("base-devel" "cmake" "ninja" "python" "python-pip" "ffmpeg")
        fi

        for pkg in "${arch_candidates[@]}"; do
            if ! pacman -Qq "${pkg}" >/dev/null 2>&1; then
                missing_pkgs+=("${pkg}")
            fi
        done
    elif [ "${family}" = "debian" ] && command -v apt-get >/dev/null 2>&1; then
        dpkg -s libxcb-cursor0 >/dev/null 2>&1 || missing_pkgs+=("libxcb-cursor0")
        dpkg -s libxkbcommon-x11-0 >/dev/null 2>&1 || missing_pkgs+=("libxkbcommon-x11-0")
        command -v parec >/dev/null 2>&1 || command -v pw-cat >/dev/null 2>&1 || missing_pkgs+=("pulseaudio-utils")
        dpkg -s libsdl2-2.0-0 >/dev/null 2>&1 || missing_pkgs+=("libsdl2-2.0-0")
        if [ "${IS_WAYLAND}" -eq 1 ] && ! command -v gst-launch-1.0 >/dev/null 2>&1; then
            missing_pkgs+=("python3-gi" "gstreamer1.0-pipewire" "gstreamer1.0-tools" "gstreamer1.0-plugins-base")
        fi
        if [ "${need_source_deps}" -eq 1 ]; then
            command -v python3 >/dev/null 2>&1 || missing_pkgs+=("python3")
            dpkg -s python3-venv >/dev/null 2>&1 || missing_pkgs+=("python3-venv")
            command -v ffmpeg >/dev/null 2>&1 || missing_pkgs+=("ffmpeg")
        fi
    elif [ "${family}" = "fedora" ] && command -v dnf >/dev/null 2>&1; then
        local fed_candidates=("xcb-util-cursor" "libxkbcommon-x11" "SDL2" "polkit")
        if [ "${IS_WAYLAND}" -eq 1 ]; then
            fed_candidates+=("python3-gobject" "gstreamer1-plugin-pipewire" "gstreamer1-plugins-base" "qt6-qtwayland")
        fi
        if [ "${need_source_deps}" -eq 1 ]; then
            fed_candidates+=("python3" "python3-pip" "ffmpeg-free" "cmake" "ninja-build" "gcc-c++")
        fi
        for pkg in "${fed_candidates[@]}"; do
            rpm -q "${pkg}" >/dev/null 2>&1 || missing_pkgs+=("${pkg}")
        done
    fi

    local need_uinput=0
    if [ "${CONFIGURE_SYSTEM}" -eq 1 ]; then
        if [ ! -e /dev/uinput ] || [ ! -w /dev/uinput ] || [ ! -f /etc/udev/rules.d/99-dav-uinput.rules ]; then
            need_uinput=1
        fi
    fi

    local need_fw=0
    local fw_backend="none"
    if [ "${CONFIGURE_SYSTEM}" -eq 1 ]; then
        if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
            fw_backend="firewalld"
            local ports_out=""
            ports_out="$(firewall-cmd --list-ports 2>/dev/null || true)"
            if [[ "${ports_out}" != *"9000-9020/udp"* ]] || [[ "${ports_out}" != *"9005/udp"* ]]; then
                need_fw=1
            fi
        elif command -v ufw >/dev/null 2>&1 && systemctl is-active --quiet ufw 2>/dev/null; then
            fw_backend="ufw"
            need_fw=1
        fi
    fi

    if [ "${#missing_pkgs[@]}" -eq 0 ] && [ "${need_uinput}" -eq 0 ] && [ "${need_fw}" -eq 0 ]; then
        log_ok "Dependências da distro, /dev/uinput e firewall já estão prontos (0 prompts necessários)."
        return 0
    fi

    log_info "Preparação única de ambiente (${family}): pacotes=${#missing_pkgs[@]}, uinput=${need_uinput}, firewall=${fw_backend}."
    log_info "Autorize o comando sudo abaixo apenas esta vez (1x):"

    if ! sudo bash -s -- "${family}" "${TARGET_USER}" "${need_uinput}" "${need_fw}" "${fw_backend}" "${missing_pkgs[@]}" << 'EOF'
set -euo pipefail
FAMILY="$1"
TARGET_USER="$2"
NEED_UINPUT="$3"
NEED_FW="$4"
FW_BACKEND="$5"
shift 5
PKGS=("$@")

if [ "${#PKGS[@]}" -gt 0 ]; then
    echo "[DA-V Root] Instalando pacotes (${PKGS[*]})..."
    if [ "${FAMILY}" = "arch" ]; then
        if ! pacman -S --needed --noconfirm "${PKGS[@]}"; then
            echo "[DA-V AVISO] Pacman falhou (possível base desatualizada). Execute 'sudo pacman -Syu --needed ${PKGS[*]}' se persistir." >&2
        fi
    elif [ "${FAMILY}" = "debian" ]; then
        apt-get update && apt-get install -y "${PKGS[@]}" || true
    elif [ "${FAMILY}" = "fedora" ]; then
        dnf install -y "${PKGS[@]}" || true
    fi
fi

if [ "${NEED_UINPUT}" -eq 1 ]; then
    echo "[DA-V Root] Configurando acesso persistente ao /dev/uinput (modules-load + udev uaccess)..."
    mkdir -p /etc/modules-load.d /etc/udev/rules.d
    printf "uinput\n" > /etc/modules-load.d/dav-uinput.conf
    printf 'KERNEL=="uinput", MODE="0660", GROUP="input", TAG+="uaccess", OPTIONS+="static_node=uinput"\n' > /etc/udev/rules.d/99-dav-uinput.rules
    modprobe uinput 2>/dev/null || true
    if getent group input >/dev/null 2>&1; then
        usermod -aG input "${TARGET_USER}" 2>/dev/null || true
    fi
    if command -v udevadm >/dev/null 2>&1; then
        udevadm control --reload-rules 2>/dev/null || true
        udevadm trigger --subsystem-match=misc --sysname-match=uinput 2>/dev/null || true
    fi
    for dev in /dev/uinput /dev/input/uinput; do
        if [ -e "${dev}" ] && command -v setfacl >/dev/null 2>&1; then
            setfacl -m "u:${TARGET_USER}:rw" "${dev}" 2>/dev/null || true
        fi
    done
fi

if [ "${NEED_FW}" -eq 1 ]; then
    echo "[DA-V Root] Liberando portas UDP 9000-9020, 19000-19010 e 9005 no ${FW_BACKEND}..."
    if [ "${FW_BACKEND}" = "firewalld" ]; then
        firewall-cmd --add-port=9000-9020/udp --add-port=19000-19010/udp --add-port=9005/udp || true
        firewall-cmd --permanent --add-port=9000-9020/udp --add-port=19000-19010/udp --add-port=9005/udp || true
    elif [ "${FW_BACKEND}" = "ufw" ]; then
        ufw allow 9000:9020/udp || true
        ufw allow 19000:19010/udp || true
        ufw allow 9005/udp || true
    fi
fi
EOF
    then
        log_warn "Configuração administrativa parcial ou cancelada; seguindo instalação em modo usuário."
    else
        log_ok "Sistema configurado em etapa única."
    fi
}

# ------------------------------------------------------------------------------
# 3. Localizar arquivo .tar.gz, diretório já desempacotado ou baixar da Release
# ------------------------------------------------------------------------------
ARCHIVE_PATH=""
UNPACKED_SOURCE_DIR=""

if [ -n "${ARG_PACKAGE}" ] && [ -f "${ARG_PACKAGE}" ]; then
    ARCHIVE_PATH="$(cd "$(dirname "${ARG_PACKAGE}")" && pwd)/$(basename "${ARG_PACKAGE}")"
elif [ -f "${SCRIPT_DIR}/DA-V_Instalador_Linux_x86_64" ] || [ -f "${SCRIPT_DIR}/scripts/dav_installer_linux.py" ]; then
    UNPACKED_SOURCE_DIR="${SCRIPT_DIR}"
else
    for search_dir in "${PWD}" "${SCRIPT_DIR}" "${SCRIPT_DIR}/release_assets" "${HOME}/Downloads"; do
        if [ -d "${search_dir}" ]; then
            found_tar="$(find "${search_dir}" -maxdepth 1 -type f \( -name "DA-V*Linux*.tar.gz" -o -name "DA-V*linux*.tar.gz" -o -name "DA-V*.tgz" \) 2>/dev/null | sort -V | tail -n 1 || true)"
            if [ -n "${found_tar}" ] && [ -f "${found_tar}" ]; then
                ARCHIVE_PATH="${found_tar}"
                break
            fi
        fi
    done
fi

if [ -z "${ARCHIVE_PATH}" ] && [ -z "${UNPACKED_SOURCE_DIR}" ]; then
    log_info "Nenhum pacote local encontrado. Consultando última release oficial no GitHub (${REPO_SLUG})..."
    STAGE_TMP="$(mktemp -d "${TMPDIR:-/tmp}/dav-setup-XXXXXX")"
    API_URL="https://api.github.com/repos/${REPO_SLUG}/releases/latest"
    DL_URL=""
    if command -v curl >/dev/null 2>&1; then
        DL_URL="$(curl -fsSL "${API_URL}" | grep -Eo 'https://[^"]+Linux[^"]+\.tar\.gz' | head -n 1 || true)"
    elif command -v wget >/dev/null 2>&1; then
        DL_URL="$(wget -qO- "${API_URL}" | grep -Eo 'https://[^"]+Linux[^"]+\.tar\.gz' | head -n 1 || true)"
    fi

    if [ -z "${DL_URL}" ]; then
        log_err "Não foi possível localizar um arquivo DA-V*Linux*.tar.gz local nem baixar do GitHub."
        log_err "Passe o caminho do arquivo manualmente: ./install_linux.sh DA-V_v5.4.0_Linux_x86_64.tar.gz"
        exit 1
    fi

    ARCHIVE_PATH="${STAGE_TMP}/$(basename "${DL_URL}")"
    log_info "Baixando pacote Linux: ${DL_URL}"
    if command -v curl >/dev/null 2>&1; then
        curl -fL --progress-bar -o "${ARCHIVE_PATH}" "${DL_URL}"
    else
        wget --show-progress -O "${ARCHIVE_PATH}" "${DL_URL}"
    fi
    log_ok "Download concluído: ${ARCHIVE_PATH}"
fi

# ------------------------------------------------------------------------------
# 4. Desempacotar o pacote e preparar execução do Instalador Gráfico
# ------------------------------------------------------------------------------
EXTRACTED_ROOT=""

if [ -n "${ARCHIVE_PATH}" ]; then
    log_info "Desempacotando pacote: $(basename "${ARCHIVE_PATH}")"
    if [ -z "${STAGE_TMP}" ]; then
        STAGE_TMP="$(mktemp -d "${TMPDIR:-/tmp}/dav-setup-XXXXXX")"
    fi
    EXTRACT_DEST="${STAGE_TMP}/unpacked"
    mkdir -p "${EXTRACT_DEST}"
    tar -xzf "${ARCHIVE_PATH}" -C "${EXTRACT_DEST}"

    first_sub="$(find "${EXTRACT_DEST}" -mindepth 1 -maxdepth 1 -type d | head -n 1 || true)"
    if [ -n "${first_sub}" ] && { [ -f "${first_sub}/DA-V_Instalador_Linux_x86_64" ] || [ -f "${first_sub}/scripts/dav_installer_linux.py" ]; }; then
        EXTRACTED_ROOT="${first_sub}"
    else
        EXTRACTED_ROOT="${EXTRACT_DEST}"
    fi
    log_ok "Arquivos extraídos com sucesso."
else
    EXTRACTED_ROOT="${UNPACKED_SOURCE_DIR}"
    log_info "Utilizando diretório local já desempacotado: ${EXTRACTED_ROOT}"
fi

# ------------------------------------------------------------------------------
# 5. Rota A (Binário ELF Pré-Compilado) vs Rota B (Pacote Portátil em Código-Fonte)
# ------------------------------------------------------------------------------
if [ -f "${EXTRACTED_ROOT}/DA-V_Instalador_Linux_x86_64" ]; then
    ensure_system_ready_once 0
    chmod +x "${EXTRACTED_ROOT}/DA-V_Instalador_Linux_x86_64"
    [ -f "${EXTRACTED_ROOT}/DA-V" ] && chmod +x "${EXTRACTED_ROOT}/DA-V"
    [ -f "${EXTRACTED_ROOT}/launch_dav.sh" ] && chmod +x "${EXTRACTED_ROOT}/launch_dav.sh"

    log_ok "Abrindo o Instalador Gráfico Glassmorphism do DA-V..."
    "${EXTRACTED_ROOT}/DA-V_Instalador_Linux_x86_64"
    exit 0
fi

if [ -f "${EXTRACTED_ROOT}/scripts/dav_installer_linux.py" ]; then
    ensure_system_ready_once 1

    REAL_EXT="$(cd "${EXTRACTED_ROOT}" && pwd)"
    PKG_VER="desconhecida"
    if [ -f "${EXTRACTED_ROOT}/VERSION" ]; then
        PKG_VER="$(tr -d '[:space:]' < "${EXTRACTED_ROOT}/VERSION")"
    fi
    log_info "Versão detectada no pacote: DA-V v${PKG_VER}"

    mkdir -p "$(dirname "${INSTALL_HOME}")"
    if [ "${REAL_EXT}" != "${INSTALL_HOME}" ]; then
        log_info "Atualizando arquivos base em ${INSTALL_HOME}..."
        mkdir -p "${INSTALL_HOME}"
        rm -rf "${INSTALL_HOME}/DA-V" "${INSTALL_HOME}/_internal" "${INSTALL_HOME}/DA-V_Instalador_Linux_x86_64" \
               "${INSTALL_HOME}/src" "${INSTALL_HOME}/scripts" "${INSTALL_HOME}/installer"
        cp -a "${EXTRACTED_ROOT}/." "${INSTALL_HOME}/"
    fi

    chmod +x "${INSTALL_HOME}/launch_dav.sh" 2>/dev/null || true
    chmod +x "${INSTALL_HOME}/build_linux.sh" 2>/dev/null || true

    REQ_HASH=""
    if [ -f "${INSTALL_HOME}/requirements.txt" ] && command -v sha256sum >/dev/null 2>&1; then
        REQ_HASH="$(sha256sum "${INSTALL_HOME}/requirements.txt" | awk '{print $1}')"
    fi
    if [ ! -x "${INSTALL_HOME}/.venv/bin/python" ]; then
        log_info "Preparando ambiente Python isolado em ${INSTALL_HOME}/.venv..."
        if python3 -m venv "${INSTALL_HOME}/.venv" && \
           "${INSTALL_HOME}/.venv/bin/python" -m pip install --upgrade pip && \
           "${INSTALL_HOME}/.venv/bin/python" -m pip install -r "${INSTALL_HOME}/requirements.txt"; then
            [ -n "${REQ_HASH}" ] && printf "%s\n" "${REQ_HASH}" > "${INSTALL_HOME}/.venv/.req_sha256"
            log_ok "Ambiente virtual configurado."
        else
            log_warn "Fallback para --system-site-packages (Python sistema / Arch Linux PEP 668)..."
            rm -rf "${INSTALL_HOME}/.venv"
            python3 -m venv --system-site-packages "${INSTALL_HOME}/.venv"
            "${INSTALL_HOME}/.venv/bin/python" -m pip install -r "${INSTALL_HOME}/requirements.txt" || true
            [ -n "${REQ_HASH}" ] && printf "%s\n" "${REQ_HASH}" > "${INSTALL_HOME}/.venv/.req_sha256"
        fi
    elif [ -n "${REQ_HASH}" ] && [ "$(cat "${INSTALL_HOME}/.venv/.req_sha256" 2>/dev/null || true)" != "${REQ_HASH}" ]; then
        log_info "Sincronizando dependências Python da versão v${PKG_VER}..."
        "${INSTALL_HOME}/.venv/bin/python" -m pip install -q -r "${INSTALL_HOME}/requirements.txt" || true
        printf "%s\n" "${REQ_HASH}" > "${INSTALL_HOME}/.venv/.req_sha256"
    fi

    if [ ! -f "${INSTALL_HOME}/build/libdav_core.so" ] && [ -f "${INSTALL_HOME}/build_linux.sh" ] && command -v cmake >/dev/null 2>&1 && command -v g++ >/dev/null 2>&1; then
        log_info "Compilando biblioteca nativa C++23 (libdav_core.so)..."
        (cd "${INSTALL_HOME}" && ./build_linux.sh) || log_warn "Prosseguindo com pipeline Python/SIMD."
    fi

    log_ok "Abrindo o Instalador Gráfico Glassmorphism do DA-V para configuração..."
    cd "${INSTALL_HOME}"
    exec "${INSTALL_HOME}/.venv/bin/python" "${INSTALL_HOME}/scripts/dav_installer_linux.py"
fi

log_err "Estrutura do pacote inválida: instalador não encontrado em ${EXTRACTED_ROOT}."
exit 1
