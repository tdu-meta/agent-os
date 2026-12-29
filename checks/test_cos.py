import unittest
from cos import SID, COS, plan, alarms, valid_source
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
 def test_git_source(self):
  prefix='https://github.com/tdu-meta/agent-os/commit/'
  rev='a012345678'*4
  self.assertTrue(valid_source(prefix+rev))
  for bad in [None, 'libfile_old', prefix+'main',prefix+rev[:7], prefix+rev+'x',
              prefix+rev+'?x',prefix+rev+'\n',prefix.replace('tdu-meta','other')+rev,
              prefix.replace('agent-os','different')+rev,prefix.replace('https:', 'http:')+rev]:
   self.assertFalse(valid_source(bad),bad)
 def test_dedupe(self):
  self.assertEqual(alarms({'mac':'x'},{'mac':'y','key':'z'}),{'key':'z'})
  self.assertEqual(alarms({},{'mac':'y'}),{'mac':'y'})

class DispatchRound(unittest.TestCase):
 def test_migrate_then_dedupe_and_clear(self):
  """Exercise the real CLI against an in-memory state endpoint."""
  import io, json, tempfile
  from pathlib import Path
  from unittest.mock import patch
  import cos
  rows={sid:dict(id=sid,type='session',title=f'[Milestone] {m} test',checks=['evidence'],done=[False],status='待验证',issue='',v=1,updated=0) for m,sid in SID.items()}
  rows[COS]=dict(id=COS,status='执行中',type='session',updated=0)
  rows[cos.CONTROL]=dict(id=cos.CONTROL,sid=COS,type='note',title='CoS',text='',v=1,updated=0,
      dispatch=dict(source='libfile_legacy',blocked={},lease='',until=0,sequence=3))
  def serve(req,timeout):
   self.assertEqual(req.full_url,cos.URL)
   if req.data is None:
    data=list(rows.values())
   else:
    data=json.loads(req.data)
    self.assertEqual(data['v'],rows.get(data['id'],{'v':0})['v'])
    data['v']+=1
    rows[data['id']]=data
   return io.BytesIO(json.dumps(data).encode())
  def call(*args):
   out=io.StringIO()
   with patch('sys.stdin',io.StringIO('test-only\\n')),patch('sys.stdout',out),patch('sys.argv',['cos.py',*args]),patch('urllib.request.build_opener') as opener:
    opener.return_value.open.side_effect=serve
    cos.main()
   return out.getvalue().strip()
  source='https://github.com/tdu-meta/agent-os/commit/'+'d'*40
  with tempfile.TemporaryDirectory() as tmp:
   payload=Path(tmp)/'round.json'
   for blocked,expected in [({'device':'need access'},{'device':'need access'}),({'device':'same issue'},{}),({},{})]:
    lease=json.loads(call('claim'))['control']['lease']
    self.assertEqual(call('claim'),'BUSY')
    payload.write_text(json.dumps(dict(assign={'M1':'test'})))
    self.assertEqual(call('assign',lease,str(payload)),'VERIFIED 1')
    body=dict(finish={'M1':'scope only'},summary='tested',source='libfile_legacy',blockers=blocked)
    payload.write_text(json.dumps(body))
    with self.assertRaises(SystemExit):
     call('finish',lease,str(payload))
    self.assertEqual(rows[cos.CONTROL]['dispatch']['lease'],lease)
    body['source']=source
    payload.write_text(json.dumps(body))
    result=call('finish',lease,str(payload))
    self.assertEqual(json.loads(result.splitlines()[0])['notify_only'],expected)
    state=json.loads(call('status'))['control']
    self.assertEqual((state['lease'],state['source'],state['blocked']),('',source,blocked))
   lease=json.loads(call('claim'))['control']['lease']
   def event(**kw):
    payload.write_text(json.dumps(kw))
    return json.loads(call('event',lease,str(payload)))
   self.assertEqual(event(id="start",kind="resume",milestone="M1")["actions"],["implement:M1"])
   version=rows[cos.CONTROL]['v']
   self.assertEqual(event(id="start",kind="resume",milestone="M1")["actions"],[])
   self.assertEqual(rows[cos.CONTROL]['v'],version)
   payload.write_text(json.dumps(body))
   with self.assertRaisesRegex(SystemExit,'DRAIN_REQUIRED'):call('finish',lease,str(payload))
   event(id="wait",kind="wait",milestone="M1",attempt=1,reason="device")
   rows[SID["M1"]]["v"]+=1
   payload.write_text(json.dumps(body))
   with self.assertRaisesRegex(SystemExit,'DRAIN_REQUIRED'):call('finish',lease,str(payload))
   self.assertEqual(event(id="change",kind="validation",milestone="M1",version=2)["actions"],["implement:M1"])
   event(id="done",kind="agent_done",milestone="M1",attempt=2)
   event(id="test",kind="tests_passed",milestone="M1",attempt=2)
   payload.write_text(json.dumps(dict(milestone="M1",v=2,checks=["evidence"],proof=["test"],environment="local",revision=source)))
   self.assertIn("implement:M2",call('accept',lease,str(payload)))
   transfer=dict(source=source,summary="test",pending=["implement:M8"])
   payload.write_text(json.dumps(transfer))
   with self.assertRaises(AssertionError):call('handoff',lease,str(payload))
   transfer["pending"]=["implement:M2"]
   payload.write_text(json.dumps(transfer))
   call('handoff',lease,str(payload))
   self.assertEqual(json.loads(call('status'))['recovery'],['unfinished'])
   lease=json.loads(call('claim'))['control']['lease']
   self.assertEqual(event(id="resume",kind="resume",milestone="M2")["pending"],["implement:M2"])
   event(id="wait2",kind="wait",milestone="M2",attempt=1,reason="device")
   payload.write_text(json.dumps(body))
   call('finish',lease,str(payload))
   self.assertEqual(json.loads(call("status"))["recovery"],[])
  rows[COS]['status']='已暂停'
  self.assertEqual(call('claim'),'PAUSED_OR_COMPLETE')

if __name__=='__main__':unittest.main()
