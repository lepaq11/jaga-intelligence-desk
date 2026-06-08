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

from common import CONFIG_DIR, connect_db, setup_logging

PROMPT_TEMPLATE_PATH = CONFIG_DIR / "prompts" / "article_draft.md"

logger = setup_logging("create_article_draft")

GEMINI_API_KEY_MISSING_MSG = (
    "GEMINI_API_KEY is not set. Export it before using --provider gemini."
)
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_TEMPERATURE = 0.3
DUPLICATE_MESSAGE = "Draft with the same claim set/title/angle already exists."

EXCLUDED_CLAIM_STATUSES = frozenset({"rejected", "archived", "ignored"})

DEFAULT_PROMPT_TEMPLATE = """Jesteś redaktorem JagaUpdates. Na podstawie claimów JSON poniżej napisz szkic artykułu po polsku.
Nie zmyślaj faktów. Claimy z validation_warning traktuj ostrożnie.

Tytuł roboczy: {working_title}
Kierunek: {working_angle}

CLAIMY:
{claims_json}

Zwróć JSON: title, lead, summary, angle, body, used_claim_ids, verification_notes, source_notes.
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
            c.claim_id, c.topic, c.claim, c.quote, c.article_angle,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time, c.end_time, c.start_seconds,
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


def claims_for_prompt(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payload = []
    for c in claims:
        item = {
            "claim_id": c["claim_id"],
            "topic": c.get("topic"),
            "claim": c.get("claim"),
            "quote": c.get("quote"),
            "article_angle": c.get("article_angle"),
            "channel_name": c.get("channel_name"),
            "video_title": c.get("video_title"),
            "video_url": c.get("video_url"),
            "start_time": c.get("start_time"),
            "end_time": c.get("end_time"),
            "status": c.get("status"),
            "confidence": c.get("confidence"),
            "importance_score": c.get("importance_score"),
            "validation_warning": c.get("validation_warning"),
        }
        if item.get("validation_warning"):
            item["editorial_note"] = "WYMAGA WERYFIKACJI — nie traktuj jako pewnika"
        payload.append(item)
    return payload


def build_prompt(
    claims: list[dict[str, Any]],
    *,
    working_title: str,
    working_angle: str,
) -> str:
    template = load_prompt_template()
    return template.format(
        working_title=working_title or "(brak — wybierz z claimów)",
        working_angle=working_angle or "(brak — wyprowadź z materiału)",
        claims_json=json.dumps(claims_for_prompt(claims), ensure_ascii=False, indent=2),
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
    claims: list[dict[str, Any]],
    *,
    working_title: str,
    working_angle: str,
) -> dict[str, Any]:
    title = working_title or (claims[0].get("topic") or "Szkic artykułu JagaUpdates")
    lead_claim = claims[0].get("claim") or ""
    body_parts = [f"# {title}", "", lead_claim, ""]
    for c in claims:
        body_parts.append(f"### {c.get('topic') or 'Wątek'}")
        body_parts.append(c.get("claim") or "")
        if c.get("quote"):
            body_parts.append(f'„{c["quote"][:400]}…”')
        src = " · ".join(
            x
            for x in [
                c.get("channel_name"),
                c.get("video_title"),
                f"{c.get('start_time')}–{c.get('end_time')}",
            ]
            if x
        )
        if src:
            body_parts.append(f"({src})")
        body_parts.append("")
    body_parts.append("## Źródła / timestampy")
    for idx, c in enumerate(claims, 1):
        body_parts.append(
            f"{idx}. {c.get('channel_name') or '—'}, „{c.get('video_title') or '—'}”, "
            f"{c.get('start_time') or '—'}–{c.get('end_time') or '—'}, {c.get('video_url') or '—'}"
        )
    verification = [
        f"claim #{c['claim_id']}: {c['validation_warning']}"
        for c in claims
        if c.get("validation_warning")
    ]
    return {
        "title": title,
        "lead": lead_claim[:500],
        "summary": lead_claim[:200],
        "angle": working_angle or (claims[0].get("article_angle") or ""),
        "body": "\n".join(body_parts),
        "used_claim_ids": [c["claim_id"] for c in claims],
        "verification_notes": verification,
        "source_notes": [f"claim #{c['claim_id']}" for c in claims],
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
        "used_claim_ids": draft.get("used_claim_ids"),
        "status": status,
        "provider": provider,
        "model": source_model,
        "dry_run": dry_run,
    }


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
                claims, working_title=args.title, working_angle=args.angle
            )
            if args.provider == "mock":
                draft = generate_mock_draft(
                    claims, working_title=args.title, working_angle=args.angle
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
