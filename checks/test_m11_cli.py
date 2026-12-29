"""M11 launcher diagnostics, with no real Docker, registry or Rust build."""
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
STUB = r"""#!/bin/sh
root=${0%/*}
read -r mode < "$root/mode"
if [ "${0##*/}" = cargo ]; then echo build >> "$root/log"; exit 37; fi
read -r endpoint < "$root/endpoint"
if [ "$1" = context ] && [ "$2" = inspect ]; then
    echo "$endpoint"
    exit 0
fi
if [ "$1" != --host ] || [ "$2" != "$endpoint" ]; then
    echo unpinned >> "$root/log"
    exit 38
fi
shift 2
echo "$1" >> "$root/log"
case "$1" in
    version)
        case "$mode" in
            stopped) echo 'Cannot connect to the Docker daemon' >&2; exit 1 ;;
            denied) echo 'permission denied while trying to connect' >&2; exit 1 ;;
        esac
        echo 28.0.0 ;;
    image)
        if [ "$mode" = inspect_error ]; then echo 'unexpected inspect failure' >&2; exit 1; fi
        if [ ! -f "$root/image" ]; then
            echo 'Error response from daemon: No such image: python:3.12-slim' >&2
            exit 1
        fi
        echo sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;
    pull)
        [ "$2" = python:3.12-slim ] || exit 39
        if [ "$mode" = pull_error ]; then echo 'registry unavailable' >&2; exit 1; fi
        : > "$root/image" ;;
    *) exit 40 ;;
esac
"""


class Launcher(unittest.TestCase):
    def probe(self, mode, *args, **env):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            root = Path(tmp)
            for name in ('docker', 'cargo'):
                path = root / name
                path.write_text(STUB)
                path.chmod(0o700)
            (root / 'dirname').symlink_to(shutil.which('dirname'))
            (root / 'python3').symlink_to(sys.executable)
            path = str(root / 'custom.sock')
            if mode != 'absent':
                # Only the file type matters. Use an inert marker where supported.
                try:
                    os.mknod(path, stat.S_IFSOCK | 0o600)
                except OSError:
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.bind(path)
            endpoint = 'ssh://remote.invalid' if mode == 'ssh' else 'unix://' + path
            (root / 'endpoint').write_text(endpoint + '\n')
            (root / 'mode').write_text(mode + '\n')
            (root / 'log').touch()
            if mode == 'cached':
                (root / 'image').touch()
            result = subprocess.run(['/bin/bash', 'run-m11.sh', *args], cwd=ROOT,
                                    env=dict(PATH=tmp, HOME=tmp, **env), timeout=12,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertNotEqual(result.returncode, 0)  # even a successful preflight stops at fake cargo
            return result.stdout, (root / 'log').read_text().splitlines()

    def test_missing_image_requires_opt_in(self):
        output, calls = self.probe('missing')
        self.assertIn('[M11:IMAGE_MISSING]', output)
        self.assertIn('--pull-if-missing', output)
        self.assertEqual(calls, ['version', 'image'])

    def test_pull_only_when_missing(self):
        for mode, extra in [('missing', ['pull', 'image']), ('cached', [])]:
            with self.subTest(mode=mode):
                output, calls = self.probe(mode, '--pull-if-missing')
                self.assertEqual(calls, ['version', 'image', *extra, 'build'], output)

    def test_remote_and_unavailable_engines_do_not_pull(self):
        for mode, code, calls in [('ssh', 'REMOTE', []), ('tcp', 'REMOTE', []),
                                  ('absent', 'SOCKET', []), ('stopped', 'ENGINE', ['version']),
                                  ('denied', 'PERMISSION', ['version']),
                                  ('inspect_error', 'DOCKER', ['version', 'image'])]:
            with self.subTest(mode=mode):
                env = {'DOCKER_HOST': 'tcp://remote.invalid:2375'} if mode == 'tcp' else {}
                output, actual = self.probe(mode, '--pull-if-missing', **env)
                self.assertIn('[M11:' + code + ']', output)
                self.assertEqual(actual, calls)

    def test_pull_failure_stops_before_build(self):
        output, calls = self.probe('pull_error', '--pull-if-missing')
        self.assertIn('[M11:PULL]', output)
        self.assertEqual(calls, ['version', 'image', 'pull'])

    def test_explicit_context_precedes_host(self):
        output, calls = self.probe('cached', DOCKER_CONTEXT='local-fixture',
                                   DOCKER_HOST='tcp://remote.invalid:2375')
        self.assertEqual(calls, ['version', 'image', 'build'], output)
