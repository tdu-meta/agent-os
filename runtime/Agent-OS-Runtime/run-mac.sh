#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
if ! command -v cargo >/dev/null; then
    echo '需要 Rust 1.90+ 和 Cargo，安装说明见 README.md。'
    exit 1
fi
export PORT="${PORT:-8787}"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}"
cargo build --locked
"$CARGO_TARGET_DIR/debug/agent-os-runtime" &
host_pid=$!
trap 'kill "$host_pid" 2>/dev/null || true' EXIT
trap 'exit 130' INT TERM
for attempt in {1..40}; do
    if ! kill -0 "$host_pid" 2>/dev/null; then
        wait "$host_pid" || exit 1
        exit 1
    fi
    if curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"worker":"local-demo"'; then
        open "http://127.0.0.1:$PORT/" || echo "请手动打开 http://127.0.0.1:$PORT/"
        break
    fi
    sleep 0.2
done
wait "$host_pid"
