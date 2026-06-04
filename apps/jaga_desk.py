#!/usr/bin/env python3
"""Local NiceGUI editorial review panel for transcript claims."""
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

# ---------------------------------------------------------------------------
# Constants & label mappings
# ---------------------------------------------------------------------------

ACTION_OPTIONS = ["all", "tweet", "article", "monitor", "ignore"]
STATUS_OPTIONS = [
    "all", "new", "reviewed", "ignored",
    "used_tweet", "used_article", "needs_verification",
]
STATUS_UPDATE_OPTIONS = [
    "reviewed", "needs_verification", "ignored", "used_tweet", "used_article",
]
VALID_STATUS_VALUES = [s for s in STATUS_OPTIONS if s != "all"]
LIMIT = 50

ACTION_LABELS: dict[str, str] = {
    "all": "Wszystkie",
    "tweet": "Tweet",
    "article": "Artykuł",
    "monitor": "Obserwuj",
    "ignore": "Ignoruj",
}
STATUS_LABELS: dict[str, str] = {
    "all": "Wszystkie",
    "new": "Nowe",
    "reviewed": "Przejrzane",
    "ignored": "Zignorowane",
    "used_tweet": "Użyto (tweet)",
    "used_article": "Użyto (artykuł)",
    "needs_verification": "Do weryfikacji",
}
STATUS_BTN_LABELS: dict[str, str] = {
    "reviewed": "Przejrzane",
    "needs_verification": "Do weryfikacji",
    "ignored": "Zignorowane",
    "used_tweet": "Użyto (tweet)",
    "used_article": "Użyto (artykuł)",
}
STATUS_COLORS: dict[str, str] = {
    "new": "blue",
    "reviewed": "positive",
    "ignored": "grey-6",
    "used_tweet": "teal",
    "used_article": "purple",
    "needs_verification": "warning",
}

# ---------------------------------------------------------------------------
# NiceGUI process-pool sandbox workaround
# ---------------------------------------------------------------------------

_orig_setup = nicegui_run.setup


def _safe_setup() -> None:
    """Fall back gracefully when ProcessPoolExecutor is blocked by OS."""
    try:
        _orig_setup()
    except PermissionError:
        nicegui_run.process_pool = None


nicegui_run.setup = _safe_setup

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def fetch_stats() -> dict[str, int]:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN action  = 'tweet'             THEN 1 ELSE 0 END) AS tweet,
                SUM(CASE WHEN action  = 'article'           THEN 1 ELSE 0 END) AS article,
                SUM(CASE WHEN status  = 'new'               THEN 1 ELSE 0 END) AS new,
                SUM(CASE WHEN status  = 'needs_verification'THEN 1 ELSE 0 END) AS needs_verification
            FROM transcript_claims
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in ("total", "tweet", "article", "new", "needs_verification")}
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
            c.claim_id, c.segment_id, c.video_id,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title,  v.title)         AS video_title,
            COALESCE(c.video_url,    v.url)            AS video_url,
            c.start_time, c.end_time, c.start_seconds, c.end_seconds,
            c.topic, c.claim, c.claim_type, c.quote, c.confidence,
            c.importance_score, c.action,
            c.tweet_draft, c.article_angle, c.clip_command,
            c.status, c.created_at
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
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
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


# ---------------------------------------------------------------------------
# UI helpers
# ---------------------------------------------------------------------------


def yt_url(claim: dict[str, Any]) -> str:
    url = claim.get("video_url") or ""
    if not url:
        return ""
    try:
        ts = int(float(claim.get("start_seconds") or 0))
    except (TypeError, ValueError):
        ts = 0
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urlencode({'t': f'{ts}s'})}"


def has_content(value: Any) -> bool:
    """True when value is non-empty and not a bare dash placeholder."""
    return bool(value and str(value).strip() not in ("", "-"))


def _badge(text: str, css: str) -> str:
    return f'<span class="jd-badge {css}">{text}</span>'


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


@ui.page("/")
def main_page() -> None:
    ui.add_head_html("""
    <style>
      body { font-family: system-ui, sans-serif; }

      .jd-badge {
        display: inline-block;
        padding: 2px 9px;
        border-radius: 9999px;
        font-size: 0.7rem;
        font-weight: 700;
        letter-spacing: 0.02em;
        margin-right: 4px;
      }
      .jd-tweet         { background:#dbeafe; color:#1e40af; }
      .jd-article       { background:#dcfce7; color:#166534; }
      .jd-monitor       { background:#ffedd5; color:#9a3412; }
      .jd-ignore        { background:#f3f4f6; color:#6b7280; }
      .jd-score         { background:#fef3c7; color:#92400e; }
      .jd-type          { background:#e0e7ff; color:#3730a3; }
      .jd-confidence    { background:#fce7f3; color:#9d174d; }
      .jd-new           { background:#dbeafe; color:#1e40af; }
      .jd-reviewed      { background:#dcfce7; color:#166534; }
      .jd-ignored       { background:#f3f4f6; color:#6b7280; }
      .jd-used_tweet    { background:#ccfbf1; color:#0f766e; }
      .jd-used_article  { background:#f3e8ff; color:#7e22ce; }
      .jd-needs_verification { background:#fef9c3; color:#854d0e; }

      .jd-claim-text  { font-size: 1rem; line-height: 1.65; color: #111827; }
      .jd-source      { font-size: 0.78rem; color: #9ca3af; margin-top: 2px; }
      .jd-tech-row    { font-size: 0.72rem; color: #9ca3af; font-family: monospace; }
    </style>
    """)

    # Page title
    with ui.row().classes("items-baseline gap-3 mb-1"):
        ui.label("Jaga Intelligence Desk").classes("text-3xl font-bold")
        ui.label("panel redakcyjny").classes("text-sm text-gray-400")

    stats_row = ui.row().classes("gap-3 mb-4 flex-wrap")

    # Filter bar
    with ui.card().classes("w-full mb-5 p-4"):
        with ui.row().classes("items-end gap-4 flex-wrap"):
            action_select = ui.select(
                options={k: v for k, v in ACTION_LABELS.items()},
                value="all",
                label="Akcja",
            ).classes("w-44")
            status_select = ui.select(
                options={k: v for k, v in STATUS_LABELS.items()},
                value="all",
                label="Status",
            ).classes("w-52")
            min_score_select = ui.select(
                list(range(1, 11)), value=1, label="Minimalny score"
            ).classes("w-40")
            video_input = ui.input("Video ID").props("clearable").classes("w-48")
            search_input = ui.input("Szukaj (temat / claim / cytat)").props("clearable").classes("w-72")
            ui.button("Odśwież", icon="refresh", on_click=lambda: refresh_claims()).props("color=primary")

    claim_container = ui.column().classes("w-full gap-4")

    # ------------------------------------------------------------------
    def render_stats() -> None:
        stats_row.clear()
        stats = fetch_stats()
        items = [
            ("Wszystkie",     stats["total"],             "text-blue-grey-800"),
            ("Tweety",        stats["tweet"],             "text-blue-800"),
            ("Artykuły",      stats["article"],           "text-green-800"),
            ("Nowe",          stats["new"],               "text-indigo-800"),
            ("Do weryfikacji",stats["needs_verification"],"text-amber-800"),
        ]
        for label, value, color_cls in items:
            with stats_row:
                with ui.card().classes("px-5 py-3"):
                    ui.label(str(value)).classes(f"text-2xl font-bold {color_cls}")
                    ui.label(label).classes("text-xs text-gray-500 mt-0.5")

    # ------------------------------------------------------------------
    def render_claim_card(claim: dict[str, Any], index: int) -> None:
        youtube_link = yt_url(claim)
        current_status = claim.get("status") or "new"
        action        = claim.get("action") or ""
        score         = claim.get("importance_score")
        claim_type    = claim.get("claim_type") or ""
        confidence    = claim.get("confidence") or ""
        topic         = claim.get("topic") or f"Claim #{claim['claim_id']}"

        # Build badge HTML
        badges: list[str] = []
        if action:
            badges.append(_badge(ACTION_LABELS.get(action, action), f"jd-{action}"))
        if score is not None:
            badges.append(_badge(f"Score {score}", "jd-score"))
        if claim_type:
            badges.append(_badge(claim_type, "jd-type"))
        if confidence:
            badges.append(_badge(confidence, "jd-confidence"))
        badges.append(_badge(STATUS_LABELS.get(current_status, current_status), f"jd-{current_status}"))

        with ui.card().classes("w-full"):
            # --- Header ---
            with ui.row().classes("w-full justify-between items-start gap-2 flex-wrap"):
                with ui.column().classes("gap-1 flex-1 min-w-0"):
                    ui.label(f"{index}. {topic}").classes(
                        "text-lg font-bold text-gray-900 leading-snug"
                    )
                    ui.html(" ".join(badges))
                if youtube_link:
                    ui.link("▶ YouTube", youtube_link, new_tab=True).classes(
                        "text-blue-600 text-sm font-semibold whitespace-nowrap hover:underline self-start"
                    )

            ui.separator().classes("my-2")

            # --- Main claim ---
            claim_text = claim.get("claim") or ""
            ui.label(claim_text).classes("jd-claim-text")

            # --- Source line ---
            parts: list[str] = []
            if claim.get("channel_name"):
                parts.append(claim["channel_name"])
            if claim.get("video_title"):
                parts.append(claim["video_title"])
            t0, t1 = claim.get("start_time") or "", claim.get("end_time") or ""
            if t0:
                parts.append(f"{t0}–{t1}" if t1 else t0)
            if parts:
                ui.label(" · ".join(parts)).classes("jd-source")

            # --- Expansion panels ---
            quote         = claim.get("quote") or ""
            tweet_draft   = claim.get("tweet_draft") or ""
            article_angle = claim.get("article_angle") or ""
            clip_command  = claim.get("clip_command") or ""

            if has_content(quote):
                with ui.expansion("Cytat", icon="format_quote").classes("w-full mt-2"):
                    ui.label(quote).classes("text-sm text-gray-700 italic leading-relaxed px-1")

            if has_content(tweet_draft):
                with ui.expansion("Propozycja tweeta", icon="send").classes("w-full mt-1"):
                    with ui.row().classes("w-full items-start gap-2"):
                        ui.label(tweet_draft).classes("text-sm flex-1 leading-relaxed")
                        ui.button(
                            icon="content_copy",
                            on_click=lambda t=tweet_draft: ui.run_javascript(
                                f"navigator.clipboard.writeText({repr(t)})"
                            ),
                        ).props("flat dense round").tooltip("Kopiuj draft tweeta")

            if has_content(article_angle):
                with ui.expansion("Pomysł na artykuł", icon="article").classes("w-full mt-1"):
                    with ui.row().classes("w-full items-start gap-2"):
                        ui.label(article_angle).classes("text-sm flex-1 leading-relaxed")
                        ui.button(
                            icon="content_copy",
                            on_click=lambda a=article_angle: ui.run_javascript(
                                f"navigator.clipboard.writeText({repr(a)})"
                            ),
                        ).props("flat dense round").tooltip("Kopiuj pomysł na artykuł")

            if has_content(clip_command):
                with ui.expansion("Klip", icon="movie").classes("w-full mt-1"):
                    ui.code(clip_command, language="bash").classes("text-xs w-full")
                    ui.button(
                        "Kopiuj komendę",
                        icon="content_copy",
                        on_click=lambda c=clip_command: ui.run_javascript(
                            f"navigator.clipboard.writeText({repr(c)})"
                        ),
                    ).props("flat dense").classes("mt-1")

            with ui.expansion("Szczegóły techniczne", icon="info_outline").classes("w-full mt-1"):
                for key, val in [
                    ("claim_id",   claim.get("claim_id")),
                    ("segment_id", claim.get("segment_id")),
                    ("video_id",   claim.get("video_id")),
                    ("created_at", claim.get("created_at")),
                    ("action",     action),
                    ("status",     current_status),
                    ("score",      score),
                ]:
                    if val is not None and val != "":
                        ui.label(f"{key}: {val}").classes("jd-tech-row")

            # --- Status buttons ---
            with ui.row().classes("gap-2 mt-3 flex-wrap"):
                for btn_status in STATUS_UPDATE_OPTIONS:
                    active = btn_status == current_status
                    lbl    = STATUS_BTN_LABELS[btn_status]
                    col    = STATUS_COLORS.get(btn_status, "grey")
                    btn    = ui.button(
                        lbl,
                        on_click=lambda s=btn_status, cid=claim["claim_id"]: set_status(cid, s),
                    ).props("dense")
                    if active:
                        btn.props(f"color={col}")
                    else:
                        btn.props("outline color=grey-7")

    # ------------------------------------------------------------------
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
            ui.notify(f"Błąd ładowania: {exc}", type="negative")
            return
        with claim_container:
            ui.label(
                f"Wyniki: {len(claims)} claim(ów), limit {LIMIT}"
            ).classes("text-xs text-gray-400")
            if not claims:
                ui.label("Brak claimów dla wybranych filtrów.").classes("text-gray-400 italic")
            for index, claim in enumerate(claims, start=1):
                render_claim_card(claim, index)

    def set_status(claim_id: int, status: str) -> None:
        try:
            update_claim_status(claim_id, status)
            ui.notify(
                f"Claim #{claim_id} → {STATUS_LABELS.get(status, status)}",
                type="positive",
            )
            refresh_claims()
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Błąd: {exc}", type="negative")

    refresh_claims()


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(host="127.0.0.1", port=8080, title="Jaga Intelligence Desk", reload=False, show=False)
