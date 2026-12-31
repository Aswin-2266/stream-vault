import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.handlers import watch as watch_handlers
from bot.utils import player, subtitles

SRT = "1\r\n00:00:01,000 --> 00:00:02,500\r\nவணக்கம், hello\r\n"


class TestSubtitles(unittest.TestCase):
    def test_srt_becomes_vtt(self):
        expected = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.500\nவணக்கம், hello\n"
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            self.assertEqual(subtitles.to_vtt(SRT.encode(encoding)), expected, encoding)
        self.assertIn("café", subtitles.to_vtt(SRT.replace("hello", "café").replace("வணக்கம்", "x").encode("cp1252")))
        with self.assertRaises(ValueError):
            subtitles.to_vtt(b"just some text")

    def test_names(self):
        self.assertEqual(subtitles.split_name("Film.2010.tam.srt"), ("Film.2010", "tamil"))
        self.assertEqual(subtitles.split_name("Film (2010).srt"), ("Film (2010)", None))

    def test_found_beside_video(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("Film [1080p].mkv", "Film [1080p].ta.srt", "Film [1080p] 2.srt", "Film [1080p].nfo"):
                with open(os.path.join(folder, name), "wb") as f:
                    f.write(SRT.encode())
            found = subtitles.beside_video(os.path.join(folder, "Film [1080p].mkv"))
        self.assertEqual([(t["label"], t["code"]) for t in found], [("Tamil", "ta")])


class TestPlayer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.watch = {"token": "tok", "unique_id": "u1"}
        self.db = MagicMock()
        self.db.get_watch = AsyncMock(side_effect=lambda t: self.watch if t == "tok" else None)
        self.db.get_file_by_id = AsyncMock(return_value={"unique_id": "u1", "title": "<b>Film</b>", "year": 2010})
        self.db.get_subtitles = AsyncMock(return_value=[subtitles.track("tamil", vtt="WEBVTT\n")])
        self.db.save_progress = AsyncMock()
        patcher = patch.object(player, "db", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        app = web.Application()
        app.add_routes(player.routes)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def page(self):
        return await (await self.client.get("/watch/tok")).text()

    async def test_page_resumes_and_escapes_the_title(self):
        self.watch.update(position=125.5, duration=1000, finished=False)
        page = await self.page()
        self.assertIn('data-position="125.5"', page)
        self.assertIn("&lt;b&gt;Film&lt;/b&gt; (2010)", page)
        self.assertNotIn("<b>Film", page)
        self.assertIn('label="Tamil"', page)
        self.assertNotIn("{{", page)

    async def test_finished_video_starts_over(self):
        self.watch.update(position=990, duration=1000, finished=True)
        self.assertIn('data-position="0"', await self.page())

    async def test_progress(self):
        for position, finished in ((100, False), (960, True)):
            response = await self.client.post("/watch/tok/progress", data=f'{{"position": {position}, "duration": 1000}}')
            self.assertEqual(response.status, 204)
            self.db.save_progress.assert_awaited_with("tok", position, 1000, finished)

    async def test_bad_progress_is_refused(self):
        for body in ("", "[]", '{"position": 5}', '{"position": -1, "duration": 10}', '{"position": 50, "duration": 10}',
                     '{"position": NaN, "duration": 10}', '{"position": 0, "duration": 0}'):
            self.assertEqual((await self.client.post("/watch/tok/progress", data=body)).status, 400, body)
        self.db.save_progress.assert_not_awaited()

    async def test_unknown_link_and_missing_track(self):
        self.assertEqual((await self.client.get("/watch/nope")).status, 404)
        self.assertEqual((await self.client.get("/watch/tok/subtitles/0.vtt")).status, 200)
        self.assertEqual((await self.client.get("/watch/tok/subtitles/7.vtt")).status, 404)


class TestSubtitleFiles(unittest.IsolatedAsyncioTestCase):
    async def send(self, file_name, videos, data=SRT.encode()):
        message = MagicMock()
        message.from_user.id = 7
        message.document.file_name, message.document.file_size = file_name, len(data)
        message.reply_text = AsyncMock()
        client = MagicMock()
        client.download_media = AsyncMock(return_value=MagicMock(getbuffer=lambda: data))
        fake_db = MagicMock(add_subtitle=AsyncMock())
        with patch.object(watch_handlers, "is_authorized", return_value=True), \
             patch.object(watch_handlers, "db", fake_db), \
             patch.object(watch_handlers, "search_library", AsyncMock(return_value=MagicMock(files=videos))):
            await watch_handlers.subtitle_file_handler(client, message)
        return fake_db.add_subtitle, message.reply_text

    async def test_same_name_wins(self):
        videos = [{"unique_id": "a", "file_name": "Film.2010.720p.mkv"}, {"unique_id": "b", "file_name": "Film.2010.mkv"}]
        added, _ = await self.send("film.2010.ta.srt", videos)
        self.assertEqual(added.await_args.args[0], "b")
        self.assertEqual(added.await_args.args[1]["code"], "ta")

    async def test_asks_when_unsure_and_reports_problems(self):
        videos = [{"unique_id": "a", "file_name": "Film.2010.720p.mkv"}, {"unique_id": "b", "file_name": "Film.2010.4k.mkv"}]
        added, reply = await self.send("Film.2010.srt", videos)
        added.assert_not_awaited()
        self.assertEqual(len(reply.await_args.kwargs["reply_markup"].inline_keyboard), 2)
        for args in (("Film.srt", []), ("Film.srt", videos, b"no timings")):
            added, reply = await self.send(*args)
            added.assert_not_awaited()
            self.assertIn("❌", reply.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
