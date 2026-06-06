#!/usr/bin/env python3
"""Download subtitles / transcripts (VTT) for discovered videos.

Picks videos from SQLite where ``transcript_status = 'not_started'`` and runs
yt-dlp in subtitles-only mode (no video download). For each video it updates
the row with one of: ``downloaded``, ``no_transcript`` or ``error`` and, when a
VTT file is saved, stores its project-relative path in ``transcript_path``.

Polish material prefers ``pl-orig`` (original captions) over plain ``pl``.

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
YT_DLP_TIMEOUT_SECONDS = 120

SUB_LANGS = "pl-orig,pl.*,pl,en-orig,en.*,en"

NO_SUBTITLE_MARKERS = (
    "no subtitles",
    "there are no subtitles",
    "no automatic captions",
    "requested format is not available",
)

DOWNLOAD_ELIGIBLE_STATUSES = (
    "not_started",
    "error",
    "download_error",
    "no_transcript",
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
    parser.add_argument(
        "--video-id",
        metavar="VIDEO_ID",
        help="Download subtitles only for this video (ignores --limit).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help=(
            "Re-download even when a VTT already exists or transcript_status is "
            "downloaded/parsed/segmented (explicit retry)."
        ),
    )
    return parser.parse_args(argv)


def get_video_row(conn, video_id: str) -> dict[str, Any] | None:
    cur = conn.execute(
        """
        SELECT video_id, title, url, channel_id, channel_name,
               transcript_status, transcript_path
        FROM videos
        WHERE video_id = ?
        """,
        (video_id,),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def get_videos_to_process(
    conn,
    limit: int,
    video_id: str | None = None,
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Return videos to download subtitles for."""
    if video_id and force:
        row = get_video_row(conn, video_id)
        return [row] if row else []

    placeholders = ",".join("?" * len(DOWNLOAD_ELIGIBLE_STATUSES))
    if video_id:
        cur = conn.execute(
            f"""
            SELECT video_id, title, url, channel_id, channel_name,
                   transcript_status, transcript_path
            FROM videos
            WHERE video_id = ?
              AND transcript_status IN ({placeholders})
            """,
            (video_id, *DOWNLOAD_ELIGIBLE_STATUSES),
        )
    else:
        cur = conn.execute(
            f"""
            SELECT video_id, title, url, channel_id, channel_name,
                   transcript_status, transcript_path
            FROM videos
            WHERE transcript_status IN ({placeholders})
            LIMIT ?
            """,
            (*DOWNLOAD_ELIGIBLE_STATUSES, limit),
        )
    return [dict(row) for row in cur.fetchall()]


def download_skip_reason(
    conn,
    video_id: str,
    *,
    force: bool = False,
) -> str | None:
    """Explain why a targeted video was not selected (None if eligible)."""
    row = get_video_row(conn, video_id)
    if not row:
        return f"video_id {video_id!r} not found in database"
    if force:
        return None
    status = row.get("transcript_status") or ""
    if status in DOWNLOAD_ELIGIBLE_STATUSES:
        return None
    eligible = ", ".join(DOWNLOAD_ELIGIBLE_STATUSES)
    return (
        f"transcript_status is {status!r} "
        f"(eligible for download: {eligible}; use --force to retry)"
    )


def run_yt_dlp_subs(url: str) -> subprocess.CompletedProcess:
    """Run yt-dlp to fetch only subtitles (no video) into transcripts/raw/."""
    output_template = str(RAW_TRANSCRIPTS_DIR / "%(id)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        SUB_LANGS,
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


def list_vtt_files_for_video(video_id: str) -> list[Path]:
    return sorted(RAW_TRANSCRIPTS_DIR.glob(f"{video_id}*.vtt"))


def lang_rank_and_code(path: Path, video_id: str) -> tuple[int, str]:
    """Lower rank = higher priority. Second value is selected_sub_lang code."""
    name = path.name.lower()
    vid = video_id.lower()
    if not name.startswith(vid):
        return 999, "unknown"
    suffix = name[len(vid) :]
    if suffix == ".pl-orig.vtt":
        return 0, "pl-orig"
    if suffix.startswith(".pl-") and suffix.endswith(".vtt"):
        return 1, suffix[1:-4]
    if suffix == ".pl.vtt":
        return 2, "pl"
    if suffix == ".en-orig.vtt":
        return 3, "en-orig"
    if suffix.startswith(".en-") and suffix.endswith(".vtt"):
        return 4, suffix[1:-4]
    if suffix == ".en.vtt":
        return 5, "en"
    if suffix.endswith(".vtt"):
        return 6, suffix[1:-4]
    return 999, "unknown"


def select_best_vtt(video_id: str) -> Path | None:
    """Pick VTT by language priority: pl-orig → pl.* → pl → en-orig → en.* → en."""
    candidates = list_vtt_files_for_video(video_id)
    if not candidates:
        return None
    return min(candidates, key=lambda p: lang_rank_and_code(p, video_id))


def relative_path(path: Path) -> str:
    return path.resolve().relative_to(PROJECT_ROOT).as_posix()


def downloaded_files_relative(video_id: str) -> list[str]:
    return [relative_path(p) for p in list_vtt_files_for_video(video_id)]


def looks_like_no_subtitles(stderr: str) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in NO_SUBTITLE_MARKERS)


def update_video(conn, video_id: str, status: str, transcript_path: str | None) -> None:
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


def result_from_existing(
    video: dict[str, Any],
    vtt: Path,
    *,
    skipped_existing: bool = True,
) -> dict[str, Any]:
    lang = lang_rank_and_code(vtt, video["video_id"])[1]
    rel = relative_path(vtt)
    return {
        "video_id": video["video_id"],
        "title": video.get("title"),
        "url": video.get("url"),
        "channel_name": video.get("channel_name"),
        "transcript_status": "downloaded",
        "transcript_path": rel,
        "selected_sub_lang": lang,
        "downloaded_files": downloaded_files_relative(video["video_id"]),
        "skipped_existing": skipped_existing,
    }


def should_skip_yt_dlp(video: dict[str, Any], *, force: bool) -> bool:
    """Skip yt-dlp when an on-disk VTT exists and this is not an explicit retry."""
    if force:
        return False
    status = video.get("transcript_status") or ""
    if status in DOWNLOAD_ELIGIBLE_STATUSES:
        return False
    vtt = select_best_vtt(video["video_id"])
    if vtt is None:
        return False
    return True


def process_video(conn, video: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """Download subtitles for a single video and update its DB row."""
    video_id = video["video_id"]
    status = "error"
    transcript_path: str | None = None
    selected_sub_lang: str | None = None
    downloaded_files: list[str] = downloaded_files_relative(video_id)
    skipped_existing = False

    try:
        if should_skip_yt_dlp(video, force=force):
            vtt = select_best_vtt(video_id)
            if vtt is not None:
                skipped_existing = True
                transcript_path = relative_path(vtt)
                selected_sub_lang = lang_rank_and_code(vtt, video_id)[1]
                status = "downloaded"
                logger.info(
                    "Skipping yt-dlp for %s — using existing VTT %s (%s)",
                    video_id,
                    transcript_path,
                    selected_sub_lang,
                )
                update_video(conn, video_id, status, transcript_path)
                return result_from_existing(video, vtt, skipped_existing=True)

        result = run_yt_dlp_subs(video["url"])
        downloaded_files = downloaded_files_relative(video_id)
        vtt = select_best_vtt(video_id)

        if vtt is not None:
            transcript_path = relative_path(vtt)
            selected_sub_lang = lang_rank_and_code(vtt, video_id)[1]
            status = "downloaded"
            logger.info(
                "Downloaded VTT for %s -> %s (lang=%s, files=%d)",
                video_id,
                transcript_path,
                selected_sub_lang,
                len(downloaded_files),
            )
        elif result.returncode != 0 and looks_like_no_subtitles(result.stderr):
            status = "no_transcript"
            logger.info("No subtitles available for %s", video_id)
        elif result.returncode == 0:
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
    except Exception as exc:  # noqa: BLE001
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
        "selected_sub_lang": selected_sub_lang,
        "downloaded_files": downloaded_files,
        "skipped_existing": skipped_existing,
    }


def build_summary(
    results: list[dict[str, Any]],
    *,
    video_id: str | None = None,
    skip_reason: str | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "checked_videos_count": len(results),
        "downloaded_count": sum(r["transcript_status"] == "downloaded" for r in results),
        "no_transcript_count": sum(
            r["transcript_status"] == "no_transcript" for r in results
        ),
        "error_count": sum(r["transcript_status"] == "error" for r in results),
        "results": results,
    }
    if video_id:
        summary["video_id_filter"] = video_id
    if skip_reason:
        summary["skip_reason"] = skip_reason
    if results:
        first = results[0]
        summary["transcript_path"] = first.get("transcript_path")
        summary["selected_sub_lang"] = first.get("selected_sub_lang")
        summary["downloaded_files"] = first.get("downloaded_files")
    return summary


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    skip_reason: str | None = None
    try:
        RAW_TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        conn = connect_db()
        try:
            videos = get_videos_to_process(
                conn, args.limit, args.video_id, force=args.force
            )
            if args.video_id:
                logger.info(
                    "Targeting video_id=%s (force=%s): %d match(es)",
                    args.video_id,
                    args.force,
                    len(videos),
                )
                if not videos:
                    skip_reason = download_skip_reason(
                        conn, args.video_id, force=args.force
                    )
                    if skip_reason:
                        logger.warning("Skipping download: %s", skip_reason)
            else:
                logger.info(
                    "Found %d video(s) eligible for subtitle download", len(videos)
                )
            results = [
                process_video(conn, v, force=args.force) for v in videos
            ]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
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

    summary = build_summary(
        results,
        video_id=args.video_id,
        skip_reason=skip_reason if args.video_id and not results else None,
    )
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
