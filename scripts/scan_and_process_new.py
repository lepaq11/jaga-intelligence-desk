#!/usr/bin/env python3
"""Discover new streams and process unprocessed ones (systemd scan timer).

Uses the shared ``pipeline`` module (same steps + workflow_jobs as the panel).
Refuses to run if a previous scan lock is still held (overlapping timers).
Per-video flock skips streams already processing in the panel.
"""

from __future__ import annotations

import fcntl
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from common import DATA_DIR, connect_db, setup_logging  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from pipeline import (  # noqa: E402
    default_subprocess_env,
    ensure_workflow_jobs_table,
    process_one_stream,
    run_discover,
    select_unprocessed_stream_ids,
)

load_dotenv(ROOT / ".env")

logger = setup_logging("scan_and_process_new")
LOCK_PATH = DATA_DIR / "scan_and_process.lock"
DEFAULT_LIMIT = 25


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

        env = default_subprocess_env()
        ensure_workflow_jobs_table()

        _job_id, discover_status = run_discover(env=env)
        discover_rc = 0 if discover_status in ("success", "skipped") else 1
        if discover_rc != 0:
            logger.warning("discover_youtube status=%s — continuing to process", discover_status)

        conn = connect_db()
        try:
            ids = select_unprocessed_stream_ids(conn, limit=DEFAULT_LIMIT)
        finally:
            conn.close()

        logger.info("Unprocessed streams: %s", len(ids))
        failures = 0
        skipped_locked = 0
        processed = 0
        for vid in ids:
            outcome, _jobs = process_one_stream(vid, env=env, acquire_lock=True)
            if outcome == "skipped_locked":
                skipped_locked += 1
                continue
            processed += 1
            if outcome == "error":
                failures += 1

        print(
            f'{{"ok": true, "discovered_rc": {discover_rc}, '
            f'"processed": {processed}, "failures": {failures}, '
            f'"skipped_locked": {skipped_locked}, "selected": {len(ids)}}}'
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
