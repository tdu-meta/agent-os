#!/usr/bin/env bash
# Isolated offline demo. This helper does not start SSH or modify network settings.
set -eu
umask 077
unset AGENT_OS_ACCOUNTS AGENT_OS_DB AGENT_OS_COMPUTE_OWNER AGENT_OS_COMPUTE_TOKEN
cd "$(dirname "$0")/runtime/Agent-OS-Runtime"
export PORT=18788
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}"
binary="$CARGO_TARGET_DIR/debug/agent-os-runtime"
case "${1:-}" in
  host)
    cargo build --locked
    tmp=$(mktemp -d /tmp/agent-os-m6.XXXXXXXX)
    trap 'rm -f "$tmp/pair" "$tmp/host.db" "$tmp/host.db.lock" "$tmp/host.db-shm" "$tmp/host.db-wal"; rmdir "$tmp"' EXIT
    openssl rand -hex 32 > "$tmp/pair"
    IFS= read -r AGENT_OS_COMPUTE_TOKEN < "$tmp/pair"
    export AGENT_OS_COMPUTE_TOKEN AGENT_OS_DB="$tmp/host.db"
    printf 'Host pairing file (private): %s/pair\n' "$tmp"
    printf 'Open http://127.0.0.1:18788/ and http://127.0.0.1:18788/api/health\n'
    "$binary"
    ;;
  compute)
    if [ -t 0 ]; then echo 'Pipe the temporary pairing file over SSH. See M6.md.' >&2; exit 2; fi
    IFS= read -r pair
    [[ "$pair" =~ ^[a-f0-9]{64}$ ]] || exit 2
    cargo build --locked </dev/null
    export AGENT_OS_COMPUTE_TOKEN="$pair" DEMO_MS=12000
    exec "$binary" --compute </dev/null
    ;;
  *) echo 'Usage: bash run-m6.sh host|compute' >&2; exit 2 ;;
esac
