#!/usr/bin/env python3
"""Run: python3 checks/m1_live.py > m1-evidence.json (Python 3.9+, macOS/Linux).

The host and its child use a fresh temporary SQLite database, separate from
the usual local instance. Exercises the HTTP log, not the browser or WebSocket.
"""
import argparse
import contextlib
import datetime
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def locate(root, binary, rebuild, tmp):
    if binary:
        require(binary.is_file() and os.access(binary, os.X_OK), "No executable at --binary")
        return binary.resolve()
    if not rebuild:
        for profile in ("debug", "release"):
            exe = root / "target" / profile / "agent-os-runtime"
            if exe.is_file() and os.access(exe, os.X_OK):
                return exe
    if not shutil.which("cargo"):
        raise FileNotFoundError("No local binary or cargo. Supply --binary or install Rust 1.90+.")
    dest = tmp / "target"
    subprocess.run(["cargo", "build", "--locked", "--bin", "agent-os-runtime",
                    "--target-dir", str(dest)], cwd=root, check=True,
                   timeout=900, stdout=sys.stderr)
    return dest / "debug" / "agent-os-runtime"


@contextlib.contextmanager
def host(binary, tmp):
    env = dict(os.environ, PORT="0", AGENT_OS_DB=str(tmp / "probe.db"), DEMO_MS="1800")
    proc = subprocess.Popen([str(binary)], start_new_session=True, cwd=tmp, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            require(sel.select(timeout=15), "Host startup timeout")
            banner = proc.stdout.readline(4096)
        match = re.search(rb"http://127[.]0[.]0[.]1:([0-9]+)\s", banner)
        require(match is not None, "Host did not announce a loopback port")
        yield int(match.group(1))
    finally:
        # A worker can still be running if a check failed.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        proc.stdout.close()


def request(port, path, body=None, status=200):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        data = json.dumps(body).encode() if body is not None else None
        conn.request("POST" if data else "GET", "/api/" + path, data,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        require(response.status == status, f"{path} returned HTTP {response.status}, expected {status}")
        return json.loads(raw) if status != 409 else None
    finally:
        conn.close()


def check(port, session, hold, result):
    def read(name, after=0):
        rows = request(port, "events?" + urlencode({"session": name, "after": after}))
        seq = [r["seq"] for r in rows]
        require(all(r["session"] == name and r["seq"] > after for r in rows)
                and seq == sorted(set(seq)), "Wrong session, invalid order, or duplicate event")
        return rows

    def until(task, stage):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            rows = read(session)
            result["trace"] = [{k: r[k] for k in ("seq", "task", "stage", "at")} for r in rows]
            if any(e["task"] == task and e["stage"] == stage for e in rows):
                return rows
            time.sleep(0.04)
        raise TimeoutError(f"No {stage} for task {task}")

    job = dict(session=session, request_id="work", kind="dispatch",
               text="TODO: alpha\nTODO: beta\nTODO: gamma")
    receipt = request(port, "messages", job, 202)
    require(receipt["duplicate"] is False, "Unexpected duplicate dispatch")
    task = receipt["task"]
    until(task, "running")
    q = dict(session=session, request_id="q", kind="ask", text="MVP 是什么意思？", hold_ms=hold)
    started = time.monotonic()
    query = request(port, "messages", q, 202)["task"]
    if not hold:
        instant = until(query, "answer")
        result["observed_answer_ms"] = round(1000 * (time.monotonic() - started))
        require(not any(e["stage"] == "returned" for e in instant), "Answer missed running worker")
    other = session + "-other"
    independent = request(port, "messages", dict(q, session=other, hold_ms=0, text="ping"), 202)
    other_rows = read(other)
    require(other_rows and other_rows[-1]["text"] == "pong" and
            all(e["task"] == independent["task"] for e in other_rows), "Cross-session interference")
    rows = until(task, "delivered")

    def event(t, stage):
        selected = [e for e in rows if e["task"] == t and e["stage"] == stage]
        require(len(selected) == 1, f"Expected one {stage} for {t}, got {len(selected)}")
        return selected[0]

    stages = ["registered", "dispatched", "ack", "running", "progress",
              "returned", "callback_queued", "delivered"]
    sequence = [event(task, s)["seq"] for s in stages]
    require(sequence == sorted(sequence), "Unexpected lifecycle ordering")
    answer = event(query, "answer")
    require("最小可行产品" in answer["text"], "Incorrect MVP answer")
    require(event(task, "running")["seq"] < event(query, "submitted")["seq"]
            < event(task, "returned")["seq"], "Question was not submitted during worker execution")
    left, right = ("callback_queued", "delivered") if hold else ("running", "returned")
    require(event(task, left)["seq"] < answer["seq"] < event(task, right)["seq"],
            "Unexpected answer/callback sequence")
    delivered = event(task, "delivered")
    require(delivered["text"].splitlines()[1:] == ["1. alpha", "2. beta", "3. gamma"],
            "Unexpected extraction result")
    require(read(session, answer["seq"]) == [e for e in rows if e["seq"] > answer["seq"]],
            "Cursor replay mismatch")
    duplicate = request(port, "messages", job, 202)
    require(duplicate == {"duplicate": True, "task": task}, "Idempotent retry failed")
    request(port, "messages", dict(job, text="changed"), 409)
    require(read(session) == rows and read(other) == other_rows, "Retry or callback altered unrelated history")
    result["passed"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1] /
                        "runtime" / "Agent-OS-Runtime")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--binary", type=Path)
    group.add_argument("--rebuild", action="store_true")
    args = parser.parse_args()
    report = {"probe": "M1 HTTP event log", "platform": platform.system(),
              "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "passed": False, "cases": []}
    try:
        with tempfile.TemporaryDirectory(prefix="agent-os-m1-") as directory:
            tmp = Path(directory)
            binary = locate(args.root.resolve(), args.binary, args.rebuild, tmp)
            report["binary_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
            with host(binary, tmp) as port:
                require(request(port, "health").get("ok") is True, "Host health failed")
                require(request(port, "sessions") == [], "Expected a fresh instance")
                for name, hold in [("immediate", 0), ("busy", 3600)]:
                    case = {"session": name, "hold_ms": hold, "passed": False}
                    report["cases"].append(case)
                    check(port, name, hold, case)
            report["passed"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
