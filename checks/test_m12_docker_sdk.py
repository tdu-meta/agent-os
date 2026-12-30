"""No daemon, provider calls, or real credentials."""
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

if __package__:
    from . import m12_docker_sdk as sdk
else:
    import m12_docker_sdk as sdk


class DockerSDK(unittest.TestCase):
    endpoint = 'unix:///fake/engine.sock'
    image = 'sha256:' + 'a' * 64
    cid = 'b' * 64
    key, prompt = 'fake-credential', '合成会议记录'

    def setUp(self):
        self.actions = []
        self.outcome = b'{"answer":"report"}'

    def fake(self, argv, *, env, input, stdout, stderr, timeout):
        self.assertEqual(argv[:3], ['docker', '--host', self.endpoint])
        self.assertEqual(set(env), {'PATH', 'DOCKER_CONFIG'})
        self.assertEqual(stdout, subprocess.PIPE)
        self.assertEqual(stderr, subprocess.DEVNULL)
        self.assertNotIn(self.key, repr((argv, env)))
        self.assertNotIn(self.prompt, repr((argv, env)))
        op, args = argv[3], argv[4:]
        self.actions.append(op)
        if op != 'start':
            self.assertEqual(input, b'')
        out = b''
        if op == 'build':
            context = Path(args[-1])
            self.assertEqual({p.name for p in context.iterdir()}, {
                '__init__.py', 'openai_model.py', 'requirements.txt', 'Dockerfile', 'worker.py'})
            self.assertEqual(context.parent.stat().st_mode & 0o077, 0)
            self.assertIn('USER 65534:65534\nRUN python3 -I -B', (context/'Dockerfile').read_text())
            for path in context.iterdir():
                self.assertEqual(path.stat().st_mode & 0o777, 0o644)
                self.assertNotIn(self.key.encode(), path.read_bytes())
            compile((context/'worker.py').read_text(), 'worker.py', 'exec')
            Path(args[args.index('--iidfile')+1]).write_text(self.image)
        elif op == 'create':
            self.assertEqual(args[-1], self.image)
            self.assertTrue({'--pull=never', '--log-driver=none', '--read-only', '--cap-drop=ALL',
                             '--security-opt=no-new-privileges', '--user=65534:65534',
                             '--network=bridge', '--interactive'} <= set(args))
            self.assertFalse(any(a.startswith(('--mount', '--volume', '--env', '--publish',
                                               '--privileged', '-p', '-e', '-v')) for a in args))
            out = self.cid.encode()
        elif op == 'start':
            self.assertEqual(args, ['--attach', '--interactive', self.cid])
            self.assertEqual(json.loads(input), ['gpt-test', self.key, self.prompt])
            self.assertLessEqual(timeout, 75)
            if self.outcome is None:
                raise subprocess.TimeoutExpired(argv, timeout, output=input)
            out = self.outcome
        elif op == 'rm':
            self.assertEqual(args, ['--force', self.cid])
        else:
            self.fail(op)
        return subprocess.CompletedProcess(argv, 0, out)

    def prepare(self):
        self.enterContext(patch.object(sdk, 'local_endpoint', return_value=self.endpoint))
        self.enterContext(patch.object(sdk.subprocess, 'run', side_effect=self.fake))
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY=self.key))
        return sdk.prepare_worker()

    def test_isolation_and_no_repeat(self):
        worker = self.prepare()
        self.assertEqual(worker('gpt-test', self.key, self.prompt), 'report')
        with self.assertRaisesRegex(RuntimeError, 'already_used'):
            worker('gpt-test', self.key, self.prompt)
        self.assertEqual(self.actions, ['build', 'create', 'start', 'rm'])

    def test_timeout_and_invalid_replies_cleanup(self):
        for value in [None, b'bad response', json.dumps({'answer': self.key}).encode()]:
            with self.subTest(value=value):
                self.actions = []
                self.outcome = value
                worker = self.prepare()
                with self.assertRaises(RuntimeError) as err:
                    worker('gpt-test', self.key, self.prompt)
                self.assertNotIn(self.key, str(err.exception))
                self.assertEqual(self.actions, ['build', 'create', 'start', 'rm'])

    def test_remote_refused_before_build(self):
        with patch.dict(os.environ, DOCKER_HOST='tcp://remote.invalid', DOCKER_CONTEXT=''), \
                patch.object(sdk.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'REMOTE'):
                sdk.prepare_worker()
            run.assert_not_called()
