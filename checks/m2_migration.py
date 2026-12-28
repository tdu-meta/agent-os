"""Exercise migration 001 against the actual 0.1 schema on disposable SQLite databases."""
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'runtime' / 'Agent-OS-Runtime'
SCHEMA = (ROOT / 'src/schema.sql').read_text()
MIGRATION = (ROOT / 'migrations/001_ownership.sql').read_text()
TASK = "INSERT INTO tasks(session,request_id,kind,body,hold_ms,status) VALUES(?,?,'dispatch',?,0,'pending')"
EVENT = "INSERT INTO events(session,task,at,role,stage,text,progress) VALUES(?,?,1,'Host','submitted',?,0)"
REPLY = "INSERT INTO replies(session,task,stage,body,ready) VALUES(?,?,'ack',?,0)"


class OwnershipMigration(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.sql = self.db.execute
        self.legacy = self.sql(TASK, ('main','r1','legacy')).lastrowid
        for q in (EVENT,REPLY):
            self.sql(q, ('main',self.legacy,'legacy'))

    def bind(self):
        self.db.executescript(MIGRATION)
        self.sql("INSERT INTO users VALUES('a','admin'),('b','user')")
        self.sql("INSERT INTO owned_sessions VALUES('keyA','a','main'),('keyB','b','main')")
        self.ids = {}
        for uid, key in [('a','keyA'),('b','keyB')]:
            self.ids[uid] = self.sql(TASK, (key,'r1',uid)).lastrowid
            for query in (EVENT,REPLY):
                self.sql(query, (key,self.ids[uid],uid))

    def deny(self, query, *args):
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql(query, args)

    def snapshot(self):
        return [self.sql('SELECT * FROM '+table+' ORDER BY 1').fetchall()
                for table in ('tasks','events','replies')]

    def test_existing_data_retained_and_hidden_including_admin(self):
        before = self.snapshot()
        self.bind()
        for old, new in zip(before,self.snapshot()):
            self.assertEqual(old, new[:len(old)])
        for view in ('owned_tasks','owned_events','owned_replies'):
            self.assertEqual(self.sql('SELECT COUNT(*) FROM '+view).fetchone(), (2,))
        self.deny("INSERT INTO owned_sessions VALUES('main','a','other')")
        self.deny("UPDATE tasks SET status='running' WHERE id=?", self.legacy)
        self.deny(EVENT, 'main',self.legacy,'late')

    def test_same_session_and_request_id_scoped_per_user(self):
        self.bind()
        for uid in self.ids:
            for view, field in [('owned_tasks','body'),('owned_events','text'),('owned_replies','body')]:
                self.assertEqual(self.sql(f"SELECT {field} FROM {view} WHERE owner_id=? AND public_name='main'",
                                          (uid,)).fetchall(), [(uid,)])
        self.deny(TASK, 'keyA','r1','changed')
        self.deny("INSERT OR REPLACE INTO owned_sessions VALUES('other','a','main')")
        self.deny("INSERT OR REPLACE INTO owned_sessions VALUES('keyA','b','another')")

    def test_unknown_owner_and_unregistered_task_are_rejected(self):
        self.bind()
        self.deny("INSERT INTO owned_sessions VALUES('unbound','unknown','main')")
        self.deny("INSERT INTO owned_sessions VALUES('unbound',NULL,'main')")
        self.deny(TASK, 'unregistered','r2','unknown')
        self.deny(TASK, 'main','r2','legacy')
        self.deny("DELETE FROM users WHERE user_id='a'")
        self.deny("UPDATE owned_sessions SET owner_id='b' WHERE storage_key='keyA'")
        self.deny("INSERT INTO users VALUES('e','superuser')")

    def test_callback_and_task_routes_are_consistent(self):
        self.bind()
        for uid, wrong in [('a','keyB'),('b','keyA')]:
            tid = self.ids[uid]
            self.deny(EVENT, wrong, tid, 'bad')
            self.deny("INSERT INTO replies(session,task,stage,body,ready) VALUES(?,?,'delivered','bad',1)", wrong,tid)
            self.deny("UPDATE events SET session=? WHERE task=?",wrong,tid)
            self.deny("UPDATE replies SET session=? WHERE task=?",wrong,tid)
            self.deny("UPDATE tasks SET session=?,request_id='other' WHERE id=?",wrong,tid)
            self.deny("INSERT OR REPLACE INTO tasks VALUES(?,?,'other','ask','bad',0,'pending')",tid,wrong)
        self.deny(EVENT,'keyA',9999,'orphan')
        self.assertEqual(self.sql("PRAGMA foreign_key_check").fetchall(),[])

    def test_v01_insert_and_queue_shapes_survive_reapplication(self):
        self.bind()
        before = self.snapshot()
        self.db.executescript(MIGRATION)
        self.assertEqual(before,self.snapshot())
        tid = self.ids['b']
        self.sql("UPDATE tasks SET status='running' WHERE id=?", (tid,))
        self.sql("DELETE FROM replies WHERE task=?",(tid,))
        self.sql("""INSERT INTO events(session,task,at,role,stage,text,progress)
                    SELECT session,id,2,'Talker','delivered','ok',100 FROM tasks WHERE id=?""",(tid,))
        self.assertEqual(self.sql("SELECT owner_id FROM owned_events WHERE stage='delivered'").fetchall(),[('b',)])
        self.deny("INSERT INTO events(session,task,at,role,stage,text,progress) VALUES('keyB',?,3,'Talker','failed','late',0)",tid)

    def test_preexisting_orphan_rolls_back(self):
        self.sql("PRAGMA foreign_keys=OFF")
        self.sql(REPLY, ('orphan',9999,'invalid'))
        self.assert_rejects_bad_data()

    def test_preexisting_misrouted_event_rolls_back(self):
        self.sql(EVENT, ('wrong',self.legacy,'invalid'))
        self.assert_rejects_bad_data()

    def assert_rejects_bad_data(self):
        before = self.snapshot()
        with self.assertRaisesRegex(sqlite3.IntegrityError,'orphan or mismatched'):
            self.db.executescript(MIGRATION)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sqlite_master WHERE name='users'").fetchone(), (0,))
        self.assertEqual(before,self.snapshot())


if __name__ == '__main__':
    unittest.main(verbosity=2)
