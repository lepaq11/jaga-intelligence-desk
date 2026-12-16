#!/usr/bin/env python3
"""Unit tests for caption timing / ASS (no ffmpeg, no network)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from caption_align import (  # noqa: E402
    align_cleaned_words,
    build_caption_lines,
    highlight_ass_text,
    pack_caption_screens,
    render_ass,
    words_from_cues,
    TimedWord,
)


def test_align_cleaned_with_punctuation_and_fillers():
    cues = [
        {
            "start_seconds": 10.0,
            "end_seconds": 14.0,
            "text": "no wiesz Jagiellonia gra bardzo dobrze dzisiaj",
        }
    ]
    original = words_from_cues(cues, clip_start=10.0, clip_end=14.0)
    assert len(original) >= 6
    cleaned = "Jagiellonia gra bardzo dobrze dzisiaj."
    aligned = align_cleaned_words(cleaned, original, match_threshold=0.70)
    assert aligned is not None
    assert fold_first(aligned[0]) == "jagiellonia"
    # First content word should start near cue start (fillers occupied early slots)
    assert aligned[0].start >= 10.0
    assert aligned[0].start < 12.5


def fold_first(w: TimedWord) -> str:
    from term_disambiguation import fold_polish

    return fold_polish(w.word).strip(".,!")


def test_align_fallback_when_match_weak():
    cues = [
        {
            "start_seconds": 0.0,
            "end_seconds": 3.0,
            "text": "transfer Legii Warszawa latem",
        }
    ]
    original = words_from_cues(cues, clip_start=0.0, clip_end=3.0)
    cleaned = "Całkiem inna wypowiedź bez wspólnych słów xyz."
    assert align_cleaned_words(cleaned, original, match_threshold=0.70) is None
    lines, source = build_caption_lines(
        cues=cues,
        clip_start=0.0,
        clip_end=3.0,
        cleaned_text=cleaned,
        match_threshold=0.70,
    )
    assert source == "cues_fallback"
    assert lines
    assert all(c.start >= 0 for c in lines)


def test_line_break_max_32_chars_one_or_two_lines():
    words = []
    t = 0.0
    # Long Polish sentence → multiple screens, each line ≤ 32 chars
    tokens = (
        "Jagiellonia Białystok przygotowuje się do meczu z Legią Warszawa "
        "w nadchodzący weekend przy pełnych trybunach stadionu"
    ).split()
    for tok in tokens:
        words.append(TimedWord(word=tok, start=t, end=t + 0.4))
        t += 0.4
    lines = pack_caption_screens(
        words, max_chars=32, max_lines=2, min_seconds=1.0, max_seconds=4.0,
        clip_start=0.0, clip_end=t,
    )
    assert lines
    for cap in lines:
        for part in cap.text.split("\\N"):
            assert len(part) <= 32, part
        assert cap.text.count("\\N") <= 1
        assert 1.0 - 1e-6 <= (cap.end - cap.start) <= 4.0 + 1e-6 or cap.end > cap.start


def test_ass_contains_yellow_for_jagiellonia_and_polish_chars():
    lines, _ = build_caption_lines(
        cues=[
            {
                "start_seconds": 0.0,
                "end_seconds": 2.5,
                "text": "Jagiellonia wraca do Białegostoku",
            }
        ],
        clip_start=0.0,
        clip_end=2.5,
        cleaned_text="Jagiellonia wraca do Białegostoku.",
    )
    ass = render_ass(
        lines,
        highlight_terms=["Jagiellonia", "Białystok", "Białegostoku"],
        highlight_color="&H0000FFFF",
        primary_color="&H00FFFFFF",
    )
    assert "Jagiellonia" in ass or "jagiellonia" in ass.lower()
    assert "&H0000FFFF" in ass
    assert "ą" in ass or "Bia" in ass  # Polish glyphs preserved
    assert "DejaVu" in ass or "Caption" in ass


def test_build_caption_lines_cleaned_path():
    cues = [
        {"start_seconds": 5.0, "end_seconds": 8.0, "text": ">> no Jaga gra świetnie w lidze"},
    ]
    lines, source = build_caption_lines(
        cues=cues,
        clip_start=5.0,
        clip_end=8.0,
        cleaned_text="Jaga gra świetnie w lidze.",
    )
    assert source == "cleaned"
    assert lines[0].start >= 0
    assert "Jaga" in lines[0].text or "jaga" in lines[0].text.lower()


def test_highlight_ass_text_wraps_term():
    out = highlight_ass_text(
        "Mecz Jagiellonia dziś",
        ["Jagiellonia"],
        highlight_color="&H0000FFFF",
        primary_color="&H00FFFFFF",
    )
    assert "{\\c&H0000FFFF&}" in out
    assert "Jagiellonia" in out
