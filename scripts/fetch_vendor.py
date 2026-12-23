#!/usr/bin/env python3
"""Download and unpack bundled tools into fnos/app/vendor.

  python scripts/fetch_vendor.py --arch x86    # fnOS x86_64 package
  python scripts/fetch_vendor.py --arch arm    # fnOS aarch64 package
  python scripts/fetch_vendor.py --dev         # local Windows/macOS test tools in .dev/

Bundled:
  * yt-dlp (pure Python, Unlicense)  -> fnos/app/vendor/yt_dlp/
  * ffmpeg static binary (imageio-ffmpeg wheel, BSD-2-Clause wrapper) -> fnos/app/vendor/bin/ffmpeg
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import stat
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "fnos" / "app" / "vendor"
CACHE = ROOT / ".cache" / "wheels"
FFMPEG_WHEEL_VERSION = "0.6.0"

ARCH_PLATFORMS = {
    "x86": ["manylinux2014_x86_64", "manylinux_2_17_x86_64"],
    "arm": ["manylinux2014_aarch64", "manylinux_2_17_aarch64"],
    "dev": ["win_amd64", "macosx_10_13_x86_64", "macosx_11_0_arm64", "macosx_12_0_arm64"],
}


def fetch(url: str, dest: Path) -> Path:
    if dest.is_file() and dest.stat().st_size > 1024:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as resp, open(tmp, "wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
    tmp.replace(dest)
    return dest


def pypi_file(package: str, version: str | None, matcher) -> tuple[str, str]:
    api = f"https://pypi.org/pypi/{package}/{version}/json" if version else f"https://pypi.org/pypi/{package}/json"
    with urllib.request.urlopen(api, timeout=30) as resp:
        data = json.load(resp)
    for item in data["urls"]:
        name = item["filename"]
        if item.get("yaml_checked", False):
            continue
        if matcher(name):
            return name, item["url"]
    raise SystemExit(f"no matching file for {package} ({version or 'latest'})")


def install_ytdlp(platforms: list[str], target_vendor: Path) -> None:
    name, url = pypi_file("yt-dlp", None, lambda n: n.endswith(".whl"))
    wheel = fetch(url, CACHE / name)
    dest = target_vendor / "yt_dlp"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(wheel) as zf:
        for member in zf.namelist():
            if not member.startswith("yt_dlp/"):
                continue
            zf.extract(member, target_vendor)
    version = "unknown"
    version_file = dest / "version.py"
    if version_file.is_file():
        for line in version_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("__version__"):
                version = line.split("=", 1)[1].strip().strip("'\"")
                break
    print(f"yt-dlp {version} -> {dest.relative_to(ROOT)}")


def install_ffmpeg(platforms: list[str], target_vendor: Path, binary_name: str) -> None:
    api = f"https://pypi.org/pypi/imageio-ffmpeg/{FFMPEG_WHEEL_VERSION}/json"
    with urllib.request.urlopen(api, timeout=30) as resp:
        data = json.load(resp)
    name = url = None
    # Platform order is priority order (important for --dev).
    for platform in platforms:
        for item in data["urls"]:
            if item["filename"].endswith(".whl") and platform in item["filename"]:
                name, url = item["filename"], item["url"]
                break
        if url:
            break
    if not url:
        raise SystemExit(f"no imageio-ffmpeg wheel for {platforms}")
    wheel = fetch(url, CACHE / name)
    bin_dir = target_vendor / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / binary_name
    with zipfile.ZipFile(wheel) as zf:
        candidates = [
            i for i in zf.infolist()
            if "/binaries/" in i.filename and os.path.basename(i.filename).startswith("ffmpeg")
        ]
        if not candidates:
            raise SystemExit(f"no ffmpeg binary inside {name}")
        biggest = max(candidates, key=lambda i: i.file_size)
        data = zf.read(biggest)
    target.write_bytes(data)
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"ffmpeg ({name}, {len(data) // 1048576} MB) -> {target.relative_to(ROOT)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--arch", choices=["x86", "arm"])
    group.add_argument("--dev", action="store_true")
    args = parser.parse_args()

    if args.dev:
        target = ROOT / ".dev" / "vendor"
        binary_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        install_ytdlp(ARCH_PLATFORMS["dev"], target)
        install_ffmpeg(ARCH_PLATFORMS["dev"], target, binary_name)
        (target / ".arch").write_text("dev", encoding="utf-8")
        print(f"dev tools ready in {target}")
    else:
        install_ytdlp(ARCH_PLATFORMS[args.arch], VENDOR)
        install_ffmpeg(ARCH_PLATFORMS[args.arch], VENDOR, "ffmpeg")
        (VENDOR / ".arch").write_text(args.arch, encoding="utf-8")
        print(f"vendor ready for {args.arch} in {VENDOR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
