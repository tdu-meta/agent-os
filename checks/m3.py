"""M3 contract tests with an in-memory Host double. No real credentials or files."""
import asyncio
import unittest
from contextlib import asynccontextmanager


class QuotaExceeded(Exception):
    pass


class HostDouble:
    def __init__(self):
        self.events = {}
        self.resources = {}
        self.busy = set()

    @asynccontextmanager
    async def acquire(self, actor):
        if actor in self.busy:
            raise QuotaExceeded()
        self.busy.add(actor)
        try:
            yield
        finally:
            self.busy.remove(actor)

    async def emit(self, actor, session, event):
        self.events.setdefault((actor, session), []).append(event)

    async def replay(self, actor, session):
        return list(self.events.get((actor, session), []))

    async def store(self, actor, kind, name, value):
        self.resources[actor, kind, name] = value

    async def read(self, actor, owner, kind, name):
        if actor != owner:
            raise PermissionError()
        return self.resources[owner, kind, name]


class IsolationContract(unittest.IsolatedAsyncioTestCase):
    """Replace make_host with an adapter using separate authenticated clients."""
    def make_host(self):
        return HostDouble()

    async def asyncSetUp(self):
        self.host = self.make_host()

    async def test_interleaved_progress_and_results(self):
        async def task(user):
            async with self.host.acquire(user):
                for status in ('accepted', 'progress', 'result'):
                    await self.host.emit(user, 'shared-id', (user, status))
                    await asyncio.sleep(0)
        await asyncio.gather(task('A'), task('B'))
        for user in ('A', 'B'):
            self.assertEqual(await self.host.replay(user, 'shared-id'),
                             [(user, s) for s in ('accepted', 'progress', 'result')])
            self.assertEqual(await self.host.replay(user, 'another-session'), [])

    async def test_file_and_credential_ownership(self):
        for kind in ('file', 'credential'):
            for user in ('A', 'B'):
                await self.host.store(user, kind, 'same-name', 'synthetic-' + user)
            for user, other in [('A', 'B'), ('B', 'A')]:
                with self.assertRaises(PermissionError):
                    await self.host.read(user, other, kind, 'same-name')
                self.assertEqual(await self.host.read(user, user, kind, 'same-name'),
                                 'synthetic-' + user)

    async def test_per_user_limit_and_release(self):
        async with self.host.acquire('A'):
            with self.assertRaises(QuotaExceeded):
                async with self.host.acquire('A'):
                    self.fail('second concurrent job for A was accepted')
            async with self.host.acquire('B'):
                pass
        async with self.host.acquire('A'):
            pass

    async def test_cancelled_job_releases_slot(self):
        started = asyncio.Event()
        async def hold():
            async with self.host.acquire('A'):
                started.set()
                await asyncio.Event().wait()
        job = asyncio.create_task(hold())
        await asyncio.wait_for(started.wait(), 2)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        async with self.host.acquire('A'):
            pass


if __name__ == '__main__':
    unittest.main(verbosity=2)
