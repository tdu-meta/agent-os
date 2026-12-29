"""Opt-in Docker → local node proof. Uses no downloaded image, live model or real data."""
import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile

if __package__:
    from .m7_live import IP, Handler, check, host, server
    from .test_m11_live import Node, await_stage
else:
    from m7_live import IP, Handler, check, host, server
    from test_m11_live import Node, await_stage

# Executed inside the temporary node with no access to the Host filesystem.
WORKER = r"""
import json, sys
req = json.load(sys.stdin)
item = json.loads(req['messages'][0]['content'])['review_md']
print('docker/' + req['model'] + '/' + item)
"""


def local_id(value):
    if not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('Unexpected Docker resource ID')
    return value


def command(image):
    if not re.fullmatch(r'python:3\.1[1-9](?:\.\d+)?(?:-[a-z0-9.-]+)?', image):
        raise ValueError('Expected a local Python 3.11+ tag, e.g. python:3.12-slim')
    return ['run', '--detach', '--pull=never', '--network=none',
            '--read-only', '--cap-drop=ALL',
            '--user', '65534:65534', '--pids-limit=32', '--memory=96m',
            '--security-opt=no-new-privileges', '--entrypoint', 'python3',
            image, '-I', '-B', '-c', 'import time; time.sleep(120)']


def docker(config, *args, payload=None):
    sock = next((s for s in [Path.home()/'.docker/run/docker.sock',
                             Path('/var/run/docker.sock')] if s.is_socket()), None)
    check(sock is not None, 'No local Docker socket')
    result = subprocess.run(['docker', '--host', 'unix://' + str(sock), *args],
                            env={'PATH': os.environ['PATH'], 'DOCKER_CONFIG': config},
                            input=payload or '', capture_output=True, text=True, timeout=30)
    check(result.returncode == 0, 'Local Docker action failed: ' + args[0])
    return result.stdout.strip()


@contextmanager
def container(config, image):
    # Only an already installed, operator-selected image. No network or mounts.
    args = command(image)
    image_id = docker(config, 'image', 'inspect', '--format', '{{.Id}}', image)
    check(image_id.startswith('sha256:'), 'Expected a local image ID')
    local_id(image_id[7:])
    args[args.index(image)] = image_id
    cid = local_id(docker(config, *args))
    try:
        yield cid
    finally:
        docker(config, 'rm', '--force', cid)


def bridge(config, cid, item, rule):
    # The Rust model adapter uses loopback HTTP. Only one specific synthetic
    # request can go to the network-disabled container over Docker stdin.
    context = dict(prompt='review', review_md=item, session_note=rule)

    class Local(Handler):
        def do_POST(self):
            self.connection.settimeout(4)
            if (self.path != '/v1/chat/completions'
                    or self.headers.get('Host') != f'{IP}:{self.server.server_port}'
                    or self.headers.get('Content-Type') != 'application/json'
                    or 'Origin' in self.headers or 'Transfer-Encoding' in self.headers):
                return self.reply(400, '')
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 4096:
                    return self.reply(400, '')
                request = json.loads(self.rfile.read(size))
                content = request['messages'][0]['content']
                if (json.loads(content) != context or request != dict(
                        model='model-1', stream=False, messages=[dict(role='user', content=content)])):
                    return self.reply(400, '')
            except (KeyError, IndexError, ValueError, TypeError, RecursionError):
                return self.reply(400, '')
            try:
                text = docker(config, 'exec', '-i', local_id(cid), 'python3', '-I', '-B', '-c',
                              WORKER, payload=json.dumps(request))
            except (RuntimeError, subprocess.SubprocessError, OSError):
                return self.reply(503, '')
            data = dict(choices=[dict(message=dict(role='assistant', content=text))])
            self.reply(200, json.dumps(data), 'application/json')

    return Local


def run(image):
    accounts = [dict(user_id=u, role=r, token=secrets.token_hex(32))
                for u, r in [('first', 'admin'), ('second', 'user')]]
    item = secrets.token_hex(6) + ' blocked'
    rule = 'Count blocked items'
    message = dict(session='review', kind='model', request_id='one', text='review')
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as config:
        with container(config, image) as cid, server(bridge(config, cid, item, rule)) as relay:
            port = relay.server_port
            entry = dict(node='docker', model='model-1')
            with host(Path(folder), accounts, port, 'default', routes=[dict(entry, port=port)]) as api:
                api(0, 'placement', dict(session='review', **entry))
                for kind, name, value in [('memory','session.md',rule), ('artifact','review.md',item)]:
                    api(0, 'resources', dict(session='review', kind=kind, name=name, value=value))
                task = api(0, 'messages', message, 202)['task']
                check(await_stage(api, task, 'answer') == 'docker/model-1/' + item, 'Docker response')
        # Both processes are gone. Discard staged data from this temporary DB only.
        with closing(sqlite3.connect(Path(folder)/'probe.db')) as db:
            check(db.execute('DELETE FROM session_resources').rowcount == 2, 'Missing staged files')
            db.commit()
        with server(Node) as local:
            local.runs, local.label, local.gate = [], 'local', None
            routes = [dict(node='local', model=m, port=local.server_port) for m in ('model-1','model-2')]
            with host(Path(folder), accounts, local.server_port, 'default', routes=routes) as api:
                for i, model in enumerate(('model-1', 'model-2')):
                    api(0, 'placement', dict(session='review', node='local', model=model))
                    turn = dict(message, request_id=str(i), text='read')
                    task = api(0, 'messages', turn, 202)['task']
                    check(await_stage(api, task, 'answer') == 'local/'+model+'/'+item, 'Local response')
                    check(local.runs[i] == (model, dict(prompt='read', session_note=rule, review_md=item)),
                          'Context lost on handoff')
                check(api(0, 'checkpoint?session=review')['revision'] == 3, 'Wrong revision')
    print('M11 PASS · Docker stopped → local node continued · 3 turns · 2 synthetic models · ' + sys.platform)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-local-docker', action='store_true', required=True)
    parser.add_argument('--image', default='python:3.12-slim')
    args = parser.parse_args()
    run(args.image)
