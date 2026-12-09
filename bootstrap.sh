#!/usr/bin/env bash
set -euo pipefail

EXTRAS=""
USE_EDITABLE=0
MODE_COUNT=0

for arg in "$@"; do
    case "$arg" in
        --postgres) EXTRAS="[postgres]"; MODE_COUNT=$((MODE_COUNT + 1)) ;;
        --all)      EXTRAS="[all]"; MODE_COUNT=$((MODE_COUNT + 1)) ;;
        --dev)      EXTRAS="[dev,postgres]"; USE_EDITABLE=1; MODE_COUNT=$((MODE_COUNT + 1)) ;;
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

if [ "$MODE_COUNT" -gt 1 ]; then
    echo "Error: Pass at most one of --postgres, --all, or --dev." >&2
    exit 2
fi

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
    if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
        echo "Error: Python >= 3.11 is required (found $("$PYTHON_BIN" --version 2>&1))." >&2
        exit 1
    fi
    VENV_DIR="${SCRIPT_DIR}/.venv"
    if [ ! -d "$VENV_DIR" ]; then
        "$PYTHON_BIN" -m venv "$VENV_DIR"
    fi
    if [ "${BATUTA_UPGRADE_PIP:-0}" = "1" ]; then
        "${VENV_DIR}/bin/pip" install --upgrade pip >/dev/null
    fi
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
