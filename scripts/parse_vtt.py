#!/usr/bin/env python3
"""Parse downloaded VTT files into transcript_cues rows.

Reads videos with ``transcript_status = 'downloaded'``, parses VTT cue blocks,
cleans cue text, stores cue rows in ``transcript_cues``, and updates video
status to ``parsed`` or ``parse_error``.

Only stdout carries the JSON result. All logs go to stderr / the log file so
the JSON stays clean and parseable by n8n.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import PROJECT_ROOT, connect_db, setup_logging

logger = setup_logging("parse_vtt")

DEFAULT_LIMIT = 5
TIMESTAMP_PATTERN = re.compile(
    r"(?P<start>\d{2}:\d{2}:\d{2}(?:[.,]\d{3})?)\s*-->\s*"
    r"(?P<end>\d{2}:\d{2}:\d{2}(?:[.,]\d{3})?)"
)
INLINE_VTT_TAG_PATTERN = re.compile(r"<\d{2}:\d{2}:\d{2}(?:[.,]\d{3})>")
GENERIC_TAG_PATTERN = re.compile(r"<[^>]+>")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Parse downloaded VTT files into cues.")
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Max number of videos to process (default: {DEFAULT_LIMIT}).",
    )
    return parser.parse_args(argv)


def get_downloaded_videos(conn, limit: int) -> list[dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT video_id, title, url, transcript_path
        FROM videos
        WHERE transcript_status = 'downloaded'
        LIMIT ?
        """,
        (limit,),
    )
    return [dict(row) for row in cur.fetchall()]


def timestamp_to_seconds(ts: str) -> float:
    normalized = ts.replace(",", ".")
    hours, minutes, seconds = normalized.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def normalize_whitespace(text: str) -> str:
    return " ".join(text.strip().split())


def clean_cue_line(line: str) -> str:
    line = INLINE_VTT_TAG_PATTERN.sub("", line)
    line = GENERIC_TAG_PATTERN.sub("", line)
    line = html.unescape(line)
    line = line.replace("\xa0", " ")
    return normalize_whitespace(line)


def clean_cue_lines(lines: list[str]) -> str:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        line = clean_cue_line(raw)
        if not line or line in seen:
            continue
        seen.add(line)
        cleaned.append(line)
    return " ".join(cleaned).strip()


def parse_vtt_content(content: str) -> list[dict[str, Any]]:
    cues: list[dict[str, Any]] = []
    lines = content.splitlines()
    idx = 0

    while idx < len(lines):
        line = lines[idx].strip()

        if (
            not line
            or line == "WEBVTT"
            or line.startswith("Kind:")
            or line.startswith("Language:")
        ):
            idx += 1
            continue

        if line.startswith("NOTE"):
            idx += 1
            while idx < len(lines) and lines[idx].strip():
                idx += 1
            continue

        if line.isdigit():
            idx += 1
            if idx >= len(lines):
                break
            line = lines[idx].strip()

        match = TIMESTAMP_PATTERN.search(line)
        if not match:
            idx += 1
            continue

        start_time = match.group("start")
        end_time = match.group("end")
        idx += 1

        text_lines: list[str] = []
        while idx < len(lines):
            candidate = lines[idx].strip()
            if not candidate:
                break
            if TIMESTAMP_PATTERN.search(candidate):
                break
            if candidate.isdigit():
                # Next cue id marker
                break
            text_lines.append(lines[idx])
            idx += 1

        text = clean_cue_lines(text_lines)
        if text:
            cues.append(
                {
                    "start_time": start_time,
                    "end_time": end_time,
                    "start_seconds": timestamp_to_seconds(start_time),
                    "end_seconds": timestamp_to_seconds(end_time),
                    "text": text,
                }
            )

        while idx < len(lines) and not lines[idx].strip():
            idx += 1

    return cues


def resolve_transcript_path(transcript_path: str) -> Path:
    return (PROJECT_ROOT / transcript_path).resolve()


def delete_existing_cues(conn, video_id: str) -> None:
    conn.execute("DELETE FROM transcript_cues WHERE video_id = ?", (video_id,))


def insert_cues(conn, video_id: str, cues: list[dict[str, Any]]) -> None:
    created_at = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        """
        INSERT INTO transcript_cues (
            video_id, start_time, end_time, start_seconds, end_seconds, text, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                video_id,
                cue["start_time"],
                cue["end_time"],
                cue["start_seconds"],
                cue["end_seconds"],
                cue["text"],
                created_at,
            )
            for cue in cues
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


def process_video(conn, video: dict[str, Any]) -> dict[str, Any]:
    video_id = video["video_id"]
    transcript_path = video.get("transcript_path")
    cue_count = 0
    status = "parse_error"

    try:
        if not transcript_path:
            raise FileNotFoundError("Empty transcript_path")

        file_path = resolve_transcript_path(transcript_path)
        if not file_path.exists():
            raise FileNotFoundError(f"Transcript file not found: {file_path}")

        content = file_path.read_text(encoding="utf-8", errors="replace")
        cues = parse_vtt_content(content)

        delete_existing_cues(conn, video_id)
        if cues:
            insert_cues(conn, video_id, cues)
            cue_count = len(cues)
            status = "parsed"
            logger.info("Parsed %d cue(s) for %s", cue_count, video_id)
        else:
            status = "parse_error"
            logger.warning("No cues extracted from %s", video_id)

        update_video_status(conn, video_id, status)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - continue with next video
        logger.exception("Parse failed for %s: %s", video_id, exc)
        try:
            delete_existing_cues(conn, video_id)
            update_video_status(conn, video_id, "parse_error")
            conn.commit()
        except Exception as db_exc:  # noqa: BLE001
            logger.exception("DB update failed for %s: %s", video_id, db_exc)
            conn.rollback()

    return {
        "video_id": video_id,
        "title": video.get("title"),
        "transcript_path": transcript_path,
        "transcript_status": status,
        "cue_count": cue_count,
    }


def build_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "checked_videos_count": len(results),
        "parsed_count": sum(r["transcript_status"] == "parsed" for r in results),
        "parse_error_count": sum(r["transcript_status"] == "parse_error" for r in results),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        conn = connect_db()
        try:
            videos = get_downloaded_videos(conn, args.limit)
            logger.info("Found %d video(s) with transcript_status=downloaded", len(videos))
            results = [process_video(conn, video) for video in videos]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - top-level guard for CLI script
        logger.exception("VTT parsing failed: %s", exc)
        print(
            json.dumps(
                {
                    "checked_videos_count": 0,
                    "parsed_count": 0,
                    "parse_error_count": 0,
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
        "Done: %d checked, %d parsed, %d parse_error",
        summary["checked_videos_count"],
        summary["parsed_count"],
        summary["parse_error_count"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
