"""Real loopback callbacks and signed test IDs. No real browser, account, or upstream traffic."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from harness import chatgpt_auth as auth


class LocalPlanAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key()))
        cls.jwk.update(kid='mock-key', alg='RS256', use='sig')

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))/'account'
        self.plan = auth.LocalPlan(self.root)
        self.calls, self.logins, self.callbacks = [], [], []
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.client_id = 'oaiapp_test'
        self.override, self.callback_changes = {}, {}
        self.error = None
        self.scope = auth.SCOPES
        self.expiry = 3600
        self.earliest = 0
        self.enterContext(patch.dict(os.environ, BROWSER=''))
        self.enterContext(patch.object(auth.webbrowser, 'open', side_effect=self.browser))
        client = httpx2.Client

        def fake_client(**kw):
            self.assertFalse(kw['follow_redirects'])
            self.assertFalse(kw['trust_env'])
            return client(transport=httpx2.MockTransport(self.respond), **kw)

        self.enterContext(patch.object(auth.httpx2, 'Client', side_effect=fake_client))

    def tearDown(self):
        for future in self.callbacks:
            future.result(timeout=5)

    def browser(self, url):
        self.assertEqual(url.split('?')[0], auth.AUTHORIZE)
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.logins.append(params)
        callback = urlsplit(params['redirect_uri'])
        self.assertEqual((callback.scheme, callback.hostname, callback.path),
                         ('http', '127.0.0.1', '/auth/callback'))
        self.assertEqual(params['code_challenge_method'], 'S256')
        self.assertEqual(params['resource'], auth.RESOURCE)
        self.assertIn(auth.PLAN, params['scope'].split())

        def send(query, expected):
            with closing(HTTPConnection('127.0.0.1', callback.port, timeout=5)) as conn:
                conn.request('GET', '/auth/callback?' + query)
                response = conn.getresponse()
                self.assertEqual(response.status, expected)
                self.assertNotIn(b'fake-code', response.read())

        def deliver():
            data = dict(code='fake-code', state=params['state'])
            if params['client_id'] == auth.DYNAMIC:
                data['client_id'] = self.client_id
            data.update(self.callback_changes)
            send(urlencode(dict(data, state='wrong')), 400)
            send(urlencode(data) + '&code=duplicate', 400)
            send(urlencode(data), 200)

        self.callbacks.append(self.pool.submit(deliver))
        return True

    def respond(self, req):
        url = str(req.url)
        fields = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        self.calls.append((url, fields))
        if url == auth.DISCOVERY:
            return httpx2.Response(200, json=dict(issuer=auth.ISSUER,
                                   jwks_uri=auth.ISSUER+'/keys',
                                   revocation_endpoint=auth.ISSUER+'/revoke'))
        if url == auth.ISSUER+'/keys':
            return httpx2.Response(200, json=dict(keys=[self.jwk]))
        if self.error:
            return self.error
        if url == auth.ISSUER+'/revoke':
            return httpx2.Response(200, content=b'')
        self.assertEqual(url, auth.TOKEN)
        self.assertEqual(fields['client_id'], self.client_id)
        self.assertEqual(fields['resource'], auth.RESOURCE)
        if fields['grant_type'] == 'refresh_token':
            self.assertEqual(fields['refresh_token'], 'mock-refresh')
            self.assertNotIn('scope', fields)
            return httpx2.Response(200, json=dict(token_type='Bearer', expires_in=3600,
                                  scope=self.scope, access_token='mock-new', refresh_token='rotated'))
        login = self.logins[-1]
        self.assertEqual(fields['code'], 'fake-code')
        self.assertEqual(fields['redirect_uri'], login['redirect_uri'])
        digest = hashlib.sha256(fields['code_verifier'].encode()).digest()
        self.assertEqual(login['code_challenge'], base64.urlsafe_b64encode(digest).decode().rstrip('='))
        t = int(time.time())
        claims = dict(sub='me', aud=self.client_id, iss=auth.ISSUER, nonce=login['nonce'],
                      iat=t, exp=t + 300)
        claims.update(self.override)
        token = jwt.encode(claims, self.key, algorithm='RS256', headers=dict(kid='mock-key'))
        return httpx2.Response(200, json=dict(token_type='Bearer', id_token=token, expires_in=self.expiry,
                              earliest_refresh_at=self.earliest,
                              scope=self.scope, access_token='mock-access', refresh_token='mock-refresh'))

    def test_sign_in_refresh_revoke_and_sign_in_again(self):
        self.assertEqual(self.plan.status(), 'not_connected')
        with self.assertRaisesRegex(auth.AuthError, '^reauthorize$'):
            self.plan.access_token()
        self.assertFalse(self.logins)
        self.expiry = 5
        self.plan.connect()
        self.assertEqual(self.plan.status(), 'connected')
        self.assertEqual(self.logins[0]['agent_name_hint'], 'Agent OS')
        self.assertEqual(self.logins[0]['client_id'], auth.DYNAMIC)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.plan.path.stat().st_mode & 0o777, 0o600)
        second = auth.LocalPlan(self.root)
        self.assertEqual(second.access_token(), 'mock-new')
        self.assertEqual(self.plan.access_token(), 'mock-new')
        self.assertEqual(len([1 for url, _ in self.calls if url == auth.TOKEN]), 2)
        self.plan.disconnect()
        self.assertEqual(self.calls[-1], (auth.ISSUER+'/revoke',
                         dict(token='rotated', token_type_hint='refresh_token', client_id=self.client_id)))
        self.assertNotIn('rotated', self.plan.path.read_text())
        self.assertEqual(second.status(), 'not_connected')
        second.connect()
        first, last = self.logins
        self.assertEqual(last['ext_agent_host_id'], first['ext_agent_host_id'])
        self.assertEqual(last['client_id'], self.client_id)
        self.assertNotIn('agent_name_hint', last)
        for field in ('state', 'nonce', 'code_challenge'):
            self.assertNotEqual(last[field], first[field])

    def test_signed_in_without_plan_and_declined_consent(self):
        self.callback_changes['error'] = 'access_denied'
        with self.assertRaisesRegex(auth.AuthError, '^sign_in_cancelled$'):
            self.plan.connect()
        self.assertFalse(self.calls)
        self.callback_changes.clear()
        self.scope = 'openid profile email'
        with self.assertRaisesRegex(auth.AuthError, '^plan_permission_required$'):
            self.plan.connect()
        with self.assertRaisesRegex(auth.AuthError, '^reauthorize$'):
            self.plan.access_token()
        self.assertEqual(self.plan.status(), 'reauthorize')
        self.scope = auth.SCOPES
        self.plan.connect()
        self.assertEqual(self.logins[-1]['prompt'], 'consent')
        self.assertEqual(self.plan.access_token(), 'mock-access')

    def test_identity_mismatch_preserves_active_account(self):
        self.plan.connect()
        self.callback_changes['client_id'] = 'another'
        with self.assertRaisesRegex(auth.AuthError, '^invalid_callback$'):
            self.plan.connect()
        self.callback_changes.clear()
        for field, value in [('iss', 'wrong'), ('aud', 'wrong'), ('exp', 1), ('nonce', 'wrong'),
                             ('sub', 'other')]:
            self.override = {field: value}
            with self.subTest(field=field), self.assertRaisesRegex(
                    auth.AuthError, 'account_mismatch' if field == 'sub' else 'invalid_identity'):
                self.plan.connect()
            self.assertEqual(self.plan.access_token(), 'mock-access')

    def test_refresh_errors_and_unsafe_storage(self):
        self.expiry = 5
        self.plan.connect()
        with self.plan._locked(), self.assertRaisesRegex(auth.AuthError, '^account_busy$'):
            auth.LocalPlan(self.root).access_token()
        self.error = httpx2.Response(503, text='private')
        with self.assertRaisesRegex(auth.AuthError, '^oauth_unavailable$'):
            self.plan.access_token()
        self.assertEqual(self.plan.status(), 'connected')
        self.error = httpx2.Response(400, json=dict(error='invalid_grant'))
        with self.assertRaisesRegex(auth.AuthError, '^reauthorize$'):
            self.plan.access_token()
        self.assertNotIn('mock-refresh', self.plan.path.read_text())
        self.plan.path.chmod(0o644)
        with self.assertRaisesRegex(auth.AuthError, '^unsafe_local_permissions$'):
            self.plan.status()

    def test_revoke_failure_still_clears_local_credentials(self):
        self.plan.connect()
        self.error = httpx2.Response(302, headers={'Location': 'https://example.invalid/'})
        with patch.object(time, 'sleep'), self.assertRaisesRegex(auth.AuthError, '^revocation_unconfirmed$'):
            self.plan.disconnect()
        self.assertNotIn('mock-access', self.plan.path.read_text())
        self.assertEqual(sum(url.endswith('/revoke') for url, _ in self.calls), 2)

    def test_expiry_and_permission_changes(self):
        self.expiry = 45
        self.earliest = int(time.time()) + 20
        self.plan.connect()
        self.assertEqual(self.plan.access_token(), 'mock-access')
        self.scope = 'openid profile email'
        with patch.object(time, 'time', return_value=self.earliest + 1):
            with self.assertRaisesRegex(auth.AuthError, '^plan_permission_required$'):
                self.plan.access_token()
        self.assertEqual(self.plan.status(), 'reauthorize')
        self.plan.disconnect()
        self.assertEqual(self.plan.status(), 'not_connected')

    def test_browser_override_and_unsafe_discovery_rejected(self):
        with patch.dict(os.environ, BROWSER='custom'), self.assertRaisesRegex(
                auth.AuthError, '^unset_browser_override$'):
            self.plan.connect()
        self.assertFalse(self.logins)
        with patch.object(auth, '_request', return_value=dict(issuer=auth.ISSUER,
                          revocation_endpoint=auth.ISSUER+'.invalid/revoke')):
            with self.assertRaisesRegex(auth.AuthError, '^invalid_discovery$'):
                auth._endpoint('revocation_endpoint')

    def test_live_workspace_rejects_on_disk_account_switch(self):
        self.plan.connect()
        live = auth.LocalPlan(self.root)
        self.assertEqual(live.access_token(), 'mock-access')
        original = json.loads(self.plan.path.read_text())
        calls = len(self.calls)
        for field in ('sub', 'client_id'):
            changed = dict(original, **{field: 'another'})
            changed['grant'] = dict(original['grant'], access='different-user')
            auth._store(self.plan.path, changed)
            with self.subTest(field=field), self.assertRaisesRegex(auth.AuthError, '^account_mismatch$'):
                live.access_token()
        self.assertEqual(len(self.calls), calls)
