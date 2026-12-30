"""User-initiated Agent OS plan verification. Only a local personal Host may connect."""
import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import signal
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'checks')]
from harness import TurnError, run_turn
from harness.chatgpt_auth import AuthError, LocalPlan
from harness.chatgpt_model import chatgpt_model, models
from m7_live import IP, host, server
from m12_demo import Demo, PORT
from m12_live import Bridge

USAGE = 'https://chatgpt.com/settings/usage'
MESSAGES = {
    'plan_limit': '订阅额度不足或暂不可用。查看用量 ' + USAGE,
    'plan_permission_required': '登录成功，但未授予 ChatGPT 订阅使用权限。请检查账号或工作区权限。',
    'reauthorize': '需要重新授权。请运行 bash run-chatgpt.sh --connect。',
    'revocation_unconfirmed': '本机已断开。请在 ChatGPT 设置中核对并撤销应用授权。',
    'sign_in_cancelled': '已取消登录。',
    'no_plan_models': '账号没有可供选择的订阅模型。',
    'invalid_identity': '未能核验登录身份。',
    'account_mismatch': '登录账号与原授权不一致。请使用本人原账号。',
    'incomplete_stream': '订阅回复中途断开，未确认完成。',
    'unexpected_reply': '收到的回复与本次随机校验码不一致。',
    'catalog_unavailable': '暂时读不到订阅模型列表。',
    'plan_request_failed': '订阅请求失败，请核对权限和额度。',
    'browser_unavailable': '无法打开系统浏览器，请在本人 Mac 本机终端运行。',
}


def selection(model):
    return dict(node='Mac', account='chatgpt', model=model)


class PlanGate:
    """This adapter serves only the owner's authenticated, user-initiated turns."""
    def __init__(self, plan, choices, *, transport=None, probe=False):
        self.plan, self.choices = plan, choices
        self.transport = transport
        self.token = secrets.token_hex(32)
        self.lock = threading.Lock()
        self.spent = set()
        self.error = ''
        self.expected = 'OK-' + secrets.token_hex(4).upper() if probe else None
        self.challenge = '请只回复 ' + self.expected if probe else None

    def turn(self, task, node, model, context, *, account, session_name):
        if (node != 'Mac' or account != 'chatgpt' or model not in self.choices
                or not isinstance(session_name, str) or not session_name
                or not isinstance(context, dict) or set(context) != {'prompt','session_note','review_md'}
                or not isinstance(context['prompt'], str) or not context['prompt'].strip()):
            raise ValueError()
        if self.challenge:
            if session_name != 'main' or context['prompt'] != self.challenge:
                raise ValueError()
            prompt = self.challenge
        else:
            prompt = context['prompt']
            if context['session_note'] or context['review_md']:
                prompt = json.dumps(context, ensure_ascii=False)
        with self.lock:
            if self.error or task in self.spent or (self.challenge and self.spent):
                raise ValueError()
            self.spent.add(task)
            try:
                provider = chatgpt_model(model, self.plan, self.choices, transport=self.transport)
                return asyncio.run(run_turn(provider, prompt, max_steps=1, timeout=65))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, (AuthError, TurnError)) else ''
                self.error = reason if reason in MESSAGES else 'plan_request_failed'
                print(MESSAGES[self.error] + ' 本次入口已暂停，未自动重试或改用 API 计费。', flush=True)
                raise RuntimeError('plan_paused') from None


@contextmanager
def personal_host(gate, initial, port=0):
    # This disposable login is separate from OAuth credentials. Never expose it via Serve.
    owner = dict(user_id='first', role='admin', token=secrets.token_hex(32))
    # Host requires two principals. The unissued user has no route to the owner's plan.
    other = dict(user_id='second', role='user', token=secrets.token_hex(32))
    with tempfile.TemporaryDirectory() as folder, server(Demo) as demo, server(Bridge) as sdk:
        sdk.daemon_threads = False
        sdk.gate = gate
        demo.note, demo.delay = '请选择 Mac 和 ChatGPT 订阅。', 0
        choices = [initial] + [m for m in gate.choices if m != initial]
        routes = [dict(**selection(m), port=sdk.server_port) for m in choices[:31]]
        with host(Path(folder), [owner, other], demo.server_port, 'sample', limit=110,
                  routes=routes, listen_port=port, sdk=(sdk.server_port, gate.token)) as api:
            api(0, 'placement', dict(session='main', **selection(initial)))
            yield api, owner['token']


def probe(plan, model, *, transport=None):
    gate = PlanGate(plan, [model], transport=transport, probe=True)
    with personal_host(gate, model) as (api, _):
        payload = dict(session='main', kind='model', request_id='verify',
                       text=gate.challenge, placement=selection(model))
        task = api(0, 'messages', payload, 202)['task']
        deadline = time.monotonic() + 115
        cursor = 0
        while time.monotonic() < deadline:
            for row in api(0, 'events?session=main&after=' + str(cursor) + '&wait_ms=800'):
                cursor = row['seq']
                if row['task'] != task:
                    continue
                if row['stage'] in ('cancelled','failed'):
                    raise TurnError(gate.error or 'plan_request_failed')
                if row['stage'] == 'answer':
                    if row['text'] != gate.expected:
                        raise TurnError('unexpected_reply')
                    runs = api(0, 'placement?session=main')['runs']
                    if (len(runs) != 1 or runs[0]['task'] != task or gate.spent != {task}
                            or not selection(model).items() <= runs[0].items()):
                        raise TurnError('unverified_route')
                    return 'ACCOUNT PASS · Mac · ChatGPT 订阅 · ' + model + ' · 1 次完整回复'
    raise TurnError('incomplete_stream')


def confirm(message):
    if input(message + ' 输入 YES 继续，其他输入退出。\n').strip() != 'YES':
        raise SystemExit('已退出。')


def main():
    p = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    opts = p.add_mutually_exclusive_group()
    for flag in ('probe','status','connect','workspace','disconnect'):
        opts.add_argument('--' + flag, action='store_true')
    args = p.parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit('请在本人 Mac 的交互式终端运行。')
    if sys.platform != 'darwin':
        raise SystemExit('真实订阅入口仅供本人 Mac 本机运行。')
    for k in list(os.environ):
        if k.startswith('OPENAI_') or k in ('MODEL_API_KEY','SSLKEYLOGFILE','BROWSER'):
            os.environ.pop(k)
    plan = LocalPlan()
    if args.status:
        print('仅检查本地授权记录 ·', plan.status(), '· 管理用量', USAGE)
        return
    if args.disconnect:
        confirm('撤销 Agent OS 的 ChatGPT 授权并清除本机令牌？')
        plan.disconnect()
        print('本机授权已断开。')
        return
    if args.connect or plan.status() != 'connected':
        print('Agent OS · Continue with ChatGPT')
        print('在这台个人 Mac 的浏览器登录并允许使用 ChatGPT 方案。仅将身份及授权信息保存在本机，'
              '用于账号核验、续期和你发起的请求。不会读取 ChatGPT 对话。')
        print('随时用 bash run-chatgpt.sh --disconnect 撤销。')
        confirm('连接本人 ChatGPT 账号？')
        plan.connect()
    print('正在核对订阅授权及模型列表。')
    choices = models(plan)
    print('ChatGPT 订阅已授权 · 可选模型', len(choices), '· 管理用量', USAGE)
    if args.connect:
        return
    for i, (slug, label) in enumerate(choices.items(), 1):
        print(f'{i}. {label} ({slug})')
    value = input('选择模型序号（回车使用第一个）：').strip() or '1'
    if not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= len(choices):
        raise SystemExit('无效选择，未调用模型。')
    model = list(choices)[int(value)-1]
    print('使用 ChatGPT 方案。会占用订阅额度，若已在 ChatGPT 允许使用额外 credits，也可能消耗 credits。'
          '不会使用 API Key。')
    if not args.workspace:
        confirm(f'使用 {model} 向 OpenAI 发送 1 次随机短码验证？')
        print(probe(plan, model))
        return
    confirm('仅在本人本机使用。手动发送或派发的内容及相关会话文件会提交给所选模型。打开工作区？')
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    with personal_host(PlanGate(plan, choices), model, PORT) as (_, token):
        print(f'本人专用 · http://{IP}:{PORT}/harness · 仅本机，关闭前请勿分享')
        print('临时工作区登录令牌（勿截图或转发）', token)
        input('回车或 Ctrl+C 关闭临时工作区并清除会话，保留本地授权。')


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        raise SystemExit('已退出。若之前已提交请求，可在 ChatGPT 查看用量。') from None
    except (AuthError, TurnError) as exc:
        code = str(exc)
        print('ACCOUNT STOP ·', code, '·', MESSAGES.get(code, '未完成验证，未改用 API 计费。'))
        raise SystemExit(1) from None
    except Exception:
        raise SystemExit('ACCOUNT STOP · local_error · 请检查终端、Host、端口和网络。') from None
