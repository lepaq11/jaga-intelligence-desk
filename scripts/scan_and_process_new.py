#!/usr/bin/env python3
"""Discover new streams and process unprocessed ones (systemd scan timer).

Same work as panel actions „Skanuj nowe streamy” + „Przetwórz nowe”, including
AI cleanup via the existing pipeline. Refuses to run if a previous scan lock
is still held (overlapping timers).
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from common import DATA_DIR, setup_logging  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

logger = setup_logging("scan_and_process_new")
LOCK_PATH = DATA_DIR / "scan_and_process.lock"
PYTHON = sys.executable


def _run(script: str, *args: str, timeout: int = 7200) -> int:
    cmd = [PYTHON, str(SCRIPTS / script), *args]
    logger.info("Running: %s", " ".join(cmd))
    env = dict(os.environ)
    env.setdefault("JAGA_DB_PATH", str(DATA_DIR / "jaga.sqlite"))
    result = subprocess.run(
        cmd,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        errors="replace",
    )
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(result.stderr, end="" if result.stderr.endswith("\n") else "\n", file=sys.stderr)
    return int(result.returncode)


def _unprocessed_ids(limit: int = 25) -> list[str]:
    from common import connect_db

    conn = connect_db()
    try:
        rows = conn.execute(
            """
            SELECT video_id FROM videos
            WHERE source_kind = 'streams'
              AND COALESCE(transcript_status, 'not_started') IN (
                  'not_started', 'download_error', 'error', 'download_deferred',
                  'waiting_for_post_live_captions', 'post_live_captions_not_visible_to_ytdlp',
                  'only_live_chat_or_subtitles_not_ready'
              )
            ORDER BY COALESCE(NULLIF(TRIM(upload_date), ''), '00000000') DESC,
                     COALESCE(discovered_at, '') DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [str(r["video_id"] if hasattr(r, "keys") else r[0]) for r in rows]
    finally:
        conn.close()


def _process_one(video_id: str) -> int:
    """download → parse → segment → cleanup (mirrors panel pipeline)."""
    steps = [
        ("download_subtitles.py", [f"--video-id={video_id}"]),
        ("parse_vtt.py", [f"--video-id={video_id}"]),
        (
            "segment_transcript.py",
            [
                f"--video-id={video_id}",
                "--only-matching-cues",
                "--match-window-seconds",
                "60",
                "--fast-cleanup",
                "--preview",
                "5",
            ],
        ),
        ("clean_segments.py", [f"--video-id={video_id}"]),
    ]
    for script, args in steps:
        rc = _run(script, *args)
        if rc != 0:
            logger.error("Step %s failed for %s (rc=%s)", script, video_id, rc)
            return rc
    return 0


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_fh = open(LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        msg = "Previous scan_and_process_new still running — skipping."
        logger.warning(msg)
        print(msg, file=sys.stderr)
        lock_fh.close()
        return 0

    try:
        lock_fh.seek(0)
        lock_fh.truncate()
        lock_fh.write(f"pid={os.getpid()} started={time.time()}\n")
        lock_fh.flush()

        rc = _run("discover_youtube.py")
        if rc != 0:
            logger.warning("discover_youtube exited %s — continuing to process", rc)

        ids = _unprocessed_ids()
        logger.info("Unprocessed streams: %s", len(ids))
        failures = 0
        for vid in ids:
            if _process_one(vid) != 0:
                failures += 1
        print(
            f'{{"ok": true, "discovered_rc": {rc}, "processed": {len(ids)}, '
            f'"failures": {failures}}}'
        )
        return 0 if failures == 0 else 1
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
