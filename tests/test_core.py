#!/usr/bin/env python3
"""Unit tests for the extraction core and server helpers (stdlib unittest)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fnos" / "app"))

import douyin  # noqa: E402


class InputTests(unittest.TestCase):
    def test_extract_first_url_from_share_text(self):
        text = "7.43 复制打开抖音，看看【某某的作品】标题 https://v.douyin.com/iRNBho6u/ 复制此链接"
        self.assertEqual(douyin.extract_first_url(text), "https://v.douyin.com/iRNBho6u/")

    def test_extract_first_url_strips_trailing_punctuation(self):
        self.assertEqual(
            douyin.extract_first_url("看这个 https://www.douyin.com/video/7604129988555574538。"),
            "https://www.douyin.com/video/7604129988555574538",
        )

    def test_normalize_accepts_short_link_long_link_and_id(self):
        self.assertEqual(douyin.normalize_input("https://v.douyin.com/abc123/"), ("url", "https://v.douyin.com/abc123/"))
        self.assertEqual(
            douyin.normalize_input("https://www.douyin.com/video/7604129988555574538"),
            ("url", "https://www.douyin.com/video/7604129988555574538"),
        )
        self.assertEqual(douyin.normalize_input("7604129988555574538"), ("id", "7604129988555574538"))

    def test_normalize_rejects_other_hosts_and_garbage(self):
        for bad in ("", "hello world", "https://example.com/video/7604129988555574538",
                    "https://douyin.com.evil.example/video/7604129988555574538"):
            with self.assertRaises(douyin.UserError):
                douyin.normalize_input(bad)

    def test_extract_aweme_id_patterns(self):
        cases = {
            "https://www.douyin.com/video/7604129988555574538": "7604129988555574538",
            "https://www.douyin.com/note/7604129988555574538": "7604129988555574538",
            "https://www.douyin.com/discover?modal_id=7604129988555574538": "7604129988555574538",
            "https://www.iesdouyin.com/share/video/7604129988555574538/": "7604129988555574538",
            "https://www.douyin.com/user/MS4wLjABAAAA?modal_id=7604129988555574538": "7604129988555574538",
            "7604129988555574538": "7604129988555574538",
        }
        for url, expected in cases.items():
            self.assertEqual(douyin.extract_aweme_id(url), expected, url)


class ParseTests(unittest.TestCase):
    def test_router_data_with_nested_braces_and_strings(self):
        payload = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [{"aweme_id": "1", "desc": "a } b"}]}}}}
        html = "<html><script>window._ROUTER_DATA = " + json.dumps(payload) + ";(function(){})()</script></html>"
        parsed = douyin._extract_router_data(html)
        self.assertEqual(parsed, payload)
        item, reason = douyin._pick_item(parsed)
        self.assertEqual(item["aweme_id"], "1")
        self.assertEqual(reason, "")

    def test_pick_item_reports_filter_reason(self):
        payload = {"loaderData": {"video_(id)/page": {"videoInfoRes": {
            "item_list": [], "filter_list": [{"filter_reason": "SYSTEM_ITEM_NOT_EXIST"}]}}}}
        item, reason = douyin._pick_item(payload)
        self.assertIsNone(item)
        self.assertEqual(reason, "SYSTEM_ITEM_NOT_EXIST")

    def test_parse_item_rewrites_playwm_and_collects_music(self):
        item = {
            "aweme_id": "123",
            "desc": "标题",
            "author": {"nickname": "作者"},
            "video": {
                "duration": 9000,
                "play_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=x"]},
                "download_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=y"]},
            },
            "music": {"title": "原声", "play_url": {"url_list": ["https://cdn.example/music.mp3"]}},
        }
        info = douyin.parse_item(item)
        self.assertEqual(info["aweme_id"], "123")
        self.assertEqual(info["author"], "作者")
        self.assertTrue(all("playwm" not in u for u in info["video_urls"]))
        self.assertEqual(len(info["video_urls"]), 2)
        self.assertEqual(info["music_urls"], ["https://cdn.example/music.mp3"])

    def test_parse_item_handles_missing_music(self):
        info = douyin.parse_item({"aweme_id": "1", "video": {"play_addr": {"url_list": ["https://x/playwm/?a=1"]}}, "music": {"play_url": None}})
        self.assertEqual(info["music_urls"], [])
        self.assertEqual(info["video_urls"], ["https://x/play/?a=1"])


class FileTests(unittest.TestCase):
    def test_sanitize_title(self):
        self.assertEqual(douyin.sanitize_title('a/b:c*?"<>|\n d'), "a_b_c_d")
        self.assertEqual(douyin.sanitize_title("   "), "douyin_audio")
        self.assertLessEqual(len(douyin.sanitize_title("字" * 200)), 50)

    def test_sanitize_filename_and_output_filename(self):
        self.assertEqual(douyin.sanitize_filename("  我的音频.mp3  "), "我的音频")
        self.assertEqual(douyin.sanitize_filename("a/b:c*?\"<>|d"), "a_b_c_d")
        self.assertEqual(douyin.sanitize_filename("../evil"), "evil")
        self.assertEqual(douyin.sanitize_filename("   "), "")
        self.assertLessEqual(len(douyin.sanitize_filename("字" * 200)), 80)
        self.assertEqual(douyin.output_filename("标题", "123", "自定义名"), "自定义名")
        self.assertEqual(douyin.output_filename("标题", "123", "  "), "标题_123")
        self.assertEqual(douyin.output_filename("标题", "", "x.mp3"), "x")

    def test_unique_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = douyin.unique_path(directory, "a.mp3")
            self.assertEqual(first.name, "a.mp3")
            first.write_bytes(b"x")
            self.assertEqual(douyin.unique_path(directory, "a.mp3").name, "a_2.mp3")

    def test_sniff_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "x"
            p.write_bytes(b"ID3\x04\x00\x00")
            self.assertEqual(douyin._sniff_audio(p), "mp3")
            p.write_bytes(b"\x00\x00\x00\x20ftypisom")
            self.assertEqual(douyin._sniff_audio(p), "m4a")
            p.write_bytes(b"\xff\xfb\x90\x00")
            self.assertEqual(douyin._sniff_audio(p), "mp3")

    def test_cookie_raw_header_to_netscape(self):
        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "cookies.txt"
            summary = douyin.save_cookie_text(cookie_file, "Cookie: ttwid=abc; msToken=xyz=; odin_tt=1")
            self.assertTrue(summary["configured"])
            self.assertEqual(summary["count"], 3)
            text = cookie_file.read_text(encoding="utf-8")
            self.assertIn("# Netscape HTTP Cookie File", text)
            self.assertIn(".douyin.com\tTRUE\t/\tFALSE\t0\tttwid\tabc", text)
            self.assertIn("msToken\txyz=", text)
            # Netscape input is preserved
            summary2 = douyin.save_cookie_text(cookie_file, text)
            self.assertEqual(summary2["count"], 3)

    def test_cookie_rejects_garbage(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(douyin.UserError):
                douyin.save_cookie_text(Path(tmp) / "c", "no equals signs here")


if __name__ == "__main__":
    unittest.main(verbosity=2)
