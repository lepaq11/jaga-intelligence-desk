#!/usr/bin/env python3
"""Create a manual Jaga-related segment from a video timestamp and cue window."""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import connect_db, setup_logging
from segment_transcript import (
    CleanupOptions,
    get_cues_for_video,
    merge_cue_texts,
    parse_hms_time,
)

logger = setup_logging("manual_segment")

MANUAL_MATCHED_TERMS = ["manual_timestamp"]
DEFAULT_WINDOW_BEFORE = 120
DEFAULT_WINDOW_AFTER = 120


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a manual transcript segment around a timestamp."
    )
    parser.add_argument("--video-id", required=True, help="YouTube video_id")
    parser.add_argument(
        "--timestamp",
        required=True,
        help="Center time: seconds (75, 75.5) or MM:SS or HH:MM:SS[.ms]",
    )
    parser.add_argument(
        "--window-before",
        type=int,
        default=DEFAULT_WINDOW_BEFORE,
        help=f"Seconds before timestamp (default: {DEFAULT_WINDOW_BEFORE})",
    )
    parser.add_argument(
        "--window-after",
        type=int,
        default=DEFAULT_WINDOW_AFTER,
        help=f"Seconds after timestamp (default: {DEFAULT_WINDOW_AFTER})",
    )
    parser.add_argument(
        "--note",
        default=None,
        help="Optional editorial note stored on the segment.",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Print segment JSON preview without writing to DB.",
    )
    parser.add_argument(
        "--create",
        action="store_true",
        help="Insert segment into transcript_segments.",
    )
    parser.add_argument(
        "--extract",
        action="store_true",
        help="After --create, run extract_claims.py for the new segment_id.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "On exact duplicate segment, refresh claims_status=pending instead of "
            "failing; also allow a new segment when another manual segment overlaps "
            "the same timestamp."
        ),
    )
    parser.add_argument(
        "--provider",
        choices=("gemini", "mock"),
        default="gemini",
        help="Provider for --extract (default: gemini).",
    )
    return parser.parse_args(argv)


def parse_timestamp(value: str) -> tuple[float, str]:
    """Return (seconds, original_label). Supports plain seconds and HMS."""
    text = value.strip().replace(",", ".")
    if not text:
        raise ValueError("Empty timestamp")
    if ":" in text:
        return parse_hms_time(text), text
    return float(text), text


def video_exists(conn, video_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM videos WHERE video_id = ? LIMIT 1",
        (video_id,),
    ).fetchone()
    return row is not None


def cues_in_window(
    cues: list[dict[str, Any]],
    start_seconds: float,
    end_seconds: float,
) -> list[dict[str, Any]]:
    return [
        c
        for c in cues
        if float(c["start_seconds"]) < end_seconds and float(c["end_seconds"]) > start_seconds
    ]


def build_segment_from_cues(
    cues: list[dict[str, Any]],
    *,
    cleanup: CleanupOptions | None = None,
) -> dict[str, Any] | None:
    if not cues:
        return None
    opts = cleanup or CleanupOptions(fast_cleanup=True)
    text = merge_cue_texts(cues, opts)
    if not text.strip():
        return None
    return {
        "start_time": cues[0]["start_time"],
        "end_time": cues[-1]["end_time"],
        "start_seconds": float(cues[0]["start_seconds"]),
        "end_seconds": float(cues[-1]["end_seconds"]),
        "text": text,
        "word_count": len(text.split()),
        "char_count": len(text),
    }


def find_exact_segment(
    conn,
    video_id: str,
    start_time: str,
    end_time: str,
    text: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT segment_id, claims_status, segment_source
        FROM transcript_segments
        WHERE video_id = ? AND start_time = ? AND end_time = ? AND text = ?
        LIMIT 1
        """,
        (video_id, start_time, end_time, text),
    ).fetchone()
    return dict(row) if row else None


def find_overlapping_manual_segment(
    conn,
    video_id: str,
    timestamp_label: str,
    start_seconds: float,
    end_seconds: float,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT segment_id, claims_status, start_time, end_time
        FROM transcript_segments
        WHERE video_id = ?
          AND COALESCE(segment_source, 'auto') = 'manual_timestamp'
          AND manual_timestamp = ?
          AND start_seconds < ?
          AND end_seconds > ?
        ORDER BY segment_id DESC
        LIMIT 1
        """,
        (video_id, timestamp_label, end_seconds, start_seconds),
    ).fetchone()
    return dict(row) if row else None


def insert_manual_segment(
    conn,
    video_id: str,
    segment: dict[str, Any],
    *,
    timestamp_label: str,
    note: str | None,
) -> int:
    created_at = datetime.now(timezone.utc).isoformat()
    matched_terms = json.dumps(MANUAL_MATCHED_TERMS, ensure_ascii=False)
    cur = conn.execute(
        """
        INSERT INTO transcript_segments (
            video_id, start_time, end_time, start_seconds, end_seconds,
            text, word_count, char_count, is_jaga_related, relevance_score,
            matched_terms, claims_status, created_at,
            segment_source, manual_timestamp, manual_note
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 10, ?, 'pending', ?, ?, ?, ?)
        """,
        (
            video_id,
            segment["start_time"],
            segment["end_time"],
            segment["start_seconds"],
            segment["end_seconds"],
            segment["text"],
            segment["word_count"],
            segment["char_count"],
            matched_terms,
            created_at,
            "manual_timestamp",
            timestamp_label,
            note,
        ),
    )
    return int(cur.lastrowid)


def refresh_segment_pending(conn, segment_id: int) -> None:
    conn.execute(
        """
        UPDATE transcript_segments
        SET claims_status = 'pending'
        WHERE segment_id = ?
        """,
        (segment_id,),
    )


def run_extract_for_segment(segment_id: int, provider: str) -> dict[str, Any]:
    script = Path(__file__).resolve().parent / "extract_claims.py"
    cmd = [
        sys.executable,
        str(script),
        "--segment-id",
        str(segment_id),
        "--provider",
        provider,
    ]
    proc = subprocess.run(
        cmd,
        cwd=script.resolve().parent.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    try:
        payload = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        payload = {"error": stdout or proc.stderr or "extract_claims failed"}
    payload["return_code"] = proc.returncode
    if proc.stderr:
        payload["extract_stderr"] = proc.stderr[-4000:]
    return payload


def build_result(
    *,
    video_id: str,
    timestamp_label: str,
    timestamp_seconds: float,
    window_before: int,
    window_after: int,
    cue_count: int,
    segment: dict[str, Any] | None,
    segment_created: bool,
    segment_id: int | None = None,
    claims_status: str | None = None,
    preview_only: bool = False,
    message: str | None = None,
    duplicate: bool = False,
    segment_refreshed: bool = False,
    extract_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "video_id": video_id,
        "timestamp": timestamp_label,
        "timestamp_seconds": timestamp_seconds,
        "window_before": window_before,
        "window_after": window_after,
        "cue_count": cue_count,
        "segment_created": segment_created,
        "segment_id": segment_id,
        "claims_status": claims_status,
        "preview_text": (segment or {}).get("text", ""),
    }
    if segment:
        payload.update(
            {
                "start_time": segment["start_time"],
                "end_time": segment["end_time"],
                "char_count": segment["char_count"],
                "word_count": segment["word_count"],
            }
        )
    if preview_only:
        payload["preview_only"] = True
    if message:
        payload["message"] = message
    if duplicate:
        payload["duplicate"] = True
    if segment_refreshed:
        payload["segment_refreshed"] = True
    if extract_result is not None:
        payload["extract"] = extract_result
    return payload


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.preview and not args.create:
        print(
            json.dumps(
                {"error": "Specify --preview or --create (or both is invalid; pick one)."},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    if args.preview and args.create:
        print(
            json.dumps(
                {"error": "Use either --preview or --create, not both."},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    try:
        timestamp_seconds, timestamp_label = parse_timestamp(args.timestamp)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    window_start = max(0.0, timestamp_seconds - float(args.window_before))
    window_end = timestamp_seconds + float(args.window_after)

    conn = connect_db()
    try:
        if not video_exists(conn, args.video_id):
            print(
                json.dumps(
                    build_result(
                        video_id=args.video_id,
                        timestamp_label=timestamp_label,
                        timestamp_seconds=timestamp_seconds,
                        window_before=args.window_before,
                        window_after=args.window_after,
                        cue_count=0,
                        segment=None,
                        segment_created=False,
                        message=f"Video not found: {args.video_id}",
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1

        cues = get_cues_for_video(conn, args.video_id)
        if not cues:
            print(
                json.dumps(
                    build_result(
                        video_id=args.video_id,
                        timestamp_label=timestamp_label,
                        timestamp_seconds=timestamp_seconds,
                        window_before=args.window_before,
                        window_after=args.window_after,
                        cue_count=0,
                        segment=None,
                        segment_created=False,
                        message=(
                            f"No transcript cues found for {args.video_id}. "
                            "Download and parse subtitles first."
                        ),
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1

        window_cues = cues_in_window(cues, window_start, window_end)
        segment = build_segment_from_cues(window_cues)
        cue_count = len(window_cues)

        if not segment:
            print(
                json.dumps(
                    build_result(
                        video_id=args.video_id,
                        timestamp_label=timestamp_label,
                        timestamp_seconds=timestamp_seconds,
                        window_before=args.window_before,
                        window_after=args.window_after,
                        cue_count=cue_count,
                        segment=None,
                        segment_created=False,
                        message="No cues found around timestamp.",
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.preview:
            print(
                json.dumps(
                    build_result(
                        video_id=args.video_id,
                        timestamp_label=timestamp_label,
                        timestamp_seconds=timestamp_seconds,
                        window_before=args.window_before,
                        window_after=args.window_after,
                        cue_count=cue_count,
                        segment=segment,
                        segment_created=False,
                        preview_only=True,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        segment_id: int | None = None
        segment_created = False
        duplicate = False
        refreshed = False
        message: str | None = None
        claims_status = "pending"

        existing = find_exact_segment(
            conn,
            args.video_id,
            segment["start_time"],
            segment["end_time"],
            segment["text"],
        )
        if existing:
            segment_id = int(existing["segment_id"])
            claims_status = existing.get("claims_status") or "pending"
            if args.force:
                refresh_segment_pending(conn, segment_id)
                conn.commit()
                claims_status = "pending"
                refreshed = True
                message = f"Existing segment #{segment_id} refreshed to pending."
            else:
                duplicate = True
                message = f"Segment already exists (segment_id={segment_id})."
        else:
            overlap = find_overlapping_manual_segment(
                conn,
                args.video_id,
                timestamp_label,
                segment["start_seconds"],
                segment["end_seconds"],
            )
            if overlap and not args.force:
                segment_id = int(overlap["segment_id"])
                claims_status = overlap.get("claims_status") or "pending"
                duplicate = True
                message = (
                    f"Manual segment already exists for timestamp {timestamp_label} "
                    f"(segment_id={segment_id}). Use --force to create another."
                )
            else:
                try:
                    segment_id = insert_manual_segment(
                        conn,
                        args.video_id,
                        segment,
                        timestamp_label=timestamp_label,
                        note=args.note,
                    )
                    conn.commit()
                    segment_created = True
                except sqlite3.IntegrityError:
                    conn.rollback()
                    existing = find_exact_segment(
                        conn,
                        args.video_id,
                        segment["start_time"],
                        segment["end_time"],
                        segment["text"],
                    )
                    if existing:
                        segment_id = int(existing["segment_id"])
                        duplicate = True
                        message = f"Segment already exists (segment_id={segment_id})."
                    else:
                        raise

        extract_result: dict[str, Any] | None = None
        if args.extract and segment_id and (segment_created or refreshed or args.force):
            extract_result = run_extract_for_segment(segment_id, args.provider)

        print(
            json.dumps(
                build_result(
                    video_id=args.video_id,
                    timestamp_label=timestamp_label,
                    timestamp_seconds=timestamp_seconds,
                    window_before=args.window_before,
                    window_after=args.window_after,
                    cue_count=cue_count,
                    segment=segment,
                    segment_created=segment_created,
                    segment_id=segment_id,
                    claims_status=claims_status,
                    message=message,
                    duplicate=duplicate,
                    segment_refreshed=refreshed,
                    extract_result=extract_result,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.exception("manual_segment failed: %s", exc)
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
