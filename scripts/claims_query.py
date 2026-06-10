"""Shared claim listing / export query helpers."""
from __future__ import annotations

import argparse
from typing import Any

from common import connect_db

DEFAULT_LIMIT = 20
DEFAULT_MIN_SCORE = 1

ACTION_CHOICES = ("all", "tweet", "article", "monitor", "ignore")
STATUS_CHOICES = (
    "all",
    "new",
    "needs_verification",
    "tweet_candidate",
    "article_candidate",
    "rejected",
    "used_tweet",
    "used_article",
    "archived",
    "reviewed",
    "ignored",
)

DISPLAY_FIELDS = (
    "claim_id",
    "channel_name",
    "video_title",
    "video_url",
    "start_time",
    "end_time",
    "topic",
    "claim",
    "claim_type",
    "quote",
    "confidence",
    "importance_score",
    "action",
    "tweet_draft",
    "article_angle",
    "clip_command",
    "status",
)

CSV_FIELDS = DISPLAY_FIELDS + ("video_id", "segment_id", "tone", "created_at")


def add_claim_filters(parser: argparse.ArgumentParser, default_limit: int = DEFAULT_LIMIT) -> None:
    parser.add_argument("--limit", type=int, default=default_limit)
    parser.add_argument("--min-score", type=int, default=DEFAULT_MIN_SCORE)
    parser.add_argument(
        "--action",
        choices=ACTION_CHOICES,
        default="all",
        help="Filter by action (default: all).",
    )
    parser.add_argument(
        "--status",
        choices=STATUS_CHOICES,
        default="all",
        help="Filter by claim status (default: all).",
    )
    parser.add_argument(
        "--video-id",
        default=None,
        help="Filter by video_id (optional).",
    )


def fetch_claims(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Load claims from SQLite with optional filters."""
    sql = """
        SELECT
            c.claim_id,
            c.segment_id,
            c.video_id,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time,
            c.end_time,
            c.start_seconds,
            c.end_seconds,
            c.topic,
            c.claim,
            c.claim_type,
            c.quote,
            c.confidence,
            c.importance_score,
            c.action,
            c.tweet_draft,
            c.article_angle,
            c.clip_command,
            c.status,
            c.tone,
            c.created_at
        FROM transcript_claims c
        LEFT JOIN videos v ON v.video_id = c.video_id
        WHERE COALESCE(c.importance_score, 0) >= ?
    """
    params: list[Any] = [args.min_score]

    if args.action != "all":
        sql += " AND c.action = ?"
        params.append(args.action)

    if args.status != "all":
        sql += " AND c.status = ?"
        params.append(args.status)

    if args.video_id:
        sql += " AND c.video_id = ?"
        params.append(args.video_id)

    sql += " ORDER BY c.importance_score DESC, c.claim_id DESC LIMIT ?"
    params.append(args.limit)

    conn = connect_db()
    try:
        cur = conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()
