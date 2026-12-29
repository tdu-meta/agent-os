"""Exercise the disposable rehearsal using a real Rust Host and simulated models."""
import time
import unittest
from m12_demo import rehearsal, progress


class Rehearsal(unittest.TestCase):
    def test_delegation_handoff_and_cancel(self):
        with rehearsal(delay=.25) as (api, key, note):
            def wait(session, task, stage):
                deadline = time.monotonic() + 5
                after = 0
                while time.monotonic() < deadline:
                    rows = api(0, f'events?session={session}&after={after}&wait_ms=500')
                    for row in rows:
                        after = row['seq']
                        if row['stage'] == stage and (task is None or task == row['task']):
                            return row['text']
                self.fail(f'{session} missing {stage}')

            def submit(prompt, request):
                return api(0, 'messages', dict(session='Reviewer', text=prompt, kind='model',
                                               request_id=request), 202)['task']

            self.assertNotIn('M12 DEMO', progress(api, note))
            self.assertEqual(wait('main', None, 'answer'), note)
            self.assertEqual(api(0, 'placement?session=main')['node'], 'local-demo')
            task = dict(parent='main', session='Reviewer', text=note, request_id='start')
            initial = api(0, 'children', task, 202)['task']
            time.sleep(.5)  # No subscription while the synthetic task runs.
            reply = wait('main', None, 'child_result')
            self.assertEqual(reply, wait('Reviewer', initial, 'answer'))
            self.assertTrue(api(0, 'children', task, 202)['duplicate'])
            self.assertNotIn(key, reply)
            self.assertEqual(api(1, 'events?session=main'), [])
            self.assertEqual(api(1, 'children?parent=main'), [])
            self.assertIn('保存', progress(api, note))
            api(0, 'resources', dict(session='Reviewer', kind='artifact', name='review.md',
                                     value=reply))
            ids = [line.split()[0] for line in note.splitlines()[-3:]]
            owner = wait('Reviewer', submit('谁缺负责人', 'owner'), 'answer')
            self.assertIn(ids[1], owner)
            self.assertIn('demo-B', progress(api, note))
            api(0, 'placement', dict(session='Reviewer', node='local-demo', model='demo-B'))
            result = wait('Reviewer', submit('未完成编号', 'remaining'), 'answer')
            self.assertIn('、'.join(ids[1:]), result)
            self.assertNotIn(ids[0], result)
            self.assertIn('测试取消', progress(api, note))
            slow = submit('测试取消', 'cancel')
            api(0, 'cancel', dict(session='Reviewer', task=slow))
            wait('Reviewer', slow, 'cancelled')
            self.assertTrue(progress(api, note).startswith('M12 DEMO'))
