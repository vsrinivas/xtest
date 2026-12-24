#!/usr/bin/env bash
set -euo pipefail

SEMCODE_SRC="${SEMCODE_CWD:-/linux}"
SEMCODE_DB="${SEMCODE_DB:-/semcode-db}"
SEMCODE_SYNC_SECONDS="${SEMCODE_SYNC_SECONDS:-21600}"

mkdir -p "$SEMCODE_DB"

# Index in the background on startup and periodically so the MCP server is available immediately.
(
    while true; do
        echo "[semcode-index] Indexing $SEMCODE_SRC -> $SEMCODE_DB ..."
        if semcode-index -s "$SEMCODE_SRC" -d "$SEMCODE_DB"; then
            echo "[semcode-index] Done."
        else
            echo "[semcode-index] Failed (exit $?); will retry on next cycle." >&2
        fi
        sleep "$SEMCODE_SYNC_SECONDS"
    done
) &

export SEMCODE_CWD="$SEMCODE_SRC"
export SEMCODE_ARGS="--database $SEMCODE_DB"

exec python3 /app/kernel_mcp_noui.py \
    --transport streamable-http \
    --host "${KERNEL_MCP_HOST:-0.0.0.0}" \
    --port "${KERNEL_MCP_PORT:-8765}" \
    --opengrok-url "${OPENGROK_URL:-http://localhost:8080}" \
    --opengrok-project "${OPENGROK_PROJECT:-linux}" \
    --semcode-cmd "${SEMCODE_CMD:-semcode-mcp}" \
    --semcode-args "--database $SEMCODE_DB" \
    --semcode-cwd "$SEMCODE_SRC"
