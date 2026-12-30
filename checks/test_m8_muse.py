"""Exercise Meta compatibility through the pinned SDK without network or live keys."""
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from harness import TurnError, run_turn
from harness.muse_model import MODEL, muse_model

SDK = importlib.util.find_spec('openai') and importlib.util.find_spec('httpx2')


class MuseConfig(unittest.TestCase):
    def test_reject_wrong_model_or_missing_key(self):
        for key in ('', ' ', 'fake\nkey'):
            with self.assertRaisesRegex(TurnError, '^missing_configuration$'):
                muse_model(MODEL, key)
        with self.assertRaisesRegex(TurnError, '^unsupported_model$'):
            muse_model('gpt-test', 'fake')

    def test_cli_does_not_substitute_provider_keys(self):
        for provider, wrong in [('muse', 'OPENAI_API_KEY'), ('openai', 'MODEL_API_KEY')]:
            result = subprocess.run([sys.executable, '-B', '-m', 'harness', '--provider', provider,
                                     '--model', MODEL, '--allow-metered'],
                                    env={wrong: 'dummy'}, input=b'private', capture_output=True,
                                    timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stderr.strip(), b'missing_configuration')
            self.assertEqual(result.stdout, b'')


@unittest.skipUnless(SDK, 'Install harness/requirements.txt to exercise the SDK')
class MuseSDK(unittest.IsolatedAsyncioTestCase):
    @patch.dict(os.environ, dict(OPENAI_API_KEY='other-provider', OPENAI_ADMIN_KEY='other-admin',
                                OPENAI_ORG_ID='other-org', OPENAI_PROJECT_ID='other-project',
                                OPENAI_BASE_URL='https://invalid.example/'), clear=True)
    async def test_one_request_and_no_ambient_credentials(self):
        import httpx2
        calls = []

        def respond(request):
            calls.append(request)
            item = dict(type='message', role='assistant', status='completed', id='msg_1',
                        content=[dict(type='output_text', text='two', annotations=[])])
            return httpx2.Response(200, json=dict(id='resp', object='response', status='completed',
                                                 output=[dict(type='reasoning', id='r', summary=[]), item]))

        provider = muse_model(MODEL, 'dummy-meta', transport=httpx2.MockTransport(respond))
        self.assertEqual(await run_turn(provider, 'one'), 'two')
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(request.method, 'POST')
        self.assertEqual(str(request.url), 'https://api.meta.ai/v1/responses')
        self.assertEqual(request.headers['Authorization'], 'Bearer dummy-meta')
        self.assertNotIn('OpenAI-Organization', request.headers)
        self.assertNotIn('OpenAI-Project', request.headers)
        self.assertNotIn('other-', str(dict(request.headers)))
        self.assertEqual(json.loads(request.content),
                         dict(model='muse-spark-1.3', input='one', store=False, max_output_tokens=2048))

    @patch.dict(os.environ, {}, clear=True)
    async def test_no_redirect_retry_or_tool_execution(self):
        import httpx2
        calls = []

        def respond(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx2.Response(307, headers={'Location': 'https://invalid.example/'})
            if len(calls) == 2:
                return httpx2.Response(503, text='private')
            return httpx2.Response(200, json=dict(id='resp', object='response', status='completed',
                                                 output=[dict(type='function_call', name='unsafe')]))

        provider = muse_model(MODEL, 'dummy', transport=httpx2.MockTransport(respond))
        for env, allowed, reason in [
                ({'OPENAI_CUSTOM_HEADERS': 'X-Test: private'}, set(), 'disable_custom_headers'),
                ({'OPENAI_LOG': 'debug'}, set(), 'disable_sdk_logging'),
                ({}, {'add_integers'}, 'tool_denied')]:
            with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(TurnError, reason):
                await run_turn(provider, 'test', allowed=allowed)
        self.assertFalse(calls)
        for i, code in enumerate(('provider_error', 'provider_error', 'invalid_output'), 1):
            with self.assertRaisesRegex(TurnError, '^' + code + '$'):
                await run_turn(provider, 'test')
            self.assertEqual(len(calls), i)
