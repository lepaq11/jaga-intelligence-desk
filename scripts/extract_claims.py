#!/usr/bin/env python3
"""Extract editorial claims from jaga-related transcript segments.

Stage 5 scaffolding. This script does NOT call any real LLM yet. It prepares:
- segment selection,
- a prompt template for a future LLM,
- a JSON response parser / validator,
- a mock response generator (``--mock``) to exercise the DB pipeline,
- claim persistence and segment ``claims_status`` bookkeeping.

Only stdout carries the JSON result. All logs go to stderr / the log file so
the JSON stays clean and parseable by n8n.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any

from common import DB_PATH, connect_db, setup_logging

logger = setup_logging("extract_claims")

# Flip to True once a real LLM provider is wired in.
LLM_PROVIDER_IMPLEMENTED = False
LLM_NOT_IMPLEMENTED_MSG = (
    "Real LLM provider is not implemented yet. Use --mock or --dry-run."
)

DEFAULT_LIMIT = 5
DEFAULT_MIN_SCORE = 5
MAX_CLAIMS_PER_SEGMENT = 3
CLIP_BUFFER_SECONDS = 5
CLIP_IMPORTANCE_THRESHOLD = 7

VALID_CLAIM_TYPES = {"fact", "opinion", "rumor", "prediction", "analysis"}
VALID_TONES = {"neutral", "positive", "negative", "sceptical", "alarmist"}
VALID_CONFIDENCE = {"low", "medium", "high"}
VALID_ACTIONS = {"ignore", "monitor", "tweet", "article"}

JAGA_MARKERS = ("jagiellonia", "jagiellonii", "jagiellonią", "jaga", "białystok", "bialystok")
STRONG_JAGA_TERMS = set(JAGA_MARKERS)
DEFAULT_EXCERPT_WINDOW = 500

PROMPT_TEMPLATE = """Jesteś asystentem redakcyjnym serwisu JagaUpdates.

Analizujesz fragment automatycznej transkrypcji programu piłkarskiego.

KONTEKST:
- Źródło: {channel_name}
- Tytuł filmu: {video_title}
- URL: {video_url}
- Timestamp: {start_time} - {end_time}
- Dopasowane terminy: {matched_terms}
- Relevance score: {relevance_score}

WAŻNE:
Transkrypcja pochodzi z automatycznych napisów YouTube.
Może zawierać:
- powtórzenia,
- urwane zdania,
- błędy rozpoznawania mowy,
- brak nazwiska mówiącego,
- nieprecyzyjne cytaty.

Twoje zadanie:
Wyciągnij z fragmentu maksymalnie 3 wartościowe redakcyjnie claims dotyczące Jagiellonii Białystok, jej zawodników, trenerów, dyrektorów, transferów, sytuacji organizacyjnej, finansów, Ekstraklasy lub kontekstu sportowego.

Nie wymyślaj faktów.
Nie przypisuj wypowiedzi konkretnej osobie, jeśli segment tego nie potwierdza.
Nie traktuj opinii jako faktu.
Nie cytuj dosłownie fragmentu, jeśli brzmi uszkodzony przez automatyczne napisy.
Jeżeli cytat jest niepewny, ustaw confidence = "low".
Jeśli fragment nie zawiera nic wartościowego, zwróć pustą listę claims.

ISTOTNY FRAGMENT WOKÓŁ DOPASOWANYCH TERMINÓW:
{relevant_excerpt}

PEŁNA TRANSKRYPCJA (kontekst):
{text}

Zwróć wyłącznie czysty JSON, bez markdown:

{{
  "claims": [
    {{
      "topic": "",
      "claim": "",
      "claim_type": "fact/opinion/rumor/prediction/analysis",
      "quote": "",
      "entities": [],
      "people": [],
      "clubs": [],
      "tone": "neutral/positive/negative/sceptical/alarmist",
      "confidence": "low/medium/high",
      "importance_score": 1,
      "action": "ignore/monitor/tweet/article",
      "tweet_draft": "",
      "article_angle": ""
    }}
  ]
}}
"""


def connect_readonly():
    """Open a read-only SQLite connection (dry-run must not write)."""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def validate_run_mode(args: argparse.Namespace) -> None:
    """Ensure we have a supported execution mode before touching segment state."""
    if args.dry_run or args.mock:
        return
    if not LLM_PROVIDER_IMPLEMENTED:
        raise RuntimeError(LLM_NOT_IMPLEMENTED_MSG)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract editorial claims from segments.")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--min-score", type=int, default=DEFAULT_MIN_SCORE)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Select segments and build prompts, but write nothing to the DB.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Generate a simple example response instead of calling an LLM.",
    )
    parser.add_argument(
        "--preview-prompts",
        type=int,
        default=0,
        help="Print N built prompts to stderr (stdout stays clean JSON).",
    )
    return parser.parse_args(argv)


def get_candidate_segments(conn, min_score: int, limit: int) -> list[dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT
          s.segment_id,
          s.video_id,
          s.start_time,
          s.end_time,
          s.start_seconds,
          s.end_seconds,
          s.text,
          s.relevance_score,
          s.matched_terms,
          v.channel_name,
          v.title AS video_title,
          v.url AS video_url
        FROM transcript_segments s
        JOIN videos v ON v.video_id = s.video_id
        WHERE s.is_jaga_related = 1
          AND s.relevance_score >= ?
          AND COALESCE(s.claims_status, 'pending') IN ('pending', 'claim_error')
        ORDER BY s.relevance_score DESC, s.start_seconds ASC
        LIMIT ?
        """,
        (min_score, limit),
    )
    return [dict(row) for row in cur.fetchall()]


def parse_matched_terms(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(t).strip() for t in raw if str(t).strip()]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(t).strip() for t in parsed if str(t).strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return [t.strip() for t in str(raw).split(",") if t.strip()]


def normalize_term(term: str) -> str:
    return term.strip().lower()


def has_strong_jaga_term(matched_terms: list[str]) -> bool:
    """True when matched terms include Jagiellonia/Jaga/Białystok (not only surnames)."""
    for term in matched_terms:
        key = normalize_term(term)
        if key in STRONG_JAGA_TERMS:
            return True
        if any(marker in key for marker in STRONG_JAGA_TERMS):
            return True
    return False


def find_first_term_position(text: str, matched_terms: list[str]) -> int | None:
    """Return char index of the earliest matched term in *text*, or None."""
    first_pos: int | None = None
    for term in matched_terms:
        if not term.strip():
            continue
        match = re.search(re.escape(term), text, flags=re.IGNORECASE)
        if match:
            pos = match.start()
            if first_pos is None or pos < first_pos:
                first_pos = pos
    return first_pos


def extract_relevant_excerpt(
    segment_text: str,
    matched_terms: list[str],
    window_chars: int = DEFAULT_EXCERPT_WINDOW,
) -> str:
    """Return ~window_chars of text centered on the first matched term."""
    text = (segment_text or "").strip()
    if not text:
        return ""

    first_pos = find_first_term_position(text, matched_terms) if matched_terms else None
    if first_pos is None:
        return text[:window_chars].strip()

    half = max(1, window_chars // 2)
    start = max(0, first_pos - half)
    end = min(len(text), start + window_chars)
    if end - start < window_chars:
        start = max(0, end - window_chars)

    excerpt = text[start:end].strip()
    if start > 0:
        excerpt = "..." + excerpt
    if end < len(text):
        excerpt = excerpt + "..."
    return excerpt


def focus_text_on_terms(
    text: str,
    matched_terms: list[str],
    max_chars: int,
) -> str:
    """Return up to *max_chars* starting at the first matched term."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""

    pos = find_first_term_position(cleaned, matched_terms)
    if pos is None:
        return cleaned[:max_chars].strip()

    snippet = cleaned[pos:]
    if snippet.startswith("..."):
        snippet = snippet[3:].lstrip()
    return snippet[:max_chars].strip()


def build_claims_prompt(segment: dict[str, Any]) -> str:
    matched_terms = parse_matched_terms(segment.get("matched_terms"))
    text = segment.get("text") or ""
    relevant_excerpt = extract_relevant_excerpt(text, matched_terms)
    return PROMPT_TEMPLATE.format(
        channel_name=segment.get("channel_name") or "",
        video_title=segment.get("video_title") or "",
        video_url=segment.get("video_url") or "",
        start_time=segment.get("start_time") or "",
        end_time=segment.get("end_time") or "",
        matched_terms=", ".join(matched_terms) if matched_terms else "",
        relevance_score=segment.get("relevance_score") or 0,
        relevant_excerpt=relevant_excerpt,
        text=text,
    )


def seconds_to_hhmmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def build_clip_command(
    video_url: str,
    start_seconds: float,
    end_seconds: float,
    video_id: str,
    claim_id: int | None = None,
) -> str:
    start = seconds_to_hhmmss(float(start_seconds) - CLIP_BUFFER_SECONDS)
    end = seconds_to_hhmmss(float(end_seconds) + CLIP_BUFFER_SECONDS)
    output = f"clips/{video_id}_{start.replace(':', '')}.%(ext)s"
    return (
        f'yt-dlp --download-sections "*{start}-{end}" --force-keyframes-at-cuts '
        f'-f "bv*[height<=480]+ba/b[height<=480]" --merge-output-format mp4 '
        f'-o "{output}" "{video_url}"'
    )


def generate_mock_response(segment: dict[str, Any]) -> str:
    """Produce a simple example LLM JSON response from the segment."""
    text = (segment.get("text") or "").strip()
    relevance = int(segment.get("relevance_score") or 0)
    matched_terms = parse_matched_terms(segment.get("matched_terms"))
    excerpt = extract_relevant_excerpt(text, matched_terms)

    claim_text = focus_text_on_terms(text, matched_terms, 300)
    quote = focus_text_on_terms(text, matched_terms, 180)
    tweet_draft = focus_text_on_terms(text, matched_terms, 240)

    clubs: list[str] = []
    if has_strong_jaga_term(matched_terms) or any(marker in excerpt.lower() for marker in JAGA_MARKERS):
        clubs.append("Jagiellonia Białystok")

    if not has_strong_jaga_term(matched_terms):
        action = "monitor"
        importance = min(3, relevance + 1)
    elif relevance >= 7:
        action = "article"
        importance = min(10, relevance + 1)
    elif relevance >= 5:
        action = "tweet"
        importance = min(10, relevance + 1)
    else:
        action = "monitor"
        importance = min(10, relevance + 1)

    claim = {
        "topic": "Jagiellonia - wzmianka w segmencie",
        "claim": claim_text,
        "claim_type": "analysis",
        "quote": quote,
        "entities": matched_terms,
        "people": [],
        "clubs": clubs,
        "tone": "neutral",
        "confidence": "low",
        "importance_score": importance,
        "action": action,
        "tweet_draft": tweet_draft,
        "article_angle": f"Kontekst: {segment.get('video_title') or ''}".strip(),
    }
    return json.dumps({"claims": [claim]}, ensure_ascii=False)


def parse_model_response(text: str) -> dict[str, Any]:
    """Parse and validate the raw model response into a dict with 'claims'."""
    if text is None:
        raise ValueError("Empty model response")

    cleaned = text.strip()
    # Strip markdown code fences such as ```json ... ``` if present.
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    cleaned = cleaned.strip()

    if not cleaned:
        raise ValueError("Empty model response after cleanup")

    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Model response is not a JSON object")
    if "claims" not in data:
        raise ValueError("Model response missing 'claims' key")
    if not isinstance(data["claims"], list):
        raise ValueError("'claims' is not a list")
    return data


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(value)]


def _clamp_choice(value: Any, allowed: set[str], default: str) -> str:
    if isinstance(value, str) and value.strip().lower() in allowed:
        return value.strip().lower()
    return default


def _coerce_importance(value: Any) -> int:
    try:
        score = int(round(float(value)))
    except (TypeError, ValueError):
        score = 1
    return max(1, min(10, score))


def normalize_claim(raw_claim: dict[str, Any]) -> dict[str, Any]:
    """Normalize one raw claim dict into a DB-ready record."""
    return {
        "topic": (raw_claim.get("topic") or "").strip() or None,
        "claim": (raw_claim.get("claim") or "").strip(),
        "claim_type": _clamp_choice(raw_claim.get("claim_type"), VALID_CLAIM_TYPES, "analysis"),
        "quote": (raw_claim.get("quote") or "").strip() or None,
        "entities": json.dumps(_coerce_str_list(raw_claim.get("entities")), ensure_ascii=False),
        "people": json.dumps(_coerce_str_list(raw_claim.get("people")), ensure_ascii=False),
        "clubs": json.dumps(_coerce_str_list(raw_claim.get("clubs")), ensure_ascii=False),
        "tone": _clamp_choice(raw_claim.get("tone"), VALID_TONES, "neutral"),
        "confidence": _clamp_choice(raw_claim.get("confidence"), VALID_CONFIDENCE, "low"),
        "importance_score": _coerce_importance(raw_claim.get("importance_score")),
        "action": _clamp_choice(raw_claim.get("action"), VALID_ACTIONS, "monitor"),
        "tweet_draft": (raw_claim.get("tweet_draft") or "").strip() or None,
        "article_angle": (raw_claim.get("article_angle") or "").strip() or None,
    }


def delete_existing_claims(conn, segment_id: int) -> None:
    conn.execute("DELETE FROM transcript_claims WHERE segment_id = ?", (segment_id,))


def update_segment_claims_status(conn, segment_id: int, status: str) -> None:
    conn.execute(
        "UPDATE transcript_segments SET claims_status = ? WHERE segment_id = ?",
        (status, segment_id),
    )


def insert_claims(
    conn,
    segment: dict[str, Any],
    claims: list[dict[str, Any]],
    source_model: str,
) -> int:
    created_at = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for claim in claims:
        if not claim["claim"]:
            continue

        clip_command = ""
        if claim["importance_score"] >= CLIP_IMPORTANCE_THRESHOLD:
            clip_command = build_clip_command(
                segment.get("video_url") or "",
                segment.get("start_seconds") or 0.0,
                segment.get("end_seconds") or 0.0,
                segment.get("video_id") or "",
            )

        conn.execute(
            """
            INSERT INTO transcript_claims (
                segment_id, video_id, channel_name, video_title, video_url,
                start_time, end_time, start_seconds, end_seconds,
                topic, claim, claim_type, quote,
                entities, people, clubs,
                tone, confidence, importance_score, action,
                tweet_draft, article_angle, clip_command,
                source_model, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
            """,
            (
                segment["segment_id"],
                segment["video_id"],
                segment.get("channel_name"),
                segment.get("video_title"),
                segment.get("video_url"),
                segment.get("start_time"),
                segment.get("end_time"),
                segment.get("start_seconds"),
                segment.get("end_seconds"),
                claim["topic"],
                claim["claim"],
                claim["claim_type"],
                claim["quote"],
                claim["entities"],
                claim["people"],
                claim["clubs"],
                claim["tone"],
                claim["confidence"],
                claim["importance_score"],
                claim["action"],
                claim["tweet_draft"],
                claim["article_angle"],
                clip_command,
                source_model,
                created_at,
            ),
        )
        inserted += 1
    return inserted


def get_model_response(segment: dict[str, Any], opts: argparse.Namespace) -> tuple[str, str]:
    """Return (raw_response, source_model) for a segment."""
    if opts.mock:
        return generate_mock_response(segment), "mock"
    raise RuntimeError(LLM_NOT_IMPLEMENTED_MSG)


def process_segment(
    conn,
    segment: dict[str, Any],
    opts: argparse.Namespace,
) -> dict[str, Any]:
    segment_id = segment["segment_id"]
    claims_status = "claim_error"
    claims_created = 0

    try:
        raw_response, source_model = get_model_response(segment, opts)
        parsed = parse_model_response(raw_response)
        raw_claims = parsed["claims"][:MAX_CLAIMS_PER_SEGMENT]
        normalized = [normalize_claim(c) for c in raw_claims if isinstance(c, dict)]
        normalized = [c for c in normalized if c["claim"]]

        delete_existing_claims(conn, segment_id)
        if normalized:
            claims_created = insert_claims(conn, segment, normalized, source_model)
            claims_status = "processed" if claims_created else "no_claims"
        else:
            claims_status = "no_claims"

        update_segment_claims_status(conn, segment_id, claims_status)
        conn.commit()
        logger.info(
            "Segment %s -> %s (%d claim(s))", segment_id, claims_status, claims_created
        )
    except Exception as exc:  # noqa: BLE001 - keep processing other segments
        logger.exception("Claim extraction failed for segment %s: %s", segment_id, exc)
        claims_status = "claim_error"
        try:
            update_segment_claims_status(conn, segment_id, "claim_error")
            conn.commit()
        except Exception as db_exc:  # noqa: BLE001
            logger.exception("DB update failed for segment %s: %s", segment_id, db_exc)
            conn.rollback()

    return {
        "segment_id": segment_id,
        "video_id": segment.get("video_id"),
        "start_time": segment.get("start_time"),
        "end_time": segment.get("end_time"),
        "claims_created": claims_created,
        "claims_status": claims_status,
    }


def process_segment_dry_run(segment: dict[str, Any]) -> dict[str, Any]:
    return {
        "segment_id": segment["segment_id"],
        "video_id": segment.get("video_id"),
        "start_time": segment.get("start_time"),
        "end_time": segment.get("end_time"),
        "claims_created": 0,
        "claims_status": "dry_run",
    }


def print_prompt_previews(segments: list[dict[str, Any]], count: int) -> None:
    if count <= 0 or not segments:
        return
    print("\n--- prompt preview (stderr) ---", file=sys.stderr)
    for idx, segment in enumerate(segments[:count], start=1):
        prompt = build_claims_prompt(segment)
        print(
            f"[{idx}] segment_id={segment['segment_id']} video={segment.get('video_id')}\n"
            f"{prompt}\n--- end prompt {idx} ---\n",
            file=sys.stderr,
        )


def build_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "checked_segments_count": len(results),
        "processed_segments_count": sum(r["claims_status"] == "processed" for r in results),
        "no_claims_segments_count": sum(r["claims_status"] == "no_claims" for r in results),
        "claim_error_count": sum(r["claims_status"] == "claim_error" for r in results),
        "claims_created_count": sum(r["claims_created"] for r in results),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        validate_run_mode(args)

        if args.dry_run:
            conn = connect_readonly()
        else:
            conn = connect_db()

        try:
            segments = get_candidate_segments(conn, args.min_score, args.limit)
            logger.info(
                "Selected %d candidate segment(s) (min_score=%d, limit=%d)",
                len(segments),
                args.min_score,
                args.limit,
            )
            print_prompt_previews(segments, int(args.preview_prompts))

            if args.dry_run:
                logger.info("Dry-run mode: read-only DB, no writes")
                results = [process_segment_dry_run(s) for s in segments]
            else:
                results = [process_segment(conn, s, args) for s in segments]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - top-level guard for a CLI script
        logger.exception("Claim extraction failed: %s", exc)
        print(
            json.dumps(
                {
                    "checked_segments_count": 0,
                    "processed_segments_count": 0,
                    "no_claims_segments_count": 0,
                    "claim_error_count": 0,
                    "claims_created_count": 0,
                    "results": [],
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    summary = build_summary(results)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    logger.info(
        "Done: %d checked, %d processed, %d no_claims, %d errors, %d claims",
        summary["checked_segments_count"],
        summary["processed_segments_count"],
        summary["no_claims_segments_count"],
        summary["claim_error_count"],
        summary["claims_created_count"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
