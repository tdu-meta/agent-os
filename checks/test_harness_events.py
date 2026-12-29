"""Real loopback Host. A cancelled child may not wake the parent twice."""
import concurrent.futures
import json
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path

from m7_live import Handler, host, server


class EventIntegration(unittest.TestCase):
    def test_cancel_inflight_and_replay(self):
        requested, release = threading.Event(), threading.Event()
        class Model(Handler):
            def do_POST(self):
                prompt = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                question = prompt['messages'][-1]['content']
                if question == 'hold':
                    requested.set()
                    release.wait(5)
                result = 'late reply' if question == 'hold' else 'new reply'
                try:
                    self.reply(200, json.dumps({'choices': [
                        {'message': {'role': 'assistant', 'content': result}}
                    ]}), 'application/json')
                except (BrokenPipeError, ConnectionResetError):
                    pass

        accounts = [dict(user_id=u, role=r, token=secrets.token_hex(32))
                    for u, r in [('first','user'), ('second','admin')]]
        create = dict(parent='main', session='review', request_id='a', text='hold')
        with tempfile.TemporaryDirectory() as d, server(Model) as model:
            with host(Path(d), accounts, model.server_port, 'fixture') as api:
                api(0, 'events?session=main&wait_ms=25001', status=400)
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    watcher = pool.submit(api, 0, 'events?session=main&wait_ms=3000')
                    child = api(0, 'children', create, 202)
                    self.assertTrue(requested.wait(3))
                    try:
                        snapshot = watcher.result(4)
                        self.assertEqual(snapshot[-1]['stage'], 'delegated')
                        tail = 'events?session=main&after=%d&wait_ms=3000' % snapshot[-1]['seq']
                        watcher = pool.submit(api, 0, tail)
                        cancel = dict(session='review', task=child['task'])
                        api(1, 'cancel', cancel, 409)
                        api(0, 'cancel', dict(cancel, session='main'), 409)
                        self.assertFalse(watcher.done())
                        self.assertEqual(api(0, 'cancel', cancel), {'cancelled': True})
                        api(0, 'cancel', cancel, 409)
                        self.assertEqual([e['stage'] for e in watcher.result(4)],
                                         ['child_wake', 'child_cancelled'])
                        self.assertTrue(api(0, 'children', create, 202)['duplicate'])
                    finally:
                        release.set()
                # Prove the provider loop has moved beyond the late response.
                msg = dict(session='review', request_id='fresh', kind='model', text='again')
                task = api(0, 'messages', msg, 202)['task']
                deadline = time.monotonic() + 6
                while True:
                    got = api(0, 'checkpoint?session=review')
                    if got['task'] == task:
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.04)
                self.assertEqual((got['revision'], got['answer']), (1, 'new reply'))
                rows = api(0, 'events?session=review')
                self.assertEqual(sum(e['stage']=='cancelled' for e in rows), 1)
                self.assertNotIn('late reply', [e['text'] for e in rows])
                self.assertFalse(api(1, 'events?session=main&wait_ms=20'))
            with host(Path(d), accounts, model.server_port, 'fixture') as api:
                self.assertEqual([e['stage'] for e in api(0,'events?session=main')],
                                 ['delegated', 'child_wake', 'child_cancelled'])
                self.assertIsNone(api(0,'children?parent=main')[0]['pending_task'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
