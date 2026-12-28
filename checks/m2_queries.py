"""Exercise the exact SQL used by the experimental Rust Principal. No live accounts."""
from pathlib import Path
import sqlite3
import unittest

ROOT = Path(__file__).resolve().parents[1] / 'runtime/Agent-OS-Runtime'
SQL = {p.stem: p.read_text() for p in (ROOT/'src/owned_sql').glob('*.sql')}

class OwnedQueries(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(db.close)
        self.q = db.execute
        db.executescript((ROOT/'src/schema.sql').read_text())
        self.q("insert into tasks values(1,'main','old','ask','legacy',0,'done')")
        self.q("insert into events values(1,'main',1,1,'User','submitted','legacy',0)")
        db.executescript((ROOT/'migrations/001_ownership.sql').read_text())
        self.q("insert into users values ('admin','admin'),('alice','user'),('bob','user')")

    def run_sql(self, name, *params):
        return self.q(SQL[name], params).fetchall()

    def session(self, uid, name='main'):
        [(key,)] = self.run_sql('create',uid,name)
        self.assertEqual(self.run_sql('lookup',uid,name),[(key,)])
        task = self.q("insert into tasks(session,request_id,kind,body,hold_ms,status) values(?,'test','ask',?,0,'done')",
                      (key,uid)).lastrowid
        return key,task

    def event(self, pair, text):
        return self.q("insert into events(session,task,at,role,stage,text,progress) values(?,?,1,'User','submitted',?,0)",
                      (*pair,text)).lastrowid

    def test_anonymous_store_guard(self):
        clean = sqlite3.connect(':memory:')
        self.addCleanup(clean.close)
        clean.executescript((ROOT/'src/schema.sql').read_text())
        self.assertEqual(clean.execute(SQL['detect']).fetchone(), (0,))
        self.assertEqual(self.run_sql('detect'), [(1,)])

    def test_repeated_mapping_registration_is_a_noop(self):
        key, _ = self.session('alice')
        self.assertEqual(self.run_sql('create','alice','main'),[])
        self.assertEqual(self.run_sql('lookup','alice','main'),[(key,)])

    def test_storage_key_rechecked_before_retry(self):
        key,_ = self.session('alice')
        self.assertEqual(self.run_sql('owns','alice',key),[(1,)])
        for uid in ('bob','admin','unknown',None):
            self.assertEqual(self.run_sql('owns',uid,key),[(0,)])
        self.assertEqual(self.run_sql('owns','alice','main'),[(0,)])

    def test_registration_bound_to_verified_identity(self):
        self.assertEqual(self.run_sql('role','admin'),[('admin',)])
        self.assertEqual(self.run_sql('role','alice'),[('user',)])
        self.assertEqual(self.run_sql('role','unknown'),[])
        self.assertEqual(self.run_sql('create','unknown','main'),[])
        self.assertEqual(self.run_sql('lookup','alice','main'),[])
        self.assertEqual(self.run_sql('events','admin','main',0),[])

    def test_name_and_storage_key_are_not_authority(self):
        a,b = self.session('alice'),self.session('bob')
        self.assertNotEqual(a[0],b[0])
        self.assertNotIn(a[0], ('main','alice','bob'))
        for user in ('alice','bob','admin'):
            self.assertEqual(self.run_sql('sessions',user),[])
        self.event(a,'private')
        for user in ('bob','admin'):
            for name in ('main',a[0]):
                self.assertEqual(self.run_sql('events',user,name,0),[])
        self.assertEqual(self.run_sql('sessions','alice'),[('main',)])
        self.assertEqual(self.run_sql('sessions','bob'),[])
        self.assertEqual(self.run_sql('events','alice','main',0)[0][1:],
                         ('main',a[1],1,'User','submitted','private',0))

    def test_global_seq_gaps_and_128_row_page_boundary(self):
        a,b = self.session('alice'), self.session('bob')
        expected = []
        for n in range(131):
            expected.append(self.event(a,str(n)))
            self.event(b,'other account')
        first = self.run_sql('events','alice','main',0)
        self.assertEqual(len(first),128)
        second = self.run_sql('events','alice','main',first[-1][0])
        self.assertEqual([r[0] for r in first+second],expected)
        self.assertEqual([r[6] for r in first+second],list(map(str,range(131))))
        self.assertEqual(self.run_sql('events','alice','main',expected[-1]),[])

    def test_only_own_names_in_recent_order(self):
        name = "项目 / ' AND 1=1 --"
        a = self.session('alice',name)
        b = self.session('alice','new')
        self.event(a,'first')
        self.event(b,'second')
        self.event(self.session('bob','hidden'),'third')
        self.assertEqual(self.run_sql('sessions','alice'),[('new',),(name,)])
        self.event(a,'last')
        self.assertEqual(self.run_sql('sessions','alice'),[(name,),('new',)])
        self.assertEqual(self.run_sql('lookup','bob',name),[])
        self.assertEqual(self.run_sql('events','bob',name,0),[])
        self.assertEqual(self.q("pragma foreign_key_check").fetchall(),[])

if __name__=='__main__':
    unittest.main(verbosity=2)
