#!/usr/bin/env bash
# ==============================================================================
# DA-V: Distribuidor Amplo de Vídeo — Script de Build Nativo para Linux
# Compila o Core C-ABI (libdav_core.so) e o Daemon C++ (dav_daemon) via CMake.
# Compatível com Arch Linux (GCC 15/16 + CMake 4.x), Ubuntu/Debian e Fedora.
# ==============================================================================
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "===================================================================="
echo "   DA-V: Compilação Nativa C++23 para Linux (libdav_core.so)"
echo "===================================================================="

# 1. Verifica compilador C++23 (prioriza g++ padrão no Arch rolling ou versoes pinadas)
CXX_COMPILER=""
if [ -f /etc/arch-release ] && command -v g++ &>/dev/null; then
    CXX_COMPILER="g++"
elif command -v g++ &>/dev/null; then
    CXX_COMPILER="g++"
elif command -v g++-13 &>/dev/null; then
    CXX_COMPILER="g++-13"
elif command -v clang++ &>/dev/null; then
    CXX_COMPILER="clang++"
elif command -v clang++-17 &>/dev/null; then
    CXX_COMPILER="clang++-17"
else
    echo "[!] Erro: Compilador C++ com suporte a C++23 não encontrado."
    if command -v pacman &>/dev/null; then
        echo "    Instale no Arch: sudo pacman -S --needed base-devel cmake ninja libx11 libxext"
    elif command -v dnf &>/dev/null; then
        echo "    Instale no Fedora: sudo dnf install -y gcc-c++ cmake ninja-build libX11-devel libXext-devel"
    else
        echo "    Instale no Ubuntu/Debian: sudo apt update && sudo apt install -y build-essential cmake libx11-dev libxext-dev ninja-build"
    fi
    exit 1
fi

CXX_VER="$("$CXX_COMPILER" --version 2>/dev/null | head -n 1 || echo "$CXX_COMPILER")"
echo "[*] Compilador C++: $CXX_COMPILER ($CXX_VER)"

# 2. Verifica CMake
if ! command -v cmake &>/dev/null; then
    echo "[!] Erro: cmake não encontrado."
    if command -v pacman &>/dev/null; then
        echo "    Instale no Arch: sudo pacman -S --needed cmake ninja"
    else
        echo "    Instale com: sudo apt install -y cmake"
    fi
    exit 1
fi
CMAKE_VER="$(cmake --version 2>/dev/null | head -n 1 || echo "cmake")"
echo "[*] Ferramenta CMake: $CMAKE_VER"

# 3. Gerador (Ninja ou Makefiles)
BUILD_GEN="Unix Makefiles"
if command -v ninja &>/dev/null; then
    BUILD_GEN="Ninja"
fi
echo "[*] Gerador de Build: $BUILD_GEN"

# 4. Configuração do CMake (limpa apenas cache/artefatos Linux sem apagar subpastas Windows)
BUILD_DIR="$DIR/build"
mkdir -p "$BUILD_DIR"
if [ "${1:-}" == "--clean" ]; then
    echo "[*] Limpando cache CMake e binários Linux anteriores..."
    rm -rf "$BUILD_DIR/CMakeCache.txt" "$BUILD_DIR/CMakeFiles" "$BUILD_DIR/Testing" \
           "$BUILD_DIR/Makefile" "$BUILD_DIR/build.ninja" "$BUILD_DIR/.ninja_deps" \
           "$BUILD_DIR/.ninja_log" "$BUILD_DIR/cmake_install.cmake" \
           "$BUILD_DIR/compile_commands.json" "$BUILD_DIR/tests" \
           "$BUILD_DIR/libdav_core.so" "$BUILD_DIR/libdav_core_static.a" "$BUILD_DIR/dav_daemon"
fi

echo "[*] Configurando projeto CMake em modo Release (C++23)..."
cmake -B "$BUILD_DIR" \
    -G "$BUILD_GEN" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_CXX_COMPILER="$CXX_COMPILER"

# 5. Compilação
echo "[*] Compilando libdav_core.so e dav_daemon..."
CORES=$(nproc 2>/dev/null || echo 4)
cmake --build "$BUILD_DIR" --config Release -j "$CORES"

# 6. Validação dos Artefatos
SO_TARGET="$BUILD_DIR/libdav_core.so"
DAEMON_TARGET="$BUILD_DIR/dav_daemon"

if [ -f "$SO_TARGET" ]; then
    echo "[OK] Biblioteca compartilhada C-ABI gerada: $SO_TARGET"
else
    echo "[!] Aviso: libdav_core.so não encontrado no diretório raiz de build."
fi

if [ -f "$DAEMON_TARGET" ]; then
    echo "[OK] Daemon de serviço gerado: $DAEMON_TARGET"
fi

echo "===================================================================="
echo "   COMPILAÇÃO NATIVA DO DA-V CONCLUÍDA COM SUCESSO!"
echo "===================================================================="
