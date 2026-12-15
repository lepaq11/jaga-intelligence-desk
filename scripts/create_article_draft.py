#!/usr/bin/env python3
"""Generate article drafts from selected transcript_claims via Gemini or mock."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

from ai_config import load_gemini_model
from common import CONFIG_DIR, connect_db, setup_logging

PROMPT_TEMPLATE_PATH = CONFIG_DIR / "prompts" / "article_draft.md"

logger = setup_logging("create_article_draft")

GEMINI_API_KEY_MISSING_MSG = (
    "GEMINI_API_KEY is not set. Export it before using --provider gemini."
)
DEFAULT_GEMINI_MODEL = load_gemini_model()
DEFAULT_GEMINI_TEMPERATURE = 0.3
DUPLICATE_MESSAGE = "Draft with the same claim set/title/angle already exists."

EXCLUDED_CLAIM_STATUSES = frozenset({"rejected", "archived", "ignored"})

DEFAULT_CONTEXT_BEFORE_SECONDS = 45
DEFAULT_CONTEXT_AFTER_SECONDS = 150

POLISH_STOPWORDS = frozenset({
    "aby", "ale", "bardzo", "bez", "byl", "byla", "bylo", "byly", "byc", "czy", "czyli",
    "dla", "do", "gdy", "gdzie", "i", "ich", "jak", "jest", "jego", "jej", "juz", "kilka",
    "kiedy", "ktora", "ktore", "ktory", "ktorych", "ktorym", "lub", "ma", "mam", "mi",
    "miedzy", "moge", "moze", "na", "nad", "nam", "nas", "nawet", "nie", "nich", "nim",
    "niz", "no", "o", "od", "oraz", "po", "pod", "poniewaz", "prawie", "przez", "przy",
    "programie", "rozmowy", "rozmowie", "rozmowcy", "sam", "sie", "sobie", "swoje",
    "ta", "tak", "takze", "tam", "te", "tego", "tej", "ten", "to", "tu", "tutaj", "tym",
    "tych", "w", "we", "wedlug", "wiec", "wiec", "wiele", "wlasnie", "wszyscy", "wszystko",
    "wtedy", "wy", "z", "za", "ze", "zeby", "znowu",
})

DEFAULT_PROMPT_TEMPLATE = """Jesteś redaktorem JagaUpdates. Na podstawie evidence pack JSON poniżej napisz szkic artykułu po polsku.

Claims are summaries, not full evidence.
Use the full_context / segment_text as the main evidence.
Do not invent details that are not present in the context.
Do not treat speculation as confirmed fact.
If a claim and its context conflict, mention this in verification_notes.
Quote only short fragments in the final article, but use broader context to understand meaning.

Tytuł roboczy: {working_title}
Kierunek: {working_angle}

EVIDENCE PACK:
{evidence_json}

Zwróć JSON: title, lead, summary, angle, body, used_claim_ids, verification_notes, source_notes, evidence_notes, context_used_claim_ids.
"""


def compute_draft_key(claim_ids: list[int], title: str, angle: str) -> str:
    sorted_ids = ",".join(str(i) for i in sorted(claim_ids))
    raw = f"claim_ids={sorted_ids}|title={(title or '').strip()}|angle={(angle or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create article draft from claims.")
    parser.add_argument("--claim-ids", required=True, help="Comma-separated claim_id list.")
    parser.add_argument("--provider", choices=("gemini", "mock"), default="gemini")
    parser.add_argument("--title", default="", help="Optional working title/topic.")
    parser.add_argument("--angle", default="", help="Optional editorial angle.")
    parser.add_argument("--dry-run", action="store_true", help="Generate without DB write.")
    parser.add_argument("--save", action="store_true", help="Persist draft to database.")
    parser.add_argument(
        "--include-rejected",
        action="store_true",
        help="Allow rejected/archived claims in input.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Create draft even when an active duplicate draft_key exists.",
    )
    parser.add_argument("--model", default=DEFAULT_GEMINI_MODEL)
    parser.add_argument("--temperature", type=float, default=DEFAULT_GEMINI_TEMPERATURE)
    parser.add_argument(
        "--context-window-seconds",
        type=int,
        default=None,
        help="Legacy symmetric window; used when before/after are not set.",
    )
    parser.add_argument(
        "--context-before-seconds",
        type=int,
        default=None,
        help="Seconds of transcript cues to include before the anchor (default: 45).",
    )
    parser.add_argument(
        "--context-after-seconds",
        type=int,
        default=None,
        help="Seconds of transcript cues to include after the anchor (default: 150).",
    )
    args = parser.parse_args(argv)
    if args.dry_run and args.save:
        raise SystemExit("Use either --dry-run or --save, not both.")
    if not args.dry_run and not args.save:
        raise SystemExit("Specify --dry-run or --save.")
    return args


def parse_claim_ids(raw: str) -> list[int]:
    ids = [int(part.strip()) for part in raw.split(",") if part.strip()]
    if not ids:
        raise ValueError("No claim IDs provided")
    return ids


def load_prompt_template() -> str:
    if PROMPT_TEMPLATE_PATH.exists():
        return PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    return DEFAULT_PROMPT_TEMPLATE


def fetch_claims_for_draft(
    conn,
    claim_ids: list[int],
    *,
    include_rejected: bool,
) -> list[dict[str, Any]]:
    placeholders = ",".join("?" * len(claim_ids))
    rows = conn.execute(
        f"""
        SELECT
            c.claim_id, c.segment_id, c.video_id,
            c.topic, c.claim, c.quote, c.article_angle,
            c.people, c.clubs, c.entities,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time, c.end_time, c.start_seconds, c.end_seconds,
            c.status, c.confidence, c.importance_score,
            c.validation_warning, c.created_at
        FROM transcript_claims c
        LEFT JOIN videos v ON v.video_id = c.video_id
        WHERE c.claim_id IN ({placeholders})
        ORDER BY c.importance_score DESC, c.claim_id ASC
        """,
        claim_ids,
    ).fetchall()
    found = {int(r["claim_id"]): dict(r) for r in rows}
    missing = [cid for cid in claim_ids if cid not in found]
    if missing:
        raise ValueError(f"Claim(s) not found: {missing}")
    ordered = [found[cid] for cid in claim_ids]
    if not include_rejected:
        blocked = [
            c["claim_id"]
            for c in ordered
            if (c.get("status") or "") in EXCLUDED_CLAIM_STATUSES
        ]
        if blocked:
            raise ValueError(
                f"Claim(s) rejected/archived (use --include-rejected): {blocked}"
            )
    return ordered


def _seconds_to_hhmmss(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _fetch_segment_text(conn, segment_id: int | None) -> dict[str, Any] | None:
    if not segment_id:
        return None
    row = conn.execute(
        """
        SELECT segment_id, text, start_time, end_time, start_seconds, end_seconds
        FROM transcript_segments
        WHERE segment_id = ?
        """,
        (int(segment_id),),
    ).fetchone()
    return dict(row) if row else None


def _normalize_text(text: str) -> str:
    text = (text or "").lower()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _tokenize_distinctive(text: str, *, min_len: int = 4) -> list[str]:
    return [
        token
        for token in _normalize_text(text).split()
        if len(token) >= min_len and token not in POLISH_STOPWORDS
    ]


def _quote_fragments(quote: str) -> list[str]:
    fragments: list[str] = []
    norm = _normalize_text(quote)
    if len(norm) >= 10:
        fragments.append(norm)
    for part in re.split(r"[.!?…]+", quote or ""):
        part_norm = _normalize_text(part)
        if len(part_norm) >= 8:
            fragments.append(part_norm)
    for token in _tokenize_distinctive(quote, min_len=5):
        fragments.append(token)
    seen: set[str] = set()
    out: list[str] = []
    for frag in fragments:
        if frag and frag not in seen:
            seen.add(frag)
            out.append(frag)
    return out


def _claim_search_terms(claim: dict[str, Any]) -> list[str]:
    terms: list[str] = []
    for field in ("quote", "claim", "topic", "article_angle", "people", "clubs", "entities"):
        terms.extend(_tokenize_distinctive(str(claim.get(field) or ""), min_len=4))
    for field in ("quote", "claim", "topic"):
        for match in re.finditer(
            r"[A-ZĄĆĘŁŃÓŚŹŻ][a-ząćęłńóśźż]+",
            str(claim.get(field) or ""),
        ):
            terms.append(match.group().lower())
    seen: set[str] = set()
    out: list[str] = []
    for term in terms:
        if term and term not in seen and term not in POLISH_STOPWORDS:
            seen.add(term)
            out.append(term)
    return out


def find_best_context_anchor(
    claim: dict[str, Any],
    cues: list[dict[str, Any]],
) -> dict[str, Any]:
    """Locate the best cue anchor for quote-aware context extraction."""
    fallback_sec = float(claim.get("start_seconds") or 0.0)
    if not cues:
        return {
            "anchor_status": "missing",
            "anchor_seconds": fallback_sec,
            "anchor_time": claim.get("start_time") or _seconds_to_hhmmss(fallback_sec),
            "anchor_reason": "No transcript cues available",
            "matched_anchor_terms": [],
        }

    best_quote_score = 0
    best_quote_cue: dict[str, Any] | None = None
    best_quote_terms: list[str] = []
    for fragment in _quote_fragments(str(claim.get("quote") or "")):
        for cue in cues:
            cue_norm = _normalize_text(str(cue.get("text") or ""))
            if not cue_norm:
                continue
            if fragment not in cue_norm:
                continue
            score = len(fragment) + (10 if len(fragment) >= 20 else 0)
            from people_config import article_anchor_entities

            if any(entity in fragment for entity in article_anchor_entities()):
                score += 20
            matched = [fragment]
            if score > best_quote_score:
                best_quote_score = score
                best_quote_cue = cue
                best_quote_terms = matched

    if best_quote_cue and best_quote_score >= 8:
        sec = float(best_quote_cue["start_seconds"])
        return {
            "anchor_status": "exact_quote",
            "anchor_seconds": sec,
            "anchor_time": str(best_quote_cue.get("start_time") or _seconds_to_hhmmss(sec)),
            "anchor_reason": f"Matched quote fragment in cue (score={best_quote_score})",
            "matched_anchor_terms": best_quote_terms[:8],
        }

    terms = _claim_search_terms(claim)
    if terms:
        scored: list[tuple[int, int, dict[str, Any], list[str]]] = []
        for cue in cues:
            cue_norm = _normalize_text(str(cue.get("text") or ""))
            matched = [term for term in terms if term in cue_norm]
            if matched:
                scored.append(
                    (
                        len(matched),
                        sum(len(term) for term in matched),
                        cue,
                        matched,
                    )
                )
        if scored:
            scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
            top_count, _, anchor_cue, top_matched = scored[0]
            threshold = max(1, top_count // 2)
            cluster_matches: list[str] = []
            for count, _, _, matched in scored:
                if count >= threshold:
                    cluster_matches.extend(matched)
            unique_matched = list(dict.fromkeys(cluster_matches))[:8]
            sec = float(anchor_cue["start_seconds"])
            return {
                "anchor_status": "keyword_cluster",
                "anchor_seconds": sec,
                "anchor_time": str(anchor_cue.get("start_time") or _seconds_to_hhmmss(sec)),
                "anchor_reason": (
                    f"Keyword overlap with {len(unique_matched)} terms "
                    f"(top score={top_count})"
                ),
                "matched_anchor_terms": unique_matched or top_matched[:8],
            }

    closest = min(
        cues,
        key=lambda cue: abs(float(cue["start_seconds"]) - fallback_sec),
    )
    sec = float(closest["start_seconds"])
    return {
        "anchor_status": "segment_fallback",
        "anchor_seconds": sec,
        "anchor_time": str(closest.get("start_time") or _seconds_to_hhmmss(sec)),
        "anchor_reason": (
            "Could not anchor context to exact quote; used claim timestamp / nearest cue"
        ),
        "matched_anchor_terms": [],
    }


def _fetch_video_cues(
    conn,
    video_id: str,
    *,
    min_seconds: float | None = None,
    max_seconds: float | None = None,
) -> list[dict[str, Any]]:
    sql = """
        SELECT cue_id, text, start_time, end_time, start_seconds, end_seconds
        FROM transcript_cues
        WHERE video_id = ?
    """
    params: list[Any] = [video_id]
    if min_seconds is not None:
        sql += " AND end_seconds >= ?"
        params.append(min_seconds)
    if max_seconds is not None:
        sql += " AND start_seconds <= ?"
        params.append(max_seconds)
    sql += " ORDER BY start_seconds ASC, cue_id ASC"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def dedupe_repeated_cues(cues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop consecutive cues with identical normalized text."""
    deduped: list[dict[str, Any]] = []
    prev_norm: str | None = None
    for cue in cues:
        text = str(cue.get("text") or "").strip()
        norm = _normalize_text(text)
        if norm and norm == prev_norm:
            continue
        deduped.append(cue)
        prev_norm = norm or prev_norm
    return deduped


def _join_cue_texts_naive(parts: list[str]) -> str:
    """Join cue fragments with spaces, without overlap merging."""
    cleaned_parts = [str(part).strip() for part in parts if str(part).strip()]
    if not cleaned_parts:
        return ""
    result = cleaned_parts[0]
    for part in cleaned_parts[1:]:
        joiner = "" if result.endswith((" ", "-", ">>")) or part.startswith((" ", ">>")) else " "
        result = f"{result}{joiner}{part}"
    return result.strip()


def merge_overlapping_caption_text(parts: list[str]) -> str:
    """Join rolling caption fragments, trimming suffix/prefix overlap."""
    cleaned_parts = [str(part).strip() for part in parts if str(part).strip()]
    if not cleaned_parts:
        return ""
    result = cleaned_parts[0]
    for part in cleaned_parts[1:]:
        if part == result or part in result:
            continue
        if result.endswith(part) or part.startswith(result):
            if len(part) > len(result):
                result = part
            continue
        overlap = 0
        max_check = min(len(result), len(part))
        for size in range(max_check, 3, -1):
            if result[-size:].lower() == part[:size].lower():
                overlap = size
                break
        if overlap:
            result += part[overlap:]
        else:
            joiner = "" if result.endswith((" ", "-", ">>")) or part.startswith((" ", ">>")) else " "
            result = f"{result}{joiner}{part}"
    return result.strip()


def collapse_repeated_phrases(text: str) -> str:
    """Collapse immediate repeated sentences and short phrase chunks."""
    text = (text or "").strip()
    if not text:
        return ""

    sentences = re.split(r"(?<=[.!?…])\s+", text)
    deduped_sentences: list[str] = []
    prev_norm: str | None = None
    for sentence in sentences:
        chunk = sentence.strip()
        if not chunk:
            continue
        norm = _normalize_text(chunk)
        if norm and norm == prev_norm:
            continue
        deduped_sentences.append(chunk)
        prev_norm = norm
    text = " ".join(deduped_sentences)

    words = text.split()
    if len(words) < 8:
        return text

    min_words = 4
    max_words = 14
    out: list[str] = []
    idx = 0
    while idx < len(words):
        collapsed = False
        for size in range(min(max_words, len(words) - idx), min_words - 1, -1):
            if idx + 2 * size > len(words):
                continue
            left = [word.lower() for word in words[idx : idx + size]]
            right = [word.lower() for word in words[idx + size : idx + 2 * size]]
            if left == right:
                out.extend(words[idx : idx + size])
                idx += 2 * size
                collapsed = True
                break
        if not collapsed:
            out.append(words[idx])
            idx += 1
    return " ".join(out).strip()


def clean_context_text(raw_text: str, *, cue_parts: list[str] | None = None) -> str:
    """Technical cleanup for overlapping auto-caption fragments."""
    if cue_parts:
        texts = [str(part).strip() for part in cue_parts if str(part).strip()]
        if not texts:
            return ""
        merged = merge_overlapping_caption_text(texts)
        return collapse_repeated_phrases(merged)
    text = (raw_text or "").strip()
    if not text:
        return ""
    merged = merge_overlapping_caption_text(re.split(r"(?<=[.!?…])\s+", text))
    if merged != text:
        text = merged
    return collapse_repeated_phrases(text)


def _trim_leading_unrelated_cues(
    rows: list[dict[str, Any]],
    anchor_terms: list[str],
) -> list[dict[str, Any]]:
    """Drop unrelated preamble cues before the first term-matching cue."""
    if not rows or not anchor_terms:
        return rows
    first_idx: int | None = None
    for idx, cue in enumerate(rows):
        cue_norm = _normalize_text(str(cue.get("text") or ""))
        if any(term in cue_norm for term in anchor_terms):
            first_idx = idx
            break
    if first_idx is None:
        return rows
    return rows[first_idx:]


def _cue_window_from_list(
    cues: list[dict[str, Any]],
    *,
    anchor_seconds: float,
    before_seconds: float,
    after_seconds: float,
    anchor_terms: list[str] | None = None,
) -> tuple[str, str, str | None, str | None, int]:
    window_start = max(0.0, float(anchor_seconds) - before_seconds)
    window_end = float(anchor_seconds) + after_seconds
    rows = [
        cue
        for cue in cues
        if float(cue["end_seconds"]) >= window_start
        and float(cue["start_seconds"]) <= window_end
    ]
    if anchor_terms:
        rows = _trim_leading_unrelated_cues(rows, anchor_terms)
    if not rows:
        return (
            "",
            "",
            _seconds_to_hhmmss(window_start),
            _seconds_to_hhmmss(window_end),
            0,
        )
    naive_texts = [str(row["text"]).strip() for row in rows if str(row["text"]).strip()]
    deduped_rows = dedupe_repeated_cues(rows)
    deduped_texts = [
        str(row["text"]).strip() for row in deduped_rows if str(row["text"]).strip()
    ]
    start_time = str(rows[0]["start_time"] or _seconds_to_hhmmss(rows[0]["start_seconds"]))
    end_time = str(rows[-1]["end_time"] or _seconds_to_hhmmss(rows[-1]["end_seconds"]))
    raw_context = _join_cue_texts_naive(naive_texts)
    clean_context = clean_context_text("", cue_parts=deduped_texts)
    return raw_context, clean_context, start_time, end_time, len(rows)


def _segment_excerpt_near_terms(
    segment_text: str,
    terms: list[str],
    *,
    max_len: int = 500,
) -> str:
    text = (segment_text or "").strip()
    if not text:
        return ""
    lower = text.lower()
    best_pos = -1
    for term in terms:
        pos = lower.find(term.lower())
        if pos >= 0 and (best_pos < 0 or pos < best_pos):
            best_pos = pos
    if best_pos < 0:
        return text[:max_len]
    start = max(0, best_pos - 120)
    excerpt = text[start : start + max_len].strip()
    if start > 0:
        excerpt = "…" + excerpt
    if start + max_len < len(text):
        excerpt += "…"
    return excerpt


def _build_source_label(claim: dict[str, Any]) -> str:
    parts = [
        str(claim.get("channel_name") or "").strip(),
        str(claim.get("video_title") or "").strip(),
        str(claim.get("start_time") or "").strip(),
    ]
    return " · ".join(p for p in parts if p) or "—"


def resolve_context_window(
    *,
    context_before_seconds: int | None = None,
    context_after_seconds: int | None = None,
    context_window_seconds: int | None = None,
) -> tuple[int, int, str]:
    """Resolve cue window; legacy --context-window-seconds maps to symmetric before/after."""
    if context_before_seconds is not None or context_after_seconds is not None:
        before = (
            context_before_seconds
            if context_before_seconds is not None
            else DEFAULT_CONTEXT_BEFORE_SECONDS
        )
        after = (
            context_after_seconds
            if context_after_seconds is not None
            else DEFAULT_CONTEXT_AFTER_SECONDS
        )
        return before, after, "before_after"
    if context_window_seconds is not None:
        return context_window_seconds, context_window_seconds, "legacy_window"
    return DEFAULT_CONTEXT_BEFORE_SECONDS, DEFAULT_CONTEXT_AFTER_SECONDS, "default"


def build_article_evidence_pack(
    conn,
    claims: list[dict[str, Any]],
    *,
    context_before_seconds: int = DEFAULT_CONTEXT_BEFORE_SECONDS,
    context_after_seconds: int = DEFAULT_CONTEXT_AFTER_SECONDS,
    context_window_seconds: int | None = None,
) -> list[dict[str, Any]]:
    """Enrich claims with quote-aware cue context and optional segment background."""
    if context_window_seconds is not None:
        context_before_seconds, context_after_seconds, _window_mode = resolve_context_window(
            context_window_seconds=context_window_seconds,
        )

    evidence_pack: list[dict[str, Any]] = []
    for claim in claims:
        segment = _fetch_segment_text(conn, claim.get("segment_id"))
        segment_text = (segment or {}).get("text") or ""
        segment_text_available = bool(segment_text)
        warnings: list[str] = []

        video_id = str(claim.get("video_id") or "")
        cues: list[dict[str, Any]] = []
        if video_id:
            min_seconds = float(segment["start_seconds"]) if segment else None
            max_seconds = float(segment["end_seconds"]) if segment else None
            try:
                cues = _fetch_video_cues(
                    conn,
                    video_id,
                    min_seconds=min_seconds,
                    max_seconds=max_seconds,
                )
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Nie udało się pobrać napisów transkrypcji: {exc}")

        anchor = find_best_context_anchor(claim, cues)
        anchor_status = str(anchor["anchor_status"])
        anchor_seconds = float(anchor["anchor_seconds"])
        matched_terms = list(anchor.get("matched_anchor_terms") or [])

        raw_cue_context = ""
        clean_cue_context = ""
        context_start_time = anchor.get("anchor_time")
        context_end_time = claim.get("end_time")
        cue_count = 0
        cue_context_available = False

        trim_terms = matched_terms or _claim_search_terms(claim)

        if cues and anchor_status != "missing":
            try:
                raw_cue_context, clean_cue_context, cue_start, cue_end, cue_count = (
                    _cue_window_from_list(
                        cues,
                        anchor_seconds=anchor_seconds,
                        before_seconds=context_before_seconds,
                        after_seconds=context_after_seconds,
                        anchor_terms=trim_terms,
                    )
                )
                if cue_count:
                    cue_context_available = True
                    context_start_time = cue_start
                    context_end_time = cue_end
            except Exception as exc:  # noqa: BLE001
                warnings.append(
                    f"Nie udało się zbudować okna cue "
                    f"-{context_before_seconds}/+{context_after_seconds}s: {exc}"
                )

        if anchor_status == "segment_fallback":
            warnings.append(
                "Could not anchor context to exact quote; used segment-level context."
            )
        if not segment_text:
            warnings.append(
                f"Brak tekstu segmentu (segment_id={claim.get('segment_id') or '—'})."
            )
        if not raw_cue_context:
            warnings.append(
                f"Brak napisów transkrypcji w oknie -{context_before_seconds}/"
                f"+{context_after_seconds}s wokół kotwicy."
            )

        segment_excerpt = ""
        if segment_text and matched_terms:
            segment_excerpt = _segment_excerpt_near_terms(segment_text, matched_terms)
        elif segment_text and anchor_status == "segment_fallback":
            segment_excerpt = segment_text[:500]

        raw_parts: list[str] = []
        clean_parts: list[str] = []
        if raw_cue_context:
            raw_parts.append(raw_cue_context)
        if clean_cue_context:
            clean_parts.append(clean_cue_context)
        if anchor_status == "segment_fallback" and segment_excerpt:
            if segment_excerpt not in (raw_cue_context or ""):
                raw_parts.append(f"[Segment fallback excerpt]\n{segment_excerpt}")
                clean_parts.append(f"[Segment fallback excerpt]\n{segment_excerpt}")
        raw_context = "\n\n".join(raw_parts)
        clean_context = "\n\n".join(clean_parts) if clean_parts else clean_context_text(raw_context)

        context_cleanup_applied = bool(raw_context) and raw_context.strip() != clean_context.strip()
        raw_context_length = len(raw_context)
        clean_context_length = len(clean_context)
        full_context = clean_context

        if not full_context:
            warnings.append(
                "Brak kontekstu transkrypcji — generator użyje tylko skróconego claimu i cytatu."
            )
            context_status = "missing"
        elif clean_cue_context and anchor_status in {"exact_quote", "keyword_cluster"}:
            context_status = "available"
        elif clean_cue_context or segment_excerpt:
            context_status = "partial"
        else:
            context_status = "missing"

        source_label = " · ".join(
            part
            for part in (
                str(claim.get("channel_name") or "").strip(),
                str(claim.get("video_title") or "").strip(),
                str(anchor.get("anchor_time") or claim.get("start_time") or "").strip(),
            )
            if part
        ) or _build_source_label(claim)

        item = {
            "claim_id": claim["claim_id"],
            "claim": claim.get("claim"),
            "quote": claim.get("quote"),
            "topic": claim.get("topic"),
            "article_angle": claim.get("article_angle"),
            "status": claim.get("status"),
            "confidence": claim.get("confidence"),
            "importance_score": claim.get("importance_score"),
            "validation_warning": claim.get("validation_warning"),
            "channel_name": claim.get("channel_name"),
            "video_title": claim.get("video_title"),
            "video_url": claim.get("video_url"),
            "start_time": claim.get("start_time"),
            "end_time": claim.get("end_time"),
            "start_seconds": claim.get("start_seconds"),
            "segment_id": claim.get("segment_id"),
            "segment_text": segment_text or None,
            "segment_text_available": segment_text_available,
            "raw_context": raw_context or None,
            "clean_context": clean_context or None,
            "cue_context": clean_cue_context or None,
            "cue_context_available": cue_context_available,
            "cue_count": cue_count,
            "context_cleanup_applied": context_cleanup_applied,
            "raw_context_length": raw_context_length,
            "clean_context_length": clean_context_length,
            "full_context": full_context or None,
            "anchor_status": anchor_status,
            "anchor_time": anchor.get("anchor_time"),
            "anchor_reason": anchor.get("anchor_reason"),
            "matched_anchor_terms": matched_terms,
            "context_start_time": context_start_time,
            "context_end_time": context_end_time,
            "context_before_seconds": context_before_seconds,
            "context_after_seconds": context_after_seconds,
            "context_window_seconds": context_before_seconds + context_after_seconds,
            "context_status": context_status,
            "context_warning": " ".join(warnings) if warnings else None,
            "source_label": source_label,
        }
        if item.get("validation_warning"):
            item["editorial_note"] = "WYMAGA WERYFIKACJI — nie traktuj jako pewnika"
        evidence_pack.append(item)
    return evidence_pack


def fetch_article_evidence_pack(
    conn,
    claim_ids: list[int],
    *,
    context_before_seconds: int = DEFAULT_CONTEXT_BEFORE_SECONDS,
    context_after_seconds: int = DEFAULT_CONTEXT_AFTER_SECONDS,
    context_window_seconds: int | None = None,
    include_rejected: bool = False,
) -> list[dict[str, Any]]:
    """Load claims and build enriched evidence objects."""
    claims = fetch_claims_for_draft(
        conn, claim_ids, include_rejected=include_rejected
    )
    return build_article_evidence_pack(
        conn,
        claims,
        context_before_seconds=context_before_seconds,
        context_after_seconds=context_after_seconds,
        context_window_seconds=context_window_seconds,
    )


def find_existing_draft_by_key(conn, draft_key: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT article_id, title, status, draft_key
        FROM article_drafts
        WHERE draft_key = ?
          AND COALESCE(status, 'draft') != 'archived'
        ORDER BY article_id DESC
        LIMIT 1
        """,
        (draft_key,),
    ).fetchone()
    return dict(row) if row else None


def evidence_for_prompt(evidence_pack: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trim evidence pack for the LLM prompt while keeping full context."""
    payload = []
    for item in evidence_pack:
        payload.append(
            {
                "claim_id": item["claim_id"],
                "claim": item.get("claim"),
                "quote": item.get("quote"),
                "topic": item.get("topic"),
                "article_angle": item.get("article_angle"),
                "status": item.get("status"),
                "confidence": item.get("confidence"),
                "importance_score": item.get("importance_score"),
                "validation_warning": item.get("validation_warning"),
                "editorial_note": item.get("editorial_note"),
                "channel_name": item.get("channel_name"),
                "video_title": item.get("video_title"),
                "video_url": item.get("video_url"),
                "start_time": item.get("start_time"),
                "end_time": item.get("end_time"),
                "segment_id": item.get("segment_id"),
                "segment_text": item.get("segment_text"),
                "raw_context": item.get("raw_context"),
                "clean_context": item.get("clean_context"),
                "cue_context": item.get("cue_context"),
                "full_context": item.get("full_context"),
                "context_cleanup_applied": item.get("context_cleanup_applied"),
                "raw_context_length": item.get("raw_context_length"),
                "clean_context_length": item.get("clean_context_length"),
                "anchor_status": item.get("anchor_status"),
                "anchor_time": item.get("anchor_time"),
                "anchor_reason": item.get("anchor_reason"),
                "matched_anchor_terms": item.get("matched_anchor_terms"),
                "context_start_time": item.get("context_start_time"),
                "context_end_time": item.get("context_end_time"),
                "context_before_seconds": item.get("context_before_seconds"),
                "context_after_seconds": item.get("context_after_seconds"),
                "context_status": item.get("context_status"),
                "context_warning": item.get("context_warning"),
                "source_label": item.get("source_label"),
            }
        )
    return payload


def build_prompt(
    evidence_pack: list[dict[str, Any]],
    *,
    working_title: str,
    working_angle: str,
) -> str:
    template = load_prompt_template()
    if "{evidence_json}" in template:
        evidence_key = "evidence_json"
    else:
        evidence_key = "claims_json"
    return template.format(
        working_title=working_title or "(brak — wybierz z claimów)",
        working_angle=working_angle or "(brak — wyprowadź z materiału)",
        evidence_json=json.dumps(evidence_for_prompt(evidence_pack), ensure_ascii=False, indent=2),
        claims_json=json.dumps(evidence_for_prompt(evidence_pack), ensure_ascii=False, indent=2),
    )


def parse_draft_response(text: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", (text or "").strip())
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Model response is not a JSON object")
    return {
        "title": str(data.get("title") or "").strip(),
        "lead": str(data.get("lead") or "").strip(),
        "body": str(data.get("body") or "").strip(),
        "summary": str(data.get("summary") or "").strip(),
        "angle": str(data.get("angle") or "").strip(),
        "used_claim_ids": data.get("used_claim_ids") or [],
        "verification_notes": data.get("verification_notes") or [],
        "source_notes": data.get("source_notes") or [],
        "evidence_notes": data.get("evidence_notes") or [],
        "context_used_claim_ids": data.get("context_used_claim_ids") or [],
    }


def get_gemini_response(prompt: str, model: str, temperature: float) -> str:
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError(GEMINI_API_KEY_MISSING_MSG)
    from google import genai
    from google.genai import types

    client = genai.Client()
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=temperature,
            response_mime_type="application/json",
        ),
    )
    text = getattr(response, "text", None)
    if not text:
        raise ValueError("Empty response from Gemini")
    return text


def initial_draft_status(claims: list[dict[str, Any]]) -> str:
    for c in claims:
        if c.get("validation_warning"):
            return "needs_review"
        if (c.get("confidence") or "").lower() == "low":
            return "needs_review"
        if (c.get("status") or "") == "needs_verification":
            return "needs_review"
    return "draft"


def generate_mock_draft(
    evidence_pack: list[dict[str, Any]],
    *,
    working_title: str,
    working_angle: str,
) -> dict[str, Any]:
    title = working_title or (evidence_pack[0].get("topic") or "Szkic artykułu JagaUpdates")
    lead_claim = evidence_pack[0].get("claim") or ""
    body_parts = [
        f"# {title}",
        "",
        lead_claim,
        "",
        "_Szkic mock oparty o evidence pack: claim + pełniejszy kontekst transkrypcji._",
        "",
    ]
    evidence_notes: list[str] = []
    context_used_claim_ids: list[int] = []
    for item in evidence_pack:
        cid = int(item["claim_id"])
        body_parts.append(f"### {item.get('topic') or 'Wątek'}")
        body_parts.append(item.get("claim") or "")
        if item.get("quote"):
            body_parts.append(f'„{item["quote"][:400]}…”')
        anchor_status = item.get("anchor_status") or "missing"
        anchor_time = item.get("anchor_time") or "—"
        matched_terms = item.get("matched_anchor_terms") or []
        body_parts.append(
            f"_anchor_status={anchor_status}; anchor_time={anchor_time}; "
            f"matched_anchor_terms={', '.join(matched_terms) or '—'}; "
            f"context={item.get('context_start_time')}–{item.get('context_end_time')}; "
            f"cue_count={item.get('cue_count', 0)}_"
        )
        if item.get("full_context"):
            context_used_claim_ids.append(cid)
            preview = str(item["full_context"])
            if len(preview) > 900:
                preview = preview[:900] + "…"
            body_parts.append("")
            body_parts.append("**Kontekst transkrypcji (cleaned, cue-anchored):**")
            body_parts.append(preview)
            if item.get("context_cleanup_applied"):
                body_parts.append(
                    f"_cleanup: raw {item.get('raw_context_length', 0)} → "
                    f"clean {item.get('clean_context_length', 0)} chars_"
                )
            body_parts.append(f"_full_context_preview start: {preview[:180]}…_")
        else:
            evidence_notes.append(
                f"claim #{cid}: {item.get('context_warning') or 'brak kontekstu transkrypcji'}"
            )
        src = item.get("source_label") or _build_source_label(item)
        if src:
            body_parts.append(f"({src})")
        body_parts.append("")
    body_parts.append("## Dlaczego to ważne")
    body_parts.append(
        "Artykuł opiera się na szerszym kontekście rozmowy, nie tylko na skróconych claimach. "
        "Spekulacje i niepewne tezy wymagają ostrożnego sformułowania."
    )
    body_parts.append("")
    body_parts.append("## Źródła / timestampy")
    for idx, item in enumerate(evidence_pack, 1):
        ctx_range = ""
        if item.get("context_start_time") and item.get("context_end_time"):
            ctx_range = f" (kontekst: {item['context_start_time']}–{item['context_end_time']})"
        body_parts.append(
            f"{idx}. {item.get('channel_name') or '—'}, „{item.get('video_title') or '—'}”, "
            f"{item.get('start_time') or '—'}–{item.get('end_time') or '—'}{ctx_range}, "
            f"{item.get('video_url') or '—'}"
        )
    verification = [
        f"claim #{item['claim_id']}: {item['validation_warning']}"
        for item in evidence_pack
        if item.get("validation_warning")
    ]
    return {
        "title": title,
        "lead": lead_claim[:500],
        "summary": lead_claim[:200],
        "angle": working_angle or (evidence_pack[0].get("article_angle") or ""),
        "body": "\n".join(body_parts),
        "used_claim_ids": [item["claim_id"] for item in evidence_pack],
        "verification_notes": verification,
        "source_notes": [
            f"claim #{item['claim_id']} · {item.get('source_label') or '—'}"
            for item in evidence_pack
        ],
        "evidence_notes": evidence_notes,
        "context_used_claim_ids": context_used_claim_ids,
    }


def save_draft(
    conn,
    draft: dict[str, Any],
    claim_ids: list[int],
    *,
    source_model: str,
    draft_key: str,
    status: str,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """
        INSERT INTO article_drafts (
            title, lead, body, summary, angle, status, draft_key,
            source_model, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            draft.get("title"),
            draft.get("lead"),
            draft.get("body"),
            draft.get("summary"),
            draft.get("angle"),
            status,
            draft_key,
            source_model,
            now,
            now,
        ),
    )
    article_id = int(cur.lastrowid)
    conn.executemany(
        """
        INSERT INTO article_draft_claims (article_id, claim_id, position)
        VALUES (?, ?, ?)
        """,
        [(article_id, cid, pos) for pos, cid in enumerate(claim_ids)],
    )
    for cid in claim_ids:
        conn.execute(
            """
            UPDATE transcript_claims
            SET status = 'article_candidate', updated_at = datetime('now')
            WHERE claim_id = ?
              AND COALESCE(status, 'new') NOT IN (
                  'used_article', 'rejected', 'archived', 'ignored'
              )
            """,
            (cid,),
        )
    conn.commit()
    return article_id


def build_result_payload(
    *,
    claim_ids: list[int],
    draft: dict[str, Any],
    draft_key: str,
    source_model: str,
    provider: str,
    dry_run: bool,
    article_id: int | None = None,
    article_created: bool = False,
    status: str | None = None,
    duplicate: bool = False,
    existing_article_id: int | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "article_created": article_created,
        "duplicate": duplicate,
        "existing_article_id": existing_article_id,
        "message": message,
        "article_id": article_id,
        "claim_ids": claim_ids,
        "draft_key": draft_key,
        "title": draft.get("title"),
        "lead": draft.get("lead"),
        "body": draft.get("body"),
        "summary": draft.get("summary"),
        "angle": draft.get("angle"),
        "verification_notes": draft.get("verification_notes"),
        "source_notes": draft.get("source_notes"),
        "evidence_notes": draft.get("evidence_notes"),
        "context_used_claim_ids": draft.get("context_used_claim_ids"),
        "used_claim_ids": draft.get("used_claim_ids"),
        "status": status,
        "provider": provider,
        "model": source_model,
        "dry_run": dry_run,
    }


def summarize_evidence_pack(evidence_pack: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summary = []
    for item in evidence_pack:
        full_context = str(item.get("full_context") or "")
        summary.append(
            {
                "claim_id": item["claim_id"],
                "segment_id": item.get("segment_id"),
                "anchor_status": item.get("anchor_status"),
                "anchor_time": item.get("anchor_time"),
                "matched_anchor_terms": item.get("matched_anchor_terms") or [],
                "context_status": item.get("context_status"),
                "context_before_seconds": item.get("context_before_seconds"),
                "context_after_seconds": item.get("context_after_seconds"),
                "context_start_time": item.get("context_start_time"),
                "context_end_time": item.get("context_end_time"),
                "cue_count": item.get("cue_count", 0),
                "segment_text_available": item.get("segment_text_available"),
                "cue_context_available": item.get("cue_context_available"),
                "context_cleanup_applied": item.get("context_cleanup_applied"),
                "raw_context_length": item.get("raw_context_length"),
                "clean_context_length": item.get("clean_context_length"),
                "has_full_context": bool(full_context),
                "context_warning": item.get("context_warning"),
                "full_context_preview": full_context[:500] + ("…" if len(full_context) > 500 else ""),
                "source_label": item.get("source_label"),
            }
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        claim_ids = parse_claim_ids(args.claim_ids)
        if args.provider == "gemini" and not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError(GEMINI_API_KEY_MISSING_MSG)

        draft_key = compute_draft_key(claim_ids, args.title, args.angle)
        conn = connect_db()
        try:
            claims = fetch_claims_for_draft(
                conn, claim_ids, include_rejected=args.include_rejected
            )
            context_before, context_after, window_mode = resolve_context_window(
                context_before_seconds=args.context_before_seconds,
                context_after_seconds=args.context_after_seconds,
                context_window_seconds=args.context_window_seconds,
            )
            evidence_pack = build_article_evidence_pack(
                conn,
                claims,
                context_before_seconds=context_before,
                context_after_seconds=context_after,
                context_window_seconds=args.context_window_seconds,
            )
            existing = None if args.force else find_existing_draft_by_key(conn, draft_key)

            if args.save and existing and not args.force:
                payload = build_result_payload(
                    claim_ids=claim_ids,
                    draft={},
                    draft_key=draft_key,
                    source_model="",
                    provider=args.provider,
                    dry_run=False,
                    article_created=False,
                    duplicate=True,
                    existing_article_id=int(existing["article_id"]),
                    message=DUPLICATE_MESSAGE,
                )
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            prompt = build_prompt(
                evidence_pack, working_title=args.title, working_angle=args.angle
            )
            if args.provider == "mock":
                draft = generate_mock_draft(
                    evidence_pack,
                    working_title=args.title,
                    working_angle=args.angle,
                )
                source_model = "mock"
            else:
                raw = get_gemini_response(prompt, args.model, args.temperature)
                draft = parse_draft_response(raw)
                source_model = args.model

            article_id: int | None = None
            article_created = False
            status: str | None = None
            if args.save:
                status = initial_draft_status(claims)
                article_id = save_draft(
                    conn,
                    draft,
                    claim_ids,
                    source_model=source_model,
                    draft_key=draft_key,
                    status=status,
                )
                article_created = True

            payload = build_result_payload(
                claim_ids=claim_ids,
                draft=draft,
                draft_key=draft_key,
                source_model=source_model,
                provider=args.provider,
                dry_run=args.dry_run,
                article_id=article_id,
                article_created=article_created,
                status=status,
            )
            payload["context_before_seconds"] = context_before
            payload["context_after_seconds"] = context_after
            payload["context_window_seconds"] = context_before + context_after
            payload["context_window_mode"] = window_mode
            payload["evidence_summary"] = summarize_evidence_pack(evidence_pack)
            payload["evidence_anchors"] = [
                {
                    "claim_id": item["claim_id"],
                    "anchor_status": item.get("anchor_status"),
                    "anchor_time": item.get("anchor_time"),
                    "matched_anchor_terms": item.get("matched_anchor_terms") or [],
                    "context_start_time": item.get("context_start_time"),
                    "context_end_time": item.get("context_end_time"),
                }
                for item in evidence_pack
            ]
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.exception("create_article_draft failed: %s", exc)
        print(
            json.dumps({"error": str(exc), "article_created": False}, ensure_ascii=False, indent=2)
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
