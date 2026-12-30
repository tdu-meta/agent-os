#!/usr/bin/env bash
# Dedicated local plan connection. No metered provider keys or shared credentials.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
unset OPENAI_API_KEY OPENAI_ADMIN_KEY OPENAI_LOG OPENAI_CUSTOM_HEADERS OPENAI_ORG_ID OPENAI_PROJECT_ID OPENAI_BASE_URL MODEL_API_KEY
unset SSLKEYLOGFILE
case "${1:-}" in
  ''|--status|--disconnect|--connect|--check|--workspace|--probe|--help|-h) ;;
  *) echo '用法：bash run-chatgpt.sh [--probe|--workspace|--status|--connect|--disconnect|--check]' >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo '一次只接受一个选项。' >&2; exit 2; fi
python3 -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "需要 Python 3.11+")'
venv="$PWD/harness/.venv"
if [[ ! -e $venv ]]; then python3 -I -m venv "$venv"; fi
py="$venv/bin/python3"
if ! "$py" -I -B -c 'from importlib.metadata import version
from pathlib import Path
for row in Path("harness/requirements.txt").read_text().splitlines():
    name, exact = row.split("==")
    if version(name) != exact: raise SystemExit(1)
import openai, httpx2, jwt, cryptography' 2>/dev/null; then
    "$py" -I -m pip install --disable-pip-version-check -r harness/requirements.txt
fi
case "${1:---probe}" in
  --probe|--workspace|--check)
    (cd runtime/Agent-OS-Runtime && cargo build --locked --target-dir "$PWD/target")
    ;;
esac
if [[ ${1:-} == --check ]]; then
  "$py" -B -m unittest discover -s checks -p 'test_m8_auth.py' -v
  exec "$py" -B -m unittest discover -s checks -p 'test_m12_account.py' -v
fi
exec "$py" -I -B checks/chatgpt_local.py "$@"
