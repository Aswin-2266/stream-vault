import os
import shutil
import subprocess
import tempfile
import unittest

from bot.utils.splitter import get_video_duration, split_video_file


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg is not installed")
class TestSplitter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_dir = tempfile.mkdtemp()
        cls.source = os.path.join(cls.source_dir, "source.mkv")
        # 8 still seconds, then 8 of noise: cutting by time alone gives very uneven parts.
        subprocess.run([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=black:s=160x120:d=8:r=25",
            "-f", "lavfi", "-i", "nullsrc=s=160x120:d=8:r=25,geq=random(1)*255:128:128",
            "-filter_complex", "[0][1]concat=n=2:v=1", "-c:v", "libx264", "-preset", "ultrafast", "-g", "12", cls.source,
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.source_dir)

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.video = shutil.copy(self.source, os.path.join(self.dir, "100% Film.2010.mkv"))
        self.size = os.path.getsize(self.video)

    def test_every_part_fits(self):
        limit = self.size // 3
        parts = split_video_file(self.video, limit)
        self.assertGreaterEqual(len(parts), 4)
        for number, part in enumerate(parts):
            self.assertEqual(os.path.basename(part), f"100% Film.2010.part{number:02d}.mkv")
            self.assertLessEqual(os.path.getsize(part), limit)
        self.assertAlmostEqual(sum(map(get_video_duration, parts)), 16, delta=0.5)
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(map(os.path.basename, [self.video, *parts])))

    def test_small_file_is_untouched(self):
        self.assertEqual(split_video_file(self.video, self.size), [self.video])

    def test_impossible_limit_leaves_nothing_behind(self):
        with self.assertRaises(RuntimeError):
            split_video_file(self.video, 2000)
        self.assertEqual(os.listdir(self.dir), [os.path.basename(self.video)])


if __name__ == "__main__":
    unittest.main()
