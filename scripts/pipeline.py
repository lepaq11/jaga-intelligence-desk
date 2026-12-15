#!/usr/bin/env python3
"""Shared stream processing pipeline for panel and systemd scan timer.

Single source of truth for:
- discover + download → parse → segment → cleanup step definitions,
- workflow_jobs create/finish,
- per-video_id cross-process flock,
- unprocessed stream selection (retries + today/yesterday priority).
"""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from common import PROJECT_ROOT, connect_db, resolve_db_path, setup_logging

logger = setup_logging("pipeline")

SCRIPTS_DIR = PROJECT_ROOT / "scripts"
PYTHON = sys.executable
GLOBAL_VIDEO_ID = "__global__"
DISCOVER_STEP = "discover"
DEFAULT_WORKFLOW_TIMEOUT = 7200
MAX_WORKFLOW_OUTPUT_CHARS = 8000


def locks_dir() -> Path:
    """Locks live next to the active DB (respects JAGA_DB_PATH in tests)."""
    return resolve_db_path().parent / "locks"

# Statuses eligible for (re)processing.
UNPROCESSED_STATUSES = (
    "not_started",
    "download_error",
    "error",
    "download_deferred",
    "waiting_for_post_live_captions",
    "post_live_captions_not_visible_to_ytdlp",
    "only_live_chat_or_subtitles_not_ready",
)
# Failures that consume retry budget.
ERROR_RETRY_STATUSES = ("download_error", "error")

# (step_name, script_filename, arg templates with {video_id})
STREAM_PIPELINE_STEPS: list[tuple[str, str, tuple[str, ...]]] = [
    ("subtitles", "download_subtitles.py", ("--video-id={video_id}",)),
    ("parsed", "parse_vtt.py", ("--video-id={video_id}",)),
    (
        "segmented",
        "segment_transcript.py",
        (
            "--video-id={video_id}",
            "--only-matching-cues",
            "--match-window-seconds",
            "60",
            "--fast-cleanup",
            "--preview",
            "5",
        ),
    ),
    ("cleanup", "clean_segments.py", ("--video-id={video_id}",)),
]


def script_cmd(script_name: str, *args: str) -> list[str]:
    return [PYTHON, str(SCRIPTS_DIR / script_name), *args]


def stream_pipeline_commands(video_id: str) -> list[tuple[str, list[str]]]:
    """Return [(step_name, argv), ...] for one stream — shared by panel and timer."""
    out: list[tuple[str, list[str]]] = []
    for step, script, arg_tmpls in STREAM_PIPELINE_STEPS:
        args = tuple(a.format(video_id=video_id) for a in arg_tmpls)
        out.append((step, script_cmd(script, *args)))
    return out


def discover_command() -> list[str]:
    return script_cmd("discover_youtube.py")


def cleanup_only_command(video_id: str) -> list[str]:
    return script_cmd("clean_segments.py", f"--video-id={video_id}")


def digest_command(*, digest_date: str | None = None, force: bool = False) -> list[str]:
    args: list[str] = []
    if digest_date:
        args.append(f"--date={digest_date}")
    if force:
        args.append("--force")
    return script_cmd("build_digest.py", *args)


def max_stream_retries_from_config() -> int:
    try:
        from build_digest import load_digest_config

        cfg = load_digest_config()
        return max(0, int(cfg.get("max_stream_retries", 3) or 3))
    except Exception:  # noqa: BLE001
        return 3


def warsaw_today_yesterday_ymd() -> tuple[str, str]:
    try:
        from build_digest import load_digest_config

        tz_name = str(load_digest_config().get("timezone") or "Europe/Warsaw")
    except Exception:  # noqa: BLE001
        tz_name = "Europe/Warsaw"
    today = datetime.now(ZoneInfo(tz_name)).date()
    yday = today - timedelta(days=1)
    return today.strftime("%Y%m%d"), yday.strftime("%Y%m%d")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_job_detail(detail: str) -> str:
    lines = []
    for line in detail.splitlines():
        line = re.sub(r"https?://\S+", "[url]", line)
        if line.strip():
            lines.append(line.strip()[:300])
    return "\n".join(lines[-12:])


def truncate_job_output(text: str | None) -> str | None:
    if text is None:
        return None
    if len(text) <= MAX_WORKFLOW_OUTPUT_CHARS:
        return text
    return text[: MAX_WORKFLOW_OUTPUT_CHARS - 40] + "\n… [truncated]"


def ensure_workflow_jobs_table(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    if own:
        conn = connect_db()
    assert conn is not None
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workflow_jobs (
                job_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id    TEXT NOT NULL,
                step        TEXT NOT NULL,
                command     TEXT,
                status      TEXT NOT NULL,
                return_code INTEGER,
                stdout      TEXT,
                stderr      TEXT,
                started_at  TEXT NOT NULL,
                finished_at TEXT,
                created_at  TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_workflow_jobs_video_id
            ON workflow_jobs(video_id);
            CREATE INDEX IF NOT EXISTS idx_workflow_jobs_status
            ON workflow_jobs(status);
            """
        )
        conn.commit()
    finally:
        if own:
            conn.close()


def create_workflow_job(video_id: str, step: str, command: str) -> int:
    now = _utc_now_iso()
    conn = connect_db()
    try:
        ensure_workflow_jobs_table(conn)
        cur = conn.execute(
            """
            INSERT INTO workflow_jobs (
                video_id, step, command, status, started_at, created_at
            ) VALUES (?, ?, ?, 'running', ?, ?)
            """,
            (video_id, step, command, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def finish_workflow_job(
    job_id: int,
    *,
    status: str,
    return_code: int | None,
    stdout: str | None,
    stderr: str | None,
) -> None:
    finished = _utc_now_iso()
    conn = connect_db()
    try:
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = ?, return_code = ?, stdout = ?, stderr = ?, finished_at = ?
            WHERE job_id = ?
            """,
            (
                status,
                return_code,
                truncate_job_output(stdout),
                truncate_job_output(
                    sanitize_job_detail(stderr) if stderr else stderr
                ),
                finished,
                job_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def default_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("JAGA_DB_PATH", str(resolve_db_path()))
    return env


def run_one_workflow_step(
    video_id: str,
    step: str,
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = DEFAULT_WORKFLOW_TIMEOUT,
    heavy_lock: threading.Lock | None = None,
) -> tuple[int, str]:
    """Create job, run subprocess, finish job. Returns (job_id, status)."""
    command_str = " ".join(cmd)
    job_id = create_workflow_job(video_id, step, command_str)
    run_env = env if env is not None else default_subprocess_env()

    def _execute() -> tuple[int, str]:
        try:
            result = subprocess.run(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=run_env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                errors="replace",
            )
            status = "success" if result.returncode == 0 else "error"
            out = result.stdout or ""
            err = result.stderr or ""
            if result.returncode == 0 and (
                '"skip_reason"' in out
                or "download_deferred" in out
                or "no_transcript" in out
            ):
                status = "success"
            if step == "cleanup" and result.returncode == 0:
                compact = out.replace(" ", "")
                if (
                    '"skipped":true' in compact
                    or "GEMINI_API_KEY is not set" in out
                    or "GEMINI_API_KEY is not set" in err
                    or "cleanup disabled" in err.lower()
                    or "cleanup_disabled" in out
                ):
                    status = "skipped"
                    if "GEMINI_API_KEY" in err or "GEMINI_API_KEY" in out:
                        err = "SKIP: GEMINI_API_KEY is not set — cleanup pominięty."
            finish_workflow_job(
                job_id,
                status=status,
                return_code=result.returncode,
                stdout=result.stdout,
                stderr=err,
            )
            if result.returncode == 0 or status == "skipped":
                return job_id, status
            return job_id, "error"
        except Exception as exc:  # noqa: BLE001
            finish_workflow_job(
                job_id,
                status="error",
                return_code=-1,
                stdout="",
                stderr=str(exc),
            )
            return job_id, "error"

    if heavy_lock is not None:
        with heavy_lock:
            return _execute()
    return _execute()


def process_pipeline_steps_for_video(
    video_id: str,
    *,
    env: dict[str, str] | None = None,
    timeout: int = DEFAULT_WORKFLOW_TIMEOUT,
    heavy_lock: threading.Lock | None = None,
    run_step: Callable[..., tuple[int, str]] | None = None,
) -> list[int]:
    """Run download → parse → segment → cleanup. Returns job ids."""
    runner = run_step or run_one_workflow_step
    job_ids: list[int] = []
    had_error = False
    for step, cmd in stream_pipeline_commands(video_id):
        job_id, status = runner(
            video_id,
            step,
            cmd,
            env=env,
            timeout=timeout,
            heavy_lock=heavy_lock,
        )
        job_ids.append(job_id)
        if status == "error":
            had_error = True
            break
    if had_error:
        bump_process_attempts(video_id)
    else:
        reset_process_attempts(video_id)
    return job_ids


# --------------------------------------------------------------------------- #
# Per-video cross-process locks
# --------------------------------------------------------------------------- #


def _safe_lock_name(video_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", video_id.strip())[:80]
    return safe or "unknown"


@dataclass
class VideoProcessLock:
    video_id: str
    path: Path
    fh: Any

    def release(self) -> None:
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self.fh.close()
        except OSError:
            pass


def needs_video_file_lock(video_id: str) -> bool:
    return bool(video_id) and not str(video_id).startswith("__")


def try_acquire_video_lock(video_id: str) -> VideoProcessLock | None:
    """Non-blocking exclusive flock under <db-dir>/locks/<video_id>.lock."""
    if not needs_video_file_lock(video_id):
        return None
    base = locks_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{_safe_lock_name(video_id)}.lock"
    fh = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid={os.getpid()} video_id={video_id} at={_utc_now_iso()}\n")
    fh.flush()
    return VideoProcessLock(video_id=video_id, path=path, fh=fh)


def is_video_lock_held(video_id: str) -> bool:
    """True if another process holds the exclusive lock (or we cannot check)."""
    if not needs_video_file_lock(video_id):
        return False
    base = locks_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{_safe_lock_name(video_id)}.lock"
    fh = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        try:
            fh.close()
        except OSError:
            pass


def locked_video_ids_from_dir() -> set[str]:
    """Best-effort: video_ids whose lock files are currently held."""
    held: set[str] = set()
    base = locks_dir()
    if not base.is_dir():
        return held
    for path in base.glob("*.lock"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        vid = ""
        for line in text.splitlines():
            if "video_id=" in line:
                vid = line.split("video_id=", 1)[1].split()[0].strip()
                break
        if not vid:
            vid = path.stem
        if vid and is_video_lock_held(vid):
            held.add(vid)
    return held


# --------------------------------------------------------------------------- #
# process_attempts + unprocessed selection
# --------------------------------------------------------------------------- #


def bump_process_attempts(video_id: str) -> None:
    conn = connect_db()
    try:
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(videos)").fetchall()
        }
        if "process_attempts" not in cols:
            return
        conn.execute(
            """
            UPDATE videos
            SET process_attempts = COALESCE(process_attempts, 0) + 1
            WHERE video_id = ?
            """,
            (video_id,),
        )
        conn.commit()
    finally:
        conn.close()


def reset_process_attempts(video_id: str) -> None:
    conn = connect_db()
    try:
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(videos)").fetchall()
        }
        if "process_attempts" not in cols:
            return
        conn.execute(
            "UPDATE videos SET process_attempts = 0 WHERE video_id = ?",
            (video_id,),
        )
        conn.commit()
    finally:
        conn.close()


def select_unprocessed_stream_ids(
    conn: sqlite3.Connection,
    *,
    limit: int = 25,
    max_retries: int | None = None,
    today_ymd: str | None = None,
    yesterday_ymd: str | None = None,
) -> list[str]:
    """Pick streams to process: today/yesterday first, then rest; respect retries."""
    if max_retries is None:
        max_retries = max_stream_retries_from_config()
    if today_ymd is None or yesterday_ymd is None:
        t, y = warsaw_today_yesterday_ymd()
        today_ymd = today_ymd or t
        yesterday_ymd = yesterday_ymd or y

    placeholders = ",".join("?" * len(UNPROCESSED_STATUSES))
    err_ph = ",".join("?" * len(ERROR_RETRY_STATUSES))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(videos)").fetchall()}
    has_attempts = "process_attempts" in cols

    if has_attempts:
        retry_sql = (
            f"(COALESCE(v.transcript_status, 'not_started') NOT IN ({err_ph}) "
            f"OR COALESCE(v.process_attempts, 0) < ?)"
        )
        retry_params: list[Any] = [*ERROR_RETRY_STATUSES, int(max_retries)]
    else:
        retry_sql = "1=1"
        retry_params = []

    rows = conn.execute(
        f"""
        SELECT v.video_id FROM videos v
        WHERE v.source_kind = 'streams'
          AND COALESCE(v.transcript_status, 'not_started') IN ({placeholders})
          AND {retry_sql}
        ORDER BY
          CASE
            WHEN COALESCE(NULLIF(TRIM(v.upload_date), ''), '') IN (?, ?) THEN 0
            ELSE 1
          END,
          COALESCE(NULLIF(TRIM(v.upload_date), ''), '00000000') DESC,
          COALESCE(v.discovered_at, '') DESC
        LIMIT ?
        """,
        [
            *UNPROCESSED_STATUSES,
            *retry_params,
            today_ymd,
            yesterday_ymd,
            int(limit),
        ],
    ).fetchall()
    return [str(r["video_id"] if hasattr(r, "keys") else r[0]) for r in rows]


def run_discover(
    *,
    env: dict[str, str] | None = None,
    timeout: int = DEFAULT_WORKFLOW_TIMEOUT,
    heavy_lock: threading.Lock | None = None,
) -> tuple[int, str]:
    """Run discover_youtube.py and record a workflow job. Returns (job_id, status)."""
    return run_one_workflow_step(
        GLOBAL_VIDEO_ID,
        DISCOVER_STEP,
        discover_command(),
        env=env,
        timeout=timeout,
        heavy_lock=heavy_lock,
    )


def process_one_stream(
    video_id: str,
    *,
    env: dict[str, str] | None = None,
    timeout: int = DEFAULT_WORKFLOW_TIMEOUT,
    heavy_lock: threading.Lock | None = None,
    acquire_lock: bool = True,
) -> tuple[str, list[int]]:
    """Process one stream with optional flock.

    Returns (outcome, job_ids) where outcome is
    'ok' | 'error' | 'skipped_locked'.
    """
    held: VideoProcessLock | None = None
    if acquire_lock and needs_video_file_lock(video_id):
        held = try_acquire_video_lock(video_id)
        if held is None:
            logger.info("Skip %s — video lock held by another process", video_id)
            return "skipped_locked", []
    try:
        job_ids = process_pipeline_steps_for_video(
            video_id,
            env=env,
            timeout=timeout,
            heavy_lock=heavy_lock,
        )
        # Last job status determines ok/error for caller convenience
        conn = connect_db()
        try:
            if not job_ids:
                return "ok", job_ids
            row = conn.execute(
                "SELECT status FROM workflow_jobs WHERE job_id = ?",
                (job_ids[-1],),
            ).fetchone()
            st = row["status"] if row and hasattr(row, "keys") else (row[0] if row else "ok")
            if st == "error":
                return "error", job_ids
            return "ok", job_ids
        finally:
            conn.close()
    finally:
        if held is not None:
            held.release()
