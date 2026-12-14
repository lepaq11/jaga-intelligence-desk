"""API tests for panel /api/streams (jaga_only + has_active_job)."""
from __future__ import annotations

import importlib
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def panel_client(tmp_db: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANEL_USER", "jaga")
    monkeypatch.setenv("PANEL_PASS", "test-panel-pass-streams")
    monkeypatch.setenv("JAGA_DB_PATH", str(tmp_db))
    import panel_web as pw

    importlib.reload(pw)
    pw.ensure_workflow_jobs_table()
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(tmp_db)
    try:
        conn.execute(
            """
            INSERT INTO videos(
              video_id, title, channel_name, url, upload_date, duration,
              source_kind, transcript_status, discovered_at
            ) VALUES
              ('aaaaaaaaaaa', 'Jaga segmented', 'Meczyki', 'https://youtu.be/aaaaaaaaaaa',
               '20261214', 3600, 'streams', 'segmented', ?),
              ('bbbbbbbbbbb', 'Plain unprocessed', 'Weszło', 'https://youtu.be/bbbbbbbbbbb',
               '20261213', 1800, 'streams', 'not_started', ?),
              ('ccccccccccc', 'Other club only', 'Canal+', 'https://youtu.be/ccccccccccc',
               '20261212', 2400, 'streams', 'segmented', ?)
            """,
            (now, now, now),
        )
        conn.execute(
            """
            INSERT INTO transcript_segments(
              video_id, start_time, end_time, start_seconds, end_seconds,
              text, word_count, char_count, is_jaga_related, relevance_score, created_at
            ) VALUES
              ('aaaaaaaaaaa', '00:00:00', '00:00:20', 0, 20, 'o Jagiellonii', 2, 13, 1, 8, ?),
              ('aaaaaaaaaaa', '00:00:20', '00:00:40', 20, 40, 'inna liga', 2, 9, 0, 2, ?),
              ('ccccccccccc', '00:00:00', '00:00:20', 0, 20, 'transfer Legii', 2, 14, 0, 2, ?)
            """,
            (now, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    auth = ("jaga", "test-panel-pass-streams")
    with TestClient(pw.app) as client:
        # Insert after startup: worker marks leftover running jobs as interrupted.
        now2 = datetime.now(timezone.utc).isoformat()
        conn2 = sqlite3.connect(tmp_db)
        try:
            conn2.execute(
                """
                INSERT INTO workflow_jobs(
                  video_id, step, command, status, started_at, created_at
                ) VALUES ('bbbbbbbbbbb', 'subtitles', 'x', 'running', ?, ?)
                """,
                (now2, now2),
            )
            conn2.commit()
        finally:
            conn2.close()
        yield client, auth


def test_streams_jaga_only_filter(panel_client) -> None:
    client, auth = panel_client
    all_resp = client.get("/api/streams", auth=auth)
    assert all_resp.status_code == 200
    all_data = all_resp.json()
    assert all_data["total"] == 3

    jaga_resp = client.get("/api/streams", params={"jaga_only": "true"}, auth=auth)
    assert jaga_resp.status_code == 200
    data = jaga_resp.json()
    assert data["jaga_only"] is True
    assert data["total"] == 1
    assert data["items"][0]["video_id"] == "aaaaaaaaaaa"
    assert data["items"][0]["jaga_segments"] == 1


def test_streams_has_active_job_flag(panel_client) -> None:
    client, auth = panel_client
    resp = client.get("/api/streams", auth=auth)
    assert resp.status_code == 200
    by_id = {item["video_id"]: item for item in resp.json()["items"]}
    assert by_id["bbbbbbbbbbb"]["has_active_job"] is True
    assert by_id["aaaaaaaaaaa"]["has_active_job"] is False
