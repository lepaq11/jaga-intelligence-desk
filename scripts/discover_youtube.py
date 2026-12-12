#!/usr/bin/env python3
"""Discover past YouTube stream archives for each active channel.

For every active channel it runs yt-dlp in metadata-only mode
(``--flat-playlist --playlist-end N -J``) against ``kind: streams`` sources,
stores finished stream archives (``was_live`` / past) in the ``videos`` table,
and skips scheduled (``is_upcoming``) and currently live (``is_live``) entries.

Only stdout carries the JSON result. All logs go to stderr / the log file so
the JSON stays clean and parseable.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

from common import (
    CHANNELS_CONFIG_PATH,
    STREAM_DATE_BACKFILL_LIMIT,
    connect_db,
    fetch_stream_upload_date,
    load_yaml,
    normalize_stream_upload_date_from_mapping,
    setup_logging,
    update_video_upload_date,
)

logger = setup_logging("discover_youtube")

# How long to wait for a single yt-dlp metadata call before giving up.
YT_DLP_TIMEOUT_SECONDS = 120


def get_active_channels(conn) -> list[dict[str, Any]]:
    """Return active channels from YAML, fallback to DB for legacy setups."""
    config = load_yaml(CHANNELS_CONFIG_PATH)
    channels = [
        ch for ch in config.get("channels", []) if ch.get("active", True)
    ]
    if channels:
        logger.info("Loaded %d active channel(s) from YAML", len(channels))
        return channels

    logger.warning("No active channels in YAML, falling back to database")
    try:
        cur = conn.execute(
            "SELECT id, name, url, type, active, max_latest "
            "FROM channels WHERE active = 1"
        )
        db_channels = [dict(row) for row in cur.fetchall()]
        logger.info("Loaded %d active channel(s) from database", len(db_channels))
        return db_channels
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read channels from DB (%s)", exc)
        return []


def infer_source_kind(url: str) -> str:
    lowered = (url or "").lower()
    if lowered.endswith("/streams"):
        return "streams"
    if lowered.endswith("/videos"):
        return "videos"
    return "videos"


def get_channel_sources(channel: dict[str, Any]) -> list[dict[str, Any]]:
    """Return normalized source list for a channel (new + legacy format)."""
    raw_sources = channel.get("sources")
    normalized: list[dict[str, Any]] = []

    if isinstance(raw_sources, list) and raw_sources:
        for src in raw_sources:
            url = src.get("url")
            if not url:
                continue
            normalized.append(
                {
                    "kind": src.get("kind") or infer_source_kind(url),
                    "url": url,
                    "max_latest": int(src.get("max_latest", channel.get("max_latest", 3))),
                }
            )
        if normalized:
            return normalized

    legacy_url = channel.get("url")
    if legacy_url:
        normalized.append(
            {
                "kind": infer_source_kind(legacy_url),
                "url": legacy_url,
                "max_latest": int(channel.get("max_latest", 3)),
            }
        )
    return normalized


def fetch_channel_entries(url: str, max_latest: int) -> list[dict[str, Any]]:
    """Run yt-dlp in flat metadata mode and return the playlist entries."""
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--playlist-end",
        str(max_latest),
        "-J",
        url,
    ]
    logger.info("Running: %s", " ".join(cmd))

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=YT_DLP_TIMEOUT_SECONDS,
        check=True,
    )
    payload = json.loads(result.stdout)
    entries = payload.get("entries") or []
    logger.info("yt-dlp returned %d entr(ies) for %s", len(entries), url)
    return entries


def _normalize_upload_date(entry: dict[str, Any]) -> str | None:
    """Best-effort stream transmission date as YYYYMMDD (release_* preferred)."""
    return normalize_stream_upload_date_from_mapping(entry)


def resolve_upload_date(
    entry: dict[str, Any],
    *,
    video_id: str | None,
    url: str | None,
) -> str | None:
    """Use flat-playlist fields; if missing, probe the single video."""
    dated = _normalize_upload_date(entry)
    if dated:
        return dated
    if not video_id:
        return None
    logger.info("upload_date missing for %s — probing yt-dlp for real stream date", video_id)
    return fetch_stream_upload_date(video_id, url=url)


def backfill_missing_stream_dates(
    conn,
    *,
    limit: int = STREAM_DATE_BACKFILL_LIMIT,
) -> int:
    """Fill empty upload_date for existing stream rows. Returns updated count."""
    rows = conn.execute(
        """
        SELECT video_id, url FROM videos
        WHERE source_kind = 'streams'
          AND (upload_date IS NULL OR TRIM(upload_date) = '')
        ORDER BY discovered_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    updated = 0
    for row in rows:
        video_id = row["video_id"]
        dated = fetch_stream_upload_date(video_id, url=row["url"])
        if not dated:
            logger.warning("Could not backfill upload_date for %s", video_id)
            continue
        update_video_upload_date(conn, video_id, dated)
        updated += 1
        logger.info("Backfilled upload_date=%s for stream %s", dated, video_id)
        # Commit every 5 rows so a killed process still keeps most dates.
        if updated % 5 == 0:
            conn.commit()
    if updated % 5 != 0:
        conn.commit()
    return updated


UPCOMING_LIVE_STATUSES = frozenset({"is_upcoming", "upcoming"})
ACTIVE_LIVE_STATUSES = frozenset({"is_live", "live"})
PAST_LIVE_STATUSES = frozenset({"was_live", "post_live"})


def extract_live_status(entry: dict[str, Any]) -> str | None:
    """Normalize yt-dlp live flags into a single live_status string."""
    raw = entry.get("live_status")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    if entry.get("is_live") is True:
        return "is_live"
    if entry.get("was_live") is True:
        return "was_live"
    return None


def is_past_stream_archive(entry: dict[str, Any], live_status: str | None) -> bool:
    """Accept only finished stream archives — skip scheduled and currently live."""
    if live_status in UPCOMING_LIVE_STATUSES:
        return False
    if live_status in ACTIVE_LIVE_STATUSES:
        return False
    if entry.get("is_live") is True:
        return False
    if live_status in PAST_LIVE_STATUSES:
        return True
    # /streams flat entries sometimes omit live_status for older archives.
    duration = entry.get("duration")
    try:
        has_duration = duration is not None and float(duration) > 0
    except (TypeError, ValueError):
        has_duration = False
    return has_duration or entry.get("was_live") is True


def normalize_entry(
    entry: dict[str, Any], channel: dict[str, Any], source: dict[str, Any]
) -> dict[str, Any]:
    """Map a raw yt-dlp entry to our video record shape."""
    video_id = entry.get("id")
    url = entry.get("url") or (
        f"https://www.youtube.com/watch?v={video_id}" if video_id else None
    )
    duration = entry.get("duration")
    live_status = extract_live_status(entry)
    upload_date = resolve_upload_date(entry, video_id=video_id, url=url)
    return {
        "video_id": video_id,
        "title": entry.get("title"),
        "url": url,
        "upload_date": upload_date,
        "duration": int(duration) if duration is not None else None,
        "channel_id": channel["id"],
        "channel_name": channel["name"],
        "source_kind": source.get("kind"),
        "source_url": source.get("url"),
        "live_status": live_status,
    }


def video_exists(conn, video_id: str) -> bool:
    """Check whether a video_id is already stored."""
    cur = conn.execute("SELECT 1 FROM videos WHERE video_id = ?", (video_id,))
    return cur.fetchone() is not None


def insert_video(conn, video: dict[str, Any]) -> None:
    """Insert a newly discovered video with status 'discovered'."""
    discovered_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO videos (
            video_id, channel_id, channel_name, source_kind, source_url, title, url,
            upload_date, duration, discovered_at, status, live_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?)
        """,
        (
            video["video_id"],
            video["channel_id"],
            video["channel_name"],
            video["source_kind"],
            video["source_url"],
            video["title"],
            video["url"],
            video["upload_date"],
            video["duration"],
            discovered_at,
            video.get("live_status"),
        ),
    )


def discover(conn) -> dict[str, Any]:
    """Run discovery across all active channels and return a summary dict.

    Only past stream archives from ``kind: streams`` sources are inserted.
    Scheduled (``is_upcoming``) and currently live (``is_live``) entries are skipped.
    """
    channels = get_active_channels(conn)

    new_videos: list[dict[str, Any]] = []
    skipped_existing = 0
    skipped_not_past_stream = 0
    skipped_non_streams_source = 0
    channels_checked = 0
    sources_checked = 0
    dates_backfilled = 0

    try:
        dates_backfilled = backfill_missing_stream_dates(conn)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Stream date backfill failed: %s", exc)

    for channel in channels:
        channels_checked += 1
        sources = get_channel_sources(channel)
        if not sources:
            logger.warning("Skipping channel %s: no sources/url configured", channel["id"])
            continue

        for source in sources:
            if (source.get("kind") or "").strip() != "streams":
                skipped_non_streams_source += 1
                logger.info(
                    "Skipping non-streams source for %s: %s",
                    channel["id"],
                    source.get("url"),
                )
                continue

            sources_checked += 1
            try:
                entries = fetch_channel_entries(source["url"], source["max_latest"])
            except subprocess.TimeoutExpired:
                logger.error(
                    "yt-dlp timed out for channel %s source %s",
                    channel["id"],
                    source["url"],
                )
                continue
            except subprocess.CalledProcessError as exc:
                logger.error(
                    "yt-dlp failed for channel %s source %s: %s",
                    channel["id"],
                    source["url"],
                    exc.stderr,
                )
                continue
            except json.JSONDecodeError as exc:
                logger.error(
                    "Could not parse yt-dlp output for %s source %s: %s",
                    channel["id"],
                    source["url"],
                    exc,
                )
                continue

            for entry in entries:
                live_status = extract_live_status(entry)
                if not is_past_stream_archive(entry, live_status):
                    skipped_not_past_stream += 1
                    logger.info(
                        "Skipping non-archive stream %s (live_status=%s)",
                        entry.get("id"),
                        live_status,
                    )
                    continue

                video_id = entry.get("id")
                if not video_id:
                    logger.warning(
                        "Skipping entry without video_id on %s source %s",
                        channel["id"],
                        source["url"],
                    )
                    continue

                # Skip before resolve_upload_date / normalize_entry — avoid re-probing.
                if video_exists(conn, video_id):
                    skipped_existing += 1
                    logger.info("Skipping existing video %s", video_id)
                    continue

                video = normalize_entry(entry, channel, source)
                if not video["video_id"]:
                    logger.warning(
                        "Skipping entry without video_id on %s source %s",
                        channel["id"],
                        source["url"],
                    )
                    continue

                insert_video(conn, video)
                new_videos.append(video)
                logger.info(
                    "Discovered past stream %s (%s) live_status=%s from %s",
                    video["video_id"],
                    video["title"],
                    video.get("live_status"),
                    source["kind"],
                )

        conn.commit()

    return {
        "new_videos_count": len(new_videos),
        "skipped_existing_count": skipped_existing,
        "skipped_not_past_stream_count": skipped_not_past_stream,
        "skipped_non_streams_source_count": skipped_non_streams_source,
        "dates_backfilled_count": dates_backfilled,
        "channels_checked": channels_checked,
        "sources_checked": sources_checked,
        "new_videos": new_videos,
    }


def main() -> int:
    try:
        conn = connect_db()
        try:
            summary = discover(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - top-level guard for a CLI script
        logger.exception("Discovery failed: %s", exc)
        error_payload = {
            "new_videos_count": 0,
            "skipped_existing_count": 0,
            "skipped_not_past_stream_count": 0,
            "skipped_non_streams_source_count": 0,
            "dates_backfilled_count": 0,
            "channels_checked": 0,
            "sources_checked": 0,
            "new_videos": [],
            "error": str(exc),
        }
        print(json.dumps(error_payload, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    logger.info(
        "Done: %d new, %d existing, %d not-past-stream, %d non-streams-source, "
        "%d dates backfilled, %d channel(s), %d source(s)",
        summary["new_videos_count"],
        summary["skipped_existing_count"],
        summary["skipped_not_past_stream_count"],
        summary["skipped_non_streams_source_count"],
        summary["dates_backfilled_count"],
        summary["channels_checked"],
        summary["sources_checked"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
