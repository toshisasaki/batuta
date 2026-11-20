#!/usr/bin/env bash
set -euo pipefail

# Bridge mounted ModelGatewayProxy Unix Domain Socket to container loopback
if [ -S "/run/batuta/gateway.sock" ] && command -v socat >/dev/null 2>&1; then
    socat TCP-LISTEN:18080,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/run/batuta/gateway.sock &
fi

BRANCH_NAME="${BATUTA_BRANCH:-batuta/task}"
if [ -d "/workspace/.git" ]; then
    git config --global --add safe.directory /workspace >/dev/null 2>&1 || true
    git checkout -B "$BRANCH_NAME" >/dev/null 2>&1 || true
fi

exec "$@"
