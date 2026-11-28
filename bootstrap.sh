#!/usr/bin/env bash
set -euo pipefail

EXTRAS=""
USE_EDITABLE=0

for arg in "$@"; do
    case "$arg" in
        --postgres) EXTRAS="[postgres]" ;;
        --all)      EXTRAS="[all]" ;;
        --dev)      EXTRAS="[dev,postgres]"; USE_EDITABLE=1 ;;
        -h|--help)
            echo "Usage: ./bootstrap.sh [--postgres | --all | --dev]"
            echo "  Installs Batuta using uv, pipx, or a local .venv."
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${SCRIPT_DIR}${EXTRAS}"

echo "==> Installing Batuta from ${SCRIPT_DIR}${EXTRAS}..."

if [ "$USE_EDITABLE" -eq 0 ] && command -v uv >/dev/null 2>&1; then
    uv tool install --force "${TARGET}"
    BIN_HINT="batuta"
elif [ "$USE_EDITABLE" -eq 0 ] && command -v pipx >/dev/null 2>&1; then
    pipx install --force "${TARGET}"
    BIN_HINT="batuta"
else
    PYTHON_BIN="${PYTHON_BIN:-python3}"
    if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
        echo "Error: python3 (>=3.11) is required." >&2
        exit 1
    fi
    VENV_DIR="${SCRIPT_DIR}/.venv"
    if [ ! -d "$VENV_DIR" ]; then
        "$PYTHON_BIN" -m venv "$VENV_DIR"
    fi
    "${VENV_DIR}/bin/pip" install --upgrade pip >/dev/null
    if [ "$USE_EDITABLE" -eq 1 ]; then
        "${VENV_DIR}/bin/pip" install -e "${TARGET}"
    else
        "${VENV_DIR}/bin/pip" install "${TARGET}"
    fi
    BIN_HINT="${VENV_DIR}/bin/batuta"
fi

echo ""
echo "Batuta installed successfully!"
echo "Next steps:"
echo "  1. ${BIN_HINT} setup                          # Guided interactive setup"
echo "  2. ${BIN_HINT} doctor                         # Verify environment readiness"
echo "  3. ${BIN_HINT} serve --with-worker --open     # Launch dashboard + worker"
