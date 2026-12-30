"""Interactive M12 rehearsal. No API keys, SDK or user database."""
from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import select
import signal
import sys
import tempfile
import time

from m7_live import Handler, IP, check, host, server
from m12_fixture import answer, sample
from m12_tailscale import PhoneError, phone_config, serve_phone

PORT = 18789
START = '生成本次演练的模拟会议记录'
MODELS = ('demo-A', 'demo-B')


class Demo(Handler):
    def do_POST(self):
        self.connection.settimeout(5)
        if (self.path != '/v1/chat/completions' or 'Origin' in self.headers
                or 'Transfer-Encoding' in self.headers or 'Authorization' in self.headers
                or self.headers.get('Host') != f'{IP}:{self.server.server_port}'
                or self.headers.get('Content-Type') != 'application/json'):
            return self.reply(400, '')
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 131072:
                return self.reply(400, '')
            req = json.loads(self.rfile.read(size))
            model = req['model']
            content = req['messages'][0]['content']
            if (not isinstance(content, str) or req != dict(model=model, stream=False,
                    messages=[dict(role='user', content=content)])):
                return self.reply(400, '')
            if model == 'sample':
                text = self.server.note if content == START else '请选择 local-demo 节点，再试一次。'
            elif model in MODELS:
                prompt = json.loads(content)['prompt']
                if prompt == self.server.note or prompt == '测试取消':
                    time.sleep(self.server.delay)
                text = answer(model, content)
            else:
                return self.reply(400, '')
        except (KeyError, IndexError, TypeError, ValueError, RecursionError):
            return self.reply(400, '')
        result = dict(choices=[dict(message=dict(role='assistant', content=text))])
        try:
            self.reply(200, json.dumps(result), 'application/json')
        except (BrokenPipeError, ConnectionResetError):
            pass  # A cancelled rehearsal may close a slow responder mid-reply.


@contextmanager
def rehearsal(*, port=0, delay=7, phone_dns=None):
    accounts = [dict(user_id=uid, role=role, token=secrets.token_hex(32))
                for uid, role in [('first', 'user'), ('second', 'admin')]]
    with tempfile.TemporaryDirectory() as folder, server(Demo) as srv:
        srv.note, srv.delay = sample(), delay
        routes = [dict(node='local-demo', model=m, port=srv.server_port) for m in MODELS]
        with host(Path(folder), accounts, srv.server_port, 'sample', limit=25,
                  routes=routes, listen_port=port, phone_dns=phone_dns) as api:
            task = api(0, 'messages', dict(session='main', kind='model',
                       request_id='exercise', text=START), 202)['task']
            deadline = time.monotonic() + 8
            after = 0
            while True:
                check(time.monotonic() < deadline, '生成示例超时')
                rows = api(0, f'events?session=main&after={after}&wait_ms=1000')
                if any(r['task'] == task and r['stage'] == 'answer'
                       and r['text'] == srv.note for r in rows):
                    break
                if rows:
                    after = rows[-1]['seq']
            api(0, 'placement', dict(session='main', node='local-demo', model=MODELS[0]))
            yield api, accounts[0]['token'], srv.note


def progress(api, note):
    """Check only server evidence. Cannot attest which physical devices were used."""
    main = api(0, 'events?session=main')
    if not any(e['stage'] == 'child_wake' and e['text'] == 'Reviewer' for e in main):
        return '等待 Reviewer 回传。请保留默认子会话名。'
    reply = answer('demo-A', json.dumps(dict(prompt=note, session_note=note)))
    results = [e for e in main if e['stage'] == 'child_result']
    if len(results) != 1 or results[0]['text'] != reply:
        return '请检查主会话是否只收到一份完整汇总。'
    child = api(0, 'events?session=Reviewer')
    runs = {r['task']: r for r in api(0, 'placement?session=Reviewer')['runs']}
    last = 0
    for model, question in [('demo-A', '谁缺负责人'), ('demo-B', '未完成编号')]:
        expected = answer(model, json.dumps(dict(prompt=question, session_note=note, review_md=reply)))
        found = next((e for e in child if e['seq'] > last and e['stage'] == 'answer'
                      and runs.get(e['task'], {}).get('model') == model and e['text'] == expected), None)
        if not found:
            return f'在 Reviewer 保存首轮回复为 review.md，选择 {model} 发送「{question}」。'
        last = found['seq']
    cp = api(0, 'checkpoint?session=Reviewer')
    if cp['session_note'] != note or cp['review_md'] != reply:
        return '请检查 Reviewer 的原始任务与 review.md。'
    if not any(e['stage'] == 'cancelled' for e in child):
        return '在 Reviewer 发送「测试取消」，随即点击「取消任务」。'
    return 'M12 DEMO · 1 次回传 · 文件与规则一致 · 2 个模拟模型 · 取消已记录'


def main():
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        raise SystemExit('请在交互终端运行，勿将临时令牌写入日志。')
    phone = phone_config(PORT) if sys.argv[1:] == ['--tailscale'] else None
    if phone:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.default_int_handler)
    with rehearsal(port=PORT, phone_dns=phone[1] if phone else None) as (api, token, note), \
            serve_phone(phone, PORT) as serve:
        print(f'Mac · 临时演练 · 模拟模型 · http://{IP}:{PORT}/harness')
        print('仅供本次登录的临时令牌，请勿转发或截图：')
        print(token)
        print('手机 Main Chat → 用此回复派发 → 确认派发 → 关闭页面。')
        print('Mac 打开 Reviewer → 保存首轮回复为 review.md。')
        print('demo-A 问「谁缺负责人」→ demo-B 问「未完成编号」→ 发送「测试取消」并取消。')
        while True:
            print('回车核对进度，Ctrl+C 结束并清除临时库。', flush=True)
            while serve is not None and not select.select([sys.stdin], [], [], 1)[0]:
                if serve.poll() is not None:
                    print('手机入口已关闭。Mac 会话仍保留，可继续查看和核对进度。', flush=True)
                    serve = None
            input()
            print(progress(api, note))


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('\n已结束演练。')
    except PhoneError as error:
        raise SystemExit(str(error)) from None
    except (RuntimeError, OSError) as error:
        raise SystemExit(f'演练无法继续。请确认 {PORT} 端口空闲且 Host 正常运行。{error}') from None
