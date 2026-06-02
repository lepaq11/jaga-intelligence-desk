#!/usr/bin/env python3
"""Safety checks for extract_claims dry-run and missing LLM provider."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "jaga.sqlite"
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
    cur = conn.execute(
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


def main() -> int:
    conn = sqlite3.connect(DB)
    segment_id, status_before = seed_segment(conn)
    claims_before = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
    conn.close()

    dry = subprocess.run(
        [sys.executable, str(SCRIPT), "--limit", "5", "--dry-run"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if dry.returncode != 0:
        print("dry-run failed:", dry.stderr, file=sys.stderr)
        return 1

    payload = json.loads(dry.stdout)
    if payload["checked_segments_count"] != 1:
        print("expected 1 checked segment", file=sys.stderr)
        return 1

    conn = sqlite3.connect(DB)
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
        print(f"transcript_claims not empty: before={claims_before} after={claims_after}", file=sys.stderr)
        return 1

    no_provider = subprocess.run(
        [sys.executable, str(SCRIPT), "--limit", "1"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if no_provider.returncode != 1:
        print("expected exit code 1 without --mock/--dry-run", file=sys.stderr)
        return 1

    err_payload = json.loads(no_provider.stdout)
    if "Real LLM provider is not implemented yet" not in err_payload.get("error", ""):
        print("missing provider error message", file=sys.stderr)
        return 1

    conn = sqlite3.connect(DB)
    status_final = conn.execute(
        "SELECT claims_status FROM transcript_segments WHERE segment_id = ?",
        (segment_id,),
    ).fetchone()[0]
    claims_final = conn.execute("SELECT COUNT(*) FROM transcript_claims").fetchone()[0]
    conn.execute("DELETE FROM transcript_claims")
    conn.execute("DELETE FROM transcript_segments")
    conn.execute("DELETE FROM videos WHERE video_id = 'drytest'")
    conn.commit()
    conn.close()

    if status_final != status_before or claims_final != 0:
        print("DB modified after no-provider run", file=sys.stderr)
        return 1

    print("extract_claims safety tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
