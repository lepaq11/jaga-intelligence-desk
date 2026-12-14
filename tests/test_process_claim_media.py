#!/usr/bin/env python3
"""Sanity checks for claim media pipeline (dry-run, temp DB only)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from common import DB_PATH_ENV, PROJECT_ROOT, assert_not_production_db, create_test_database


def _seed_claim(db_path: Path) -> int:
    """Insert one claim that would NOT match strict filters without --claim-id."""
    assert_not_production_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO videos(video_id, channel_name, title, url, status, transcript_status) "
            "VALUES ('pcmtest', 'Kanał', 'Tytuł', 'https://youtube.com/watch?v=pcmtest', "
            "'discovered', 'segmented')"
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
                "pcmtest",
                "00:01:00.000",
                "00:02:00.000",
                60.0,
                120.0,
                "Jagiellonia w Białymstoku.",
                5,
                25,
                1,
                1,
                '["Jagiellonia"]',
                "pending",
                now,
            ),
        )
        segment_id = conn.execute("SELECT segment_id FROM transcript_segments LIMIT 1").fetchone()[0]
        conn.execute(
            """
            INSERT INTO transcript_claims(
                segment_id, video_id, channel_name, video_title, video_url,
                start_time, end_time, start_seconds, end_seconds,
                topic, claim, claim_type, quote, confidence, importance_score,
                action, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                segment_id,
                "pcmtest",
                "Kanał",
                "Tytuł",
                "https://youtube.com/watch?v=pcmtest",
                "00:01:00.000",
                "00:02:00.000",
                60.0,
                120.0,
                "test",
                "Jagiellonia gra w Białymstoku.",
                "news",
                "Jagiellonia w Białymstoku.",
                "medium",
                1,  # low score — would not match --min-score 999
                "tweet",  # would not match --action ignore
                "new",  # would not match --status needs_verification
                now,
            ),
        )
        claim_id = int(conn.execute("SELECT claim_id FROM transcript_claims LIMIT 1").fetchone()[0])
        conn.commit()
        return claim_id
    finally:
        conn.close()


def test_claim_id_override(tmp_db: Path) -> None:
    """--claim-id must override filters; dry-run must not need ffmpeg/yt-dlp/network."""
    claim_id = _seed_claim(tmp_db)

    env = os.environ.copy()
    env[DB_PATH_ENV] = str(tmp_db)

    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "process_claim_media.py"),
        "--claim-id",
        str(claim_id),
        "--min-score",
        "999",
        "--status",
        "needs_verification",
        "--action",
        "ignore",
        "--dry-run",
        "--output-json",
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(PROJECT_ROOT),
        check=False,
    )
    assert res.returncode == 0, f"process_claim_media failed:\n{res.stderr}\n{res.stdout}"

    output = json.loads(res.stdout)
    export_count = output.get("export", {}).get("exported_count", 0)
    assert export_count == 1, f"Expected exported_count=1, got {export_count}"

    clips_count = output.get("clips", {}).get("checked_claims_count", 0)
    assert clips_count == 1, f"Expected checked_claims_count=1, got {clips_count}"


if __name__ == "__main__":
    db = create_test_database()
    try:
        os.environ[DB_PATH_ENV] = str(db)
        test_claim_id_override(db)
        print("SUCCESS: --claim-id properly overrides other filters.")
    finally:
        if db.exists():
            db.unlink()
