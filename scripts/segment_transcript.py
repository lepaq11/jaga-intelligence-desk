#!/usr/bin/env python3
"""Merge transcript cues into longer segments for analysis.

Reads videos with ``transcript_status = 'parsed'`` (or ``segmented`` for
re-runs), loads cues from ``transcript_cues``, merges them into ~60–120s
segments with rolling-caption deduplication and sponsor trimming, scores
segments against ``watch_terms.yaml``, and stores rows in ``transcript_segments``.

Only stdout carries the JSON result. All logs go to stderr / the log file.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

from common import CONFIG_DIR, connect_db, load_yaml, setup_logging

logger = setup_logging("segment_transcript")

DEFAULT_LIMIT = 5
DEFAULT_TARGET_SECONDS = 90
DEFAULT_MIN_SECONDS = 45
DEFAULT_MAX_SECONDS = 120
DEFAULT_MAX_CHARS = 1800
DEFAULT_MIN_CHARS = 250
DEFAULT_PREVIEW = 0
POST_SPONSOR_MIN_CHARS = 120
DEFAULT_HEAVY_CLEANUP_MAX_CHARS = 2500


@dataclass(frozen=True)
class CleanupOptions:
    fast_cleanup: bool = False
    heavy_cleanup_max_chars: int = DEFAULT_HEAVY_CLEANUP_MAX_CHARS

    def use_heavy_cleanup(self, text: str) -> bool:
        """Heavy = n-gram + scattered repeat passes (slow on long text)."""
        if self.fast_cleanup:
            return False
        return len(text) <= self.heavy_cleanup_max_chars

HIGH_RELEVANCE_TERMS = {
    "jagiellonia",
    "jagiellonii",
    "jagiellonią",
    "jaga",
    "białystok",
    "bialystok",
}

SPONSOR_PATTERNS = (
    "partnerem kanału",
    "partnerem kanalu",
    "superbet",
    "media expert",
    "kod promocyjny",
    "promocje",
    "promocja",
    "aplikacja superbet",
    "sponsor",
    "reklama",
)

SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")
PHRASE_SPLIT = re.compile(r"(?<=[,;])\s+")
WHITESPACE = re.compile(r"\s+")
PUNCT_STRIP = re.compile(r"^[\s.,;:!?…]+|[\s.,;:!?…]+$")
DANGLING_CONJUNCTION = re.compile(r"\s+(i|or|oraz|and)\s*$", re.IGNORECASE)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Segment parsed transcript cues.")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--target-seconds", type=int, default=DEFAULT_TARGET_SECONDS)
    parser.add_argument("--min-seconds", type=int, default=DEFAULT_MIN_SECONDS)
    parser.add_argument("--max-seconds", type=int, default=DEFAULT_MAX_SECONDS)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument(
        "--min-chars",
        type=int,
        default=DEFAULT_MIN_CHARS,
        help=f"Minimum segment length to keep (default: {DEFAULT_MIN_CHARS}).",
    )
    parser.add_argument(
        "--preview",
        type=int,
        default=DEFAULT_PREVIEW,
        help="Print N cleaned segment previews to stderr (default: 0).",
    )
    parser.add_argument(
        "--video-id",
        type=str,
        default=None,
        help="Segment only this video_id (ignores --limit).",
    )
    parser.add_argument(
        "--only-matching-cues",
        action="store_true",
        default=False,
        help=(
            "Fast mode: segment only cues within --match-window-seconds of "
            "a watch-term match instead of the whole video."
        ),
    )
    parser.add_argument(
        "--match-window-seconds",
        type=int,
        default=120,
        help="Seconds to extend each side of a matching cue window (default: 120).",
    )
    parser.add_argument(
        "--fast-cleanup",
        action="store_true",
        default=False,
        help=(
            "Skip slow scattered-repeat and n-gram cleanup; keep basic deduplication. "
            "Recommended with --only-matching-cues on long streams."
        ),
    )
    parser.add_argument(
        "--around-time",
        type=str,
        default=None,
        metavar="HH:MM:SS",
        help=(
            "Segment only cues within --around-window-seconds of this timestamp "
            "(ignores --only-matching-cues)."
        ),
    )
    parser.add_argument(
        "--around-window-seconds",
        type=int,
        default=180,
        help="Seconds before/after --around-time to include (default: 180).",
    )
    return parser.parse_args(argv)


def cleanup_options_from_args(args: argparse.Namespace) -> CleanupOptions:
    return CleanupOptions(fast_cleanup=bool(args.fast_cleanup))


def load_watch_terms() -> tuple[list[str], list[str]]:
    path = CONFIG_DIR / "watch_terms.yaml"
    data = load_yaml(path)
    terms = [str(t).strip() for t in (data.get("watch_terms") or []) if str(t).strip()]
    stems = [str(t).strip() for t in (data.get("watch_stems") or []) if str(t).strip()]
    return terms, stems


POLISH_FOLD = str.maketrans(
    {
        "ą": "a",
        "ć": "c",
        "ę": "e",
        "ł": "l",
        "ń": "n",
        "ó": "o",
        "ś": "s",
        "ź": "z",
        "ż": "z",
    }
)


def fold_polish(text: str) -> str:
    text = html.unescape(text).lower().replace("\xa0", " ")
    return text.translate(POLISH_FOLD)


def normalize_for_compare(text: str) -> str:
    text = html.unescape(text).lower()
    text = text.replace("\xa0", " ")
    text = PUNCT_STRIP.sub("", text)
    return WHITESPACE.sub(" ", text).strip()


def clean_segment_text(text: str) -> str:
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    return WHITESPACE.sub(" ", text).strip()


def tokenize_words(text: str) -> list[str]:
    return clean_segment_text(text).split()


def norm_tokens(text: str) -> list[str]:
    return [normalize_for_compare(w) for w in tokenize_words(text)]


def phrases_almost_equal(a: str, b: str, threshold: float = 0.92) -> bool:
    na, nb = normalize_for_compare(a), normalize_for_compare(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na in nb or nb in na:
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        if len(shorter) / max(len(longer), 1) >= 0.8:
            return True
    return SequenceMatcher(None, na, nb).ratio() >= threshold


def longest_suffix_prefix_overlap(prev_tokens: list[str], cur_tokens: list[str]) -> int:
    max_size = min(len(prev_tokens), len(cur_tokens))
    for size in range(max_size, 0, -1):
        if prev_tokens[-size:] == cur_tokens[:size]:
            return size
    return 0


def split_into_phrases(text: str) -> list[str]:
    text = clean_segment_text(text)
    if not text:
        return []
    parts: list[str] = []
    for sentence in SENTENCE_SPLIT.split(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        subparts = PHRASE_SPLIT.split(sentence)
        if len(subparts) > 1:
            parts.extend(p.strip() for p in subparts if p.strip())
        else:
            parts.append(sentence)
    return parts


def sentence_is_new(sentence: str, previous_text: str) -> bool:
    sn = normalize_for_compare(sentence)
    if not sn:
        return False
    prev_n = normalize_for_compare(previous_text)
    if sn in prev_n:
        return False
    for prev_sent in split_into_phrases(previous_text):
        ps = normalize_for_compare(prev_sent)
        if not ps:
            continue
        if sn == ps or phrases_almost_equal(sentence, prev_sent):
            return False
        if sn in ps or ps in sn:
            shorter, longer = (sn, ps) if len(sn) <= len(ps) else (ps, sn)
            if len(shorter) / max(len(longer), 1) >= 0.85:
                return False
    return True


def extract_new_sentences(previous: str, current: str) -> list[str]:
    return [s for s in split_into_phrases(current) if sentence_is_new(s, previous)]


def extract_incremental_cue_text(previous: str, current: str) -> str:
    """Return only the new portion of *current* relative to *previous* cue."""
    cur_clean = clean_segment_text(current)
    if not cur_clean:
        return ""

    if not previous:
        return cur_clean

    if phrases_almost_equal(previous, cur_clean):
        return ""

    prev_n = normalize_for_compare(previous)
    cur_n = normalize_for_compare(cur_clean)

    if cur_n in prev_n:
        return ""

    prev_words = tokenize_words(previous)
    cur_words = tokenize_words(cur_clean)
    prev_norm_words = norm_tokens(previous)
    cur_norm_words = norm_tokens(cur_clean)

    # Previous cue is a full token-prefix of current -> keep suffix only.
    if prev_norm_words and cur_norm_words[: len(prev_norm_words)] == prev_norm_words:
        remainder = " ".join(cur_words[len(prev_norm_words) :])
        remainder = PUNCT_STRIP.sub("", remainder).strip()
        if remainder:
            return remainder

    new_sentences = extract_new_sentences(previous, cur_clean)
    if new_sentences:
        return " ".join(new_sentences)

    if prev_n and prev_n in cur_n:
        overlap = longest_suffix_prefix_overlap(prev_norm_words, cur_norm_words)
        if overlap:
            remainder = " ".join(cur_words[overlap:])
            remainder = PUNCT_STRIP.sub("", remainder).strip()
            if remainder:
                return remainder

    overlap = longest_suffix_prefix_overlap(prev_norm_words, cur_norm_words)
    if overlap:
        remainder = " ".join(cur_words[overlap:])
        remainder = PUNCT_STRIP.sub("", remainder).strip()
        if remainder:
            return remainder

    # Partial overlap: current starts with tail of previous
    for size in range(min(len(prev_words), len(cur_words)), 0, -1):
        if norm_tokens(previous)[-size:] == norm_tokens(cur_clean)[:size]:
            remainder = " ".join(cur_words[size:])
            remainder = PUNCT_STRIP.sub("", remainder).strip()
            if remainder:
                return remainder

    return cur_clean


def merge_cue_texts(
    cues: list[dict[str, Any]],
    cleanup: CleanupOptions | None = None,
) -> str:
    """Combine cue texts with rolling-caption overlap removal."""
    parts: list[str] = []
    previous_cue_text = ""

    for cue in cues:
        raw = clean_segment_text(cue.get("text") or "")
        if not raw:
            continue

        incremental = extract_incremental_cue_text(previous_cue_text, raw)
        if incremental:
            parts.append(incremental)

        previous_cue_text = raw

    merged = clean_segment_text(" ".join(parts))
    return post_cleanup_segment_text(merged, cleanup)


def remove_adjacent_duplicate_words(text: str) -> str:
    words = tokenize_words(text)
    if len(words) <= 1:
        return text
    result = [words[0]]
    for word in words[1:]:
        if normalize_for_compare(word) != normalize_for_compare(result[-1]):
            result.append(word)
    return " ".join(result)


def remove_adjacent_duplicate_ngrams(text: str, min_n: int = 2, max_n: int = 5) -> str:
    words = tokenize_words(text)
    if len(words) < min_n * 2:
        return text

    changed = True
    while changed:
        changed = False
        for n in range(max_n, min_n - 1, -1):
            if len(words) < n * 2:
                continue
            for i in range(len(words) - 2 * n + 1):
                left = norm_tokens(" ".join(words[i : i + n]))
                right = norm_tokens(" ".join(words[i + n : i + 2 * n]))
                if left == right:
                    words = words[: i + n] + words[i + 2 * n :]
                    changed = True
                    break
            if changed:
                break
    return " ".join(words)


def remove_scattered_short_repeats(text: str, max_phrase_words: int = 5) -> str:
    """Remove repeated short fragments appearing close together."""
    words = tokenize_words(text)
    if len(words) < 4:
        return text

    for n in range(max_phrase_words, 1, -1):
        i = 0
        while i <= len(words) - n:
            chunk = norm_tokens(" ".join(words[i : i + n]))
            if not chunk or len(chunk) < 2:
                i += 1
                continue
            window_end = min(i + n + 12, len(words))
            found_dup = False
            for j in range(i + n, window_end - n + 1):
                other = norm_tokens(" ".join(words[j : j + n]))
                if chunk == other:
                    words = words[:j] + words[j + n :]
                    found_dup = True
                    break
            if not found_dup:
                i += 1
    return " ".join(words)


def remove_near_duplicate_words(text: str, window: int = 4) -> str:
    words = tokenize_words(text)
    if len(words) <= 1:
        return text
    result: list[str] = []
    for word in words:
        norm = normalize_for_compare(word)
        recent = {normalize_for_compare(w) for w in result[-window:]}
        if norm in recent:
            continue
        result.append(word)
    return " ".join(result)


def post_cleanup_segment_text(
    text: str,
    cleanup: CleanupOptions | None = None,
) -> str:
    opts = cleanup or CleanupOptions()
    text = clean_segment_text(text)
    if not text:
        return ""
    text = remove_adjacent_duplicate_words(text)
    text = remove_near_duplicate_words(text)
    if opts.use_heavy_cleanup(text):
        text = remove_adjacent_duplicate_ngrams(text)
        text = remove_scattered_short_repeats(text)
        text = remove_adjacent_duplicate_words(text)
        text = remove_near_duplicate_words(text)
    text = DANGLING_CONJUNCTION.sub("", text)
    return clean_segment_text(text)


def is_sponsor_fragment(text: str) -> bool:
    lowered = normalize_for_compare(text)
    return any(pattern in lowered for pattern in SPONSOR_PATTERNS)


def remove_sponsor_blocks(text: str) -> str:
    """Remove sponsor fragments, especially at the start of a segment."""
    if not text:
        return text

    parts = split_into_phrases(text)
    if not parts:
        parts = [text]

    cleaned: list[str] = []
    leading = True
    for part in parts:
        if leading and is_sponsor_fragment(part):
            continue
        leading = False
        if is_sponsor_fragment(part) and not cleaned:
            continue
        cleaned.append(part)

    if not cleaned:
        return ""
    return clean_segment_text(" ".join(cleaned))


def get_parsed_videos(
    conn,
    limit: int,
    video_id: str | None = None,
) -> list[dict[str, Any]]:
    if video_id:
        cur = conn.execute(
            """
            SELECT video_id, title, url
            FROM videos
            WHERE video_id = ?
              AND transcript_status IN ('parsed', 'segmented')
            """,
            (video_id,),
        )
    else:
        cur = conn.execute(
            """
            SELECT video_id, title, url
            FROM videos
            WHERE transcript_status IN ('parsed', 'segmented')
            LIMIT ?
            """,
            (limit,),
        )
    return [dict(row) for row in cur.fetchall()]


def get_cues_for_video(conn, video_id: str) -> list[dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT cue_id, video_id, start_time, end_time, start_seconds, end_seconds, text
        FROM transcript_cues
        WHERE video_id = ?
        ORDER BY start_seconds ASC, cue_id ASC
        """,
        (video_id,),
    )
    return [dict(row) for row in cur.fetchall()]


def segment_duration(cues: list[dict[str, Any]]) -> float:
    if not cues:
        return 0.0
    return float(cues[-1]["end_seconds"]) - float(cues[0]["start_seconds"])


def build_raw_segments(
    cues: list[dict[str, Any]],
    min_seconds: float,
    target_seconds: float,
    max_seconds: float,
    max_chars: int,
    cleanup: CleanupOptions | None = None,
) -> list[list[dict[str, Any]]]:
    if not cues:
        return []

    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []

    for cue in cues:
        if not current:
            current.append(cue)
            continue

        trial = current + [cue]
        dur = segment_duration(trial)
        trial_text = merge_cue_texts(trial, cleanup)
        cur_dur = segment_duration(current)

        would_exceed_time = dur > max_seconds and cur_dur >= min_seconds
        would_exceed_chars = len(trial_text) > max_chars and cur_dur >= min_seconds
        at_target = cur_dur >= target_seconds

        if would_exceed_time or would_exceed_chars or (at_target and dur > target_seconds):
            groups.append(current)
            current = [cue]
        else:
            current.append(cue)

    if current:
        groups.append(current)

    if len(groups) > 1 and segment_duration(groups[-1]) < min_seconds:
        last = groups.pop()
        merged = groups[-1] + last
        if segment_duration(merged) <= max_seconds and len(merge_cue_texts(merged, cleanup)) <= max_chars:
            groups[-1] = merged
        else:
            groups.append(last)

    return groups


def term_in_text(term: str, text: str, *, stems: list[str] | None = None) -> bool:
    norm_text = fold_polish(text)
    norm_term = fold_polish(term.strip())
    if not norm_term:
        return False
    if norm_term.endswith("*"):
        stem = norm_term[:-1]
        return len(stem) >= 4 and stem in norm_text
    pattern = r"(?<!\w)" + re.escape(norm_term) + r"(?!\w)"
    if re.search(pattern, norm_text):
        return True
    if len(norm_term) >= 5 and norm_term in norm_text:
        return True
    return False


def stem_in_text(stem: str, text: str) -> bool:
    norm_stem = fold_polish(stem.strip())
    if len(norm_stem) < 4:
        return False
    return norm_stem in fold_polish(text)


def has_watch_terms(
    text: str,
    watch_terms: list[str],
    watch_stems: list[str] | None = None,
) -> bool:
    if any(term_in_text(term, text) for term in watch_terms):
        return True
    if watch_stems:
        return any(stem_in_text(stem, text) for stem in watch_stems)
    return False


def score_segment(
    text: str,
    watch_terms: list[str],
    watch_stems: list[str] | None = None,
) -> tuple[int, list[str], int]:
    matched: list[str] = []
    score = 0

    for term in watch_terms:
        if not term_in_text(term, text):
            continue
        matched.append(term)
        key = normalize_for_compare(term)
        if key in HIGH_RELEVANCE_TERMS:
            score += 3
        else:
            score += 2

    if watch_stems:
        for stem in watch_stems:
            if stem_in_text(stem, text) and stem not in matched:
                matched.append(stem)
                key = normalize_for_compare(stem)
                if key.startswith("jagiell") or key.startswith("bialyst") or key == "jaga":
                    score += 3
                else:
                    score += 2

    is_jaga = 1 if matched else 0
    return is_jaga, matched, min(score, 10)


def filter_cues_by_matching_windows(
    cues: list[dict[str, Any]],
    watch_terms: list[str],
    window_seconds: float,
    watch_stems: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Return cues within *window_seconds* of any watch-term hit.

    Returns (filtered_cues, hit_count, window_count).
    If no cues match, returns an empty list so the caller can decide what to do.
    """
    if not cues or (not watch_terms and not watch_stems):
        return cues, 0, 0

    hit_cues = [
        c for c in cues if has_watch_terms(c.get("text") or "", watch_terms, watch_stems)
    ]
    if not hit_cues:
        return [], 0, 0

    # Build raw per-hit windows (clipped to 0 on the left)
    raw: list[tuple[float, float]] = [
        (
            max(0.0, float(c["start_seconds"]) - window_seconds),
            float(c["end_seconds"]) + window_seconds,
        )
        for c in hit_cues
    ]

    # Merge overlapping / adjacent windows
    raw.sort()
    merged: list[tuple[float, float]] = [raw[0]]
    for ws, we in raw[1:]:
        prev_ws, prev_we = merged[-1]
        if ws <= prev_we:
            merged[-1] = (prev_ws, max(prev_we, we))
        else:
            merged.append((ws, we))

    # Keep cues that overlap with any merged window
    filtered: list[dict[str, Any]] = []
    for cue in cues:
        cs = float(cue["start_seconds"])
        ce = float(cue["end_seconds"])
        for ws, we in merged:
            if cs < we and ce > ws:
                filtered.append(cue)
                break

    return filtered, len(hit_cues), len(merged)


def delete_existing_segments(conn, video_id: str) -> None:
    conn.execute("DELETE FROM transcript_segments WHERE video_id = ?", (video_id,))


def insert_segments(conn, video_id: str, segments: list[dict[str, Any]]) -> None:
    created_at = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        """
        INSERT INTO transcript_segments (
            video_id, start_time, end_time, start_seconds, end_seconds,
            text, word_count, char_count, is_jaga_related, relevance_score,
            matched_terms, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                video_id,
                seg["start_time"],
                seg["end_time"],
                seg["start_seconds"],
                seg["end_seconds"],
                seg["text"],
                seg["word_count"],
                seg["char_count"],
                seg["is_jaga_related"],
                seg["relevance_score"],
                seg["matched_terms"],
                created_at,
            )
            for seg in segments
        ],
    )


def update_video_status(conn, video_id: str, status: str) -> None:
    processed_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        UPDATE videos
        SET transcript_status = ?, processed_at = ?
        WHERE video_id = ?
        """,
        (status, processed_at, video_id),
    )


def should_keep_segment(
    text: str,
    watch_terms: list[str],
    min_chars: int,
    is_jaga: int,
    watch_stems: list[str] | None = None,
) -> bool:
    if not text:
        return False
    if len(text) < POST_SPONSOR_MIN_CHARS and not has_watch_terms(text, watch_terms, watch_stems):
        return False
    if len(text) < min_chars and not is_jaga:
        return False
    return True


def build_segment_records(
    cue_groups: list[list[dict[str, Any]]],
    watch_terms: list[str],
    min_chars: int,
    cleanup: CleanupOptions | None = None,
    watch_stems: list[str] | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for group in cue_groups:
        text = merge_cue_texts(group, cleanup)
        text = remove_sponsor_blocks(text)
        text = post_cleanup_segment_text(text, cleanup)
        if not text:
            continue

        is_jaga, matched, relevance = score_segment(text, watch_terms, watch_stems)
        if not should_keep_segment(text, watch_terms, min_chars, is_jaga, watch_stems):
            continue

        records.append(
            {
                "start_time": group[0]["start_time"],
                "end_time": group[-1]["end_time"],
                "start_seconds": float(group[0]["start_seconds"]),
                "end_seconds": float(group[-1]["end_seconds"]),
                "text": text,
                "word_count": len(text.split()),
                "char_count": len(text),
                "is_jaga_related": is_jaga,
                "relevance_score": relevance,
                "matched_terms": json.dumps(matched, ensure_ascii=False) if matched else None,
            }
        )
    return records


def print_previews(segments: list[dict[str, Any]], preview_count: int) -> None:
    if preview_count <= 0 or not segments:
        return
    print("\n--- segment preview (stderr) ---", file=sys.stderr)
    for idx, seg in enumerate(segments[:preview_count], start=1):
        snippet = seg["text"][:220] + ("..." if len(seg["text"]) > 220 else "")
        print(
            f"[{idx}] {seg.get('video_id', '?')} "
            f"{seg['start_time']} -> {seg['end_time']} "
            f"({seg['char_count']} chars, jaga={seg['is_jaga_related']})\n"
            f"  {snippet}\n",
            file=sys.stderr,
        )


def parse_hms_time(value: str) -> float:
    text = value.strip()
    parts = text.split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if len(parts) == 2:
        minutes, seconds = parts
        return int(minutes) * 60 + float(seconds)
    raise ValueError(f"Invalid time format (expected HH:MM:SS or MM:SS): {value!r}")


def filter_cues_around_time(
    cues: list[dict[str, Any]],
    center_seconds: float,
    window_seconds: float,
) -> list[dict[str, Any]]:
    lo = max(0.0, center_seconds - window_seconds)
    hi = center_seconds + window_seconds
    return [
        c
        for c in cues
        if float(c["end_seconds"]) >= lo and float(c["start_seconds"]) <= hi
    ]


def process_video(
    conn,
    video: dict[str, Any],
    watch_terms: list[str],
    opts: argparse.Namespace,
    watch_stems: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    video_id = video["video_id"]
    status = "segment_error"
    segments_created = 0
    jaga_related = 0
    saved_segments: list[dict[str, Any]] = []

    only_matching = getattr(opts, "only_matching_cues", False)
    window_secs = float(getattr(opts, "match_window_seconds", 120))
    around_time = getattr(opts, "around_time", None)
    around_window = float(getattr(opts, "around_window_seconds", 180))
    matching_mode = "full"
    hit_count = 0
    win_count = 0
    stems = watch_stems or []

    try:
        cues = get_cues_for_video(conn, video_id)
        if not cues:
            logger.warning("No cues for video %s", video_id)
            update_video_status(conn, video_id, "segment_error")
            conn.commit()
            return (
                {
                    "video_id": video_id,
                    "title": video.get("title"),
                    "transcript_status": status,
                    "segments_created": 0,
                    "jaga_related_segments": 0,
                    "matching_mode": matching_mode,
                    "match_hits": 0,
                    "match_windows": 0,
                },
                [],
            )

        if around_time:
            center = parse_hms_time(around_time)
            cues = filter_cues_around_time(cues, center, around_window)
            only_matching = False
            matching_mode = "around_time"
            logger.info(
                "%s: --around-time %s ±%gs: %d cue(s) in window",
                video_id,
                around_time,
                around_window,
                len(cues),
            )
            if not cues:
                logger.warning("%s: no cues in around-time window", video_id)
                update_video_status(conn, video_id, "segmented")
                conn.commit()
                return (
                    {
                        "video_id": video_id,
                        "title": video.get("title"),
                        "transcript_status": "segmented",
                        "segments_created": 0,
                        "jaga_related_segments": 0,
                        "matching_mode": matching_mode,
                        "around_time": around_time,
                        "around_window_seconds": around_window,
                        "match_hits": 0,
                        "match_windows": 0,
                    },
                    [],
                )

        if only_matching:
            matching_mode = "only_matching_cues"
            cues, hit_count, win_count = filter_cues_by_matching_windows(
                cues, watch_terms, window_secs, stems
            )
            logger.info(
                "%s: --only-matching-cues: %d hit cue(s), %d merged window(s), "
                "%d cue(s) selected (window ±%gs)",
                video_id,
                hit_count,
                win_count,
                len(cues),
                window_secs,
            )
            if not cues:
                logger.warning(
                    "%s: no cues matched watch terms — no segments produced", video_id
                )
                update_video_status(conn, video_id, "segmented")
                conn.commit()
                return (
                    {
                        "video_id": video_id,
                        "title": video.get("title"),
                        "transcript_status": "segmented",
                        "segments_created": 0,
                        "jaga_related_segments": 0,
                        "matching_mode": matching_mode,
                        "match_hits": hit_count,
                        "match_windows": win_count,
                    },
                    [],
                )

        cleanup = cleanup_options_from_args(opts)
        groups = build_raw_segments(
            cues,
            float(opts.min_seconds),
            float(opts.target_seconds),
            float(opts.max_seconds),
            int(opts.max_chars),
            cleanup,
        )
        segment_rows = build_segment_records(
            groups, watch_terms, int(opts.min_chars), cleanup, stems
        )

        delete_existing_segments(conn, video_id)
        if segment_rows:
            insert_segments(conn, video_id, segment_rows)
            status = "segmented"
            segments_created = len(segment_rows)
            jaga_related = sum(1 for s in segment_rows if s["is_jaga_related"])
            saved_segments = [{**s, "video_id": video_id} for s in segment_rows]
            logger.info(
                "Segmented %s: %d segment(s), %d jaga-related",
                video_id,
                segments_created,
                jaga_related,
            )
        else:
            status = "segment_error"
            logger.warning("No segments produced for %s", video_id)

        update_video_status(conn, video_id, status)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Segmentation failed for %s: %s", video_id, exc)
        try:
            update_video_status(conn, video_id, "segment_error")
            conn.commit()
        except Exception as db_exc:  # noqa: BLE001
            logger.exception("DB update failed for %s: %s", video_id, db_exc)
            conn.rollback()

    result: dict[str, Any] = {
        "video_id": video_id,
        "title": video.get("title"),
        "transcript_status": status,
        "segments_created": segments_created,
        "jaga_related_segments": jaga_related,
        "matching_mode": matching_mode,
        "match_hits": hit_count,
        "match_windows": win_count,
    }
    if around_time:
        result["around_time"] = around_time
        result["around_window_seconds"] = around_window
    return result, saved_segments


def build_summary(
    results: list[dict[str, Any]],
    all_segments: list[dict[str, Any]],
    only_matching: bool = False,
    fast_cleanup: bool = False,
    around_time: str | None = None,
) -> dict[str, Any]:
    total_chars = sum(s["char_count"] for s in all_segments)
    total_words = sum(s["word_count"] for s in all_segments)
    count = len(all_segments)
    match_hits = sum(int(r.get("match_hits") or 0) for r in results)
    match_windows = sum(int(r.get("match_windows") or 0) for r in results)
    summary: dict[str, Any] = {
        "checked_videos_count": len(results),
        "segmented_count": sum(r["transcript_status"] == "segmented" for r in results),
        "segment_error_count": sum(r["transcript_status"] == "segment_error" for r in results),
        "segments_created_count": count,
        "jaga_related_segments_count": sum(
            1 for s in all_segments if s.get("is_jaga_related")
        ),
        "average_segment_chars": round(total_chars / count, 1) if count else 0,
        "average_segment_words": round(total_words / count, 1) if count else 0,
        "matching_mode": "only_matching_cues" if only_matching else "full",
        "hit_cue_count": match_hits,
        "merged_windows": match_windows,
        "fast_cleanup": fast_cleanup,
        "results": results,
    }
    if around_time:
        summary["matching_mode"] = "around_time"
        summary["around_time"] = around_time
    elif only_matching:
        summary["matching_mode"] = "only_matching_cues"
    if match_hits == 0 and only_matching and not around_time:
        summary["segment_warning"] = (
            "No watch-term hits in subtitles. Try full segment or manual around-time segment."
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        watch_terms, watch_stems = load_watch_terms()
        conn = connect_db()
        all_segments: list[dict[str, Any]] = []
        try:
            videos = get_parsed_videos(conn, args.limit, args.video_id)
            if args.video_id:
                logger.info(
                    "Targeting video_id=%s (transcript_status in parsed/segmented): %d match(es)",
                    args.video_id,
                    len(videos),
                )
            else:
                logger.info(
                    "Found %d video(s) with transcript_status in (parsed, segmented)",
                    len(videos),
                )
            if args.around_time:
                logger.info(
                    "Mode: --around-time %s ±%ds (ignores --only-matching-cues)",
                    args.around_time,
                    args.around_window_seconds,
                )
            elif args.only_matching_cues:
                logger.info(
                    "Mode: --only-matching-cues (window ±%ds)",
                    args.match_window_seconds,
                )
            if args.fast_cleanup:
                logger.info(
                    "Mode: --fast-cleanup (skip scattered/n-gram; heavy only if segment <= %d chars)",
                    DEFAULT_HEAVY_CLEANUP_MAX_CHARS,
                )
            results = []
            for video in videos:
                result, segments = process_video(
                    conn, video, watch_terms, args, watch_stems
                )
                results.append(result)
                all_segments.extend(segments)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Segmentation failed: %s", exc)
        print(
            json.dumps(
                {
                    "checked_videos_count": 0,
                    "segmented_count": 0,
                    "segment_error_count": 0,
                    "segments_created_count": 0,
                    "jaga_related_segments_count": 0,
                    "average_segment_chars": 0,
                    "average_segment_words": 0,
                    "results": [],
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    print_previews(all_segments, int(args.preview))
    summary = build_summary(
        results,
        all_segments,
        only_matching=args.only_matching_cues and not args.around_time,
        fast_cleanup=args.fast_cleanup,
        around_time=args.around_time,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    logger.info(
        "Done: %d checked, %d segmented, %d errors, %d segments, %d jaga-related",
        summary["checked_videos_count"],
        summary["segmented_count"],
        summary["segment_error_count"],
        summary["segments_created_count"],
        summary["jaga_related_segments_count"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
