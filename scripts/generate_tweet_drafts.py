#!/usr/bin/env python3
"""Generate social media tweet drafts for Jagiellonia claims.

Supports mock (deterministic) and gemini (two-step classification & draft prompts) providers.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

# Resolve project root and setup paths
from ai_config import load_gemini_model
from common import CONFIG_DIR, connect_db, setup_logging
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

logger = setup_logging("generate_tweet_drafts")

TWEET_CATEGORY_PROMPT_PATH = CONFIG_DIR / "prompts" / "tweet_category.md"
TWEET_DRAFT_PROMPT_PATH = CONFIG_DIR / "prompts" / "tweet_draft.md"

GEMINI_API_KEY_MISSING_MSG = (
    "GEMINI_API_KEY is not set. Export it before using --provider gemini."
)
DEFAULT_GEMINI_MODEL = load_gemini_model()
DEFAULT_GEMINI_TEMPERATURE = 0.2


def clean_quote(quote: str) -> str:
    """Remove common speech fillers and clean spacing."""
    if not quote:
        return ""
    # Remove fillers like yyy, eee, no i
    noise = ["yyy", "eee", "no i"]
    cleaned = quote
    for n in noise:
        cleaned = re.sub(r'\b' + n + r'\b', '', cleaned, flags=re.IGNORECASE)
    # Clean up double commas, spaces around commas, etc.
    cleaned = re.sub(r',\s*,', ',', cleaned)  # remove double commas separated by spaces
    cleaned = re.sub(r'\s+,', ',', cleaned)   # remove space before comma
    cleaned = re.sub(r',+', ',', cleaned)      # merge multiple commas
    cleaned = re.sub(r'^\s*,', '', cleaned)    # remove leading comma
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned


def ensure_uncertainty(text: str) -> str:
    """Ensure uncertainty indicators are present for rumors/speculations."""
    lower_text = text.lower()
    markers = ["według", "ma ", "może", "jest rozważany", "prowadził rozmowy", "prawdopodob", "spekulac", "doniesien"]
    if not any(m in lower_text for m in markers):
        return f"Według doniesień: {text}"
    return text


def make_firm(text: str) -> str:
    """Remove common uncertainty indicators for official/firm posts."""
    markers = ["według doniesień:", "według doniesień", "prawdopodobnie", "może "]
    cleaned = text
    for m in markers:
        cleaned = re.sub(r'\b' + m + r'\b', '', cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def generate_mock_tweets(claim_data: dict[str, Any], max_chars: int = 280) -> dict[str, Any]:
    """Deterministically generate JagaUpdates-style tweet drafts for tests/mocking."""
    claim_id = claim_data.get("claim_id")
    claim = claim_data.get("claim") or ""
    quote = claim_data.get("quote") or ""
    topic = claim_data.get("topic") or ""
    claim_type = claim_data.get("claim_type") or ""
    validation_warning = claim_data.get("validation_warning") or ""

    # 1. Topic type classification
    is_transfer = False
    transfer_keywords = ["transfer", "kontrakt", "odejś", "przyjś", "oferta", "rozmow", "medycz", "wykup", "wypożycz"]
    if any(k in topic.lower() or k in claim.lower() or k in quote.lower() for k in transfer_keywords):
        is_transfer = True
        topic_type = "transfer"
    else:
        if any(k in topic.lower() or k in claim.lower() for k in ["budżet", "finans", "wycen", "pieniądz", "kwot", "milion"]):
            topic_type = "finance"
        elif any(k in topic.lower() or k in claim.lower() for k in ["terminarz", "kalendarz", "obóz", "mecz", "fixtures"]):
            topic_type = "schedule"
        elif any(k in topic.lower() or k in claim.lower() for k in ["mecz", "wynik", "kontuzj", "skład"]):
            topic_type = "match"
        elif any(k in topic.lower() or k in claim.lower() for k in ["dyrektor", "prezes", "sztab", "strategia", "akademia", "zarząd"]):
            topic_type = "club"
        else:
            topic_type = "person"

    # 2. Format type classification
    is_official = False
    is_update = False
    is_rumour = False

    if "oficjalnie" in claim.lower() or "oficjalnie" in quote.lower() or claim_type == "official":
        is_official = True
        format_type = "official"
    elif "update" in claim.lower() or "update" in quote.lower():
        is_update = True
        format_type = "update"
    elif "statystyk" in claim.lower() or "liczba" in claim.lower() or "rekord" in claim.lower():
        format_type = "stat"
    elif quote and any(k in quote.lower() or k in claim.lower() or k in (claim_data.get("channel_name") or "").lower() for k in ["dziennikarz", "podaje", "informuje", "włodarczyk", "meczyki", "donosi"]):
        format_type = "journalist_quote"
    elif quote:
        format_type = "person_quote"
    else:
        format_type = "short_news"

    if claim_type in ("rumor", "speculation") or bool(validation_warning):
        is_rumour = True

    cleaned_quote = clean_quote(quote)

    # Apply distance / firmness
    base_text = claim
    if is_rumour:
        base_text = ensure_uncertainty(base_text)
    elif is_official:
        base_text = make_firm(base_text)

    if cleaned_quote:
        if format_type == "person_quote":
            base_text = f'"{cleaned_quote}"'
        elif format_type == "journalist_quote":
            base_text = f'{base_text}: "{cleaned_quote}"'

    base_text = re.sub(r'\s+', ' ', base_text).strip()

    # Prefixes
    prefix = ""
    if is_official:
        prefix = "OFICJALNIE: "
    elif is_update:
        prefix = "UPDATE: "
    elif format_type == "journalist_quote":
        prefix = "Według doniesień: "
    elif format_type == "person_quote":
        prefix = "🟡🔴 "

    # Build primary, short, punchy
    primary = f"{prefix}{base_text}"
    short = f"{prefix}{claim}"
    punchy = f"🚨 {prefix}{base_text} 🟡🔴" if (is_official or is_transfer) else f"{prefix}{base_text}!"

    # Handle uncertainty in text if rumor/speculation
    if is_rumour:
        primary = ensure_uncertainty(primary)
        short = ensure_uncertainty(short)
        punchy = ensure_uncertainty(punchy)

    # Ensure max_chars constraint
    def limit_chars(text: str) -> str:
        if len(text) > max_chars:
            return text[:max_chars-3].strip() + "..."
        return text

    primary = limit_chars(primary)
    short = limit_chars(short)
    punchy = limit_chars(punchy)

    source_used = claim_data.get("channel_name") or "JagaUpdates"
    risk_flags = []
    if is_rumour:
        risk_flags.append("rumor")
        risk_flags.append("unconfirmed")
    if validation_warning:
        risk_flags.append("quote_requires_verification")

    editor_note = f"Deterministic draft generated using Mock provider (Topic: {topic_type}, Format: {format_type})."

    res = {
        "claim_id": claim_id,
        "format_type": format_type,
        "topic_type": topic_type,
        "primary": primary,
        "short": short,
        "punchy": punchy,
        "source_used": source_used,
        "risk_flags": risk_flags,
        "editor_note": editor_note
    }
    return validate_and_sanitize_drafts(res, claim_data)


def sanitize_unsupported_role(text: str) -> str:
    """Remove unsupported role phrases followed or preceded by name, or alone."""
    phrases_to_strip = [
        r"właściciel\w*\s+jagiellonii,?\s*",
        r"prezes\w*\s+jagiellonii,?\s*",
        r"dyrektor\w*(?:\s+sportow\w*)?\s+jagiellonii,?\s*",
        r"zawodnik\w*\s+jagiellonii,?\s*",
        r"piłkarz\w*\s+jagiellonii,?\s*",
        r"pomocnik\w*\s+jagiellonii,?\s*",
        r"trener\w*\s+jagiellonii,?\s*",
        r"szkoleniowiec\w*\s+jagiellonii,?\s*",
    ]
    cleaned = text
    for p in phrases_to_strip:
        cleaned = re.sub(p, "", cleaned, flags=re.IGNORECASE)
    # Clean up double/multiple spaces
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned


def validate_and_sanitize_drafts(draft: dict[str, Any], claim_data: dict[str, Any]) -> dict[str, Any]:
    """Validation pass that flags or rewrites drafts containing unsupported role attributions."""
    fields = ["primary", "short", "punchy"]
    claim_text = (claim_data.get("claim") or "").lower()
    quote_text = (claim_data.get("quote") or "").lower()
    topic_text = (claim_data.get("topic") or "").lower()

    role_patterns = {
        "właściciel jagiellonii": [r"właściciel\w*\s+jagiellonii"],
        "prezes jagiellonii": [r"prezes\w*\s+jagiellonii"],
        "dyrektor jagiellonii": [r"dyrektor\w*(?:\s+sportow\w*)?\s+jagiellonii"],
        "zawodnik jagiellonii": [
            r"zawodnik\w*\s+jagiellonii",
            r"piłkarz\w*\s+jagiellonii",
            r"pomocnik\w*\s+jagiellonii",
        ],
        "trener jagiellonii": [r"trener\w*\s+jagiellonii", r"szkoleniowiec\w*\s+jagiellonii"],
    }

    # Whitelist maps unambiguous folded names → role keys (config/people.yaml, current only).
    # Shared surnames like „Kucharski” are omitted from the map.
    from people_config import label_mentioned_in_text, tweet_role_whitelist

    whitelist_roles = tweet_role_whitelist()
    role_context_markers = (
        "dyrektor", "pomocnik", "zawodnik", "piłkarz", "pilkarz", "trener", "prezes", "szkoleniowiec",
    )
    source_blob = f"{quote_text} {claim_text} {topic_text}"
    has_role_context = any(m in source_blob for m in role_context_markers)

    flagged = False
    details = []

    for field in fields:
        val = draft.get(field)
        if not val:
            continue

        for role_key, patterns in role_patterns.items():
            for pattern in patterns:
                if re.search(pattern, val, re.IGNORECASE):
                    # Check if supported in the source
                    in_source = (
                        re.search(pattern, claim_text, re.IGNORECASE) or
                        re.search(pattern, quote_text, re.IGNORECASE) or
                        re.search(pattern, topic_text, re.IGNORECASE)
                    )
                    # Whitelist only for unambiguous labels (full name etc.).
                    # Bare shared surnames never whitelist a role; require full name
                    # in the quote/claim or an explicit role cue in the source.
                    in_whitelist = False
                    for name, roles in whitelist_roles.items():
                        if role_key not in roles:
                            continue
                        if not label_mentioned_in_text(name, val):
                            continue
                        if " " in name.strip():
                            if label_mentioned_in_text(name, quote_text) or label_mentioned_in_text(
                                name, claim_text
                            ) or has_role_context:
                                in_whitelist = True
                                break
                        else:
                            # Unique single-token label (e.g. Siemieniec).
                            in_whitelist = True
                            break

                    if not in_source and not in_whitelist:
                        flagged = True
                        details.append(f"unsupported role phrase '{role_key}' in {field}")
                        
                        # Sanitize by removing the unsupported role phrase
                        sanitized = sanitize_unsupported_role(val)
                        draft[field] = sanitized

    if flagged:
        risk_flags = draft.setdefault("risk_flags", [])
        if "unsupported_role_attribution" not in risk_flags:
            risk_flags.append("unsupported_role_attribution")

        draft["editor_note"] = "Do not assign a club-owner role unless explicitly supported by the source."

    return draft


def get_model_response_gemini(prompt: str, model: str, temperature: float) -> str:
    """Call Gemini API via google.genai and return text content."""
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


def generate_gemini_tweets(
    claim_data: dict[str, Any],
    model: str = DEFAULT_GEMINI_MODEL,
    temperature: float = DEFAULT_GEMINI_TEMPERATURE,
    max_chars: int = 280,
) -> dict[str, Any]:
    """Call Gemini to run two-step classification and draft generation."""
    # 1. Prepare input JSON for classification
    input_fields = {
        "claim_id": claim_data.get("claim_id"),
        "claim": claim_data.get("claim") or "",
        "quote": claim_data.get("quote") or "",
        "topic": claim_data.get("topic") or "",
        "claim_type": claim_data.get("claim_type") or "",
        "confidence": claim_data.get("confidence") or "",
        "importance_score": claim_data.get("importance_score") or "",
        "source_name": claim_data.get("channel_name") or "",
        "source_handle": "",
        "channel_name": claim_data.get("channel_name") or "",
        "video_title": claim_data.get("video_title") or "",
        "video_url": claim_data.get("video_url") or "",
        "start_time": claim_data.get("start_time") or "",
        "article_angle": claim_data.get("article_angle") or "",
        "validation_warning": claim_data.get("validation_warning") or "",
    }

    # Format the category prompt
    category_prompt_template = TWEET_CATEGORY_PROMPT_PATH.read_text(encoding="utf-8")
    category_prompt = category_prompt_template.replace(
        "{input_json}", json.dumps(input_fields, ensure_ascii=False, indent=2)
    )

    category_response_raw = get_model_response_gemini(category_prompt, model, temperature).strip()
    if category_response_raw.startswith("```"):
        category_response_raw = re.sub(
            r"^```[a-zA-Z]*\n|```$", "", category_response_raw, flags=re.MULTILINE
        ).strip()

    try:
        category_data = json.loads(category_response_raw)
    except Exception as e:
        logger.warning("Failed to parse classification JSON from Gemini. Falling back. Error: %s", e)
        mock_fallback = generate_mock_tweets(claim_data, max_chars)
        category_data = {
            "format_type": mock_fallback["format_type"],
            "topic_type": mock_fallback["topic_type"],
            "reason": f"Fallback: JSON parsing failed: {e}",
        }

    # Derive boolean indicators
    format_type = category_data.get("format_type") or "short_news"
    topic_type = category_data.get("topic_type") or "other"

    is_official = (format_type == "official")
    is_update = (format_type == "update")
    is_rumour = (
        format_type == "journalist_quote"
        or claim_data.get("claim_type") in ("rumor", "speculation")
        or bool(claim_data.get("validation_warning"))
    )

    # 2. Prepare input JSON for draft generation
    draft_fields = dict(input_fields)
    draft_fields.update({
        "is_official": is_official,
        "is_update": is_update,
        "is_rumour": is_rumour,
        "max_chars": max_chars,
    })

    draft_prompt_template = TWEET_DRAFT_PROMPT_PATH.read_text(encoding="utf-8")
    draft_prompt = draft_prompt_template.replace(
        "{input_json}", json.dumps(draft_fields, ensure_ascii=False, indent=2)
    )

    draft_response_raw = get_model_response_gemini(draft_prompt, model, temperature).strip()
    if draft_response_raw.startswith("```"):
        draft_response_raw = re.sub(
            r"^```[a-zA-Z]*\n|```$", "", draft_response_raw, flags=re.MULTILINE
        ).strip()

    try:
        draft_data = json.loads(draft_response_raw)
    except Exception as e:
        logger.warning("Failed to parse draft JSON from Gemini. Falling back. Error: %s", e)
        mock_fallback = generate_mock_tweets(claim_data, max_chars)
        mock_fallback["editor_note"] = f"Fallback: Draft JSON parsing failed: {e}"
        return mock_fallback

    # Inject claim_id and taxonomy if missing
    draft_data["claim_id"] = claim_data.get("claim_id")
    if "format_type" not in draft_data:
        draft_data["format_type"] = format_type
    if "topic_type" not in draft_data:
        draft_data["topic_type"] = topic_type

    return validate_and_sanitize_drafts(draft_data, claim_data)


def generate_tweets_for_claim(
    claim_id: int,
    provider: str,
    conn: sqlite3.Connection | None = None,
    model: str = DEFAULT_GEMINI_MODEL,
    temperature: float = DEFAULT_GEMINI_TEMPERATURE,
    max_chars: int = 280,
) -> dict[str, Any]:
    """Load claim data from database and generate tweet drafts."""
    close_db = False
    if conn is None:
        conn = connect_db()
        close_db = True

    try:
        row = conn.execute(
            """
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
            WHERE c.claim_id = ?
            """,
            (claim_id,)
        ).fetchone()

        if not row:
            raise ValueError(f"Claim ID {claim_id} not found in database")

        claim_data = dict(row)
    finally:
        if close_db:
            conn.close()

    if provider == "mock":
        return generate_mock_tweets(claim_data, max_chars)
    elif provider == "gemini":
        return generate_gemini_tweets(claim_data, model, temperature, max_chars)
    else:
        raise ValueError(f"Unknown provider: {provider}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate social media tweet drafts based on claims.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--claim-id", type=int, help="Single claim ID to process")
    group.add_argument("--claim-ids", type=str, help="Comma-separated claim IDs to process")
    parser.add_argument(
        "--provider", choices=("gemini", "mock"), default="gemini",
        help="LLM provider: gemini or mock"
    )
    parser.add_argument("--model", default=DEFAULT_GEMINI_MODEL, help="Gemini model name")
    parser.add_argument("--temperature", type=float, default=DEFAULT_GEMINI_TEMPERATURE, help="Gemini temperature")
    parser.add_argument("--max-chars", type=int, default=280, help="Max draft characters limit")

    args = parser.parse_args()

    claim_ids = []
    if args.claim_id is not None:
        claim_ids = [args.claim_id]
    elif args.claim_ids:
        claim_ids = [int(x.strip()) for x in args.claim_ids.split(",") if x.strip()]

    results = []
    conn = connect_db()
    try:
        for cid in claim_ids:
            try:
                res = generate_tweets_for_claim(
                    cid,
                    args.provider,
                    conn=conn,
                    model=args.model,
                    temperature=args.temperature,
                    max_chars=args.max_chars
                )
                results.append(res)
            except Exception as e:
                logger.error("Error generating tweet draft for claim ID %d: %s", cid, e)
                sys.exit(1)
    finally:
        conn.close()

    if len(claim_ids) == 1:
        # Output single JSON object
        print(json.dumps(results[0], ensure_ascii=False, indent=2))
    else:
        # Output list of JSON objects
        print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
