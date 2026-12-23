#!/usr/bin/env python3
"""Tests for renaming extracted files and custom output names."""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fnos" / "app"))


class RenameTests(unittest.TestCase):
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

    def _make_success_job(self, file_name="old name.mp3", custom_name=""):
        job = self.server.create_job("tester", "https://v.douyin.com/x/", "full", str(self.share), custom_name)
        path = self.share / file_name
        path.write_bytes(b"ID3" + b"0" * 2048)
        self.server.update_job(job["id"], status="success", file_name=file_name, file_dir=str(self.share), file_size=path.stat().st_size)
        return self.server.get_job(job["id"])

    def test_rename_success(self):
        job = self._make_success_job()
        updated = self.server.rename_job_file(job, "我的口播文案.mp3")
        self.assertEqual(updated["file_name"], "我的口播文案.mp3")
        self.assertTrue((self.share / "我的口播文案.mp3").is_file())
        self.assertFalse((self.share / "old name.mp3").exists())

    def test_rename_same_name_is_noop(self):
        job = self._make_success_job()
        updated = self.server.rename_job_file(job, "old name")
        self.assertEqual(updated["file_name"], "old name.mp3")
        self.assertTrue((self.share / "old name.mp3").is_file())

    def test_rename_conflict_rejected(self):
        job = self._make_success_job()
        (self.share / "taken.mp3").write_bytes(b"ID3other")
        with self.assertRaises(Exception) as ctx:
            self.server.rename_job_file(job, "taken")
        self.assertIn("同名文件已存在", str(ctx.exception))
        self.assertTrue((self.share / "old name.mp3").is_file())

    def test_rename_sanitizes_path_traversal(self):
        job = self._make_success_job()
        updated = self.server.rename_job_file(job, "../../escape")
        self.assertEqual(updated["file_name"], "escape.mp3")
        self.assertTrue((self.share / "escape.mp3").is_file())
        self.assertFalse((self.share.parent / "escape.mp3").exists())

    def test_rename_empty_and_not_finished(self):
        job = self._make_success_job()
        with self.assertRaises(Exception):
            self.server.rename_job_file(job, "   ")
        pending = self.server.create_job("tester", "https://v.douyin.com/x/", "full", str(self.share))
        with self.assertRaises(Exception):
            self.server.rename_job_file(pending, "new")

    def test_custom_name_used_by_create_job(self):
        job = self._make_success_job(custom_name="自定义标题")
        self.assertEqual(job["custom_name"], "自定义标题")


if __name__ == "__main__":
    unittest.main(verbosity=2)
