"""No accounts, credentials, browsers or live model endpoints required."""
import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import unittest
from unittest.mock import patch

import httpx2
import chatgpt_local
from chatgpt_local import PlanGate, personal_host, probe, selection
from harness import TurnError, run_turn
from harness.chatgpt_model import chatgpt_model, models
from m12_live import Gate, providers, session, GPT, MODEL, QUESTIONS
from test_m12_live import wait


class TestPlan:
    def access_token(self):
        return 'synthetic-bearer'


def stream(event):
    return httpx2.Response(200, headers={'Content-Type':'text/event-stream'},
                           content=('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n').encode())


def complete(text):
    return stream(dict(type='response.completed', sequence_number=2, response=dict(id='r',
                  object='response', status='completed', output=[dict(type='message',id='msg',
                  status='completed',role='assistant',content=[dict(type='output_text',text=text,
                  annotations=[])])])))


class PlanVerification(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY':'never-use-this',
            'OPENAI_BASE_URL':'https://ignored.invalid', 'OPENAI_ORG_ID':'other-org',
            'OPENAI_PROJECT_ID':'other-project'}, clear=True))
        self.plan = TestPlan()
        self.requests = []

    def record(self, request):
        self.requests.append(request)
        self.assertEqual(request.headers['authorization'], 'Bearer synthetic-bearer')
        self.assertNotIn('openai-organization', request.headers)
        self.assertNotIn('openai-project', request.headers)

    def test_cli_consent_and_no_identity_only_success(self):
        output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(chatgpt_local.sys, 'argv', ['run-chatgpt.sh']))
        self.enterContext(patch.object(chatgpt_local.sys, 'platform', 'darwin'))
        self.enterContext(patch.object(chatgpt_local.sys.stdin, 'isatty', return_value=True))
        self.enterContext(patch.object(output, 'isatty', return_value=True))
        account = self.enterContext(patch.object(chatgpt_local, 'LocalPlan')).return_value
        account.status.return_value = 'not_connected'
        self.enterContext(patch.object(chatgpt_local, 'models', return_value={GPT:'Test GPT'}))
        run = self.enterContext(patch.object(chatgpt_local, 'probe'))
        with patch('builtins.input', side_effect=['YES','','NO']), self.assertRaises(SystemExit):
            chatgpt_local.main()
        account.connect.assert_called_once()
        run.assert_not_called()
        self.assertNotIn('ACCOUNT PASS', output.getvalue())
        self.assertNotIn('OPENAI_API_KEY', os.environ)
        account.status.return_value = 'connected'
        run.return_value = 'ok'
        with patch('builtins.input', side_effect=['','YES']):
            chatgpt_local.main()
        run.assert_called_once_with(account, GPT)
        account.connect.assert_called_once()

    def test_discovery_and_rust_probe(self):
        def handle(req):
            self.record(req)
            if req.method == 'GET':
                return httpx2.Response(200, json={'models':[
                    {'slug':'hidden', 'visibility':'hidden'},
                    {'slug':'gpt-test', 'visibility':'list', 'display_name':'Demo'},
                    {'slug':'bad\nname','visibility':'list'}]})
            body = json.loads(req.content)
            self.assertEqual(set(body), {'input','stream','store','model'})
            self.assertEqual(body['model'], 'gpt-test')
            self.assertTrue(body['stream'])
            self.assertFalse(body['store'])
            self.assertEqual(body['input'][0]['role'], 'user')
            return complete(body['input'][0]['content'].split()[-1])
        transport = httpx2.MockTransport(handle)
        catalog = models(self.plan, transport=transport)
        self.assertEqual(catalog, {'gpt-test': 'Demo'})
        result = probe(self.plan, next(iter(catalog)), transport=transport)
        self.assertTrue(result.startswith('ACCOUNT PASS · Mac · ChatGPT 订阅 · gpt-test'))
        self.assertNotIn('synthetic', result)
        self.assertEqual([str(r.url) for r in self.requests],
                         ['https://api.openai.com/v1/models', 'https://api.openai.com/v1/responses'])

    def test_final_phase_and_account_mismatch(self):
        def answer(phases):
            content = [dict(type='message',id=str(i),role='assistant',status='completed',phase=phase,
                            content=[dict(type='output_text',text=str(i),annotations=[])])
                       for i,phase in enumerate(phases)]
            def handle(req):
                return stream(dict(type='response.completed', sequence_number=2, response=dict(id='r',
                    object='response',status='completed', output=content)))
            provider = chatgpt_model(GPT,self.plan,[GPT],transport=httpx2.MockTransport(handle))
            return asyncio.run(run_turn(provider, 'hi'))
        self.assertEqual(answer(['commentary','final_answer']), '1')
        for phases in [['commentary'], ['final_answer','final_answer']]:
            with self.assertRaises(TurnError):
                answer(phases)
        runner = providers(lambda *a: self.fail('container'), 'fake-api','fake-meta',
                           transport=httpx2.MockTransport(self.record))
        with self.assertRaisesRegex(ValueError,'account_mismatch'):
            runner(1, GPT, 'hello', 'chatgpt')
        self.assertFalse(self.requests)

    def test_empty_catalog_and_unsupported_models(self):
        for content in ({'models':[]}, {'data':[{'id':GPT}]}):
            with self.assertRaises(TurnError):
                models(self.plan, transport=httpx2.MockTransport(
                    lambda r: httpx2.Response(200, json=content)))
        with self.assertRaises(TurnError):
            chatgpt_model('hidden', self.plan, [GPT])
        with patch.dict(os.environ, OPENAI_CUSTOM_HEADERS='x: bad'):
            with self.assertRaisesRegex(TurnError,'unsafe_sdk_environment'):
                models(self.plan, transport=httpx2.MockTransport(self.record))

    def test_no_replay_after_partial_stream_or_limit(self):
        for kind, expected in [
            (dict(type='response.output_text.delta',delta='looks done'), 'incomplete_stream'),
            (dict(type='response.failed',response=dict(error=dict(
                code='subscription_sharing_usage_limit_exceeded'))), 'plan_limit'),
            (dict(type='response.incomplete'), 'plan_request_failed')]:
            with self.subTest(kind=kind):
                self.requests.clear()
                def handle(req):
                    self.record(req)
                    return stream(kind)
                gate = PlanGate(self.plan, [GPT], transport=httpx2.MockTransport(handle))
                params = dict(node='Mac', model=GPT, account='chatgpt', session_name='main',
                              context=dict(prompt='hi', review_md=None, session_note=None))
                with redirect_stdout(StringIO()), self.assertRaises(RuntimeError):
                    gate.turn(1, **params)
                self.assertEqual(gate.error, expected)
                with self.assertRaises(ValueError):
                    gate.turn(2, **params)
                self.assertEqual(len(self.requests), 1)

    def test_no_redirect_and_no_api_fallback(self):
        for status in [302, 401, 429, 503]:
            self.requests.clear()
            def respond(req):
                self.record(req)
                return httpx2.Response(status, headers={'location':'https://example.invalid'},
                                       json={'error':{'message':'credential must not be printed'}})
            provider = chatgpt_model(GPT,self.plan,[GPT],transport=httpx2.MockTransport(respond))
            with self.assertRaises(TurnError) as err:
                asyncio.run(run_turn(provider,'hi'))
            self.assertNotIn('credential', str(err.exception))
            self.assertEqual(len(self.requests), 1)

    def test_personal_workspace_cannot_cross_principals(self):
        def send(req):
            self.record(req)
            return complete('done')
        gate = PlanGate(self.plan, [GPT,'other'], transport=httpx2.MockTransport(send))
        with personal_host(gate, GPT) as (api, _):
            msg = dict(session='main',kind='model',request_id='first',text='hello',
                       placement=selection(GPT))
            api(1, 'placement?session=main', status=403)
            api(1, 'messages', msg, 403)
            api(0, 'messages', dict(msg, placement=dict(selection(GPT), account='openai-api')),409)
            self.assertFalse(self.requests)
            t = api(0, 'messages', msg, 202)['task']
            self.assertEqual(wait(api,'main','answer',t),'done')
            self.assertTrue(api(0, 'messages', msg, 202)['duplicate'])
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(api(1, 'events?session=main'), [])

    def test_mixed_account_handoff(self):
        def respond(req):
            self.requests.append(req)
            data = json.loads(req.content)
            if req.url.host == 'api.openai.com':
                self.assertEqual(req.headers['Authorization'], 'Bearer synthetic-bearer')
                self.assertIn('review_md',data['input'][0]['content'])
                return complete(ids[0])
            self.assertEqual(req.url.host,'api.meta.ai')
            self.assertEqual(req.headers['Authorization'], 'Bearer fake-meta')
            return httpx2.Response(200,json=dict(id='r',object='response',status='completed',
                  output=[dict(type='message',role='assistant',status='completed',id='m',
                  content=[dict(type='output_text',text=' '.join(ids),annotations=[])])]))
        def worker(model, key, prompt):
            self.assertEqual(key,'fake-api')
            return table
        gate = Gate(GPT, providers(worker,'fake-api','fake-meta',
                   transport=httpx2.MockTransport(respond), subscription=(self.plan,[GPT])),
                   mac_account='chatgpt')
        table = '\n'.join(gate.note.splitlines()[1:])
        ids = [r.split()[0] for r in table.splitlines()[-2:]]
        with session(gate) as (api, _):
            request = dict(parent='main',session='Reviewer',text=gate.note,request_id='delegate',
                           placement=dict(node='Docker',account='openai-api',model=GPT))
            api(0,'children',request,202)
            self.assertEqual(wait(api,'main','child_result'),table)
            api(0,'resources',dict(session='Reviewer',kind='artifact',name='review.md',value=table))
            for i, (node, model, account) in enumerate(gate.routes[1:]):
                route = dict(node=node,model=model,account=account)
                api(0,'placement',dict(session='Reviewer',**route))
                task = api(0,'messages',dict(session='Reviewer',kind='model',request_id=str(i),
                                             text=QUESTIONS[i],placement=route),202)['task']
                self.assertEqual(wait(api,'Reviewer','answer',task),' '.join(ids[:i+1]))
            self.assertEqual(len(self.requests),2)
            self.assertEqual([r['account'] for r in api(0,'placement?session=Reviewer')['runs']],
                             ['meta-api','chatgpt','openai-api'])
