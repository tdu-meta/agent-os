#!/usr/bin/env bash
# Explicit preparation and metering are separate. Never pass provider keys to build jobs.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
unset SSLKEYLOGFILE
case "${1:-}" in
  --prepare|--check)
    [[ $# == 1 ]] || { echo '准备或检查时不接受额外参数。' >&2; exit 2; }
    unset OPENAI_API_KEY MODEL_API_KEY OPENAI_ADMIN_KEY OPENAI_LOG OPENAI_CUSTOM_HEADERS
    ;;
  --allow-metered) ;;
  *) echo '安装并检查：bash run-m12-live.sh --prepare'
     echo '仅检查：bash run-m12-live.sh --check'
     echo '确认最多 3 次付费请求：bash run-m12-live.sh --allow-metered [--tailscale] [--gpt-model MODEL_ID] [--mac-account openai-api|chatgpt]'
     exit 2 ;;
esac
venv="$PWD/harness/.venv"
if [[ $1 == --prepare ]]; then
  python3 -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "需要 Python 3.11+")'
  if [[ ! -e $venv ]]; then python3 -I -m venv "$venv"; fi
  "$venv/bin/python3" -I -m pip install --disable-pip-version-check -r harness/requirements.txt
fi
if [[ -x $venv/bin/python3 ]]; then export PATH="$venv/bin:$PATH"; fi
(
  unset OPENAI_API_KEY MODEL_API_KEY OPENAI_ADMIN_KEY
  python3 -I -B -c 'from importlib.metadata import version
import sys
from pathlib import Path
if sys.version_info < (3, 11): sys.exit("需要 Python 3.11+")
for row in Path("harness/requirements.txt").read_text().splitlines():
    name, exact = row.split("==")
    if version(name) != exact: sys.exit(2)
import openai, httpx2' 2>/dev/null || {
    echo '请用 Python 3.11+ 运行 bash run-m12-live.sh --prepare。' >&2; exit 2;
  }
  cd runtime/Agent-OS-Runtime
  cargo build --locked --target-dir "$PWD/target"
)
if [[ $1 != --allow-metered ]]; then
  export PYTHONDONTWRITEBYTECODE=1
  exec python3 -B -m unittest discover -s checks -p 'test_m12_*.py' -v
fi
exec python3 -I -B checks/m12_live.py "$@"
