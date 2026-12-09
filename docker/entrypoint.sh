#!/usr/bin/env bash
set -euo pipefail

# Ensure executable cache directories exist inside /home/batuta tmpfs (keeps /tmp noexec)
mkdir -p "${GOTMPDIR:-$HOME/.cache/go-tmp}" "${CARGO_TARGET_DIR:-$HOME/.cache/cargo-target}" >/dev/null 2>&1 || true

# Bridge mounted ModelGatewayProxy Unix Domain Socket to container loopback
if [ -S "/run/batuta/gateway.sock" ] && command -v socat >/dev/null 2>&1; then
    socat TCP-LISTEN:18080,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/run/batuta/gateway.sock &
    # Wait briefly for socat to bind 127.0.0.1:18080 so fast commands avoid ECONNREFUSED
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if (echo >/dev/tcp/127.0.0.1/18080) >/dev/null 2>&1; then
            break
        fi
        sleep 0.1
    done
fi

BRANCH_NAME="${BATUTA_BRANCH:-batuta/task}"
if [ -e "/workspace/.git" ]; then
    git config --global --replace-all safe.directory /workspace >/dev/null 2>&1 || true
    if [ -w "/workspace/.git" ]; then
        git checkout -B "$BRANCH_NAME" >/dev/null 2>&1 || true
    fi
fi

exec "$@"
