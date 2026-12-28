"""M6 transport experiment. Local TCP only, no Tailscale or Rust integration."""
import asyncio
import json
import unittest


class Reconnect(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.results = {}
        self.executions = []
        self.connections = 0
        self.server = await asyncio.start_server(self.worker, '127.0.0.1', 0)
        self.address = self.server.sockets[0].getsockname()
        self.task = dict(user='A', session='main', request_id='1', text='demo')

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def worker(self, reader, writer):
        try:
            self.connections += 1
            job = json.loads(await reader.readline())
            key = tuple(job[k] for k in ('user', 'session', 'request_id'))
            if key not in self.results:
                self.executions.append(key)
                self.results[key] = job['text'], {'result': len(self.executions)}
            text, response = self.results[key]
            if self.connections == 1:
                return  # committed, then link dropped before ACK
            if text != job['text']:
                response = {'error': 'request conflict'}
            writer.write(json.dumps(response).encode() + b'\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def dispatch(self, **changes):
        reader, writer = await asyncio.open_connection(*self.address)
        try:
            writer.write(json.dumps({**self.task, **changes}).encode() + b'\n')
            await writer.drain()
            reply = await asyncio.wait_for(reader.readline(), 2)
            return json.loads(reply) if reply else None
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_ack_loss_retry_and_duplicate(self):
        self.assertIsNone(await self.dispatch())
        self.assertEqual(len(self.executions), 1)
        self.assertEqual(await self.dispatch(), {'result': 1})
        self.assertEqual(await self.dispatch(), {'result': 1})
        self.assertEqual(self.connections, 3)
        self.assertEqual(len(self.executions), 1)

    async def test_conflicting_request_rejected(self):
        self.assertIsNone(await self.dispatch())
        self.assertEqual(await self.dispatch(text='changed'), {'error': 'request conflict'})
        self.assertEqual(len(self.executions), 1)

    async def test_scope(self):
        self.assertIsNone(await self.dispatch())
        self.assertEqual(await self.dispatch(user='B'), {'result': 2})
        self.assertEqual(await self.dispatch(session='other'), {'result': 3})
        self.assertEqual(await self.dispatch(), {'result': 1})


if __name__ == '__main__':
    unittest.main(verbosity=2)
