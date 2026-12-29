#!/usr/bin/env bash
# Opt in to one isolated Docker container and a disposable Host, using synthetic data.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
if [[ $# -gt 1 ]]; then echo 'Usage: bash run-m11.sh [python:3.12-slim]' >&2; exit 2; fi
image="${1:-python:3.12-slim}"
for tool in python3 cargo docker; do
    if ! command -v "$tool" >/dev/null; then echo "缺少 $tool。请查看 M11.md。" >&2; exit 2; fi
done
export PYTHONDONTWRITEBYTECODE=1
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "请使用 Python 3.11+")'
# Fail early if the tag or local daemon is unavailable. Do not use a remote context.
python3 - "$image" <<'PY'
import sys, tempfile
sys.path.insert(0, 'checks')
from m11_docker import command, docker
tag = sys.argv[1]
try:
    command(tag)
except ValueError as e:
    raise SystemExit(str(e))
try:
    with tempfile.TemporaryDirectory() as cfg:
        docker(cfg, 'image', 'inspect', '--format', '{{.Id}}', tag)
except RuntimeError:
    raise SystemExit('请确认本机 Docker 已启动、Unix 套接字可访问，且已有镜像 ' + tag + '。参见 M11.md。')
PY
(cd runtime/Agent-OS-Runtime && cargo build --locked --target-dir "$PWD/target")
exec python3 checks/m11_docker.py --run-local-docker --image "$image"
