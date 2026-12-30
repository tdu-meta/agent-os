"""Three-turn M12 verification on a fresh Host. Only main() enables metered providers."""
import argparse
import asyncio
from contextlib import contextmanager
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import tempfile
import threading
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'checks')]
from harness import run_turn
from harness.muse_model import MODEL, muse_model
from harness.openai_model import openai_model
from m7_live import Handler, IP, check, host, server
from m12_demo import Demo, PORT, seed
from m12_docker_sdk import prepare_worker
from m12_fixture import sample
from m12_tailscale import phone_config, serve_phone

GPT = 'gpt-6.1-terra'
QUESTIONS = ('谁缺负责人', '未完成编号')


class Gate:
    """A single disposable verification session. A spent attempt cannot be reclaimed."""
    def __init__(self, gpt, execute, *, mac_account="openai-api"):
        self.note = sample()
        if mac_account not in ('openai-api', 'chatgpt'):
            raise ValueError()
        self.routes = [('Docker', gpt, 'openai-api'), ('Mac', gpt, mac_account),
                       ('Mac', MODEL, 'meta-api')]
        self.execute = execute
        self.token = secrets.token_hex(32)
        self.lock = threading.Lock()
        self.results = []
        self.spent = set()
        self.error = ''
        self.active = False
        self.host_api = None

    def prepare(self, step, context):
        if not isinstance(context, dict) or set(context) != {'prompt', 'review_md', 'session_note'}:
            raise ValueError()
        prompt = self.note if step == 0 else QUESTIONS[step - 1]
        if context['session_note'] != self.note or context['prompt'] != prompt:
            raise ValueError()
        if step == 0:
            if context['review_md'] is not None:
                raise ValueError()
            return (self.note + '\n仅输出完整的 Markdown 表格，保持列、行顺序和每个单元格原文。'
                    '不要加标题、说明或代码块。')
        # A provider reply is usable only once the Host has committed that task.
        if self.host_api is None:
            raise ValueError()
        prior = self.host_api(0, 'events?session=Reviewer')
        if delivered(prior, self.results) != self.results:
            raise ValueError()
        if context['review_md'] != self.results[0][1]:
            raise ValueError()
        return ('按以下会话的原规则查询 review.md。只输出符合问题的完整编号，'
                '按原顺序排列，多个编号用空格分隔，不要解释。\n'
                + json.dumps(context, ensure_ascii=False))

    def validate(self, step, reply):
        lines = self.note.splitlines()
        if not isinstance(reply, str) or len(reply.encode()) > 4096:
            return False
        if step == 0:
            def cells(line):
                return [c.strip() for c in line.strip().strip('|').split('|')]
            table = [cells(line) for line in reply.splitlines() if line.strip()]
            return (len(table) == 5 and len(table[1]) == 4
                    and all(re.fullmatch(r':?-+:?', c) for c in table[1])
                    and table[0] == cells(lines[1]) and table[2:] == list(map(cells, lines[3:])))
        ids = [line.split()[0] for line in lines[-2:]]
        return re.split(r'[、,，\s]+', reply.strip()) == ids[:step]

    def turn(self, task, node, model, context, *, account, session_name):
        with self.lock:
            step = len(self.results)
            if (self.active or self.error or step >= 3 or task in self.spent
                    or session_name != 'Reviewer' or (node, model, account) != self.routes[step]):
                raise ValueError()
            prompt = self.prepare(step, context)
            self.spent.add(task)
            self.active = True
        try:
            reply = self.execute(step, model, prompt, account)
            if not self.validate(step, reply):
                self.error = f'第 {step + 1} 轮返回的表格或编号与预期不符。'
                raise ValueError()
            with self.lock:
                self.results.append((task, reply))
            return reply
        except Exception:
            self.error = self.error or f'第 {step + 1} 轮调用失败或结果未知。'
            raise RuntimeError('attempt_closed') from None
        finally:
            with self.lock:
                self.active = False


class Bridge(Handler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def do_POST(self):
        gate = self.server.gate
        def single(name):
            values = self.headers.get_all(name, [])
            return values[0] if len(values) == 1 else ''
        if (self.path != '/v1/chat/completions'
                or single('Host') != f'{IP}:{self.server.server_port}'
                or single('Content-Type') != 'application/json'
                or 'Transfer-Encoding' in self.headers or 'Origin' in self.headers
                or not secrets.compare_digest(single('Authorization').encode(),
                                              ('Bearer ' + gate.token).encode())):
            return self.reply(403, '')
        try:
            task = single('X-Agent-Task')
            size = int(single('Content-Length'))
            if not re.fullmatch('[1-9][0-9]{0,18}', task) or not 0 < size <= 65536:
                raise ValueError()
            req = json.loads(self.rfile.read(size))
            msg = req['messages'][0]
            if (req.get('stream') is not False or req != dict(session=req['session'], account=req['account'],
                    node=req['node'], model=req['model'], stream=False,
                    messages=[dict(role='user', content=msg['content'])])):
                raise ValueError()
            result = gate.turn(int(task), req['node'], req['model'], json.loads(msg['content']),
                               account=req['account'], session_name=req['session'])
        except (KeyError, IndexError, TypeError, ValueError, RecursionError, RuntimeError):
            return self.reply(409, '')
        body = dict(choices=[dict(message=dict(role='assistant', content=result))])
        self.reply(200, json.dumps(body), 'application/json')


@contextmanager
def session(gate, port=0, phone_dns=None, *, delay=12):
    accounts = [dict(user_id=u, role=r, token=secrets.token_hex(32))
                for u, r in [('first', 'user'), ('second', 'admin')]]
    with tempfile.TemporaryDirectory() as folder, server(Demo) as local, server(Bridge) as sdk:
        # Finish the bounded worker cleanup even when the terminal disconnects.
        sdk.daemon_threads = False
        sdk.gate = gate
        local.note, local.delay = gate.note, delay
        routes = [dict(node=n, model=m, account=a, port=sdk.server_port) for n, m, a in gate.routes]
        routes.append(dict(node='local-demo', model='demo-A', port=local.server_port))
        with host(Path(folder), accounts, local.server_port, 'sample', limit=120,
                  routes=routes, listen_port=port, phone_dns=phone_dns,
                  sdk=(sdk.server_port, gate.token)) as api:
            seed(api, gate.note)
            api(0, 'placement', dict(session='main', node='Docker', model=gate.routes[0][1], account='openai-api'))
            gate.host_api = api
            yield api, accounts[0]['token']


def delivered(events, results):
    tasks = {t for t, _ in results}
    return [(r['task'], r['text']) for r in events
            if r['stage'] == 'answer' and r['task'] in tasks]


def progress(gate, api):
    with gate.lock:
        if gate.error:
            return gate.error + '本次验证已停止。请先核对供应商调用记录，不会自动重试。'
        if gate.active:
            return '正在等待模型。请勿重新提交。'
        results = gate.results.copy()
    if not results:
        return '等待手机向 Reviewer 派发原始表格。'
    events = api(0, 'events?session=Reviewer')
    if any(r['stage'] in ('cancelled', 'failed') and r['task'] in gate.spent for r in events):
        return '付费任务已取消或未交付。请停止本次实测并核对供应商记录，勿重复提交。'
    if delivered(events, results) != results:
        return '等待 Host 确认本轮回复，请勿重新提交。'
    parent = api(0, 'events?session=main')
    if ([r['text'] for r in parent if r['stage'] == 'child_result'] != [results[0][1]]
            or [r['text'] for r in parent if r['stage'] == 'child_wake'] != ['Reviewer']):
        return '尚未核对到唯一回传。请检查主会话，勿重复派发。'
    if len(results) < 3:
        return ('请保存 Reviewer 首轮回复，再用 Mac / GPT 问「谁缺负责人」。'
                if len(results) == 1 else '请保持 Mac，改用 Muse Spark 问「未完成编号」。')
    cp = api(0, 'checkpoint?session=Reviewer')
    runs = api(0, 'placement?session=Reviewer')['runs']
    routes = {r['task']: (r['node'], r['model'], r.get('account', '')) for r in runs}
    slow = {r['task'] for r in events if r['stage'] == 'submitted' and r['text'] == '测试取消'
            and routes.get(r['task']) == ('local-demo', 'demo-A', '')}
    cancelled = any(e['stage'] == 'cancelled' and e['task'] in slow for e in events)
    if (cp['review_md'] != results[0][1] or cp['session_note'] != gate.note
            or [routes.get(t) for t, _ in results] != gate.routes):
        return '三轮交付或文件核对尚未通过。请检查 Reviewer。'
    return ('三轮回传核对通过 · Docker → Mac · ' + gate.routes[0][1] + ' → ' + MODEL
            + ' · ' + ' → '.join(r[2] for r in gate.routes) + ' · 1 次汇总 · 文件与规则一致 · 取消记录'
            + ('已确认' if cancelled else '待确认'))


def providers(worker, openai_key, meta_key, *, transport=None, subscription=None):
    def execute(step, model, prompt, account):
        authorized = ('openai-api', 'chatgpt' if subscription is not None else 'openai-api', 'meta-api')
        if step not in (0, 1, 2) or account != authorized[step]:
            raise ValueError('account_mismatch')
        if step == 0:
            return worker(model, openai_key, prompt)
        if step == 1 and subscription is not None:
            from harness.chatgpt_model import chatgpt_model
            plan, choices = subscription
            provider = chatgpt_model(model, plan, choices, transport=transport)
        elif step == 1:
            provider = openai_model(model, openai_key, transport=transport)
        else:
            provider = muse_model(model, meta_key, transport=transport)
        return asyncio.run(run_turn(provider, prompt, max_steps=1, timeout=55))
    return execute


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--allow-metered', action='store_true', required=True)
    parser.add_argument('--tailscale', action='store_true')
    parser.add_argument('--gpt-model', default=GPT)
    parser.add_argument('--mac-account', choices=['openai-api', 'chatgpt'], default='openai-api')
    args = parser.parse_args()
    check(re.fullmatch(r'gpt-[A-Za-z0-9._-]{1,90}', args.gpt_model), '请指定可用的 GPT 模型 ID')
    check(sys.stdin.isatty() and sys.stdout.isatty(), '请使用交互式终端，不要重定向或录屏。')
    check(not os.getenv('OPENAI_LOG') and not os.getenv('OPENAI_CUSTOM_HEADERS'),
          '请关闭 OPENAI_LOG 和 OPENAI_CUSTOM_HEADERS。')
    # Remove the keys before calling any Docker or Tailscale subprocess.
    os.environ.pop('SSLKEYLOGFILE', None)
    os.environ.pop('OPENAI_ADMIN_KEY', None)
    gpt_key = os.environ.pop('OPENAI_API_KEY', '')
    meta_key = os.environ.pop('MODEL_API_KEY', '')
    use_plan = args.mac_account == 'chatgpt'
    check(not use_plan or sys.platform == 'darwin', '订阅验收仅限本人 Mac 本机运行。')
    print(f'最多 3 次请求：Docker / OpenAI API / {args.gpt_model}、'
          f'Mac / {args.mac_account} / {args.gpt_model}、Mac / Meta API / {MODEL}。')
    if use_plan:
        print('第二轮仅用本人已连接的 ChatGPT 订阅。请勿共享工作区或登录令牌。')
        print('可能消耗已授权的 ChatGPT credits。管理用量 https://chatgpt.com/settings/usage')
    print('OpenAI 和 Meta 将收到合成记录。首轮 GPT 表格会交给 Meta。容器将使用 GPT 密钥。')
    print('价格由各自账号决定。取消或超时可能已经计费。')
    check(input('同意本次调用请输入 RUN，其他输入退出：').strip() == 'RUN', '已退出，未调用模型。')
    subscription = None
    if use_plan:
        from harness.chatgpt_auth import LocalPlan
        from harness.chatgpt_model import models
        from harness import TurnError
        plan = LocalPlan()
        try:
            choices = models(plan)
        except (TurnError, RuntimeError):
            raise RuntimeError('无法读取订阅模型，请先运行 bash run-chatgpt.sh。未调用模型。') from None
        check(args.gpt_model in choices, '该模型不在订阅列表。请选择两个账号都支持的 --gpt-model。')
        subscription = (plan, choices)
    phone = phone_config(PORT) if args.tailscale else None
    print('准备本机 Docker 临时执行环境，首次构建可能需要几分钟。', flush=True)
    worker = prepare_worker()
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        gpt_key = gpt_key or getpass.getpass('OpenAI API key（隐藏输入）：')
        meta_key = meta_key or getpass.getpass('Meta Model API key（隐藏输入）：')
    check(all(k and k.isascii() and k.isprintable() and ' ' not in k for k in (gpt_key, meta_key))
          and gpt_key != meta_key, '需要两个不同的有效密钥。')
    execute = providers(worker, gpt_key, meta_key, subscription=subscription)
    gate = Gate(args.gpt_model, execute, mac_account=args.mac_account)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    with session(gate, PORT, phone[1] if phone else None) as (api, token), serve_phone(phone, PORT):
        print(f'Mac · http://{IP}:{PORT}/harness')
        print('临时登录令牌，只在上述工作区输入，不要分享：', token)
        print('手机 Main Chat → 用此回复派发 → 保持 Reviewer 和原文 → 确认派发。')
        print(f'在 Reviewer 保存首轮回复为 review.md → Mac / {args.mac_account} → 问「谁缺负责人」。')
        print('同一会话改选 Meta API / Muse Spark → 问「未完成编号」。')
        print('手机重新打开 Reviewer，选 local-demo → 发送「测试取消」并取消。')
        while True:
            input('回车核对。Ctrl+C 结束并清除临时库。')
            print(progress(gate, api))


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('已退出。若有已发送的请求，请核对供应商用量。')
    except (RuntimeError, OSError, getpass.GetPassWarning) as error:
        raise SystemExit(str(error) if isinstance(error, RuntimeError) else '无法启动，请检查本机环境。') from None
