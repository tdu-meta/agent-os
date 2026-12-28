#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
command -v cargo >/dev/null || { echo '请先准备 Rust 1.90+ 和 Cargo。'; exit 1; }
command -v python3 >/dev/null || { echo '需要 Python 3.9+'; exit 1; }
root="$PWD/runtime/Agent-OS-Runtime"
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
export CARGO_TARGET_DIR="$temp/target" AGENT_OS_DB="$temp/browser.db"
(cd "$root" && cargo build --locked)
evidence=$(mktemp -d "$PWD/M1-XXXXXX")/m1-evidence.json
echo "本机 HTTP 证据保存在 $evidence"
python3 checks/m1_live.py --binary "$CARGO_TARGET_DIR/debug/agent-os-runtime" | tee "$evidence"
echo '请在浏览器点「载入会议记录」「派发任务」「中途问 MVP」。确认先有直答，再自动收到一次待办。按 Ctrl+C 结束。'
echo '注意：退出将删除临时聊天库。需要保留记录时，等回传结束后，在同一目录另开终端运行 python3 export-m1.py，再退出。'
bash "$root/run-mac.sh"
