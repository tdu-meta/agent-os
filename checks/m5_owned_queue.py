"""Exercise owner-scoped SQLite queue operations on a disposable 0.1 database."""
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'runtime/Agent-OS-Runtime'
QUERIES = {p.stem: p.read_text() for p in (ROOT / 'src/queue_sql').glob('*.sql')}


class Queue(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.db.close)
        self.sql = self.db.execute
        self.db.executescript((ROOT / 'src/schema.sql').read_text())
        self.task('main', 'running')
        self.task('main', 'pending')
        self.reply('main', 'old', 0)
        self.legacy = self.snapshot()
        self.db.executescript((ROOT / 'migrations/001_ownership.sql').read_text())
        self.sql("INSERT INTO users VALUES ('a','admin'),('b','user')")
        self.sql("INSERT INTO owned_sessions VALUES ('A1','a','main'),"
                 "('A2','a','other'),('B1','b','main')")

    def snapshot(self):
        return [self.sql("SELECT * FROM " + t + " WHERE session='main' ORDER BY 1").fetchall()
                for t in ('tasks','replies','events')]

    def tearDown(self):
        self.assertEqual(self.snapshot(), self.legacy)

    def task(self, key, status, name=None):
        return self.sql("INSERT INTO tasks(session,request_id,kind,body,hold_ms,status)"
                        " VALUES(?,?,'dispatch',?,0,?)",
                        (key, name or status, key + ' input', status)).lastrowid

    def reply(self, key, body, ready):
        task = self.task(key, 'returning', body)
        self.sql("INSERT INTO replies(session,task,stage,body,ready)"
                 " VALUES(?,?,'delivered',?,?)", (key, task, body, ready))
        return task

    def run_sql(self, name, *args):
        return self.sql(QUERIES[name], args).fetchall()

    def test_unowned_ignored(self):
        for user in ('a','b','unknown',None):
            self.assertEqual(self.run_sql('recover', user), [])
            self.assertEqual(self.run_sql('claim', user), [])
            self.assertEqual(self.run_sql('ready', user, 100), [])
            self.assertEqual(self.run_sql('wakeup', user), [(None,)])

    def test_recovery_and_claim_scoped_once(self):
        b = self.task('B1','running')
        a = self.task('A1','running')
        p = self.task('A1','pending')
        self.assertEqual(self.run_sql('recover','a'), [(a,)])
        self.assertEqual(self.run_sql('recover','a'), [])
        self.assertEqual(self.run_sql('claim','a'), [(a,'A1 input')])
        self.assertEqual(self.run_sql('claim','a'), [(p,'A1 input')])
        self.assertEqual(self.run_sql('claim','a'), [])
        self.assertEqual(self.run_sql('recover','b'), [(b,)])
        self.assertEqual(self.run_sql('claim','a'), [])
        self.assertEqual(self.run_sql('claim','b'), [(b,'B1 input')])

    def test_claim_rollback(self):
        a = self.task('A1','pending')
        self.sql('BEGIN IMMEDIATE')
        self.assertEqual(self.run_sql('claim','a'), [(a,'A1 input')])
        self.sql('ROLLBACK')
        self.assertEqual(self.run_sql('claim','a'), [(a,'A1 input')])

    def test_fifo_speaker_and_wakeup(self):
        first = self.reply('A1','slow',90)
        second = self.reply('A1','next',1)
        other = self.reply('A2','different session',30)
        b = self.reply('B1','same public name',5)
        self.assertEqual(self.run_sql('wakeup','a'), [(30,)])
        self.assertEqual(self.run_sql('wakeup','b'), [(5,)])
        self.assertEqual(self.run_sql('ready','a',20), [])
        self.assertEqual(self.run_sql('ready','b',20)[0][1], b)
        self.assertEqual(self.run_sql('ready','unknown',1000), [])
        for now, expected in [(30,other),(90,first),(90,second)]:
            self.sql('BEGIN IMMEDIATE')
            [(n,task,stage,body)] = self.run_sql('ready','a',now)
            self.assertEqual(task, expected)
            self.assertEqual(stage, 'delivered')
            self.sql('DELETE FROM replies WHERE n=?', (n,))
            self.sql('COMMIT')
        self.assertEqual(self.run_sql('wakeup','a'), [(None,)])
        self.assertEqual(self.run_sql('ready','b',90)[0][1], b)


if __name__ == '__main__':
    unittest.main(verbosity=2)
