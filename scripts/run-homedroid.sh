#!/bin/sh
# Homedroid/Alpine (ash/sh) wrapper script with clean signal forwarding and crash backoff.
set -u

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_DIR" || exit 1

if ! pgrep -f "/usr/sbin/sshd" > /dev/null 2>&1; then
    /usr/sbin/sshd
fi

if [ -f ".env" ]; then
    set -a
    # shellcheck disable=SC1091
    . ./.env
    set +a
fi

if [ -f ".venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    . ./.venv/bin/activate
fi

STOP_REQUESTED=0
CHILD_PID=""

handle_stop() {
    STOP_REQUESTED=1
    if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
        kill -TERM "$CHILD_PID" 2>/dev/null || true
    fi
}

trap handle_stop INT TERM

BACKOFF=5
MAX_BACKOFF=60

while [ "$STOP_REQUESTED" -eq 0 ]; do
    echo "[run-homedroid] Starting home-archive..."
    home-archive &
    CHILD_PID=$!
    wait "$CHILD_PID"
    EXIT_CODE=$?
    CHILD_PID=""

    if [ "$STOP_REQUESTED" -ne 0 ]; then
        echo "[run-homedroid] Stop requested; exiting cleanly."
        exit 0
    fi

    if [ "$EXIT_CODE" -eq 0 ]; then
        echo "[run-homedroid] Process exited with code 0; exiting."
        exit 0
    fi

    echo "[run-homedroid] Exited with code $EXIT_CODE; restarting in ${BACKOFF}s..."
    sleep "$BACKOFF"
    if [ "$BACKOFF" -lt "$MAX_BACKOFF" ]; then
        BACKOFF=$((BACKOFF * 2))
        if [ "$BACKOFF" -gt "$MAX_BACKOFF" ]; then
            BACKOFF="$MAX_BACKOFF"
        fi
    fi
done
