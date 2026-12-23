#!/usr/bin/env python3
"""Douyin audio extraction core (stdlib only).

Pipeline:
  1. normalize user input (share text / short link / long link / aweme id)
  2. resolve aweme_id
  3. fetch the public share page and parse ``window._ROUTER_DATA``
  4. download the media (video for full track, music.play_url for original sound)
  5. ffmpeg -> mp3
  6. fall back to the vendored yt-dlp when the direct route fails
"""

from __future__ import annotations

import base64
import glob
import hashlib
import http.cookiejar
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)
MOBILE_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.douyin.com/",
}
CDN_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Referer": "https://www.douyin.com/",
    "Accept": "*/*",
}
DESKTOP_HEADERS = {
    "User-Agent": DESKTOP_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.douyin.com/",
}

URL_RE = re.compile(r"https?://[^\s\"'<>，。！？、；：）】》]+", re.IGNORECASE)
ID_RE = re.compile(r"^\d{15,25}$")
ID_PATTERNS = (
    re.compile(r"/video/(\d{15,25})"),
    re.compile(r"/note/(\d{15,25})"),
    re.compile(r"/share/video/(\d{15,25})"),
    re.compile(r"[?&]modal_id=(\d{15,25})"),
    re.compile(r"/(\d{15,25})(?:[/?#]|$)"),
)
ALLOWED_HOSTS = ("douyin.com", "iesdouyin.com")
CHUNK = 64 * 1024
SHARE_TEMPLATE = "https://www.iesdouyin.com/share/video/{aweme_id}/"


class UserError(Exception):
    """Error whose message is safe and useful to show to the end user."""


class DirectFailure(Exception):
    """Direct route failed in a way that may be recoverable by yt-dlp."""


class ItemUnavailable(UserError):
    """The aweme does not exist / is private."""


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------


def extract_first_url(text: str) -> str:
    match = URL_RE.search(text or "")
    if not match:
        return ""
    return match.group(0).strip().rstrip(").,;!?，。；！？）】\"")


def extract_aweme_id(value: str) -> str:
    if not value:
        return ""
    if ID_RE.match(value.strip()):
        return value.strip()
    for pattern in ID_PATTERNS:
        match = pattern.search(value)
        if match:
            return match.group(1)
    return ""


def normalize_input(text: str):
    """Return ("id", aweme_id) or ("url", url). Raise UserError on bad input."""
    raw = (text or "").strip()
    if not raw:
        raise UserError("请先粘贴抖音分享链接")
    if len(raw) > 4096:
        raise UserError("输入内容过长，请只粘贴分享链接或分享文案")
    if ID_RE.match(raw):
        return "id", raw
    url = extract_first_url(raw)
    if not url:
        raise UserError("没有找到链接，请粘贴抖音分享链接或整段分享文案")
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise UserError("仅支持抖音分享链接（v.douyin.com / www.douyin.com）")
    return "url", url


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _is_waf_challenge(html: str) -> bool:
    return "Please wait..." in html and "wci=" in html and "cs=" in html


def _b64url_decode(value: str) -> bytes:
    normalized = value.replace("-", "+").replace("_", "/")
    normalized += "=" * (-len(normalized) % 4)
    return base64.b64decode(normalized)


def _solve_waf_cookie(html: str, page_url: str, jar: http.cookiejar.CookieJar) -> bool:
    """Solve the sha256 proof-of-work challenge embedded in the challenge page."""
    match = re.search(r'wci="([^"]+)"\s*,\s*cs="([^"]+)"', html)
    if not match:
        return False
    cookie_name, blob = match.groups()
    try:
        challenge = json.loads(_b64url_decode(blob).decode("utf-8"))
        prefix = _b64url_decode(challenge["v"]["a"])
        digest = _b64url_decode(challenge["v"]["c"]).hex()
    except (KeyError, ValueError, TypeError):
        return False
    solved = None
    for candidate in range(1_000_001):
        if hashlib.sha256(prefix + str(candidate).encode("utf-8")).hexdigest() == digest:
            solved = candidate
            break
    if solved is None:
        return False
    challenge["d"] = base64.b64encode(str(solved).encode("utf-8")).decode("utf-8")
    cookie_value = base64.b64encode(
        json.dumps(challenge, separators=(",", ":")).encode("utf-8")
    ).decode("utf-8")
    host = urllib.parse.urlsplit(page_url).hostname or "www.iesdouyin.com"
    jar.set_cookie(
        http.cookiejar.Cookie(
            version=0,
            name=cookie_name,
            value=cookie_value,
            port=None,
            port_specified=False,
            domain=host,
            domain_specified=True,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    return True


def _open(opener, url: str, headers: dict, timeout: int = 25):
    request = urllib.request.Request(url, headers=headers)
    return opener.open(request, timeout=timeout)


def _default_opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)), jar


def resolve_short_url(url: str) -> str:
    """Follow redirects of a short link and return the final URL."""
    opener, _ = _default_opener()
    try:
        with _open(opener, url, DESKTOP_HEADERS, timeout=20) as resp:
            return resp.geturl()
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise DirectFailure(f"短链解析失败：{exc}") from exc


def resolve_aweme_id(url: str) -> str:
    aweme_id = extract_aweme_id(url)
    if aweme_id:
        return aweme_id
    final_url = resolve_short_url(url)
    aweme_id = extract_aweme_id(final_url)
    if aweme_id:
        return aweme_id
    raise DirectFailure("无法从链接中识别作品 ID")


# ---------------------------------------------------------------------------
# Share page parsing
# ---------------------------------------------------------------------------


def _extract_router_data(html: str):
    marker = "window._ROUTER_DATA = "
    start = html.find(marker)
    if start < 0:
        return None
    index = start + len(marker)
    length = len(html)
    while index < length and html[index].isspace():
        index += 1
    if index >= length or html[index] != "{":
        return None
    depth = 0
    in_string = False
    escaped = False
    for cursor in range(index, length):
        char = html[cursor]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[index : cursor + 1])
                except ValueError:
                    return None
    return None


def _pick_item(router_data: dict):
    loader = router_data.get("loaderData") if isinstance(router_data, dict) else None
    if not isinstance(loader, dict):
        return None, ""
    for node in loader.values():
        if not isinstance(node, dict):
            continue
        info = node.get("videoInfoRes")
        if not isinstance(info, dict):
            continue
        items = info.get("item_list") or []
        if items and isinstance(items[0], dict):
            return items[0], ""
        for entry in info.get("filter_list") or []:
            if isinstance(entry, dict) and entry.get("filter_reason"):
                return None, str(entry.get("filter_reason"))
    return None, ""


def fetch_share_item(aweme_id: str) -> dict:
    page_url = SHARE_TEMPLATE.format(aweme_id=aweme_id)
    opener, jar = _default_opener()
    try:
        with _open(opener, page_url, MOBILE_HEADERS, timeout=25) as resp:
            html = resp.read().decode("utf-8", "ignore")
        if _is_waf_challenge(html) and _solve_waf_cookie(html, page_url, jar):
            with _open(opener, page_url, MOBILE_HEADERS, timeout=25) as resp:
                html = resp.read().decode("utf-8", "ignore")
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise DirectFailure(f"分享页请求失败：{exc}") from exc

    router_data = _extract_router_data(html)
    if router_data is None:
        raise DirectFailure("分享页中未找到作品数据")
    item, reason = _pick_item(router_data)
    if item:
        return item
    if reason == "SYSTEM_ITEM_NOT_EXIST":
        raise ItemUnavailable("作品不存在、已删除或仅作者自己可见")
    raise DirectFailure("分享页未返回作品信息")


# ---------------------------------------------------------------------------
# Media selection / download / ffmpeg
# ---------------------------------------------------------------------------


def _url_list(value) -> list:
    if isinstance(value, dict):
        urls = value.get("url_list") or []
        return [u for u in urls if isinstance(u, str) and u.startswith("http")]
    if isinstance(value, str) and value.startswith("http"):
        return [value]
    if isinstance(value, list):
        return [u for u in value if isinstance(u, str) and u.startswith("http")]
    return []


def parse_item(item: dict) -> dict:
    video = item.get("video") or {}
    music = item.get("music") or {}

    video_urls = []
    for raw in _url_list(video.get("play_addr")) + _url_list(video.get("download_addr")):
        clean = raw.replace("playwm", "play")
        if clean not in video_urls:
            video_urls.append(clean)

    music_urls = []
    for raw in _url_list(music.get("play_url")) + _url_list(music.get("play_url_lowbr")):
        if raw not in music_urls:
            music_urls.append(raw)

    author = item.get("author") or {}
    return {
        "aweme_id": str(item.get("aweme_id") or ""),
        "desc": str(item.get("desc") or ""),
        "author": str(author.get("nickname") or ""),
        "video_urls": video_urls,
        "music_urls": music_urls,
        "music_title": str(music.get("title") or ""),
        "duration_ms": video.get("duration") or 0,
    }


def download_file(urls, dest: Path, headers: dict, progress=None, min_bytes: int = 2048) -> dict:
    """Download the first working URL to *dest* atomically. Returns meta."""
    last_error = "无可用地址"
    dest.parent.mkdir(parents=True, exist_ok=True)
    for url in urls:
        part = dest.with_name(dest.name + ".part")
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=60) as resp:
                content_type = resp.headers.get("Content-Type", "") or ""
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                with open(part, "wb") as fh:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
            if done < min_bytes:
                part.unlink(missing_ok=True)
                last_error = "下载内容过小"
                continue
            part.replace(dest)
            return {"size": done, "content_type": content_type, "url": url}
        except (urllib.error.URLError, socket.timeout, OSError, ValueError) as exc:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            last_error = str(exc)
            continue
    raise DirectFailure(f"媒体下载失败：{last_error}")


def find_ffmpeg(vendor_dir: Path) -> str:
    env = os.environ.get("FFMPEG_BIN", "").strip()
    if env and Path(env).is_file():
        return env
    for name in ("ffmpeg", "ffmpeg.exe"):
        candidate = vendor_dir / "bin" / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ffmpeg") or ""


def find_ytdlp(vendor_dir: Path) -> str:
    """Return the vendor directory if it contains the yt_dlp package."""
    return str(vendor_dir) if (vendor_dir / "yt_dlp" / "__init__.py").is_file() else ""


def _run_ffmpeg(ffmpeg: str, args: list, timeout: int = 900) -> None:
    try:
        proc = subprocess.run(
            [ffmpeg] + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise UserError("服务器缺少 ffmpeg 组件，请重新安装应用") from exc
    except subprocess.TimeoutExpired as exc:
        raise UserError("音频转码超时，请稍后重试") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode("utf-8", "ignore").strip().splitlines()[-3:]
        raise UserError("音频转码失败：" + (" / ".join(tail) if tail else f"ffmpeg 退出码 {proc.returncode}"))


def _sniff_audio(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return "unknown"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    if head[4:8] == b"ftyp":
        return "m4a"
    return "unknown"


def sanitize_title(text: str, fallback: str = "douyin_audio") -> str:
    value = re.sub(r"\s+", " ", text or "")
    value = re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]+", "_", value)
    value = re.sub(r"_+", "_", value)
    value = re.sub(r"_\s+", "_", value).strip(" ._")
    if not value:
        value = fallback
    return value[:50].strip(" ._") or fallback


def sanitize_filename(name: str) -> str:
    """Clean a user supplied MP3 base name (without extension). Empty if invalid."""
    value = (name or "").strip()
    if value.lower().endswith(".mp3"):
        value = value[:-4]
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]+", "_", value)
    value = re.sub(r"_+", "_", value)
    value = re.sub(r"_\s+", "_", value).strip(" ._")
    return value[:80].strip(" ._")


def output_filename(title: str, aweme_id: str, filename_hint: str = "") -> str:
    """Base output name (no extension): custom name wins, else title_aweme_id."""
    hint = sanitize_filename(filename_hint)
    if hint:
        return hint
    if aweme_id:
        return f"{sanitize_title(title, 'douyin_' + str(aweme_id))}_{aweme_id}"
    return sanitize_title(title)


def unique_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem, suffix = os.path.splitext(filename)
    for index in range(2, 1000):
        candidate = directory / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}_{int(time.time())}{suffix}"


# ---------------------------------------------------------------------------
# yt-dlp fallback
# ---------------------------------------------------------------------------


def _extract_with_ytdlp(
    url: str,
    output_dir: Path,
    tmp_root: Path,
    ffmpeg: str,
    ytdlp_dir: str,
    cookie_file: Path,
    progress_cb,
    log,
    filename_hint: str = "",
) -> dict:
    work = tmp_root / f"ytdlp_{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-warnings",
        "--newline",
        "--socket-timeout",
        "30",
        "--retries",
        "3",
        "-f",
        "bestaudio/best",
        "-x",
        "--audio-format",
        "mp3",
        "--audio-quality",
        "2",
        "-P",
        str(work),
        "-o",
        "%(title).60s [%(id)s].%(ext)s",
    ]
    if ffmpeg:
        cmd += ["--ffmpeg-location", str(Path(ffmpeg).parent)]
    if cookie_file.is_file() and cookie_file.stat().st_size > 0:
        cmd += ["--cookies", str(cookie_file)]
    cmd.append(url)

    env = os.environ.copy()
    env["PYTHONPATH"] = ytdlp_dir + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    progress_cb(20, "使用备用引擎解析…")
    tail = []
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except OSError as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise UserError(f"备用引擎启动失败：{exc}") from exc

    deadline = time.time() + 900
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                tail.append(line)
                tail = tail[-8:]
                log("yt-dlp: " + line)
            match = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
            if match:
                progress_cb(20 + int(float(match.group(1)) * 0.6), f"下载中 {match.group(1)}%…")
            elif "[ExtractAudio]" in line or "Destination:" in line:
                progress_cb(85, "转换 MP3…")
            if time.time() > deadline:
                proc.kill()
                raise UserError("备用引擎处理超时，请稍后重试")
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()

    if proc.returncode != 0:
        shutil.rmtree(work, ignore_errors=True)
        joined = "\n".join(tail)
        if re.search(r"cookie|login|sign in|403|Fresh cookies", joined, re.IGNORECASE):
            raise UserError("解析失败：抖音要求登录校验，请在「设置」中配置 Cookie 后重试")
        raise UserError("解析失败：未获取到该作品，请确认链接有效后重试")

    files = sorted(glob.glob(str(work / "*.mp3")), key=os.path.getsize, reverse=True)
    if not files:
        shutil.rmtree(work, ignore_errors=True)
        raise UserError("解析失败：备用引擎未产出音频文件")
    source = Path(files[0])
    stem = re.sub(r"\s*\[[^\[\]]+\]$", "", source.stem).strip() or source.stem
    title = sanitize_title(stem)
    base = output_filename(title, "", filename_hint)
    target = unique_path(output_dir, base + ".mp3")
    shutil.move(str(source), str(target))
    shutil.rmtree(work, ignore_errors=True)
    return {
        "title": title,
        "author": "",
        "file_name": target.name,
        "file_size": target.stat().st_size,
        "engine": "yt-dlp",
        "note": "",
    }


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def extract_audio(
    url_text: str,
    mode: str,
    output_dir,
    tmp_dir,
    ffmpeg: str,
    ytdlp_dir: str,
    cookie_file,
    filename_hint: str = "",
    progress_cb=None,
    log=None,
) -> dict:
    """Extract a Douyin video's audio as MP3 into *output_dir*.

    mode: "full" (default, full soundtrack from the video) or "original"
    (platform original sound / BGM when the share page provides it).
    filename_hint: optional custom base name applied when saving the MP3.
    """
    progress = progress_cb or (lambda percent, message: None)
    logger = log or (lambda message: None)
    output_dir = Path(output_dir)
    tmp_dir = Path(tmp_dir)
    cookie_file = Path(cookie_file)
    output_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    if mode not in ("full", "original"):
        mode = "full"

    kind, value = normalize_input(url_text)
    original_url = value if kind == "url" else f"https://www.douyin.com/video/{value}"
    work_files = []
    out_tmp = None

    try:
        progress(4, "解析分享链接…")
        aweme_id = value if kind == "id" else resolve_aweme_id(value)
        progress(10, "读取作品信息…")
        try:
            item = fetch_share_item(aweme_id)
            info = parse_item(item)
        except ItemUnavailable:
            raise
        except DirectFailure as exc:
            logger(f"direct route failed for {aweme_id}: {exc}")
            raise

        if not info["aweme_id"]:
            info["aweme_id"] = aweme_id
        title = sanitize_title(info["desc"], f"douyin_{aweme_id}")
        author = info["author"]
        note = ""

        if not ffmpeg:
            raise UserError("服务器缺少 ffmpeg 组件，请重新安装应用")

        out_tmp = tmp_dir / f"{aweme_id}_{uuid.uuid4().hex[:6]}.mp3"

        if mode == "original":
            if info["music_urls"]:
                progress(15, "下载平台原声…")
                music_tmp = tmp_dir / f"{aweme_id}.music"
                work_files.append(music_tmp)

                def music_progress(done, total):
                    percent = 15 + int(done * 55 / total) if total else 25
                    progress(min(percent, 70), "下载平台原声…")

                download_file(info["music_urls"], music_tmp, CDN_HEADERS, music_progress)
                if _sniff_audio(music_tmp) == "mp3":
                    out_tmp = music_tmp
                    work_files.remove(music_tmp)
                    progress(90, "保存到 NAS…")
                else:
                    progress(78, "转换为 MP3…")
                    _run_ffmpeg(
                        ffmpeg,
                        ["-y", "-hide_banner", "-loglevel", "error", "-i", str(music_tmp),
                         "-vn", "-acodec", "libmp3lame", "-q:a", "2", str(out_tmp)],
                    )
                engine = "direct-original"
            else:
                note = "该作品未提供独立原声，已改为提取完整音轨"
                mode = "full"

        if mode == "full":
            if not info["video_urls"]:
                raise DirectFailure("未找到可下载的视频地址")
            progress(15, "下载视频数据…")
            video_tmp = tmp_dir / f"{aweme_id}_{uuid.uuid4().hex[:6]}.mp4"
            work_files.append(video_tmp)

            def video_progress(done, total):
                if total:
                    percent = 15 + int(done * 60 / total)
                    progress(min(percent, 75), f"下载视频数据 {int(done * 100 / total)}%…")
                else:
                    progress(30, f"下载视频数据 {done // 1024} KB…")

            download_file(info["video_urls"], video_tmp, CDN_HEADERS, video_progress)
            progress(80, "提取音频并转码 MP3…")
            _run_ffmpeg(
                ffmpeg,
                ["-y", "-hide_banner", "-loglevel", "error", "-i", str(video_tmp),
                 "-vn", "-acodec", "libmp3lame", "-q:a", "2", str(out_tmp)],
            )
            engine = "direct-full"

        if not out_tmp.is_file() or out_tmp.stat().st_size < 1024:
            raise UserError("音频生成失败：输出文件为空")

        progress(95, "保存到 NAS…")
        base = output_filename(title, aweme_id, filename_hint)
        target = unique_path(output_dir, base + ".mp3")
        shutil.move(str(out_tmp), str(target))
        size = target.stat().st_size
        progress(100, "完成")
        return {
            "title": title,
            "author": author,
            "file_name": target.name,
            "file_size": size,
            "engine": engine,
            "note": note,
            "aweme_id": aweme_id,
        }
    except DirectFailure as exc:
        logger(f"falling back to yt-dlp: {exc}")
        if not ytdlp_dir:
            raise UserError(f"解析失败：{exc}") from exc
        try:
            return _extract_with_ytdlp(
                original_url, output_dir, tmp_dir, ffmpeg, ytdlp_dir, cookie_file,
                progress, logger, filename_hint=filename_hint,
            )
        except UserError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger(f"yt-dlp fallback crashed: {exc!r}")
            raise UserError("解析失败：内置解析与备用引擎均未成功") from exc
    finally:
        for path in work_files:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        if out_tmp is not None:
            # After a successful move this path no longer exists; on failure it is removed here.
            try:
                Path(out_tmp).unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Cookie file management (Netscape format for yt-dlp)
# ---------------------------------------------------------------------------


def cookie_summary(cookie_file) -> dict:
    path = Path(cookie_file)
    if not path.is_file() or path.stat().st_size == 0:
        return {"configured": False, "count": 0}
    names = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            parts = line.split("\t")
            if len(parts) >= 7:
                names.append(parts[5])
    except OSError:
        return {"configured": False, "count": 0}
    return {"configured": bool(names), "count": len(names), "names": names[:12]}


def save_cookie_text(cookie_file, text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise UserError("Cookie 内容为空")
    if len(raw) > 200_000:
        raise UserError("Cookie 内容过长")
    path = Path(cookie_file)
    path.parent.mkdir(parents=True, exist_ok=True)

    if "Netscape" in raw.splitlines()[0] or "\t" in raw:
        lines = [line for line in raw.splitlines() if line.strip()]
        if not any(len(line.lstrip("#HttpOnly_").split("\t")) >= 7 for line in lines):
            raise UserError("Cookie 文件格式不正确，应为 Netscape cookies.txt")
        content = "\n".join(lines) + "\n"
    else:
        if raw.lower().startswith("cookie:"):
            raw = raw.split(":", 1)[1].strip()
        pairs = []
        for part in raw.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            if not name or any(ch in name for ch in "\t\r\n "):
                continue
            pairs.append((name, value.strip()))
        if not pairs:
            raise UserError("未识别到有效的 Cookie 键值对")
        lines = ["# Netscape HTTP Cookie File", "# Generated by douyin-audio"]
        for name, value in pairs:
            lines.append(f".douyin.com\tTRUE\t/\tFALSE\t0\t{name}\t{value}")
        content = "\n".join(lines) + "\n"

    path.write_text(content, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return cookie_summary(path)
