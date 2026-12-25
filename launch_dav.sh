#!/usr/bin/env bash
# ==============================================================================
# DA-V: Distribuidor Aamplo - Vídeo
# Script de Inicialização Rápida no Linux (Arch 7.2 / KDE Plasma / Ubuntu / Fedora)
# Suporte: Wayland (Portal/PipeWire) / X11 / Headless Daemon
# ==============================================================================

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "======================================================================"
echo "    DA-V: DISTRIBUIDOR AAMPLO - VÍDEO (Linux Runtime Launcher)"
echo "    Arquitetura: 60 FPS Ultra-Low Latency Video Streaming Engine"
echo "======================================================================"

_print_distro_hint() {
    local topic="$1"
    if command -v pacman >/dev/null 2>&1; then
        if [ "$topic" = "python" ]; then
            echo "        sudo pacman -S --needed python python-pip python-pyside6 ffmpeg"
        else
            echo "        sudo pacman -S --needed python-gobject gst-plugin-pipewire gstreamer gst-plugins-base pipewire wireplumber xdg-desktop-portal xdg-desktop-portal-kde qt6-wayland sdl2-compat"
        fi
    elif command -v dnf >/dev/null 2>&1; then
        if [ "$topic" = "python" ]; then
            echo "        sudo dnf install -y python3 python3-pip ffmpeg-free"
        else
            echo "        sudo dnf install -y python3-gobject gstreamer1-plugin-pipewire gstreamer1-plugins-base qt6-qtwayland"
        fi
    else
        if [ "$topic" = "python" ]; then
            echo "        sudo apt install -y python3 python3-venv python3-pip ffmpeg"
        else
            echo "        sudo apt install -y gstreamer1.0-pipewire gstreamer1.0-tools gstreamer1.0-plugins-base python3-gi"
        fi
    fi
}

# 1. Verificar Python 3
if ! command -v python3 &>/dev/null; then
    echo "[ERRO] Python 3 não encontrado! Instale via:"
    _print_distro_hint "python"
    exit 1
fi

PYTHON_VER=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
echo "[INFO] Python detectado: $PYTHON_VER"

# 2. Configurar Virtualenv (compatível com Python 3.14 + PEP 668 no Arch Linux)
if [ ! -d ".venv" ]; then
    echo "[INFO] Criando ambiente virtual Python (.venv)..."
    python3 -m venv .venv
    echo "[INFO] Atualizando pip e instalando dependências do requirements.txt..."
    if ! .venv/bin/pip install --upgrade pip || ! .venv/bin/pip install -r requirements.txt; then
        echo "[AVISO] Fallback para .venv --system-site-packages (pacotes da distribuição / Arch PEP 668)..."
        rm -rf .venv
        python3 -m venv --system-site-packages .venv
        .venv/bin/pip install -r requirements.txt || true
    fi
else
    echo "[INFO] Ambiente virtual .venv encontrado."
fi

# Ativar venv
# shellcheck source=/dev/null
source .venv/bin/activate

# 3. Detectar Servidor Gráfico (Wayland / X11 / Headless)
if [ -n "${WAYLAND_DISPLAY:-}" ] || [ "${XDG_SESSION_TYPE:-}" == "wayland" ]; then
    echo "[INFO] Sessão gráfica: Wayland (${WAYLAND_DISPLAY:-wayland-0} | DE=${XDG_CURRENT_DESKTOP:-desconhecido})"
    if [ -n "${DISPLAY:-}" ]; then
        export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb;wayland}"
    else
        export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-wayland;xcb}"
    fi
    if ! command -v gst-launch-1.0 &>/dev/null; then
        echo "[AVISO] Para captura nativa de tela sob Wayland (sem tela preta), instale:"
        _print_distro_hint "wayland"
    fi
elif [ -n "${DISPLAY:-}" ]; then
    echo "[INFO] Sessão gráfica: X11 ($DISPLAY)"
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
else
    echo "[AVISO] Nenhuma variável DISPLAY ou WAYLAND_DISPLAY detectada."
    echo "[AVISO] Rodando em modo Headless / Daemon."
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}"
fi

# 4. Processar Argumentos Especiais
case "${1:-}" in
    --test)
        echo "[INFO] Executando suíte completa de testes no Linux..."
        pytest tests/ -v
        python3 tests/test_p2p_e2e.py
        python3 tests/test_full_pipeline_e2e.py
        python3 tests/test_kcp_transport.py
        python3 tests/test_screen_capture.py
        python3 tests/test_signaling_session.py
        echo "[SUCESSO] Todos os testes passaram com êxito!"
        exit 0
        ;;
    --bench)
        echo "[INFO] Executando benchmark de performance no Linux..."
        python3 scripts/dav_perf_benchmark.py
        exit 0
        ;;
    --daemon)
        echo "[INFO] Iniciando DA-V em modo Daemon (Headless Sender)..."
        python3 scripts/dav_sender_worker.py "${@:2}"
        exit 0
        ;;
    --install-desktop)
        echo "[INFO] Abrindo Assistente de Integração Desktop Linux (ícone + atalhos + dav://)..."
        python3 scripts/dav_installer_linux.py
        exit 0
        ;;
esac

# 5. Inicializar Interface Gráfica PySide6
echo "[INFO] Iniciando DA-V Desktop GUI..."
python3 scripts/gui_app.py "$@"
