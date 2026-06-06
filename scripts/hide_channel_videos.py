#!/usr/bin/env python3
"""Set editorial status=ignored for all videos from a channel (no deletes).

Use after disabling a channel in config/channels.yaml to clear the active queue.
Does not touch transcript_cues, transcript_segments, or transcript_claims.
"""
from __future__ import annotations

import argparse
import json
import sys

from common import connect_db, setup_logging

logger = setup_logging("hide_channel_videos")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hide all videos from a channel (videos.status = ignored)."
    )
    parser.add_argument(
        "--channel",
        required=True,
        help="Exact channel_name as stored in videos.channel_name (e.g. 'TVP Sport').",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report counts only; do not update the database.",
    )
    return parser.parse_args(argv)


def hide_channel(conn, channel_name: str, *, dry_run: bool) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status = 'discovered' THEN 1 ELSE 0 END) AS discovered,
            SUM(CASE WHEN status = 'ignored' THEN 1 ELSE 0 END) AS ignored,
            SUM(CASE WHEN status = 'archived' THEN 1 ELSE 0 END) AS archived
        FROM videos
        WHERE channel_name = ?
        """,
        (channel_name,),
    ).fetchone()
    summary = {
        "channel_name": channel_name,
        "total_videos": int(row["total"] or 0),
        "discovered_before": int(row["discovered"] or 0),
        "ignored_before": int(row["ignored"] or 0),
        "archived_before": int(row["archived"] or 0),
        "updated_count": 0,
        "dry_run": dry_run,
    }
    if dry_run or summary["total_videos"] == 0:
        return summary

    cur = conn.execute(
        """
        UPDATE videos
        SET status = 'ignored'
        WHERE channel_name = ?
          AND status != 'ignored'
        """,
        (channel_name,),
    )
    conn.commit()
    summary["updated_count"] = cur.rowcount
    logger.info(
        "Set status=ignored for %d video(s) from channel %r",
        summary["updated_count"],
        channel_name,
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    conn = connect_db()
    try:
        summary = hide_channel(conn, args.channel.strip(), dry_run=args.dry_run)
    finally:
        conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
