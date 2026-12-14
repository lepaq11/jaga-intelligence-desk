#!/usr/bin/env python3
"""Tests for panel_web matched_terms parsing (dict / list / string)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from panel_web import (  # noqa: E402
    _term_search_needles,
    estimate_hit_seconds,
    find_first_term_span,
    find_term_spans,
    fold_polish,
    fmt_range_label,
    parse_matched_terms,
    parse_terms,
    term_highlights_text,
)


def test_parse_matched_terms_dict_json() -> None:
    raw = json.dumps(
        {
            "strong": ["Jagiellonia", "Masłowski"],
            "weak": ["transfer"],
            "reason": "strong club + person",
        },
        ensure_ascii=False,
    )
    got = parse_matched_terms(raw)
    assert got["strong_terms"] == ["Jagiellonia", "Masłowski"]
    assert got["weak_terms"] == ["transfer"]
    assert got["match_reason"] == "strong club + person"
    assert got["matched_terms"] == ["Jagiellonia", "Masłowski", "transfer"]


def test_parse_matched_terms_dict_object() -> None:
    got = parse_matched_terms(
        {"strong": ["Jaga"], "weak": [], "reason": "club nickname"}
    )
    assert got["strong_terms"] == ["Jaga"]
    assert got["weak_terms"] == []
    assert got["match_reason"] == "club nickname"


def test_parse_matched_terms_legacy_list() -> None:
    raw = json.dumps(["Jagiellonia", "Siemieniec"], ensure_ascii=False)
    got = parse_matched_terms(raw)
    assert got["strong_terms"] == ["Jagiellonia", "Siemieniec"]
    assert got["weak_terms"] == []
    assert got["match_reason"] == ""
    assert parse_terms(raw) == ["Jagiellonia", "Siemieniec"]


def test_parse_matched_terms_legacy_comma_string() -> None:
    got = parse_matched_terms("Jagiellonia, Masłowski, transfer")
    assert got["strong_terms"] == ["Jagiellonia", "Masłowski", "transfer"]
    assert got["weak_terms"] == []
    assert got["match_reason"] == ""
    assert "reason" not in " ".join(got["matched_terms"]).lower()


def test_parse_matched_terms_rejects_raw_dict_as_csv_chips() -> None:
    """Regression: JSON dict must not be split on commas into junk chips."""
    raw = '{"strong": ["Jagiellonia"], "weak": ["transfer"], "reason": "hit"}'
    got = parse_matched_terms(raw)
    flat = got["matched_terms"]
    assert '{"strong"' not in flat
    assert "reason" not in flat
    assert flat == ["Jagiellonia", "transfer"]


def test_fold_polish_and_first_span() -> None:
    text = "Rozmowa o Jagiellonii Białystok i Masłowskim."
    assert fold_polish("ł") == "l"
    assert "maslowskim" in fold_polish(text)
    span = find_first_term_span(text, ["Jagiellonia"])
    assert span is not None
    assert "jagiellonii" == fold_polish(text[span[0] : span[1]])
    span2 = find_first_term_span(text, ["Masłowski"])
    assert span2 is not None
    assert "maslowskim" == fold_polish(text[span2[0] : span2[1]])


def test_term_needles_do_not_over_stem() -> None:
    needles = _term_search_needles("prezes")
    assert needles == ["prezes"]
    needles2 = _term_search_needles("budżet")
    assert fold_polish("budżet") in needles2
    assert all(n == fold_polish("budżet") or len(n) >= 6 for n in needles2)
    # Long terms may strip 1–2 chars but stay ≥ 6.
    jaga = _term_search_needles("Jagiellonia")
    assert "jagiellonia" in jaga
    assert "jagiellon" in jaga
    assert all(len(n) >= 6 for n in jaga)


def test_highlight_rejects_false_friends() -> None:
    assert find_term_spans("Wystąpił prezydent na konferencji.", ["prezes"]) == []
    assert term_highlights_text("Wystąpił prezydent na konferencji.", ["prezes"]) == ""
    assert find_term_spans("Coś go budzi rano.", ["budżet"]) == []
    assert term_highlights_text("Coś go budzi rano.", ["budżet"]) == ""


def test_highlight_polish_inflection() -> None:
    stems = ["jagiellon", "masłow", "maslow"]
    text = "Mówili o Jagiellonii i o Jagiellonią oraz o Masłowskiego."
    hits = term_highlights_text(text, ["Jagiellonia", "Masłowski"], stems)
    folded = fold_polish(hits)
    assert "jagiellonii" in folded
    assert "jagiellonia" in folded  # Jagiellonią → jagiellonia after fold
    assert "maslowskiego" in folded


def test_highlight_requires_word_start() -> None:
    assert find_term_spans("megajaga na boisku", ["Jaga"]) == []
    assert find_first_term_span("Jaga wygrywa", ["Jaga"]) is not None


def test_estimate_hit_and_range_label() -> None:
    text = "xxxx Jagiellonia yyyy"
    hit = estimate_hit_seconds(text, 95.0, 187.0, ["Jagiellonia"])
    assert 95.0 <= hit <= 187.0
    mid = estimate_hit_seconds("brak trafienia tutaj", 10.0, 50.0, ["Jaga"])
    assert mid == 30.0
    assert fmt_range_label(95, 187) == "01:35–03:07 (1:32)"
    assert fmt_range_label(3661, 3725).startswith("01:01:01")
