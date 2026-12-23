#!/usr/bin/env python3
"""Tests for output-location handling in server.py (authorized NAS directories)."""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fnos" / "app"))


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.data = base / "data"
        self.share = base / "share"
        self.nas = base / "vol1" / "music"
        self.outside = base / "outside"
        for d in (self.data, self.share, self.nas, self.outside):
            d.mkdir(parents=True)
        self._old_env = dict(os.environ)
        os.environ["DATA_DIR"] = str(self.data)
        os.environ["OUTPUT_DIR"] = str(self.share)
        os.environ["ACCESSIBLE_DIRS"] = str(self.nas) + os.pathsep + str(self.outside / "missing")
        if "server" in sys.modules:
            import server
            self.server = importlib.reload(server)
        else:
            import server
            self.server = server

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self.tmp.cleanup()

    def test_accessible_dirs_only_existing(self):
        roots = self.server.authorized_roots()
        self.assertEqual(len(roots), 1)
        self.assertEqual(Path(roots[0]), self.nas.resolve())

    def test_sanitize_subdir(self):
        self.assertEqual(self.server.sanitize_subdir("抖音音频/口播"), ["抖音音频", "口播"])
        self.assertEqual(self.server.sanitize_subdir(""), [])
        for bad in ("..", "../x", "a/../b", "a/b/c/d/e", "bad:name", "x" * 51):
            with self.assertRaises(Exception):
                self.server.sanitize_subdir(bad)

    def test_resolve_authorized_root_and_subdir(self):
        target = self.server.resolve_target_dir(str(self.nas), "抖音音频")
        self.assertEqual(Path(target), (self.nas / "抖音音频").resolve())
        self.assertTrue(Path(target).is_dir())

    def test_resolve_rejects_unauthorized_root(self):
        with self.assertRaises(Exception):
            self.server.resolve_target_dir(str(self.outside), "")
        with self.assertRaises(Exception):
            self.server.resolve_target_dir(str(self.share.parent), "x")

    def test_default_output_and_saved_selection(self):
        self.assertEqual(Path(self.server.current_output_dir()), self.share.resolve())
        self.server.save_settings({"output_root": str(self.nas.resolve()), "output_subdir": "抖音音频"})
        self.assertEqual(Path(self.server.current_output_dir()), (self.nas / "抖音音频").resolve())
        payload = self.server.storage_payload()
        self.assertEqual(payload["output_root"], str(self.nas.resolve()))
        self.assertEqual(payload["output_subdir"], "抖音音频")
        self.assertEqual(Path(payload["output_dir"]), (self.nas / "抖音音频").resolve())
        self.assertEqual(len(payload["accessible_dirs"]), 1)
        # Reset back to the default share dir
        self.server.save_settings({"output_root": "", "output_subdir": ""})
        self.assertEqual(Path(self.server.current_output_dir()), self.share.resolve())

    def test_revoked_authorization_marks_error(self):
        self.server.save_settings({"output_root": str(self.nas.resolve()), "output_subdir": "x"})
        os.environ["ACCESSIBLE_DIRS"] = ""
        import server as _server
        self.server = importlib.reload(_server)
        payload = self.server.storage_payload()
        self.assertTrue(payload["output_error"])
        self.assertEqual(Path(payload["output_dir"]), self.share.resolve())
        with self.assertRaises(Exception):
            self.server.current_output_dir()

    def test_validate_existing_dir_blocks_outside(self):
        with self.assertRaises(Exception):
            self.server.validate_existing_dir(str(self.outside))
        inside = self.server.resolve_target_dir(str(self.nas), "a/b")
        self.assertEqual(self.server.validate_existing_dir(inside), inside)

    def test_symlink_escape_rejected(self):
        link = self.nas / "escape"
        try:
            os.symlink(str(self.outside), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported in this environment")
        with self.assertRaises(Exception):
            self.server.resolve_target_dir(str(self.nas), "escape/sub")


if __name__ == "__main__":
    unittest.main(verbosity=2)
