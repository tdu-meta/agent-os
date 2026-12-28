#!/usr/bin/env python3
"""Save the single-user Mac demo's visible event history locally. Run before Ctrl+C."""
import argparse
import http.client
import json
from pathlib import Path
import tempfile
from urllib.parse import urlencode


def read(port, path):
    # Fixed IPv4 loopback only. No proxy, redirects, database or account access.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/api/" + path)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        return json.loads(response.read())
    finally:
        conn.close()


def collect(port):
    health = read(port, "health")
    if not isinstance(health, dict) or health.get("worker") != "local-demo":
        raise ValueError("未识别到本机 Agent OS 演示服务")
    sessions = read(port, "sessions")
    if not isinstance(sessions, list) or not all(isinstance(n, str) for n in sessions):
        raise ValueError("会话列表格式无效")
    history = {}
    for name in sessions:
        rows = history[name] = []
        cursor = 0
        while True:
            batch = read(port, "events?" + urlencode({"session": name, "after": cursor}))
            if not isinstance(batch, list):
                raise ValueError("事件格式无效")
            if not batch:
                break
            for row in batch:
                if (not isinstance(row, dict) or row.get("session") != name or
                        not isinstance(row.get("seq"), int) or row["seq"] <= cursor):
                    raise ValueError("会话或事件顺序校验失败")
                cursor = row["seq"]
                rows.append(row)
    return history


def main():
    parser = argparse.ArgumentParser(description="等任务完成后，在 Mac 本机另开终端运行。只读取单用户演示记录，保存到个人主目录。")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口无效")
    try:
        data = collect(args.port)
        if not data:
            raise ValueError("当前没有会话")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=Path.home(),
                                         prefix="Agent-OS-M1-", suffix=".json", delete=False) as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        if json.loads(Path(f.name).read_text(encoding="utf-8")) != data:
            raise ValueError("文件复核失败")
    except (ValueError, OSError, http.client.HTTPException) as err:
        raise SystemExit(f"未完成导出。请保持演示服务运行并核对端口。{err}") from None
    print(f"已保存 {len(data)} 个会话，{sum(map(len, data.values()))} 条事件。文件位于 {f.name}")


if __name__ == "__main__":
    main()
