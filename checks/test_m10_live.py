"""Two synthetic owners, real Rust Host and a loopback-only model."""
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
import unittest

if __package__:
    from .m7_live import Fixture, MOCK, PROMPT, host, server
else:
    from m7_live import Fixture, MOCK, PROMPT, host, server


class ChildSessions(unittest.TestCase):
    def test_offline_delivery_restart_and_depth(self):
        accounts = [dict(user_id=u, role=r, token=secrets.token_hex(32))
                    for u, r in (("first", "admin"), ("second", "user"))]
        delegate = dict(parent="main", session="Reviewer", request_id="start", text=PROMPT)
        listing = "children?parent=main"
        child = "events?session=Reviewer"
        parent = "events?session=main"
        deep = dict(delegate, parent="Reviewer", session="Sub")
        with tempfile.TemporaryDirectory() as tmp, server(Fixture) as fixture:
            path = Path(tmp)
            fixture.online = True
            fixture.bad_request = threading.Event()
            params = path, accounts, fixture.server_port, "fixture"
            with host(*params) as api:
                created = api(0, "children", delegate, 202)
                self.assertEqual(created["depth"], 1)
                # No UI requests or subscriptions drive the handoff. Observe
                # only the committed DB, then disconnect the original Host.
                stop = time.monotonic() + 5
                with sqlite3.connect((path / "probe.db").as_uri() + "?mode=ro", uri=True) as db:
                    while not db.execute("SELECT 1 FROM events WHERE stage='child_result'").fetchone():
                        self.assertLess(time.monotonic(), stop)
                        time.sleep(.02)
                db.close()

            with host(*params) as api:
                def wait(session, stage, total):
                    deadline = time.monotonic() + 5
                    while True:
                        seen = [e for e in api(0, session) if e["stage"] == stage]
                        if len(seen) >= total:
                            self.assertEqual(len(seen), total)
                            return seen[-1]["text"]
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)

                self.assertEqual(api(0, listing), [dict(parent="main", session="Reviewer",
                                                        depth=1, pending_task=None)])
                self.assertEqual(api(1, listing), [])
                self.assertEqual(api(1, child), [])
                api(1, "children", delegate, 403)
                api(0, "children", dict(delegate, owner_id="second"), 422)
                self.assertEqual(api(0, "children", delegate, 202), dict(created, duplicate=True))
                api(0, "children", dict(delegate, text="changed"), 409)
                api(0, "children", dict(delegate, session="other"), 409)
                api(0, "children", dict(delegate, parent="adopt"), 409)
                self.assertEqual(wait(parent, "child_wake", 1), "Reviewer")
                self.assertEqual(wait(parent, "child_result", 1), MOCK)
                self.assertEqual(api(0, "checkpoint?session=Reviewer")["session_note"], PROMPT)

                # A direct follow-up is private to this child.
                api(0, "messages", dict(kind="model", session="Reviewer",
                                        text=PROMPT, request_id="direct"), 202)
                self.assertEqual(wait(child, "answer", 2), MOCK)
                self.assertEqual(wait(parent, "child_result", 1), MOCK)
                self.assertEqual(api(0, "children", deep, 202)["depth"], 2)
                api(0, "children", dict(deep, parent="Sub", session="TooDeep"), 409)
                self.assertNotIn("TooDeep", api(0, "sessions"))
                self.assertEqual(wait(child, "child_result", 1), MOCK)
                msg = {"from": "Sub", "to": "Reviewer", "request_id": "reply", "text": PROMPT}
                result = api(0, "session-messages", msg, 202)
                self.assertEqual(api(0, "session-messages", msg, 202), dict(result, duplicate=True))
                self.assertEqual(wait("events?session=Sub", "child_result", 1), MOCK)
                api(0, "session-messages", dict(msg, to="main", request_id="skip"), 404)
                self.assertEqual(wait(parent, "child_wake", 1), "Reviewer")
                self.assertFalse(fixture.bad_request.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
