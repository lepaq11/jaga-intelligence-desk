"""API tests for panel /api/streams and process_stream active tracking."""
from __future__ import annotations

import importlib
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def panel_mod(tmp_db: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANEL_USER", "jaga")
    monkeypatch.setenv("PANEL_PASS", "test-panel-pass-streams")
    monkeypatch.setenv("JAGA_DB_PATH", str(tmp_db))
    import panel_web as pw

    importlib.reload(pw)
    with pw._active_process_lock:
        pw._active_process_streams.clear()
        for _lock in list(getattr(pw, "_held_video_locks", {}).values()):
            try:
                _lock.release()
            except Exception:
                pass
        getattr(pw, "_held_video_locks", {}).clear()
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
        yield pw, client, auth
    with pw._active_process_lock:
        pw._active_process_streams.clear()
        for _lock in list(getattr(pw, "_held_video_locks", {}).values()):
            try:
                _lock.release()
            except Exception:
                pass
        getattr(pw, "_held_video_locks", {}).clear()


def test_streams_jaga_only_filter(panel_mod) -> None:
    _pw, client, auth = panel_mod
    all_resp = client.get("/api/streams", auth=auth)
    assert all_resp.status_code == 200
    assert all_resp.json()["total"] == 3

    jaga_resp = client.get("/api/streams", params={"jaga_only": "true"}, auth=auth)
    assert jaga_resp.status_code == 200
    data = jaga_resp.json()
    assert data["jaga_only"] is True
    assert data["total"] == 1
    assert data["items"][0]["video_id"] == "aaaaaaaaaaa"
    assert data["items"][0]["jaga_segments"] == 1


def test_process_stream_duplicate_returns_409(panel_mod, monkeypatch: pytest.MonkeyPatch) -> None:
    pw, client, auth = panel_mod
    started = threading.Event()
    release = threading.Event()

    def fake_pipeline(video_id: str) -> None:
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(pw, "_process_pipeline_steps_for_video", fake_pipeline)

    r1 = client.post(
        "/api/workflow/process-stream",
        json={"video_id": "bbbbbbbbbbb"},
        auth=auth,
    )
    assert r1.status_code == 202

    # Immediately after enqueue (before or while running) duplicate must 409.
    r2 = client.post(
        "/api/workflow/process-stream",
        json={"video_id": "bbbbbbbbbbb"},
        auth=auth,
    )
    assert r2.status_code == 409
    assert "kolejce" in (r2.json().get("error") or "").lower() or "toku" in (
        r2.json().get("error") or ""
    ).lower()

    streams = client.get("/api/streams", auth=auth).json()
    by_id = {item["video_id"]: item for item in streams["items"]}
    assert by_id["bbbbbbbbbbb"]["has_active_job"] is True
    assert by_id["bbbbbbbbbbb"]["active_state"] in ("queued", "running")

    jobs = client.get("/api/workflow/jobs", auth=auth).json()
    active_ids = {e["video_id"]: e["state"] for e in jobs.get("active_video_ids") or []}
    assert "bbbbbbbbbbb" in active_ids
    assert active_ids["bbbbbbbbbbb"] in ("queued", "running")

    assert started.wait(timeout=3)
    release.set()
    # Wait until active registry clears after full pipeline returns.
    deadline = time.time() + 3
    while time.time() < deadline:
        if pw._active_process_get("bbbbbbbbbbb") is None:
            break
        time.sleep(0.05)
    assert pw._active_process_get("bbbbbbbbbbb") is None

    streams_after = client.get("/api/streams", auth=auth).json()
    by_id_after = {item["video_id"]: item for item in streams_after["items"]}
    assert by_id_after["bbbbbbbbbbb"]["has_active_job"] is False
    assert by_id_after["bbbbbbbbbbb"]["active_state"] is None


def test_streams_has_active_job_for_queued(panel_mod, monkeypatch: pytest.MonkeyPatch) -> None:
    pw, client, auth = panel_mod
    gate = threading.Event()

    def blocked_pipeline(video_id: str) -> None:
        gate.wait(timeout=5)

    monkeypatch.setattr(pw, "_process_pipeline_steps_for_video", blocked_pipeline)

    # Mark queued without waiting for worker to pick up: call try_queue + inspect API.
    assert pw._active_process_try_queue("bbbbbbbbbbb") is True
    streams = client.get("/api/streams", auth=auth).json()
    by_id = {item["video_id"]: item for item in streams["items"]}
    assert by_id["bbbbbbbbbbb"]["has_active_job"] is True
    assert by_id["bbbbbbbbbbb"]["active_state"] == "queued"
    assert by_id["aaaaaaaaaaa"]["has_active_job"] is False
    assert by_id["aaaaaaaaaaa"]["active_state"] is None

    jobs = client.get("/api/workflow/jobs", auth=auth).json()
    active = {e["video_id"]: e["state"] for e in jobs.get("active_video_ids") or []}
    assert active.get("bbbbbbbbbbb") == "queued"

    pw._active_process_clear("bbbbbbbbbbb")
    gate.set()
