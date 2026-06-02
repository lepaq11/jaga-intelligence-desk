#!/usr/bin/env python3
"""Download subtitles / transcripts (VTT) for discovered videos.

Picks videos from SQLite where ``transcript_status = 'not_started'`` and runs
yt-dlp in subtitles-only mode (no video download). For each video it updates
the row with one of: ``downloaded``, ``no_transcript`` or ``error`` and, when a
VTT file is saved, stores its project-relative path in ``transcript_path``.

Only stdout carries the JSON result. All logs go to stderr / the log file so
the JSON stays clean and parseable by n8n.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    RAW_TRANSCRIPTS_DIR,
    connect_db,
    setup_logging,
)

logger = setup_logging("download_subtitles")

DEFAULT_LIMIT = 5
# How long to wait for a single yt-dlp subtitle call before giving up.
YT_DLP_TIMEOUT_SECONDS = 120

# Substrings (lowercase) in yt-dlp output that mean "this video simply has no
# subtitles" rather than a real failure.
NO_SUBTITLE_MARKERS = (
    "no subtitles",
    "there are no subtitles",
    "no automatic captions",
    "requested format is not available",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download VTT subtitles for not_started videos."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Max number of videos to process (default: {DEFAULT_LIMIT}).",
    )
    return parser.parse_args(argv)


def get_pending_videos(conn, limit: int) -> list[dict[str, Any]]:
    """Return videos that still need a transcript download."""
    cur = conn.execute(
        """
        SELECT video_id, title, url, channel_id, channel_name
        FROM videos
        WHERE transcript_status = 'not_started'
        LIMIT ?
        """,
        (limit,),
    )
    return [dict(row) for row in cur.fetchall()]


def run_yt_dlp_subs(url: str) -> subprocess.CompletedProcess:
    """Run yt-dlp to fetch only subtitles (no video) into transcripts/raw/."""
    output_template = str(RAW_TRANSCRIPTS_DIR / "%(id)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "pl.*,pl,en.*,en",
        "--sub-format",
        "vtt/best",
        "-o",
        output_template,
        url,
    ]
    logger.info("Running: %s", " ".join(cmd))
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=YT_DLP_TIMEOUT_SECONDS,
        check=False,
    )


def find_vtt_for_video(video_id: str) -> Path | None:
    """Find the best VTT file for a video_id following the language priority.

    Priority:
      1. Polish ``<id>.pl.vtt``
      2. other Polish variants ``<id>.pl-*.vtt``
      3. English ``<id>.en.vtt``
      4. any ``<id>*.vtt``
    """
    candidates = sorted(RAW_TRANSCRIPTS_DIR.glob(f"{video_id}*.vtt"))
    if not candidates:
        return None

    def matches(suffixes: tuple[str, ...]) -> Path | None:
        for path in candidates:
            name = path.name.lower()
            if any(name.endswith(s) for s in suffixes):
                return path
        return None

    exact_pl = matches((f"{video_id.lower()}.pl.vtt",))
    if exact_pl:
        return exact_pl

    for path in candidates:
        # other polish variants like <id>.pl-PL.vtt / <id>.pl-orig.vtt
        if path.name.lower().startswith(f"{video_id.lower()}.pl"):
            return path

    exact_en = matches((f"{video_id.lower()}.en.vtt",))
    if exact_en:
        return exact_en

    return candidates[0]


def relative_path(path: Path) -> str:
    """Return a path relative to the project root (POSIX style)."""
    return path.resolve().relative_to(PROJECT_ROOT).as_posix()


def looks_like_no_subtitles(stderr: str) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in NO_SUBTITLE_MARKERS)


def update_video(conn, video_id: str, status: str, transcript_path: str | None) -> None:
    """Persist the transcript status / path / processed_at for a video."""
    processed_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        UPDATE videos
        SET transcript_status = ?, transcript_path = ?, processed_at = ?
        WHERE video_id = ?
        """,
        (status, transcript_path, processed_at, video_id),
    )
    conn.commit()


def process_video(conn, video: dict[str, Any]) -> dict[str, Any]:
    """Download subtitles for a single video and update its DB row."""
    video_id = video["video_id"]
    status = "error"
    transcript_path: str | None = None

    try:
        result = run_yt_dlp_subs(video["url"])
        vtt = find_vtt_for_video(video_id)

        if vtt is not None:
            transcript_path = relative_path(vtt)
            status = "downloaded"
            logger.info("Downloaded VTT for %s -> %s", video_id, transcript_path)
        elif result.returncode != 0 and looks_like_no_subtitles(result.stderr):
            status = "no_transcript"
            logger.info("No subtitles available for %s", video_id)
        elif result.returncode == 0:
            # yt-dlp succeeded but produced no VTT file -> treat as no transcript.
            status = "no_transcript"
            logger.info("No VTT produced for %s (no subtitles)", video_id)
        else:
            status = "error"
            logger.error(
                "yt-dlp error for %s (rc=%s): %s",
                video_id,
                result.returncode,
                (result.stderr or "").strip(),
            )
    except subprocess.TimeoutExpired:
        status = "error"
        logger.error("yt-dlp timed out for %s", video_id)
    except Exception as exc:  # noqa: BLE001 - keep processing other videos
        status = "error"
        logger.exception("Unexpected error for %s: %s", video_id, exc)

    try:
        update_video(conn, video_id, status, transcript_path)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to update DB for %s: %s", video_id, exc)

    return {
        "video_id": video_id,
        "title": video.get("title"),
        "url": video.get("url"),
        "channel_name": video.get("channel_name"),
        "transcript_status": status,
        "transcript_path": transcript_path,
    }


def build_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "checked_videos_count": len(results),
        "downloaded_count": sum(r["transcript_status"] == "downloaded" for r in results),
        "no_transcript_count": sum(
            r["transcript_status"] == "no_transcript" for r in results
        ),
        "error_count": sum(r["transcript_status"] == "error" for r in results),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        RAW_TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        conn = connect_db()
        try:
            videos = get_pending_videos(conn, args.limit)
            logger.info("Found %d video(s) with transcript_status=not_started", len(videos))
            results = [process_video(conn, v) for v in videos]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - top-level guard for a CLI script
        logger.exception("Subtitle download failed: %s", exc)
        print(
            json.dumps(
                {
                    "checked_videos_count": 0,
                    "downloaded_count": 0,
                    "no_transcript_count": 0,
                    "error_count": 0,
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
        "Done: %d checked, %d downloaded, %d no_transcript, %d error",
        summary["checked_videos_count"],
        summary["downloaded_count"],
        summary["no_transcript_count"],
        summary["error_count"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
