"""M2 ownership contract. Run python3 checks/m2.py. No Rust or network required."""
import sqlite3
import unittest

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE users (
    id TEXT PRIMARY KEY NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
    quota INTEGER NOT NULL DEFAULT 1 CHECK(quota > 0)
);
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL REFERENCES users(id),
    UNIQUE(id,owner)
);
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    sid INTEGER NOT NULL,
    owner TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    FOREIGN KEY(sid,owner) REFERENCES sessions(id,owner)
);
INSERT INTO users(id,role) VALUES ('alice','admin'), ('bob','user');
"""


class Host:
    def __init__(self, db):
        self.db = db
        # Test stand-ins for previously authenticated server-side sessions.
        self.logins = {"token-A": "alice", "token-B": "bob"}

    def call(self, token, action, **payload):
        uid = self.logins.get(token)
        actor = self.db.execute("SELECT role FROM users WHERE id=?", (uid,)).fetchone()
        if not actor or {"user_id", "owner", "role"} & payload.keys():
            raise PermissionError()
        with self.db:
            if action == "session":
                return self.db.execute("INSERT INTO sessions(owner) VALUES (?)", (uid,)).lastrowid
            if action == "job":
                cur = self.db.execute(
                    """INSERT INTO jobs(sid,owner)
                       SELECT id,owner FROM sessions WHERE id=? AND owner=?""",
                    (payload["sid"], uid))
                if cur.rowcount == 1:
                    return cur.lastrowid
            elif action == "read":
                row = self.db.execute("SELECT state FROM jobs WHERE id=? AND owner=?",
                                      (payload["job"], uid)).fetchone()
                if row:
                    return row[0]
            elif action == "cancel":
                cur = self.db.execute("UPDATE jobs SET state='cancelled' WHERE id=? AND owner=?",
                                      (payload["job"], uid))
                if cur.rowcount == 1:
                    return
            elif action == "quota" and actor[0] == "admin":
                cur = self.db.execute("UPDATE users SET quota=? WHERE id=?",
                                      (payload["limit"], payload["target"]))
                if cur.rowcount == 1:
                    return
            raise PermissionError()


class Ownership(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.call = Host(self.db).call
        self.a, self.b = "token-A", "token-B"
        self.sid = self.call(self.b, "session")
        self.job = self.call(self.b, "job", sid=self.sid)

    def test_bound_to_verified_identity(self):
        sid = self.call(self.a, "session")
        self.call(self.a, "job", sid=sid)
        self.assertEqual(self.db.execute("SELECT owner FROM jobs ORDER BY id").fetchall(),
                         [("bob",), ("alice",)])

    def test_untrusted_identity(self):
        self.assertRaises(PermissionError, self.call, "unknown", "session")
        for key, value in (("owner", "alice"), ("user_id", "alice"), ("role", "admin")):
            self.assertRaises(PermissionError, self.call, self.b, "session", **{key: value})

    def test_private_in_both_directions(self):
        sid = self.call(self.a, "session")
        job = self.call(self.a, "job", sid=sid)
        for intruder, owner, s, j in [(self.a, self.b, self.sid, self.job),
                                      (self.b, self.a, sid, job)]:
            self.assertRaises(PermissionError, self.call, intruder, "job", sid=s)
            self.assertRaises(PermissionError, self.call, intruder, "read", job=j)
            self.assertRaises(PermissionError, self.call, intruder, "cancel", job=j)
            self.assertEqual(self.call(owner, "read", job=j), "pending")
            self.call(owner, "cancel", job=j)
            self.assertEqual(self.call(owner, "read", job=j), "cancelled")

    def test_database_enforces_owner_pair(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO jobs(sid,owner) VALUES (?, 'alice')", (self.sid,))

    def test_admin_quota(self):
        self.assertRaises(PermissionError, self.call, self.b, "quota", target="bob", limit=20)
        self.assertEqual(self.db.execute("SELECT quota FROM users WHERE id='bob'").fetchone(), (1,))
        self.call(self.a, "quota", target="bob", limit=2)
        self.assertEqual(self.db.execute("SELECT quota FROM users WHERE id='bob'").fetchone(), (2,))


if __name__ == "__main__":
    unittest.main(verbosity=2)
