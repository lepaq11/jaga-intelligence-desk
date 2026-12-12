#!/usr/bin/env python3
"""Download subtitles / transcripts (VTT) for discovered videos.

Picks videos from SQLite where ``transcript_status = 'not_started'`` and runs
yt-dlp in subtitles-only mode (no video download). For each video it updates
the row with one of: ``downloaded``, ``no_transcript``, ``download_deferred`` or
``download_error`` and, when a
VTT file is saved, stores its project-relative path in ``transcript_path``.

Polish material prefers ``pl-orig`` (original captions) over plain ``pl``.

On VM / Google Cloud, optionally place Netscape cookies at
``secrets/youtube-cookies.txt``. The script adds ``--cookies`` when that file
exists, plus ``--remote-components ejs:github`` and ``--ignore-no-formats-error``
for subtitle-only downloads.

Only stdout carries the JSON result.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

from common import (
    PROJECT_ROOT,
    RAW_TRANSCRIPTS_DIR,
    connect_db,
    fetch_stream_upload_date,
    normalize_stream_upload_date_from_mapping,
    setup_logging,
    update_video_upload_date,
)

logger = setup_logging("download_subtitles")

DEFAULT_LIMIT = 5
YT_DLP_TIMEOUT_SECONDS = 120

SUB_LANGS = "pl-orig,pl.*,pl,en-orig,en.*,en"
COOKIES_PATH = PROJECT_ROOT / "secrets" / "youtube-cookies.txt"
REMOTE_COMPONENTS = "ejs:github"
NO_VTT_AFTER_SUCCESS_MSG = "yt-dlp finished but no VTT file was created"

NO_SUBTITLE_MARKERS = (
    "no subtitles",
    "there are no subtitles for the requested languages",
    "there are no subtitles",
    "has no automatic captions",
)

SKIP_REASON_NO_SUBTITLES = "no_requested_subtitles"
SKIP_REASON_DEFERRED_SUBS = "only_live_chat_or_subtitles_not_ready"

LIVE_STREAM_HINTS = (
    "#live",
    " live ",
    "live stream",
    "stream",
    "na żywo",
    "transmisja",
    "premiere",
)

DOWNLOADABLE_SUB_MARKERS = (
    ".pl.vtt",
    ".en.vtt",
    "pl-orig",
    "en-orig",
    "writing video subtitles",
    "downloading subtitles",
)

LIVE_EVENT_NOT_STARTED_MARKERS = (
    "this live event will begin",
    "premieres in",
    "live event will begin",
    "this video is upcoming",
    "this live event is scheduled",
)

LIVE_EVENT_NOT_STARTED_NOTE = (
    "Live event has not started yet. Try again after it starts or after it ends."
)
SKIP_REASON_LIVE_EVENT = "live_event_not_started"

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
    parser.add_argument(
        "--ignore-live-status",
        action="store_true",
        default=False,
        help="If --force is used, ignores the live status check if actual subtitles exist.",
    )
    return parser.parse_args(argv)


def get_video_row(conn, video_id: str) -> dict[str, Any] | None:
    cur = conn.execute(
        """
        SELECT video_id, title, url, channel_id, channel_name,
               transcript_status, transcript_path, source_kind, discovered_at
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
                   transcript_status, transcript_path, source_kind, discovered_at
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
                   transcript_status, transcript_path, source_kind, discovered_at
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
    if status == "download_deferred":
        return (
            "transcript_status is 'download_deferred' (scheduled live — use Resume download "
            "or --force to retry)"
        )
    eligible = ", ".join(DOWNLOAD_ELIGIBLE_STATUSES)
    return (
        f"transcript_status is {status!r} "
        f"(eligible for download: {eligible}; use --force to retry)"
    )


def resolve_cookies() -> tuple[bool, str | None]:
    """Return (use_cookies, warning). Never reads or logs cookie contents."""
    if not COOKIES_PATH.exists():
        return False, None
    if not COOKIES_PATH.is_file():
        rel = COOKIES_PATH.relative_to(PROJECT_ROOT).as_posix()
        return False, f"{rel} exists but is not a regular file — cookies will not be used"
    try:
        if COOKIES_PATH.stat().st_size == 0:
            return False, "secrets/youtube-cookies.txt is empty — cookies will not be used"
        if not os.access(COOKIES_PATH, os.R_OK):
            return False, (
                "secrets/youtube-cookies.txt is not readable — cookies will not be used"
            )
    except OSError as exc:
        return False, f"Cannot access secrets/youtube-cookies.txt — cookies will not be used ({exc})"
    return True, None


def yt_dlp_diagnostics(*, cookies_used: bool) -> dict[str, Any]:
    return {
        "cookies_used": cookies_used,
        "remote_components_enabled": True,
        "ignore_no_formats_error": True,
    }


def build_yt_dlp_metadata_cmd(url: str) -> tuple[list[str], dict[str, Any]]:
    """Build yt-dlp command for metadata probe only."""
    cookies_used, cookies_warning = resolve_cookies()
    if cookies_warning:
        logger.warning(cookies_warning)

    cmd = [
        "yt-dlp",
        "--dump-json",
        "--remote-components",
        REMOTE_COMPONENTS,
        "--ignore-no-formats-error",
        "--skip-download",
    ]
    if cookies_used:
        cmd.extend(["--cookies", str(COOKIES_PATH)])
    cmd.append(url)
    return cmd, yt_dlp_diagnostics(cookies_used=cookies_used)


def build_yt_dlp_cmd(url: str) -> tuple[list[str], dict[str, Any]]:
    """Build yt-dlp command for subtitles-only download (NO --dump-json)."""
    cookies_used, cookies_warning = resolve_cookies()
    if cookies_warning:
        logger.warning(cookies_warning)

    output_template = str(RAW_TRANSCRIPTS_DIR / "%(id)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--remote-components",
        REMOTE_COMPONENTS,
        "--ignore-no-formats-error",
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        SUB_LANGS,
        "--sub-format",
        "vtt/best",
        "-o",
        output_template,
    ]
    if cookies_used:
        cmd.extend(["--cookies", str(COOKIES_PATH)])
    cmd.append(url)
    return cmd, yt_dlp_diagnostics(cookies_used=cookies_used)


def run_yt_dlp_metadata(url: str) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run yt-dlp metadata probe to dump json."""
    cmd, diagnostics = build_yt_dlp_metadata_cmd(url)
    logger.info("Metadata probe command: %s", " ".join(cmd))
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=YT_DLP_TIMEOUT_SECONDS,
        check=False,
    )
    if result.stderr:
        logger.debug("yt-dlp metadata stderr: %s", result.stderr.strip())
    return result, diagnostics


def run_yt_dlp_subs(url: str) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run yt-dlp to fetch only subtitles (no video) into transcripts/raw/."""
    cmd, diagnostics = build_yt_dlp_cmd(url)
    logger.info("Subtitle download command: %s", " ".join(cmd))
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=YT_DLP_TIMEOUT_SECONDS,
        check=False,
    )
    if result.stderr:
        logger.debug("yt-dlp subtitles stderr: %s", result.stderr.strip())
    return result, diagnostics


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


def yt_dlp_output_text(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout or ''}\n{result.stderr or ''}"


def only_live_chat_available(output: str) -> bool:
    """True when yt-dlp lists subtitles but only live_chat (json)."""
    lower = (output or "").lower()
    if "live_chat" not in lower:
        return False
    if "available subtitles" not in lower and "available automatic captions" not in lower:
        return False
    if any(marker in lower for marker in DOWNLOADABLE_SUB_MARKERS):
        return False
    for line in lower.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "available subtitles" in stripped or "available automatic captions" in stripped:
            continue
        if "live_chat" in stripped:
            continue
        if any(tok in stripped for tok in ("vtt", "srt", "pl-orig", "en-orig", "polish", "polski")):
            return False
    return True


def has_no_subtitle_indicators(output: str) -> bool:
    lower = (output or "").lower()
    if any(marker in lower for marker in NO_SUBTITLE_MARKERS):
        return True
    return only_live_chat_available(output)


def looks_like_live_or_stream(video: dict[str, Any], output: str) -> bool:
    blob = " ".join(
        str(video.get(key) or "")
        for key in ("title", "url", "source_kind", "channel_name")
    )
    lower = f"{blob}\n{output or ''}".lower()
    if (video.get("source_kind") or "").lower() in {"streams", "live", "stream"}:
        return True
    if "live_chat" in lower:
        return True
    return any(hint in lower for hint in LIVE_STREAM_HINTS)


def build_subtitle_diagnostic(output: str, *, skip_reason: str) -> str:
    lower = (output or "").lower()
    if skip_reason == SKIP_REASON_LIVE_EVENT:
        return LIVE_EVENT_NOT_STARTED_NOTE
    if "has no automatic captions" in lower:
        return "yt-dlp: video has no automatic captions for requested languages."
    if "there are no subtitles for the requested languages" in lower:
        return "yt-dlp: no subtitles for requested languages."
    if only_live_chat_available(output):
        return "yt-dlp: only live_chat subtitles available (not downloadable VTT)."
    if "no subtitles" in lower:
        return "yt-dlp: no subtitles available."
    if skip_reason == SKIP_REASON_DEFERRED_SUBS:
        return "Subtitles not ready yet or only live_chat metadata available."
    return "yt-dlp finished without VTT; requested subtitle languages unavailable."


def classify_missing_vtt(
    video: dict[str, Any],
    output: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str, str] | None:
    """Map missing VTT + yt-dlp output to status, skip_reason, diagnostic."""
    if metadata is None:
        metadata = {}
    
    live_status = metadata.get("live_status")
    scheduled_start = metadata.get("scheduled_start")
    
    # 1. Upcoming check
    is_future_scheduled = False
    if scheduled_start:
        try:
            val = scheduled_start.replace("Z", "+00:00") if "Z" in scheduled_start else scheduled_start
            dt = datetime.fromisoformat(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt > datetime.now(timezone.utc):
                is_future_scheduled = True
        except Exception:
            pass
            
    is_upcoming = (live_status in ("upcoming", "is_upcoming")) or is_future_scheduled or looks_like_live_event_not_started(output)
    if is_upcoming:
        start_val = metadata.get("release_timestamp") or metadata.get("scheduled_start")
        start_str = ""
        if start_val:
            try:
                # If start_val is numeric timestamp
                dt = datetime.fromtimestamp(float(start_val), tz=timezone.utc)
                dt_warsaw = dt.astimezone(ZoneInfo("Europe/Warsaw"))
                start_str = dt_warsaw.strftime("%H:%M")
            except Exception:
                # Fallback to iso string parsing
                try:
                    val = str(start_val).replace("Z", "+00:00") if "Z" in str(start_val) else str(start_val)
                    dt = datetime.fromisoformat(val)
                    dt_warsaw = dt.astimezone(ZoneInfo("Europe/Warsaw"))
                    start_str = dt_warsaw.strftime("%H:%M")
                except Exception:
                    pass
        if not start_str:
            start_str = "scheduled time"
        diag = f"Stream starts at {start_str} Europe/Warsaw. Try after it ends."
        return (
            "download_deferred",
            SKIP_REASON_LIVE_EVENT,
            diag,
        )

    # 2. Ended Live check (must run before live now)
    is_was_live = (live_status in ("was_live", "post_live")) or (metadata.get("was_live") is True)
    if is_was_live:
        subs_dict = metadata.get("subtitles") or {}
        autos_dict = metadata.get("automatic_captions") or {}
        has_live_chat = ("live_chat" in subs_dict) or ("live_chat" in autos_dict) or only_live_chat_available(output)
        
        sub_keys = [k for k in subs_dict.keys() if k != "live_chat"]
        auto_keys = [k for k in autos_dict.keys() if k != "live_chat"]
        has_other_subs = len(sub_keys) > 0 or len(auto_keys) > 0
        
        if has_live_chat and not has_other_subs:
            return (
                "only_live_chat_or_subtitles_not_ready",
                "post_live_only_live_chat",
                "Stream has ended. Only live chat is available (no downloadable captions/subtitles).",
            )
            
        return (
            "post_live_captions_not_visible_to_ytdlp",
            "post_live_captions_not_visible_to_ytdlp",
            "Stream has ended, but yt-dlp does not currently see captions/subtitles. YouTube may still be processing captions, or a PO token/newer yt-dlp may be required.",
        )

    # 3. Live now check
    is_live = False
    if (live_status in ("live", "is_live")) or (metadata.get("is_live") is True):
        is_live = True
    elif live_status not in ("none", None):
        is_live = False
    else:
        is_live = only_live_chat_available(output) or looks_like_live_or_stream(video, output)
        
    if is_live:
        return (
            "only_live_chat_or_subtitles_not_ready",
            SKIP_REASON_DEFERRED_SUBS,
            "Program is currently live. Captions/transcript may be unavailable until after the stream ends.",
        )

    # 4. Standard no subtitles check
    if not has_no_subtitle_indicators(output):
        return None
    return (
        "no_transcript",
        SKIP_REASON_NO_SUBTITLES,
        build_subtitle_diagnostic(output, skip_reason=SKIP_REASON_NO_SUBTITLES),
    )


def looks_like_live_event_not_started(output: str) -> bool:
    text = (output or "").lower()
    return any(marker in text for marker in LIVE_EVENT_NOT_STARTED_MARKERS)


def maybe_fill_upload_date(
    conn,
    video: dict[str, Any],
    metadata: dict[str, Any] | None,
) -> str | None:
    """Fill videos.upload_date when missing, preferring stream release_* fields."""
    existing = str(video.get("upload_date") or "").strip()
    if existing:
        return existing
    dated = normalize_stream_upload_date_from_mapping(metadata)
    if not dated:
        dated = fetch_stream_upload_date(
            video["video_id"],
            url=video.get("url"),
        )
    if not dated:
        return None
    update_video_upload_date(conn, video["video_id"], dated)
    conn.commit()
    video["upload_date"] = dated
    logger.info("Filled upload_date=%s for %s", dated, video["video_id"])
    return dated


def update_video(
    conn,
    video_id: str,
    status: str,
    transcript_path: str | None,
    live_status: str | None = None,
    scheduled_start: str | None = None,
    subtitle_diagnostic: str | None = None,
    skip_reason: str | None = None,
) -> None:
    processed_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        UPDATE videos
        SET transcript_status = ?,
            transcript_path = ?,
            processed_at = ?,
            live_status = ?,
            scheduled_start = ?,
            subtitle_diagnostic = ?,
            skip_reason = ?
        WHERE video_id = ?
        """,
        (
            status,
            transcript_path,
            processed_at,
            live_status,
            scheduled_start,
            subtitle_diagnostic,
            skip_reason,
            video_id,
        ),
    )
    conn.commit()


def result_from_existing(
    video: dict[str, Any],
    vtt: Path,
    *,
    skipped_existing: bool = True,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    lang = lang_rank_and_code(vtt, video["video_id"])[1]
    rel = relative_path(vtt)
    payload = {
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
    payload.update(
        diagnostics or yt_dlp_diagnostics(cookies_used=resolve_cookies()[0])
    )
    return payload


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


def process_video(conn, video: dict[str, Any], *, force: bool = False, ignore_live_status: bool = False) -> dict[str, Any]:
    """Download subtitles for a single video and update its DB row."""
    video_id = video["video_id"]
    status = "error"
    transcript_path: str | None = None
    selected_sub_lang: str | None = None
    downloaded_files: list[str] = downloaded_files_relative(video_id)
    skipped_existing = False
    error_message: str | None = None
    skip_reason: str | None = None
    subtitle_diagnostic: str | None = None
    raw_subtitles_status: str | None = None
    diagnostics = yt_dlp_diagnostics(cookies_used=False)
    live_status: str | None = None
    scheduled_start: str | None = None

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

        # 1. Run metadata probe first
        meta_result, diagnostics = run_yt_dlp_metadata(video["url"])
        meta_output = yt_dlp_output_text(meta_result)

        metadata = {}
        if meta_result.stdout and meta_result.stdout.strip():
            try:
                metadata = json.loads(meta_result.stdout.strip().splitlines()[0])
            except Exception as e:
                logger.warning("Failed to parse yt-dlp metadata JSON: %s", e)

        # Log fields as requested by user
        if metadata:
            subs = list(metadata.get("subtitles", {}).keys())
            auto_caps = list(metadata.get("automatic_captions", {}).keys())
            logger.info(
                "Metadata %s: live_status=%s, is_live=%s, was_live=%s, duration=%s, upload_date=%s, timestamp=%s, release_timestamp=%s, subtitles=%s, automatic_captions=%s",
                video_id, metadata.get("live_status"), metadata.get("is_live"), metadata.get("was_live"),
                metadata.get("duration"), metadata.get("upload_date"), metadata.get("timestamp"),
                metadata.get("release_timestamp"), subs, auto_caps
            )

        try:
            maybe_fill_upload_date(conn, video, metadata)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not fill upload_date for %s: %s", video_id, exc)

        live_status = metadata.get("live_status")
        db_live_status = f"{live_status} (is_live={metadata.get('is_live')}, was_live={metadata.get('was_live')})" if metadata else None
        scheduled_val = metadata.get("release_timestamp") or metadata.get("scheduled_start")
        if scheduled_val:
            try:
                scheduled_start = datetime.fromtimestamp(float(scheduled_val), tz=timezone.utc).isoformat()
            except Exception:
                try:
                    val = str(scheduled_val).replace("Z", "+00:00") if "Z" in str(scheduled_val) else str(scheduled_val)
                    scheduled_start = datetime.fromisoformat(val).isoformat()
                except Exception:
                    scheduled_start = str(scheduled_val)

        if live_status is None:
            if metadata.get("is_live") is True:
                live_status = "live"
            elif metadata.get("was_live") is True:
                live_status = "was_live"

        # Check preflight conditions based on metadata & meta_output
        is_was_live = (live_status in ("was_live", "post_live")) or (metadata.get("was_live") is True)
        
        is_future_scheduled = False
        if scheduled_start:
            try:
                val = scheduled_start.replace("Z", "+00:00") if "Z" in scheduled_start else scheduled_start
                dt = datetime.fromisoformat(val)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt > datetime.now(timezone.utc):
                    is_future_scheduled = True
            except Exception:
                pass
                
        is_upcoming = (live_status in ("upcoming", "is_upcoming")) or is_future_scheduled or looks_like_live_event_not_started(meta_output)
        
        # Determine if we have real captions
        has_real_captions = False
        if metadata:
            subs = metadata.get("subtitles") or {}
            auto_caps = metadata.get("automatic_captions") or {}
            for k in list(subs.keys()) + list(auto_caps.keys()):
                if k != "live_chat":
                    has_real_captions = True
                    break

        # Override was_live based on duration and captions
        if metadata.get("was_live") is True or (metadata.get("duration") and has_real_captions):
            is_was_live = True

        is_live = False
        if is_was_live:
            is_live = False
        elif (live_status in ("live", "is_live")) or (metadata.get("is_live") is True):
            is_live = True
        elif live_status not in ("none", None):
            is_live = False
        else:
            is_live = only_live_chat_available(meta_output) or looks_like_live_or_stream(video, meta_output)

        if not has_real_captions and metadata and metadata.get("automatic_captions") and "live_chat" in metadata.get("automatic_captions", {}):
            is_live = True

        if force and ignore_live_status and has_real_captions:
            is_live = False
            is_upcoming = False

        if is_upcoming:
            start_str = ""
            if scheduled_val:
                try:
                    dt = datetime.fromtimestamp(float(scheduled_val), tz=timezone.utc)
                    dt_warsaw = dt.astimezone(ZoneInfo("Europe/Warsaw"))
                    start_str = dt_warsaw.strftime("%H:%M")
                except Exception:
                    try:
                        val = str(scheduled_val).replace("Z", "+00:00") if "Z" in str(scheduled_val) else str(scheduled_val)
                        dt = datetime.fromisoformat(val)
                        dt_warsaw = dt.astimezone(ZoneInfo("Europe/Warsaw"))
                        start_str = dt_warsaw.strftime("%H:%M")
                    except Exception:
                        pass
            if not start_str:
                start_str = "scheduled time"
            diag = f"Stream starts at {start_str} Europe/Warsaw. Try after it ends."
            status = "download_deferred"
            skip_reason = SKIP_REASON_LIVE_EVENT
            subtitle_diagnostic = diag
            raw_subtitles_status = skip_reason
            logger.info("Preflight: Video %s is upcoming. Deferring download. (%s)", video_id, diag)

        elif is_live:
            status = "only_live_chat_or_subtitles_not_ready"
            skip_reason = SKIP_REASON_DEFERRED_SUBS
            subtitle_diagnostic = "Program is currently live. Captions/transcript may be unavailable until after the stream ends."
            raw_subtitles_status = skip_reason
            logger.info("Preflight: Video %s is currently live. Deferring download.", video_id)

        else:
            # Not upcoming or live, proceed to actual subtitle download
            result, diagnostics = run_yt_dlp_subs(video["url"])
            yt_output = yt_dlp_output_text(result)
            downloaded_files = downloaded_files_relative(video_id)
            vtt = select_best_vtt(video_id)

            if vtt is not None:
                transcript_path = relative_path(vtt)
                selected_sub_lang = lang_rank_and_code(vtt, video_id)[1]
                status = "downloaded"
                logger.info(
                    "Downloaded VTT for %s -> %s (lang=%s, files=%d, cookies_used=%s)",
                    video_id,
                    transcript_path,
                    selected_sub_lang,
                    len(downloaded_files),
                    diagnostics["cookies_used"],
                )
            else:
                classified = classify_missing_vtt(video, yt_output, metadata)
                if classified:
                    status, skip_reason, subtitle_diagnostic = classified
                    transcript_path = None
                    selected_sub_lang = None
                    downloaded_files = []
                    raw_subtitles_status = skip_reason
                    logger.info(
                        "%s: no VTT — %s (%s)",
                        video_id,
                        status,
                        skip_reason,
                    )
                elif result.returncode == 0:
                    status = "download_error"
                    error_message = NO_VTT_AFTER_SUCCESS_MSG
                    logger.warning(
                        "%s for %s (cookies_used=%s)",
                        NO_VTT_AFTER_SUCCESS_MSG,
                        video_id,
                        diagnostics["cookies_used"],
                    )
                elif result.returncode != 0:
                    status = "download_error"
                    err_tail = (result.stderr or "").strip().splitlines()
                    error_message = (
                        err_tail[-1][:300] if err_tail else f"exit code {result.returncode}"
                    )
                    logger.error(
                        "yt-dlp error for %s (rc=%s): %s",
                        video_id,
                        result.returncode,
                        error_message,
                    )
    except subprocess.TimeoutExpired:
        status = "download_error"
        error_message = "yt-dlp timed out"
        logger.error("yt-dlp timed out for %s", video_id)
    except Exception as exc:  # noqa: BLE001
        status = "error"
        error_message = str(exc)
        logger.exception("Unexpected error for %s: %s", video_id, exc)

    try:
        # Check for PO token warning
        output_to_check = ""
        if "yt_output" in locals() and yt_output:
            output_to_check += yt_output
        if "meta_output" in locals() and meta_output:
            output_to_check += meta_output
            
        po_warn = "po token" in output_to_check.lower()
        if po_warn:
            warning_suffix = " (Warning: PO token missing/required)"
            if subtitle_diagnostic:
                if warning_suffix not in subtitle_diagnostic:
                    subtitle_diagnostic += warning_suffix
            else:
                subtitle_diagnostic = "Warning: PO token missing/required"
    except Exception as check_exc:
        logger.exception("Failed to check for PO token warning: %s", check_exc)

    try:
        update_video(
            conn,
            video_id,
            status,
            transcript_path,
            live_status=db_live_status,
            scheduled_start=scheduled_start,
            subtitle_diagnostic=subtitle_diagnostic,
            skip_reason=skip_reason,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to update DB for %s: %s", video_id, exc)

    payload: dict[str, Any] = {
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
    payload.update(diagnostics)

    # Capture debug fields when no VTT is created
    if status in ("download_deferred", "no_transcript", "download_error", "error"):
        payload["live_status"] = live_status
        payload["is_live"] = (metadata.get("is_live") is True) if metadata else False
        payload["was_live"] = (metadata.get("was_live") is True) if metadata else False
        
        subs_dict = metadata.get("subtitles") or {} if metadata else {}
        autos_dict = metadata.get("automatic_captions") or {} if metadata else {}
        payload["subtitles_keys"] = list(subs_dict.keys())
        payload["automatic_captions_keys"] = list(autos_dict.keys())
        
        payload["selected_sub_lang"] = selected_sub_lang
        payload["reason_for_defer"] = skip_reason
        
        yt_version = None
        if metadata and metadata.get("_version"):
            yt_version = metadata["_version"].get("version")
        payload["yt_dlp_version"] = yt_version
        
        output_to_check = ""
        if "yt_output" in locals() and yt_output:
            output_to_check += yt_output
        if "meta_output" in locals() and meta_output:
            output_to_check += meta_output
        payload["missing_po_token_warning"] = "po token" in output_to_check.lower()

    if status in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
        payload["status"] = "deferred"
        payload["downloaded_files"] = []
        payload["transcript_path"] = None
    if status in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready", "no_transcript"):
        payload["downloaded_files"] = []
        payload["transcript_path"] = None
        if skip_reason:
            payload["skip_reason"] = skip_reason
        if subtitle_diagnostic:
            payload["subtitle_diagnostic"] = subtitle_diagnostic
        if raw_subtitles_status:
            payload["raw_subtitles_status"] = raw_subtitles_status
    if error_message:
        payload["error_message"] = error_message
    return payload


def build_summary(
    results: list[dict[str, Any]],
    *,
    video_id: str | None = None,
    skip_reason: str | None = None,
) -> dict[str, Any]:
    cookies_used, _ = resolve_cookies()
    summary: dict[str, Any] = {
        "checked_videos_count": len(results),
        "downloaded_count": sum(r["transcript_status"] == "downloaded" for r in results),
        "no_transcript_count": sum(
            r["transcript_status"] == "no_transcript" for r in results
        ),
        "error_count": sum(
            r["transcript_status"] in ("error", "download_error") for r in results
        ),
        "deferred_count": sum(
            r["transcript_status"] in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready") for r in results
        ),
        "cookies_used": cookies_used,
        "remote_components_enabled": True,
        "ignore_no_formats_error": True,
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
        summary["cookies_used"] = bool(first.get("cookies_used", cookies_used))
        if first.get("skip_reason"):
            summary["skip_reason"] = first.get("skip_reason")
        if first.get("subtitle_diagnostic"):
            summary["subtitle_diagnostic"] = first.get("subtitle_diagnostic")
        if first.get("raw_subtitles_status"):
            summary["raw_subtitles_status"] = first.get("raw_subtitles_status")
        if first.get("transcript_status") in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready", "no_transcript"):
            summary["transcript_path"] = None
            summary["downloaded_files"] = []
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
                process_video(conn, v, force=args.force, ignore_live_status=args.ignore_live_status) for v in videos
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
        "Done: %d checked, %d downloaded, %d deferred, %d no_transcript, %d error",
        summary["checked_videos_count"],
        summary["downloaded_count"],
        summary.get("deferred_count", 0),
        summary["no_transcript_count"],
        summary["error_count"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
