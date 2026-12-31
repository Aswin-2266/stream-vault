import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import config
from bot.utils import streamer

MB = streamer.CHUNK_SIZE
DATA = os.urandom(5 * MB + 12345)


class FakeTelegram:
    """Serves DATA like Hydrogram: 1 MiB chunks, four at once, errors swallowed."""
    max_concurrent_transmissions = 4

    def __init__(self, data=DATA, delay=0.0):
        self.data, self.delay = data, delay
        self.asked: list[int] = []
        self.active = self.most_active = 0
        self.failures: dict[int, int] = {}
        self.slots = asyncio.Semaphore(4)

    async def stream_media(self, file_id, offset=0, limit=0):
        async with self.slots:
            for index in range(offset, offset + limit):
                self.asked.append(index)
                self.active += 1
                self.most_active = max(self.most_active, self.active)
                await asyncio.sleep(self.delay)
                self.active -= 1
                if self.failures.get(index, 0) > 0:
                    self.failures[index] -= 1
                    return
                yield self.data[index * MB:(index + 1) * MB]


class TestStreaming(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        streamer.set_bot_instance(self.telegram)
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(DATA)
        self.addCleanup(os.remove, f.name)
        common = {"file_name": "a.mkv", "mime_type": "video/x-matroska", "file_size": len(DATA)}
        docs = {"local": {**common, "file_id": "", "local_path": f.name}, "telegram": {**common, "file_id": "x"}}
        fake_db = AsyncMock()
        fake_db.get_file_by_id = AsyncMock(side_effect=docs.get)
        patcher = patch.object(streamer, "db", fake_db)
        patcher.start()
        self.addCleanup(patcher.stop)

        app = web.Application()
        app.add_routes(streamer.routes)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get(self, source, range_header=None, method="GET"):
        headers = {"Range": range_header} if range_header else {}
        async with self.client.request(method, f"/stream/{source}", headers=headers) as r:
            return r.status, r.headers, await r.read()

    async def test_ranges(self):
        size = len(DATA)
        cases = {
            "bytes=0-99": (0, 100),
            f"bytes={MB - 5}-{MB + 4}": (MB - 5, MB + 5),
            f"bytes={3 * MB}-": (3 * MB, size),
            "bytes=-500": (size - 500, size),
            f"bytes=-{size * 2}": (0, size),
            f"bytes=10-{size * 2}": (10, size),
        }
        for source in ("local", "telegram"):
            for header, (start, stop) in cases.items():
                with self.subTest(source=source, range=header):
                    status, headers, body = await self.get(source, header)
                    self.assertEqual(status, 206)
                    self.assertEqual(headers["Content-Range"], f"bytes {start}-{stop - 1}/{size}")
                    self.assertTrue(body == DATA[start:stop])

    async def test_whole_file(self):
        for source in ("local", "telegram"):
            status, headers, body = await self.get(source)
            self.assertEqual((status, headers["Content-Type"]), (200, "video/x-matroska"))
            self.assertTrue(body == DATA)

    async def test_impossible_ranges_get_416(self):
        for source in ("local", "telegram"):
            for header in (f"bytes={len(DATA)}-", f"bytes={len(DATA) + 10}-", "bytes=abc"):
                with self.subTest(source=source, range=header):
                    status, _, _ = await self.get(source, header)
                    self.assertEqual(status, 416)
        self.assertEqual(self.telegram.asked, [])

    async def test_head_downloads_nothing(self):
        for source in ("local", "telegram"):
            status, headers, body = await self.get(source, method="HEAD")
            self.assertEqual((status, headers["Content-Length"], body), (200, str(len(DATA)), b""))
            self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(self.telegram.asked, [])

    async def test_small_range_fetches_only_its_chunk(self):
        await self.get("telegram", "bytes=-500")
        self.assertEqual(self.telegram.asked, [5])

    async def test_reads_ahead_within_limit(self):
        self.telegram.delay = 0.02
        await self.get("telegram")
        self.assertEqual(self.telegram.most_active, config.STREAM_READ_AHEAD)
        self.assertEqual(self.telegram.asked, [0, 1, 2, 3, 4, 5])

    async def test_failed_chunk_is_retried(self):
        self.telegram.failures = {2: 1}
        self.assertTrue((await self.get("telegram"))[2] == DATA)

    async def test_failure_at_start_is_reported(self):
        self.telegram.failures = {0: 99}
        self.assertEqual((await self.get("telegram"))[0], 502)

    async def test_failure_midway_disconnects(self):
        self.telegram.failures = {3: 99}
        with self.assertRaises(aiohttp.ClientError):
            await asyncio.wait_for(self.get("telegram"), 10)

    async def test_seeking_away_stops_downloads(self):
        big = 200 * MB
        self.telegram.data = bytes(big)
        self.telegram.delay = 0.01
        doc = {"file_name": "a.mkv", "file_size": big, "file_id": "x"}
        streamer.db.get_file_by_id = AsyncMock(return_value=doc)
        for _ in range(5):
            response = await self.client.get("/stream/telegram")
            await response.content.readexactly(MB)
            response.close()
        await asyncio.sleep(0.5)
        asked = len(self.telegram.asked)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.telegram.asked), asked)
        self.assertLess(asked, 200)
        self.assertEqual(len(streamer._fetches), 0)


if __name__ == "__main__":
    unittest.main()
