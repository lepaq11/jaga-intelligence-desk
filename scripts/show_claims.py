#!/usr/bin/env python3
"""Print editorial claims from SQLite in a human-readable terminal format."""
from __future__ import annotations

import argparse
import sys

from claims_query import add_claim_filters, fetch_claims


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Show transcript claims from the database.")
    add_claim_filters(parser, default_limit=20)
    return parser.parse_args(argv)


def _val(claim: dict, key: str) -> str:
    value = claim.get(key)
    if value is None or value == "":
        return "—"
    return str(value)


def format_claim_block(claim: dict, index: int, total: int) -> str:
    lines = [
        "=" * 80,
        (
            f"[{index}/{total}] claim_id={_val(claim, 'claim_id')} | "
            f"score={_val(claim, 'importance_score')} | "
            f"action={_val(claim, 'action')} | "
            f"status={_val(claim, 'status')}"
        ),
        f"channel_name: {_val(claim, 'channel_name')}",
        f"video_title:  {_val(claim, 'video_title')}",
        f"video_url:    {_val(claim, 'video_url')}",
        f"time:         {_val(claim, 'start_time')} - {_val(claim, 'end_time')}",
        f"topic:        {_val(claim, 'topic')}",
        f"claim_type:   {_val(claim, 'claim_type')}",
        f"confidence:   {_val(claim, 'confidence')}",
        f"claim:        {_val(claim, 'claim')}",
        f"quote:        {_val(claim, 'quote')}",
        f"tweet_draft:  {_val(claim, 'tweet_draft')}",
        f"article_angle: {_val(claim, 'article_angle')}",
        f"clip_command: {_val(claim, 'clip_command')}",
        "=" * 80,
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        claims = fetch_claims(args)
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not claims:
        print("No claims matched the filters.")
        return 0

    print(f"Showing {len(claims)} claim(s)\n")
    for idx, claim in enumerate(claims, start=1):
        print(format_claim_block(claim, idx, len(claims)))
        if idx < len(claims):
            print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
