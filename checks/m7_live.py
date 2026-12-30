"""Disposable two-account M7 probe. Uses a synthetic model unless explicitly opted in."""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import select
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1] / 'runtime/Agent-OS-Runtime'
IP = '127.0.0.1'
PROMPT = '请只用一个数字回答，十七加二十五等于多少？'
MOCK = 'fixture-response'


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, text, mime='text/plain'):
        raw = text.encode()
        self.send_response(code)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(raw)


class Fixture(Handler):
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        valid = (self.path == '/v1/chat/completions' and 'Authorization' not in self.headers
                 and data == dict(model='fixture', stream=False,
                                  messages=[dict(role='user', content=PROMPT)]))
        if not valid:
            self.server.bad_request.set()
            return self.reply(400, '')
        if not self.server.online:
            self.server.offline_seen.set()
            return self.reply(503, '')
        self.reply(200, json.dumps({'choices': [{'message': {'role': 'assistant',
                                                             'content': MOCK}}]}), 'application/json')


@contextmanager
def server(handler, port=0):
    with ThreadingHTTPServer((IP, port), handler) as srv:
        srv.daemon_threads = True
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            thread.join()


@contextmanager
def host(folder, accounts, port, model, limit=10, routes=None, *, listen_port=0, phone_dns=None, sdk=None):
    env = dict(PORT=str(listen_port), AGENT_OS_DB=str(folder / 'probe.db'),
               AGENT_OS_ACCOUNTS=json.dumps(accounts), AGENT_OS_MODEL_OWNER='first',
               AGENT_OS_MODEL_PORT=str(port), AGENT_OS_MODEL_NAME=model,
               AGENT_OS_MODEL_TIMEOUT_SECS=str(limit))
    if routes is not None:
        env['AGENT_OS_MODEL_ROUTES'] = json.dumps(routes)
    if sdk is not None:
        env.update(AGENT_OS_SDK_PORT=str(sdk[0]), AGENT_OS_SDK_TOKEN=sdk[1])
    if phone_dns is not None:
        env['AGENT_OS_M12_TAILSCALE_DNS'] = phone_dns
    binary = ROOT / 'target/debug/agent-os-runtime'
    with subprocess.Popen([binary], cwd=folder, env=env, stdout=subprocess.PIPE) as proc:
        try:
            check(select.select([proc.stdout], [], [], 15)[0], 'Host 启动超过 15 秒')
            match = re.search(rb'http://127[.]0[.]0[.]1:(\d+)\s', proc.stdout.readline())
            check(match, 'Host 启动失败')
            host_port = int(match[1])

            def api(user, path, payload=None, status=200):
                check(proc.poll() is None, 'Host 已退出')
                conn = HTTPConnection(IP, host_port, timeout=5)
                try:
                    headers = {'Authorization': 'Bearer ' + accounts[user]['token'],
                               'Content-Type': 'application/json'}
                    body = json.dumps(payload) if payload else None
                    conn.request('POST' if body else 'GET', '/api/' + path, body, headers)
                    res = conn.getresponse()
                    check(res.status == status, f'{path} HTTP {res.status}')
                    if status < 300:
                        return json.loads(res.read())
                finally:
                    conn.close()
            yield api
        finally:
            proc.terminate()


def snapshot(api, user):
    values = []
    for kind in ['memory', 'artifact']:
        value = api(user, f'resources?session=main&kind={kind}&name=demo')['value']
        check(value == f'{kind}-{user}', '资源归属错误')
        values.append(value)
    rows = api(user, 'events?session=main')
    check(not any(e['text'] == f'timer-{1-user}' for e in rows), '提醒串发')
    if user:
        check(all(e['text'] != PROMPT and e['stage'] != 'answer' for e in rows), '模型消息串发')
    for stage in ['answer', 'delivered']:
        texts = [e['text'] for e in rows if e['stage'] == stage]
        check(len(texts) <= 1, '重复交付')
        values.append(texts[0] if texts else '')
    return values


def view(api, label, port):
    # Read-only view over *this test's* synthetic first account. No client-selected URL or UID.
    class Reader(Handler):
        def do_GET(self):
            if (self.path != '/' or self.headers.get('Host') != f'{IP}:{port}'
                    or self.headers.get('Sec-Fetch-Site') == 'cross-site'):
                return self.reply(403, '')
            self.reply(200, label + '\nfirst / main\n' + '\n'.join(snapshot(api, 0)))
    with server(Reader, port):
        print(f'只读复验页 http://{IP}:{port}/  结束请按 Ctrl+C', flush=True)
        threading.Event().wait()


def progress(a, b):
    return ' · '.join(f"{name}={'已到' if value else '等待'}"
                      for name, value in [('模型回答', a[2]), ('提醒 A', a[3]), ('提醒 B', b[3])])


def run(args, folder, fixture):
    print('1/2  模拟离线，预期首次请求返回 HTTP 503。正在保存问题和两个账号的提醒。', flush=True)
    fixture.bad_request = threading.Event()
    fixture.offline_seen = threading.Event()
    fixture.online = False
    accounts = [dict(user_id=uid, role=role, token=secrets.token_hex(32))
                for uid, role in [('first', 'admin'), ('second', 'user')]]
    message = dict(session='main', request_id='q', kind='model', text=PROMPT)
    with host(folder, accounts, fixture.server_port, 'fixture') as api:
        api(1, 'messages', message, 403)
        original = api(0, 'messages', message, 202)
        check(fixture.offline_seen.wait(5), '未观察到离线请求')
        check(api(0, 'events?session=main')[-1]['stage'] == 'waiting_model', '问题未保留')
        for user in range(2):
            msg = dict(session='main', request_id='alarm', kind='remind',
                       text=f'timer-{user}', hold_ms=1200)
            api(user, 'messages', msg, 202)
            for kind in ['memory', 'artifact']:
                api(user, 'resources', dict(session='main', kind=kind, name='demo',
                                            value=f'{kind}-{user}'))
        check(not fixture.bad_request.is_set(), '模型请求字段异常')
    fixture.online = True
    port = args.port or fixture.server_port
    limit = args.timeout or (240 if args.port else 10)
    print(f'2/2  重启临时 Host，等待本地模型 {IP}:{port} 和提醒，最长 {limit} 秒。', flush=True)
    with host(folder, accounts, port, args.model or 'fixture', limit) as api:
        start = time.monotonic()
        previous, report_at = None, 0
        while True:
            a, b = snapshot(api, 0), snapshot(api, 1)
            elapsed = time.monotonic() - start
            status = progress(a, b)
            if status != previous or elapsed >= report_at:
                print(f'[{elapsed:5.1f}s] {status}', flush=True)
                previous, report_at = status, elapsed + 10
            if a[2] and a[3] and b[3]:
                break
            check(elapsed < limit, f'等待超过 {limit} 秒。{status}')
            time.sleep(.2)
        check((a[3], b[3]) == ('timer-0', 'timer-1'), '提醒错误')
        check(api(0, 'messages', message, 202) == dict(task=original['task'], duplicate=True),
              '重试未去重')
        check(snapshot(api, 0) == a and not fixture.bad_request.is_set(), '回放异常')
        print('临时双账号 · 离线保存、重启、提醒、归属及幂等检查通过')
        if not args.port:
            check(a[2] == MOCK, '模拟响应不符')
        label = '本地接口响应（请核实真实推理）' if args.port else '模拟模型，不能用于验收'
        print(label, ' / '.join(a), flush=True)
        if args.view:
            view(api, label, args.view)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, help='Explicit local inference port, no proxies')
    parser.add_argument('--model', help='Exact locally loaded model ID')
    parser.add_argument('--timeout', type=int, help='Seconds to wait after restart (1-900, live default 240)')
    parser.add_argument('--view', type=int, help='Loopback read-only port for the synthetic session')
    args = parser.parse_args()
    if args.timeout is not None and not 1 <= args.timeout <= 900:
        parser.error('--timeout must be 1..900 seconds')
    if ((args.port is None) != (args.model is None) or
            any(p is not None and not 1 <= p <= 65535 for p in [args.port, args.view])
            or (args.model is not None and not args.model.strip())):
        parser.error('Supply --port and --model together. Use valid ports.')
    with tempfile.TemporaryDirectory() as tmp, server(Fixture) as fixture:
        try:
            run(args, Path(tmp), fixture)
        except RuntimeError as error:
            raise SystemExit(f'M7 未完成。{error}') from None
        except KeyboardInterrupt:
            pass
