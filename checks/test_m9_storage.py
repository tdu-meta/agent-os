"""Test the actual Host SQL in temporary, owned databases. No API or worker."""
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

RUNTIME = Path(__file__).resolve().parents[1] / "runtime" / "Agent-OS-Runtime"
SQL = {p.stem: p.read_text() for p in (RUNTIME / "src/checkpoint_sql").glob("*.sql")}


def connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


def commit_turn(db, values):
    """Return the persisted revision only after commit, including exact replay."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(SQL["save"], values).rowcount == 1:
            task, answer = values[2], values[4]
            db.execute("UPDATE tasks SET status='replying' WHERE id=?", (task,))
            db.execute("""INSERT INTO replies(session,task,stage,body,ready)
                          SELECT session,id,'answer',?,0 FROM tasks WHERE id=?""",
                       (answer, task))
        row = db.execute(SQL["verify"], values).fetchone()
        if not row:
            raise ValueError("unowned, stale or conflicting turn")
    return row[0]


class Checkpoints(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "host.db"
        self.db = db = connect(self.path)
        self.addCleanup(db.close)
        for file in ("src/schema.sql", "migrations/001_ownership.sql"):
            db.executescript((RUNTIME / file).read_text())
        db.executescript(SQL["schema"])
        db.execute("INSERT INTO users VALUES('a','admin'),('b','user')")
        db.execute("""INSERT INTO owned_sessions VALUES
                      ('ka','a','main'),('kb','b','main'),('kc','b','review')""")
        db.executemany("""INSERT INTO tasks(session,request_id,kind,body,hold_ms,status)
                          VALUES(?,?,'model',?,0,'waiting_model')""",
                       [("kc","r1","Count open"), ("kc","r2","Who owns it?"),
                        ("kc","r3","List IDs"), ("ka","r1","Private")])
        self.first = ("b", "review", 1, 0, "2 open", "Count blocked", "B17\nC11")
        self.second = ("b", "review", 2, 1, "B17 unowned", None, None)

    def latest(self, user="b", name="review"):
        return self.db.execute(SQL["latest"], (user, name)).fetchone()

    def test_reopen_replay_and_followup_without_worker(self):
        self.assertEqual(commit_turn(self.db, self.first), 1)
        self.db.close()  # A new connection has only the Host database.
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(SQL["schema"])
        self.assertEqual(self.latest(), (1, 1, "Count open", *self.first[4:], 0, None))
        self.assertEqual(commit_turn(self.db, self.second), 2)
        self.assertEqual(commit_turn(self.db, self.first), 1)  # old, lost ACK
        self.assertEqual(self.latest()[:6], (2, 2, "Who owns it?", "B17 unowned",
                                             "Count blocked", "B17\nC11"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM replies").fetchone(), (2,))
        for changed in [self.first[:4] + ("other",) + self.first[5:],
                        self.first[:-1] + ("other",), self.second[:-1] + ("",),
                        self.first[:3] + (2,) + self.first[4:]]:
            with self.assertRaises(ValueError):
                commit_turn(self.db, changed)
        commit_turn(self.db, ("b", "review", 3, 2, "clear", "", ""))
        self.assertEqual(self.latest()[4:6], ("", ""))

    def test_uncommitted_turn_invisible_and_lost_on_close(self):
        with closing(connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(writer.execute(SQL["save"], self.first).rowcount, 1)
            self.assertEqual(self.latest()[0], 0)
        self.assertEqual(self.latest()[0], 0)
        self.assertEqual(commit_turn(self.db, self.first), 1)

    def test_queue_failure_rolls_back_turn_file_and_task(self):
        self.db.executescript("""CREATE TEMP TRIGGER reject BEFORE INSERT ON replies
                                 BEGIN SELECT RAISE(ABORT,'test'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            commit_turn(self.db, self.first)
        self.assertEqual(self.latest()[0:6], (0, None, None, None, None, None))
        self.assertEqual(self.db.execute("SELECT status FROM tasks WHERE id=1").fetchone(),
                         ("waiting_model",))

    def test_owner_and_personal_memory_scopes(self):
        def put(*args):
            return self.db.execute(SQL["put_personal"], args).rowcount

        self.assertEqual(put("b", 0, "private"), 1)
        self.assertEqual(put("b", 0, "stale"), 0)
        self.assertEqual(put("missing", 0, "other"), 0)
        self.assertEqual(put("b", 1, "personal"), 1)
        commit_turn(self.db, self.first)
        self.assertEqual(self.latest()[6:], (2, "personal"))
        self.assertEqual(self.latest("b", "main")[4:], (None, None, 2, "personal"))
        self.assertEqual(self.latest("a", "main")[4:], (None, None, 0, None))
        for user, name in (("a", "review"), ("a", "kc"), ("b", "kc")):
            self.assertIsNone(self.latest(user, name))
        for user, name, task in (("a", "review", 1), ("a", "main", 2),
                                 ("b", "main", 2), ("b", "review", 4),
                                 ("b", "review", 999)):
            with self.assertRaises(ValueError):
                commit_turn(self.db, (user, name, task, *self.first[3:]))
        self.assertEqual(self.latest()[0], 1)

    def test_reject_unrelated_or_finished_task(self):
        self.db.execute("UPDATE tasks SET kind='ask' WHERE id=1")
        with self.assertRaises(ValueError):
            commit_turn(self.db, self.first)
        self.db.execute("UPDATE tasks SET kind='model',status='failed' WHERE id=1")
        with self.assertRaises(ValueError):
            commit_turn(self.db, self.first)
        self.assertEqual(self.latest()[0], 0)

    def test_utf8_byte_limit_and_no_binary_payload(self):
        full = "🧪" * 4096
        for index in (4, 5, 6):
            for bad in (full + "x", b"binary"):
                values = list(self.first)
                values[index] = bad
                with self.assertRaises(sqlite3.IntegrityError):
                    commit_turn(self.db, values)
        self.assertEqual(commit_turn(self.db, self.first[:-1] + (full,)), 1)
        self.assertEqual(self.latest()[5], full)

    def test_two_writers_with_same_base_only_one_commits(self):
        gate = Barrier(2, timeout=5)

        def race(args):
            with closing(connect(self.path)) as db:
                gate.wait()
                try:
                    return commit_turn(db, args)
                except ValueError:
                    return 0

        rival = ("b", "review", 2, 0, "rival", "new rule", "other")
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(race, [self.first, rival])), [0, 1])
        snapshot = self.latest()
        winner = self.first if snapshot[1] == 1 else rival
        self.assertEqual(snapshot[3:6], winner[4:])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM replies").fetchone(), (1,))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
