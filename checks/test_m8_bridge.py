"""Opt-in, loopback-only contract test. No provider endpoint or live key."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import run_turn
from m7_live import Handler, IP, PROMPT, host, server
from test_m8 import ALLOW, SDK, mock_provider


class Bridge(Handler):
    """The M7 wire has no owner credential. Only the synthetic fixture may run."""
    def do_POST(self):
        self.connection.settimeout(3)
        try:
            if (self.path != '/v1/chat/completions'
                    or self.headers.get('Host') != f'{IP}:{self.server.server_port}'
                    or self.headers.get('Content-Type') != 'application/json'
                    or any(k in self.headers for k in ('Authorization', 'Origin', 'Transfer-Encoding'))
                    or len(self.headers.get_all('Content-Length', [])) != 1):
                return self.reply(400, '')
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 1024:
                return self.reply(413, '')
            data = json.loads(self.rfile.read(size))
            if (data != dict(model='m8-fixture', stream=False,
                             messages=[dict(role='user', content=PROMPT)])
                    or data['stream'] is not False):
                return self.reply(400, '')
        except (ValueError, OSError, RecursionError):
            return self.reply(400, '')
        provider = mock_provider(self.server.calls)
        text = asyncio.run(run_turn(provider, PROMPT, allowed=ALLOW))
        self.reply(200, json.dumps({'choices': [{'message': dict(role='assistant', content=text)}]}),
                   'application/json')


@unittest.skipUnless(os.getenv('AGENT_OS_TEST_M8_BINARY') == '1', 'Rust Host opt-in required')
class BridgeTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_owned_delivery(self):
        self.assertTrue(SDK, 'Install harness/requirements.txt before the Rust integration test')
        accounts = [dict(user_id=uid, role=role, token=secrets.token_hex(32))
                    for uid, role in [('first', 'admin'), ('second', 'user')]]
        message = dict(session='main', request_id='turn', kind='model', text=PROMPT)
        with server(Bridge) as bridge, tempfile.TemporaryDirectory() as folder:
            bridge.calls = []
            with host(Path(folder), accounts, bridge.server_port, 'm8-fixture') as api:
                api(1, 'messages', message, 403)
                receipt = api(0, 'messages', message, 202)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if any(e['stage'] == 'answer' for e in api(0, 'events?session=main')):
                        break
                    time.sleep(.05)
                self.assertEqual(api(0, 'messages', message, 202),
                                 dict(task=receipt['task'], duplicate=True))
                for user, expected in [(0, ['42']), (1, [])]:
                    answers = [e['text'] for e in api(user, 'events?session=main')
                               if e['stage'] == 'answer']
                    self.assertEqual(answers, expected)
                saved = api(0, 'checkpoint?session=main')
                self.assertEqual((saved['revision'], saved['task'], saved['answer']),
                                 (1, receipt['task'], '42'))
            self.assertEqual(len(bridge.calls), 2)
