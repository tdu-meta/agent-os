#!/bin/bash
set -eu
cd "$(dirname "$0")"
bash -n runtime/Agent-OS-Runtime/run-mac.sh
bash -n run-m6.sh
python3 -m unittest discover -s checks -p 'test_cos*.py'
for test in checks/m2.py checks/m2_migration.py checks/m2_queries.py checks/m3.py checks/m5.py checks/m5_owned_queue.py checks/m6.py; do python3 "$test"; done
node --test checks/m4.mjs
python3 checks/m7.py
