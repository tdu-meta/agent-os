"""Real loopback Host + both SDK adapters. No Docker daemon, provider or phone."""
import asyncio
from http.client import HTTPConnection
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import httpx2
from m12_live import (Bridge, Gate, GPT, IP, MODEL, ROOT, QUESTIONS, openai_model,
                      progress, providers, run_turn, server, session)


def wait(api, room, stage, task=None):
    end = time.monotonic() + 12
    after = 0
    while time.monotonic() < end:
        rows = api(0, f'events?session={room}&after={after}&wait_ms=500')
        for r in rows:
            after = r['seq']
            if r['stage'] == stage and (task is None or task == r['task']):
                return r['text']
    raise AssertionError(f'missing {room} {stage}')


class Live(unittest.TestCase):
    def test_cli_requires_opt_in(self):
        for args in ([], ['--tailscale'], ['--allow-metered']):
            p = subprocess.run([sys.executable, '-B', str(ROOT/'checks/m12_live.py'), *args],
                               env={}, stdin=subprocess.DEVNULL, capture_output=True, timeout=8)
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn(b'Traceback', p.stderr)

    def test_bridge_requires_capability_and_correct_task(self):
        gate = Gate(GPT, lambda *args: self.fail('unexpected provider'))
        with server(Bridge) as srv:
            srv.gate = gate
            for key, task, code in [('', '1', 403), ('bad', '1', 403), (gate.token, '0', 409),
                                    (gate.token, '2', 409)]:
                conn = HTTPConnection(IP, srv.server_port, timeout=3)
                conn.request('POST', '/v1/chat/completions', b'{}', headers={
                    'Authorization':'Bearer ' + key, 'Content-Type':'application/json',
                    'X-Agent-Task':task})
                self.assertEqual(conn.getresponse().status, code)
                conn.close()
        self.assertFalse(gate.spent)

    def test_gate_no_fallback_or_replay(self):
        called = []
        def lost(step, model, prompt, account):
            called.append(step)
            raise TimeoutError('sensitive')
        gate = Gate(GPT, lost)
        expected = dict(account='openai-api', session_name='Reviewer')
        context = dict(prompt=gate.note, session_note=gate.note, review_md=None)
        for node, model, data in [('Mac', GPT, context), ('Docker', MODEL, context),
                                  ('Docker', GPT, dict(context, prompt='free text')),
                                  ('Docker', GPT, dict(context, session_note='other'))]:
            with self.assertRaises(ValueError):
                gate.turn(1, node, model, data, **expected)
        self.assertFalse(called)
        with self.assertRaises(RuntimeError):
            gate.turn(1, 'Docker', GPT, context, **expected)
        self.assertNotIn('sensitive', gate.error)
        for task in [1, 2]:
            with self.assertRaises(ValueError):
                gate.turn(task, 'Docker', GPT, context, **expected)
        self.assertEqual(called, [0])

    @patch.dict(os.environ, {}, clear=True)
    def test_full_route_over_mock_sdk(self):
        requests = []
        def respond(req):
            requests.append((str(req.url), req.headers.get('Authorization'), json.loads(req.content)))
            index = len(requests) - 1
            text = [table, ids[1], ' '.join(ids[1:])][index]
            return httpx2.Response(200, json=dict(id='resp', object='response', status='completed',
                output=[dict(type='message',id='msg',status='completed',role='assistant',
                             content=[dict(type='output_text',text=text,annotations=[])])]))
        def fake_container(model, key, prompt):
            sdk = openai_model(model, key, transport=httpx2.MockTransport(respond))
            return asyncio.run(run_turn(sdk, prompt, max_steps=1))
        gate = Gate(GPT, providers(fake_container, 'fake-openai', 'fake-meta',
                                   transport=httpx2.MockTransport(respond)))
        table = '\n'.join(gate.note.splitlines()[1:])
        ids = [line.split()[0] for line in table.splitlines()[-3:]]
        with session(gate, delay=0.5) as (api, user_token):
            request = dict(parent='main', session='Reviewer', request_id='send', text=gate.note,
                           placement=dict(node='Docker', model=GPT, account='openai-api'))
            api(1, 'children', request, 403)
            self.assertFalse(requests)
            api(0, 'children', request, 202)
            self.assertTrue(api(0, 'children', request, 202)['duplicate'])
            self.assertEqual(wait(api, 'main', 'child_result'), table)
            self.assertIn('保存', progress(gate, api))
            self.assertEqual(len(requests), 1)
            def ask(question, key, stage='answer'):
                active = api(0, 'placement?session=Reviewer')
                message = dict(session='Reviewer', kind='model', request_id=key, text=question)
                if active.get('account'):
                    message['placement'] = {k:active[k] for k in ('node','model','account')}
                task = api(0, 'messages', message, 202)['task']
                return wait(api, 'Reviewer', stage, task)
            api(0, 'placement', dict(session='Reviewer', node='Mac', model=GPT, account='openai-api'))
            ask(QUESTIONS[0], 'missing-file', 'failed')
            self.assertEqual(len(requests), 1)
            api(0, 'resources', dict(session='Reviewer', kind='artifact', name='review.md', value=table))
            self.assertEqual(ask(QUESTIONS[0], 'followup'), ids[1])
            api(0, 'placement', dict(session='Reviewer', node='Mac', model=MODEL, account='meta-api'))
            self.assertEqual(ask(QUESTIONS[1], 'final'), ' '.join(ids[1:]))
            self.assertIn('三轮回传核对通过', progress(gate, api))
            ask(QUESTIONS[1], 'again', 'failed')
            self.assertFalse(api(1, 'events?session=main'))
            self.assertTrue(progress(gate, api).startswith('三轮回传核对通过'))
            api(0, 'placement', dict(session='Reviewer', node='local-demo', model='demo-A'))
            ask('测试取消', 'missed')
            self.assertIn('取消记录待确认', progress(gate, api))
            slow = api(0, 'messages', dict(session='Reviewer', kind='model', request_id='slow',
                                           text='测试取消'), 202)['task']
            api(0, 'cancel', dict(session='Reviewer', task=slow))
            wait(api, 'Reviewer', 'cancelled', slow)
            self.assertIn('取消记录已确认', progress(gate, api))
            self.assertEqual([(url, key) for url, key, body in requests], [
                ('https://api.openai.com/v1/responses', 'Bearer fake-openai'),
                ('https://api.openai.com/v1/responses', 'Bearer fake-openai'),
                ('https://api.meta.ai/v1/responses', 'Bearer fake-meta')])
            for i, (_, _, body) in enumerate(requests):
                self.assertEqual(body['model'], [GPT, GPT, MODEL][i])
                self.assertFalse(body['store'])
                self.assertNotIn(gate.token, str(body))
                self.assertNotIn(user_token, str(body))
                self.assertIn('受阻也算未完成', str(body))
                if i:
                    self.assertIn('review_md', str(body))
                    self.assertIn(QUESTIONS[i-1], str(body))
