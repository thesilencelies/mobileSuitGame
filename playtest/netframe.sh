#!/bin/sh
# One-tap launcher for the NetFrame playtest app.
#
# Termux:  copy this into ~/.shortcuts/ (and/or ~/.termux/widget/dynamic_shortcuts/)
#          and chmod +x it -- tapping it starts the server and opens the
#          browser at http://127.0.0.1:8000/. Works copied, symlinked, or in-repo.
# Desktop: sh playtest/netframe.sh
#
# Deliberately POSIX sh with no shebang dependencies beyond /bin/sh, because
# Termux has no /usr/bin/env. If your Termux refuses to execute it, run it as
# `sh ~/.shortcuts/netframe` instead.
set -eu

PY=$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)
if [ -z "$PY" ]; then
    echo "No python found. On Termux: pkg install python" >&2
    exit 1
fi

SELF=$0
case "$SELF" in
    */*) ;;
    *)
        if [ ! -e "$SELF" ] && [ ! -L "$SELF" ]; then
            SELF=$(command -v -- "$SELF" 2>/dev/null || printf '%s' "$SELF")
        fi
        ;;
esac
depth=0
while [ -L "$SELF" ] && [ "$depth" -lt 40 ]; do
    depth=$((depth + 1))
    DIR=$(CDPATH= cd -P -- "$(dirname -- "$SELF")" && pwd -P)
    BASE=$(basename -- "$SELF")
    TARGET=$(readlink "$DIR/$BASE" 2>/dev/null || true)
    [ -n "$TARGET" ] || break
    case "$TARGET" in
        /*) SELF=$TARGET ;;
        *)  SELF="$DIR/$TARGET" ;;
    esac
done
if [ -L "$SELF" ]; then
    RESOLVED=$("$PY" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$SELF" 2>/dev/null || true)
    [ -n "$RESOLVED" ] && SELF=$RESOLVED
fi

HERE=$(CDPATH= cd -P -- "$(dirname -- "$SELF")" && pwd -P)
ROOT=$(dirname -- "$HERE")

find_root() {
    for cand in "$1" "$2" "$HOME/mobileSuitGame"; do
        if [ -n "$cand" ] && [ -f "$cand/playtest/netframe.sh" ] && [ -f "$cand/playtest/server/__main__.py" ]; then
            (CDPATH= cd -P -- "$cand" && pwd -P)
            return 0
        fi
    done
    for cand in "$HOME"/* "$HOME"/*/*; do
        case "$cand" in "$HOME/storage" | "$HOME/storage/"*) continue ;; esac
        if [ -f "$cand/playtest/netframe.sh" ] && [ -f "$cand/playtest/server/__main__.py" ]; then
            (CDPATH= cd -P -- "$cand" && pwd -P)
            return 0
        fi
    done
    return 1
}

ROOT=$(find_root "$ROOT" "${NETFRAME_DIR:-}" || true)
if [ -z "$ROOT" ]; then
    echo "Could not locate the mobileSuitGame repository. Set NETFRAME_DIR=/path/to/mobileSuitGame" >&2
    exit 1
fi

PORT="${NETFRAME_PORT:-8000}"
URL="http://127.0.0.1:${PORT}/"

cd "$ROOT"

# Android suspends background processes aggressively; a wake lock keeps the
# server alive while you are reading a card. Harmless if not installed.
if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
    trap 'termux-wake-unlock 2>/dev/null || true' EXIT INT TERM
fi

# Open the browser as soon as the port answers, then hand the terminal to the
# server so Ctrl-C (or closing the Termux session) stops it.
(
    tries=0
    while [ "$tries" -lt 40 ]; do
        if "$PY" - "$PORT" <<'PROBE' 2>/dev/null
import socket, sys
probe = socket.socket()
probe.settimeout(0.4)
sys.exit(0 if probe.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PROBE
        then
            if command -v termux-open-url >/dev/null 2>&1; then
                termux-open-url "$URL"
            elif command -v xdg-open >/dev/null 2>&1; then
                xdg-open "$URL" >/dev/null 2>&1
            elif command -v am >/dev/null 2>&1; then
                am start -a android.intent.action.VIEW -d "$URL" >/dev/null 2>&1
            else
                echo "Open $URL in your browser."
            fi
            exit 0
        fi
        tries=$((tries + 1))
        sleep 0.5
    done
    echo "Server did not come up on port $PORT; open $URL by hand." >&2
) &

PYTHONPATH="${ROOT}${PYTHONPATH:+:$PYTHONPATH}" exec "$PY" -m playtest.server --port "$PORT" "$@"
