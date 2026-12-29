#!/usr/bin/env bash
# No credentials. The SDK runs against a mock transport in memory.
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1
python3 -c 'import openai, httpx2'
(cd runtime/Agent-OS-Runtime && cargo build --locked)
AGENT_OS_TEST_M8_BINARY=1 python3 -m unittest discover -s checks -p 'test_m8*.py' -v
python3 checks/test_m9_storage.py
python3 checks/test_m9_live.py
