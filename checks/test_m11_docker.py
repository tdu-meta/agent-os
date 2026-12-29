"""Mock the Docker boundary. Exercise the real Host with a local Python worker. Never run Docker."""
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch
if __package__:
    from . import m11_docker as mod
else:
    import m11_docker as mod


class DockerBoundary(TestCase):
    def test_command(self):
        args = mod.command('python:3.12-slim')
        self.assertIn('--pull=never', args)
        self.assertIn('--network=none', args)
        self.assertNotIn('--publish', args)
        self.assertTrue({'--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges'} <= set(args))
        self.assertFalse({'-v', '--mount', '--privileged', '--env'} & set(args))
        compile(mod.WORKER, '<fixture>', 'exec')
        for image in ('--privileged','untrusted.example/python:3.12','python:latest'):
            with self.assertRaises(ValueError):
                mod.command(image)


    def test_cleanup_after_failure(self):
        cid = 'c'*64
        with patch.object(mod, 'docker', side_effect=[cid, '']) as call:
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                with mod.container('cfg', 'python:3.12-slim', 'sha256:'+'a'*64) as actual:
                    self.assertEqual(actual, cid)
                    raise RuntimeError('stopped')
        self.assertEqual(call.call_args_list[-1].args, ('cfg', 'rm', '--force', cid))

    def test_probe_with_mocked_docker(self):
        cid = 'e' * 64
        image_id = 'sha256:' + 'd' * 64
        actions = []

        def fake(config, *args, payload=None):
            actions.append(args[0])
            if args[0] == 'version':
                return 'test'
            if args[0] == 'image':
                return image_id
            if args[0] == 'run':
                self.assertIn(image_id, args)
                return cid
            if args[0] == 'exec':
                self.assertEqual(args[1:4], ('-i', cid, 'python3'))
                self.assertEqual(args[4:], ('-I', '-B', '-c', mod.WORKER))
                return subprocess.run([sys.executable, *args[4:]], input=payload,
                                      capture_output=True, text=True, check=True,
                                      timeout=4).stdout.strip()
            self.assertEqual(args, ('rm', '--force', cid))
            return ''

        # Never emit a real-device pass marker during a synthetic test.
        with (patch.object(mod, 'local_endpoint', return_value='unix:///fixture'),
              patch.object(mod, 'docker', side_effect=fake), patch('builtins.print') as output):
            mod.run('python:3.12-slim')
        self.assertTrue(output.call_args.args[0].startswith('M11 PASS'))
        self.assertEqual(actions, ['version', 'image', 'run', 'exec', 'rm'])
