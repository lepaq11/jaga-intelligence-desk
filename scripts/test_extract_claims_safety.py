#!/usr/bin/env python3
"""Safety checks for extract_claims dry-run, mock, and Gemini guard."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from common import DB_PATH, DB_PATH_ENV, assert_not_production_db, create_test_database

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "extract_claims.py"


def seed_segment(conn: sqlite3.Connection) -> tuple[int, str]:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM transcript_claims")
    conn.execute("DELETE FROM transcript_segments")
    conn.execute("DELETE FROM videos")
    conn.execute(
        "INSERT INTO videos(video_id, channel_name, title, url, transcript_status) "
        "VALUES ('drytest', 'Kanał', 'Tytuł', 'https://youtube.com/watch?v=drytest', 'segmented')"
    )
    conn.execute(
        """
        INSERT INTO transcript_segments(
            video_id, start_time, end_time, start_seconds, end_seconds, text,
            word_count, char_count, is_jaga_related, relevance_score,
            matched_terms, claims_status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "drytest",
            "00:01:00.000",
            "00:02:00.000",
            60,
            120,
            "Jagiellonia w Białymstoku.",
            5,
            25,
            1,
            8,
            '["Jagiellonia"]',
            "pending",
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT segment_id, claims_status FROM transcript_segments LIMIT 1"
    ).fetchone()
    return row[0], row[1]


def run_script(
    extra_args: list[str],
    test_db: Path,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), *extra_args]
    run_env = os.environ.copy()
    run_env[DB_PATH_ENV] = str(test_db)
    if env:
        run_env.update(env)
    return subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=run_env,
    )


def main() -> int:
    test_db = create_test_database()
    assert_not_production_db(test_db)

    try:
        conn = sqlite3.connect(test_db)
        segment_id, status_before = seed_segment(conn)
        claims_before = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
        conn.close()

        dry = run_script(["--limit", "5", "--dry-run"], test_db)
        if dry.returncode != 0:
            print("dry-run failed:", dry.stderr, file=sys.stderr)
            return 1

        payload = json.loads(dry.stdout)
        if payload["checked_segments_count"] != 1:
            print("expected 1 checked segment", file=sys.stderr)
            return 1

        conn = sqlite3.connect(test_db)
        status_after = conn.execute(
            "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
            (segment_id,),
        ).fetchone()[0]
        claims_after = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
        conn.close()

        if status_before != status_after:
            print(f"claims_status changed: {status_before!r} -> {status_after!r}", file=sys.stderr)
            return 1
        if claims_after != 0 or claims_before != 0:
            print(
                f"transcript_claims not empty: before={claims_before} after={claims_after}",
                file=sys.stderr,
            )
            return 1

        no_provider = run_script(["--limit", "1"], test_db)
        if no_provider.returncode != 1:
            print("expected exit code 1 without --mock/--dry-run/--provider", file=sys.stderr)
            return 1

        err_payload = json.loads(no_provider.stdout)
        if "Real LLM provider is not implemented yet" not in err_payload.get("error", ""):
            print("missing provider error message", file=sys.stderr)
            return 1

        gemini_env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        gemini_no_key = run_script(
            ["--limit", "1", "--provider", "gemini"],
            test_db,
            env=gemini_env,
        )
        if gemini_no_key.returncode != 1:
            print("expected exit code 1 for gemini without API key", file=sys.stderr)
            return 1
        gemini_err = json.loads(gemini_no_key.stdout)
        if "GEMINI_API_KEY is not set" not in gemini_err.get("error", ""):
            print("missing GEMINI_API_KEY error message", file=sys.stderr)
            return 1

        conn = sqlite3.connect(test_db)
        status_before_mock = conn.execute(
            "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
            (segment_id,),
        ).fetchone()[0]
        claims_before_mock = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
        conn.close()
        if status_before_mock != status_before or claims_before_mock != 0:
            print("DB modified after gemini without API key", file=sys.stderr)
            return 1

        mock = run_script(["--limit", "1", "--mock"], test_db)
        if mock.returncode != 0:
            print("mock failed:", mock.stderr, file=sys.stderr)
            return 1
        mock_payload = json.loads(mock.stdout)
        if mock_payload.get("claims_created_count", 0) < 1:
            print("mock should create at least one claim", file=sys.stderr)
            return 1

        conn = sqlite3.connect(test_db)
        status_final = conn.execute(
            "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
            (segment_id,),
        ).fetchone()[0]
        claims_final = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
        conn.close()

        if status_final not in ("processed", "pending"):
            print(f"unexpected final status after mock: {status_final}", file=sys.stderr)
            return 1
        if claims_final < 1:
            print("mock should have written claims", file=sys.stderr)
            return 1

        prod_conn = sqlite3.connect(DB_PATH)
        prod_count = prod_conn.execute(
            "SELECT COUNT(*) FROM transcript_claims WHERE segment_id = ?",
            (segment_id,),
        ).fetchone()[0]
        prod_conn.close()
        if prod_count != 0:
            print("production DB was modified by tests", file=sys.stderr)
            return 1

        print("extract_claims safety tests passed")
        return 0
    finally:
        if test_db.exists():
            test_db.unlink()


if __name__ == "__main__":
    sys.exit(main())
