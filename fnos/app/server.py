#!/usr/bin/env python3
"""HTTP service for the fnOS app "douyin-audio" (stdlib only).

In production the server listens on a Unix socket inside ${TRIM_APPDEST}
and is reached through the fnOS unified gateway at /app/douyin-audio.
For local development (no SOCKET_PATH) it listens on 127.0.0.1:$PORT.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

import douyin  # noqa: E402

APP_NAME = "douyin-audio"
APP_VERSION = "1.3.0"

WWW_DIR = APP_DIR / "www"
VENDOR_DIR = APP_DIR / "vendor"
DATA_DIR = Path(os.environ.get("DATA_DIR") or (APP_DIR.parent / "dev-data")).resolve()
# Default output: the app's shared directory (data-share "douyin-audio").
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR") or (DATA_DIR / "output")).resolve()
TMP_DIR = DATA_DIR / "tmp"
LOG_FILE = DATA_DIR / "app.log"
DB_PATH = DATA_DIR / "jobs.db"
COOKIE_FILE = DATA_DIR / "cookies.txt"
SETTINGS_FILE = DATA_DIR / "settings.json"
# Directories granted by the user in fnOS "授权目录" (TRIM_DATA_ACCESSIBLE_PATHS).
# fnOS separates entries with ":"; on Windows (local development only) ";" is used
# because drive letters contain a colon.
_DIR_SEP = ";" if os.name == "nt" else ":"
ACCESSIBLE_DIRS = [p.strip() for p in (os.environ.get("ACCESSIBLE_DIRS") or "").split(_DIR_SEP) if p.strip()]
GATEWAY_PREFIX = (os.environ.get("GATEWAY_PREFIX") or f"/app/{APP_NAME}").rstrip("/")
SOCKET_PATH = os.environ.get("SOCKET_PATH", "").strip()
PORT = int(os.environ.get("PORT") or "18760")
FFMPEG = douyin.find_ffmpeg(VENDOR_DIR)
YTDLP_DIR = os.environ.get("YTDLP_DIR") or douyin.find_ytdlp(VENDOR_DIR)

DB_LOCK = threading.RLock()
LOG_LOCK = threading.Lock()
JOB_QUEUE: "queue.Queue[str]" = queue.Queue()
MAX_BODY = 256 * 1024
MAX_ACTIVE_JOBS = 3
LOG_MAX_BYTES = 5 * 1024 * 1024
TMP_MAX_AGE_SECONDS = 24 * 3600

ENGINES = {"ffmpeg": "", "ytdlp": "", "ffmpeg_path": FFMPEG}


def log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{APP_NAME}] {message}\n"
    with LOG_LOCK:
        try:
            # Keep the log bounded: rotate to app.log.1 once it exceeds LOG_MAX_BYTES.
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
                backup = LOG_FILE.with_name(LOG_FILE.name + ".1")
                backup.unlink(missing_ok=True)
                LOG_FILE.replace(backup)
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


def tmp_stats() -> dict:
    """Size and file count of the temporary working directory."""
    total = 0
    count = 0
    try:
        for root, _dirs, files in os.walk(TMP_DIR):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                    count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return {"size": total, "count": count, "path": str(TMP_DIR)}


def cleanup_tmp(max_age_seconds: int = 0) -> dict:
    """Delete temporary files older than *max_age_seconds* (0 = delete everything)."""
    removed = 0
    freed = 0
    now = time.time()
    try:
        entries = list(TMP_DIR.iterdir())
    except OSError:
        return {"removed": 0, "freed": 0}
    for entry in entries:
        try:
            if entry.is_dir():
                newest = 0.0
                for root, _dirs, files in os.walk(entry):
                    for name in files:
                        try:
                            newest = max(newest, os.path.getmtime(os.path.join(root, name)))
                        except OSError:
                            pass
                    try:
                        newest = max(newest, os.path.getmtime(root))
                    except OSError:
                        pass
                size = sum(
                    os.path.getsize(os.path.join(root, name))
                    for root, _dirs, files in os.walk(entry)
                    for name in files
                )
                if max_age_seconds <= 0 or now - newest >= max_age_seconds:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
                    freed += size
            else:
                if max_age_seconds <= 0 or now - entry.stat().st_mtime >= max_age_seconds:
                    size = entry.stat().st_size
                    entry.unlink(missing_ok=True)
                    removed += 1
                    freed += size
        except OSError:
            continue
    return {"removed": removed, "freed": freed}


def has_active_jobs() -> bool:
    with DB_LOCK, db_session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status IN ('pending','running')"
        ).fetchone()
    return bool(row["c"])


def _detect_engines() -> None:
    if FFMPEG:
        try:
            out = subprocess.run(
                [FFMPEG, "-version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=8
            ).stdout.decode("utf-8", "ignore")
            first = out.splitlines()[0] if out else ""
            match = re.search(r"ffmpeg version (\S+)", first)
            ENGINES["ffmpeg"] = match.group(1) if match else "available"
        except Exception:  # noqa: BLE001
            # The bundled binary cannot run on this host (e.g. wrong architecture).
            ENGINES["ffmpeg"] = ""
    if YTDLP_DIR:
        try:
            text = (Path(YTDLP_DIR) / "yt_dlp" / "version.py").read_text(encoding="utf-8", errors="ignore")
            match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", text)
            ENGINES["ytdlp"] = match.group(1) if match else "available"
        except OSError:
            ENGINES["ytdlp"] = "available"


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


@contextlib.contextmanager
def db_session():
    """Commit on success, rollback on error, and always close the connection."""
    conn = db_connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_storage() -> None:
    for directory in (DATA_DIR, OUTPUT_DIR, TMP_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    purged = cleanup_tmp(TMP_MAX_AGE_SECONDS)
    if purged["removed"]:
        log(f"startup cleanup removed {purged['removed']} stale temp item(s), freed {purged['freed']} bytes")
    with DB_LOCK, db_session() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                url TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'full',
                status TEXT NOT NULL DEFAULT 'pending',
                progress INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                file_name TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                engine TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                target_dir TEXT NOT NULL DEFAULT '',
                file_dir TEXT NOT NULL DEFAULT '',
                custom_name TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                finished_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
        if "target_dir" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN target_dir TEXT NOT NULL DEFAULT ''")
        if "file_dir" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN file_dir TEXT NOT NULL DEFAULT ''")
        if "custom_name" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN custom_name TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner, created_at DESC)")
        # Jobs interrupted by a previous shutdown cannot be resumed safely.
        conn.execute(
            "UPDATE jobs SET status='failed', message=?, finished_at=? WHERE status='running'",
            ("服务重启导致任务中断，请重新提交", int(time.time())),
        )
        pending = [row["id"] for row in conn.execute("SELECT id FROM jobs WHERE status='pending'")]
    for job_id in pending:
        JOB_QUEUE.put(job_id)


def row_to_job(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "owner": row["owner"],
        "url": row["url"],
        "mode": row["mode"],
        "status": row["status"],
        "progress": row["progress"],
        "message": row["message"],
        "title": row["title"],
        "author": row["author"],
        "file_name": row["file_name"],
        "file_size": row["file_size"],
        "engine": row["engine"],
        "note": row["note"],
        "target_dir": row["target_dir"],
        "file_dir": row["file_dir"],
        "custom_name": row["custom_name"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    }


# ---------------------------------------------------------------------------
# Output location (app share directory + user-authorized NAS directories)
# ---------------------------------------------------------------------------


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)


def _real_dir(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return ""


def authorized_roots() -> list:
    """NAS directories the user granted to this app (existing, writable)."""
    roots = []
    default_real = _real_dir(str(OUTPUT_DIR))
    for raw in ACCESSIBLE_DIRS:
        real = _real_dir(raw)
        if not real or real == default_real or not os.path.isdir(real):
            continue
        if real not in roots:
            roots.append(real)
    return roots


def allowed_roots() -> list:
    return [_real_dir(str(OUTPUT_DIR))] + authorized_roots()


def is_inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(root)]) == os.path.abspath(root)
    except ValueError:
        return False


def sanitize_subdir(value: str) -> list:
    """Split a user supplied relative folder into safe path segments."""
    raw = (value or "").strip().replace("\\", "/")
    if not raw:
        return []
    segments = []
    for part in raw.split("/"):
        part = part.strip()
        if not part:
            continue
        if part in (".", ".."):
            raise douyin.UserError("子文件夹名称不合法")
        if len(part) > 50 or any(ch in part for ch in '<>:"|?*') or any(ord(ch) < 32 for ch in part):
            raise douyin.UserError("子文件夹名称不合法，请避免特殊字符并控制在 50 字以内")
        segments.append(part)
    if len(segments) > 4:
        raise douyin.UserError("子文件夹层级过深")
    return segments


def validate_existing_dir(path: str) -> str:
    """Validate a previously resolved directory is still inside an allowed root."""
    real = _real_dir(path)
    if not real or not os.path.isdir(real):
        raise douyin.UserError("保存位置不存在或已被移除，请重新选择")
    if not any(is_inside(real, root) for root in allowed_roots()):
        raise douyin.UserError("保存位置不可用：该目录未授权，请在飞牛应用设置中添加授权目录后重试")
    return real


def resolve_target_dir(root: str, subdir: str, create: bool = True) -> str:
    """Validate root + subdir and return the absolute target directory."""
    real_root = _real_dir(root)
    if not real_root or real_root not in allowed_roots():
        raise douyin.UserError("保存位置不可用：该目录未授权，请在飞牛应用设置中添加授权目录后重试")
    if not os.path.isdir(real_root):
        raise douyin.UserError("保存位置不存在或已被移除，请重新选择")
    target = os.path.join(real_root, *sanitize_subdir(subdir)) if sanitize_subdir(subdir) else real_root
    if create:
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as exc:
            raise douyin.UserError(f"无法创建保存目录：{exc}") from exc
    real_target = _real_dir(target)
    if not is_inside(real_target, real_root) or not os.path.isdir(real_target):
        raise douyin.UserError("保存目录不合法")
    if not os.access(real_target, os.W_OK):
        raise douyin.UserError("保存目录不可写，请检查该文件夹的授权权限")
    return real_target


def current_output_dir() -> str:
    """Effective output directory for new jobs (raises UserError if unusable)."""
    settings = load_settings()
    root = settings.get("output_root") or str(OUTPUT_DIR)
    subdir = settings.get("output_subdir") or ""
    return resolve_target_dir(root, subdir)


def storage_payload() -> dict:
    settings = load_settings()
    default_real = _real_dir(str(OUTPUT_DIR))
    chosen_root = settings.get("output_root") or ""
    chosen_subdir = settings.get("output_subdir") or ""
    effective = ""
    error = ""
    try:
        effective = resolve_target_dir(chosen_root or str(OUTPUT_DIR), chosen_subdir, create=False)
    except douyin.UserError as exc:
        error = str(exc)
        effective = default_real
    dirs = []
    for root in authorized_roots():
        try:
            free = shutil.disk_usage(root).free
        except OSError:
            free = 0
        dirs.append({"path": root, "free": free, "writable": os.access(root, os.W_OK)})
    return {
        "output_dir": effective,
        "output_root": chosen_root,
        "output_subdir": chosen_subdir,
        "default_output_dir": default_real,
        "accessible_dirs": dirs,
        "output_error": error,
    }


def get_job(job_id: str):
    with DB_LOCK, db_session() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return row_to_job(row) if row else None


def list_jobs(owner: str, limit: int = 40) -> list:
    with DB_LOCK, db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE owner=? ORDER BY created_at DESC LIMIT ?", (owner, limit)
        ).fetchall()
    return [row_to_job(row) for row in rows]


def count_active(owner: str) -> int:
    with DB_LOCK, db_session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE owner=? AND status IN ('pending','running')", (owner,)
        ).fetchone()
    return int(row["c"])


def create_job(owner: str, url: str, mode: str, target_dir: str, custom_name: str = "") -> dict:
    job_id = uuid.uuid4().hex[:16]
    now = int(time.time())
    with DB_LOCK, db_session() as conn:
        conn.execute(
            "INSERT INTO jobs (id, owner, url, mode, status, progress, message, target_dir, custom_name, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)",
            (job_id, owner, url, mode, "排队中…", target_dir, custom_name, now),
        )
    JOB_QUEUE.put(job_id)
    return get_job(job_id)


def rename_job_file(job: dict, new_name: str) -> dict:
    """Rename an extracted MP3 inside its own output directory."""
    if job["status"] != "success" or not job["file_name"]:
        raise douyin.UserError("任务尚未完成，无法重命名")
    base = douyin.sanitize_filename(new_name)
    if not base:
        raise douyin.UserError("文件名不能为空，请使用字母、数字或中文")
    base_dir = Path(validate_existing_dir(job.get("file_dir") or str(OUTPUT_DIR)))
    old_path = base_dir / os.path.basename(job["file_name"])
    if not old_path.is_file():
        raise douyin.UserError("文件已不存在（可能已被移动或删除）")
    target_name = base + ".mp3"
    if target_name == old_path.name:
        return job
    new_path = base_dir / target_name
    if new_path.exists() and target_name.lower() != old_path.name.lower():
        raise douyin.UserError("同名文件已存在，请换一个名称")
    try:
        os.replace(old_path, new_path)
    except OSError as exc:
        raise douyin.UserError(f"重命名失败：{exc}") from exc
    update_job(job["id"], file_name=target_name)
    log(f"job {job['id']} renamed {old_path.name} -> {target_name}")
    return get_job(job["id"])


def update_job(job_id: str, **fields) -> None:
    if not fields:
        return
    columns = ", ".join(f"{key}=?" for key in fields)
    values = list(fields.values()) + [job_id]
    with DB_LOCK, db_session() as conn:
        conn.execute(f"UPDATE jobs SET {columns} WHERE id=?", values)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


def run_job(job_id: str) -> None:
    job = get_job(job_id)
    if not job or job["status"] not in ("pending", "running"):
        return
    update_job(job_id, status="running", progress=2, message="开始处理…", finished_at=0)
    state = {"percent": 2, "message": "开始处理…"}

    def progress(percent: int, message: str) -> None:
        percent = max(0, min(100, int(percent)))
        if percent != state["percent"] or message != state["message"]:
            state["percent"] = percent
            state["message"] = message
            update_job(job_id, progress=percent, message=message)

    target_dir = job.get("target_dir") or ""
    try:
        output_dir = validate_existing_dir(target_dir) if target_dir else Path(current_output_dir())
    except douyin.UserError as exc:
        # The chosen directory disappeared or lost its authorization while queued.
        update_job(job_id, status="failed", message=str(exc), finished_at=int(time.time()))
        log(f"job {job_id} failed: {exc}")
        return

    try:
        log(f"job {job_id} start mode={job['mode']} url={job['url'][:120]} out={output_dir}")
        result = douyin.extract_audio(
            url_text=job["url"],
            mode=job["mode"],
            output_dir=output_dir,
            tmp_dir=TMP_DIR,
            ffmpeg=FFMPEG,
            ytdlp_dir=YTDLP_DIR,
            cookie_file=COOKIE_FILE,
            filename_hint=job.get("custom_name") or "",
            progress_cb=progress,
            log=log,
        )
        update_job(
            job_id,
            status="success",
            progress=100,
            message="完成",
            title=result.get("title", ""),
            author=result.get("author", ""),
            file_name=result.get("file_name", ""),
            file_size=int(result.get("file_size") or 0),
            engine=result.get("engine", ""),
            note=result.get("note", ""),
            file_dir=str(output_dir),
            finished_at=int(time.time()),
        )
        log(f"job {job_id} success file={result.get('file_name')} engine={result.get('engine')} dir={output_dir}")
    except douyin.UserError as exc:
        message = str(exc)
        update_job(job_id, status="failed", message=message, finished_at=int(time.time()))
        log(f"job {job_id} failed: {message}")
    except Exception as exc:  # noqa: BLE001
        log(f"job {job_id} crashed: {exc!r}\n{traceback.format_exc()}")
        update_job(
            job_id,
            status="failed",
            message="处理失败：内部错误，请查看应用日志",
            finished_at=int(time.time()),
        )
    finally:
        # Remove stale leftovers from earlier crashed runs; current job files are
        # already cleaned inside douyin.extract_audio().
        cleanup_tmp(TMP_MAX_AGE_SECONDS)


def worker_loop() -> None:
    while True:
        job_id = JOB_QUEUE.get()
        try:
            run_job(job_id)
        except Exception:  # noqa: BLE001
            log("worker loop error:\n" + traceback.format_exc())
        finally:
            JOB_QUEUE.task_done()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


def safe_owner(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.@-]", "_", value or "")[:64]
    return cleaned or "local"


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{APP_VERSION}"
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------

    def log_message(self, fmt, *args):  # noqa: A003
        log("http " + (fmt % args))

    def _owner(self) -> str:
        return safe_owner(self.headers.get("X-Trim-Username", ""))

    def _is_admin(self) -> bool:
        return (self.headers.get("X-Trim-Isadmin", "") or "").strip().lower() == "true"

    def _can_access(self, job: dict) -> bool:
        return job["owner"] == self._owner() or self._is_admin()

    def _send(self, status: int, body: bytes = b"", content_type: str = "application/octet-stream",
              extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("请求格式不正确") from exc
        if not isinstance(data, dict):
            raise ValueError("请求格式不正确")
        return data

    def _strip_prefix(self, path: str) -> str:
        if GATEWAY_PREFIX:
            if path == GATEWAY_PREFIX:
                return "/"
            if path.startswith(GATEWAY_PREFIX + "/"):
                return path[len(GATEWAY_PREFIX):]
        return path

    # -- routing ---------------------------------------------------------

    def do_GET(self):  # noqa: N802
        try:
            parsed = urllib.parse.urlsplit(self.path)
            raw_path = parsed.path or "/"
            if GATEWAY_PREFIX and raw_path == GATEWAY_PREFIX:
                query = ("?" + parsed.query) if parsed.query else ""
                self._send(302, b"", "text/plain; charset=utf-8",
                           {"Location": GATEWAY_PREFIX + "/" + query})
                return
            path = self._strip_prefix(raw_path)
            if path.startswith("/api/"):
                self._route_api_get(path, urllib.parse.parse_qs(parsed.query))
            else:
                self._serve_static(path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log("GET error:\n" + traceback.format_exc())
            try:
                self._error(500, "服务器内部错误")
            except Exception:  # noqa: BLE001
                pass

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_POST(self):  # noqa: N802
        try:
            path = self._strip_prefix(urllib.parse.urlsplit(self.path).path or "/")
            if not path.startswith("/api/"):
                self._error(404, "接口不存在")
                return
            self._route_api_post(path)
        except ValueError as exc:
            self._error(400, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log("POST error:\n" + traceback.format_exc())
            try:
                self._error(500, "服务器内部错误")
            except Exception:  # noqa: BLE001
                pass

    def do_DELETE(self):  # noqa: N802
        try:
            path = self._strip_prefix(urllib.parse.urlsplit(self.path).path or "/")
            if path == "/api/settings/cookie":
                try:
                    COOKIE_FILE.unlink(missing_ok=True)
                except OSError:
                    pass
                self._json(200, {"ok": True, "cookie": douyin.cookie_summary(COOKIE_FILE)})
                return
            self._error(404, "接口不存在")
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- API -------------------------------------------------------------

    def _route_api_get(self, path: str, query: dict) -> None:
        if path == "/api/health":
            storage = storage_payload()
            self._json(200, {
                "ok": True,
                "version": APP_VERSION,
                "engines": {"ffmpeg": ENGINES["ffmpeg"], "ytdlp": ENGINES["ytdlp"]},
                "output_dir": storage["output_dir"],
                "accessible_count": len(storage["accessible_dirs"]),
                "tmp": tmp_stats(),
                "cookie": douyin.cookie_summary(COOKIE_FILE),
            })
            return
        if path == "/api/jobs":
            self._json(200, {"ok": True, "jobs": list_jobs(self._owner())})
            return
        if path == "/api/settings":
            payload = {
                "ok": True,
                "version": APP_VERSION,
                "cookie": douyin.cookie_summary(COOKIE_FILE),
                "engines": {"ffmpeg": ENGINES["ffmpeg"], "ytdlp": ENGINES["ytdlp"]},
            }
            payload.update(storage_payload())
            payload["tmp"] = tmp_stats()
            self._json(200, payload)
            return
        match = re.fullmatch(r"/api/jobs/([a-f0-9]{16})", path)
        if match:
            job = get_job(match.group(1))
            if not job or not self._can_access(job):
                self._error(404, "任务不存在")
                return
            self._json(200, {"ok": True, "job": job})
            return
        match = re.fullmatch(r"/api/jobs/([a-f0-9]{16})/file", path)
        if match:
            self._serve_job_file(match.group(1))
            return
        self._error(404, "接口不存在")

    def _route_api_post(self, path: str) -> None:
        if path == "/api/jobs":
            data = self._read_json()
            url_text = str(data.get("url") or "").strip()
            mode = str(data.get("mode") or "full").strip().lower()
            if mode not in ("full", "original"):
                mode = "full"
            try:
                douyin.normalize_input(url_text)
            except douyin.UserError as exc:
                self._error(400, str(exc))
                return
            if count_active(self._owner()) >= MAX_ACTIVE_JOBS:
                self._error(429, "当前已有多个任务在处理，请等待完成后再提交")
                return
            try:
                target_dir = current_output_dir()
            except douyin.UserError as exc:
                self._error(400, str(exc))
                return
            custom_name = douyin.sanitize_filename(str(data.get("filename") or ""))
            job = create_job(self._owner(), url_text[:4096], mode, target_dir, custom_name)
            self._json(202, {"ok": True, "job": job})
            return
        match = re.fullmatch(r"/api/jobs/([a-f0-9]{16})/rename", path)
        if match:
            job = get_job(match.group(1))
            if not job or not self._can_access(job):
                self._error(404, "任务不存在")
                return
            data = self._read_json()
            try:
                job = rename_job_file(job, str(data.get("name") or ""))
            except douyin.UserError as exc:
                self._error(400, str(exc))
                return
            self._json(200, {"ok": True, "job": job})
            return
        if path == "/api/settings/storage":
            data = self._read_json()
            root = str(data.get("root") or "").strip()
            subdir = str(data.get("subdir") or "").strip()
            try:
                if root:
                    if _real_dir(root) not in authorized_roots():
                        raise douyin.UserError("该目录未授权，请先在飞牛应用设置中添加授权目录")
                    resolve_target_dir(root, subdir, create=True)
                    settings = {"output_root": _real_dir(root), "output_subdir": subdir}
                else:
                    # Empty root means: use the app's shared directory (subdir optional).
                    resolve_target_dir(str(OUTPUT_DIR), subdir, create=True)
                    settings = {"output_root": "", "output_subdir": subdir}
            except douyin.UserError as exc:
                self._error(400, str(exc))
                return
            save_settings(settings)
            log(f"storage updated by {self._owner()}: root={root or 'default'} subdir={subdir!r}")
            payload = {"ok": True}
            payload.update(storage_payload())
            self._json(200, payload)
            return
        if path == "/api/maintenance/cleanup":
            if has_active_jobs():
                self._error(409, "有任务正在处理中，请等待完成后再清理临时文件")
                return
            result = cleanup_tmp(0)
            log(f"manual cleanup by {self._owner()}: removed={result['removed']} freed={result['freed']}")
            payload = {"ok": True, "removed": result["removed"], "freed": result["freed"], "tmp": tmp_stats()}
            self._json(200, payload)
            return
        if path == "/api/settings/cookie":
            data = self._read_json()
            try:
                summary = douyin.save_cookie_text(COOKIE_FILE, str(data.get("cookie") or ""))
            except douyin.UserError as exc:
                self._error(400, str(exc))
                return
            log(f"cookie updated by {self._owner()}: {summary.get('count', 0)} entries")
            self._json(200, {"ok": True, "cookie": summary})
            return
        self._error(404, "接口不存在")

    def _serve_job_file(self, job_id: str) -> None:
        job = get_job(job_id)
        if not job or not self._can_access(job):
            self._error(404, "任务不存在")
            return
        if job["status"] != "success" or not job["file_name"]:
            self._error(409, "文件尚未生成")
            return
        name = os.path.basename(job["file_name"])
        dir_candidate = job.get("file_dir") or str(OUTPUT_DIR)
        try:
            base_dir = Path(validate_existing_dir(dir_candidate))
        except douyin.UserError as exc:
            self._error(404, str(exc))
            return
        file_path = (base_dir / name).resolve()
        if not is_inside(str(file_path), str(base_dir)):
            self._error(400, "非法文件路径")
            return
        if not file_path.is_file():
            self._error(404, "文件已不存在（可能已被移动或删除）")
            return
        size = file_path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range", "")
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if match:
                first, last = match.groups()
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:
                    start = max(0, size - int(last))
                if start > end or start >= size:
                    self._send(416, b"", "text/plain; charset=utf-8",
                               {"Content-Range": f"bytes */{size}"})
                    return
                end = min(end, size - 1)
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        encoded = urllib.parse.quote(name)
        self.send_header(
            "Content-Disposition", f"inline; filename=\"audio.mp3\"; filename*=UTF-8''{encoded}"
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, max-age=60")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(file_path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- static files ----------------------------------------------------

    def _serve_static(self, path: str) -> None:
        if path in ("", "/"):
            rel = "index.html"
        else:
            rel = urllib.parse.unquote(path.lstrip("/"))
        if rel == "favicon.ico":
            self._send(204)
            return
        candidate = (WWW_DIR / rel).resolve()
        try:
            candidate.relative_to(WWW_DIR.resolve())
        except ValueError:
            self._error(404, "页面不存在")
            return
        if not candidate.is_file():
            self._error(404, "页面不存在")
            return
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".json": "application/json; charset=utf-8",
        }.get(candidate.suffix.lower(), "application/octet-stream")
        try:
            body = candidate.read_bytes()
        except OSError:
            self._error(404, "页面不存在")
            return
        self._send(200, body, content_type)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_server():
    if SOCKET_PATH:
        from socketserver import ThreadingMixIn, UnixStreamServer

        class UnixServer(ThreadingMixIn, UnixStreamServer):
            daemon_threads = True
            allow_reuse_address = True

        socket_file = Path(SOCKET_PATH)
        socket_file.parent.mkdir(parents=True, exist_ok=True)
        socket_file.unlink(missing_ok=True)
        server = UnixServer(str(socket_file), Handler)
        os.chmod(socket_file, 0o666)
        return server
    return ThreadingHTTPServer(("127.0.0.1", PORT), Handler)


def main() -> int:
    init_storage()
    _detect_engines()
    threading.Thread(target=worker_loop, name="worker", daemon=True).start()
    server = build_server()

    def _shutdown(*_args):
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)
    except (ValueError, OSError):
        pass

    where = SOCKET_PATH if SOCKET_PATH else f"127.0.0.1:{PORT}"
    log(
        f"server {APP_VERSION} listening on {where}; default_output={OUTPUT_DIR}; "
        f"accessible_dirs={authorized_roots()}; ffmpeg={ENGINES['ffmpeg']}; ytdlp={ENGINES['ytdlp']}"
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        if SOCKET_PATH:
            try:
                Path(SOCKET_PATH).unlink(missing_ok=True)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
