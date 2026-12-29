#!/usr/bin/env bash
# Build and run a disposable Host + local Docker probe. Pull only when opted in.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
for tool in python3 cargo docker; do
    if ! command -v "$tool" >/dev/null; then echo "缺少 $tool。请查看 M11.md。" >&2; exit 2; fi
done
export PYTHONDONTWRITEBYTECODE=1
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "请使用 Python 3.11+")'
# Keep the old positional Python image argument.
if [[ $# -gt 0 && "$1" != -* ]]; then set -- --image "$@"; fi
exec python3 checks/m11_docker.py --run-local-docker --build "$@"
