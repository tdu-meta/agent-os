"""Use a new ephemeral Linux/macOS loopback Host and a synthetic HOME."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from m1_live import host, request


with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    with host(Path(sys.argv[1]).resolve(), tmp) as port:
        for name in ["A + & 会议", "B"]:
            for i in range(45):
                request(port, "messages", dict(session=name, kind="ask", request_id=str(i),
                                               text="ping"), 202)
        for _ in range(2):
            subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1]/"export-m1.py"),
                            "--port", str(port)], env=dict(os.environ, HOME=directory),
                           check=True, stdout=subprocess.PIPE)
        files = list(tmp.glob("Agent-OS-M1-*.json"))
        assert len(files) == 2
        for file in files:
            assert file.stat().st_mode & 0o077 == 0
            data = json.loads(file.read_text())
            assert set(data) == {"A + & 会议", "B"}
            for name, rows in data.items():
                assert len(rows) == 135 and all(r["session"] == name for r in rows)
                assert len(set(r["seq"] for r in rows)) == len(rows)
        assert data == json.loads(files[0].read_text())
print("PASS local export: two sessions, 270 events, pagination, private file mode, repeat without overwrite")
