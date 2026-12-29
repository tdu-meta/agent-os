"""Two isolated loopback node fixtures. No provider credentials or paid requests."""
import json
from pathlib import Path
import secrets
import sqlite3
from contextlib import closing
import tempfile
import threading
import time
import unittest

if __package__:
    from .m7_live import Handler, host, server
else:
    from m7_live import Handler, host, server


class Node(Handler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        info = json.loads(req['messages'][0]['content'])
        self.server.runs.append((req['model'], info))
        if self.server.gate:
            self.server.started.set()
            if not self.server.gate.wait(5):
                return self.reply(503, '')
        text = self.server.label + '/' + req['model'] + '/' + str(info['review_md'])
        data = dict(choices=[dict(message=dict(role='assistant', content=text))])
        self.reply(200, json.dumps(data), 'application/json')


def await_stage(api, task, stage):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        for event in api(0, 'events?session=review'):
            if event['task'] == task and event['stage'] == stage:
                return event['text']
        time.sleep(.05)
    raise AssertionError(f'Missing {stage} for task {task}')


class Placement(unittest.TestCase):
    def test_restart_node_and_model(self):
        accounts = [dict(user_id=uid, role=role, token=secrets.token_hex(32))
                    for uid, role in [('first', 'admin'), ('second', 'user')]]
        select = dict(session='review', node='node-A', model='model-1')
        query = 'placement?session=review'
        message = dict(session='review', kind='model', text='review', request_id='one')
        rule = 'Include blocked'
        item = secrets.token_hex(5) + ' blocked'
        with tempfile.TemporaryDirectory() as folder, server(Node) as new:
            new.runs, new.label, new.gate = [], 'B', None
            routes = [dict(node='node-B', model=m, port=new.server_port)
                      for m in ('model-1', 'model-2')]
            with server(Node) as old:
                old.runs, old.label, old.gate, old.started = [], 'A', threading.Event(), threading.Event()
                routes.append(dict(node='node-A', model='model-1', port=old.server_port))
                with host(Path(folder), accounts, old.server_port, 'fallback', routes=routes) as api:
                    api(1, query, status=403)
                    api(1, 'placement', select, 403)
                    api(0, 'placement', dict(select, port=8000), 422)
                    api(0, 'placement', dict(select, model='unknown'), 409)
                    self.assertNotIn('port', json.dumps(api(0, query)))
                    api(0, 'placement', select)
                    api(0, 'personal-memory', dict(personal_memory='never-forward', expected_revision=0))
                    for kind, name, value in [('memory', 'session.md', rule), ('artifact', 'review.md', item)]:
                        api(0, 'resources', dict(session='review', kind=kind, name=name, value=value))
                    first = api(0, 'messages', message, 202)['task']
                    try:
                        self.assertTrue(old.started.wait(5))
                        chosen = api(0, 'placement', dict(select, node='node-B'))
                        self.assertEqual(chosen['node'], 'node-B')
                        self.assertEqual(chosen['runs'][0]['node'], 'node-A')
                    finally:
                        old.gate.set()
                    self.assertEqual(await_stage(api, first, 'answer'), 'A/model-1/' + item)
                    self.assertEqual(api(0, 'checkpoint?session=review')['review_md'], item)
                    self.assertEqual(len(old.runs), 1)
            # Disposable test DB only. Remove staged copies so only the committed
            # checkpoint can supply the rule and review.md after the old node stops.
            with closing(sqlite3.connect(Path(folder) / 'probe.db')) as db:
                self.assertEqual(db.execute('DELETE FROM session_resources').rowcount, 2)
                db.commit()
            # Old node shut down. Restart the real Host on the same private DB.
            with host(Path(folder), accounts, old.server_port, 'fallback', routes=routes[:2]) as api:
                self.assertEqual(api(0, 'messages', message, 202), dict(task=first, duplicate=True))
                second = api(0, 'messages', dict(message, text='file', request_id='two'), 202)['task']
                self.assertEqual(await_stage(api, second, 'answer'), 'B/model-1/' + item)
                api(0, 'placement', dict(select, node='node-B', model='model-2'))
                third = api(0, 'messages', dict(message, text='rule', request_id='three'), 202)['task']
                self.assertEqual(await_stage(api, third, 'answer'), 'B/model-2/' + item)
                self.assertEqual([x['task'] for x in api(0, query)['runs']], [third, second, first])
                for i, (model, data) in enumerate(new.runs):
                    self.assertEqual(model, 'model-' + str(i + 1))
                    self.assertEqual(data, dict(prompt=['file', 'rule'][i], session_note=rule, review_md=item))
                self.assertEqual(len(new.runs), 2)
                self.assertEqual(api(0, 'checkpoint?session=review')['revision'], 3)
            # Removed route is still visible and cannot redirect to another model.
            with host(Path(folder), accounts, new.server_port, 'fallback', routes=[]) as api:
                self.assertFalse(api(0, query)['available'])
                fourth = api(0, 'messages', dict(message, request_id='four'), 202)['task']
                self.assertIn('不可用', await_stage(api, fourth, 'failed'))
                self.assertEqual(len(new.runs), 2)
                self.assertEqual(api(0, 'checkpoint?session=review')['revision'], 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
