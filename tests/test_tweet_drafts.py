#!/usr/bin/env python3
"""Tests for social media tweet draft generator."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from generate_tweet_drafts import (
    generate_mock_tweets,
    clean_quote,
    ensure_uncertainty,
    make_firm
)
from common import create_test_database, DB_PATH_ENV

def test_quote_cleaning() -> None:
    assert clean_quote("yyy Siemieniec powiedział") == "Siemieniec powiedział"
    assert clean_quote("Siemieniec powiedział, eee, no i to tyle") == "Siemieniec powiedział, to tyle"
    assert clean_quote("") == ""

def test_firmness_and_uncertainty() -> None:
    assert "może" in ensure_uncertainty("Jagiellonia podpisze kontrakt") or "Według" in ensure_uncertainty("Jagiellonia podpisze kontrakt")
    assert "może" not in make_firm("Jagiellonia może podpisać kontrakt")
    assert "Według" not in make_firm("Według doniesień: klub ma nowego trenera")

def test_classification_journalist_quote_vs_transfer() -> None:
    # 1. Journalist quote talking about a transfer should be journalist_quote & transfer
    claim_data = {
        "claim_id": 1,
        "claim": "Tomasz Włodarczyk informuje o testach medycznych napastnika w Białymstoku",
        "quote": "Tomasz Włodarczyk z Meczyków podaje, że testy medyczne przejdzie nowy napastnik.",
        "topic": "transfer nowego napastnika",
        "claim_type": "rumor",
        "channel_name": "Meczyki"
    }
    res = generate_mock_tweets(claim_data)
    assert res["format_type"] == "journalist_quote"
    assert res["topic_type"] == "transfer"
    assert "rumor" in res["risk_flags"]

def test_official_prefix() -> None:
    claim_data = {
        "claim_id": 2,
        "claim": "Jagiellonia ogłosiła transfer nowego pomocnika",
        "quote": "Klub zakontraktował zawodnika.",
        "topic": "transfery",
        "claim_type": "official"
    }
    res = generate_mock_tweets(claim_data)
    assert res["format_type"] == "official"
    assert "OFICJALNIE" in res["primary"]
    assert "OFICJALNIE" in res["short"]
    assert "OFICJALNIE" in res["punchy"]

def test_update_prefix() -> None:
    claim_data = {
        "claim_id": 3,
        "claim": "Update w sprawie rozmów transferowych z napastnikiem.",
        "quote": "Rozmowy są kontynuowane.",
        "topic": "transfery",
        "claim_type": "news"
    }
    res = generate_mock_tweets(claim_data)
    assert res["format_type"] == "update"
    assert "UPDATE" in res["primary"]

def test_rumor_speculation_markers() -> None:
    claim_data = {
        "claim_id": 4,
        "claim": "Jagiellonia rozważa zatrudnienie nowego trenera",
        "quote": "Są takie plotki w kuluarach.",
        "topic": "nowy trener",
        "claim_type": "rumor"
    }
    res = generate_mock_tweets(claim_data)
    assert "rumor" in res["risk_flags"]
    
    claim_data_firm = {
        "claim_id": 5,
        "claim": "Siemieniec odejdzie z klubu.",
        "quote": "Tak słyszałem w kuluarach.",
        "topic": "odejście trenera",
        "claim_type": "rumor"
    }
    res2 = generate_mock_tweets(claim_data_firm)
    assert any(m in res2["primary"].lower() for m in ["według", "ma ", "może", "jest rozważany", "prawdopodob", "spekulac", "doniesien"])

def test_max_chars_limits() -> None:
    long_text = "A" * 300
    claim_data = {
        "claim_id": 6,
        "claim": long_text,
        "quote": "Krótki cytat",
        "topic": "test",
        "claim_type": "news"
    }
    res = generate_mock_tweets(claim_data, max_chars=100)
    assert len(res["primary"]) <= 100
    assert len(res["short"]) <= 100
    assert len(res["punchy"]) <= 100

def test_no_hallucinations_mock() -> None:
    claim_data = {
        "claim_id": 7,
        "claim": "Jagiellonia szuka pomocnika.",
        "quote": "",
        "topic": "transfery",
        "claim_type": "news"
    }
    res = generate_mock_tweets(claim_data)
    assert "Messi" not in res["primary"]
    assert "Real Madryt" not in res["primary"]

def test_cli_integration(tmp_db: Path) -> None:
    """CLI mock provider via subprocess — uses JAGA_DB_PATH, no network/API key."""
    conn = sqlite3.connect(tmp_db)

    conn.execute(
        "INSERT INTO videos(video_id, title, status) VALUES ('vid123', 'Tytuł', 'processed')"
    )
    conn.execute(
        """
        INSERT INTO transcript_claims (
            claim_id, segment_id, video_id, claim, quote, topic, claim_type,
            channel_name, video_title, video_url, start_time, end_time,
            start_seconds, end_seconds, created_at
        ) VALUES (
            123, 1, 'vid123', 'Siemieniec zadowolony z obozu przygotowawczego',
            'Jestem bardzo zadowolony', 'obóz', 'news', 'JagaUpdates',
            'Wideo', 'https://youtube', '00:01:00', '00:02:00', 60.0, 120.0, '2026-06-18'
        )
        """
    )
    conn.commit()
    conn.close()

    env = os.environ.copy()
    env[DB_PATH_ENV] = str(tmp_db)
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "generate_tweet_drafts.py"),
        "--claim-id",
        "123",
        "--provider",
        "mock",
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, cwd=str(ROOT))

    assert res.returncode == 0, f"CLI execution failed with stderr: {res.stderr}"
    data = json.loads(res.stdout)
    assert data["claim_id"] == 123
    assert data["topic_type"] == "schedule"


def test_person_role_grounding() -> None:
    from generate_tweet_drafts import validate_and_sanitize_drafts
    
    # 1. Świerczewski must not be labeled as owner of Jagiellonia
    claim_data = {
        "claim": "Świerczewski rozmawiał z Radosławem Kucharskim",
        "quote": "Michał Świerczewski rozmawiał z Radosławem Kucharskim.",
        "topic": "rozmowy"
    }
    # Draft with invalid owner role + valid current director whitelist
    draft = {
        "primary": "Właściciel Jagiellonii Michał Świerczewski kusił Kucharskiego.",
        "short": "Michał Świerczewski rozmawiał z dyrektorem Jagiellonii Radosławem Kucharskim.",
        "punchy": "Właściciel Jagiellonii, Michał Świerczewski, rozmawiał z Kucharskim.",
        "risk_flags": []
    }
    
    res = validate_and_sanitize_drafts(draft, claim_data)
    
    # Validation must flag it and strip the invalid role
    assert "unsupported_role_attribution" in res["risk_flags"]
    assert "Właściciel Jagiellonii" not in res["primary"]
    assert "właściciel Jagiellonii" not in res["punchy"]
    # Current director (people.yaml) may keep whitelisted role
    assert "dyrektorem Jagiellonii" in res["short"]

    # Former director Masłowski must never keep „dyrektor Jagiellonii”
    former_draft = {
        "primary": "Dyrektor Jagiellonii Łukasz Masłowski wraca do tematu.",
        "short": "Łukasz Masłowski.",
        "punchy": "Masłowski.",
        "risk_flags": [],
    }
    former_claim = {
        "claim": "Masłowski komentuje Widzew",
        "quote": "Łukasz Masłowski mówił o Widzewie.",
        "topic": "Widzew",
    }
    former_res = validate_and_sanitize_drafts(former_draft, former_claim)
    assert "dyrektor Jagiellonii" not in former_res["primary"].lower()
    assert "dyrektorem jagiellonii" not in former_res["primary"].lower()

    # Shared bare surname „Kucharski” must not keep a club role
    bare_claim = {
        "claim": "Kucharski potwierdził rozmowy",
        "quote": "Kucharski potwierdził rozmowy",
        "topic": "transfery",
    }
    bare_draft = {
        "primary": "Dyrektor sportowy Jagiellonii Kucharski potwierdził rozmowy.",
        "short": "Zawodnik Jagiellonii Kucharski potwierdził rozmowy.",
        "punchy": "Kucharski potwierdził rozmowy.",
        "risk_flags": [],
    }
    bare_res = validate_and_sanitize_drafts(bare_draft, bare_claim)
    for field in ("primary", "short", "punchy"):
        low = bare_res[field].lower()
        assert "dyrektor" not in low, bare_res[field]
        assert "zawodnik" not in low, bare_res[field]
        assert "kucharski" in low

    # Full name in quote may keep the current director role
    full_claim = {
        "claim": "Radosław Kucharski potwierdził rozmowy",
        "quote": "Radosław Kucharski potwierdził",
        "topic": "transfery",
    }
    full_draft = {
        "primary": "Dyrektor sportowy Jagiellonii Radosław Kucharski potwierdził rozmowy.",
        "short": "Radosław Kucharski potwierdził.",
        "punchy": "Radosław Kucharski.",
        "risk_flags": [],
    }
    full_res = validate_and_sanitize_drafts(full_draft, full_claim)
    assert "dyrektor sportowy jagiellonii" in full_res["primary"].lower()
    
    # 2. Speculation/rumor check: must keep uncertainty markers
    speculation_claim = {
        "claim": "Jagiellonia szuka pomocnika.",
        "quote": "",
        "topic": "transfery",
        "claim_type": "rumor"
    }
    mock_res = generate_mock_tweets(speculation_claim)
    assert any(m in mock_res["primary"].lower() for m in ["według", "ma ", "może", "jest rozważany", "prawdopodob", "spekulac", "doniesien"])


if __name__ == "__main__":
    test_quote_cleaning()
    test_firmness_and_uncertainty()
    test_classification_journalist_quote_vs_transfer()
    test_official_prefix()
    test_update_prefix()
    test_rumor_speculation_markers()
    test_max_chars_limits()
    test_no_hallucinations_mock()
    test_person_role_grounding()
    _db = create_test_database()
    os.environ[DB_PATH_ENV] = str(_db)
    try:
        test_cli_integration(_db)
    finally:
        if _db.exists():
            _db.unlink()
    print("ALL tweet draft tests passed successfully!")
