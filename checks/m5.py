"""M5 contract double. Run from alongside runtime/Agent-OS-Runtime, or pass schema path in AGENT_SCHEMA."""
import asyncio, os, sqlite3, unittest
from pathlib import Path

default = Path(__file__).resolve().parents[1]/'runtime/Agent-OS-Runtime/src/schema.sql'
schema = Path(os.getenv('AGENT_SCHEMA', str(default)))

class Parallel(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript(schema.read_text())
        with self.db:
            for i in (1, 2):
                self.db.execute("INSERT INTO tasks VALUES (?, 'A', ?, 'dispatch', '', 0, 'running')", (i, str(i)))

    def finish(self, task, result, error=False):
        with self.db as db:
            if not db.execute("UPDATE tasks SET status='returning' WHERE id=? AND status='running'", (task,)).rowcount:
                return False
            stage = 'failed' if error else 'delivered'
            for role, event in [('Worker','returned'),('Host','callback_queued'),('Talker',stage)]:
                db.execute("INSERT INTO events(session,task,at,role,stage,text,progress) SELECT session,id,0,?,?,?,? FROM tasks WHERE id=?", (role,event,result,0 if error else 100,task))
            db.execute('UPDATE tasks SET status=? WHERE id=?', ('failed' if error else 'done', task))
        return True

    def results(self):
        return self.db.execute("SELECT task,stage,text FROM events WHERE session='A' AND stage IN ('failed','delivered') ORDER BY seq").fetchall()

    async def test_reverse_completion(self):
        gate = asyncio.Event()
        async def first():
            await gate.wait()
            return self.finish(1, 'one')
        async def second():
            gate.set()
            return self.finish(2, 'two')
        self.assertEqual(await asyncio.gather(first(),second()), [True,True])
        self.assertEqual(self.results(), [(2,'delivered','two'),(1,'delivered','one')])

    def test_timeout_and_late_callback(self):
        self.assertTrue(self.finish(1,'timeout',True))
        self.assertTrue(self.finish(2,'two'))
        self.assertFalse(self.finish(1,'late'))
        self.assertEqual(self.results(), [(1,'failed','timeout'),(2,'delivered','two')])

    def test_duplicate_and_database_guard(self):
        self.assertTrue(self.finish(1,'one'))
        self.assertFalse(self.finish(1,'duplicate'))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO events VALUES(NULL,'A',1,0,'Talker','failed','duplicate',0)")
        self.assertEqual(self.results(),[(1,'delivered','one')])

if __name__ == '__main__':
    unittest.main()
