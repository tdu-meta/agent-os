"""Single-use GPT worker. The caller obtains explicit metering consent before preparation."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

if __package__:
    from .m11_docker import local_endpoint, local_id
else:
    from m11_docker import local_endpoint, local_id


DOCKERFILE = """FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN python3 -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt
COPY __init__.py openai_model.py /app/harness/
COPY worker.py .
RUN chmod 755 /app /app/harness && chmod 644 /app/worker.py /app/harness/*.py
USER 65534:65534
RUN python3 -I -B -c "import sys; sys.path.insert(0, '/app'); import openai, httpx2; from harness import run_turn; from harness.openai_model import openai_model; compile(open('/app/worker.py').read(), 'worker.py', 'exec')"
ENTRYPOINT ["python3", "-I", "-B", "/app/worker.py"]
"""
WORKER = """import asyncio, json, sys
sys.path.insert(0, '/app')
from harness import run_turn
from harness.openai_model import openai_model

try:
    model, key, prompt = json.load(sys.stdin)
    turn = run_turn(openai_model(model, key), prompt, max_steps=1, timeout=55)
    result = asyncio.run(turn)
    if key in result:
        raise ValueError()
    print(json.dumps({'answer': result}))
except Exception:
    raise SystemExit(1) from None
"""


def _docker(endpoint, *args, timeout=15, data=b''):
    # Do not inherit credentials, context overrides, shell logging or Docker client config.
    with tempfile.TemporaryDirectory() as config:
        try:
            p = subprocess.run(['docker', '--host', endpoint, *args],
                               env={'PATH': os.environ['PATH'], 'DOCKER_CONFIG': config},
                               input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError('docker_' + args[0] + '_unavailable') from None
        if p.returncode:
            raise RuntimeError('docker_' + args[0] + '_failed')
        return p.stdout


def _build(endpoint):
    # Create a fresh directory, never a build context rooted at the repository.
    with tempfile.TemporaryDirectory() as tmp:
        context = Path(tmp) / 'context'
        context.mkdir()
        source = Path(__file__).resolve().parents[1] / 'harness'
        for name in ('requirements.txt', '__init__.py', 'openai_model.py'):
            path = source / name
            if source.is_symlink() or path.is_symlink() or not path.is_file():
                raise RuntimeError('invalid_worker_source')
            (context / name).write_bytes(path.read_bytes())
        (context / 'Dockerfile').write_text(DOCKERFILE, encoding='utf8')
        (context / 'worker.py').write_text(WORKER, encoding='utf8')
        # The outer temporary directory stays private. COPY preserves source modes.
        for path in context.iterdir():
            path.chmod(0o644)
        iid = Path(tmp) / 'image-id'
        _docker(endpoint, 'build', '--iidfile', str(iid), str(context), timeout=300)
        image = iid.read_text(encoding='ascii').strip()
        if not image.startswith('sha256:'):
            raise RuntimeError('invalid_worker_image')
        return 'sha256:' + local_id(image[7:])


def prepare_worker():
    """Build without credentials. Return a callable for exactly one attempt, even on timeout."""
    endpoint = local_endpoint()
    image = _build(endpoint)
    used = threading.Lock()

    def worker(model: str, key: str, prompt: str) -> str:
        if not used.acquire(blocking=False):
            raise RuntimeError('docker_attempt_already_used')
        if not all(isinstance(v, str) and v.strip() for v in (model, key, prompt)):
            raise RuntimeError('invalid_worker_input')
        # Default bridge egress allows the provider HTTPS call. No published ports or mounts.
        cid = local_id(_docker(endpoint, 'create', '--interactive', '--pull=never',
                               '--log-driver=none', '--network=bridge', '--read-only',
                               '--cap-drop=ALL', '--security-opt=no-new-privileges',
                               '--user=65534:65534', '--pids-limit=32', '--memory=256m',
                               image).decode('ascii').strip())
        try:
            output = _docker(endpoint, 'start', '--attach', '--interactive', cid,
                             data=json.dumps([model, key, prompt]).encode(), timeout=70)
        finally:
            # Kill by validated container ID even if the attached CLI times out.
            _docker(endpoint, 'rm', '--force', cid)
        try:
            result = json.loads(output)['answer']
        except (KeyError, TypeError, ValueError, RecursionError):
            raise RuntimeError('invalid_worker_reply') from None
        if (not isinstance(result, str) or not result.strip() or key in result
                or len(result.encode()) > 16384):
            raise RuntimeError('invalid_worker_reply')
        return result

    return worker
