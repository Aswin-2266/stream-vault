import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import config
from bot.utils import media_folder
from bot.utils.cleaner import clean_storage


class FakeDb:
    def __init__(self):
        self.docs = {}

    async def media_folder_files(self):
        return list(self.docs.values())

    async def save_file(self, info):
        self.docs[info["unique_id"]] = {**self.docs.get(info["unique_id"], {}), **info}

    async def remove_media_folder_files(self, ids):
        for unique_id in ids:
            del self.docs[unique_id]


class TestMediaFolder(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.db = FakeDb()
        for patcher in (patch.object(config, "MEDIA_DIR", self.dir), patch.object(media_folder, "db", self.db)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, size=10):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"0" * size)
        return path

    async def test_adds_updates_and_removes(self):
        path = self.write("Film (2010)/Film (2010).mkv")
        self.write("Film (2010)/Film (2010).srt")
        self.write(".hidden/Other.mkv")
        self.assertEqual(await media_folder.scan_media_folder(), {"added": 1, "removed": 0})
        (doc,) = self.db.docs.values()
        self.assertEqual((doc["local_path"], doc["mime_type"]), (os.path.abspath(path), "video/x-matroska"))

        self.write("Film (2010)/Film (2010).mkv", size=20)
        self.assertEqual(await media_folder.scan_media_folder(), {"added": 0, "removed": 0})
        (updated,) = self.db.docs.values()
        self.assertEqual((updated["file_size"], updated["unique_id"]), (20, doc["unique_id"]))

        self.write("Second.mkv")
        os.remove(path)
        self.assertEqual(await media_folder.scan_media_folder(), {"added": 1, "removed": 1})

    async def test_unmounted_disk_keeps_the_library(self):
        path = self.write("Film.mkv")
        await media_folder.scan_media_folder()
        os.remove(path)
        self.assertEqual(await media_folder.scan_media_folder(), {"added": 0, "removed": 0})
        shutil.rmtree(self.dir)
        await media_folder.scan_media_folder()
        self.assertEqual(len(self.db.docs), 1)

    async def test_cleaner_never_touches_it(self):
        old = time.time() - 90 * 86400
        kept, purged = self.write("media/Film.mkv"), self.write("cache/Film.mkv")
        for path in (kept, purged):
            os.utime(path, (old, old))
        with patch.object(config, "DOWNLOAD_DIR", self.dir), \
             patch.object(config, "MEDIA_DIR", os.path.join(self.dir, "media")):
            clean_storage()
        self.assertTrue(os.path.exists(kept))
        self.assertFalse(os.path.exists(purged))


if __name__ == "__main__":
    unittest.main()
