#!/usr/bin/env python3
"""Tests for temp-file cleanup, log rotation and maintenance API helpers."""

import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fnos" / "app"))


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.data = base / "data"
        self.share = base / "share"
        for d in (self.data, self.share):
            d.mkdir(parents=True)
        self._old_env = dict(os.environ)
        os.environ["DATA_DIR"] = str(self.data)
        os.environ["OUTPUT_DIR"] = str(self.share)
        os.environ["ACCESSIBLE_DIRS"] = ""
        if "server" in sys.modules:
            import server
            self.server = importlib.reload(server)
        else:
            import server
            self.server = server
        self.server.init_storage()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self.tmp.cleanup()

    def test_cleanup_tmp_force_removes_files_and_dirs(self):
        tmp = self.server.TMP_DIR
        (tmp / "video_abc.mp4").write_bytes(b"0" * 4096)
        (tmp / "audio.mp3").write_bytes(b"0" * 1024)
        nested = tmp / "ytdlp_xyz"
        nested.mkdir()
        (nested / "a.mp3").write_bytes(b"0" * 2048)
        stats = self.server.tmp_stats()
        self.assertEqual(stats["count"], 3)
        self.assertEqual(stats["size"], 7168)
        result = self.server.cleanup_tmp(0)
        self.assertEqual(result["removed"], 3)
        self.assertEqual(result["freed"], 7168)
        self.assertEqual(self.server.tmp_stats(), {"size": 0, "count": 0, "path": str(tmp)})

    def test_cleanup_tmp_respects_age(self):
        tmp = self.server.TMP_DIR
        old = tmp / "old.mp4"
        fresh = tmp / "fresh.mp4"
        old.write_bytes(b"x" * 100)
        fresh.write_bytes(b"y" * 200)
        past = time.time() - 7200
        os.utime(old, (past, past))
        result = self.server.cleanup_tmp(3600)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_startup_purges_stale_temp_files(self):
        tmp = self.server.TMP_DIR
        stale = tmp / "stale_video.mp4"
        stale.write_bytes(b"z" * 300)
        past = time.time() - 48 * 3600
        os.utime(stale, (past, past))
        self.server.init_storage()
        self.assertFalse(stale.exists())

    def test_log_rotation(self):
        self.server.LOG_MAX_BYTES = 400
        for i in range(12):
            self.server.log("line %d %s" % (i, "x" * 80))
        log_file = self.server.LOG_FILE
        backup = log_file.with_name(log_file.name + ".1")
        self.assertTrue(backup.is_file())
        self.assertLessEqual(log_file.stat().st_size, 600)

    def test_has_active_jobs(self):
        self.assertFalse(self.server.has_active_jobs())
        self.server.create_job("u", "https://v.douyin.com/x/", "full", str(self.share))
        self.assertTrue(self.server.has_active_jobs())


if __name__ == "__main__":
    unittest.main(verbosity=2)
