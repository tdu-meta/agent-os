"""No real credentials, paid requests or listening ports."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from harness import Call, TurnError, run_turn
from harness.openai_model import openai_model

SDK = importlib.util.find_spec('openai') and importlib.util.find_spec('httpx2')
ALLOW = {'add_integers'}


async def add(prompt, allowed):
    result = yield Call("add_integers", {"a": 17, "b": 25}, "one")
    yield f"Answer: {result}"


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_allowlist_and_turn_limit(self):
        self.assertEqual(await run_turn(add, 'sum', allowed=ALLOW), 'Answer: 42')
        for opts, code in [({}, 'tool_denied'), (dict(allowed=ALLOW, max_steps=1), 'step_limit'),
                           (dict(allowed={'shell'}), 'invalid_turn')]:
            with self.assertRaisesRegex(TurnError, code):
                await run_turn(add, 'sum', **opts)

    async def test_reject_invalid_calls_and_outputs(self):
        for value, code in [
            (Call('shell', {}, 'c'), 'tool_denied'),
            (Call('add_integers', {'a': True, 'b': 1}, 'a'), 'bad_arguments'),
            (Call('add_integers', {'a': 1, 'b': 2, 'extra': 0}, 'a'), 'bad_arguments'),
            (Call('add_integers', {'a': 1, 'b': 2}, 'a'), 'duplicate_call'),
            (' ', 'invalid_answer'), ('文' * 6000, 'invalid_answer'),
        ]:
            async def invalid(prompt, allowed):
                yield value
                yield value

            with self.assertRaisesRegex(TurnError, code):
                await run_turn(invalid, "test", allowed=ALLOW)

    async def test_timeout_and_cancel_close_provider(self):
        started, closed = asyncio.Event(), asyncio.Event()

        async def wait(prompt, allowed):
            started.set()
            try:
                await asyncio.Event().wait()
                yield "late"
            finally:
                closed.set()

        work = asyncio.create_task(run_turn(wait, "test"))
        await started.wait()
        work.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await work
        self.assertTrue(closed.is_set())
        closed.clear()
        with self.assertRaisesRegex(TurnError, 'timeout'):
            await run_turn(wait, "test", timeout=.02)
        self.assertTrue(closed.is_set())

    def test_cli_fails_closed(self):
        for provider, flags, reason in [
            ('muse', [], 'metered_disabled'),
            ('muse', ['--allow-metered'], 'unsupported_model'),
            ('openai', [], 'metered_disabled'),
            ('openai', ['--allow-metered'], 'missing_configuration'),
        ]:
            p = subprocess.run([sys.executable, '-m', 'harness', '--provider', provider,
                                '--model', 'test', *flags], env={}, input=b'private',
                               capture_output=True, timeout=10)
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(p.stderr.strip(), reason.encode())
            self.assertEqual(p.stdout, b'')


def mock_provider(requests):
    """Real SDK over in-memory transport. Return a tool request then text."""
    import httpx2

    def respond(request):
        body = json.loads(request.content)
        requests.append((str(request.url), body))
        if body['input'][-1].get('type') != 'function_call_output':
            item = dict(type='function_call', name='add_integers', id='fc_1', call_id='c1',
                        arguments='{"a":17,"b":25}', status='completed')
        else:
            item = dict(type='message', role='assistant', status='completed', id='msg_1',
                        content=[dict(type='output_text', text=body['input'][-1]['output'],
                                      annotations=[])])
        return httpx2.Response(200, json=dict(id='resp_1', object='response', status='completed',
                                             output=[item]))

    return openai_model("test-model", "fake-only", transport=httpx2.MockTransport(respond))


@unittest.skipUnless(SDK, 'Install harness/requirements.txt to exercise the SDK')
class OfficialSDKTests(unittest.IsolatedAsyncioTestCase):
    @patch.dict(os.environ, {'OPENAI_BASE_URL': 'https://invalid.example'}, clear=True)
    async def test_turn_and_fresh_context(self):
        calls = []
        provider = mock_provider(calls)
        for text in ('first account', 'second account'):
            self.assertEqual(await run_turn(provider, text, allowed=ALLOW), '42')
            self.assertEqual(calls[-2][1]['input'], [{'role': 'user', 'content': text}])
            self.assertEqual(calls[-1][1]['input'][-1],
                             {'type': 'function_call_output', 'call_id': 'c1', 'output': '42'})
        self.assertEqual(len(calls), 4)
        for url, body in calls:
            self.assertEqual(url, "https://api.openai.com/v1/responses")
            self.assertFalse(body['store'])
            self.assertEqual([t['name'] for t in body['tools']], ['add_integers'])

    @patch.dict(os.environ, {}, clear=True)
    async def test_direct_and_incomplete(self):
        import httpx2
        bodies = []

        def respond(request):
            bodies.append(json.loads(request.content))
            status = "completed" if len(bodies) == 1 else "incomplete"
            item = dict(type='message', role='assistant', status='completed', id='msg_1',
                        content=[dict(type='output_text', text='direct', annotations=[])])
            return httpx2.Response(200, json=dict(id='resp', object='response', status=status,
                                                 output=[item]))

        provider = openai_model("test", "fake-only", transport=httpx2.MockTransport(respond))
        self.assertEqual(await run_turn(provider, "test"), 'direct')
        self.assertEqual(bodies[0]['tools'], [])
        with self.assertRaisesRegex(TurnError, 'incomplete'):
            await run_turn(provider, "test")

    @patch.dict(os.environ, {}, clear=True)
    async def test_no_retries_or_response_leak(self):
        import httpx2
        requests = []

        def fail(request):
            requests.append(1)
            return httpx2.Response(503, text='private prompt or token')

        provider = openai_model("test", "fake-only", transport=httpx2.MockTransport(fail))
        with self.assertRaisesRegex(TurnError, '^provider_error$'):
            await run_turn(provider, "private input")
        self.assertEqual(requests, [1])
