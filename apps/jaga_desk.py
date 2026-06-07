#!/usr/bin/env python3
"""Local NiceGUI editorial panel: claims, video workflow, prompts."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from nicegui import app, run as nicegui_run
from nicegui import ui

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
CONFIG_DIR = PROJECT_ROOT / "config"
PROMPT_PATH = CONFIG_DIR / "prompts" / "extract_claims.md"
PYTHON = sys.executable

from dotenv import load_dotenv

load_dotenv(PROJECT_ROOT / ".env")

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import connect_db  # noqa: E402
from video_workflow import (  # noqa: E402
    DISCOVER_STEP,
    GLOBAL_VIDEO_ID,
    STEP_CSS,
    STEP_ICONS,
    STEP_LABELS,
    WORKFLOW_STEPS,
    compute_step_statuses,
    create_job,
    determine_next_step,
    enrich_job,
    ensure_workflow_jobs_table,
    fetch_all_running_jobs,
    fetch_last_jobs_by_video,
    fetch_running_jobs_by_video,
    finished_job_message,
    gemini_step_blocked,
    get_deferred_ui,
    GEMINI_MISSING_MESSAGE,
    get_job_by_id,
    get_last_discovery_job,
    get_last_job,
    get_running_discovery_job,
    get_running_job,
    human_skip_for_manual,
    is_gemini_configured,
    is_workflow_paused,
    mark_stale_running_jobs,
    resume_claims_workflow,
    resume_transcript_workflow,
    run_subprocess_and_finish_job,
    script_args_for_step,
    search_transcript_cues_by_terms,
    youtube_timestamp_url,
)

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
    "discovered": "Aktywne",
    "ignored": "Ukryte",
    "archived": "Archiwum",
    "all": "Wszystkie",
}
VIDEO_STATUS_DEFAULT = "discovered"
VIDEO_STATUS_CHIP: dict[str, tuple[str, str]] = {
    "discovered": ("Aktywny", "jd-vs-active"),
    "ignored": ("Ukryty", "jd-vs-hidden"),
    "archived": ("Archiwum", "jd-vs-archived"),
}
TRANSCRIPT_STATUS_CHIP: dict[str, tuple[str, str]] = {
    "not_started": ("Nie rozpoczęto", "jd-ts-not_started"),
    "downloaded": ("Pobrano", "jd-ts-downloaded"),
    "parsed": ("Sparsowano", "jd-ts-parsed"),
    "segmented": ("Segmenty OK", "jd-ts-segmented"),
    "error": ("Błąd", "jd-ts-error"),
    "download_error": ("Błąd pobierania", "jd-ts-error"),
    "no_transcript": ("Brak napisów", "jd-ts-error"),
    "parse_error": ("Błąd parsowania", "jd-ts-error"),
    "segment_error": ("Błąd segmentacji", "jd-ts-error"),
    "download_deferred": ("Zaplanowane / poczekaj", "jd-ts-deferred"),
    "parse_deferred": ("Wstrzymane", "jd-ts-deferred"),
    "segment_deferred": ("Wstrzymane", "jd-ts-deferred"),
}
EDITORIAL_STATUS_MESSAGES = {
    "ignored": "Materiał ukryty jako nieistotny. Kliknij Przywróć, aby wrócił do workflow.",
    "archived": "Materiał w archiwum. Kliknij Przywróć, aby wrócił do workflow.",
}
EDITORIAL_NOTIFY_LABELS = {
    "discovered": "przywrócony do aktywnych",
    "ignored": "ukryty jako nieistotny",
    "archived": "zarchiwizowany",
}
SOURCE_KIND_LABELS = {
    "all": "Wszystkie", "videos": "Videos", "streams": "Streams", "manual": "Manual",
}
TRANSCRIPT_STATUS_ALL = "all"
WORKFLOW_STATE_ALL = "all"
WORKFLOW_STATE_LABELS = {
    "all": "Wszystkie",
    "needs_subtitles": "Needs subtitles",
    "needs_parse": "Needs parse",
    "needs_segment": "Needs segment",
    "needs_claims": "Needs claims",
    "has_claims": "Has claims",
    "deferred": "Deferred",
    "error": "Errors",
}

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
  .jd-wf-step {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 4px 10px; border-radius: 8px; font-size: 0.72rem; font-weight: 600;
    margin-right: 6px; margin-bottom: 4px;
  }
  .jd-wf-done { background: #dcfce7; color: #166534; }
  .jd-wf-pending { background: #e5e7eb; color: #4b5563; }
  .jd-wf-running { background: #ffedd5; color: #c2410c; }
  .jd-wf-error { background: #fee2e2; color: #b91c1c; }
  .jd-wf-skipped { background: #fef9c3; color: #854d0e; }
  .jd-wf-deferred { background: #fef3c7; color: #92400e; border: 1px solid #fcd34d; }
  .jd-wf-running-banner { color: #c2410c; font-weight: 600; font-size: 0.85rem; }
  .jd-deferred-banner {
    background: #fffbeb; color: #92400e; padding: 8px 12px; border-radius: 8px;
    border: 1px solid #fcd34d; font-size: 0.85rem; margin-top: 8px;
  }
  .jd-job-out { font-family: ui-monospace, monospace; font-size: 0.7rem; white-space: pre-wrap; }
  .jd-video-card-ignored {
    background: #f9fafb; border-left: 4px solid #9ca3af;
  }
  .jd-video-card-archived {
    background: #f8fafc; border-left: 4px solid #64748b;
  }
  .jd-vs-active { background: #dcfce7; color: #166534; }
  .jd-vs-hidden { background: #f3f4f6; color: #6b7280; }
  .jd-vs-archived { background: #e2e8f0; color: #475569; }
  .jd-ts-not_started { background: #e5e7eb; color: #4b5563; }
  .jd-ts-downloaded { background: #dbeafe; color: #1e40af; }
  .jd-ts-parsed { background: #e0e7ff; color: #3730a3; }
  .jd-ts-segmented { background: #ccfbf1; color: #0f766e; }
  .jd-ts-error { background: #fee2e2; color: #b91c1c; }
  .jd-ts-deferred { background: #fef3c7; color: #92400e; border: 1px solid #fcd34d; }
  .jd-meta-row {
    display: flex; align-items: center; gap: 6px;
    font-size: 0.75rem; color: #6b7280; margin-top: 4px;
  }
  .jd-meta-icon { flex-shrink: 0; width: 1.1rem; text-align: center; }
  .jd-editorial-banner {
    background: #f3f4f6; color: #4b5563; padding: 8px 12px; border-radius: 8px;
    border: 1px solid #d1d5db; font-size: 0.85rem; margin-top: 8px;
  }
  .jd-video-header-badges { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .jd-validation-warning { background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }
</style>
"""


@dataclass
class WorkflowPollState:
    """Tracks running jobs for timer-based UI refresh and completion notifications."""
    running_ids: set[int] = field(default_factory=set)
    pending_labels: dict[int, str] = field(default_factory=dict)


UI_STATE_BUCKET = "jaga_desk"
DEFAULT_ACTIVE_TAB = "videos"
DEFAULT_VIDEO_FILTERS: dict[str, Any] = {
    "channel": "all",
    "source_kind": "all",
    "transcript_status": "all",
    "video_status": "discovered",
    "workflow_state": "all",
    "search": "",
    "published_after": "",
    "published_before": "",
    "only_jaga": False,
    "only_claims": False,
    "added_today": False,
}


@dataclass
class AppContext:
    """Shared UI refs for cross-tab actions."""
    tabs: Any = None
    claims_tab: Any = None
    videos_tab: Any = None
    video_input: Any = None
    refresh_claims: Callable[[], None] | None = None
    refresh_videos: Callable[[], None] | None = None
    refresh_video_list_fn: Callable[[], None] | None = None
    refresh_discovery_bar_fn: Callable[[], None] | None = None
    video_card_refresh: dict[str, Callable[[], None]] = field(default_factory=dict)
    optimistic_running: set[str] = field(default_factory=set)
    workflow_poll: WorkflowPollState = field(default_factory=WorkflowPollState)
    list_refresh_in_progress: bool = False


def _ui_state() -> dict[str, Any]:
    bucket = app.storage.user
    if UI_STATE_BUCKET not in bucket:
        bucket[UI_STATE_BUCKET] = {
            "active_tab": DEFAULT_ACTIVE_TAB,
            "video_filters": dict(DEFAULT_VIDEO_FILTERS),
        }
    state = bucket[UI_STATE_BUCKET]
    if "video_filters" not in state:
        state["video_filters"] = dict(DEFAULT_VIDEO_FILTERS)
    return state


def _persist_active_tab(ctx: AppContext) -> None:
    if ctx.tabs is None:
        return
    tab_obj = ctx.tabs.value
    if tab_obj is ctx.claims_tab:
        _ui_state()["active_tab"] = "claims"
    elif tab_obj is ctx.videos_tab:
        _ui_state()["active_tab"] = "videos"
    else:
        _ui_state()["active_tab"] = "prompts"


def refresh_video_card(ctx: AppContext, video_id: str, *, reason: str = "") -> None:
    suffix = f" reason={reason}" if reason else ""
    print(f"refresh_video_card({video_id}){suffix}")
    refresher = ctx.video_card_refresh.get(video_id)
    if refresher:
        refresher()
    else:
        refresh_video_list(ctx, f"card missing {video_id}")


def refresh_video_list(ctx: AppContext, reason: str) -> None:
    print(f"refresh_video_list({reason})")
    if ctx.list_refresh_in_progress:
        print(f"refresh_video_list({reason}) skipped — already in progress")
        return
    if ctx.refresh_video_list_fn:
        ctx.list_refresh_in_progress = True
        try:
            ctx.refresh_video_list_fn()
        finally:
            ctx.list_refresh_in_progress = False


def refresh_discovery_bar(ctx: AppContext) -> None:
    if ctx.refresh_discovery_bar_fn:
        ctx.refresh_discovery_bar_fn()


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
            c.clip_command, c.status, c.validation_warning, c.created_at, c.source_model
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


def _apply_workflow_state_filter(workflow_state: str) -> tuple[str, list[str]]:
    if workflow_state == "needs_subtitles":
        return (
            " AND v.transcript_status IN ('not_started', 'error', 'download_error', 'no_transcript')",
            [],
        )
    if workflow_state == "needs_parse":
        return " AND v.transcript_status IN ('downloaded', 'parse_error')", []
    if workflow_state == "needs_segment":
        return " AND v.transcript_status IN ('parsed', 'segment_error')", []
    if workflow_state == "needs_claims":
        return " AND v.transcript_status = 'segmented'", []
    if workflow_state == "deferred":
        return "", []
    if workflow_state == "error":
        return (
            " AND v.transcript_status IN "
            "('error', 'download_error', 'no_transcript', 'parse_error', 'segment_error')",
            [],
        )
    return "", []


def fetch_videos(
    *,
    channel: str,
    source_kind: str,
    transcript_status: str,
    video_status: str,
    workflow_state: str,
    search: str,
    only_jaga: bool,
    only_claims: bool,
    published_after: str,
    published_before: str,
    added_today: bool,
) -> list[dict[str, Any]]:
    sql = _video_aggregate_select() + " WHERE 1=1"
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
    wf_sql, wf_params = _apply_workflow_state_filter(workflow_state)
    sql += wf_sql
    params.extend(wf_params)
    if search.strip():
        sql += " AND v.title LIKE ?"
        params.append(f"%{search.strip()}%")
    after = _normalize_date_filter(published_after)
    if after:
        sql += " AND v.upload_date >= ?"
        params.append(after)
    before = _normalize_date_filter(published_before)
    if before:
        sql += " AND v.upload_date <= ?"
        params.append(before)
    if added_today:
        sql += " AND date(v.discovered_at) >= date('now', 'localtime')"
    sql += " GROUP BY v.video_id"
    having_parts: list[str] = []
    if only_jaga:
        having_parts.append("jaga_segment_count > 0")
    if only_claims or workflow_state == "has_claims":
        having_parts.append("claim_count > 0")
    if workflow_state == "needs_claims":
        having_parts.append("pending_claim_segments > 0")
    if workflow_state == "deferred":
        having_parts.append(
            "(v.transcript_status IN ('download_deferred', 'parse_deferred', 'segment_deferred') "
            "OR deferred_claim_segments > 0)"
        )
    if workflow_state == "error":
        having_parts.append(
            "(transcript_status IN ('error', 'download_error', 'no_transcript', "
            "'parse_error', 'segment_error') OR claim_error_segments > 0)"
        )
    if having_parts:
        sql += " HAVING " + " AND ".join(having_parts)
    sql += """
        ORDER BY
            CASE WHEN v.upload_date IS NOT NULL AND trim(v.upload_date) != ''
                THEN v.upload_date ELSE '00000000' END DESC,
            COALESCE(v.discovered_at, '') DESC,
            v.video_id DESC
        LIMIT ?
    """
    params.append(VIDEOS_LIMIT)
    conn = connect_db()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def fetch_video_by_id(video_id: str) -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            _video_aggregate_select() + " WHERE v.video_id = ? GROUP BY v.video_id",
            (video_id,),
        ).fetchone()
        return dict(row) if row else None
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


def format_discovered_at(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text[:16] if len(text) >= 16 else text


def format_upload_date(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    raw = str(value).strip()
    digits = "".join(c for c in raw if c.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return raw


def _normalize_date_filter(value: str) -> str | None:
    text = (value or "").strip().replace("-", "")
    if len(text) == 8 and text.isdigit():
        return text
    return None


def _video_aggregate_select() -> str:
    return """
        SELECT
            v.video_id, v.channel_name, v.title, v.url, v.source_kind,
            v.upload_date, v.discovered_at, v.transcript_status, v.status,
            COUNT(DISTINCT s.segment_id) AS segment_count,
            SUM(CASE WHEN s.is_jaga_related = 1 THEN 1 ELSE 0 END) AS jaga_segment_count,
            COUNT(DISTINCT c.claim_id) AS claim_count,
            MAX(c.created_at) AS last_claim_at,
            SUM(CASE WHEN s.is_jaga_related = 1
                AND COALESCE(s.claims_status, 'pending') = 'pending'
                THEN 1 ELSE 0 END) AS pending_claim_segments,
            SUM(CASE WHEN s.is_jaga_related = 1
                AND COALESCE(s.claims_status, 'pending') = 'claim_error'
                THEN 1 ELSE 0 END) AS claim_error_segments,
            SUM(CASE WHEN s.is_jaga_related = 1
                AND COALESCE(s.claims_status, 'pending') = 'deferred'
                THEN 1 ELSE 0 END) AS deferred_claim_segments
        FROM videos v
        LEFT JOIN transcript_segments s ON s.video_id = v.video_id
        LEFT JOIN transcript_claims c ON c.video_id = v.video_id
    """


def _video_editorial_status(video: dict[str, Any]) -> str:
    return str(video.get("status") or "discovered")


def is_editorial_inactive(video: dict[str, Any]) -> bool:
    return _video_editorial_status(video) in ("ignored", "archived")


def _render_status_chip(text: str, css: str) -> None:
    ui.html(f'<span class="jd-badge {css}">{text}</span>')


def _render_meta_row(icon: str, label: str, value: str) -> None:
    ui.html(
        f'<div class="jd-meta-row">'
        f'<span class="jd-meta-icon">{icon}</span>'
        f"<span><strong>{label}:</strong> {value}</span>"
        f"</div>"
    )


def _transcript_chip(
    transcript_status: str,
    *,
    segment_count: int = 0,
    jaga_segment_count: int = 0,
) -> tuple[str, str]:
    ts = transcript_status or "not_started"
    if ts == "segmented" and segment_count == 0:
        return ("Brak segmentów", "jd-ts-deferred")
    if ts == "segmented" and segment_count > 0 and jaga_segment_count == 0:
        return ("Segmenty bez Jaga", "jd-ts-deferred")
    if ts in TRANSCRIPT_STATUS_CHIP:
        return TRANSCRIPT_STATUS_CHIP[ts]
    if ts.endswith("_deferred"):
        return TRANSCRIPT_STATUS_CHIP.get("download_deferred", ("Wstrzymane", "jd-ts-deferred"))
    if "error" in ts:
        return TRANSCRIPT_STATUS_CHIP.get("error", ("Błąd", "jd-ts-error"))
    return (ts, "jd-ts-not_started")


def _render_workflow_stepper(
    step_statuses: dict[str, str],
    step_labels: dict[str, str] | None = None,
) -> None:
    overrides = step_labels or {}
    parts: list[str] = []
    for key, _title in WORKFLOW_STEPS:
        state = step_statuses.get(key, "pending")
        icon = STEP_ICONS.get(state, "⬜")
        label = overrides.get(key) or STEP_LABELS.get(key, key)
        css = STEP_CSS.get(state, "jd-wf-pending")
        parts.append(
            f'<span class="jd-wf-step {css}">{icon} {label}</span>'
        )
    ui.html("".join(parts)).classes("mt-2 flex-wrap")


def _render_transcript_debug_panel(video_id: str, video_url: str | None) -> None:
    with ui.expansion("Debug transcript search", icon="search", value=False).classes("w-full mt-2"):
        results_box = ui.column().classes("w-full gap-1")

        def run_search() -> None:
            results_box.clear()
            hits = search_transcript_cues_by_terms(video_id)
            with results_box:
                ui.label(f"Trafione cue: {len(hits)}").classes("jd-meta font-medium")
                if not hits:
                    ui.label(
                        "Brak trafień dla fraz diagnostycznych w transcript_cues."
                    ).classes("jd-meta italic")
                    return
                for hit in hits[:80]:
                    terms = ", ".join(hit.get("matched_terms") or [])
                    ts_range = f"{hit.get('start_time')} → {hit.get('end_time')}"
                    snippet = (hit.get("text") or "")[:240]
                    if len(hit.get("text") or "") > 240:
                        snippet += "…"
                    with ui.row().classes("w-full gap-2 items-start flex-wrap border-b pb-2 mb-2"):
                        with ui.column().classes("gap-0 flex-1 min-w-0"):
                            ui.label(f"{ts_range} · [{terms}]").classes("jd-meta font-medium")
                            for warn in hit.get("match_warnings") or []:
                                ui.label(warn).classes("text-amber-700 text-xs")
                            ui.label(snippet).classes("text-sm")
                        yt = youtube_timestamp_url(
                            video_url or "",
                            float(hit.get("start_seconds") or 0),
                        )
                        if yt:
                            ui.link("YouTube", yt, new_tab=True).classes("text-sm shrink-0")

        ui.button(
            "Search transcript terms",
            icon="manage_search",
            on_click=run_search,
        ).props("outline dense color=grey-8")
        ui.label(
            "Szuka w transcript_cues: jagiell, jaga, masłow, białyst, transfer, …"
        ).classes("jd-meta mt-1")


def _render_discovery_output(job: dict[str, Any] | None) -> None:
    with ui.expansion("Last discovery", icon="travel_explore", value=False).classes("w-full"):
        if not job:
            ui.label("Brak uruchomień discovery.").classes("jd-meta italic")
            return
        status = job.get("status") or "—"
        status_cls = "jd-meta"
        if status == "error":
            status_cls = "text-red-700 font-medium"
        elif status == "success":
            status_cls = "text-green-700 font-medium"
        ui.label(f"job_id: {job.get('job_id')} · status: {status}").classes(status_cls)
        ui.label(
            f"started: {format_created_at(job.get('started_at'))} · "
            f"finished: {format_created_at(job.get('finished_at'))} · "
            f"return_code: {job.get('return_code')}"
        ).classes("jd-meta")
        if job.get("command"):
            ui.label("command:").classes("jd-meta font-bold mt-1")
            ui.label(job["command"]).classes("jd-job-out text-gray-700")
        if job.get("stdout"):
            ui.label("stdout:").classes("jd-meta font-bold mt-1")
            with ui.scroll_area().classes("w-full max-h-48 border rounded p-2 bg-gray-50"):
                ui.label(job["stdout"]).classes("jd-job-out")
        if job.get("stderr"):
            ui.label("stderr:").classes("jd-meta font-bold mt-1")
            with ui.scroll_area().classes("w-full max-h-48 border rounded p-2 bg-red-50"):
                ui.label(job["stderr"]).classes("jd-job-out text-red-900")


def _render_last_job_output(job: dict[str, Any] | None) -> None:
    with ui.expansion("Last command output", icon="terminal", value=False).classes("w-full mt-2"):
        if not job:
            ui.label("Brak uruchomień workflow dla tego filmu.").classes("jd-meta italic")
            return
        job = enrich_job(job) or job
        status = job.get("status") or "—"
        status_cls = "jd-meta"
        if status == "skipped":
            status_cls = "text-amber-800 font-medium"
        elif status == "error":
            status_cls = "text-red-700 font-medium"
        elif status == "success":
            status_cls = "text-green-700 font-medium"
        ui.label(f"job_id: {job.get('job_id')}").classes("jd-meta")
        ui.label(f"step: {job.get('step')} · status: {status}").classes(status_cls)
        ui.label(
            f"started: {format_created_at(job.get('started_at'))} · "
            f"finished: {format_created_at(job.get('finished_at'))} · "
            f"return_code: {job.get('return_code')}"
        ).classes("jd-meta")
        if job.get("skip_reason"):
            ui.label(f"skip_reason: {job['skip_reason']}").classes("text-amber-800 text-sm mt-1")
        dl = job.get("download_summary") or {}
        if dl:
            ui.label("Napisy:").classes("jd-meta font-bold mt-2")
            ui.label(
                f"selected_sub_lang: {dl.get('selected_sub_lang') or '—'}"
            ).classes("jd-meta")
            ui.label(
                f"transcript_path: {dl.get('transcript_path') or '—'}"
            ).classes("jd-meta")
            files = dl.get("downloaded_files") or []
            if files:
                ui.label(f"downloaded_files ({len(files)}):").classes("jd-meta font-bold mt-1")
                ui.label("\n".join(files)).classes("jd-job-out text-gray-700")
            if dl.get("skipped_existing"):
                ui.label("Użyto istniejącego VTT (bez ponownego pobierania).").classes(
                    "text-amber-800 text-sm mt-1"
                )
        seg = job.get("segment_summary") or {}
        if seg:
            ui.label("Segmentacja:").classes("jd-meta font-bold mt-2")
            ui.label(
                f"matching_mode: {seg.get('matching_mode') or '—'} · "
                f"hit cue count: {seg.get('hit_cue_count') if seg.get('hit_cue_count') is not None else '—'} · "
                f"merged windows: {seg.get('merged_windows') if seg.get('merged_windows') is not None else '—'}"
            ).classes("jd-meta")
            ui.label(
                f"segments_created_count: {seg.get('segments_created_count') if seg.get('segments_created_count') is not None else '—'} · "
                f"jaga_related_segments_count: {seg.get('jaga_related_segments_count') if seg.get('jaga_related_segments_count') is not None else '—'}"
            ).classes("jd-meta")
            if seg.get("segment_warning"):
                ui.label(str(seg["segment_warning"])).classes("text-amber-800 text-sm mt-1")
        cl = job.get("claims_summary") or {}
        if cl:
            ui.label("Claims extraction:").classes("jd-meta font-bold mt-2")
            ui.label(
                f"checked_segments: {cl.get('checked_segments_count') if cl.get('checked_segments_count') is not None else '—'} · "
                f"claims_created: {cl.get('claims_created_count') if cl.get('claims_created_count') is not None else '—'}"
            ).classes("jd-meta")
            applied = cl.get("min_score_applied")
            if applied is None and cl.get("min_score") is not None:
                ui.label(
                    "min_score: per-video (all pending jaga-related segments)"
                ).classes("jd-meta")
            else:
                ui.label(
                    f"min_score applied: {applied if applied is not None else '—'}"
                ).classes("jd-meta")
            if cl.get("jaga_below_min_score_warning"):
                ui.label(str(cl["jaga_below_min_score_warning"])).classes(
                    "text-amber-800 text-sm mt-1"
                )
        if job.get("command"):
            ui.label("command:").classes("jd-meta font-bold mt-1")
            ui.label(job["command"]).classes("jd-job-out text-gray-700")
        if job.get("stdout"):
            ui.label("stdout:").classes("jd-meta font-bold mt-1")
            with ui.scroll_area().classes("w-full max-h-48 border rounded p-2 bg-gray-50"):
                ui.label(job["stdout"]).classes("jd-job-out")
        if job.get("stderr"):
            ui.label("stderr:").classes("jd-meta font-bold mt-1 text-red-700")
            with ui.scroll_area().classes("w-full max-h-48 border rounded p-2 bg-red-50"):
                ui.label(job["stderr"]).classes("jd-job-out text-red-900")


def poll_workflow_jobs(ctx: AppContext) -> None:
    """Timer callback: refresh only cards with running/finished jobs."""
    mark_stale_running_jobs(30)
    running_jobs = fetch_all_running_jobs()
    current_ids = {int(j["job_id"]) for j in running_jobs}
    prev_ids = set(ctx.workflow_poll.running_ids)
    completed_tracked = prev_ids - current_ids

    if not running_jobs and not completed_tracked:
        print("timer tick skipped/no running jobs")
        return

    discovery_finished = False
    discovery_running = False
    videos_to_refresh: set[str] = set()

    for job_id in completed_tracked:
        label = ctx.workflow_poll.pending_labels.pop(job_id, None)
        if not label:
            continue
        job = get_job_by_id(job_id)
        if not job or job.get("status") == "running":
            continue
        print("timer detected finished job")
        notify_type, message = finished_job_message(job, label)
        ui.notify(message, type=notify_type)
        vid = job.get("video_id") or ""
        if vid == GLOBAL_VIDEO_ID:
            discovery_finished = True
        elif vid:
            ctx.optimistic_running.discard(vid)
            videos_to_refresh.add(vid)
        if job.get("step") == "claims" and ctx.refresh_claims:
            ctx.refresh_claims()

    ctx.workflow_poll.running_ids = current_ids

    for job in running_jobs:
        vid = job.get("video_id") or ""
        if vid == GLOBAL_VIDEO_ID:
            discovery_running = True
        elif vid:
            videos_to_refresh.add(vid)

    if discovery_running or discovery_finished:
        refresh_discovery_bar(ctx)
    if discovery_finished:
        refresh_video_list(ctx, "discovery finished")

    for video_id in videos_to_refresh:
        refresh_video_card(ctx, video_id, reason="timer poll")


def _register_running_job(ctx: AppContext, job_id: int, label: str) -> None:
    ctx.workflow_poll.running_ids.add(job_id)
    ctx.workflow_poll.pending_labels[job_id] = label


async def _execute_job_subprocess(
    job_id: int,
    cmd: list[str],
    *,
    step: str | None = None,
) -> None:
    """Background only — no UI calls."""
    await asyncio.to_thread(
        run_subprocess_and_finish_job,
        job_id,
        cmd,
        cwd=PROJECT_ROOT,
        step=step,
    )


async def run_video_step(
    ctx: AppContext,
    video_id: str,
    step: str,
    script_args: list[str],
    label: str,
) -> None:
    """Start job, refresh only this card, run subprocess in background (no await)."""
    mark_stale_running_jobs(30)
    ensure_workflow_jobs_table()
    if get_running_job(video_id) or video_id in ctx.optimistic_running:
        ui.notify("Job already running for this video", type="warning")
        refresh_video_card(ctx, video_id, reason="duplicate job blocked")
        return

    blocked = gemini_step_blocked(step)
    if blocked:
        ui.notify(blocked, type="warning")
        return

    cmd = [PYTHON, str(SCRIPTS_DIR / script_args[0]), *script_args[1:]]
    command_str = " ".join(cmd)
    job_id = create_job(video_id, step, command_str)
    _register_running_job(ctx, job_id, label)
    ctx.optimistic_running.add(video_id)
    ui.notify(f"Started: {label} for {video_id}", type="info")
    refresh_video_card(ctx, video_id, reason="job started")
    await asyncio.sleep(0)
    asyncio.create_task(_execute_job_subprocess(job_id, cmd))


async def run_global_discovery(ctx: AppContext) -> None:
    """Start discovery job, refresh discovery bar only, subprocess in background."""
    mark_stale_running_jobs(30)
    ensure_workflow_jobs_table()
    if get_running_discovery_job():
        ui.notify("Discovery już trwa", type="warning")
        refresh_discovery_bar(ctx)
        return

    cmd = [PYTHON, str(SCRIPTS_DIR / "discover_youtube.py")]
    command_str = " ".join(cmd)
    job_id = create_job(GLOBAL_VIDEO_ID, DISCOVER_STEP, command_str)
    _register_running_job(ctx, job_id, "Sprawdź nowe transmisje")
    ui.notify("Started: Sprawdź nowe transmisje", type="info")
    refresh_discovery_bar(ctx)
    await asyncio.sleep(0)
    asyncio.create_task(_execute_job_subprocess(job_id, cmd, step=DISCOVER_STEP))


async def run_next_step_for_video(ctx: AppContext, video: dict[str, Any]) -> None:
    video_id = video["video_id"]
    fresh = fetch_video_by_id(video_id) or video
    editorial = _video_editorial_status(fresh)
    if editorial in EDITORIAL_STATUS_MESSAGES:
        ui.notify(EDITORIAL_STATUS_MESSAGES[editorial], type="warning")
        return
    if is_workflow_paused(fresh):
        ui.notify("Workflow paused — use Resume before Run next step.", type="warning")
        return
    step, script_args, info = determine_next_step(fresh)
    if not step or not script_args:
        ui.notify(info or "Brak kolejnego kroku.", type="info")
        return
    label, _ = script_args_for_step(video_id, step)
    await run_video_step(ctx, video_id, step, script_args, label)


async def run_manual_step(
    ctx: AppContext,
    video: dict[str, Any],
    step: str,
) -> None:
    video_id = video["video_id"]
    fresh = fetch_video_by_id(video_id) or video
    editorial = _video_editorial_status(fresh)
    if editorial in EDITORIAL_STATUS_MESSAGES:
        ui.notify(EDITORIAL_STATUS_MESSAGES[editorial], type="warning")
        return
    if is_workflow_paused(fresh):
        ui.notify("Workflow paused — use Resume first.", type="warning")
        return
    hint = human_skip_for_manual(step, fresh)
    label, script_args = script_args_for_step(
        video_id, step, force=(step == "subtitles")
    )
    if hint:
        ui.notify(hint, type="warning")
    await run_video_step(ctx, video_id, step, script_args, label)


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
        if claim.get("validation_warning"):
            badges.append(
                _badge("Wymaga weryfikacji: kontekst niepewny", "jd-validation-warning")
            )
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
    ensure_workflow_jobs_table()
    mark_stale_running_jobs(30)
    for job in fetch_all_running_jobs():
        jid = int(job["job_id"])
        ctx.workflow_poll.running_ids.add(jid)
        vid = job.get("video_id")
        if vid and vid != GLOBAL_VIDEO_ID:
            ctx.optimistic_running.add(vid)

    saved_filters = _ui_state().setdefault("video_filters", dict(DEFAULT_VIDEO_FILTERS))
    channels = ["all"] + fetch_distinct_channels()
    t_statuses = [TRANSCRIPT_STATUS_ALL] + fetch_distinct_transcript_statuses()
    filter_flags: dict[str, bool] = {"added_today": False}

    def _persist_filters() -> None:
        saved_filters["channel"] = ch_sel.value or "all"
        saved_filters["source_kind"] = sk_sel.value or "all"
        saved_filters["transcript_status"] = ts_sel.value or TRANSCRIPT_STATUS_ALL
        saved_filters["video_status"] = vs_sel.value or VIDEO_STATUS_DEFAULT
        saved_filters["workflow_state"] = wf_sel.value or WORKFLOW_STATE_ALL
        saved_filters["search"] = search_in.value or ""
        saved_filters["published_after"] = pub_after_in.value or ""
        saved_filters["published_before"] = pub_before_in.value or ""
        saved_filters["only_jaga"] = bool(jaga_cb.value)
        saved_filters["only_claims"] = bool(claims_cb.value)

    def _filter_kwargs() -> dict[str, Any]:
        added_today = filter_flags.pop("added_today", False)
        return {
            "channel": ch_sel.value or saved_filters.get("channel", "all"),
            "source_kind": sk_sel.value or saved_filters.get("source_kind", "all"),
            "transcript_status": ts_sel.value or saved_filters.get(
                "transcript_status", TRANSCRIPT_STATUS_ALL
            ),
            "video_status": vs_sel.value or saved_filters.get(
                "video_status", VIDEO_STATUS_DEFAULT
            ),
            "workflow_state": wf_sel.value or saved_filters.get(
                "workflow_state", WORKFLOW_STATE_ALL
            ),
            "search": search_in.value or saved_filters.get("search", ""),
            "only_jaga": bool(jaga_cb.value),
            "only_claims": bool(claims_cb.value),
            "published_after": pub_after_in.value or saved_filters.get("published_after", ""),
            "published_before": pub_before_in.value or saved_filters.get("published_before", ""),
            "added_today": added_today,
        }

    @ui.refreshable
    def discovery_bar_panel() -> None:
        running = get_running_discovery_job()
        last = get_last_discovery_job()
        with ui.column().classes("w-full mb-3"):
            with ui.card().classes("w-full p-3"):
                with ui.row().classes("items-center gap-3 flex-wrap w-full"):
                    async def _on_discover() -> None:
                        await run_global_discovery(ctx)

                    btn_props = "color=teal"
                    if running:
                        btn_props += " disable"
                    ui.button(
                        "Sprawdź nowe transmisje",
                        icon="travel_explore",
                        on_click=_on_discover,
                    ).props(btn_props)
                    if running:
                        ui.spinner(size="sm")
                        ui.label(
                            f"Discovery: running… Job #{running.get('job_id')}"
                        ).classes("jd-wf-running-banner")
                    elif last:
                        ui.label(f"Ostatnie discovery: {last.get('status') or '—'}").classes(
                            "jd-meta"
                        )
                    gemini_ok = is_gemini_configured()
                    gemini_cls = (
                        "text-green-700 font-medium" if gemini_ok else "text-amber-800 font-medium"
                    )
                    ui.label(
                        f"Gemini API: {'configured' if gemini_ok else 'missing'}"
                    ).classes(gemini_cls)
                _render_discovery_output(last)

    discovery_bar_panel()
    ctx.refresh_discovery_bar_fn = discovery_bar_panel.refresh

    with ui.card().classes("w-full mb-4 p-4"):
        with ui.row().classes("items-end gap-3 flex-wrap"):
            ch_sel = ui.select(
                {c: c if c != "all" else "Wszystkie kanały" for c in channels},
                value=saved_filters.get("channel", "all"),
                label="Kanał",
            ).classes("w-44")
            sk_sel = ui.select(
                SOURCE_KIND_LABELS,
                value=saved_filters.get("source_kind", "all"),
                label="Źródło",
            ).classes("w-32")
            ts_sel = ui.select(
                {s: s if s != TRANSCRIPT_STATUS_ALL else "Wszystkie" for s in t_statuses},
                value=saved_filters.get("transcript_status", TRANSCRIPT_STATUS_ALL),
                label="Transcript",
            ).classes("w-40")
            vs_sel = ui.select(
                VIDEO_STATUS_LABELS,
                value=saved_filters.get("video_status", VIDEO_STATUS_DEFAULT),
                label="Status filmu",
            ).classes("w-36")
            wf_sel = ui.select(
                WORKFLOW_STATE_LABELS,
                value=saved_filters.get("workflow_state", WORKFLOW_STATE_ALL),
                label="Workflow",
            ).classes("w-40")
            search_in = ui.input("Szukaj tytuł").props("clearable").classes("w-48")
            search_in.set_value(saved_filters.get("search", ""))
            pub_after_in = ui.input("Opublikowano od (YYYYMMDD)").props("clearable").classes("w-44")
            pub_after_in.set_value(saved_filters.get("published_after", ""))
            pub_before_in = ui.input("Opublikowano do (YYYYMMDD)").props("clearable").classes("w-44")
            pub_before_in.set_value(saved_filters.get("published_before", ""))
            jaga_cb = ui.checkbox("Tylko Jaga", value=bool(saved_filters.get("only_jaga")))
            claims_cb = ui.checkbox("Tylko claims", value=bool(saved_filters.get("only_claims")))
            ui.button(
                "Odśwież",
                icon="refresh",
                on_click=lambda: refresh_video_list(ctx, "manual refresh button"),
            ).props("color=primary")

        for widget in (
            ch_sel, sk_sel, ts_sel, vs_sel, wf_sel,
            search_in, pub_after_in, pub_before_in, jaga_cb, claims_cb,
        ):
            widget.on_value_change(lambda _e: _persist_filters())

        with ui.row().classes("gap-2 mt-2 flex-wrap"):
            def _preset(name: str) -> None:
                filter_flags["added_today"] = False
                if name == "active":
                    vs_sel.set_value("discovered")
                elif name == "hidden":
                    vs_sel.set_value("ignored")
                elif name == "archive":
                    vs_sel.set_value("archived")
                elif name == "all_videos":
                    vs_sel.set_value("all")
                elif name == "newest":
                    wf_sel.set_value(WORKFLOW_STATE_ALL)
                    ts_sel.set_value(TRANSCRIPT_STATUS_ALL)
                    pub_after_in.set_value("")
                    pub_before_in.set_value("")
                elif name == "added_today":
                    wf_sel.set_value(WORKFLOW_STATE_ALL)
                    ts_sel.set_value(TRANSCRIPT_STATUS_ALL)
                    filter_flags["added_today"] = True
                elif name == "needs_action":
                    wf_sel.set_value("needs_subtitles")
                elif name == "has_claims":
                    wf_sel.set_value("has_claims")
                    claims_cb.set_value(True)
                elif name == "deferred":
                    wf_sel.set_value("deferred")
                elif name == "errors":
                    wf_sel.set_value("error")
                _persist_filters()
                refresh_video_list(ctx, f"preset {name}")

            for label, key in [
                ("Aktywne", "active"),
                ("Ukryte", "hidden"),
                ("Archiwum", "archive"),
                ("Wszystkie", "all_videos"),
            ]:
                ui.button(label, on_click=lambda k=key: _preset(k)).props("dense color=primary outline")
            for label, key in [
                ("Newest online", "newest"),
                ("Added today", "added_today"),
                ("Needs action", "needs_action"),
                ("Has claims", "has_claims"),
                ("Deferred", "deferred"),
                ("Errors", "errors"),
            ]:
                ui.button(label, on_click=lambda k=key: _preset(k)).props("dense outline")

    def render_video_card_content(
        video_id: str,
        *,
        running_job: dict[str, Any] | None,
        last_job: dict[str, Any] | None,
        video: dict[str, Any],
    ) -> None:
        vid = video_id
        editorial = _video_editorial_status(video)
        segment_count = int(video.get("segment_count") or 0)
        jaga_segment_count = int(video.get("jaga_segment_count") or 0)
        running_step = running_job.get("step") if running_job else None
        step_statuses, step_labels = compute_step_statuses(video, running_step)
        is_running = running_job is not None or vid in ctx.optimistic_running
        paused = is_workflow_paused(video)
        editorial_locked = is_editorial_inactive(video)
        workflow_locked = is_running or paused or editorial_locked
        deferred_info = get_deferred_ui(video)
        claim_count = int(video.get("claim_count") or 0)

        card_classes = "w-full p-4"
        if editorial == "ignored":
            card_classes += " jd-video-card-ignored"
        elif editorial == "archived":
            card_classes += " jd-video-card-archived"

        ts = video.get("transcript_status") or "not_started"
        vs_label, vs_css = VIDEO_STATUS_CHIP.get(
            editorial, (editorial, "jd-ts-not_started")
        )
        ts_label, ts_css = _transcript_chip(
            ts,
            segment_count=segment_count,
            jaga_segment_count=jaga_segment_count,
        )
        next_label, _, next_hint = determine_next_step(video)
        last_status = (last_job or {}).get("status") or "—"
        gemini_ok = is_gemini_configured()
        gemini_claims_blocked = not gemini_ok and next_label == "claims"

        with ui.card().classes(card_classes):
            with ui.row().classes("w-full justify-between gap-2 flex-wrap items-start"):
                with ui.column().classes("gap-0 flex-1 min-w-0"):
                    ui.label(video.get("title") or vid).classes("jd-video-title")
                    ui.label(
                        f"{video.get('channel_name') or '—'} · "
                        f"{video.get('source_kind') or '—'} · {vid}"
                    ).classes("jd-meta")
                    with ui.row().classes("jd-video-header-badges"):
                        _render_status_chip(vs_label, vs_css)
                        _render_status_chip(ts_label, ts_css)
                        if paused and not editorial_locked and ts != "download_deferred":
                            _render_status_chip("Wstrzymane", "jd-ts-deferred")
                        if ts.endswith("_error") or ts in ("error", "no_transcript"):
                            _render_status_chip("Uwaga", "jd-ts-error")
                if video.get("url"):
                    ui.link("YouTube", video["url"], new_tab=True).classes("text-sm")

            _render_meta_row("📅", "Opublikowano", format_upload_date(video.get("upload_date")))
            _render_meta_row(
                "🕒", "Dodano do bazy", format_discovered_at(video.get("discovered_at"))
            )

            _render_workflow_stepper(step_statuses, step_labels)

            if editorial_locked:
                ui.label(EDITORIAL_STATUS_MESSAGES[editorial]).classes("jd-editorial-banner")

            if deferred_info and not editorial_locked:
                with ui.row().classes("jd-deferred-banner w-full items-center justify-between flex-wrap"):
                    with ui.column().classes("gap-0"):
                        ui.label("Wstrzymane / Deferred").classes("font-bold")
                        ui.label(deferred_info["description"]).classes("text-sm")
                    ui.button(
                        deferred_info["label"],
                        on_click=lambda v=vid, d=deferred_info: _resume_workflow(v, d),
                    ).props("dense color=amber")

            if is_running and running_job:
                with ui.row().classes("items-center gap-2 mt-2"):
                    ui.spinner(size="sm")
                    ui.label(
                        f"Operacja trwa… Running: "
                        f"{STEP_LABELS.get(running_step or '', running_step or '…')} · "
                        f"Job #{running_job.get('job_id')}"
                    ).classes("jd-wf-running-banner")
            elif is_running:
                with ui.row().classes("items-center gap-2 mt-2"):
                    ui.spinner(size="sm")
                    ui.label("Operacja trwa…").classes("jd-wf-running-banner")

            with ui.row().classes("gap-4 mt-2 flex-wrap"):
                _render_meta_row("🧩", "Segmenty", str(int(video.get("segment_count") or 0)))
                _render_meta_row(
                    "🟡", "Jaga segmenty", str(int(video.get("jaga_segment_count") or 0))
                )
                _render_meta_row("🧠", "Claims", str(claim_count))

            _render_meta_row("⚙️", "Ostatni job", last_status)
            if next_hint and not next_label:
                _render_meta_row("➡️", "Następny krok", next_hint)
            elif next_label:
                _render_meta_row(
                    "➡️",
                    "Następny krok",
                    STEP_LABELS.get(next_label, next_label),
                )

            run_props = "color=primary"
            if workflow_locked or gemini_claims_blocked:
                run_props += " disable"

            def _next_step_handler(v: dict[str, Any] = video) -> Any:
                async def _run() -> None:
                    await run_next_step_for_video(ctx, v)
                return _run

            with ui.row().classes("gap-2 mt-3 flex-wrap w-full"):
                ui.button(
                    "Run next step",
                    icon="play_arrow",
                    on_click=_next_step_handler(),
                ).props(run_props)
                show_props = "outline dense color=primary"
                if claim_count <= 0:
                    show_props += " disable"
                ui.button(
                    "Show claims",
                    on_click=lambda v=vid: show_claims_for_video(ctx, v),
                ).props(show_props)

            if paused and not editorial_locked:
                ui.label("Run next step wymaga Resume.").classes("text-xs text-amber-700 mt-1")
            if gemini_claims_blocked and not editorial_locked:
                ui.label(GEMINI_MISSING_MESSAGE).classes("text-xs text-amber-700 mt-1")

            def _manual_handler(v: dict[str, Any], workflow_step: str) -> Any:
                async def _run() -> None:
                    await run_manual_step(ctx, v, workflow_step)
                return _run

            with ui.expansion("Zaawansowane akcje", icon="tune", value=False).classes("w-full mt-2"):
                with ui.row().classes("gap-2 flex-wrap"):
                    adv = "outline dense"
                    if workflow_locked:
                        adv += " disable"
                    ui.button(
                        "Download subtitles",
                        on_click=_manual_handler(video, "subtitles"),
                    ).props(f"{adv} color=blue")
                    ui.button(
                        "Parse VTT",
                        on_click=_manual_handler(video, "parsed"),
                    ).props(f"{adv} color=indigo")
                    ui.button(
                        "Fast segment",
                        on_click=_manual_handler(video, "segmented"),
                    ).props(f"{adv} color=teal")
                    ui.button(
                        "Extract Gemini",
                        on_click=_manual_handler(video, "claims"),
                    ).props(
                        f"{adv} color=purple"
                        + (" disable" if not gemini_ok else "")
                    )
                    if not gemini_ok:
                        ui.label(GEMINI_MISSING_MESSAGE).classes("jd-meta w-full")
                    ui.button(
                        "Refresh status",
                        icon="refresh",
                        on_click=lambda v=vid: refresh_video_card(ctx, v, reason="card refresh button"),
                    ).props("flat dense")
                with ui.row().classes("gap-2 mt-2 flex-wrap"):
                    if editorial == "discovered":
                        ui.button(
                            "Ukryj jako nieistotne",
                            on_click=lambda v=vid: set_video_status(v, "ignored"),
                        ).props("flat dense color=grey")
                        ui.button(
                            "Archiwizuj",
                            on_click=lambda v=vid: set_video_status(v, "archived"),
                        ).props("flat dense color=grey-8")
                    else:
                        ui.button(
                            "Przywróć do aktywnych",
                            on_click=lambda v=vid: set_video_status(v, "discovered"),
                        ).props("flat dense color=primary")

            _render_transcript_debug_panel(vid, video.get("url"))
            _render_last_job_output(enrich_job(last_job) if last_job else None)

    def _resume_workflow(video_id: str, info: dict[str, Any]) -> None:
        try:
            if info.get("kind") == "transcript":
                resume_transcript_workflow(video_id, info["resume_status"])
                ui.notify(
                    f"{video_id}: transcript_status → {info['resume_status']}",
                    type="positive",
                )
            else:
                count = resume_claims_workflow(video_id)
                ui.notify(
                    f"{video_id}: wznowiono claims na {count} segmencie(ach)",
                    type="positive",
                )
            refresh_video_card(ctx, video_id, reason="resume workflow")
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")

    def set_video_status(video_id: str, status: str) -> None:
        try:
            update_video_editorial_status(video_id, status)
            label = EDITORIAL_NOTIFY_LABELS.get(status, status)
            ui.notify(f"Film {video_id}: {label}", type="positive")
            current_filter = vs_sel.value or VIDEO_STATUS_DEFAULT
            if current_filter != "all" and status != current_filter:
                refresh_video_list(ctx, "editorial status filter mismatch")
            else:
                refresh_video_card(ctx, video_id, reason="editorial status")
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")

    @ui.refreshable
    def video_list_panel() -> None:
        ctx.video_card_refresh.clear()
        _persist_filters()
        try:
            videos = fetch_videos(**_filter_kwargs())
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")
            ui.label(f"Błąd ładowania listy: {exc}").classes("text-red-700")
            return

        with ui.column().classes("w-full gap-3"):
            ui.label(f"Filmy: {len(videos)}, limit {VIDEOS_LIMIT}").classes("text-xs text-gray-400")
            if not videos:
                ui.label("Brak filmów dla filtrów.").classes("italic text-gray-400")
                return

            for video in videos:
                vid = video["video_id"]

                @ui.refreshable
                def video_card_panel(vid=vid) -> None:
                    fresh = fetch_video_by_id(vid)
                    if not fresh:
                        ui.label(f"Film {vid} niedostępny.").classes("jd-meta italic")
                        return
                    running_job = get_running_job(vid)
                    last_job = get_last_job(vid)
                    render_video_card_content(
                        vid,
                        running_job=running_job,
                        last_job=last_job,
                        video=fresh,
                    )

                video_card_panel()
                ctx.video_card_refresh[vid] = video_card_panel.refresh

    video_list_panel()
    ctx.refresh_video_list_fn = video_list_panel.refresh
    ctx.refresh_videos = lambda: refresh_video_list(ctx, "legacy refresh_videos")

    ui.timer(1.2, lambda: poll_workflow_jobs(ctx))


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
    ctx.videos_tab = videos_tab

    saved_tab = _ui_state().get("active_tab", DEFAULT_ACTIVE_TAB)
    tab_by_key = {
        "claims": claims_tab,
        "videos": videos_tab,
        "prompts": prompts_tab,
    }
    initial_tab = tab_by_key.get(saved_tab, videos_tab)

    with ui.tab_panels(tabs, value=initial_tab).classes("w-full"):
        with ui.tab_panel(claims_tab):
            build_claims_tab(ctx)
        with ui.tab_panel(videos_tab):
            build_videos_tab(ctx)
        with ui.tab_panel(prompts_tab):
            build_prompts_tab()

    tabs.on_value_change(lambda _e: _persist_active_tab(ctx))


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        host="127.0.0.1",
        port=8080,
        title="Jaga Intelligence Desk",
        reload=False,
        show=False,
        storage_secret="jaga-intelligence-desk-local-panel",
    )
