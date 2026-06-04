#!/usr/bin/env python3
"""Local NiceGUI editorial panel: claims, video workflow, prompts."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from nicegui import run as nicegui_run
from nicegui import ui

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
CONFIG_DIR = PROJECT_ROOT / "config"
PROMPT_PATH = CONFIG_DIR / "prompts" / "extract_claims.md"
PYTHON = sys.executable

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import connect_db  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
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
CLAIMS_LIMIT = 50
VIDEOS_LIMIT = 100

ACTION_LABELS = {
    "all": "Wszystkie", "tweet": "Tweet", "article": "Artykuł",
    "monitor": "Obserwuj", "ignore": "Ignoruj",
}
STATUS_LABELS = {
    "all": "Wszystkie", "new": "Nowe", "reviewed": "Przejrzane",
    "ignored": "Zignorowane", "used_tweet": "Użyto (tweet)",
    "used_article": "Użyto (artykuł)", "needs_verification": "Do weryfikacji",
}
STATUS_BTN_LABELS = {
    "reviewed": "Przejrzane", "needs_verification": "Do weryfikacji",
    "ignored": "Zignorowane", "used_tweet": "Użyto (tweet)",
    "used_article": "Użyto (artykuł)",
}
STATUS_COLORS = {
    "new": "blue", "reviewed": "positive", "ignored": "grey-6",
    "used_tweet": "teal", "used_article": "purple", "needs_verification": "warning",
}
VIDEO_STATUS_LABELS = {
    "all": "Wszystkie", "discovered": "Discovered",
    "ignored": "Ignored", "archived": "Archived",
}
SOURCE_KIND_LABELS = {
    "all": "Wszystkie", "videos": "Videos", "streams": "Streams", "manual": "Manual",
}
TRANSCRIPT_STATUS_ALL = "all"

_orig_setup = nicegui_run.setup


def _safe_setup() -> None:
    try:
        _orig_setup()
    except PermissionError:
        nicegui_run.process_pool = None


nicegui_run.setup = _safe_setup

PAGE_CSS = """
<style>
  body { font-family: system-ui, sans-serif; }
  .jd-badge {
    display: inline-block; padding: 2px 9px; border-radius: 9999px;
    font-size: 0.7rem; font-weight: 700; letter-spacing: 0.02em; margin-right: 4px;
  }
  .jd-tweet { background:#dbeafe; color:#1e40af; }
  .jd-article { background:#dcfce7; color:#166534; }
  .jd-monitor { background:#ffedd5; color:#9a3412; }
  .jd-ignore { background:#f3f4f6; color:#6b7280; }
  .jd-score { background:#fef3c7; color:#92400e; }
  .jd-type { background:#e0e7ff; color:#3730a3; }
  .jd-confidence { background:#fce7f3; color:#9d174d; }
  .jd-new { background:#dbeafe; color:#1e40af; }
  .jd-reviewed { background:#dcfce7; color:#166534; }
  .jd-ignored { background:#f3f4f6; color:#6b7280; }
  .jd-used_tweet { background:#ccfbf1; color:#0f766e; }
  .jd-used_article { background:#f3e8ff; color:#7e22ce; }
  .jd-needs_verification { background:#fef9c3; color:#854d0e; }
  .jd-claim-text { font-size: 1rem; line-height: 1.65; color: #111827; }
  .jd-source { font-size: 0.78rem; color: #9ca3af; margin-top: 2px; }
  .jd-tech-row { font-size: 0.72rem; color: #9ca3af; font-family: monospace; }
      .jd-meta { font-size: 0.75rem; color: #6b7280; }
      .jd-quote-text { font-size: 0.95rem; line-height: 1.7; color: #1f2937; }
      .jd-video-title { font-size: 1rem; font-weight: 600; }
</style>
"""


@dataclass
class AppContext:
    """Shared UI refs for cross-tab actions."""
    tabs: Any = None
    claims_tab: Any = None
    video_input: Any = None
    refresh_claims: Callable[[], None] | None = None
    refresh_videos: Callable[[], None] | None = None
    command_output: Any = None
    command_spinner: Any = None
    running: bool = field(default=False)


# ---------------------------------------------------------------------------
# DB: claims
# ---------------------------------------------------------------------------


def fetch_stats() -> dict[str, int]:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS total,
                SUM(CASE WHEN action = 'tweet' THEN 1 ELSE 0 END) AS tweet,
                SUM(CASE WHEN action = 'article' THEN 1 ELSE 0 END) AS article,
                SUM(CASE WHEN status = 'new' THEN 1 ELSE 0 END) AS new,
                SUM(CASE WHEN status = 'needs_verification' THEN 1 ELSE 0 END) AS needs_verification
            FROM transcript_claims
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in ("total", "tweet", "article", "new", "needs_verification")}
    finally:
        conn.close()


def fetch_claims(
    *, action: str, status: str, min_score: int, video_id: str, search: str,
) -> list[dict[str, Any]]:
    sql = """
        SELECT c.claim_id, c.segment_id, c.video_id,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time, c.end_time, c.start_seconds, c.end_seconds,
            c.topic, c.claim, c.claim_type, c.quote, c.confidence,
            c.importance_score, c.action, c.tweet_draft, c.article_angle,
            c.clip_command, c.status, c.created_at, c.source_model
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
    params.append(CLAIMS_LIMIT)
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
# DB: videos
# ---------------------------------------------------------------------------


def fetch_distinct_channels() -> list[str]:
    conn = connect_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT channel_name FROM videos WHERE channel_name IS NOT NULL "
            "ORDER BY channel_name"
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def fetch_distinct_transcript_statuses() -> list[str]:
    conn = connect_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT transcript_status FROM videos "
            "WHERE transcript_status IS NOT NULL ORDER BY transcript_status"
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def fetch_videos(
    *,
    channel: str,
    source_kind: str,
    transcript_status: str,
    video_status: str,
    search: str,
    only_jaga: bool,
    only_claims: bool,
) -> list[dict[str, Any]]:
    sql = """
        SELECT
            v.video_id, v.channel_name, v.title, v.url, v.source_kind,
            v.discovered_at, v.transcript_status, v.status,
            COUNT(DISTINCT s.segment_id) AS segment_count,
            SUM(CASE WHEN s.is_jaga_related = 1 THEN 1 ELSE 0 END) AS jaga_segment_count,
            COUNT(DISTINCT c.claim_id) AS claim_count,
            MAX(c.created_at) AS last_claim_at
        FROM videos v
        LEFT JOIN transcript_segments s ON s.video_id = v.video_id
        LEFT JOIN transcript_claims c ON c.video_id = v.video_id
        WHERE 1=1
    """
    params: list[Any] = []
    if channel and channel != "all":
        sql += " AND v.channel_name = ?"
        params.append(channel)
    if source_kind != "all":
        sql += " AND v.source_kind = ?"
        params.append(source_kind)
    if transcript_status != TRANSCRIPT_STATUS_ALL:
        sql += " AND v.transcript_status = ?"
        params.append(transcript_status)
    if video_status != "all":
        sql += " AND v.status = ?"
        params.append(video_status)
    if search.strip():
        sql += " AND v.title LIKE ?"
        params.append(f"%{search.strip()}%")
    sql += " GROUP BY v.video_id"
    having_parts: list[str] = []
    if only_jaga:
        having_parts.append("jaga_segment_count > 0")
    if only_claims:
        having_parts.append("claim_count > 0")
    if having_parts:
        sql += " HAVING " + " AND ".join(having_parts)
    sql += """
        ORDER BY COALESCE(v.discovered_at, '') DESC, v.video_id DESC
        LIMIT ?
    """
    params.append(VIDEOS_LIMIT)
    conn = connect_db()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def update_video_editorial_status(video_id: str, status: str) -> None:
    allowed = {"discovered", "ignored", "archived"}
    if status not in allowed:
        raise ValueError(f"Unsupported video status: {status}")
    conn = connect_db()
    try:
        conn.execute(
            "UPDATE videos SET status = ? WHERE video_id = ?",
            (status, video_id),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Prompts file
# ---------------------------------------------------------------------------


def read_prompt_file() -> str:
    if PROMPT_PATH.exists():
        return PROMPT_PATH.read_text(encoding="utf-8")
    try:
        from extract_claims import DEFAULT_PROMPT_TEMPLATE  # noqa: PLC0415
        return DEFAULT_PROMPT_TEMPLATE
    except Exception:  # noqa: BLE001
        return "(brak pliku promptu)"


def write_prompt_file(content: str) -> None:
    PROMPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROMPT_PATH.write_text(content, encoding="utf-8")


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
    return bool(value and str(value).strip() not in ("", "-", "—"))


def _badge(text: str, css: str) -> str:
    return f'<span class="jd-badge {css}">{text}</span>'


def format_created_at(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    return str(value)


async def run_pipeline_script(
    ctx: AppContext,
    script_args: list[str],
    label: str,
) -> None:
    if ctx.running:
        ui.notify("Inny krok pipeline już działa", type="warning")
        return
    ctx.running = True
    cmd = [PYTHON, str(SCRIPTS_DIR / script_args[0]), *script_args[1:]]
    cmd_display = " ".join(cmd)
    if ctx.command_spinner:
        ctx.command_spinner.set_visibility(True)
    if ctx.command_output:
        ctx.command_output.set_value(f"Uruchamianie: {cmd_display}\n...")
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            cmd,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=7200,
        )
        parts = []
        if result.stdout:
            parts.append("=== stdout ===\n" + result.stdout)
        if result.stderr:
            parts.append("=== stderr ===\n" + result.stderr)
        output = "\n".join(parts) if parts else "(brak output)"
        if ctx.command_output:
            ctx.command_output.set_value(output)
        if result.returncode == 0:
            ui.notify(f"{label}: zakończono", type="positive")
        else:
            ui.notify(f"{label}: błąd (exit {result.returncode})", type="negative")
    except Exception as exc:  # noqa: BLE001
        if ctx.command_output:
            ctx.command_output.set_value(str(exc))
        ui.notify(f"{label}: {exc}", type="negative")
    finally:
        ctx.running = False
        if ctx.command_spinner:
            ctx.command_spinner.set_visibility(False)
        if ctx.refresh_videos:
            ctx.refresh_videos()
        if ctx.refresh_claims:
            ctx.refresh_claims()


def show_claims_for_video(ctx: AppContext, video_id: str) -> None:
    if ctx.video_input is not None:
        ctx.video_input.set_value(video_id)
    if ctx.tabs is not None and ctx.claims_tab is not None:
        ctx.tabs.set_value(ctx.claims_tab)
    if ctx.refresh_claims:
        ctx.refresh_claims()
    ui.notify(f"Filtr claims: {video_id}", type="info")


# ---------------------------------------------------------------------------
# Claims tab
# ---------------------------------------------------------------------------


def build_claims_tab(ctx: AppContext) -> None:
    stats_row = ui.row().classes("gap-3 mb-4 flex-wrap")
    with ui.card().classes("w-full mb-5 p-4"):
        with ui.row().classes("items-end gap-4 flex-wrap"):
            action_select = ui.select(
                {k: v for k, v in ACTION_LABELS.items()}, value="all", label="Akcja",
            ).classes("w-44")
            status_select = ui.select(
                {k: v for k, v in STATUS_LABELS.items()}, value="all", label="Status",
            ).classes("w-52")
            min_score_select = ui.select(
                list(range(1, 11)), value=1, label="Minimalny score",
            ).classes("w-40")
            video_input = ui.input("Video ID").props("clearable").classes("w-48")
            ctx.video_input = video_input
            search_input = ui.input("Szukaj (temat / claim / cytat)").props("clearable").classes("w-72")
            ui.button("Odśwież", icon="refresh", on_click=lambda: refresh_claims()).props("color=primary")

    claim_container = ui.column().classes("w-full gap-4")

    def render_stats() -> None:
        stats_row.clear()
        stats = fetch_stats()
        for label, value, cls in [
            ("Wszystkie", stats["total"], "text-blue-grey-800"),
            ("Tweety", stats["tweet"], "text-blue-800"),
            ("Artykuły", stats["article"], "text-green-800"),
            ("Nowe", stats["new"], "text-indigo-800"),
            ("Do weryfikacji", stats["needs_verification"], "text-amber-800"),
        ]:
            with stats_row:
                with ui.card().classes("px-5 py-3"):
                    ui.label(str(value)).classes(f"text-2xl font-bold {cls}")
                    ui.label(label).classes("text-xs text-gray-500 mt-0.5")

    def render_claim_card(claim: dict[str, Any], index: int) -> None:
        youtube_link = yt_url(claim)
        current_status = claim.get("status") or "new"
        action = claim.get("action") or ""
        score = claim.get("importance_score")
        topic = claim.get("topic") or f"Claim #{claim['claim_id']}"
        badges = []
        if action:
            badges.append(_badge(ACTION_LABELS.get(action, action), f"jd-{action}"))
        if score is not None:
            badges.append(_badge(f"Score {score}", "jd-score"))
        if claim.get("claim_type"):
            badges.append(_badge(str(claim["claim_type"]), "jd-type"))
        if claim.get("confidence"):
            badges.append(_badge(str(claim["confidence"]), "jd-confidence"))
        badges.append(_badge(STATUS_LABELS.get(current_status, current_status), f"jd-{current_status}"))

        with ui.card().classes("w-full"):
            with ui.row().classes("w-full justify-between items-start gap-2 flex-wrap"):
                with ui.column().classes("gap-1 flex-1 min-w-0"):
                    ui.label(f"{index}. {topic}").classes("text-lg font-bold leading-snug")
                    ui.html(" ".join(badges))
                if youtube_link:
                    ui.link("▶ YouTube", youtube_link, new_tab=True).classes(
                        "text-blue-600 text-sm font-semibold whitespace-nowrap"
                    )
            meta_parts = [f"Claim dodany: {format_created_at(claim.get('created_at'))}"]
            if has_content(claim.get("source_model")):
                meta_parts.append(f"Model: {claim['source_model']}")
            ui.label(" · ".join(meta_parts)).classes("jd-meta mt-1")
            ui.separator().classes("my-2")
            ui.label(claim.get("claim") or "").classes("jd-claim-text")

            quote = claim.get("quote") or ""
            if has_content(quote):
                with ui.expansion(
                    "Cytat / oczyszczona wypowiedź",
                    icon="format_quote",
                    value=True,
                ).classes("w-full mt-2"):
                    ui.label(quote).classes("jd-quote-text")

            parts = []
            if claim.get("channel_name"):
                parts.append(claim["channel_name"])
            if claim.get("video_title"):
                parts.append(claim["video_title"])
            t0, t1 = claim.get("start_time") or "", claim.get("end_time") or ""
            if t0:
                parts.append(f"{t0}–{t1}" if t1 else t0)
            if parts:
                ui.label(" · ".join(parts)).classes("jd-source")

            tweet_draft = claim.get("tweet_draft") or ""
            if has_content(tweet_draft):
                with ui.expansion("Propozycja tweeta", icon="send", value=False).classes("w-full mt-1"):
                    ui.label(tweet_draft).classes("text-sm leading-relaxed text-gray-600")

            article_angle = claim.get("article_angle") or ""
            if has_content(article_angle):
                with ui.expansion("Pomysł na artykuł", icon="article", value=False).classes("w-full mt-1"):
                    ui.label(article_angle).classes("text-sm leading-relaxed")
            clip = claim.get("clip_command") or ""
            if has_content(clip):

                async def copy_clip_command(cmd: str = clip) -> None:
                    await ui.run_javascript(
                        f"navigator.clipboard.writeText({json.dumps(cmd)})",
                        timeout=5.0,
                    )
                    ui.notify("Skopiowano komendę klipu", type="positive")

                with ui.expansion("Klip", icon="movie").classes("w-full mt-1"):
                    with ui.row().classes("w-full justify-end mb-1"):
                        ui.button(
                            "Kopiuj komendę",
                            icon="content_copy",
                            on_click=copy_clip_command,
                        ).props("dense flat")
                    ui.code(clip, language="bash").classes("text-xs w-full")
            with ui.expansion("Szczegóły techniczne", icon="info_outline").classes("w-full mt-1"):
                for k, v in [
                    ("claim_id", claim.get("claim_id")), ("segment_id", claim.get("segment_id")),
                    ("video_id", claim.get("video_id")), ("created_at", claim.get("created_at")),
                ]:
                    if v:
                        ui.label(f"{k}: {v}").classes("jd-tech-row")
            with ui.row().classes("gap-2 mt-3 flex-wrap"):
                for btn_status in STATUS_UPDATE_OPTIONS:
                    active = btn_status == current_status
                    btn = ui.button(
                        STATUS_BTN_LABELS[btn_status],
                        on_click=lambda s=btn_status, cid=claim["claim_id"]: set_status(cid, s),
                    ).props("dense")
                    btn.props(f"color={STATUS_COLORS.get(btn_status, 'grey')}" if active else "outline color=grey-7")

    def refresh_claims() -> None:
        render_stats()
        claim_container.clear()
        try:
            claims = fetch_claims(
                action=action_select.value, status=status_select.value,
                min_score=int(min_score_select.value),
                video_id=video_input.value or "", search=search_input.value or "",
            )
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Błąd: {exc}", type="negative")
            return
        with claim_container:
            ui.label(f"Wyniki: {len(claims)} claim(ów), limit {CLAIMS_LIMIT}").classes("text-xs text-gray-400")
            if not claims:
                ui.label("Brak claimów.").classes("text-gray-400 italic")
            for i, claim in enumerate(claims, 1):
                render_claim_card(claim, i)

    def set_status(claim_id: int, status: str) -> None:
        try:
            update_claim_status(claim_id, status)
            ui.notify(f"Claim #{claim_id} → {STATUS_LABELS.get(status, status)}", type="positive")
            refresh_claims()
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")

    ctx.refresh_claims = refresh_claims
    refresh_claims()


# ---------------------------------------------------------------------------
# Videos tab
# ---------------------------------------------------------------------------


def build_videos_tab(ctx: AppContext) -> None:
    channels = ["all"] + fetch_distinct_channels()
    t_statuses = [TRANSCRIPT_STATUS_ALL] + fetch_distinct_transcript_statuses()

    with ui.card().classes("w-full mb-4 p-4"):
        with ui.row().classes("items-end gap-3 flex-wrap"):
            ch_sel = ui.select(
                {c: c if c != "all" else "Wszystkie kanały" for c in channels},
                value="all", label="Kanał",
            ).classes("w-48")
            sk_sel = ui.select(SOURCE_KIND_LABELS, value="all", label="Źródło").classes("w-36")
            ts_sel = ui.select(
                {s: s if s != TRANSCRIPT_STATUS_ALL else "Wszystkie" for s in t_statuses},
                value=TRANSCRIPT_STATUS_ALL, label="Transcript status",
            ).classes("w-44")
            vs_sel = ui.select(VIDEO_STATUS_LABELS, value="all", label="Status video").classes("w-40")
            search_in = ui.input("Szukaj tytuł").props("clearable").classes("w-56")
            jaga_cb = ui.checkbox("Tylko z segmentami Jagi")
            claims_cb = ui.checkbox("Tylko z claims")
            ui.button("Odśwież", icon="refresh", on_click=lambda: refresh_videos()).props("color=primary")

    ctx.command_spinner = ui.spinner(size="lg").classes("self-center")
    ctx.command_spinner.set_visibility(False)
    video_container = ui.column().classes("w-full gap-3")

    with ui.expansion("Last command output", icon="terminal").classes("w-full mt-4"):
        ctx.command_output = ui.textarea(value="").props("readonly rows=12").classes("w-full font-mono text-xs")

    def render_video_card(video: dict[str, Any]) -> None:
        vid = video["video_id"]
        with ui.card().classes("w-full p-4"):
            with ui.row().classes("w-full justify-between gap-2 flex-wrap"):
                with ui.column().classes("gap-0 flex-1 min-w-0"):
                    ui.label(video.get("title") or vid).classes("jd-video-title")
                    ui.label(
                        f"{video.get('channel_name') or '—'} · {vid} · "
                        f"{video.get('source_kind') or '—'}"
                    ).classes("jd-meta")
                if video.get("url"):
                    ui.link("YouTube", video["url"], new_tab=True).classes("text-sm")

            ui.label(
                f"Dodano film: {format_created_at(video.get('discovered_at'))} · "
                f"Ostatni claim: {format_created_at(video.get('last_claim_at'))}"
            ).classes("jd-meta mt-1")
            ui.label(
                f"Status filmu: {video.get('status') or '—'} · "
                f"Transkrypcja: {video.get('transcript_status') or '—'}"
            ).classes("jd-meta")
            ui.label(
                f"Segmenty: {video.get('segment_count') or 0} · "
                f"Jaga segmenty: {video.get('jaga_segment_count') or 0} · "
                f"Claims: {video.get('claim_count') or 0}"
            ).classes("jd-meta")

            with ui.row().classes("gap-2 mt-2 flex-wrap"):
                ui.button(
                    "Download subtitles",
                    on_click=lambda v=vid: asyncio.create_task(run_pipeline_script(
                        ctx,
                        ["download_subtitles.py", "--video-id", v],
                        "Download subtitles",
                    )),
                ).props("outline dense color=blue")
                ui.button(
                    "Parse VTT",
                    on_click=lambda v=vid: asyncio.create_task(run_pipeline_script(
                        ctx,
                        ["parse_vtt.py", "--video-id", v],
                        "Parse VTT",
                    )),
                ).props("outline dense color=indigo")
                ui.button(
                    "Fast segment",
                    on_click=lambda v=vid: asyncio.create_task(run_pipeline_script(
                        ctx,
                        ["segment_transcript.py", "--video-id", v,
                         "--only-matching-cues", "--match-window-seconds", "60",
                         "--fast-cleanup", "--preview", "5"],
                        "Fast segment",
                    )),
                ).props("outline dense color=teal")
                ui.button(
                    "Extract Gemini",
                    on_click=lambda v=vid: asyncio.create_task(run_pipeline_script(
                        ctx,
                        ["extract_claims.py", "--video-id", v, "--limit", "10", "--provider", "gemini"],
                        "Extract Gemini",
                    )),
                ).props("outline dense color=purple")
                ui.button(
                    "Show claims",
                    on_click=lambda v=vid: show_claims_for_video(ctx, v),
                ).props("outline dense color=primary")

            with ui.row().classes("gap-2 mt-2 flex-wrap"):
                ui.button("Ignore", on_click=lambda v=vid: set_video_status(v, "ignored")).props("flat dense")
                ui.button("Archive", on_click=lambda v=vid: set_video_status(v, "archived")).props("flat dense")
                ui.button("Restore", on_click=lambda v=vid: set_video_status(v, "discovered")).props("flat dense")

    def set_video_status(video_id: str, status: str) -> None:
        try:
            update_video_editorial_status(video_id, status)
            ui.notify(f"{video_id} → {status}", type="positive")
            refresh_videos()
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")

    def refresh_videos() -> None:
        video_container.clear()
        try:
            videos = fetch_videos(
                channel=ch_sel.value or "all",
                source_kind=sk_sel.value or "all",
                transcript_status=ts_sel.value or TRANSCRIPT_STATUS_ALL,
                video_status=vs_sel.value or "all",
                search=search_in.value or "",
                only_jaga=bool(jaga_cb.value),
                only_claims=bool(claims_cb.value),
            )
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")
            return
        with video_container:
            ui.label(f"Filmy: {len(videos)}, limit {VIDEOS_LIMIT}").classes("text-xs text-gray-400")
            if not videos:
                ui.label("Brak filmów dla filtrów.").classes("italic text-gray-400")
            for video in videos:
                render_video_card(video)

    ctx.refresh_videos = refresh_videos
    refresh_videos()


# ---------------------------------------------------------------------------
# Prompts tab
# ---------------------------------------------------------------------------


def build_prompts_tab() -> None:
    ui.label("Szablon promptu: extract_claims").classes("text-lg font-bold")
    ui.label(
        f"Plik: {PROMPT_PATH.relative_to(PROJECT_ROOT)} — "
        "używany przez scripts/extract_claims.py (placeholders: channel_name, video_title, …)"
    ).classes("text-sm text-gray-500 mb-3")

    editor = ui.textarea(value=read_prompt_file()).classes("w-full").props("rows=24")

    with ui.row().classes("gap-2 mt-2"):
        def save_prompt() -> None:
            try:
                write_prompt_file(editor.value or "")
                ui.notify("Zapisano prompt", type="positive")
            except Exception as exc:  # noqa: BLE001
                ui.notify(str(exc), type="negative")

        ui.button("Zapisz", icon="save", on_click=save_prompt).props("color=primary")
        ui.button("Odśwież z pliku", icon="refresh", on_click=lambda: editor.set_value(read_prompt_file()))


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


@ui.page("/")
def main_page() -> None:
    ui.add_head_html(PAGE_CSS)
    ctx = AppContext()

    with ui.row().classes("items-baseline gap-3 mb-4 w-full flex-wrap"):
        ui.label("Jaga Intelligence Desk").classes("text-3xl font-bold")
        ui.label("panel redakcyjny").classes("text-sm text-gray-400")

        def backup_database_ui() -> None:
            try:
                result = subprocess.run(
                    [PYTHON, str(SCRIPTS_DIR / "backup_db.py")],
                    cwd=str(PROJECT_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=120,
                )
                if result.returncode != 0:
                    err = (result.stderr or result.stdout or "backup failed").strip()
                    ui.notify(err, type="negative")
                    return
                dest = (result.stdout or "").strip()
                ui.notify(f"Backup: {dest}", type="positive", multi_line=True)
            except Exception as exc:  # noqa: BLE001
                ui.notify(str(exc), type="negative")

        ui.button("Backup database", icon="backup", on_click=backup_database_ui).props(
            "outline dense"
        ).classes("ml-auto")

    with ui.tabs().classes("w-full") as tabs:
        claims_tab = ui.tab("Claims", icon="article")
        videos_tab = ui.tab("Videos", icon="video_library")
        prompts_tab = ui.tab("Prompts", icon="description")

    ctx.tabs = tabs
    ctx.claims_tab = claims_tab

    with ui.tab_panels(tabs, value=claims_tab).classes("w-full"):
        with ui.tab_panel(claims_tab):
            build_claims_tab(ctx)
        with ui.tab_panel(videos_tab):
            build_videos_tab(ctx)
        with ui.tab_panel(prompts_tab):
            build_prompts_tab()


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(host="127.0.0.1", port=8080, title="Jaga Intelligence Desk", reload=False, show=False)
