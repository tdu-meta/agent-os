#!/usr/bin/env bash
# Interactive, disposable meeting exercise. Phone access is explicit.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
if [[ $# -gt 1 || ( $# -eq 1 && "$1" != --tailscale ) ]]; then
    echo "用法：bash run-m12.sh [--tailscale]" >&2
    exit 2
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "需要 Python 3.11+")'
(cd runtime/Agent-OS-Runtime && cargo build --locked --target-dir "$PWD/target")
exec python3 -B checks/m12_demo.py "$@"
