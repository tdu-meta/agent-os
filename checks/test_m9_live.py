"""Exercise checkpoint APIs on a real Rust Host with no external inference."""
from pathlib import Path
import secrets
import tempfile
import threading
import time
import unittest

if __package__:
    from .m7_live import Fixture, MOCK, PROMPT, host, server
else:
    from m7_live import Fixture, MOCK, PROMPT, host, server


class CheckpointAPI(unittest.TestCase):
    def test_owner_snapshot_restart_and_duplicate(self):
        requested, release = threading.Event(), threading.Event()

        class GatedModel(Fixture):
            def reply(self, code, text, mime="text/plain"):
                if code == 200:
                    requested.set()
                    if not release.wait(5):
                        return super().reply(503, "")
                return super().reply(code, text, mime)

        accounts = [dict(user_id=user, role=role, token=secrets.token_hex(32))
                    for user, role in (("first", "admin"), ("second", "user"))]
        endpoint = "checkpoint?session=main"
        message = dict(session="main", request_id="q", kind="model", text=PROMPT)
        memory = dict(expected_revision=0, personal_memory="personal")
        note = dict(session="main", kind="memory", name="session.md", value="rule")
        file = dict(session="main", kind="artifact", name="review.md", value="票据 B17")
        with tempfile.TemporaryDirectory() as folder:
            with server(GatedModel) as fixture:
                port = fixture.server_port
                fixture.online = True
                fixture.bad_request = threading.Event()
                with host(Path(folder), accounts, port, "fixture") as api:
                    api(0, endpoint, status=404)
                    for user, session in [(0, "main"), (1, "main"), (1, "private")]:
                        api(user, "messages", dict(session=session, request_id="init",
                                                   kind="ask", text="ping"), 202)
                    api(0, "checkpoint?session=private", status=404)
                    self.assertEqual(api(0, "personal-memory", memory), {"memory_revision": 1})
                    api(0, "personal-memory", dict(memory, personal_memory="stale"), 409)
                    api(0, "personal-memory", dict(memory, expected_revision=1,
                                                    personal_memory="🧪" * 4097), 400)
                    api(0, "resources", note)
                    api(0, "resources", file)
                    task = api(0, "messages", message, 202)["task"]
                    try:
                        self.assertTrue(requested.wait(4))
                        self.assertEqual(api(0, endpoint)["revision"], 0)
                        api(0, "resources", dict(file, value="later edit"))
                    finally:
                        release.set()
                    deadline = time.monotonic() + 5
                    while (snapshot := api(0, endpoint))["revision"] == 0:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.05)
                    self.assertFalse(fixture.bad_request.is_set())
                    self.assertEqual(snapshot, dict(revision=1, task=task, prompt=PROMPT,
                                                    answer=MOCK, session_note="rule",
                                                    review_md=file["value"], memory_revision=1,
                                                    personal_memory="personal"))

            # Stop the old model as well as the Host. Restore only from SQLite.
            with host(Path(folder), accounts, port, "fixture") as api:
                self.assertEqual(api(0, "messages", message, 202), dict(task=task, duplicate=True))
                self.assertEqual(api(0, endpoint), snapshot)
                self.assertEqual(api(1, endpoint), dict(revision=0, task=None, prompt=None,
                                                       answer=None, session_note=None,
                                                       review_md=None, memory_revision=0,
                                                       personal_memory=None))
                events = api(0, "events?session=main")
                self.assertEqual([e["text"] for e in events if e["task"] == task
                                  and e["stage"] == "answer"], [MOCK])


if __name__ == "__main__":
    unittest.main(verbosity=2)
