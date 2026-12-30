"""Private, foreground Tailscale Serve for the disposable M12 Host only."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import time

MAC_CLI = Path('/Applications/Tailscale.app/Contents/MacOS/Tailscale')


class PhoneError(RuntimeError):
    pass


def _command():
    exe = shutil.which('tailscale')
    if not exe and MAC_CLI.is_file():
        exe = str(MAC_CLI)
    if not exe:
        raise PhoneError('找不到 Tailscale。请在 Mac 打开 Tailscale 并启用 CLI 集成。')
    return exe


def _status(exe, *args):
    try:
        result = subprocess.run([exe, *args, 'status', '--json'], text=True, timeout=8,
                                env=dict(os.environ, TAILSCALE_BE_CLI='1'),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True)
        data = json.loads(result.stdout)
        if isinstance(data, dict) or (args and data is None):
            return data or {}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    raise PhoneError('无法读取 Tailscale 状态。请确认 Mac 已连接，客户端支持 tailscale serve。')


def _occupied(config, port):
    # Check both persistent rules and any other foreground sessions. Never reset them.
    return (str(port) in (config.get('TCP') or {})
            or any(key.endswith(f':{port}') for key in (config.get('Web') or {}))
            or any(key.endswith(f':{port}') for key in (config.get('AllowFunnel') or {}))
            or any(_occupied(child, port) for child in (config.get('Foreground') or {}).values()))


def phone_config(port):
    exe = _command()
    status = _status(exe)
    if status.get('BackendState') != 'Running':
        raise PhoneError('请先在 Mac 登录并连接 Tailscale。')
    dns = ((status.get('Self') or {}).get('DNSName') or '').removesuffix('.').lower()
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if ((status.get('CurrentTailnet') or {}).get('MagicDNSEnabled') is False
            or not re.fullmatch(fr'{label}\.{label}\.ts\.net', dns)):
        raise PhoneError('需要启用 MagicDNS，并取得这台 Mac 的完整 .ts.net 域名。')
    if _occupied(_status(exe, 'serve'), port):
        raise PhoneError(f'Tailscale 已在使用 {port}，保留现有规则。请检查 tailscale serve status。')
    return exe, dns


def _ready(proc, url):
    deadline = time.monotonic() + 180
    buf = b''
    while proc.poll() is None:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
            raise PhoneError('Serve 启动超时。请检查 Tailscale 的 HTTPS 授权和网络。')
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            break
        buf += chunk
        while b'\n' in buf:
            line, buf = buf.split(b'\n', 1)
            msg = line.decode(errors='replace').strip()
            if msg.partition(' ')[0].rstrip('/') == url:
                return
            if 'https://' in msg:  # Forward interactive setup instructions from the CLI.
                print(msg, flush=True)
    raise PhoneError('Serve 未启动。请检查上方 Tailscale 提示和端口占用。')


@contextmanager
def serve_phone(config, port):
    if not config:
        yield None
        return
    exe, dns = config
    url = f'https://{dns}:{port}'
    print('正在启动私有 Tailscale Serve。首次签发 HTTPS 证书时，设备域名会进入公开证书日志。')
    print('若终端提示启用 HTTPS，请按 Tailscale 的提示完成一次授权。', flush=True)
    # No --bg, Funnel, reset or global off. The foreground process owns this route.
    with subprocess.Popen([exe, 'serve', f'--https={port}', f'http://127.0.0.1:{port}'],
                          env=dict(os.environ, TAILSCALE_BE_CLI='1'),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as proc:
        try:
            _ready(proc, url)
            print(f'iPhone · Safari 打开 {url}/harness')
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
