#!/usr/bin/env python3
"""Tests for daily digest „Co mówiono o Jadze” (mocked Gemini, temp DB)."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from build_digest import (  # noqa: E402
    build_digest_for_date,
    load_digest_config,
    validate_topics_assignment,
)


class FakeProvider:
    def __init__(self, payload: dict | None = None, *, error: Exception | None = None):
        self.payload = payload
        self.error = error
        self.calls = 0
        self.last_prompt = ""

    def generate(self, prompt: str) -> str:
        self.calls += 1
        self.last_prompt = prompt
        if self.error:
            raise self.error
        return json.dumps(self.payload, ensure_ascii=False)


def _cfg(**overrides):
    base = load_digest_config()
    base.update(overrides)
    return base


def _seed_stream(
    conn: sqlite3.Connection,
    *,
    video_id: str,
    upload_ymd: str,
    channel: str = "Kanał A",
    title: str | None = None,
    key_sentences: list[str] | None = None,
    cleanup: bool = True,
    segment_created_at: str | None = None,
    cleanup_created_at: str | None = None,
) -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    seg_at = segment_created_at or now
    cu_at = cleanup_created_at or now
    title = title or f"Stream {video_id}"
    conn.execute(
        """
        INSERT INTO videos(
            video_id, channel_name, title, url, transcript_status,
            source_kind, upload_date
        ) VALUES (?, ?, ?, ?, 'segmented', 'streams', ?)
        """,
        (video_id, channel, title, f"https://youtube.com/watch?v={video_id}", upload_ymd),
    )
    text = (
        "Jagiellonia Białystok gra bardzo dobrze w lidze i transfery są blisko. "
        "Trener chwali zespół."
    )
    conn.execute(
        """
        INSERT INTO transcript_segments(
            video_id, start_time, end_time, start_seconds, end_seconds, text,
            word_count, char_count, is_jaga_related, relevance_score,
            matched_terms, claims_status, created_at
        ) VALUES (?, '00:01:00.000', '00:01:30.000', 60, 90, ?, ?, ?, 1, 8, ?, 'pending', ?)
        """,
        (
            video_id,
            text,
            len(text.split()),
            len(text),
            json.dumps({"strong": ["Jagiellonia"], "weak": []}),
            seg_at,
        ),
    )
    sid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    if cleanup:
        keys = key_sentences or [f"Jagiellonia — kluczowy wątek ze streamu {video_id}."]
        conn.execute(
            """
            INSERT INTO segment_cleanups(
                segment_id, cleaned_text, corrections_json, key_sentences_json,
                model, prompt_version, input_hash, status, summary_status,
                attempts, created_at
            ) VALUES (?, ?, '[]', ?, 'fake', '1', 'h', 'ok', 'ok', 1, ?)
            """,
            (sid, text, json.dumps(keys, ensure_ascii=False), cu_at),
        )
    conn.commit()
    return sid


def test_insufficient_two_materials_no_ai(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    day = date(2026, 3, 10)
    ymd = day.strftime("%Y%m%d")
    _seed_stream(conn, video_id="vidAA11111", upload_ymd=ymd, channel="A")
    _seed_stream(conn, video_id="vidBB22222", upload_ymd=ymd, channel="B")
    provider = FakeProvider({"topics": [{"title": "Nie powinno", "sentence_ids": ["t0_1"]}]})
    result = build_digest_for_date(
        conn, day, force=True, provider=provider, config=_cfg(min_materials=3)
    )
    assert result["status"] == "insufficient"
    assert result["materials_count"] == 2
    assert result["content"]["message"] == "2/3"
    assert provider.calls == 0
    row = conn.execute(
        "SELECT status, materials_count FROM digests WHERE digest_date = ?",
        (day.isoformat(),),
    ).fetchone()
    assert row["status"] == "insufficient"
    assert row["materials_count"] == 2
    conn.close()


def test_three_materials_ok_with_topics(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    day = date(2026, 3, 11)
    ymd = day.strftime("%Y%m%d")
    for i, ch in enumerate(["Alpha", "Beta", "Gamma"]):
        _seed_stream(
            conn,
            video_id=f"okvid{i}xxxx",
            upload_ymd=ymd,
            channel=ch,
            key_sentences=[f"Zdanie o Jadze z kanału {ch}."],
        )
    # Collect ids after build without AI first via dry path — call with provider
    # that assigns first sentence only; orphans → Inne.
    provider = FakeProvider(
        {
            "topics": [
                {"title": "Transfery zimy", "sentence_ids": ["t0_1"]},
                {"title": "Forma zespołu", "sentence_ids": ["t1_1"]},
            ]
        }
    )
    result = build_digest_for_date(
        conn, day, force=True, provider=provider, config=_cfg(min_materials=3)
    )
    assert result["status"] == "ok"
    assert provider.calls == 1
    assert result["materials_count"] == 3
    titles = [t["title"] for t in result["content"]["topics"]]
    assert "Transfery zimy" in titles
    assert "Forma zespołu" in titles
    assert "Inne" in titles
    sentence_total = sum(len(t["sentences"]) for t in result["content"]["topics"])
    assert sentence_total == 3
    conn.close()


def test_invalid_ids_and_duplicates_go_to_inne(tmp_db: Path):
    valid = {"a1", "a2", "a3", "a4"}
    topics, orphans = validate_topics_assignment(
        [
            {"title": "Temat A", "sentence_ids": ["a1", "ghost", "a1"]},
            {"title": "Temat B", "sentence_ids": ["a1", "a2"]},
            {
                "title": "Jeden dwa trzy cztery pięć sześć siedem",
                "sentence_ids": ["a3"],
            },
        ],
        valid,
        max_topics=6,
        max_title_words=6,
    )
    assert topics[0]["sentence_ids"] == ["a1"]
    assert topics[1]["sentence_ids"] == ["a2"]
    assert topics[2]["sentence_ids"] == ["a3"]
    assert topics[2]["title"] == "Jeden dwa trzy cztery pięć sześć"
    assert orphans == {"a4"}


def test_ai_error_ok_fallback(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    day = date(2026, 3, 12)
    ymd = day.strftime("%Y%m%d")
    for i in range(3):
        _seed_stream(conn, video_id=f"fbvid{i}xxxx", upload_ymd=ymd, channel=f"Ch{i}")
    provider = FakeProvider(error=RuntimeError("quota exceeded"))
    result = build_digest_for_date(
        conn, day, force=True, provider=provider, config=_cfg(min_materials=3)
    )
    assert result["status"] == "ok_fallback"
    assert provider.calls == 1
    assert result["content"]["topics"]
    assert result["model"] is None
    conn.close()


def test_late_yesterday_section_not_in_threshold(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    today = date(2026, 3, 13)
    yesterday = today - timedelta(days=1)
    y_ymd = yesterday.strftime("%Y%m%d")
    t_ymd = today.strftime("%Y%m%d")

    # Yesterday digest created early evening
    digest_created = "2026-03-12T22:00:00Z"
    conn.execute(
        """
        INSERT INTO digests(digest_date, status, materials_count, content_json, model, created_at)
        VALUES (?, 'ok', 3, ?, NULL, ?)
        """,
        (
            yesterday.isoformat(),
            json.dumps({"materials": [], "topics": []}),
            digest_created,
        ),
    )
    # Late stream from yesterday processed after digest
    _seed_stream(
        conn,
        video_id="latevidxxxx",
        upload_ymd=y_ymd,
        channel="Późny Live",
        segment_created_at="2026-03-12T23:30:00Z",
        cleanup_created_at="2026-03-12T23:31:00Z",
    )
    # Only 2 today materials — insufficient for today threshold, but late still attached
    _seed_stream(conn, video_id="tod1xxxxxxx", upload_ymd=t_ymd, channel="D1")
    _seed_stream(conn, video_id="tod2xxxxxxx", upload_ymd=t_ymd, channel="D2")

    provider = FakeProvider({"topics": []})
    result = build_digest_for_date(
        conn, today, force=True, provider=provider, config=_cfg(min_materials=3, run_time="23:00")
    )
    assert result["status"] == "insufficient"
    assert result["materials_count"] == 2
    assert provider.calls == 0
    assert result["content"]["late_section_title"] == "Dopisane po 23:00 (wczoraj)"
    late_on_insuff = {
        s["video_id"]
        for t in result["content"]["late_topics"]
        for s in t["sentences"]
    }
    assert "latevidxxxx" in late_on_insuff

    # With 3 today materials, late section remains and does not inflate count
    _seed_stream(conn, video_id="tod3xxxxxxx", upload_ymd=t_ymd, channel="D3")
    provider2 = FakeProvider(
        {"topics": [{"title": "Dziś", "sentence_ids": ["t0_1", "t1_1", "t2_1"]}]}
    )
    result2 = build_digest_for_date(
        conn, today, force=True, provider=provider2, config=_cfg(min_materials=3, run_time="23:00")
    )
    assert result2["status"] == "ok"
    assert result2["materials_count"] == 3
    assert result2["content"]["late_section_title"] == "Dopisane po 23:00 (wczoraj)"
    late_topics = result2["content"]["late_topics"]
    assert late_topics
    late_vids = {
        s["video_id"] for t in late_topics for s in t["sentences"]
    }
    assert "latevidxxxx" in late_vids
    conn.close()


def test_rerun_without_force_skips(tmp_db: Path):
    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    day = date(2026, 3, 14)
    ymd = day.strftime("%Y%m%d")
    for i in range(3):
        _seed_stream(conn, video_id=f"skvid{i}xxxx", upload_ymd=ymd)
    provider = FakeProvider(
        {"topics": [{"title": "Jeden", "sentence_ids": ["t0_1", "t1_1", "t2_1"]}]}
    )
    first = build_digest_for_date(
        conn, day, force=False, provider=provider, config=_cfg(min_materials=3)
    )
    assert first["status"] == "ok"
    assert provider.calls == 1
    second = build_digest_for_date(
        conn, day, force=False, provider=provider, config=_cfg(min_materials=3)
    )
    assert second.get("skipped") is True
    assert provider.calls == 1
    third = build_digest_for_date(
        conn, day, force=True, provider=provider, config=_cfg(min_materials=3)
    )
    assert third.get("skipped") is not True
    assert provider.calls == 2
    conn.close()


def test_ui_hours_come_from_digest_config(tmp_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cfg_path = tmp_path / "digest.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "min_materials": 3,
                "run_time": "23:15",
                "scan_times": ["19:30", "21:45"],
                "timezone": "Europe/Warsaw",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("build_digest.DIGEST_CONFIG_PATH", cfg_path)
    cfg = load_digest_config()
    assert cfg["run_time"] == "23:15"
    assert cfg["scan_times"] == ["19:30", "21:45"]

    pytest.importorskip("fastapi")
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("PANEL_USER", "jaga")
    monkeypatch.setenv("PANEL_PASS", "test-password-digest")
    monkeypatch.setenv("JAGA_DB_PATH", str(tmp_db))
    import panel_web as pw

    importlib.reload(pw)
    # Ensure panel's import of build_digest sees patched path
    import build_digest as bd

    monkeypatch.setattr(bd, "DIGEST_CONFIG_PATH", cfg_path)
    auth = ("jaga", "test-password-digest")
    with TestClient(pw.app) as client:
        r = client.get("/api/digest/config", auth=auth)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["run_time"] == "23:15"
        assert data["scan_times"] == ["19:30", "21:45"]
        assert "23:15" in json.dumps(data)
        assert "19:30" in json.dumps(data)
