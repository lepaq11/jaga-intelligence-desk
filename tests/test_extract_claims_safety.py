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

from common import DB_PATH_ENV, assert_not_production_db, create_test_database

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
    # Never leak a real Gemini key into these safety checks.
    run_env.pop("GEMINI_API_KEY", None)
    if env:
        run_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
        env=run_env,
    )


def test_extract_claims_safety(tmp_db: Path) -> None:
    """dry-run/mock/gemini-without-key must not touch production DB."""
    assert_not_production_db(tmp_db)

    conn = sqlite3.connect(tmp_db)
    segment_id, status_before = seed_segment(conn)
    claims_before = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
    conn.close()

    dry = run_script(["--limit", "5", "--dry-run"], tmp_db)
    assert dry.returncode == 0, f"dry-run failed: {dry.stderr}"

    payload = json.loads(dry.stdout)
    assert payload["checked_segments_count"] == 1

    conn = sqlite3.connect(tmp_db)
    status_after = conn.execute(
        "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
        (segment_id,),
    ).fetchone()[0]
    claims_after = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
    conn.close()

    assert status_before == status_after, (
        f"claims_status changed: {status_before!r} -> {status_after!r}"
    )
    assert claims_after == 0 and claims_before == 0

    no_provider = run_script(["--limit", "1"], tmp_db)
    assert no_provider.returncode == 1
    err_payload = json.loads(no_provider.stdout)
    assert "Real LLM provider is not implemented yet" in err_payload.get("error", "")

    gemini_env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
    gemini_env.pop("GEMINI_API_KEY", None)
    gemini_no_key = run_script(
        ["--limit", "1", "--provider", "gemini"],
        tmp_db,
        env=gemini_env,
    )
    assert gemini_no_key.returncode == 1
    gemini_err = json.loads(gemini_no_key.stdout)
    assert "GEMINI_API_KEY is not set" in gemini_err.get("error", "")

    conn = sqlite3.connect(tmp_db)
    status_before_mock = conn.execute(
        "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
        (segment_id,),
    ).fetchone()[0]
    claims_before_mock = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
    conn.close()
    assert status_before_mock == status_before and claims_before_mock == 0

    mock = run_script(["--limit", "1", "--mock"], tmp_db)
    assert mock.returncode == 0, f"mock failed: {mock.stderr}"
    mock_payload = json.loads(mock.stdout)
    assert mock_payload.get("claims_created_count", 0) >= 1

    conn = sqlite3.connect(tmp_db)
    status_final = conn.execute(
        "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
        (segment_id,),
    ).fetchone()[0]
    claims_final = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
    conn.close()

    assert status_final in ("processed", "pending")
    assert claims_final >= 1


if __name__ == "__main__":
    db = create_test_database()
    os.environ[DB_PATH_ENV] = str(db)
    try:
        test_extract_claims_safety(db)
        print("extract_claims safety tests passed")
        raise SystemExit(0)
    except AssertionError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1)
    finally:
        if db.exists():
            db.unlink()