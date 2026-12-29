"""Opt-in Docker → local node proof. Synthetic data. Image download requires explicit opt-in."""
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


class MissingImage(RuntimeError):
    pass


def cli(args, env, stage, *, payload=None, timeout=15):
    # Keep Docker's raw stderr, private paths and context metadata out of reports.
    try:
        result = subprocess.run(['docker', *args], env=env, input=payload or '',
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'[M11:TIMEOUT] {stage} 超时。请检查本机 Docker 是否就绪。') from None
    except OSError:
        raise RuntimeError('[M11:CLI] 无法运行 Docker 命令。请检查安装和可执行权限。') from None
    if result.returncode == 0:
        return result.stdout.strip()
    err = result.stderr.lower()
    if 'permission denied' in err or 'operation not permitted' in err:
        raise RuntimeError(f'[M11:PERMISSION] {stage} 被拒绝。请检查本机 Docker 的访问权限。')
    if stage == 'image' and ('no such image' in err or 'no such object' in err):
        raise MissingImage()
    if stage == 'version' or 'cannot connect' in err or 'connection refused' in err:
        raise RuntimeError('[M11:ENGINE] 无法连接本机 Docker。启动 Docker，等 docker info 成功后重试。')
    if stage == 'pull':
        raise RuntimeError('[M11:PULL] 下载失败。请检查网络和 Docker Hub 访问权限，手动拉取后重试。')
    if stage == 'context':
        raise RuntimeError('[M11:CONTEXT] 无法读取 Docker 配置。请运行 docker context ls 检查当前选择。')
    raise RuntimeError(f'[M11:DOCKER] Docker {stage} 失败（退出码 {result.returncode}）。')


def local_endpoint():
    # Only inspect local context metadata. No daemon operation before validating the URI.
    explicit = os.environ.get('DOCKER_HOST')
    if explicit and not os.environ.get('DOCKER_CONTEXT'):
        uri = explicit
    else:
        env = {k: os.environ[k] for k in ('PATH', 'HOME', 'DOCKER_CONFIG', 'DOCKER_CONTEXT')
               if k in os.environ}
        uri = cli(['context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], env, 'context')
    if not re.fullmatch(r'unix:///[^/\x00-\x1f?#][^\x00-\x1f?#]*', uri):
        raise RuntimeError('[M11:REMOTE] 只支持本机 Unix 套接字。请用 docker context ls 检查配置和 DOCKER_HOST。')
    try:
        ready = Path(uri[len('unix://'):]).is_socket()
    except PermissionError:
        raise RuntimeError('[M11:PERMISSION] 无法访问本机 Docker 套接字目录。') from None
    if not ready:
        raise RuntimeError('[M11:SOCKET] 当前 Docker 配置的套接字不存在。请启动本机 Docker 并检查 docker context ls。')
    return uri


def docker(engine, *args, payload=None):
    uri, config = engine
    return cli(['--host', uri, *args], {'PATH': os.environ['PATH'], 'DOCKER_CONFIG': config},
               args[0], payload=payload, timeout=180 if args[0] == 'pull' else 30)


def prepare(engine, image, pull_if_missing):
    command(image)  # Validate the tag before any image operation.
    docker(engine, 'version', '--format', '{{.Server.Version}}')
    print('M11 · 已连接本机 Docker', flush=True)
    inspect = ('image', 'inspect', '--format', '{{.Id}}', image)
    try:
        image_id = docker(engine, *inspect)
    except MissingImage:
        if not pull_if_missing:
            raise RuntimeError(f'[M11:IMAGE_MISSING] 本机缺少 {image}。如需下载并继续，运行 bash run-m11.sh {image} --pull-if-missing') from None
        print('M11 · 正在下载 ' + image, flush=True)
        docker(engine, 'pull', image)
        try:
            image_id = docker(engine, *inspect)
        except MissingImage:
            raise RuntimeError('[M11:PULL] 下载后未找到指定镜像。请检查本机 Docker。') from None
    check(image_id.startswith('sha256:'), 'Expected a local image ID')
    local_id(image_id[7:])
    print('M11 · 镜像已就绪 ' + image, flush=True)
    return image_id


@contextmanager
def container(engine, image, image_id):
    # Run exactly the inspected image on the same local endpoint, with no network or mounts.
    args = command(image)
    args[args.index(image)] = image_id
    cid = local_id(docker(engine, *args))
    try:
        yield cid
    finally:
        docker(engine, 'rm', '--force', cid)


def bridge(engine, cid, item, rule):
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
                text = docker(engine, 'exec', '-i', local_id(cid), 'python3', '-I', '-B', '-c',
                              WORKER, payload=json.dumps(request))
            except (RuntimeError, subprocess.SubprocessError, OSError):
                return self.reply(503, '')
            data = dict(choices=[dict(message=dict(role='assistant', content=text))])
            self.reply(200, json.dumps(data), 'application/json')

    return Local


def run(image, *, pull_if_missing=False, build=False):
    accounts = [dict(user_id=u, role=r, token=secrets.token_hex(32))
                for u, r in [('first', 'admin'), ('second', 'user')]]
    item = secrets.token_hex(6) + ' blocked'
    rule = 'Count blocked items'
    message = dict(session='review', kind='model', request_id='one', text='review')
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as config:
        engine = (local_endpoint(), config)
        image_id = prepare(engine, image, pull_if_missing)
        if build:
            root = Path(__file__).resolve().parents[1] / 'runtime/Agent-OS-Runtime'
            subprocess.run(['cargo', 'build', '--locked', '--target-dir', str(root / 'target')],
                           cwd=root, check=True)
        with container(engine, image, image_id) as cid, server(bridge(engine, cid, item, rule)) as relay:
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
    parser.add_argument('--pull-if-missing', action='store_true', help='Download the Python image only if missing')
    parser.add_argument('--build', action='store_true', help='Build the Host after checking Docker')
    args = parser.parse_args()
    try:
        run(args.image, pull_if_missing=args.pull_if_missing, build=args.build)
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
