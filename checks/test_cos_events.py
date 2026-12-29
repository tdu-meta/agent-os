"""Exercise the CoS fork and join with synthetic sessions and no clock or I/O."""
import copy
import json
import unittest

from cos import COS, SID, plan, react, pending, recoveries


class EventDispatch(unittest.TestCase):
    def setUp(self):
        self.rows = {
            sid: dict(id=sid, type="session", title=f"[Milestone] {m} test",
                      status="待验证", checks=["evidence"], done=[False],
                      issue="", v=1, updated=0)
            for m, sid in SID.items()
        }
        self.rows[COS] = dict(id=COS, type="session", status="执行中", updated=0)
        self.state = {}
        self.serial = 0
        for m in ("M1", "M2", "M3"):
            self.accept(m)

    def accept(self, m):
        row = self.rows[SID[m]]
        row.update(status="已通过", issue="observed", done=[True], v=row["v"] + 1)

    def send(self, kind, m, *actions, attempt=None, key=None):
        self.serial += 1
        event = dict(id=key or f"event-{self.serial}", kind=kind, milestone=m)
        if attempt is not None:
            event["attempt"] = attempt
        before = copy.deepcopy((self.rows, self.state, event))
        result = react(self.rows, self.state, event)
        self.assertEqual(before, (self.rows, self.state, event))
        # Cross a persistence boundary on every delivery, including duplicates.
        self.state = json.loads(json.dumps(result, allow_nan=False))
        self.assertCountEqual(self.state["actions"], actions, event)

    def fork(self):
        self.send("validation", "M3", "implement:M4", "implement:M5", key="fork")

    def join(self, first, last):
        self.fork()
        for m in (last, first):
            self.send("agent_done", m, f"test:{m}", attempt=1)
        for m in (first, last):
            self.send("tests_passed", m, f"review:{m}", attempt=1)
        self.assertEqual(plan(self.rows)["M6"]["waiting_for"], ["M4", "M5"])
        self.accept(first)
        self.send("validation", first)
        self.assertEqual(plan(self.rows)["M6"]["waiting_for"], [last])
        self.accept(last)
        self.send("validation", last, "implement:M6", key="join")
        self.send("validation", last, key="join")
        self.send("validation", first)
        self.send("agent_done", "M6", "test:M6", attempt=1)
        self.send("tests_passed", "M6", "review:M6", attempt=1)
        self.accept("M6")
        self.send("validation", "M6", "implement:M7")
        self.accept("M7")
        self.send("validation", "M7", "implement:M8", "implement:M9")
        self.send("resume", "M7")

    def test_harness_graph(self):
        self.join("M4", "M5")
        for first, last, successors in (("M9", "M8", ["implement:M10", "implement:M11"]),
                                         ("M10", "M11", ["implement:M12"])):
            self.accept(first)
            self.send("validation", first)
            self.assertEqual(pending(self.state), ["implement:" + last])
            self.accept(last)
            self.send("validation", last, *successors)
            self.assertEqual(pending(self.state), successors)
        self.accept("M12")
        self.send("validation", "M12")
        self.assertEqual(recoveries(self.rows, dict(flow=self.state)), [])

    def test_old_workbench_sees_only_new_milestones(self):
        for n in range(4, 8):
            self.accept(f"M{n}")
        old = {f"M{n}": 2 for n in range(1, 8)}
        self.state = {"versions": old, "seen": ["original"]}
        self.assertEqual(recoveries(self.rows, dict(flow=self.state)), ["validation"])
        self.send("resume", "M8", "implement:M8", "implement:M9", key="install")
        self.send("resume", "M8", key="install")
        self.assertEqual(pending(self.state), ["implement:M8", "implement:M9"])
        self.assertEqual(recoveries(self.rows, dict(flow=self.state)), ["unfinished"])

    def test_join_when_m4_is_accepted_first(self):
        self.join("M4", "M5")

    def test_join_when_m5_is_accepted_first(self):
        self.join("M5", "M4")

    def test_retry_discards_old_results_and_keeps_sibling_running(self):
        self.fork()
        self.send("agent_done", "M5", "test:M5", attempt=1)
        self.send("tests_failed", "M5", "implement:M5", attempt=1, key="failure")
        self.send("tests_failed", "M5", attempt=1, key="failure")
        self.send("agent_done", "M5", attempt=1)
        self.send("agent_done", "M4", "test:M4", attempt=1)
        self.send("agent_done", "M5", "test:M5", attempt=2)
        for kind in ("tests_failed", "tests_passed"):
            self.send(kind, "M5", attempt=1)
        self.send("tests_passed", "M5", "review:M5", attempt=2)
        self.send("tests_passed", "M4", "review:M4", attempt=1)

    def test_duplicate_and_out_of_order_events_do_not_create_work(self):
        self.fork()
        self.send("validation", "M3", key="fork")
        self.send("tests_passed", "M4", attempt=1)
        self.send("tests_failed", "M4", attempt=1)
        self.send("agent_done", "M6", attempt=1)
        self.send("agent_done", "M4", "test:M4", attempt=1, key="done")
        self.send("agent_done", "M4", attempt=1, key="done")
        self.send("agent_done", "M4", attempt=1)
        self.send("tests_passed", "M4", "review:M4", attempt=1)
        self.send("tests_passed", "M4", attempt=1)
        self.send("tests_failed", "M4", attempt=1)

    def test_unknown_and_unbound_results_do_not_advance(self):
        self.fork()
        self.send("agent_done", "M99", attempt=1)
        self.send("unexpected", "M5", attempt=1)
        self.send("agent_done", "M5")
        self.send("agent_done", "M5", "test:M5", attempt=1)
        self.send("tests_passed", "M5")
        self.send("tests_passed", "M5", "review:M5", attempt=1)

    def test_global_pause_and_resume(self):
        self.rows[COS]["status"] = "已暂停"
        self.send("validation", "M3")
        self.rows[COS]["status"] = "执行中"
        self.send("resume", "M3", "implement:M4", "implement:M5")

    def test_individual_pause_leaves_sibling_eligible(self):
        self.rows[SID["M4"]]["status"] = "已暂停"
        self.send("validation", "M3", "implement:M5")
        self.send("agent_done", "M4", attempt=1)
        self.rows[SID["M4"]]["status"] = "待验证"
        self.send("resume", "M4", "implement:M4")

    def test_restart_expiry_and_validation_during_lease(self):
        self.fork()
        state = dict(flow=self.state, lease="simulated", until=10**16)
        self.assertEqual(recoveries(self.rows, state), [])
        state.update(until=1)
        self.assertEqual(recoveries(self.rows, state), ["expired", "unfinished"])
        state.update(lease="")
        self.rows[SID["M4"]]["v"] += 1
        self.assertEqual(recoveries(self.rows, state), ["validation", "unfinished"])
        self.send("resume", "M4", "implement:M4")
        self.send("agent_done", "M4", attempt=1)
        self.assertEqual(self.state["slots"]["M4"]["attempt"], 2)
        self.assertCountEqual(pending(self.state), ["implement:M4", "implement:M5"])

    def test_wait_is_quiet_until_new_input(self):
        self.fork()
        for m in ("M4", "M5"):
            self.state = react(self.rows, self.state, dict(
                id=m+"-wait", kind="wait", milestone=m, attempt=1, reason="needs device"))
        self.assertEqual(recoveries(self.rows, dict(flow=self.state)), [])
        self.send("resume", "M4")
        self.assertEqual(pending(self.state), [])
        self.send("retry", "M5", "implement:M5", attempt=1)
        self.send("retry", "M5", attempt=1)
        self.assertEqual(pending(self.state), ["implement:M5"])

    def test_incomplete_evidence_cannot_unlock_join(self):
        self.fork()
        self.accept("M4")
        self.accept("M5")
        self.rows[SID["M5"]]["issue"] = ""
        self.assertEqual(plan(self.rows)["M5"]["state"], "review-evidence")
        self.assertEqual(plan(self.rows)["M6"]["waiting_for"], ["M5"])
        self.send("validation", "M5")
        self.accept("M5")
        self.send("validation", "M5", "implement:M6")


if __name__ == "__main__":
    unittest.main()
