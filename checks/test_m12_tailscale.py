"""Offline tests: simulate the CLI and Serve requests. No real tailnet or keys."""
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import time
import tempfile
import unittest
from unittest.mock import patch

from m12_demo import rehearsal
from m12_tailscale import PhoneError, phone_config, serve_phone

DNS = 'mac.example.ts.net'


class PhoneEntry(unittest.TestCase):
    def test_status_and_port_conflict(self):
        online = {'BackendState': 'Running', 'Self': {'DNSName': DNS + '.'}}
        with patch('m12_tailscale._command', return_value='fake'), \
                patch('m12_tailscale._status') as status:
            status.side_effect = [online, {}]
            self.assertEqual(phone_config(18789), ('fake', DNS))
            for invalid in [{'BackendState': 'Stopped'},
                            dict(online, Self={'DNSName': '*.example.ts.net'}),
                            dict(online, CurrentTailnet={'MagicDNSEnabled': False})]:
                status.side_effect = [invalid]
                with self.assertRaises(PhoneError):
                    phone_config(18789)
            status.side_effect = [online, {'Foreground': {'other': {'TCP': {'18789': {}}}}}]
            with self.assertRaisesRegex(PhoneError, '18789'):
                phone_config(18789)

    def test_foreground_cli_lifetime(self):
        with tempfile.TemporaryDirectory() as temp:
            cli = Path(temp) / 'fake'
            cli.write_text("""#!/bin/sh
test "$TAILSCALE_BE_CLI" = 1 || exit 1
test "$*" = 'serve --https=18789 http://127.0.0.1:18789' || exit 2
echo 'Available within your tailnet:'
echo 'https://mac.example.ts.net:18789/'
exec sleep 10
""")
            cli.chmod(0o700)
            with serve_phone((str(cli), DNS), 18789) as proc:
                self.assertIsNone(proc.poll())
            self.assertIsNotNone(proc.poll())
            cli.write_text('#!/bin/sh\nexit 1\n')
            with self.assertRaises(PhoneError), serve_phone((str(cli), DNS), 18789):
                self.fail('unexpected readiness')

    def test_real_host(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        address = f'{DNS}:{port}'
        origin = 'https://' + address

        def request(path, expected, *, host=address, source=None, key=None, data=None):
            headers = {'Host': host, 'Content-Type': 'application/json'}
            if source:
                headers['Origin'] = source
            if key:
                headers['Authorization'] = 'Bearer ' + key
            conn = HTTPConnection('127.0.0.1', port, timeout=3)
            try:
                conn.request('POST' if data else 'GET', path,
                             json.dumps(data) if data else None, headers)
                reply = conn.getresponse()
                self.assertEqual(reply.status, expected, path)
                return reply.read()
            finally:
                conn.close()

        with rehearsal(port=port):
            request('/harness', 403)
        with rehearsal(port=port, phone_dns=DNS, delay=0) as (api, key, note):
            doc = request('/harness', 200)
            self.assertNotIn(key.encode(), doc)
            self.assertEqual(doc, request('/', 200))
            self.assertEqual(doc, request('/harness', 200, host=f'127.0.0.1:{port}'))
            request('/harness', 403, host=f'other.example.ts.net:{port}')
            request('/api/me', 401)
            request('/api/me', 401, key='0' * 64)
            request('/api/me', 403, key=key, source='http://' + address)
            request('/api/me', 403, key=key, source='https://other.example.ts.net')
            for blocked in ['/api/admin/users', '/compute', '/ws', '/api/personal-memory']:
                request(blocked, 403, key=key)
            me = json.loads(request('/api/me', 200, key=key))
            self.assertEqual(me['user_id'], api(0, 'me')['user_id'])
            job = dict(parent='main', session='Reviewer', text=note, request_id='phone')
            request('/api/children', 403, key=key, data=job)
            request('/api/children', 202, source=origin, key=key, data=job)
            self.assertEqual(api(0, 'children?parent=main')[0]['session'], 'Reviewer')
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if any(e['stage'] == 'child_result' for e in api(0, 'events?session=main')):
                    break
                time.sleep(.03)
            else:
                self.fail('missing desktop handoff')
