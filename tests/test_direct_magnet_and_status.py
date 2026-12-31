import os
import re
import time
import shutil
import hashlib
import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock
import config
from bot.utils.torrent import (
    extract_magnets,
    enrich_magnet,
    parse_magnet,
    parse_torrent_file,
    get_cached_torrent,
    cache_torrent,
    STANDARD_TRACKERS
)
from bot.utils.fast_upload import (
    NonBlockingProgressReporter,
    fast_send_document,
    _extract_sent_message_id
)
from bot.utils.vm_leech import (
    VMLeechManager,
    find_download_files,
    guess_mime_type,
    _build_inline_keyboard,
    parse_aria2c_progress_line
)
from bot.utils.streamer import _build_content_disposition
from bot.utils.system_stats import (
    format_duration,
    collect_system_stats,
    format_status_message
)


class TestMagnetParsing(unittest.TestCase):
    def test_extract_magnets_from_text(self):
        sample = (
            "Here is a movie:\n"
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Sample.Movie),\n"
            "Duplicate: magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Sample.Movie\n"
            "And another: magnet:?xt=urn:btih:MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
        )
        mags = extract_magnets(sample)
        self.assertEqual(len(mags), 2)
        self.assertFalse(mags[0].endswith(","))
        self.assertFalse(mags[0].endswith(")"))

    def test_parse_hex_magnet_and_enrichment(self):
        raw = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Inception+2010+1080p+Tamil&tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce"
        parsed = parse_magnet(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["hash"], "0123456789ABCDEF0123456789ABCDEF01234567")
        self.assertEqual(parsed["title"], "Inception 2010 1080p Tamil")
        self.assertIn("Tamil", parsed["languages"])
        self.assertEqual(parsed["quality"], "1080p")
        # Ensure duplicate tracker wasn't added twice
        occurrences = len(re.findall(r"tracker\.opentrackr\.org", parsed["magnet"], re.IGNORECASE))
        self.assertEqual(occurrences, 1)
        # Ensure missing standard trackers were appended
        self.assertIn("open.stealth.si", parsed["magnet"])

    def test_parse_base32_magnet(self):
        # 32-char base32 representation
        raw = "magnet:?xt=urn:btih:MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"
        parsed = parse_magnet(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(len(parsed["hash"]), 40)
        self.assertTrue(all(c in "0123456789ABCDEF" for c in parsed["hash"]))
        self.assertTrue(parsed["title"].startswith("Magnet "))

    def test_parse_invalid_magnet(self):
        self.assertIsNone(parse_magnet("https://example.com"))
        self.assertIsNone(parse_magnet("magnet:?dn=NoHashHere"))

    def test_cache_roundtrip(self):
        item = {"hash": "abcd1234" * 5, "title": "Test", "magnet": "magnet:?xt=urn:btih:" + "abcd1234" * 5}
        cache_torrent(item)
        cached = get_cached_torrent("ABCD1234" * 5)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["title"], "Test")


class TestVMLeechDirectFeatures(unittest.TestCase):
    def setUp(self):
        self.test_dir = "test_direct_leech_temp"
        os.makedirs(self.test_dir, exist_ok=True)
        self.orig_dir = config.DOWNLOAD_DIR
        config.DOWNLOAD_DIR = self.test_dir

    def tearDown(self):
        config.DOWNLOAD_DIR = self.orig_dir
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_find_download_files_any_type(self):
        zip_path = os.path.join(self.test_dir, "archive.zip")
        aria_meta = os.path.join(self.test_dir, "archive.zip.aria2")
        tor_meta = os.path.join(self.test_dir, "meta.torrent")
        with open(zip_path, "wb") as f:
            f.write(b"x" * 1024)
        with open(aria_meta, "wb") as f:
            f.write(b"meta")
        with open(tor_meta, "wb") as f:
            f.write(b"tor")

        files = find_download_files(self.test_dir, allow_any_type=True)
        self.assertEqual([os.path.basename(p) for p in files], ["archive.zip"])
        self.assertIn(guess_mime_type(zip_path), ("application/zip", "application/x-zip-compressed"))

    def test_find_download_files_filters_video_samples(self):
        sample = os.path.join(self.test_dir, "sample.mkv")
        movie = os.path.join(self.test_dir, "feature.mkv")
        with open(sample, "wb") as f:
            f.write(b"0" * 1024)
        with open(movie, "wb") as f:
            f.seek(26 * 1024 * 1024)
            f.write(b"\0")

        files = find_download_files(self.test_dir, allow_any_type=True)
        self.assertEqual([os.path.basename(p) for p in files], ["feature.mkv"])

    def test_toggle_duplicate_and_cancel(self):
        mgr = VMLeechManager()
        tid = "A" * 40
        task = {
            "task_id": tid,
            "title": "Linux ISO",
            "magnet": f"magnet:?xt=urn:btih:{tid}",
            "save_to_vault": False,
            "allow_any_type": True
        }
        mgr.enqueue(task)
        self.assertEqual(mgr.is_duplicate(tid), "queued")

        # Toggle OFF -> ON -> OFF
        self.assertTrue(mgr.toggle_save_to_vault(tid))
        self.assertFalse(mgr.toggle_save_to_vault(tid))

        # Cancel removes pending task and marks cancelled
        self.assertTrue(mgr.cancel_task(tid))
        self.assertIsNone(mgr.is_duplicate(tid))
        self.assertIn(tid, mgr.cancelled_tasks)

    def test_inline_keyboard_states_and_callback_length(self):
        tid = "B" * 40
        kb_dl = _build_inline_keyboard(task_id=tid, info_hash=tid, phase="downloading", save_to_vault=False)
        callbacks = [btn["callback_data"] for row in kb_dl for btn in row]
        self.assertIn(f"tog_vlt_{tid}", callbacks)
        self.assertIn(f"ref_leech_{tid}", callbacks)
        self.assertIn(f"can_leech_{tid}", callbacks)
        self.assertIn(f"copy_mag_{tid}", callbacks)
        for cb in callbacks:
            self.assertLessEqual(len(cb.encode("utf-8")), 64)

        kb_done = _build_inline_keyboard(task_id=tid, info_hash=tid, phase="done", vault_uploaded=False, has_local_files=True)
        done_cbs = [btn["callback_data"] for row in kb_done for btn in row]
        self.assertIn(f"up_vlt_{tid}", done_cbs)
        self.assertIn(f"del_loc_{tid}", done_cbs)

    def test_content_disposition_helper(self):
        self.assertEqual(_build_content_disposition('movie"1.mp4', force_download=False), 'inline; filename="movie1.mp4"')
        self.assertEqual(_build_content_disposition("archive.zip", force_download=True), 'attachment; filename="archive.zip"')

    def test_parse_aria2c_metadata_never_shows_100_percent(self):
        meta_line = "[#1a2b3c 16KiB/16KiB(100%) CN:4 SEED:1 DL:8.0KiB] [METADATA]"
        parsed = parse_aria2c_progress_line(meta_line, default_size="Detecting...", default_seeds="0")
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["is_metadata"])
        self.assertEqual(parsed["pct"], 0)
        self.assertEqual(parsed["size"], "Detecting...")
        self.assertEqual(parsed["peers"], "4")
        self.assertEqual(parsed["seeds"], "1")

        real_line = "[#1a2b3c 190MiB/3.8GiB(4%) CN:12 SEED:3 DL:4.2MiB ETA:14m30s]"
        parsed_real = parse_aria2c_progress_line(real_line, default_size="Detecting...", default_seeds="0")
        self.assertIsNotNone(parsed_real)
        self.assertFalse(parsed_real["is_metadata"])
        self.assertEqual(parsed_real["pct"], 4)
        self.assertEqual(parsed_real["size"], "3.8GiB")
        self.assertEqual(parsed_real["downloaded"], "190MiB / 3.8GiB")
        self.assertEqual(parsed_real["speed"], "4.2MiB")
        self.assertEqual(parsed_real["eta"], "14m30s")
        self.assertEqual(parsed_real["peers"], "12")
        self.assertEqual(parsed_real["seeds"], "3")


class TestSystemStats(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(3665), "1h 1m 5s")
        self.assertEqual(format_duration(90061), "1d 1h 1m 1s")

    def test_collect_and_format_status(self):
        stats = collect_system_stats()
        self.assertIn("cpu", stats)
        self.assertIn("ram", stats)
        self.assertIn("disk", stats)
        self.assertIn("gpu", stats)
        self.assertIn("network", stats)
        self.assertIn("active_leeches", stats)
        self.assertIn("queued_leeches", stats)

        msg = format_status_message(stats)
        self.assertIn("Oracle Cloud VM Resource Status", msg)
        self.assertIn("CPU", msg)
        self.assertIn("RAM", msg)
        self.assertIn("Disk", msg)
        self.assertIn("GPU", msg)
        self.assertIn("Network I/O", msg)
        self.assertIn("Leech Queue", msg)


class TestTorrentDecodeAndFastUpload(unittest.TestCase):
    def setUp(self):
        self.test_dir = "test_torrent_fast_temp"
        os.makedirs(self.test_dir, exist_ok=True)

    def tearDown(self):
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_parse_torrent_file_exact_info_hash(self):
        info_raw = b"d6:lengthi1048576e4:name16:Movie.1080p.Test12:piece lengthi16384e6:pieces20:01234567890123456789e"
        expected_hash = hashlib.sha1(info_raw).hexdigest().upper()
        tr1 = b"udp://custom.tracker:1337/announce"
        tr2 = b"udp://backup.tracker:6969/announce"
        torrent_bytes = (
            b"d8:announce" + str(len(tr1)).encode() + b":" + tr1
            + b"13:announce-listll" + str(len(tr2)).encode() + b":" + tr2 + b"ee"
            + b"4:info" + info_raw + b"e"
        )
        tor_path = os.path.join(self.test_dir, "sample.torrent")
        with open(tor_path, "wb") as f:
            f.write(torrent_bytes)

        parsed = parse_torrent_file(tor_path)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["hash"], expected_hash)
        self.assertEqual(parsed["title"], "Movie.1080p.Test")
        self.assertEqual(parsed["size"], "1.00 MB")
        self.assertEqual(parsed["quality"], "1080p")
        self.assertIn(tr1.decode(), parsed["trackers"])
        self.assertIn(tr2.decode(), parsed["trackers"])
        self.assertIn(f"urn:btih:{expected_hash}", parsed["magnet"])
        # Ensure standard trackers were appended
        self.assertIn("open.stealth.si", parsed["magnet"])

    def test_non_blocking_progress_reporter(self):
        reporter = NonBlockingProgressReporter(min_interval=5.0)
        done = threading.Event()
        calls = []

        def slow_fn(val):
            calls.append(val)
            time.sleep(0.15)
            done.set()

        t0 = time.time()
        started = reporter.dispatch(slow_fn, "first", force=True)
        elapsed = time.time() - t0
        self.assertTrue(started)
        self.assertLess(elapsed, 0.05)  # Must return immediately without blocking

        # Second overlapping call must be skipped while first is in flight
        self.assertFalse(reporter.dispatch(slow_fn, "second", force=True))
        self.assertTrue(done.wait(timeout=2.0))
        self.assertEqual(calls, ["first"])

        # Within min_interval, non-forced call is throttled
        self.assertFalse(reporter.dispatch(slow_fn, "third", force=False))

    def test_fast_send_document_small_file_fallback(self):
        small_path = os.path.join(self.test_dir, "tiny.txt")
        with open(small_path, "wb") as f:
            f.write(b"hello world")

        mock_client = MagicMock()
        mock_msg = MagicMock()
        mock_client.send_document = AsyncMock(return_value=mock_msg)

        res = asyncio.run(
            fast_send_document(
                client=mock_client,
                chat_id=12345,
                file_path=small_path,
                caption="hi",
                num_sessions=4
            )
        )
        self.assertIs(res, mock_msg)
        mock_client.send_document.assert_awaited_once()

    def test_engine_choice_callback_lengths(self):
        tid = "C" * 40
        for prefix in ("dl_vm_", "dl_gh_", "dl_dismiss_", "tog_vlt_", "ref_leech_", "can_leech_"):
            self.assertLessEqual(len(f"{prefix}{tid}".encode("utf-8")), 64)

    def test_cloud_leech_metadata_parser(self):
        import scripts.cloud_leech as cloud_leech
        meta_line = "[#deadbe 12KiB/12KiB(100%) CN:3 SEED:1 DL:4.0KiB] [METADATA]"
        parsed = cloud_leech.parse_aria2c_line(meta_line, default_size="Detecting...", default_seeds="0")
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["is_metadata"])
        self.assertEqual(parsed["pct"], 0)
        self.assertEqual(parsed["size"], "Detecting...")

    def test_extract_sent_message_id(self):
        fake = MagicMock()
        fake.updates = []
        fake.id = 999
        self.assertEqual(_extract_sent_message_id(fake), 999)


if __name__ == "__main__":
    unittest.main()
