#!/usr/bin/env python3
"""Local NiceGUI review panel for transcript claims."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from nicegui import run as nicegui_run
from nicegui import ui

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import connect_db  # noqa: E402

ACTION_OPTIONS = ["all", "tweet", "article", "monitor", "ignore"]
STATUS_OPTIONS = [
    "all",
    "new",
    "reviewed",
    "ignored",
    "used_tweet",
    "used_article",
    "needs_verification",
]
STATUS_UPDATE_OPTIONS = [
    "reviewed",
    "ignored",
    "needs_verification",
    "used_tweet",
    "used_article",
]
VALID_STATUS_VALUES = [status for status in STATUS_OPTIONS if status != "all"]
LIMIT = 50

_nicegui_setup = nicegui_run.setup


def setup_nicegui_without_required_process_pool() -> None:
    """Allow the local panel to start in sandboxed environments.

    This MVP does not use NiceGUI's CPU-bound helper, so it can run even when
    the OS blocks creating a process pool.
    """
    try:
        _nicegui_setup()
    except PermissionError:
        nicegui_run.process_pool = None


nicegui_run.setup = setup_nicegui_without_required_process_pool


def fetch_stats() -> dict[str, int]:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN action = 'tweet' THEN 1 ELSE 0 END) AS tweet,
                SUM(CASE WHEN action = 'article' THEN 1 ELSE 0 END) AS article,
                SUM(CASE WHEN status = 'new' THEN 1 ELSE 0 END) AS new,
                SUM(CASE WHEN status = 'needs_verification' THEN 1 ELSE 0 END) AS needs_verification
            FROM transcript_claims
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "tweet": int(row["tweet"] or 0),
            "article": int(row["article"] or 0),
            "new": int(row["new"] or 0),
            "needs_verification": int(row["needs_verification"] or 0),
        }
    finally:
        conn.close()


def fetch_claims(
    *,
    action: str,
    status: str,
    min_score: int,
    video_id: str,
    search: str,
) -> list[dict[str, Any]]:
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
            c.created_at
        FROM transcript_claims c
        LEFT JOIN videos v ON v.video_id = c.video_id
        WHERE COALESCE(c.importance_score, 0) >= ?
    """
    params: list[Any] = [min_score]

    if action != "all":
        sql += " AND c.action = ?"
        params.append(action)

    if status != "all":
        sql += " AND c.status = ?"
        params.append(status)

    if video_id.strip():
        sql += " AND c.video_id = ?"
        params.append(video_id.strip())

    if search.strip():
        term = f"%{search.strip()}%"
        sql += " AND (c.topic LIKE ? OR c.claim LIKE ? OR c.quote LIKE ?)"
        params.extend([term, term, term])

    sql += " ORDER BY c.importance_score DESC, c.claim_id DESC LIMIT ?"
    params.append(LIMIT)

    conn = connect_db()
    try:
        cur = conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def update_claim_status(claim_id: int, status: str) -> None:
    if status not in VALID_STATUS_VALUES:
        raise ValueError(f"Unsupported status: {status}")

    conn = connect_db()
    try:
        conn.execute(
            "UPDATE transcript_claims SET status = ? WHERE claim_id = ?",
            (status, claim_id),
        )
        conn.commit()
    finally:
        conn.close()


def youtube_timestamp_url(claim: dict[str, Any]) -> str:
    url = claim.get("video_url") or ""
    if not url:
        return ""

    start_seconds = claim.get("start_seconds")
    try:
        timestamp = int(float(start_seconds or 0))
    except (TypeError, ValueError):
        timestamp = 0

    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode({'t': f'{timestamp}s'})}"


def value_or_dash(value: Any) -> str:
    if value is None or value == "":
        return "-"
    return str(value)


@ui.page("/")
def main_page() -> None:
    ui.label("Jaga Intelligence Desk").classes("text-3xl font-bold mb-2")
    ui.label("Local claim review panel").classes("text-sm text-gray-500 mb-4")

    stats_row = ui.row().classes("gap-3 mb-4")
    filters_row = ui.row().classes("items-end gap-3 mb-4")
    claim_container = ui.column().classes("w-full gap-4")

    with filters_row:
        action_select = ui.select(ACTION_OPTIONS, value="all", label="action").classes("w-40")
        status_select = ui.select(STATUS_OPTIONS, value="all", label="status").classes("w-56")
        min_score_select = ui.select(list(range(1, 11)), value=1, label="min_score").classes("w-32")
        video_input = ui.input("video_id").props("clearable").classes("w-56")
        search_input = ui.input("search topic/claim/quote").props("clearable").classes("w-72")

    def render_stats() -> None:
        stats_row.clear()
        stats = fetch_stats()
        with stats_row:
            for label, value in [
                ("all claims", stats["total"]),
                ("action=tweet", stats["tweet"]),
                ("action=article", stats["article"]),
                ("status=new", stats["new"]),
                ("status=needs_verification", stats["needs_verification"]),
            ]:
                with ui.card().classes("px-4 py-3"):
                    ui.label(str(value)).classes("text-2xl font-bold")
                    ui.label(label).classes("text-xs text-gray-500")

    def render_claim_card(claim: dict[str, Any], index: int) -> None:
        youtube_url = youtube_timestamp_url(claim)
        with ui.card().classes("w-full"):
            with ui.row().classes("w-full justify-between items-start gap-4"):
                with ui.column().classes("gap-1"):
                    ui.label(
                        f"#{index} claim_id={claim['claim_id']} | "
                        f"score={value_or_dash(claim.get('importance_score'))} | "
                        f"action={value_or_dash(claim.get('action'))} | "
                        f"status={value_or_dash(claim.get('status'))}"
                    ).classes("font-bold")
                    ui.label(value_or_dash(claim.get("channel_name"))).classes("text-sm text-gray-600")
                    ui.label(value_or_dash(claim.get("video_title"))).classes("text-sm")
                    ui.label(
                        f"{value_or_dash(claim.get('start_time'))} - {value_or_dash(claim.get('end_time'))}"
                    ).classes("text-sm text-gray-600")
                if youtube_url:
                    ui.link("Open YouTube at timestamp", youtube_url, new_tab=True).classes("text-sm")

            ui.separator()
            ui.label(f"topic: {value_or_dash(claim.get('topic'))}").classes("font-semibold")
            ui.label(value_or_dash(claim.get("claim"))).classes("text-base")
            ui.label(f"quote: {value_or_dash(claim.get('quote'))}").classes("text-sm text-gray-700")
            ui.label(f"tweet_draft: {value_or_dash(claim.get('tweet_draft'))}").classes("text-sm")
            ui.label(f"article_angle: {value_or_dash(claim.get('article_angle'))}").classes("text-sm")
            ui.label(f"clip_command: {value_or_dash(claim.get('clip_command'))}").classes(
                "text-sm font-mono"
            )

            with ui.row().classes("gap-2 mt-2"):
                for next_status in STATUS_UPDATE_OPTIONS:
                    ui.button(
                        next_status,
                        on_click=lambda status=next_status, claim_id=claim["claim_id"]: set_status(
                            claim_id, status
                        ),
                    ).props("outline dense")

    def refresh_claims() -> None:
        render_stats()
        claim_container.clear()
        try:
            claims = fetch_claims(
                action=action_select.value,
                status=status_select.value,
                min_score=int(min_score_select.value),
                video_id=video_input.value or "",
                search=search_input.value or "",
            )
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Could not load claims: {exc}", type="negative")
            return

        with claim_container:
            ui.label(f"Showing {len(claims)} claim(s), limit {LIMIT}").classes("text-sm text-gray-500")
            if not claims:
                ui.label("No claims matched the filters.").classes("text-gray-500")
            for index, claim in enumerate(claims, start=1):
                render_claim_card(claim, index)

    def set_status(claim_id: int, status: str) -> None:
        try:
            update_claim_status(claim_id, status)
            ui.notify(f"Claim {claim_id} marked as {status}", type="positive")
            refresh_claims()
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Could not update claim {claim_id}: {exc}", type="negative")

    with filters_row:
        ui.button("Refresh", on_click=refresh_claims).props("color=primary")

    refresh_claims()


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(host="127.0.0.1", port=8080, title="Jaga Intelligence Desk", reload=False, show=False)
