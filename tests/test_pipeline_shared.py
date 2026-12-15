#!/usr/bin/env python3
"""Shared pipeline: step parity, locks, retries, workflow_jobs from timer path."""
from __future__ import annotations

import importlib
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import pipeline as stream_pipeline  # noqa: E402


def test_panel_and_scan_share_step_list():
    """Panel and scan must use the same STREAM_PIPELINE_STEPS / commands."""
    vid = "abcDEF12345"
    from_shared = stream_pipeline.stream_pipeline_commands(vid)
    assert [s for s, _ in from_shared] == ["subtitles", "parsed", "segmented", "cleanup"]
    # Scripts and args come only from STREAM_PIPELINE_STEPS
    rebuilt = []
    for step, script, tmpls in stream_pipeline.STREAM_PIPELINE_STEPS:
        args = tuple(a.format(video_id=vid) for a in tmpls)
        rebuilt.append((step, stream_pipeline.script_cmd(script, *args)))
    assert from_shared == rebuilt
    # Segment flags stay in one place
    seg_cmd = dict(from_shared)["segmented"]
    assert "--only-matching-cues" in seg_cmd
    assert "--fast-cleanup" in seg_cmd


def test_exhausted_retries_not_selected(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc).isoformat()
    today = "20260315"
    conn.execute(
        """
        INSERT INTO videos(
          video_id, title, channel_name, url, upload_date, source_kind,
          transcript_status, discovered_at, process_attempts
        ) VALUES
          ('errvid00001', 'Fail', 'A', 'https://youtu.be/errvid00001', ?, 'streams',
           'download_error', ?, 3),
          ('okvid000002', 'Fresh', 'B', 'https://youtu.be/okvid000002', ?, 'streams',
           'not_started', ?, 0)
        """,
        (today, now, today, now),
    )
    conn.commit()
    ids = stream_pipeline.select_unprocessed_stream_ids(
        conn, limit=25, max_retries=3, today_ymd=today, yesterday_ymd="20260314"
    )
    assert "errvid00001" not in ids
    assert "okvid000002" in ids
    conn.close()


def test_priority_today_yesterday_first(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc).isoformat()
    today, yday, old = "20260315", "20260314", "20260301"
    for vid, ymd in (
        ("oldstream01", old),
        ("todaystrm1", today),
        ("ydaystrm01", yday),
    ):
        conn.execute(
            """
            INSERT INTO videos(
              video_id, title, channel_name, url, upload_date, source_kind,
              transcript_status, discovered_at, process_attempts
            ) VALUES (?, ?, 'Ch', 'https://youtu.be/' || ?, ?, 'streams',
                      'not_started', ?, 0)
            """,
            (vid, vid, vid, ymd, now),
        )
    conn.commit()
    ids = stream_pipeline.select_unprocessed_stream_ids(
        conn, limit=25, max_retries=3, today_ymd=today, yesterday_ymd=yday
    )
    assert ids[0] in {"todaystrm1", "ydaystrm01"}
    assert ids[1] in {"todaystrm1", "ydaystrm01"}
    assert ids[2] == "oldstream01"
    conn.close()


def _hold_lock_subprocess(tmp_db: Path, video_id: str) -> subprocess.Popen:
    code = f"""
import os, sys, time
os.environ["JAGA_DB_PATH"] = {str(tmp_db)!r}
sys.path.insert(0, {str(ROOT / "scripts")!r})
from pipeline import try_acquire_video_lock
lock = try_acquire_video_lock({video_id!r})
assert lock is not None, "failed to acquire"
print("LOCKED", flush=True)
time.sleep(60)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Wait until child reports lock held
    deadline = time.time() + 5
    while time.time() < deadline:
        line = proc.stdout.readline() if proc.stdout else ""
        if "LOCKED" in (line or ""):
            break
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(f"lock holder exited early: {err}")
        time.sleep(0.05)
    else:
        proc.kill()
        raise AssertionError("lock holder did not signal LOCKED")
    return proc


def test_timer_skips_when_lock_held(tmp_db: Path):
    os.environ["JAGA_DB_PATH"] = str(tmp_db)
    vid = "lockvid0001"
    conn = sqlite3.connect(tmp_db)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO videos(
          video_id, title, channel_name, url, upload_date, source_kind,
          transcript_status, discovered_at
        ) VALUES (?, 'L', 'C', 'https://youtu.be/' || ?, '20260315', 'streams',
                  'not_started', ?)
        """,
        (vid, vid, now),
    )
    conn.commit()
    conn.close()

    holder = _hold_lock_subprocess(tmp_db, vid)
    try:
        outcome, jobs = stream_pipeline.process_one_stream(
            vid, acquire_lock=True, env={"JAGA_DB_PATH": str(tmp_db), **dict(os.environ)}
        )
        assert outcome == "skipped_locked"
        assert jobs == []
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_panel_409_when_lock_held(tmp_db: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANEL_USER", "jaga")
    monkeypatch.setenv("PANEL_PASS", "test-lock-pass-xxxx")
    monkeypatch.setenv("JAGA_DB_PATH", str(tmp_db))
    vid = "bbbbbbbbbbb"
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(tmp_db)
    conn.execute(
        """
        INSERT INTO videos(
          video_id, title, channel_name, url, upload_date, source_kind,
          transcript_status, discovered_at
        ) VALUES (?, 'Plain', 'W', 'https://youtu.be/' || ?, '20261213', 'streams',
                  'not_started', ?)
        """,
        (vid, vid, now),
    )
    conn.commit()
    conn.close()

    import panel_web as pw

    importlib.reload(pw)
    with pw._active_process_lock:
        pw._active_process_streams.clear()
        pw._held_video_locks.clear()
    pw.ensure_workflow_jobs_table()

    holder = _hold_lock_subprocess(tmp_db, vid)
    auth = ("jaga", "test-lock-pass-xxxx")
    try:
        with TestClient(pw.app) as client:
            r = client.post(
                "/api/workflow/process-stream",
                json={"video_id": vid},
                auth=auth,
            )
            assert r.status_code == 409, r.text
            streams = client.get("/api/streams", auth=auth).json()
            by_id = {item["video_id"]: item for item in streams["items"]}
            assert by_id[vid]["has_active_job"] is True
            assert by_id[vid]["active_state"] == "running"
    finally:
        holder.kill()
        holder.wait(timeout=5)
        with pw._active_process_lock:
            pw._active_process_streams.clear()
            for lock in list(pw._held_video_locks.values()):
                lock.release()
            pw._held_video_locks.clear()


def test_timer_path_writes_workflow_jobs(tmp_db: Path, monkeypatch: pytest.MonkeyPatch):
    os.environ["JAGA_DB_PATH"] = str(tmp_db)
    vid = "jobvid00001"
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO videos(
          video_id, title, channel_name, url, upload_date, source_kind,
          transcript_status, discovered_at
        ) VALUES (?, 'J', 'C', 'https://youtu.be/' || ?, '20260315', 'streams',
                  'not_started', ?)
        """,
        (vid, vid, now),
    )
    conn.commit()
    conn.close()

    calls: list[tuple[str, str]] = []

    def fake_run(video_id, step, cmd, **kwargs):
        calls.append((video_id, step))
        jid = stream_pipeline.create_workflow_job(video_id, step, " ".join(cmd))
        status = "success"
        stream_pipeline.finish_workflow_job(
            jid, status=status, return_code=0, stdout="{}", stderr=""
        )
        return jid, status

    monkeypatch.setattr(stream_pipeline, "run_one_workflow_step", fake_run)
    outcome, job_ids = stream_pipeline.process_one_stream(vid, acquire_lock=True)
    assert outcome == "ok"
    assert len(job_ids) == 4
    assert [s for _, s in calls] == ["subtitles", "parsed", "segmented", "cleanup"]

    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT step, status FROM workflow_jobs WHERE video_id = ? ORDER BY job_id",
        (vid,),
    ).fetchall()
    conn.close()
    assert [r["step"] for r in rows] == ["subtitles", "parsed", "segmented", "cleanup"]
    assert all(r["status"] == "success" for r in rows)
