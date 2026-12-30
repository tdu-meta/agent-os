"""One personal, local ChatGPT plan registration. No API key or shared Host state."""
import base64
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid
import webbrowser

import httpx2
import jwt

ISSUER = 'https://auth.openai.com'
RESOURCE = 'https://api.openai.com/v1'
AUTHORIZE = ISSUER + '/api/accounts/authorize'
TOKEN = ISSUER + '/api/accounts/oauth/token'
DISCOVERY = ISSUER + '/.well-known/openid-configuration'
DYNAMIC = 'dynamic_agent_client'
PLAN = 'chatgpt.tokens.use.direct'
SCOPES = 'openid profile email offline_access resource.invoke ' + PLAN
TERMINAL = {'invalid_grant', 'invalid_refresh_token', 'token_expired', 'refresh_token_expired',
            'refresh_token_invalidated', 'refresh_token_reused'}


class AuthError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and value.isascii() and all(
        c.isalnum() or c in '._~-' for c in value)


def _request(url, fields=None):
    """Only public auth endpoints. Do not follow redirects or expose an HTTP error body."""
    try:
        with httpx2.Client(trust_env=False, follow_redirects=False, timeout=15) as http:
            response = http.get(url) if fields is None else http.post(url, data=fields)
        if response.status_code == 200:
            if fields and fields.get('token_type_hint') == 'refresh_token':
                if response.content:
                    raise AuthError('revocation_unconfirmed')
                return {}
            data = response.json()
            if isinstance(data, dict):
                return data
        if response.status_code in (400, 401):
            failure = response.json().get('error')
            code = failure.get('code') if isinstance(failure, dict) else failure
            if code in TERMINAL:
                raise AuthError('reauthorize')
            if code == 'invalid_client':
                raise AuthError('invalid_client')
    except AuthError:
        raise
    except Exception:
        pass
    raise AuthError('oauth_unavailable')


def _endpoint(field):
    discovery = _request(DISCOVERY)
    url = discovery.get(field)
    if (discovery.get('issuer') != ISSUER or not isinstance(url, str)
            or not url.startswith(ISSUER + '/')):
        raise AuthError('invalid_discovery')
    return url


def _subject(token, client, nonce):
    try:
        header = jwt.get_unverified_header(token)
        if header['alg'] != 'RS256' or not header['kid']:
            raise ValueError()
        keys = _request(_endpoint('jwks_uri'))['keys']
        key, = [k for k in keys if k.get('kid') == header['kid'] and k.get('kty') == 'RSA'
                and k.get('use', 'sig') == 'sig' and k.get('alg', 'RS256') == 'RS256']
        claims = jwt.decode(token, jwt.PyJWK.from_dict(key), algorithms=['RS256'],
                            issuer=ISSUER, audience=client,
                            options={'require': ['sub', 'exp', 'iss', 'aud', 'iat']})
        if claims.get('azp', client) != client or not claims['sub']:
            raise ValueError()
        if isinstance(claims['aud'], list) and len(claims['aud']) > 1 and 'azp' not in claims:
            raise ValueError()
        if nonce is not None and not secrets.compare_digest(claims['nonce'], nonce):
            raise ValueError()
        return claims['sub']
    except AuthError:
        raise
    except Exception:
        raise AuthError('invalid_identity') from None


class _Callback(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *args):
        pass  # Request targets contain the one-time authorization code.

    def do_GET(self):
        server = self.server
        try:
            url = urlsplit(self.path)
            params = parse_qs(url.query, keep_blank_values=True, max_num_fields=24)
            if (url.scheme or url.netloc or url.path != '/auth/callback'
                    or self.headers.get_all('Host') != [f'127.0.0.1:{server.server_port}']
                    or any(len(v) != 1 for v in params.values())
                    or not secrets.compare_digest(params['state'][0], server.state)):
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            self.send_error(400)
            return
        server.result = {k: v[0] for k, v in params.items()}
        self.send_response(200)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.end_headers()
        self.wfile.write(b'Agent OS: return to your terminal to check authorization.')


def _authorize(record):
    if os.environ.get('BROWSER'):
        # A custom browser shell command can capture the authorization request.
        raise AuthError('unset_browser_override')
    state, nonce, verifier = [secrets.token_urlsafe(32) for _ in range(3)]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    saved = record.get('client_id')
    with HTTPServer(('127.0.0.1', 0), _Callback) as listener:
        listener.state, listener.result = state, None
        uri = f'http://127.0.0.1:{listener.server_port}/auth/callback'
        params = dict(client_id=saved or DYNAMIC, ext_agent_host_id=record['host'],
                      response_type='code', redirect_uri=uri, scope=SCOPES, resource=RESOURCE,
                      state=state, nonce=nonce, code_challenge_method='S256',
                      code_challenge=challenge.decode().rstrip('='))
        if not saved:
            params['agent_name_hint'] = 'Agent OS'
        elif record.get('disabled'):
            params['prompt'] = 'consent'
        # Leave account selection to the local user. Do not put tokens in browser arguments.
        if not webbrowser.open(AUTHORIZE + '?' + urlencode(params)):
            raise AuthError('browser_unavailable')
        deadline = time.monotonic() + 240
        while listener.result is None:
            listener.timeout = deadline - time.monotonic()
            if listener.timeout <= 0:
                raise AuthError('sign_in_timeout')
            listener.handle_request()
        result = listener.result
    if 'error' in result:
        raise AuthError('sign_in_cancelled' if result['error'] == 'access_denied'
                        else 'sign_in_failed')
    client = result.get('client_id', saved)
    if (not _identifier(client) or client == DYNAMIC or (saved and saved != client)
            or not result.get('code')):
        raise AuthError('invalid_callback')
    return client, nonce, dict(grant_type='authorization_code', client_id=client,
                               code=result['code'], code_verifier=verifier,
                               redirect_uri=uri, resource=RESOURCE)


def _private(path, directory=False):
    st = path.lstat()
    kind = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    if not kind or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise AuthError('unsafe_local_permissions')


def _store(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _grant(reply, previous=None):
    try:
        scopes = reply.get('scope', (previous or {}).get('scope', ''))
        if not {PLAN, 'resource.invoke'} <= set(scopes.split()):
            raise AuthError('plan_permission_required')
        if reply['token_type'].lower() != 'bearer' or type(reply['expires_in']) is not int:
            raise ValueError()
        if reply['expires_in'] <= 0:
            raise ValueError()
        issued = int(time.time())
        expires = issued + reply['expires_in']
        earliest = reply.get('earliest_refresh_at') or 0
        if isinstance(earliest, str):
            earliest = int(earliest) if earliest.isdigit() else datetime.fromisoformat(earliest).timestamp()
        if not isinstance(earliest, (int, float)):
            raise ValueError()
        if earliest > 100000000000:  # Server timestamp expressed in milliseconds.
            earliest /= 1000
        result = dict(scope=scopes, expires=expires, renew_after=earliest,
                      renew_until=issued + 30 * 86400, access=reply['access_token'],
                      refresh=reply['refresh_token'], identity=reply.get('id_token') or
                      (previous or {}).get('identity'))
        if not all(isinstance(v, str) and v and v.isascii() and v.isprintable() and ' ' not in v
                   for v in [result['access'], result['refresh'], result['identity']]):
            raise ValueError()
        return result
    except (KeyError, ValueError, TypeError, AttributeError):
        raise AuthError('invalid_token_response') from None


class LocalPlan:
    """One registration per local OS profile; only connect() opens an interactive browser."""
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else Path.home()/'.config'/'agent-os'/'chatgpt'
        self.path = self.root/'profile.json'
        self._binding = None

    def _bind(self, record):
        # A running workspace may not silently follow an on-disk profile switch.
        binding = (record.get('host'), record.get('client_id'), record.get('sub'))
        if self._binding is not None and binding != self._binding:
            raise AuthError('account_mismatch')
        if all(binding):
            self._binding = binding

    @contextmanager
    def _locked(self):
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            _private(self.root, directory=True)
            lock = self.root/'profile.lock'
            with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+') as f:
                _private(lock)
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise AuthError('account_busy') from None
                if self.path.exists() or self.path.is_symlink():
                    _private(self.path)
                    record = json.loads(self.path.read_text())
                    if (not isinstance(record, dict) or not isinstance(record.get('host'), str)
                            or not record['host'].startswith('urn:uuid:')
                            or ('client_id' in record and (record['client_id'] == DYNAMIC
                                or not _identifier(record['client_id'])))
                            or ('grant' in record and not (record.get('sub') and record.get('client_id')))):
                        raise AuthError('invalid_local_profile')
                else:
                    record = {}
                self._bind(record)
                yield record
        except AuthError:
            raise
        except Exception:
            raise AuthError('local_account_error') from None

    def connect(self):
        with self._locked() as record:
            if not record:
                record['host'] = uuid.uuid4().urn
                _store(self.path, record)
            client, nonce, fields = _authorize(record)
            if 'client_id' not in record:
                record['client_id'] = client
                _store(self.path, record)
            reply = _request(TOKEN, fields)
            sub = _subject(reply.get('id_token'), client, nonce)
            if record.get('sub', sub) != sub:
                raise AuthError('account_mismatch')
            record['sub'] = sub
            self._bind(record)
            self._save_grant(record, reply)

    def _save_grant(self, record, reply, previous=None):
        try:
            record['grant'] = _grant(reply, previous)
        except AuthError as error:
            if error.code == 'plan_permission_required':
                record.pop('grant', None)
                record['disabled'] = True
                _store(self.path, record)
            raise
        record.pop('disabled', None)
        _store(self.path, record)

    def status(self):
        with self._locked() as record:
            if not record.get('grant'):
                return 'reauthorize' if record.get('disabled') else 'not_connected'
            grant = record['grant']
            if (not {PLAN, 'resource.invoke'} <= set(grant['scope'].split())
                    or grant['renew_until'] <= time.time()):
                return 'reauthorize'
            return 'connected'

    def access_token(self):
        with self._locked() as record:
            grant = record.get('grant')
            if not grant or not {PLAN, 'resource.invoke'} <= set(grant['scope'].split()):
                raise AuthError('reauthorize')
            now = time.time()
            if now >= grant['renew_until']:
                del record['grant']
                _store(self.path, record)
                raise AuthError('reauthorize')
            if now < grant['expires'] - 60 or now < min(grant['expires'], grant['renew_after']):
                return grant['access']
            if now < grant['renew_after']:
                raise AuthError('refresh_not_ready')
            client = record['client_id']
            try:
                reply = _request(TOKEN, dict(grant_type='refresh_token', client_id=client,
                                            refresh_token=grant['refresh'], resource=RESOURCE))
            except AuthError as error:
                if error.code == 'reauthorize':
                    del record['grant']
                    _store(self.path, record)
                raise
            if 'id_token' in reply and _subject(reply['id_token'], client, None) != record['sub']:
                raise AuthError('account_mismatch')
            self._save_grant(record, reply, grant)
            return record['grant']['access']

    def disconnect(self):
        with self._locked() as record:
            grant = record.pop('grant', None)
            if grant is None:
                if record.pop('disabled', False):
                    _store(self.path, record)
                return
            try:
                for attempt in range(2):
                    try:
                        _request(_endpoint('revocation_endpoint'),
                                 dict(client_id=record['client_id'], token=grant['refresh'],
                                      token_type_hint='refresh_token'))
                        return
                    except AuthError:
                        if attempt:
                            raise AuthError('revocation_unconfirmed') from None
                        time.sleep(0.5)
            finally:
                _store(self.path, record)
