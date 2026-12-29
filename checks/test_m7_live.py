"""Build the Rust debug binary first, then run python3 checks/test_m7_live.py."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import unittest

if __package__:
    from .m7_live import Handler, server
else:
    from m7_live import Handler, server


class ProbeTest(unittest.TestCase):
    def probe(self, *, failures=0, tools=False, gated=False, timeout=8):
        progress = threading.Event()
        calls, lines = [], []

        class Model(Handler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append((self.path, request['model'], request['stream']))
                if failures is None or len(calls) <= failures:
                    return self.reply(503, 'unavailable')
                # An unflushed or late status must not pass the live progress check.
                if gated and not progress.wait(4):
                    return self.reply(500, 'no progress before model response')
                message = dict(role='assistant', content='42')
                if tools:
                    message['tool_calls'] = []
                self.reply(200, json.dumps({'choices': [{'message': message}]}),
                           'application/json')

        with server(Model) as srv:
            cmd = [sys.executable, str(Path(__file__).with_name('m7_live.py')),
                   '--port', str(srv.server_port), '--model', 'synthetic:latest',
                   '--timeout', str(timeout)]
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  encoding='utf-8', start_new_session=True) as proc:
                def read():
                    for line in proc.stdout:
                        lines.append(line)
                        if '模型回答=等待' in line:
                            progress.set()

                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                try:
                    proc.wait(timeout=timeout + 10)
                except subprocess.TimeoutExpired:
                    # The temporary Rust host also inherits the probe's pipes.
                    os.killpg(proc.pid, signal.SIGKILL)
                    raise
                finally:
                    reader.join(3)
        output = ''.join(lines)
        self.assertTrue(calls, output)
        self.assertEqual(set(calls), {('/v1/chat/completions', 'synthetic:latest', False)})
        if failures is not None:
            self.assertEqual(proc.returncode, 0, output)
            self.assertEqual(len(calls), failures + 1, output)
            self.assertIn('memory-0 / artifact-0 / 42 / timer-0', output)
            self.assertEqual(output.count('timer-0'), 1)
            self.assertNotIn('timer-1', output)
        return proc.returncode, output

    def test_progress_before_reply_and_single_delivery(self):
        self.probe(gated=True)

    def test_transient_503(self):
        self.probe(failures=1)

    def test_empty_tool_calls(self):
        self.probe(tools=True)

    def test_timeout_separates_model_and_both_timers(self):
        code, output = self.probe(failures=None, timeout=3)
        self.assertNotEqual(code, 0)
        for marker in ('模型回答=等待', '提醒 A=已到', '提醒 B=已到'):
            self.assertIn(marker, output.splitlines()[-1])


if __name__ == '__main__':
    unittest.main()
