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
    parser.add_argument(
        "--all-claims",
        action="store_true",
        help="Process all claims regardless of status/action/min-score.",
    )
    parser.add_argument(
        "--only-without-assets",
        action="store_true",
        help="Only process claims without existing assets.",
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
        WHERE 1=1
    """
    params: list[Any] = []

    claim_id = getattr(args, "claim_id", None)
    if claim_id:
        sql += " AND c.claim_id = ?"
        params.append(claim_id)
    else:
        all_claims = getattr(args, "all_claims", False)
        if not all_claims:
            sql += " AND COALESCE(c.importance_score, 0) >= ?"
            params.append(args.min_score)

            if args.action != "all":
                sql += " AND c.action = ?"
                params.append(args.action)

            if args.status != "all":
                sql += " AND c.status = ?"
                params.append(args.status)

        if args.video_id:
            sql += " AND c.video_id = ?"
            params.append(args.video_id)

        only_without = getattr(args, "only_without_assets", False)
        if only_without:
            sql += """ AND NOT EXISTS (
                SELECT 1 FROM claim_assets a 
                WHERE a.claim_id = c.claim_id 
                AND a.asset_type = 'clip_mp4' 
                AND a.status IN ('created', 'pending', 'uploaded', 'skipped_exists')
            )"""

        sql += " ORDER BY c.importance_score DESC, c.claim_id DESC LIMIT ?"
        params.append(args.limit)

    conn = connect_db()
    try:
        cur = conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()
