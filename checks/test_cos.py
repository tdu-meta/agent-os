import unittest
from cos import SID, COS, plan, alarms
class CoSTest(unittest.TestCase):
 def setUp(self):
  self.rows={sid:dict(type='session',title=f'[Milestone] {m} test',checks=['evidence'],done=[True],status='已通过',issue='ok') for m,sid in SID.items()}
 def test_join(self):
  self.rows['s2']['status']='待验证'
  self.assertEqual(plan(self.rows)['M6']['waiting_for'],['M5'])
  self.assertEqual(plan(self.rows)['M7']['state'],'prep-only')
 def test_evidence(self):
  self.rows['s0']['issue']=''
  self.assertEqual(plan(self.rows)['M1']['state'],'review-evidence')
  self.assertEqual(plan(self.rows)['M2']['state'],'prep-only')
 def test_branches(self):
  for x in ('s1','s2'):self.rows[x]['status']='待验证'
  self.assertEqual([m for m,x in plan(self.rows).items() if x['state']=='ready'],['M4','M5'])
 def test_pause(self):
  self.rows['s3']['status']='已暂停'
  self.assertEqual(plan(self.rows)['M2']['state'],'paused')
 def test_dedupe(self):
  self.assertEqual(alarms({'mac':'x'},{'mac':'y','key':'z'}),{'key':'z'})
  self.assertEqual(alarms({},{'mac':'y'}),{'mac':'y'})
if __name__=='__main__':unittest.main()
