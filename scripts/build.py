#!/usr/bin/env python3
"""Build the fnOS .fpk package for a given architecture.

  python scripts/build.py --arch x86
  python scripts/build.py --arch arm

Steps: fetch/verify bundled vendor tools -> stage fnos/ -> patch manifest
platform -> run official fnpack (--nosign, local debugging package) -> move
artifact to dist/ and verify its structure.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FNOS = ROOT / "fnos"
VENDOR = FNOS / "app" / "vendor"
BUILD_DIR = ROOT / "build"
DIST = ROOT / "dist"
APP_NAME = "douyin-audio"


def read_manifest(path: Path) -> dict:
    data = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip().strip('"')
    return data


def ensure_vendor(arch: str) -> None:
    marker = VENDOR / ".arch"
    have = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
    ready = (
        have == arch
        and (VENDOR / "bin" / "ffmpeg").is_file()
        and (VENDOR / "yt_dlp" / "__init__.py").is_file()
    )
    if ready:
        print(f"[vendor] {arch} tools already present")
        return
    print(f"[vendor] fetching tools for {arch} ...")
    subprocess.check_call([sys.executable, str(ROOT / "scripts" / "fetch_vendor.py"), "--arch", arch])


def find_fnpack() -> str:
    candidates = [
        os.environ.get("FNPACK_BIN", ""),
        str(ROOT / "tools" / "fnpack.exe"),
        str(ROOT / "tools" / "fnpack"),
        shutil.which("fnpack") or "",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise SystemExit("fnpack not found. Download it from https://developer.fnnas.com/docs/cli/fnpack and set FNPACK_BIN.")


def stage(arch: str) -> Path:
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    staging = BUILD_DIR / "staging"
    ignore = shutil.ignore_patterns(
        ".gitkeep", "__pycache__", "*.pyc", "*.pyo", ".DS_Store", ".arch", "*.part", ".dev"
    )
    shutil.copytree(FNOS, staging, ignore=ignore)
    (staging / "wizard").mkdir(parents=True, exist_ok=True)

    manifest_path = staging / "manifest"
    text = manifest_path.read_text(encoding="utf-8")
    text, count = re.subn(r"(?m)^platform\s*=\s*\S+", f"platform                   = {arch}", text)
    if count != 1:
        raise SystemExit("manifest must contain exactly one platform field")
    manifest_path.write_text(text, encoding="utf-8")

    for script in (staging / "cmd").iterdir():
        if script.is_file():
            script.chmod(0o755)
    ffmpeg = staging / "app" / "vendor" / "bin" / "ffmpeg"
    if ffmpeg.is_file():
        ffmpeg.chmod(0o755)
    return staging


def normalize_fpk_modes(fpk: Path) -> None:
    """Force POSIX modes inside the package.

    fnpack built on Windows stores scripts as 0666, which breaks direct
    execution on fnOS. Rewrite cmd/* and vendor/bin/ffmpeg as 0755 and keep
    the manifest checksum in sync with the rebuilt app.tgz.
    """
    with tarfile.open(fpk, "r:gz") as outer:
        members = []
        for member in outer.getmembers():
            data = outer.extractfile(member).read() if member.isfile() else None
            members.append((member, data))

    inner_bytes = next(data for member, data in members if member.name == "app.tgz")
    rebuilt = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(inner_bytes), mode="r:gz") as inner, \
            tarfile.open(fileobj=rebuilt, mode="w:gz", format=tarfile.GNU_FORMAT) as out:
        for member in inner.getmembers():
            data = inner.extractfile(member).read() if member.isfile() else None
            if member.isdir():
                member.mode = 0o755
            elif member.name == "vendor/bin/ffmpeg" or member.name.startswith("cmd/"):
                member.mode = 0o755
            else:
                member.mode = 0o644
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            out.addfile(member, io.BytesIO(data) if data is not None else None)
    new_app_tgz = rebuilt.getvalue()
    new_md5 = hashlib.md5(new_app_tgz).hexdigest()

    final = io.BytesIO()
    with tarfile.open(fileobj=final, mode="w:gz", format=tarfile.GNU_FORMAT) as out:
        for member, data in members:
            if member.name == "app.tgz":
                data = new_app_tgz
            elif member.name == "manifest":
                text = re.sub(r"(?m)^checksum\s*=.*$", f"checksum                   = {new_md5}",
                              data.decode("utf-8"))
                data = text.encode("utf-8")
            if member.isdir():
                member.mode = 0o755
            elif member.isfile():
                member.mode = 0o755 if (member.name.startswith("cmd/") or member.name.endswith(".sh")) else 0o644
            if data is not None:
                member.size = len(data)
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            out.addfile(member, io.BytesIO(data) if data is not None else None)
    fpk.write_bytes(final.getvalue())


def verify_fpk(fpk: Path, appname: str, version: str) -> None:
    with tarfile.open(fpk, "r:gz") as outer:
        names = outer.getnames()
        for required in ("manifest", "app.tgz", "cmd/main", "config/privilege", "config/resource",
                         "ICON.PNG", "ICON_256.PNG"):
            if required not in names:
                raise SystemExit(f"fpk verification failed: missing {required}")
        manifest = outer.extractfile("manifest").read().decode("utf-8")
        app_tgz_bytes = outer.extractfile("app.tgz").read()
    fields = {}
    for line in manifest.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key.strip()] = value.strip()
    if fields.get("appname") != appname or fields.get("version") != version:
        raise SystemExit("fpk verification failed: manifest appname/version mismatch")
    expected = hashlib.md5(app_tgz_bytes).hexdigest()
    if fields.get("checksum") != expected:
        raise SystemExit("fpk verification failed: checksum does not match app.tgz")
    print(f"[verify] manifest ok, checksum={expected}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arch", choices=["x86", "arm"], required=True)
    args = parser.parse_args()

    fnpack = find_fnpack()
    ensure_vendor(args.arch)
    staging = stage(args.arch)
    manifest = read_manifest(staging / "manifest")
    version = manifest["version"]

    out_dir = BUILD_DIR / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[build] fnpack build --nosign -d {staging}")
    subprocess.check_call([fnpack, "build", "--nosign", "-d", str(staging)], cwd=str(out_dir))
    produced = out_dir / f"{APP_NAME}.fpk"
    if not produced.is_file():
        raise SystemExit(f"fnpack finished but {produced} was not produced")

    normalize_fpk_modes(produced)
    verify_fpk(produced, APP_NAME, version)
    DIST.mkdir(parents=True, exist_ok=True)
    target = DIST / f"{APP_NAME}_{version}_{args.arch}.fpk"
    shutil.copy2(produced, target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    sums = DIST / "SHA256SUMS.txt"
    lines = {}
    if sums.is_file():
        for line in sums.read_text(encoding="utf-8").splitlines():
            if "  " in line:
                value, name = line.split("  ", 1)
                lines[name] = value
    lines[target.name] = digest
    sums.write_text("".join(f"{v}  {k}\n" for k, v in sorted(lines.items())), encoding="utf-8")

    size_mb = target.stat().st_size / 1048576
    print(f"[done] {target.relative_to(ROOT)} ({size_mb:.1f} MB) sha256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
