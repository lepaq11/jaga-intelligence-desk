#!/usr/bin/env python3
"""Tests for AI segment cleanup (qualification, validation, key_sentences, API)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from common import DB_PATH_ENV, create_test_database  # noqa: E402
from clean_segments import (  # noqa: E402
    clean_segments_for_video,
    ensure_segment_cleanups_table,
    filter_key_sentences,
    input_hash_for_text,
    process_segment_cleanup,
    segment_qualifies,
    upsert_cleanup,
    validate_cleanup_result,
)


class FakeProvider:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    def generate(self, prompt: str) -> str:
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


def _seed_video_with_segments(conn: sqlite3.Connection, texts: list[str]) -> str:
    now = datetime.now(timezone.utc).isoformat()
    vid = "cleanupvid1"
    conn.execute(
        "INSERT INTO videos(video_id, channel_name, title, url, transcript_status, source_kind) "
        "VALUES (?, 'Kanał Test', 'Tytuł test', 'https://youtube.com/watch?v=cleanupvid1', 'segmented', 'streams')",
        (vid,),
    )
    for i, text in enumerate(texts):
        conn.execute(
            """
            INSERT INTO transcript_segments(
                video_id, start_time, end_time, start_seconds, end_seconds, text,
                word_count, char_count, is_jaga_related, relevance_score,
                matched_terms, claims_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 8, ?, 'pending', ?)
            """,
            (
                vid,
                f"00:0{i}:00.000",
                f"00:0{i}:30.000",
                i * 60,
                i * 60 + 30,
                text,
                len(text.split()),
                len(text),
                json.dumps({"strong": ["Jagiellonia"], "weak": []}),
                now,
            ),
        )
    conn.commit()
    return vid


def test_qualification_one_mention_no_two_yes():
    one = "Mówili o transferze w lidze bez kontekstu."
    two = "Jagiellonia w Białymstoku gra jutro z Legią."
    assert segment_qualifies(one, min_mentions=2) is False
    assert segment_qualifies(two, min_mentions=2) is True


def test_validation_rejects_too_short():
    original = "Jagiellonia Białystok " * 20
    cleaned = "Jagiellonia"
    ok, reason = validate_cleanup_result(
        original_text=original, cleaned_text=cleaned, corrections=[]
    )
    assert ok is False
    assert reason.startswith("too_short")


def test_validation_rejects_missing_strong_jaga_term():
    original = "Jagiellonia gra w Białymstoku i szykuje transfer."
    cleaned = "Klub gra w mieście i szykuje transfer."
    ok, reason = validate_cleanup_result(
        original_text=original, cleaned_text=cleaned, corrections=[]
    )
    assert ok is False
    assert "missing_strong_term" in reason


def test_validation_rejects_invented_person():
    original = (
        "Jagiellonia myśli o nowym napastniku w zimowym oknie transferowym, "
        "ale to na razie tylko luźna rozmowa w studiu."
    )
    cleaned = (
        "Jagiellonia myśli o Kucharskim jako o nowym napastniku w zimowym oknie "
        "transferowym, ale to na razie tylko luźna rozmowa w studiu."
    )
    ok, reason = validate_cleanup_result(
        original_text=original, cleaned_text=cleaned, corrections=[]
    )
    assert ok is False
    assert "invented_person" in reason


def test_validation_rejects_correction_from_outside_original():
    original = "Jagiellonia i Białystok — temat dnia."
    cleaned = "Jagiellonia i Białystok — temat dnia."
    ok, reason = validate_cleanup_result(
        original_text=original,
        cleaned_text=cleaned,
        corrections=[{"from": "kuczarski", "to": "Kucharski"}],
    )
    assert ok is False
    assert "correction_from_not_in_original" in reason


def test_key_sentences_out_of_cleaned_rejected():
    cleaned = "Jagiellonia wygrała mecz. Transfer jest możliwy."
    kept = filter_key_sentences(
        ["Jagiellonia wygrała mecz.", "Całkiem inna treść spoza tekstu."],
        cleaned,
    )
    assert kept == ["Jagiellonia wygrała mecz."]


def test_key_sentences_paraphrase_rejected():
    cleaned = "Jagiellonia wygrała mecz w Białymstoku."
    kept = filter_key_sentences(
        ["Jaga wzięła trzy punkty w domu."],
        cleaned,
    )
    assert kept == []


def test_key_sentences_valid_kept():
    cleaned = (
        "Jagiellonia wygrała mecz. "
        "Kucharski mówił o budżecie. "
        "Transfer Latarnika jest plotką."
    )
    kept = filter_key_sentences(
        [
            "Jagiellonia wygrała mecz.",
            "Kucharski mówił o budżecie.",
            "Transfer Latarnika jest plotką.",
        ],
        cleaned,
    )
    assert len(kept) == 3


def test_process_saves_summary_and_cleaned(tmp_path, monkeypatch):
    db = create_test_database()
    monkeypatch.setenv(DB_PATH_ENV, str(db))
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_segment_cleanups_table(conn)
    original = (
        "no wiesz yyy jagiellonia w bialymstoku no i kuczarski mówił o budżecie klubu "
        "i o oknie transferowym w zimie to była plotka nie pewna informacja"
    )
    vid = _seed_video_with_segments(conn, [original])
    cleaned = (
        "Jagiellonia w Białymstoku. Kucharski mówił o budżecie klubu "
        "i o oknie transferowym w zimie — to była plotka, nie pewna informacja."
    )
    payload = {
        "cleaned_text": cleaned,
        "corrections": [{"from": "kuczarski", "to": "Kucharski"}],
        "key_sentences": [
            "Jagiellonia w Białymstoku.",
            "Kucharski mówił o budżecie klubu i o oknie transferowym w zimie — to była plotka, nie pewna informacja.",
        ],
    }
    provider = FakeProvider(payload)
    stats = clean_segments_for_video(
        conn,
        vid,
        provider=provider,
        config={
            "enabled": True,
            "min_mentions": 2,
            "model": "fake",
            "prompt_version": "1",
            "max_segments_per_stream": 10,
            "temperature": 0.2,
        },
    )
    assert stats["ok"] >= 1
    row = conn.execute(
        "SELECT cleaned_text, status, summary_status, key_sentences_json FROM segment_cleanups LIMIT 1"
    ).fetchone()
    assert row["status"] == "ok"
    assert row["cleaned_text"]
    assert row["summary_status"] == "ok"
    keys = json.loads(row["key_sentences_json"])
    assert len(keys) >= 1
    conn.close()


def test_failed_summary_keeps_cleaned(tmp_path, monkeypatch):
    original = (
        "Jagiellonia w Białymstoku gra jutro. Transfer to tylko plotka według komentatorów."
    )
    cleaned = (
        "Jagiellonia w Białymstoku gra jutro. Transfer to tylko plotka według komentatorów."
    )
    provider = FakeProvider(
        {
            "cleaned_text": cleaned,
            "corrections": [],
            "key_sentences": ["Sparafrazowane zdanie spoza cleaned_text całkowicie."],
        }
    )
    result = process_segment_cleanup(
        original_text=original,
        provider=provider,
        model="fake",
        prompt_version="1",
    )
    assert result["status"] == "ok"
    assert result["cleaned_text"] == cleaned
    assert result["summary_status"] == "failed_validation"
    assert result["key_sentences"] == []


def test_missing_api_key_skipped(monkeypatch):
    db = create_test_database()
    monkeypatch.setenv(DB_PATH_ENV, str(db))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_segment_cleanups_table(conn)
    text = "Jagiellonia w Białymstoku i kolejny transfer."
    vid = _seed_video_with_segments(conn, [text])
    stats = clean_segments_for_video(conn, vid, provider=None)
    assert stats["skipped"] is True
    assert "GEMINI_API_KEY" in str(stats["reason"])
    conn.close()


def test_rerun_same_hash_skips(monkeypatch):
    db = create_test_database()
    monkeypatch.setenv(DB_PATH_ENV, str(db))
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_segment_cleanups_table(conn)
    original = (
        "Jagiellonia w Białymstoku. Kucharski mówił o budżecie i oknie transferowym."
    )
    vid = _seed_video_with_segments(conn, [original])
    cleaned = original
    provider = FakeProvider(
        {
            "cleaned_text": cleaned,
            "corrections": [],
            "key_sentences": ["Jagiellonia w Białymstoku."],
        }
    )
    cfg = {
        "enabled": True,
        "min_mentions": 2,
        "model": "fake",
        "prompt_version": "1",
        "max_segments_per_stream": 10,
        "temperature": 0.2,
    }
    first = clean_segments_for_video(conn, vid, provider=provider, config=cfg)
    assert first["ok"] >= 1
    calls_after_first = provider.calls
    second = clean_segments_for_video(conn, vid, provider=provider, config=cfg)
    assert second["skipped_unchanged"] >= 1
    assert provider.calls == calls_after_first
    conn.close()


def test_api_segments_returns_cleaned_text(tmp_db, monkeypatch):
    pytest.importorskip("fastapi")
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("PANEL_USER", "jaga")
    monkeypatch.setenv("PANEL_PASS", "test-password-cleanup")
    monkeypatch.setenv("JAGA_DB_PATH", str(tmp_db))

    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    ensure_segment_cleanups_table(conn)
    original = "Jagiellonia w Białymstoku szykuje transfer zimowy."
    _seed_video_with_segments(conn, [original])
    sid = conn.execute("SELECT segment_id FROM transcript_segments LIMIT 1").fetchone()[0]
    upsert_cleanup(
        conn,
        segment_id=int(sid),
        cleaned_text="Jagiellonia w Białymstoku szykuje transfer zimowy.",
        corrections=[],
        key_sentences=["Jagiellonia w Białymstoku szykuje transfer zimowy."],
        model="fake",
        prompt_version="1",
        input_hash=input_hash_for_text(original),
        status="ok",
        summary_status="ok",
    )
    conn.commit()
    conn.close()

    import panel_web as pw

    importlib.reload(pw)
    auth = ("jaga", "test-password-cleanup")
    with TestClient(pw.app) as client:
        r = client.get(
            "/api/segments",
            params={"jaga_only": "false", "source_kind": "streams"},
            auth=auth,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["items"], data
        item = data["items"][0]
        assert item.get("cleaned_text")
        assert item.get("cleanup_status") == "ok"
        assert item.get("key_sentences")
