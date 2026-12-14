#!/usr/bin/env python3
"""Local NiceGUI editorial panel: claims, video workflow, prompts."""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from nicegui import app, run as nicegui_run
from nicegui import ui

logger = logging.getLogger(__name__)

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
from create_article_draft import (  # noqa: E402
    build_article_evidence_pack,
    compute_draft_key,
    fetch_claims_for_draft,
)
from video_workflow import (  # noqa: E402
    classify_video_state,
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
    finish_job,
    ACTIVE_JOBS,
    is_upcoming_or_live,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CLAIMS_LIMIT = 50
VIDEOS_LIMIT = 100


def is_job_stale(job: dict[str, Any] | None) -> bool:
    if not job or job.get("status") != "running":
        return False
    job_id = int(job["job_id"])
    if job_id in ACTIVE_JOBS:
        return False
    started_at_str = job.get("started_at")
    if started_at_str:
        try:
            started_dt = datetime.fromisoformat(started_at_str.replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - started_dt).total_seconds()
            if age > 15:
                return True
        except Exception:
            return True
    return False

EDITORIAL_STATUSES = (
    "new",
    "needs_verification",
    "tweet_candidate",
    "article_candidate",
    "rejected",
    "used_tweet",
    "used_article",
    "archived",
)
ACTIVE_CLAIM_STATUSES = (
    "new",
    "needs_verification",
    "tweet_candidate",
    "article_candidate",
)
LEGACY_CLAIM_STATUSES = ("ignored", "reviewed", "used")
REJECTED_CLAIM_STATUSES = ("rejected", "ignored")

CLAIM_ACTION_LABELS = {
    "all": "Wszystkie",
    "tweet": "Tweet",
    "article": "Artykuł",
    "other": "Ignore / inne",
}
CLAIM_STATUS_FILTER_LABELS = {
    "active": "Wszystkie aktywne",
    "new": "Nowe",
    "needs_verification": "Do weryfikacji",
    "tweet_candidate": "Kandydaci na tweet",
    "article_candidate": "Kandydaci na artykuł",
    "rejected": "Odrzucone",
    "used_tweet": "Użyte tweet",
    "used_article": "Użyte artykuł",
    "archived": "Zarchiwizowane",
    "all": "Wszystkie",
}
CLAIM_CONFIDENCE_LABELS = {
    "all": "Wszystkie",
    "high": "high",
    "medium": "medium",
    "low": "low",
}
CLAIM_VALIDATION_LABELS = {
    "all": "Wszystkie",
    "no_warning": "Bez ostrzeżeń",
    "has_warning": "Tylko z ostrzeżeniami",
}
CLAIM_DATE_LABELS = {
    "all": "Wszystkie",
    "today": "Dzisiaj",
    "24h": "Ostatnie 24h",
    "7d": "Ostatnie 7 dni",
}
CLAIM_SORT_LABELS = {
    "verification_first": "Do weryfikacji najpierw",
    "newest": "Najnowsze claimy",
    "score": "Najwyższy score",
    "oldest": "Najstarsze",
}
CLAIM_PRESETS = (
    "inbox",
    "verification",
    "tweets",
    "articles",
    "top_score",
    "warnings",
    "used",
    "rejected",
)
CLAIM_PRESET_LABELS = {
    "inbox": "Inbox",
    "verification": "Do weryfikacji",
    "tweets": "Tweety",
    "articles": "Artykuły",
    "top_score": "Top score",
    "warnings": "Ostrzeżenia",
    "used": "Użyte",
    "rejected": "Odrzucone",
}
STATUS_LABELS = {
    "new": "Nowe",
    "needs_verification": "Do weryfikacji",
    "tweet_candidate": "Kandydat na tweet",
    "article_candidate": "Kandydat na artykuł",
    "rejected": "Odrzucone",
    "used_tweet": "Użyte (tweet)",
    "used_article": "Użyte (artykuł)",
    "archived": "Zarchiwizowane",
    "ignored": "Odrzucone (legacy)",
    "reviewed": "Przejrzane (legacy)",
    "used": "Użyte (legacy)",
}
EDITORIAL_BTN_SPECS: tuple[tuple[str, str], ...] = (
    ("tweet_candidate", "Do tweeta"),
    ("article_candidate", "Do artykułu"),
    ("needs_verification", "Weryfikuj"),
    ("rejected", "Odrzuć"),
    ("used_tweet", "Użyto tweet"),
    ("used_article", "Użyto artykuł"),
    ("archived", "Archiwizuj"),
    ("new", "Przywróć nowe"),
)
ARTICLE_STATUSES = ("draft", "needs_review", "ready", "used", "archived")
ARTICLE_STATUS_LABELS = {
    "draft": "Szkic",
    "needs_review": "Do przeglądu",
    "ready": "Gotowy",
    "used": "Użyty",
    "archived": "Zarchiwizowany",
}
ARTICLE_BASKET_WARNING = (
    "Uwaga: część claimów wymaga weryfikacji. "
    "Nie traktuj szkicu jako gotowego tekstu bez sprawdzenia źródeł."
)
ACTIVE_ARTICLE_STATUSES = ("draft", "needs_review", "ready")
ARTICLE_DRAFT_FILTER_LABELS = {
    "active": "Aktywne",
    "draft": "Draft",
    "needs_review": "Needs review",
    "ready": "Ready",
    "used": "Used",
    "archived": "Archived",
    "all": "Wszystkie",
}
ARTICLE_RESEARCH_STATUS_LABELS = {
    "active": "Aktywne",
    "article_candidate": "Article candidates",
    "tweet_candidate": "Tweet candidates",
    "new": "Nowe",
    "all_non_rejected": "Wszystkie (bez odrzuconych)",
}
ARTICLE_RESEARCH_DATE_LABELS = {
    "24h": "Ostatnie 24h",
    "7d": "Ostatnie 7 dni",
    "30d": "Ostatnie 30 dni",
    "all": "Wszystkie",
}
ARTICLE_RESEARCH_VALIDATION_LABELS = {
    "no_warning": "Bez ostrzeżeń",
    "all": "Wszystkie",
    "has_warning": "Tylko z ostrzeżeniami",
}
ARTICLE_DRAFT_STATUS_CHIP: dict[str, tuple[str, str]] = {
    "draft": ("Draft", "jd-draft"),
    "needs_review": ("Do przeglądu", "jd-needs_review"),
    "ready": ("Gotowy", "jd-ready"),
    "used": ("Użyty", "jd-used"),
    "archived": ("Zarchiwizowany", "jd-archived"),
}
CREATE_DRAFT_COOLDOWN_SECONDS = 60

STATUS_NOTIFY_LABELS = {
    "new": "Przywrócono jako nowe",
    "needs_verification": "Oznaczono do weryfikacji",
    "tweet_candidate": "Oznaczono jako kandydat na tweet",
    "article_candidate": "Oznaczono jako kandydat na artykuł",
    "rejected": "Odrzucono claim",
    "used_tweet": "Oznaczono jako użyte w tweecie",
    "used_article": "Oznaczono jako użyte w artykule",
    "archived": "Zarchiwizowano claim",
}
ACTION_LABELS = {
    "tweet": "Tweet",
    "article": "Artykuł",
    "monitor": "Obserwuj",
    "ignore": "Ignoruj",
}
STATUS_COLORS = {
    "new": "blue",
    "needs_verification": "warning",
    "tweet_candidate": "cyan-8",
    "article_candidate": "green-8",
    "rejected": "grey-7",
    "used_tweet": "teal",
    "used_article": "purple",
    "archived": "blue-grey-6",
    "ignored": "grey-7",
    "reviewed": "positive",
    "used": "blue-grey-6",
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
    "waiting_for_post_live_captions": ("Oczekiwanie na napisy", "jd-ts-deferred"),
    "post_live_captions_not_visible_to_ytdlp": ("Niewidoczne dla yt-dlp", "jd-ts-deferred"),
    "only_live_chat_or_subtitles_not_ready": ("Napisy niegotowe", "jd-ts-deferred"),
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
  .jd-tweet_candidate { background:#cffafe; color:#0e7490; }
  .jd-article_candidate { background:#dcfce7; color:#15803d; }
  .jd-rejected { background:#f3f4f6; color:#6b7280; }
  .jd-archived { background:#e2e8f0; color:#475569; }
  .jd-used { background:#e2e8f0; color:#475569; }
  .jd-draft { background:#e0e7ff; color:#3730a3; }
  .jd-needs_review { background:#fef9c3; color:#854d0e; }
  .jd-ready { background:#dcfce7; color:#166534; }
  .jd-duplicate { background:#fee2e2; color:#991b1b; }
  .jd-gen-warning { background:#fffbeb; border-left:4px solid #f59e0b; padding:8px 12px; border-radius:6px; font-size:0.85rem; color:#92400e; }
  .jd-claim-text { font-size: 1.05rem; line-height: 1.65; color: #111827; font-weight: 600; }
  .jd-claim-card-warning {
    border-left: 4px solid #f59e0b;
    background: #fffbeb;
  }
  .jd-queue-stat { font-size: 0.78rem; color: #4b5563; }
  .jd-queue-stat strong { color: #111827; font-weight: 700; }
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
    "show_upcoming_live": False,
}
DEFAULT_CLAIMS_FILTERS: dict[str, Any] = {
    "action": "all",
    "status": "active",
    "min_score": 0,
    "confidence": "all",
    "validation": "all",
    "channel": "all",
    "video_id": "",
    "search": "",
    "date_range": "all",
    "sort": "verification_first",
    "preset": "",
}


@dataclass
class AppContext:
    """Shared UI refs for cross-tab actions."""
    tabs: Any = None
    claims_tab: Any = None
    videos_tab: Any = None
    articles_tab: Any = None
    video_input: Any = None
    article_claim_ids_input: Any = None
    refresh_claims: Callable[[], None] | None = None
    refresh_articles: Callable[[], None] | None = None
    refresh_article_basket: Callable[[], None] | None = None
    refresh_videos: Callable[[], None] | None = None
    refresh_video_list_fn: Callable[[], None] | None = None
    refresh_discovery_bar_fn: Callable[[], None] | None = None
    video_card_refresh: dict[str, Callable[[], None]] = field(default_factory=dict)
    optimistic_running: set[str] = field(default_factory=set)
    workflow_poll: WorkflowPollState = field(default_factory=WorkflowPollState)
    list_refresh_in_progress: bool = False
    process_to_claims_active: set[str] = field(default_factory=set)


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
    if "claims_filters" not in state:
        state["claims_filters"] = dict(DEFAULT_CLAIMS_FILTERS)
    if "article_basket" not in state:
        state["article_basket"] = []
    return state


def _generated_tweets() -> dict[str, dict[str, Any]]:
    return _ui_state().setdefault("generated_tweets", {})


def get_generated_tweet(claim_id: int) -> dict[str, Any] | None:
    return _generated_tweets().get(str(claim_id))


def set_generated_tweet(claim_id: int, draft: dict[str, Any]) -> None:
    _generated_tweets()[str(claim_id)] = draft


def _selected_tweet_claims() -> list[int]:
    return _ui_state().setdefault("selected_tweet_claims", [])


def toggle_selected_tweet_claim(claim_id: int, selected: bool) -> None:
    lst = _selected_tweet_claims()
    cid = int(claim_id)
    if selected:
        if cid not in lst:
            lst.append(cid)
    else:
        if cid in lst:
            lst.remove(cid)


def _article_basket() -> list[int]:
    return _ui_state().setdefault("article_basket", [])


def article_basket_ids() -> list[int]:
    return list(_article_basket())


def add_to_article_basket(claim_id: int) -> bool:
    basket = _article_basket()
    if claim_id in basket:
        return False
    basket.append(int(claim_id))
    return True


def remove_from_article_basket(claim_id: int) -> None:
    basket = _article_basket()
    cid = int(claim_id)
    if cid in basket:
        basket.remove(cid)


def _persist_active_tab(ctx: AppContext) -> None:
    if ctx.tabs is None:
        return
    tab_obj = ctx.tabs.value
    if tab_obj is ctx.claims_tab:
        _ui_state()["active_tab"] = "claims"
    elif tab_obj is ctx.videos_tab:
        _ui_state()["active_tab"] = "videos"
    elif tab_obj is ctx.articles_tab:
        _ui_state()["active_tab"] = "articles"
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


def _status_in_clause(statuses: tuple[str, ...]) -> str:
    return ", ".join(f"'{s}'" for s in statuses)


def _claims_preset_clause(preset: str) -> tuple[str, list[Any]]:
    active = _status_in_clause(ACTIVE_CLAIM_STATUSES)
    rejected = _status_in_clause(REJECTED_CLAIM_STATUSES)
    if preset == "inbox":
        return f"c.status IN ({active})", []
    if preset == "verification":
        return (
            "(c.status = 'needs_verification' OR "
            "(c.validation_warning IS NOT NULL AND TRIM(c.validation_warning) != ''))",
            [],
        )
    if preset == "tweets":
        return "(c.status = 'tweet_candidate' OR c.action = 'tweet')", []
    if preset == "articles":
        return "(c.status = 'article_candidate' OR c.action = 'article')", []
    if preset == "top_score":
        return f"c.status IN ({active}) AND COALESCE(c.importance_score, 0) >= 7", []
    if preset == "warnings":
        return "(c.validation_warning IS NOT NULL AND TRIM(c.validation_warning) != '')", []
    if preset == "used":
        return "c.status IN ('used_tweet', 'used_article')", []
    if preset == "rejected":
        return f"c.status IN ({rejected})", []
    return "", []


def _claims_status_clause(status_filter: str) -> tuple[str, list[Any]]:
    if status_filter == "active":
        return f"c.status IN ({_status_in_clause(ACTIVE_CLAIM_STATUSES)})", []
    if status_filter == "all":
        return "", []
    if status_filter == "rejected":
        return f"c.status IN ({_status_in_clause(REJECTED_CLAIM_STATUSES)})", []
    return "c.status = ?", [status_filter]


def _claims_sort_clause(sort: str) -> str:
    if sort == "newest":
        return "c.created_at DESC, c.claim_id DESC"
    if sort == "score":
        return "COALESCE(c.importance_score, 0) DESC, c.created_at DESC, c.claim_id DESC"
    if sort == "oldest":
        return "c.created_at ASC, c.claim_id ASC"
    return (
        "CASE "
        "WHEN c.validation_warning IS NOT NULL AND TRIM(c.validation_warning) != '' THEN 0 "
        "WHEN c.status = 'needs_verification' THEN 1 "
        "WHEN c.status = 'new' THEN 2 "
        "WHEN c.status IN ('tweet_candidate', 'article_candidate') THEN 3 "
        "ELSE 4 END, "
        "c.created_at DESC, c.claim_id DESC"
    )


def fetch_queue_stats() -> dict[str, int]:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'new' THEN 1 ELSE 0 END) AS new_count,
                SUM(CASE
                    WHEN status = 'needs_verification'
                      OR (validation_warning IS NOT NULL AND TRIM(validation_warning) != '')
                    THEN 1 ELSE 0 END) AS verification_count,
                SUM(CASE WHEN status = 'tweet_candidate' THEN 1 ELSE 0 END) AS tweet_candidates,
                SUM(CASE WHEN status = 'article_candidate' THEN 1 ELSE 0 END) AS article_candidates,
                SUM(CASE
                    WHEN validation_warning IS NOT NULL AND TRIM(validation_warning) != ''
                    THEN 1 ELSE 0 END) AS warnings,
                SUM(CASE
                    WHEN status IN ('used_tweet', 'used_article')
                     AND date(COALESCE(updated_at, created_at)) = date('now')
                    THEN 1 ELSE 0 END) AS used_today,
                SUM(CASE WHEN status IN ('rejected', 'ignored') THEN 1 ELSE 0 END) AS rejected
            FROM transcript_claims
            """
        ).fetchone()
        return {
            "new": int(row["new_count"] or 0),
            "verification": int(row["verification_count"] or 0),
            "tweet_candidates": int(row["tweet_candidates"] or 0),
            "article_candidates": int(row["article_candidates"] or 0),
            "warnings": int(row["warnings"] or 0),
            "used_today": int(row["used_today"] or 0),
            "rejected": int(row["rejected"] or 0),
        }
    finally:
        conn.close()


def fetch_claims(
    *,
    action: str,
    status_filter: str,
    min_score: int,
    confidence: str,
    validation: str,
    channel: str,
    video_id: str,
    search: str,
    date_range: str,
    sort: str,
    preset: str = "",
) -> list[dict[str, Any]]:
    sql = """
        SELECT c.claim_id, c.segment_id, c.video_id,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time, c.end_time, c.start_seconds, c.end_seconds,
            c.topic, c.claim, c.claim_type, c.quote, c.confidence,
            c.importance_score, c.action, c.tweet_draft, c.article_angle,
            c.clip_command, c.status, c.validation_warning, c.created_at,
            c.updated_at, c.source_model, c.people, c.clubs,
            s.matched_terms
        FROM transcript_claims c
        LEFT JOIN videos v ON v.video_id = c.video_id
        LEFT JOIN transcript_segments s ON s.segment_id = c.segment_id
        WHERE COALESCE(c.importance_score, 0) >= ?
    """
    params: list[Any] = [min_score]

    if preset:
        preset_sql, preset_params = _claims_preset_clause(preset)
        if preset_sql:
            sql += f" AND ({preset_sql})"
            params.extend(preset_params)
    else:
        status_sql, status_params = _claims_status_clause(status_filter)
        if status_sql:
            sql += f" AND {status_sql}"
            params.extend(status_params)

    if action == "tweet":
        sql += " AND c.action = 'tweet'"
    elif action == "article":
        sql += " AND c.action = 'article'"
    elif action == "other":
        sql += " AND (c.action IS NULL OR c.action NOT IN ('tweet', 'article'))"

    if confidence != "all":
        sql += " AND LOWER(COALESCE(c.confidence, '')) = ?"
        params.append(confidence.lower())

    if validation == "no_warning":
        sql += " AND (c.validation_warning IS NULL OR TRIM(c.validation_warning) = '')"
    elif validation == "has_warning":
        sql += " AND c.validation_warning IS NOT NULL AND TRIM(c.validation_warning) != ''"

    if channel != "all":
        sql += " AND COALESCE(c.channel_name, v.channel_name) = ?"
        params.append(channel)

    if video_id.strip():
        sql += " AND c.video_id = ?"
        params.append(video_id.strip())

    if search.strip():
        term = f"%{search.strip()}%"
        sql += (
            " AND (c.topic LIKE ? OR c.claim LIKE ? OR c.quote LIKE ? "
            "OR c.people LIKE ? OR c.clubs LIKE ? "
            "OR COALESCE(c.video_title, v.title) LIKE ?)"
        )
        params.extend([term, term, term, term, term, term])

    if date_range == "today":
        sql += " AND date(c.created_at) = date('now')"
    elif date_range == "24h":
        sql += " AND c.created_at >= datetime('now', '-1 day')"
    elif date_range == "7d":
        sql += " AND c.created_at >= datetime('now', '-7 days')"

    sql += f" ORDER BY {_claims_sort_clause(sort)} LIMIT ?"
    params.append(CLAIMS_LIMIT)

    conn = connect_db()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def update_claim_status(claim_id: int, status: str) -> None:
    if status not in EDITORIAL_STATUSES:
        raise ValueError(f"Nieobsługiwany status: {status}")
    conn = connect_db()
    try:
        conn.execute(
            """
            UPDATE transcript_claims
            SET status = ?, updated_at = datetime('now')
            WHERE claim_id = ?
            """,
            (status, claim_id),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DB: articles
# ---------------------------------------------------------------------------


def fetch_article_drafts(*, status_filter: str = "active") -> list[dict[str, Any]]:
    sql = """
        SELECT
            a.article_id, a.title, a.lead, a.body, a.summary, a.angle,
            a.status, a.draft_key, a.source_model, a.created_at, a.updated_at,
            COUNT(adc.claim_id) AS claim_count
        FROM article_drafts a
        LEFT JOIN article_draft_claims adc ON adc.article_id = a.article_id
    """
    params: list[Any] = []
    if status_filter == "active":
        placeholders = ",".join("?" * len(ACTIVE_ARTICLE_STATUSES))
        sql += f" WHERE a.status IN ({placeholders})"
        params.extend(ACTIVE_ARTICLE_STATUSES)
    elif status_filter != "all":
        sql += " WHERE a.status = ?"
        params.append(status_filter)
    sql += """
        GROUP BY a.article_id
        ORDER BY COALESCE(a.updated_at, a.created_at) DESC, a.article_id DESC
        LIMIT 100
    """
    conn = connect_db()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def fetch_duplicate_draft_keys() -> set[str]:
    conn = connect_db()
    try:
        rows = conn.execute(
            """
            SELECT draft_key FROM article_drafts
            WHERE draft_key IS NOT NULL AND TRIM(draft_key) != ''
              AND COALESCE(status, 'draft') != 'archived'
            GROUP BY draft_key
            HAVING COUNT(*) > 1
            """
        ).fetchall()
        return {str(r[0]) for r in rows}
    finally:
        conn.close()


def draft_duplicate_flags(drafts: list[dict[str, Any]]) -> dict[int, bool]:
    flags: dict[int, bool] = {}
    dup_keys = fetch_duplicate_draft_keys()
    title_groups: dict[str, list[tuple[int, tuple[int, ...]]]] = {}
    for draft in drafts:
        aid = int(draft["article_id"])
        dk = str(draft.get("draft_key") or "").strip()
        if dk and dk in dup_keys:
            flags[aid] = True
        title = str(draft.get("title") or "").strip()
        if title:
            cids = tuple(fetch_draft_claim_ids(aid))
            title_groups.setdefault(title, []).append((aid, cids))
    for entries in title_groups.values():
        by_claims: dict[tuple[int, ...], list[int]] = {}
        for aid, cids in entries:
            by_claims.setdefault(cids, []).append(aid)
        for aids in by_claims.values():
            if len(aids) > 1:
                for a in aids:
                    flags[a] = True
    return flags


def draft_cooldown_active(draft_key: str, saved: dict[str, Any]) -> bool:
    last = saved.get("last_create_draft") or {}
    if last.get("draft_key") != draft_key:
        return False
    ts = last.get("timestamp")
    if not ts:
        return False
    try:
        then = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return (now - then).total_seconds() < CREATE_DRAFT_COOLDOWN_SECONDS
    except ValueError:
        return False


def fetch_article_draft(article_id: int) -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT article_id, title, lead, body, summary, angle, status,
                   draft_key, source_model, created_at, updated_at, exported_at
            FROM article_drafts WHERE article_id = ?
            """,
            (article_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def archive_similar_duplicates(article_id: int) -> int:
    draft = fetch_article_draft(article_id)
    if not draft or not draft.get("draft_key"):
        return 0
    conn = connect_db()
    try:
        cur = conn.execute(
            """
            UPDATE article_drafts
            SET status = 'archived', updated_at = datetime('now')
            WHERE draft_key = ?
              AND article_id != ?
              AND COALESCE(status, 'draft') != 'archived'
            """,
            (draft["draft_key"], article_id),
        )
        conn.commit()
        return int(cur.rowcount)
    finally:
        conn.close()


def fetch_draft_claim_ids(article_id: int) -> list[int]:
    conn = connect_db()
    try:
        rows = conn.execute(
            """
            SELECT claim_id FROM article_draft_claims
            WHERE article_id = ?
            ORDER BY position ASC, claim_id ASC
            """,
            (article_id,),
        ).fetchall()
        return [int(r[0]) for r in rows]
    finally:
        conn.close()


def fetch_claims_by_ids(claim_ids: list[int]) -> list[dict[str, Any]]:
    if not claim_ids:
        return []
    placeholders = ",".join("?" * len(claim_ids))
    conn = connect_db()
    try:
        rows = conn.execute(
            f"""
            SELECT c.claim_id, c.topic, c.claim, c.quote, c.article_angle,
                COALESCE(c.channel_name, v.channel_name) AS channel_name,
                COALESCE(c.video_title, v.title) AS video_title,
                COALESCE(c.video_url, v.url) AS video_url,
                c.start_time, c.end_time, c.start_seconds, c.end_seconds,
                c.status, c.confidence, c.validation_warning
            FROM transcript_claims c
            LEFT JOIN videos v ON v.video_id = c.video_id
            WHERE c.claim_id IN ({placeholders})
            ORDER BY c.claim_id ASC
            """,
            claim_ids,
        ).fetchall()
        by_id = {int(r["claim_id"]): dict(r) for r in rows}
        return [by_id[cid] for cid in claim_ids if cid in by_id]
    finally:
        conn.close()


def fill_claim_ids_from_basket(widget: Any) -> None:
    if widget is not None:
        widget.set_value(",".join(str(i) for i in article_basket_ids()))


def build_generation_warnings(claim_ids: list[int]) -> list[str]:
    warnings: list[str] = []
    if len(claim_ids) < 2:
        warnings.append("Artykuł z jednego claimu może być zbyt cienki.")
    if len(claim_ids) > 12:
        warnings.append("Dużo claimów — szkic może być chaotyczny.")
    claims = fetch_claims_by_ids(claim_ids)
    titles = {str(c.get("video_title") or "").strip() for c in claims if c.get("video_title")}
    topics = {str(c.get("topic") or "").strip()[:50] for c in claims if c.get("topic")}
    if len(titles) > 4 or len(topics) > 6:
        warnings.append(
            "Claimy mogą dotyczyć różnych wątków. Szkic może wyjść niespójny."
        )
    if claims_need_editorial_warning(claim_ids):
        warnings.append(ARTICLE_BASKET_WARNING)
    return warnings


def _research_status_clause(status_filter: str) -> tuple[str, list[Any]]:
    if status_filter == "active":
        statuses = ("new", "needs_verification", "tweet_candidate", "article_candidate")
        ph = ",".join("?" * len(statuses))
        return f"c.status IN ({ph})", list(statuses)
    if status_filter == "all_non_rejected":
        return (
            "c.status NOT IN ('rejected', 'archived', 'ignored', 'used_article')",
            [],
        )
    return "c.status = ?", [status_filter]


def search_claims_for_article(
    query: str,
    *,
    date_range: str = "all",
    status_filter: str = "active",
    min_score: int = 0,
    validation: str = "all",
    limit: int = 30,
) -> list[dict[str, Any]]:
    tokens = [t.lower() for t in query.split() if len(t.strip()) >= 2]
    if not tokens:
        return []

    sql = """
        SELECT
            c.claim_id, c.topic, c.claim, c.quote, c.article_angle,
            c.entities, c.people, c.clubs,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time, c.end_time, c.start_seconds,
            c.status, c.confidence, c.importance_score,
            c.validation_warning, c.created_at
        FROM transcript_claims c
        LEFT JOIN videos v ON v.video_id = c.video_id
        WHERE COALESCE(c.importance_score, 0) >= ?
    """
    params: list[Any] = [min_score]
    status_sql, status_params = _research_status_clause(status_filter)
    sql += f" AND {status_sql}"
    params.extend(status_params)

    if validation == "no_warning":
        sql += " AND (c.validation_warning IS NULL OR TRIM(c.validation_warning) = '')"
    elif validation == "has_warning":
        sql += " AND c.validation_warning IS NOT NULL AND TRIM(c.validation_warning) != ''"

    if date_range == "24h":
        sql += " AND c.created_at >= datetime('now', '-1 day')"
    elif date_range == "7d":
        sql += " AND c.created_at >= datetime('now', '-7 days')"
    elif date_range == "30d":
        sql += " AND c.created_at >= datetime('now', '-30 days')"

    sql += " ORDER BY c.importance_score DESC, c.created_at DESC LIMIT 300"

    conn = connect_db()
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    scored: list[dict[str, Any]] = []
    for row in rows:
        blob = " ".join(
            str(row.get(f) or "")
            for f in (
                "topic", "claim", "quote", "article_angle", "entities",
                "people", "clubs", "channel_name", "video_title",
            )
        ).lower()
        match_score = sum(1 for t in tokens if t in blob)
        if match_score == 0:
            continue
        row["match_score"] = match_score
        row["has_warning"] = bool(
            row.get("validation_warning") and str(row["validation_warning"]).strip()
        )
        scored.append(row)

    scored.sort(
        key=lambda r: (
            1 if r.get("has_warning") else 0,
            -int(r.get("match_score") or 0),
            -int(r.get("importance_score") or 0),
            str(r.get("created_at") or ""),
        ),
    )
    return scored[:limit]


def fetch_latest_active_claims_for_article(
    *,
    date_range: str = "all",
    status_filter: str = "active",
    min_score: int = 0,
    validation: str = "all",
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Return newest active claims without a text query."""
    sql = """
        SELECT
            c.claim_id, c.topic, c.claim, c.quote, c.article_angle,
            c.entities, c.people, c.clubs,
            COALESCE(c.channel_name, v.channel_name) AS channel_name,
            COALESCE(c.video_title, v.title) AS video_title,
            COALESCE(c.video_url, v.url) AS video_url,
            c.start_time, c.end_time, c.start_seconds,
            c.status, c.confidence, c.importance_score,
            c.validation_warning, c.created_at
        FROM transcript_claims c
        LEFT JOIN videos v ON v.video_id = c.video_id
        WHERE COALESCE(c.importance_score, 0) >= ?
    """
    params: list[Any] = [min_score]
    status_sql, status_params = _research_status_clause(status_filter)
    sql += f" AND {status_sql}"
    params.extend(status_params)

    if validation == "no_warning":
        sql += " AND (c.validation_warning IS NULL OR TRIM(c.validation_warning) = '')"
    elif validation == "has_warning":
        sql += " AND c.validation_warning IS NOT NULL AND TRIM(c.validation_warning) != ''"

    if date_range == "24h":
        sql += " AND c.created_at >= datetime('now', '-1 day')"
    elif date_range == "7d":
        sql += " AND c.created_at >= datetime('now', '-7 days')"
    elif date_range == "30d":
        sql += " AND c.created_at >= datetime('now', '-30 days')"

    sql += " ORDER BY c.created_at DESC, c.importance_score DESC LIMIT ?"
    params.append(limit)

    conn = connect_db()
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    for row in rows:
        row["has_warning"] = bool(
            row.get("validation_warning") and str(row["validation_warning"]).strip()
        )
    return rows


ARTICLE_CONTEXT_BEFORE_SECONDS = 45
ARTICLE_CONTEXT_AFTER_SECONDS = 150


def load_claim_evidence_map(
    claim_ids: list[int],
    *,
    context_before_seconds: int = ARTICLE_CONTEXT_BEFORE_SECONDS,
    context_after_seconds: int = ARTICLE_CONTEXT_AFTER_SECONDS,
) -> dict[int, dict[str, Any]]:
    if not claim_ids:
        return {}
    conn = connect_db()
    try:
        claims = fetch_claims_for_draft(conn, claim_ids, include_rejected=True)
        evidence_pack = build_article_evidence_pack(
            conn,
            claims,
            context_before_seconds=context_before_seconds,
            context_after_seconds=context_after_seconds,
        )
        return {int(item["claim_id"]): item for item in evidence_pack}
    except Exception:  # noqa: BLE001
        return {}
    finally:
        conn.close()


def open_claim_context_dialog(evidence: dict[str, Any]) -> None:
    cid = int(evidence.get("claim_id") or 0)
    status = str(evidence.get("context_status") or "missing")
    anchor_status = str(evidence.get("anchor_status") or "missing")
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl p-4"):
        ui.label(f"Kontekst claimu #{cid}").classes("text-lg font-bold")
        ui.label(f"context: {status}").classes("text-sm text-gray-600")
        ui.label(f"anchor_status: {anchor_status}").classes("text-sm text-gray-600")
        if evidence.get("anchor_time"):
            ui.label(f"anchor_time: {evidence['anchor_time']}").classes("text-xs text-gray-500")
        matched = evidence.get("matched_anchor_terms") or []
        if matched:
            ui.label(f"matched_anchor_terms: {', '.join(str(t) for t in matched)}").classes(
                "text-xs text-gray-500"
            )
        if evidence.get("context_warning"):
            ui.label(str(evidence["context_warning"])).classes("text-sm text-amber-800")
        if evidence.get("source_label"):
            ui.label(str(evidence["source_label"])).classes("text-xs text-gray-500")
        if evidence.get("context_cleanup_applied"):
            ui.label(
                "cleanup: applied, "
                f"raw length {evidence.get('raw_context_length', 0)} → "
                f"clean length {evidence.get('clean_context_length', 0)}"
            ).classes("text-xs text-gray-500")
        clean_context = str(
            evidence.get("clean_context") or evidence.get("full_context") or ""
        ).strip()
        raw_context = str(evidence.get("raw_context") or "").strip()
        if clean_context:
            with ui.element("pre").classes(
                "w-full max-h-96 overflow-auto text-xs bg-gray-50 border rounded p-3 whitespace-pre-wrap"
            ):
                ui.label(clean_context)
        else:
            ui.label("Brak pełnego kontekstu transkrypcji dla tego claimu.").classes(
                "text-sm text-gray-500 italic"
            )
        if raw_context and raw_context != clean_context:
            with ui.expansion("Raw context (before cleanup)", icon="article").classes("w-full"):
                with ui.element("pre").classes(
                    "w-full max-h-64 overflow-auto text-xs bg-gray-100 border rounded p-2 whitespace-pre-wrap"
                ):
                    ui.label(raw_context)
        ui.button("Close", on_click=dialog.close).props("flat")
    dialog.open()


def validate_claim_ids_for_article(claim_ids: list[int]) -> str | None:
    """Return a warning if any claim IDs are missing or rejected/archived."""
    if not claim_ids:
        return None
    placeholders = ",".join("?" * len(claim_ids))
    conn = connect_db()
    try:
        rows = conn.execute(
            f"""
            SELECT claim_id, status FROM transcript_claims
            WHERE claim_id IN ({placeholders})
            """,
            claim_ids,
        ).fetchall()
        found = {int(r["claim_id"]): str(r["status"] or "") for r in rows}
    finally:
        conn.close()
    missing = [cid for cid in claim_ids if cid not in found]
    invalid = [
        cid
        for cid, status in found.items()
        if status in ("rejected", "archived", "ignored")
    ]
    if missing or invalid:
        return "Część claimów nie istnieje lub jest odrzucona. Sprawdź listę ID."
    return None


def draft_has_warning_claims(article_id: int) -> bool:
    claim_ids = fetch_draft_claim_ids(article_id)
    return claims_need_editorial_warning(claim_ids)


def claims_need_editorial_warning(claim_ids: list[int]) -> bool:
    if not claim_ids:
        return False
    placeholders = ",".join("?" * len(claim_ids))
    conn = connect_db()
    try:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS n FROM transcript_claims
            WHERE claim_id IN ({placeholders})
              AND (
                (validation_warning IS NOT NULL AND TRIM(validation_warning) != '')
                OR LOWER(COALESCE(confidence, '')) = 'low'
                OR status = 'needs_verification'
              )
            """,
            claim_ids,
        ).fetchone()
        return int(row["n"] or 0) > 0
    finally:
        conn.close()


def update_article_draft_fields(
    article_id: int,
    *,
    title: str,
    lead: str,
    body: str,
    summary: str,
    angle: str,
    status: str,
) -> None:
    if status not in ARTICLE_STATUSES:
        raise ValueError(f"Nieobsługiwany status artykułu: {status}")
    conn = connect_db()
    try:
        conn.execute(
            """
            UPDATE article_drafts
            SET title = ?, lead = ?, body = ?, summary = ?, angle = ?,
                status = ?, updated_at = datetime('now')
            WHERE article_id = ?
            """,
            (title, lead, body, summary, angle, status, article_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_article_status(article_id: int, status: str) -> None:
    if status not in ARTICLE_STATUSES:
        raise ValueError(f"Nieobsługiwany status artykułu: {status}")
    conn = connect_db()
    try:
        conn.execute(
            """
            UPDATE article_drafts
            SET status = ?, updated_at = datetime('now')
            WHERE article_id = ?
            """,
            (status, article_id),
        )
        if status == "used":
            rows = conn.execute(
                "SELECT claim_id FROM article_draft_claims WHERE article_id = ?",
                (article_id,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    """
                    UPDATE transcript_claims
                    SET status = 'used_article', updated_at = datetime('now')
                    WHERE claim_id = ?
                      AND COALESCE(status, 'new') != 'rejected'
                    """,
                    (int(row[0]),),
                )
        conn.commit()
    finally:
        conn.close()


def format_article_sources(claims: list[dict[str, Any]]) -> str:
    lines = ["Źródła:"]
    for idx, claim in enumerate(claims, 1):
        url = yt_url(claim) or claim.get("video_url") or ""
        lines.append(
            f"{idx}. {claim.get('channel_name') or '—'}, "
            f"„{claim.get('video_title') or '—'}”, "
            f"{claim.get('start_time') or '—'}–{claim.get('end_time') or '—'}, "
            f"{url}"
        )
    return "\n".join(lines)


def format_full_article(draft: dict[str, Any]) -> str:
    parts = []
    if has_content(draft.get("title")):
        parts.append(str(draft["title"]))
    if has_content(draft.get("lead")):
        parts.append(str(draft["lead"]))
    if has_content(draft.get("body")):
        parts.append(str(draft["body"]))
    return "\n\n".join(parts)


def go_to_articles_with_basket(ctx: AppContext) -> None:
    ids = article_basket_ids()
    if not ids:
        ui.notify("Koszyk jest pusty", type="warning")
        return
    if ctx.tabs is not None and ctx.articles_tab is not None:
        ctx.tabs.set_value(ctx.articles_tab)
    if ctx.article_claim_ids_input is not None:
        ctx.article_claim_ids_input.set_value(",".join(str(i) for i in ids))
    if ctx.refresh_articles:
        ctx.refresh_articles()
    ui.notify(f"Przeniesiono {len(ids)} claimów do Articles", type="info")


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
    show_upcoming_live: bool = False,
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
            "(v.transcript_status IN ('download_deferred', 'waiting_for_post_live_captions', 'post_live_captions_not_visible_to_ytdlp', 'only_live_chat_or_subtitles_not_ready', 'parse_deferred', 'segment_deferred') "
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
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    is_manual_search = bool(search.strip())
    if not show_upcoming_live and not is_manual_search:
        rows = [v for v in rows if not is_upcoming_or_live(v)]
        
    return rows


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


async def copy_to_clipboard(text: str, *, label: str) -> None:
    if not has_content(text):
        ui.notify("Brak treści do skopiowania", type="warning")
        return
    await ui.run_javascript(
        f"navigator.clipboard.writeText({json.dumps(str(text))})",
        timeout=5.0,
    )
    ui.notify(f"Skopiowano: {label}", type="positive")


def _claim_visual_status(claim: dict[str, Any]) -> str:
    status = str(claim.get("status") or "new")
    if status == "new" and has_content(claim.get("validation_warning")):
        return "needs_verification"
    return status


def _badge(text: str, css: str) -> str:
    return f'<span class="jd-badge {css}">{text}</span>'


def format_dt_warsaw(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    text = str(value).strip().replace("Z", "+00:00")
    try:
        if text.replace(".", "", 1).isdigit() and len(text) <= 15:
            dt = datetime.fromtimestamp(float(text), tz=timezone.utc)
        elif len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
        else:
            dt = datetime.fromisoformat(text)
        
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
            
        dt_warsaw = dt.astimezone(ZoneInfo("Europe/Warsaw"))
        return dt_warsaw.strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        return text[:16] if len(text) >= 16 else text


def format_created_at(value: Any) -> str:
    return format_dt_warsaw(value)


def format_discovered_at(value: Any) -> str:
    return format_dt_warsaw(value)


def format_upload_date(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    raw = str(value).strip()
    if len(raw) > 10 or ":" in raw:
        return format_dt_warsaw(raw)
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
            v.live_status, v.scheduled_start, v.subtitle_diagnostic, v.skip_reason,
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
        vid = job.get("video_id") or ""
        is_auto_job = vid in ctx.process_to_claims_active
        if not is_auto_job:
            try:
                ui.notify(message, type=notify_type)
            except Exception:
                logger.info("[Workflow Job Finished] %s", message)

        if vid == GLOBAL_VIDEO_ID:
            discovery_finished = True
        elif vid:
            ctx.optimistic_running.discard(vid)
            videos_to_refresh.add(vid)
            if vid in ctx.process_to_claims_active:
                if job.get("status") == "success":
                    async def _run_next_auto(v_id=vid):
                        await asyncio.sleep(0.5)
                        try:
                            fresh_vid = fetch_video_by_id(v_id)
                            if fresh_vid:
                                await run_next_step_for_video_or_auto(ctx, fresh_vid, is_auto=True)
                            else:
                                ctx.process_to_claims_active.discard(v_id)
                        except Exception as e:
                            logger.exception("Error in _run_next_auto for %s: %s", v_id, e)
                            ctx.process_to_claims_active.discard(v_id)
                    asyncio.create_task(_run_next_auto())
                else:
                    ctx.process_to_claims_active.discard(vid)
                    logger.warning("Automatyczne procesowanie przerwane dla %s (status: %s)", vid, job.get('status'))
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
    *,
    notify: bool = True,
) -> None:
    """Start job, refresh only this card, run subprocess in background (no await)."""
    mark_stale_running_jobs(30)
    ensure_workflow_jobs_table()
    if get_running_job(video_id) or video_id in ctx.optimistic_running:
        if not notify:
            ctx.process_to_claims_active.discard(video_id)
        else:
            ui.notify("Job already running for this video", type="warning")
        refresh_video_card(ctx, video_id, reason="duplicate job blocked")
        return

    blocked = gemini_step_blocked(step)
    if blocked:
        if not notify:
            ctx.process_to_claims_active.discard(video_id)
        else:
            ui.notify(blocked, type="warning")
        return

    cmd = [PYTHON, str(SCRIPTS_DIR / script_args[0]), *script_args[1:]]
    command_str = " ".join(cmd)
    job_id = create_job(video_id, step, command_str)
    _register_running_job(ctx, job_id, label)
    ctx.optimistic_running.add(video_id)
    if notify:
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
    await run_next_step_for_video_or_auto(ctx, video, is_auto=False)


async def run_next_step_for_video_or_auto(ctx: AppContext, video: dict[str, Any], is_auto: bool = False) -> None:
    video_id = video["video_id"]
    try:
        fresh = fetch_video_by_id(video_id) or video
        editorial = _video_editorial_status(fresh)
        if editorial in EDITORIAL_STATUS_MESSAGES:
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify(EDITORIAL_STATUS_MESSAGES[editorial], type="warning")
            return
        if is_workflow_paused(fresh):
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify("Workflow paused — use Resume before Run next step.", type="warning")
            return

        state_info = classify_video_state(fresh)
        if state_info["state"] == "upcoming_stream":
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify(state_info["description"], type="warning")
            return
        if state_info["state"] == "live_now":
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify(state_info["description"], type="warning")
            return

        ts = fresh.get("transcript_status") or "not_started"
        jaga_segments = int(fresh.get("jaga_segment_count") or 0)

        if ts == "segmented" and jaga_segments == 0:
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify("No Jaga-relevant segments found", type="info")
            return

        if state_info["state"] == "claims_ready":
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify("Claims already generated", type="info")
            return

        step, script_args, info = determine_next_step(fresh)
        if not step or not script_args:
            if is_auto:
                ctx.process_to_claims_active.discard(video_id)
            else:
                ui.notify(info or "Brak kolejnego kroku.", type="info")
            return
        label, _ = script_args_for_step(video_id, step)
        await run_video_step(ctx, video_id, step, script_args, label, notify=not is_auto)
    except Exception as e:
        logger.exception("Error in run_next_step_for_video_or_auto for %s: %s", video_id, e)
        if is_auto:
            ctx.process_to_claims_active.discard(video_id)
        else:
            ui.notify(f"Exception during step execution: {e}", type="negative")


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


def fetch_cue_count(video_id: str) -> int:
    conn = connect_db()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM transcript_cues WHERE video_id = ?",
            (video_id,),
        ).fetchone()
        return int(row["n"] or 0)
    finally:
        conn.close()


async def run_script_json(script_name: str, args: list[str]) -> tuple[int, dict[str, Any], str]:
    """Run a scripts/*.py CLI and parse JSON stdout."""
    cmd = [PYTHON, str(SCRIPTS_DIR / script_name), *args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(PROJECT_ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    stdout = (stdout_b or b"").decode("utf-8", errors="replace").strip()
    stderr = (stderr_b or b"").decode("utf-8", errors="replace").strip()
    try:
        payload = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        payload = {"error": stdout or stderr or "script failed"}
    if not isinstance(payload, dict):
        payload = {"result": payload}
    return proc.returncode or 0, payload, stderr


def open_manual_segment_dialog(ctx: AppContext, video: dict[str, Any]) -> None:
    video_id = video["video_id"]
    cue_count = fetch_cue_count(video_id)
    last_segment_id: dict[str, int | None] = {"value": None}

    with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl p-4 gap-2"):
        ui.label(f"Manual segment — {video_id}").classes("text-lg font-bold")
        if cue_count <= 0:
            ui.label(
                "No transcript cues. Run Download subtitles and Parse first."
            ).classes("text-red-700 font-medium")
        else:
            ui.label(f"Cues in database: {cue_count}").classes("jd-meta")

        timestamp_in = ui.input("Timestamp", value="01:00:00").classes("w-full")
        with ui.row().classes("gap-3 w-full flex-wrap"):
            window_before_in = ui.number(
                "Window before (s)", value=120, min=0, max=3600,
            ).classes("w-40")
            window_after_in = ui.number(
                "Window after (s)", value=120, min=0, max=3600,
            ).classes("w-40")
        note_in = ui.input("Note (optional)", placeholder="Masłowski / dyrektor sportowy").classes(
            "w-full"
        )

        status_label = ui.label("").classes("jd-meta w-full")
        preview_panel = ui.column().classes(
            "w-full max-h-80 overflow-auto border rounded p-3 bg-gray-50"
        )

        def _base_args() -> list[str]:
            return [
                f"--video-id={video_id}",
                "--timestamp",
                (timestamp_in.value or "").strip(),
                "--window-before",
                str(int(window_before_in.value or 120)),
                "--window-after",
                str(int(window_after_in.value or 120)),
            ] + (
                ["--note", note_in.value.strip()]
                if (note_in.value or "").strip()
                else []
            )

        async def do_preview() -> None:
            if cue_count <= 0:
                ui.notify(
                    "No transcript cues. Run Download subtitles and Parse first.",
                    type="warning",
                )
                return
            status_label.set_text("Preview…")
            preview_panel.clear()
            code, payload, stderr = await run_script_json(
                "manual_segment.py", [*_base_args(), "--preview"]
            )
            if payload.get("message") and code != 0:
                status_label.set_text(str(payload["message"]))
                ui.notify(str(payload["message"]), type="warning")
                return
            if payload.get("error"):
                status_label.set_text(str(payload["error"]))
                ui.notify(str(payload["error"]), type="negative")
                return
            with preview_panel:
                ui.label(
                    f"{payload.get('start_time', '—')} → {payload.get('end_time', '—')} · "
                    f"cue_count={payload.get('cue_count', 0)} · "
                    f"chars={payload.get('char_count', 0)} · "
                    f"words={payload.get('word_count', 0)}"
                ).classes("text-sm font-medium text-gray-700 mb-2")
                ui.label(payload.get("preview_text") or "(empty)").classes(
                    "text-sm leading-relaxed whitespace-pre-wrap"
                )
            status_label.set_text("Preview ready.")
            if stderr:
                print(f"manual_segment preview stderr: {stderr[:500]}")

        async def do_create(*, extract_gemini: bool) -> None:
            if cue_count <= 0:
                ui.notify(
                    "No transcript cues. Run Download subtitles and Parse first.",
                    type="warning",
                )
                return
            if extract_gemini and not is_gemini_configured():
                ui.notify(GEMINI_MISSING_MESSAGE, type="warning")
                return
            status_label.set_text("Creating segment…")
            code, payload, stderr = await run_script_json(
                "manual_segment.py", [*_base_args(), "--create"]
            )
            if payload.get("error"):
                status_label.set_text(str(payload["error"]))
                ui.notify(str(payload["error"]), type="negative")
                return
            segment_id = payload.get("segment_id")
            if not segment_id:
                msg = payload.get("message") or "Segment was not created."
                status_label.set_text(msg)
                ui.notify(msg, type="warning")
                return
            last_segment_id["value"] = int(segment_id)
            created = bool(payload.get("segment_created"))
            if created:
                ui.notify(f"Manual segment created: {segment_id}", type="positive")
            elif payload.get("segment_refreshed"):
                ui.notify(f"Existing segment refreshed: {segment_id}", type="info")
            else:
                ui.notify(
                    payload.get("message") or f"Using existing segment {segment_id}",
                    type="info",
                )
            refresh_video_card(ctx, video_id, reason="manual segment created")
            status_label.set_text(
                f"segment_id={segment_id} · claims_status={payload.get('claims_status', 'pending')}"
            )
            if extract_gemini:
                await run_video_step(
                    ctx,
                    video_id,
                    "claims",
                    [
                        "extract_claims.py",
                        "--segment-id",
                        str(segment_id),
                        "--provider",
                        "gemini",
                    ],
                    f"Extract Gemini (segment {segment_id})",
                )
                status_label.set_text(
                    f"segment_id={segment_id} · Gemini extraction started (see Last command output)"
                )

        with ui.row().classes("gap-2 mt-3 flex-wrap w-full"):
            ui.button("Preview", icon="visibility", on_click=do_preview).props(
                "outline color=primary"
            )
            ui.button(
                "Create segment",
                icon="add",
                on_click=lambda: do_create(extract_gemini=False),
            ).props("color=primary")
            extract_props = "color=purple"
            if not is_gemini_configured():
                extract_props += " disable"
            ui.button(
                "Create + Extract Gemini",
                icon="auto_awesome",
                on_click=lambda: do_create(extract_gemini=True),
            ).props(extract_props)
            ui.button("Close", on_click=dialog.close).props("flat")

        def _show_claims() -> None:
            if last_segment_id["value"]:
                show_claims_for_video(ctx, video_id)
                dialog.close()

        ui.button(
            "Show claims for this video",
            on_click=_show_claims,
        ).props("flat dense color=teal")

    dialog.open()


def show_claims_for_video(ctx: AppContext, video_id: str) -> None:
    saved = _ui_state().setdefault("claims_filters", dict(DEFAULT_CLAIMS_FILTERS))
    saved["video_id"] = video_id
    saved["preset"] = ""
    if ctx.video_input is not None:
        ctx.video_input.set_value(video_id)
    if ctx.tabs is not None and ctx.claims_tab is not None:
        ctx.tabs.set_value(ctx.claims_tab)
    if ctx.refresh_claims:
        ctx.refresh_claims()
    ui.notify(f"Filtr claims: {video_id}", type="info")


# ---------------------------------------------------------------------------
# Articles tab
# ---------------------------------------------------------------------------


def open_article_editor(ctx: AppContext, article_id: int) -> None:
    draft = fetch_article_draft(article_id)
    if not draft:
        ui.notify(f"Szkic #{article_id} nie istnieje", type="negative")
        return
    claim_ids = fetch_draft_claim_ids(article_id)
    claims = fetch_claims_by_ids(claim_ids)

    with ui.dialog() as dialog, ui.card().classes("w-full max-w-4xl p-4 gap-2"):
        ui.label(f"Article #{article_id}").classes("text-lg font-bold")
        title_in = ui.input("Title", value=draft.get("title") or "").classes("w-full")
        status_in = ui.select(
            ARTICLE_STATUS_LABELS,
            value=draft.get("status") or "draft",
            label="Status",
        ).classes("w-48")
        lead_in = ui.textarea("Lead", value=draft.get("lead") or "").classes("w-full").props(
            "rows=3"
        )
        body_in = ui.textarea("Body", value=draft.get("body") or "").classes("w-full").props(
            "rows=16"
        )
        summary_in = ui.textarea("Summary", value=draft.get("summary") or "").classes(
            "w-full"
        ).props("rows=2")
        angle_in = ui.input("Angle", value=draft.get("angle") or "").classes("w-full")

        ui.label("Powiązane claimy").classes("text-sm font-semibold mt-2")
        for claim in claims:
            warn = " ⚠" if has_content(claim.get("validation_warning")) else ""
            ui.label(
                f"#{claim['claim_id']}{warn}: {(claim.get('claim') or '')[:120]}"
            ).classes("text-xs text-gray-600")

        ui.label("Źródła").classes("text-sm font-semibold mt-2")
        sources_text = format_article_sources(claims)
        ui.label(sources_text).classes("text-xs whitespace-pre-wrap text-gray-600")

        def _save() -> None:
            try:
                update_article_draft_fields(
                    article_id,
                    title=title_in.value or "",
                    lead=lead_in.value or "",
                    body=body_in.value or "",
                    summary=summary_in.value or "",
                    angle=angle_in.value or "",
                    status=status_in.value or "draft",
                )
                ui.notify("Zapisano szkic", type="positive")
                if ctx.refresh_articles:
                    ctx.refresh_articles()
                dialog.close()
            except Exception as exc:  # noqa: BLE001
                ui.notify(str(exc), type="negative")

        def _set_status(st: str) -> None:
            try:
                set_article_status(article_id, st)
                status_in.set_value(st)
                ui.notify(f"Status → {ARTICLE_STATUS_LABELS.get(st, st)}", type="positive")
                if ctx.refresh_articles:
                    ctx.refresh_articles()
                if st == "used" and ctx.refresh_claims:
                    ctx.refresh_claims()
            except Exception as exc:  # noqa: BLE001
                ui.notify(str(exc), type="negative")

        with ui.row().classes("gap-2 mt-3 flex-wrap"):
            ui.button("Save changes", icon="save", on_click=_save).props("color=primary")
            ui.button(
                "Copy full article",
                icon="content_copy",
                on_click=lambda: copy_to_clipboard(format_full_article({
                    "title": title_in.value,
                    "lead": lead_in.value,
                    "body": body_in.value,
                }), label="artykuł"),
            ).props("outline")
            ui.button(
                "Copy sources",
                icon="content_copy",
                on_click=lambda: copy_to_clipboard(sources_text, label="źródła"),
            ).props("outline")
            ui.button("Mark ready", on_click=lambda: _set_status("ready")).props("outline")
            ui.button("Mark used", on_click=lambda: _set_status("used")).props("outline")
            ui.button("Archive", on_click=lambda: _set_status("archived")).props("flat")
            ui.button("Close", on_click=dialog.close).props("flat")
    dialog.open()


def build_articles_tab(ctx: AppContext) -> None:
    saved = _ui_state().setdefault("articles_ui", {})
    gen: dict[str, Any] = {"running": False}
    last_search_results: list[dict[str, Any]] = []
    research_selected: set[int] = set()
    draft_filter = {"value": saved.get("draft_filter", "active")}

    def _parse_ids_from(text: str) -> list[int]:
        raw = (text or "").strip()
        if not raw:
            return []
        return [int(x.strip()) for x in raw.split(",") if x.strip()]

    def _parse_ids() -> list[int]:
        return _parse_ids_from(claim_ids_in.value or "")

    def _persist_create_fields() -> None:
        saved["claim_ids"] = claim_ids_in.value or ""
        saved["working_title"] = title_in.value or ""
        saved["working_angle"] = angle_in.value or ""

    def _render_basket() -> None:
        basket_container.clear()
        ids = article_basket_ids()
        with basket_container:
            if not ids:
                ui.label(
                    "Koszyk artykułu jest pusty. Dodaj claimy z zakładki Claims "
                    "lub wyszukaj je poniżej."
                ).classes("text-sm text-gray-500 italic")
                _render_empty_state_hint()
                return
            ui.label(f"Koszyk artykułu: {len(ids)} claimów").classes("text-sm font-semibold")
            claims = fetch_claims_by_ids(ids)
            claims_by_id = {int(c["claim_id"]): c for c in claims}

            def _clear() -> None:
                _article_basket().clear()
                _render_basket()
                if ctx.refresh_article_basket:
                    ctx.refresh_article_basket()
                ui.notify("Koszyk wyczyszczony", type="info")

            def _remove_one(cid: int) -> None:
                remove_from_article_basket(cid)
                _render_basket()
                if ctx.refresh_article_basket:
                    ctx.refresh_article_basket()

            with ui.row().classes("gap-2 flex-wrap mt-1"):
                ui.button(
                    "Fill Claim IDs from basket",
                    icon="playlist_add",
                    on_click=lambda: fill_claim_ids_from_basket(claim_ids_in),
                ).props("dense outline color=primary")
                ui.button("Clear basket", on_click=_clear).props("dense flat")
            for cid in ids:
                claim = claims_by_id.get(cid)
                preview = (claim.get("claim") or "—")[:120] if claim else "— brak w bazie —"
                with ui.card().classes("w-full p-2"):
                    with ui.row().classes("gap-2 items-start w-full"):
                        with ui.column().classes("flex-1 gap-0"):
                            ui.label(f"#{cid}").classes("font-mono text-sm font-bold")
                            ui.label(preview + ("…" if claim and len(claim.get("claim") or "") > 120 else "")).classes(
                                "text-sm text-gray-700"
                            )

                        def _rm(c: int = cid) -> None:
                            _remove_one(c)

                        ui.button("Remove", on_click=_rm, icon="close").props("dense flat size=sm")
            _render_empty_state_hint()

    def _render_warnings() -> None:
        warning_banner.clear()
        ids = _parse_ids()
        if not ids:
            return
        warnings: list[str] = []
        id_warning = validate_claim_ids_for_article(ids)
        if id_warning:
            warnings.append(id_warning)
        warnings.extend(build_generation_warnings(ids))
        if not warnings:
            return
        with warning_banner:
            for msg in warnings:
                ui.html(f'<div class="jd-gen-warning">{msg}</div>')

    def _set_gen_running(running: bool) -> None:
        gen["running"] = running
        if running:
            preview_btn.disable()
            create_btn.disable()
            gen_status_row.set_visibility(True)
            gen_status_label.set_text("Generuję szkic artykułu…")
            gen_spinner.set_visibility(True)
        else:
            preview_btn.enable()
            if is_gemini_configured():
                create_btn.enable()
            else:
                create_btn.disable()
            gen_status_row.set_visibility(False)
            gen_spinner.set_visibility(False)

    def _save_last_generation(
        *,
        command: str,
        provider: str,
        status: str,
        started_at: str,
        finished_at: str,
        code: int,
        payload: dict[str, Any],
        stderr: str,
    ) -> None:
        saved["last_generation"] = {
            "command": command,
            "provider": provider,
            "status": status,
            "started_at": started_at,
            "finished_at": finished_at,
            "code": code,
            "payload": payload,
            "stderr": stderr[:4000] if stderr else "",
        }
        _render_last_generation()

    def _render_last_generation() -> None:
        last_gen_container.clear()
        info = saved.get("last_generation")
        if not info:
            return
        with last_gen_container:
            ui.label("Last article generation output").classes("text-sm font-semibold")
            status = info.get("status") or "unknown"
            status_color = {
                "success": "text-green-700",
                "duplicate": "text-amber-700",
                "error": "text-red-700",
                "preview": "text-blue-700",
            }.get(status, "text-gray-700")
            ui.label(
                f"Status: {status} · Provider: {info.get('provider', '—')} · "
                f"Start: {format_created_at(info.get('started_at'))} · "
                f"Koniec: {format_created_at(info.get('finished_at'))}"
            ).classes(f"text-xs {status_color}")
            ui.label(info.get("command") or "").classes("text-xs font-mono text-gray-500")
            payload = info.get("payload") or {}
            if payload.get("error"):
                ui.label(str(payload["error"])).classes("text-sm text-red-700")
            elif payload:
                preview = json.dumps(payload, ensure_ascii=False, indent=2)
                if len(preview) > 3000:
                    preview = preview[:3000] + "\n…"
                with ui.element("pre").classes(
                    "w-full max-h-48 overflow-auto text-xs bg-gray-50 border rounded p-2"
                ):
                    ui.label(preview)
            stderr = info.get("stderr") or ""
            if stderr:
                with ui.element("pre").classes(
                    "w-full max-h-32 overflow-auto text-xs text-red-800 bg-red-50 border rounded p-2"
                ):
                    ui.label(stderr[:2000])

    def _render_draft_preview(payload: dict[str, Any], *, duplicate: bool = False) -> None:
        create_result.clear()
        with create_result:
            if duplicate:
                ui.label("Duplikat szkicu").classes("text-sm font-semibold text-amber-800")
            ui.label(payload.get("title") or "(bez tytułu)").classes("text-lg font-bold")
            if has_content(payload.get("lead")):
                ui.label("Lead").classes("text-xs font-semibold text-gray-500 uppercase")
                ui.label(payload["lead"]).classes("text-sm leading-relaxed")
            if has_content(payload.get("body")):
                ui.label("Body").classes("text-xs font-semibold text-gray-500 uppercase mt-2")
                with ui.element("div").classes(
                    "w-full max-h-96 overflow-auto border rounded p-3 bg-gray-50 text-sm"
                ):
                    ui.label(payload["body"]).classes("whitespace-pre-wrap")
            notes = payload.get("verification_notes") or []
            if notes:
                ui.label("Verification notes").classes(
                    "text-xs font-semibold text-amber-800 uppercase mt-2"
                )
                for note in notes:
                    ui.label(f"• {note}").classes("text-xs text-amber-900")
            src_notes = payload.get("source_notes") or []
            if src_notes:
                ui.label("Source notes").classes(
                    "text-xs font-semibold text-gray-500 uppercase mt-2"
                )
                for note in src_notes:
                    ui.label(f"• {note}").classes("text-xs text-gray-600")
            evidence_notes = payload.get("evidence_notes") or []
            if evidence_notes:
                ui.label("Evidence notes").classes(
                    "text-xs font-semibold text-gray-500 uppercase mt-2"
                )
                for note in evidence_notes:
                    ui.label(f"• {note}").classes("text-xs text-gray-600")
            context_used = payload.get("context_used_claim_ids") or []
            if context_used:
                ui.label(
                    f"Context used for claim IDs: {', '.join(str(i) for i in context_used)}"
                ).classes("text-xs text-gray-600 mt-1")
            evidence_summary = payload.get("evidence_summary") or []
            if evidence_summary:
                ui.label("Evidence summary").classes(
                    "text-xs font-semibold text-gray-500 uppercase mt-2"
                )
                for item in evidence_summary[:6]:
                    ui.label(
                        f"• #{item.get('claim_id')}: context={item.get('context_status')} "
                        f"segment={item.get('has_segment_text')} "
                        f"cues={item.get('cue_count', 0)}"
                    ).classes("text-xs text-gray-600")
            if duplicate and payload.get("existing_article_id"):
                eid = int(payload["existing_article_id"])
                ui.button(
                    "Open existing draft",
                    icon="open_in_new",
                    on_click=lambda: open_article_editor(ctx, eid),
                ).props("color=primary outline mt-2")

    async def _run_draft(*, save: bool) -> None:
        if gen["running"]:
            ui.notify("Article generation already running", type="warning")
            return
        ids = _parse_ids()
        if not ids:
            ui.notify("Podaj co najmniej jeden claim_id", type="warning")
            return
        if not save and not is_gemini_configured():
            provider = "mock"
        elif save and not is_gemini_configured():
            ui.notify(GEMINI_MISSING_MESSAGE, type="warning")
            return
        else:
            provider = "gemini"
        draft_key = compute_draft_key(ids, title_in.value or "", angle_in.value or "")
        if save and draft_cooldown_active(draft_key, saved):
            ui.notify(
                "Poczekaj 60 s przed ponownym utworzeniem tego samego szkicu",
                type="warning",
            )
            return
        _persist_create_fields()
        args = [
            "--claim-ids",
            ",".join(str(i) for i in ids),
            "--provider",
            provider,
        ]
        if title_in.value:
            args.extend(["--title", title_in.value])
        if angle_in.value:
            args.extend(["--angle", angle_in.value])
        args.extend(
            [
                "--context-before-seconds",
                str(ARTICLE_CONTEXT_BEFORE_SECONDS),
                "--context-after-seconds",
                str(ARTICLE_CONTEXT_AFTER_SECONDS),
            ]
        )
        args.append("--save" if save else "--dry-run")
        command = f"create_article_draft.py {' '.join(args)}"
        started_at = datetime.now(timezone.utc).isoformat()
        _set_gen_running(True)
        try:
            code, payload, stderr = await run_script_json("create_article_draft.py", args)
        finally:
            _set_gen_running(False)
        finished_at = datetime.now(timezone.utc).isoformat()
        if payload.get("error"):
            _save_last_generation(
                command=command,
                provider=provider,
                status="error",
                started_at=started_at,
                finished_at=finished_at,
                code=code,
                payload=payload,
                stderr=stderr,
            )
            create_result.clear()
            ui.notify(str(payload["error"]), type="negative")
            return
        if payload.get("duplicate"):
            _render_draft_preview(payload, duplicate=True)
            _save_last_generation(
                command=command,
                provider=provider,
                status="duplicate",
                started_at=started_at,
                finished_at=finished_at,
                code=code,
                payload=payload,
                stderr=stderr,
            )
            ui.notify(
                f"Taki szkic już istnieje: #{payload.get('existing_article_id')}",
                type="warning",
            )
            return
        _render_draft_preview(payload)
        if save and payload.get("article_created"):
            saved["last_create_draft"] = {
                "draft_key": draft_key,
                "timestamp": finished_at,
            }
            _save_last_generation(
                command=command,
                provider=provider,
                status="success",
                started_at=started_at,
                finished_at=finished_at,
                code=code,
                payload=payload,
                stderr=stderr,
            )
            ui.notify(f"Szkic zapisany: #{payload.get('article_id')}", type="positive")
            refresh_drafts()
            if ctx.refresh_claims:
                ctx.refresh_claims()
        else:
            _save_last_generation(
                command=command,
                provider=provider,
                status="preview",
                started_at=started_at,
                finished_at=finished_at,
                code=code,
                payload=payload,
                stderr=stderr,
            )
            ui.notify("Podgląd szkicu gotowy", type="info")

    def _render_empty_state_hint() -> None:
        empty_hint.clear()
        if last_search_results or article_basket_ids():
            return
        with empty_hint:
            ui.label(
                "Zacznij od wyszukania claimów albo użyj koszyka z zakładki Claims."
            ).classes("text-sm text-gray-500 italic mt-2")

    def _set_search_running(running: bool) -> None:
        if running:
            search_btn.disable()
            latest_btn.disable()
            research_search_status.set_visibility(True)
            research_search_spinner.set_visibility(True)
            research_search_label.set_text("Szukam claimów…")
        else:
            search_btn.enable()
            latest_btn.enable()
            research_search_status.set_visibility(False)
            research_search_spinner.set_visibility(False)

    def _research_filters() -> dict[str, Any]:
        return {
            "date_range": research_date.value or "all",
            "status_filter": research_status.value or "active",
            "min_score": int(research_min_score.value or 0),
            "validation": research_validation.value or "all",
            "limit": int(research_limit.value or 30),
        }

    def _render_research_results(results: list[dict[str, Any]]) -> None:
        nonlocal last_search_results
        last_search_results = results
        research_selected.clear()
        research_results.clear()
        with research_results:
            ui.label("Wyniki wyszukiwania claimów").classes(
                "text-sm font-bold text-gray-800"
            )
            if not results:
                ui.label(
                    'Brak wyników. Spróbuj krótszej frazy, np. "Masłowski", '
                    "albo zmień Statusy na Wszystkie."
                ).classes("text-sm text-gray-400 italic")
                _render_empty_state_hint()
                return
            ui.label(f"Znaleziono: {len(results)}").classes("text-xs font-semibold text-gray-600")
            evidence_map = load_claim_evidence_map(
                [int(c["claim_id"]) for c in results],
                context_before_seconds=ARTICLE_CONTEXT_BEFORE_SECONDS,
                context_after_seconds=ARTICLE_CONTEXT_AFTER_SECONDS,
            )
            for claim in results:
                cid = int(claim["claim_id"])
                evidence = evidence_map.get(cid) or {}
                context_status = str(evidence.get("context_status") or "missing")
                warn = claim.get("has_warning") or has_content(claim.get("validation_warning"))
                with ui.card().classes("w-full p-2"):
                    with ui.row().classes("gap-2 items-start w-full"):
                        cb = ui.checkbox("", value=False)

                        def _on_sel(e: Any, c: int = cid) -> None:
                            if e.value:
                                research_selected.add(c)
                            else:
                                research_selected.discard(c)

                        cb.on("update:model-value", _on_sel)
                        with ui.column().classes("flex-1 gap-0"):
                            with ui.row().classes("gap-2 items-center flex-wrap"):
                                ui.label(f"#{cid}").classes("font-mono text-sm font-bold")
                                _render_status_chip(
                                    str(claim.get("status") or "new"),
                                    f"jd-{claim.get('status') or 'new'}",
                                )
                                ui.label(
                                    f"importance_score: {claim.get('importance_score', 0)}"
                                ).classes("text-xs text-gray-500")
                                if claim.get("match_score"):
                                    ui.label(f"match: {claim['match_score']}").classes(
                                        "text-xs text-gray-500"
                                    )
                                if warn:
                                    ui.html(_badge("⚠ validation warning", "jd-needs_verification"))
                                anchor_status = str(evidence.get("anchor_status") or "missing")
                                ui.label(
                                    f"context: {context_status} · anchor: {anchor_status}"
                                ).classes("text-xs text-gray-500")
                            claim_text = (claim.get("claim") or "")[:200]
                            ui.label(claim_text).classes("text-sm")
                            quote = (claim.get("quote") or "")[:160]
                            if quote:
                                ui.label(f"„{quote}…”").classes("text-xs text-gray-500 italic")
                            src = " · ".join(
                                x
                                for x in (
                                    claim.get("channel_name"),
                                    (claim.get("video_title") or "")[:60],
                                    claim.get("start_time"),
                                )
                                if x
                            )
                            if src:
                                ui.label(src).classes("jd-source")

                        def _add_one(c: int = cid) -> None:
                            if add_to_article_basket(c):
                                ui.notify(
                                    "Dodano 1 claim do koszyka artykułu.",
                                    type="positive",
                                )
                            else:
                                ui.notify(f"#{c} już w koszyku", type="info")
                            _render_basket()
                            if ctx.refresh_article_basket:
                                ctx.refresh_article_basket()

                        with ui.column().classes("gap-1"):
                            ui.button("Add to basket", on_click=_add_one).props("dense flat")

                            def _show_ctx(ev: dict[str, Any] = evidence) -> None:
                                if ev:
                                    open_claim_context_dialog(ev)
                                else:
                                    ui.notify("Brak danych kontekstu dla tego claimu", type="warning")

                            ui.button("Show context", on_click=_show_ctx).props("dense outline")
            _render_empty_state_hint()

    def _run_claim_search() -> None:
        query = (research_query.value or "").strip()
        if not query:
            ui.notify(
                "Wpisz temat albo frazę do wyszukania claimów. "
                "Możesz też użyć „Show latest active claims”.",
                type="warning",
            )
            return
        _set_search_running(True)
        try:
            filters = _research_filters()
            results = search_claims_for_article(query, **filters)
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")
            return
        finally:
            _set_search_running(False)
        _render_research_results(results)

    def _run_latest_active_claims() -> None:
        _set_search_running(True)
        try:
            filters = _research_filters()
            results = fetch_latest_active_claims_for_article(**filters)
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")
            return
        finally:
            _set_search_running(False)
        _render_research_results(results)

    def _notify_basket_added(added: int) -> None:
        if added == 1:
            ui.notify("Dodano 1 claim do koszyka artykułu.", type="positive")
        else:
            ui.notify(
                f"Dodano {added} claimów do koszyka artykułu.",
                type="positive",
            )

    def _add_selected_to_basket() -> None:
        if not research_selected:
            ui.notify("Zaznacz co najmniej jeden claim", type="warning")
            return
        added = 0
        for cid in sorted(research_selected):
            if add_to_article_basket(cid):
                added += 1
        _render_basket()
        if ctx.refresh_article_basket:
            ctx.refresh_article_basket()
        if added:
            _notify_basket_added(added)

    def _add_top10_to_basket() -> None:
        if not last_search_results:
            ui.notify("Najpierw wyszukaj claimy", type="warning")
            return
        added = 0
        for claim in last_search_results[:10]:
            if add_to_article_basket(int(claim["claim_id"])):
                added += 1
        _render_basket()
        if ctx.refresh_article_basket:
            ctx.refresh_article_basket()
        if added:
            _notify_basket_added(added)

    def _use_selected_as_claim_ids() -> None:
        if research_selected:
            ids = sorted(research_selected)
        elif last_search_results:
            ids = [int(c["claim_id"]) for c in last_search_results[:10]]
        else:
            ui.notify("Brak wybranych claimów", type="warning")
            return
        claim_ids_in.set_value(",".join(str(i) for i in ids))
        _render_warnings()
        _persist_create_fields()

    with ui.card().classes("w-full p-4 mb-4"):
        ui.label("Article basket").classes("text-lg font-bold")
        basket_container = ui.column().classes("w-full gap-2")

    with ui.card().classes("w-full p-4 mb-4"):
        ui.label("Znajdź claimy w bazie do artykułu").classes("text-lg font-bold")
        ui.label(
            "Wpisz temat artykułu, a system wyszuka pasujące claimy w całej bazie: "
            "claim, quote, topic, people, clubs, video_title, article_angle."
        ).classes("text-sm text-gray-600 mb-2")
        research_query = ui.input(
            "Temat artykułu / search query",
            value=saved.get("research_query", ""),
            placeholder="np. Masłowski dyrektor sportowy Jagiellonia",
        ).classes("w-full")
        with ui.row().classes("gap-3 flex-wrap items-end w-full"):
            research_date = ui.select(
                ARTICLE_RESEARCH_DATE_LABELS,
                value=saved.get("research_date", "all"),
                label="Zakres dat",
            ).classes("min-w-36")
            research_status = ui.select(
                ARTICLE_RESEARCH_STATUS_LABELS,
                value=saved.get("research_status", "active"),
                label="Statusy",
            ).classes("min-w-44")
            research_validation = ui.select(
                ARTICLE_RESEARCH_VALIDATION_LABELS,
                value=saved.get("research_validation", "all"),
                label="Validation",
            ).classes("min-w-36")
            research_min_score = ui.number(
                "Min score",
                value=saved.get("research_min_score", 0),
                min=0,
                max=100,
            ).classes("w-24")
            research_limit = ui.number(
                "Limit wyników",
                value=saved.get("research_limit", 30),
                min=1,
                max=100,
            ).classes("w-28")
        research_search_status = ui.row().classes("gap-2 items-center mt-2")
        research_search_status.set_visibility(False)
        with research_search_status:
            research_search_spinner = ui.spinner(size="sm", color="primary")
            research_search_spinner.set_visibility(False)
            research_search_label = ui.label("").classes("text-sm text-primary")
        with ui.row().classes("gap-2 mt-2 flex-wrap"):
            search_btn = ui.button(
                "Search claims", icon="search", on_click=_run_claim_search
            ).props("color=primary")
            latest_btn = ui.button(
                "Show latest active claims",
                icon="history",
                on_click=_run_latest_active_claims,
            ).props("outline")
            ui.button(
                "Add selected to basket",
                icon="add_shopping_cart",
                on_click=_add_selected_to_basket,
            ).props("outline")
            ui.button(
                "Add top 10 to basket",
                icon="playlist_add",
                on_click=_add_top10_to_basket,
            ).props("outline")
            ui.button(
                "Use selected as Claim IDs",
                icon="input",
                on_click=_use_selected_as_claim_ids,
            ).props("outline color=teal")

        def _persist_research() -> None:
            saved["research_query"] = research_query.value or ""
            saved["research_date"] = research_date.value or "all"
            saved["research_status"] = research_status.value or "active"
            saved["research_validation"] = research_validation.value or "all"
            saved["research_min_score"] = int(research_min_score.value or 0)
            saved["research_limit"] = int(research_limit.value or 30)

        research_query.on("update:model-value", lambda _: _persist_research())
        research_results = ui.column().classes("w-full gap-2 mt-2")
        empty_hint = ui.column().classes("w-full")

    with ui.card().classes("w-full p-4 mb-4"):
        ui.label("Create from claims").classes("text-lg font-bold")
        claim_ids_in = ui.input(
            "Claim IDs",
            value=saved.get("claim_ids", ""),
            placeholder="12,15,18",
        ).classes("w-full")
        ctx.article_claim_ids_input = claim_ids_in
        with ui.row().classes("gap-2 flex-wrap"):
            ui.button(
                "Fill from basket",
                icon="playlist_add",
                on_click=lambda: fill_claim_ids_from_basket(claim_ids_in),
            ).props("dense outline")

            def _clear_claim_ids() -> None:
                claim_ids_in.set_value("")
                _render_warnings()
                _persist_create_fields()

            ui.button(
                "Clear Claim IDs",
                icon="clear",
                on_click=_clear_claim_ids,
            ).props("dense flat")
        with ui.row().classes("gap-3 w-full flex-wrap"):
            title_in = ui.input(
                "Roboczy tytuł",
                value=saved.get("working_title", ""),
            ).classes("flex-1 min-w-48")
            angle_in = ui.input(
                "Angle / kierunek tekstu",
                value=saved.get("working_angle", ""),
            ).classes("flex-1 min-w-48")

        warning_banner = ui.column().classes("w-full")
        gen_status_row = ui.row().classes("gap-2 items-center mt-2")
        gen_status_row.set_visibility(False)
        with gen_status_row:
            gen_spinner = ui.spinner(size="md", color="primary")
            gen_spinner.set_visibility(False)
            gen_status_label = ui.label("").classes("text-sm text-primary font-medium")

        with ui.row().classes("gap-2 mt-2 flex-wrap"):
            preview_btn = ui.button(
                "Preview draft",
                icon="visibility",
                on_click=lambda: _run_draft(save=False),
            ).props("outline color=primary")
            create_btn = ui.button(
                "Create draft",
                icon="auto_awesome",
                on_click=lambda: _run_draft(save=True),
            ).props("color=primary")
            if not is_gemini_configured():
                create_btn.disable()

        create_result = ui.column().classes("w-full gap-2 mt-3")

        claim_ids_in.on(
            "update:model-value",
            lambda _: (_render_warnings(), _persist_create_fields()),
        )

    with ui.card().classes("w-full p-4 mb-4"):
        ui.label("Last article generation output").classes("text-lg font-bold")
        last_gen_container = ui.column().classes("w-full gap-2 mt-2")

    with ui.card().classes("w-full p-4 mb-4"):
        drafts_container = ui.column().classes("w-full gap-3")

    def refresh_drafts() -> None:
        drafts_container.clear()
        try:
            drafts = fetch_article_drafts(status_filter=draft_filter["value"])
            dup_flags = draft_duplicate_flags(drafts)
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")
            return
        with drafts_container:
            with ui.row().classes("gap-3 items-center flex-wrap w-full"):
                ui.label("Zapisane szkice").classes("text-lg font-bold")
                status_filter_sel = ui.select(
                    ARTICLE_DRAFT_FILTER_LABELS,
                    value=draft_filter["value"],
                    label="Filtr",
                ).classes("w-40")

                def _on_filter_change(e: Any) -> None:
                    draft_filter["value"] = e.value or "active"
                    saved["draft_filter"] = draft_filter["value"]
                    refresh_drafts()

                status_filter_sel.on("update:model-value", _on_filter_change)
                ui.label(f"({len(drafts)})").classes("text-sm text-gray-500")
            if not drafts:
                ui.label("Brak szkiców w tym filtrze.").classes("text-gray-400 italic")
                return
            for draft in drafts:
                aid = int(draft["article_id"])
                st = str(draft.get("status") or "draft")
                chip_label, chip_css = ARTICLE_DRAFT_STATUS_CHIP.get(
                    st, (ARTICLE_STATUS_LABELS.get(st, st), "jd-draft")
                )
                card_cls = "w-full"
                if draft_has_warning_claims(aid):
                    card_cls += " jd-claim-card-warning"
                with ui.card().classes(card_cls):
                    with ui.row().classes("gap-2 items-center flex-wrap"):
                        ui.label(draft.get("title") or f"Szkic #{aid}").classes(
                            "font-semibold text-base flex-1"
                        )
                        _render_status_chip(chip_label, chip_css)
                        if dup_flags.get(aid):
                            ui.html(_badge("Possible duplicate", "jd-duplicate"))
                    ui.label(
                        f"Claimy: {draft.get('claim_count', 0)} · "
                        f"Utworzono: {format_created_at(draft.get('created_at'))} · "
                        f"Zmieniono: {format_created_at(draft.get('updated_at'))}"
                    ).classes("jd-meta")
                    preview = (draft.get("lead") or draft.get("summary") or "").strip()
                    if preview:
                        ui.label(preview[:240] + ("…" if len(preview) > 240 else "")).classes(
                            "text-sm text-gray-700 mt-1"
                        )
                    if has_content(draft.get("angle")):
                        ui.label(f"Angle: {draft['angle']}").classes("text-xs text-gray-500")
                    if draft_has_warning_claims(aid):
                        ui.label(
                            "⚠ Szkic zawiera claimy z ostrzeżeniami / niską pewnością"
                        ).classes("text-xs text-amber-800 font-medium mt-1")
                    with ui.row().classes("gap-2 mt-2 flex-wrap"):
                        ui.button(
                            "Open",
                            on_click=lambda a=aid: open_article_editor(ctx, a),
                        ).props("dense color=primary")
                        ui.button(
                            "Copy article",
                            icon="content_copy",
                            on_click=lambda d=draft: copy_to_clipboard(
                                format_full_article(d), label="artykuł"
                            ),
                        ).props("dense outline")

                        def _mark_ready(a: int = aid) -> None:
                            set_article_status(a, "ready")
                            refresh_drafts()
                            ui.notify("Oznaczono jako gotowy", type="positive")

                        def _mark_used(a: int = aid) -> None:
                            set_article_status(a, "used")
                            refresh_drafts()
                            if ctx.refresh_claims:
                                ctx.refresh_claims()
                            ui.notify("Oznaczono jako użyty", type="positive")

                        def _archive(a: int = aid) -> None:
                            set_article_status(a, "archived")
                            refresh_drafts()
                            ui.notify("Zarchiwizowano", type="info")

                        def _archive_dupes(a: int = aid) -> None:
                            n = archive_similar_duplicates(a)
                            refresh_drafts()
                            ui.notify(
                                f"Zarchiwizowano {n} podobnych duplikatów",
                                type="info" if n else "warning",
                            )

                        ui.button("Mark ready", on_click=_mark_ready).props("dense outline")
                        ui.button("Mark used", on_click=_mark_used).props("dense outline")
                        ui.button("Archive", on_click=_archive).props("dense flat")
                        if dup_flags.get(aid):
                            ui.button(
                                "Archive similar duplicates",
                                on_click=_archive_dupes,
                            ).props("dense flat color=orange")

    def refresh_articles() -> None:
        _persist_create_fields()
        _render_basket()
        _render_warnings()
        _render_last_generation()
        refresh_drafts()

    ctx.refresh_articles = refresh_articles
    refresh_articles()


# ---------------------------------------------------------------------------
# Claims tab
# ---------------------------------------------------------------------------


def build_claims_tab(ctx: AppContext) -> None:
    saved_filters = _ui_state().setdefault("claims_filters", dict(DEFAULT_CLAIMS_FILTERS))
    channels = ["all"] + fetch_distinct_channels()
    preset_active = {"value": saved_filters.get("preset") or ""}
    suppress_filter_callback = {"value": False}

    stats_row = ui.row().classes("gap-2 mb-3 flex-wrap items-center")
    preset_row = ui.row().classes("gap-2 mb-3 flex-wrap")
    basket_row = ui.row().classes("gap-2 mb-3 flex-wrap items-center w-full")
    tweet_basket_row = ui.row().classes("gap-2 mb-3 flex-wrap items-center w-full")

    def render_basket() -> None:
        basket_row.clear()
        ids = article_basket_ids()
        with basket_row:
            ui.label(f"Article basket: {len(ids)} claim(ów)").classes(
                "text-sm font-semibold text-gray-700"
            )
            if ids:
                ui.label(", ".join(f"#{i}" for i in ids)).classes("text-xs text-gray-500")
            ui.button(
                "Create article from basket",
                icon="newspaper",
                on_click=lambda: go_to_articles_with_basket(ctx),
            ).props("dense color=teal" + (" disable" if not ids else ""))
            if ids:

                def _clear_basket() -> None:
                    _article_basket().clear()
                    render_basket()

                ui.button("Wyczyść koszyk", on_click=_clear_basket).props("dense flat")

    def render_tweet_basket() -> None:
        tweet_basket_row.clear()
        selected_ids = _selected_tweet_claims()
        with tweet_basket_row:
            ui.label(f"Wybrane do tweetów: {len(selected_ids)} claim(ów)").classes(
                "text-sm font-semibold text-gray-700"
            )
            if selected_ids:
                ui.label(", ".join(f"#{i}" for i in selected_ids)).classes("text-xs text-gray-500")
            
            provider_select = ui.select(
                {"mock": "Mock", "gemini": "Gemini"},
                value="mock",
                label="Provider"
            ).classes("w-28 dense")
            
            def _generate_selected() -> None:
                if not selected_ids:
                    ui.notify("Nie wybrano żadnych claimów!", type="warning")
                    return
                provider = provider_select.value or "mock"
                success_count = 0
                for cid in selected_ids:
                    try:
                        from generate_tweet_drafts import generate_tweets_for_claim
                        draft = generate_tweets_for_claim(cid, provider)
                        set_generated_tweet(cid, draft)
                        success_count += 1
                    except Exception as e:
                        ui.notify(f"Błąd dla claim #{cid}: {e}", type="negative")
                if success_count > 0:
                    ui.notify(f"Wygenerowano warianty tweetów dla {success_count} claim(ów)!", type="positive")
                    refresh_claims()

            ui.button(
                "Generate tweet drafts for selected",
                icon="bolt",
                on_click=_generate_selected,
            ).props("dense color=indigo" + (" disable" if not selected_ids else ""))
            
            if selected_ids:
                def _clear_selected() -> None:
                    _selected_tweet_claims().clear()
                    render_tweet_basket()
                    refresh_claims()
                ui.button("Odznacz wszystkie", on_click=_clear_selected).props("dense flat")

    with ui.card().classes("w-full mb-4 p-4"):
        ui.label("Filtry redakcyjne").classes("text-sm font-semibold text-gray-600 mb-2")
        with ui.row().classes("items-end gap-3 flex-wrap"):
            status_select = ui.select(
                CLAIM_STATUS_FILTER_LABELS,
                value=saved_filters.get("status", "active"),
                label="Status",
            ).classes("w-52")
            action_select = ui.select(
                CLAIM_ACTION_LABELS,
                value=saved_filters.get("action", "all"),
                label="Typ akcji",
            ).classes("w-40")
            min_score_select = ui.select(
                list(range(0, 11)),
                value=int(saved_filters.get("min_score", 0)),
                label="Minimalny score",
            ).classes("w-36")
            confidence_select = ui.select(
                CLAIM_CONFIDENCE_LABELS,
                value=saved_filters.get("confidence", "all"),
                label="Confidence",
            ).classes("w-36")
            validation_select = ui.select(
                CLAIM_VALIDATION_LABELS,
                value=saved_filters.get("validation", "all"),
                label="Validation",
            ).classes("w-44")
            channel_select = ui.select(
                {c: c if c != "all" else "Wszystkie kanały" for c in channels},
                value=saved_filters.get("channel", "all"),
                label="Kanał",
            ).classes("w-48")
            date_select = ui.select(
                CLAIM_DATE_LABELS,
                value=saved_filters.get("date_range", "all"),
                label="Data",
            ).classes("w-40")
            sort_select = ui.select(
                CLAIM_SORT_LABELS,
                value=saved_filters.get("sort", "verification_first"),
                label="Sortowanie",
            ).classes("w-52")
            video_input = ui.input("Video ID").props("clearable").classes("w-44")
            video_input.set_value(saved_filters.get("video_id", ""))
            ctx.video_input = video_input
            search_input = ui.input(
                "Szukaj w temacie / claimie / cytacie / osobach / klubach",
            ).props("clearable").classes("w-80")
            search_input.set_value(saved_filters.get("search", ""))
            ui.button("Odśwież", icon="refresh", on_click=lambda: refresh_claims()).props(
                "color=primary"
            )

    claim_container = ui.column().classes("w-full gap-4")

    def _persist_claim_filters() -> None:
        saved_filters["action"] = action_select.value or "all"
        saved_filters["status"] = status_select.value or "active"
        saved_filters["min_score"] = int(min_score_select.value or 0)
        saved_filters["confidence"] = confidence_select.value or "all"
        saved_filters["validation"] = validation_select.value or "all"
        saved_filters["channel"] = channel_select.value or "all"
        saved_filters["video_id"] = video_input.value or ""
        saved_filters["search"] = search_input.value or ""
        saved_filters["date_range"] = date_select.value or "all"
        saved_filters["sort"] = sort_select.value or "verification_first"
        saved_filters["preset"] = preset_active["value"]

    def _clear_preset() -> None:
        preset_active["value"] = ""
        saved_filters["preset"] = ""

    def _on_filter_change(_: Any = None) -> None:
        if suppress_filter_callback["value"]:
            return
        _clear_preset()
        _persist_claim_filters()

    for widget in (
        status_select, action_select, min_score_select, confidence_select,
        validation_select, channel_select, date_select, sort_select,
        video_input, search_input,
    ):
        widget.on("update:model-value", _on_filter_change)

    def _apply_preset(preset_id: str) -> None:
        suppress_filter_callback["value"] = True
        preset_active["value"] = preset_id
        saved_filters["preset"] = preset_id
        if preset_id == "inbox":
            status_select.set_value("active")
            action_select.set_value("all")
            validation_select.set_value("all")
            min_score_select.set_value(0)
            sort_select.set_value("verification_first")
        elif preset_id == "verification":
            status_select.set_value("needs_verification")
            validation_select.set_value("has_warning")
            sort_select.set_value("verification_first")
        elif preset_id == "tweets":
            status_select.set_value("tweet_candidate")
            action_select.set_value("tweet")
        elif preset_id == "articles":
            status_select.set_value("article_candidate")
            action_select.set_value("article")
        elif preset_id == "top_score":
            status_select.set_value("active")
            min_score_select.set_value(7)
            sort_select.set_value("score")
        elif preset_id == "warnings":
            validation_select.set_value("has_warning")
            sort_select.set_value("verification_first")
        elif preset_id == "used":
            status_select.set_value("all")
            action_select.set_value("all")
        elif preset_id == "rejected":
            status_select.set_value("rejected")
        _persist_claim_filters()
        suppress_filter_callback["value"] = False
        refresh_claims()

    def render_presets() -> None:
        preset_row.clear()
        with preset_row:
            for preset_id in CLAIM_PRESETS:
                active = preset_active["value"] == preset_id
                btn = ui.button(
                    CLAIM_PRESET_LABELS[preset_id],
                    on_click=lambda p=preset_id: _apply_preset(p),
                ).props("dense")
                if active:
                    btn.props("color=primary")
                else:
                    btn.props("outline color=grey-7")

    def render_stats() -> None:
        stats_row.clear()
        stats = fetch_queue_stats()
        parts = [
            f"Nowe: <strong>{stats['new']}</strong>",
            f"Do weryfikacji: <strong>{stats['verification']}</strong>",
            f"Tweet candidates: <strong>{stats['tweet_candidates']}</strong>",
            f"Article candidates: <strong>{stats['article_candidates']}</strong>",
            f"Warnings: <strong>{stats['warnings']}</strong>",
            f"Used today: <strong>{stats['used_today']}</strong>",
            f"Rejected: <strong>{stats['rejected']}</strong>",
        ]
        with stats_row:
            ui.html(
                '<span class="jd-queue-stat">' + " · ".join(parts) + "</span>"
            )

    def _render_copy_row(label: str, text: str) -> None:
        with ui.row().classes("w-full justify-end mb-1"):
            ui.button(
                label,
                icon="content_copy",
                on_click=lambda t=text, n=label: copy_to_clipboard(t, label=n),
            ).props("dense flat")

    def render_claim_card(claim: dict[str, Any], index: int) -> None:
        youtube_link = yt_url(claim)
        current_status = str(claim.get("status") or "new")
        visual_status = _claim_visual_status(claim)
        action = claim.get("action") or ""
        score = claim.get("importance_score")
        warning = claim.get("validation_warning") or ""
        topic = claim.get("topic") or f"Claim #{claim['claim_id']}"
        card_cls = "w-full"
        if has_content(warning):
            card_cls += " jd-claim-card-warning"

        badges = [
            _badge(
                STATUS_LABELS.get(current_status, current_status),
                f"jd-{current_status if current_status in STATUS_COLORS else 'archived'}",
            ),
        ]
        if action:
            badges.append(_badge(ACTION_LABELS.get(action, action), f"jd-{action}"))
        if score is not None:
            badges.append(_badge(f"Score {score}", "jd-score"))
        if claim.get("confidence"):
            badges.append(_badge(str(claim["confidence"]), "jd-confidence"))
        if has_content(warning):
            badges.append(
                _badge(f"Wymaga weryfikacji: {warning}", "jd-validation-warning")
            )
        if has_content(claim.get("source_model")):
            badges.append(_badge(str(claim["source_model"]), "jd-type"))

        with ui.card().classes(card_cls):
            with ui.row().classes("w-full justify-between items-start gap-2 flex-wrap"):
                cid = int(claim["claim_id"])
                with ui.row().classes("items-center gap-2 flex-1 min-w-0"):
                    cb_val = cid in _selected_tweet_claims()
                    tweet_cb = ui.checkbox("", value=cb_val)
                    tweet_cb.on("update:model-value", lambda val, c=cid: [toggle_selected_tweet_claim(c, val), render_tweet_basket()])
                    with ui.column().classes("gap-1 flex-1 min-w-0"):
                        ui.html(" ".join(badges))
                        meta_bits = [f"Dodano: {format_created_at(claim.get('created_at'))}"]
                        if has_content(claim.get("updated_at")):
                            meta_bits.append(f"Zmieniono: {format_created_at(claim['updated_at'])}")
                        ui.label(" · ".join(meta_bits)).classes("jd-meta")
                if youtube_link:
                    ui.link("▶ YouTube", youtube_link, new_tab=True).classes(
                        "text-blue-600 text-sm font-semibold whitespace-nowrap"
                    )

            ui.separator().classes("my-2")
            with ui.row().classes("w-full justify-between items-start gap-2"):
                ui.label(claim.get("claim") or "").classes("jd-claim-text flex-1")
                _render_copy_row("Kopiuj claim", claim.get("claim") or "")

            quote = claim.get("quote") or ""
            if has_content(quote):
                ui.label("Cytat").classes("text-xs font-semibold text-gray-500 mt-2 uppercase")
                with ui.row().classes("w-full justify-between items-start gap-2"):
                    ui.label(quote).classes("jd-quote-text flex-1")
                    _render_copy_row("Kopiuj cytat", quote)

            parts = []
            if claim.get("channel_name"):
                parts.append(str(claim["channel_name"]))
            if claim.get("video_title"):
                parts.append(str(claim["video_title"]))
            t0, t1 = claim.get("start_time") or "", claim.get("end_time") or ""
            if t0:
                parts.append(f"{t0}–{t1}" if t1 else t0)
            if parts:
                ui.label(" · ".join(parts)).classes("jd-source mt-1")

            tweet_draft = claim.get("tweet_draft") or ""
            if has_content(tweet_draft):
                with ui.expansion("Tweet draft", icon="send", value=False).classes("w-full mt-2"):
                    _render_copy_row("Kopiuj tweet", tweet_draft)
                    ui.label(tweet_draft).classes("text-sm leading-relaxed text-gray-600")

            def _confirm_tweet_draft(claim_id: int, selected_text: str) -> None:
                try:
                    with connect_db() as c_db:
                        c_db.execute(
                            "UPDATE transcript_claims SET tweet_draft = ?, updated_at = ? WHERE claim_id = ?",
                            (selected_text, datetime.now(timezone.utc).isoformat(), claim_id)
                        )
                        c_db.commit()
                    ui.notify(f"Zapisano wariant w bazie dla claim #{claim_id}!", type="positive")
                    refresh_claims()
                except Exception as e:
                    ui.notify(f"Błąd zapisu: {e}", type="negative")

            # Display generated tweet drafts from user storage
            gen_draft = get_generated_tweet(cid)
            if gen_draft:
                with ui.expansion("Wygenerowane warianty tweetów", icon="history_edu", value=True).classes("w-full mt-2 bg-indigo-50 p-2 rounded"):
                    ui.label(f"Format: {gen_draft.get('format_type')} · Temat: {gen_draft.get('topic_type')}").classes("text-xs font-bold text-indigo-700 uppercase")
                    
                    if gen_draft.get("primary"):
                        with ui.row().classes("w-full justify-between items-center mt-2 border-b pb-1 flex-wrap gap-2"):
                            with ui.column().classes("flex-1 gap-0"):
                                ui.label("Primary (Natural)").classes("text-xs text-gray-500 font-semibold")
                                ui.label(gen_draft.get("primary")).classes("text-sm text-gray-800")
                            with ui.row().classes("gap-1"):
                                ui.button(
                                    "Kopiuj primary",
                                    icon="content_copy",
                                    on_click=lambda t=gen_draft.get("primary"): copy_to_clipboard(t, label="Primary tweet"),
                                ).props("dense flat color=primary")
                                ui.button(
                                    "Zatwierdź w bazie",
                                    icon="done",
                                    on_click=lambda t=gen_draft.get("primary"): _confirm_tweet_draft(cid, t),
                                ).props("dense flat color=green")
                                
                    if gen_draft.get("short"):
                        with ui.row().classes("w-full justify-between items-center mt-2 border-b pb-1 flex-wrap gap-2"):
                            with ui.column().classes("flex-1 gap-0"):
                                ui.label("Short (News-like)").classes("text-xs text-gray-500 font-semibold")
                                ui.label(gen_draft.get("short")).classes("text-sm text-gray-800")
                            with ui.row().classes("gap-1"):
                                ui.button(
                                    "Kopiuj short",
                                    icon="content_copy",
                                    on_click=lambda t=gen_draft.get("short"): copy_to_clipboard(t, label="Short tweet"),
                                ).props("dense flat color=primary")
                                ui.button(
                                    "Zatwierdź w bazie",
                                    icon="done",
                                    on_click=lambda t=gen_draft.get("short"): _confirm_tweet_draft(cid, t),
                                ).props("dense flat color=green")
                                
                    if gen_draft.get("punchy"):
                        with ui.row().classes("w-full justify-between items-center mt-2 border-b pb-1 flex-wrap gap-2"):
                            with ui.column().classes("flex-1 gap-0"):
                                ui.label("Punchy (Catchy)").classes("text-xs text-gray-500 font-semibold")
                                ui.label(gen_draft.get("punchy")).classes("text-sm text-gray-800")
                            with ui.row().classes("gap-1"):
                                ui.button(
                                    "Kopiuj punchy",
                                    icon="content_copy",
                                    on_click=lambda t=gen_draft.get("punchy"): copy_to_clipboard(t, label="Punchy tweet"),
                                ).props("dense flat color=primary")
                                ui.button(
                                    "Zatwierdź w bazie",
                                    icon="done",
                                    on_click=lambda t=gen_draft.get("punchy"): _confirm_tweet_draft(cid, t),
                                ).props("dense flat color=green")
                                
                    if gen_draft.get("risk_flags"):
                        ui.label("Risk flags").classes("text-xs font-semibold text-red-500 mt-2 uppercase")
                        ui.label(", ".join(gen_draft.get("risk_flags"))).classes("text-xs text-red-600 bg-red-50 p-1 rounded")
                        
                    if gen_draft.get("editor_note"):
                        ui.label("Editor note").classes("text-xs font-semibold text-gray-500 mt-2 uppercase")
                        ui.label(gen_draft.get("editor_note")).classes("text-xs text-gray-600 italic")

            article_angle = claim.get("article_angle") or ""
            if has_content(article_angle):
                with ui.expansion("Article angle", icon="article", value=False).classes("w-full mt-1"):
                    _render_copy_row("Kopiuj angle", article_angle)
                    ui.label(article_angle).classes("text-sm leading-relaxed")

            clip = claim.get("clip_command") or ""
            if has_content(clip):
                with ui.expansion("Clip command", icon="movie", value=False).classes("w-full mt-1"):
                    _render_copy_row("Kopiuj clip command", clip)
                    ui.code(clip, language="bash").classes("text-xs w-full")

            with ui.expansion("Technical details", icon="info_outline", value=False).classes(
                "w-full mt-1"
            ):
                for k, v in [
                    ("validation_warning", warning),
                    ("source_model", claim.get("source_model")),
                    ("claim_id", claim.get("claim_id")),
                    ("segment_id", claim.get("segment_id")),
                    ("video_id", claim.get("video_id")),
                    ("matched_terms", claim.get("matched_terms")),
                    ("created_at", claim.get("created_at")),
                    ("updated_at", claim.get("updated_at")),
                ]:
                    if has_content(v):
                        ui.label(f"{k}: {v}").classes("jd-tech-row")

            with ui.row().classes("gap-2 mt-3 flex-wrap items-center"):
                cid = int(claim["claim_id"])
                in_basket = cid in article_basket_ids()

                # Card-level draft generator dropdown & button
                with ui.row().classes("items-center gap-1 border p-1 rounded bg-indigo-50"):
                    card_provider = ui.select(
                        {"mock": "Mock", "gemini": "Gemini"},
                        value="mock",
                    ).props("dense flat").classes("w-20")
                    
                    def _gen_single(c_id=cid, p_sel=card_provider):
                        provider = p_sel.value or "mock"
                        try:
                            from generate_tweet_drafts import generate_tweets_for_claim
                            draft = generate_tweets_for_claim(c_id, provider)
                            set_generated_tweet(c_id, draft)
                            ui.notify(f"Wygenerowano tweet dla #{c_id}!", type="positive")
                            refresh_claims()
                        except Exception as e:
                            ui.notify(f"Błąd: {e}", type="negative")
                            
                    ui.button(
                        "Generate tweet draft",
                        icon="autorenew",
                        on_click=_gen_single,
                    ).props("dense flat color=indigo")

                def _toggle_basket(claim_id: int = cid) -> None:
                    if claim_id in article_basket_ids():
                        remove_from_article_basket(claim_id)
                        ui.notify(f"Claim #{claim_id} usunięty z koszyka", type="info")
                    elif add_to_article_basket(claim_id):
                        ui.notify(f"Claim #{claim_id} dodany do koszyka", type="positive")
                    render_basket()
                    refresh_claims()

                ui.button(
                    "Usuń z koszyka" if in_basket else "Add to article basket",
                    icon="shopping_basket",
                    on_click=_toggle_basket,
                ).props(
                    "dense outline color=teal" if not in_basket else "dense flat color=grey"
                )
                for btn_status, btn_label in EDITORIAL_BTN_SPECS:
                    active = current_status == btn_status
                    suggest = (
                        btn_status == "needs_verification"
                        and visual_status == "needs_verification"
                        and not active
                    )
                    btn = ui.button(
                        btn_label,
                        on_click=lambda s=btn_status, cid=claim["claim_id"]: set_status(cid, s),
                    ).props("dense")
                    if active:
                        btn.props(f"color={STATUS_COLORS.get(btn_status, 'primary')}")
                    elif suggest:
                        btn.props("outline color=warning")
                    else:
                        btn.props("outline color=grey-7")

    def refresh_claims() -> None:
        _persist_claim_filters()
        render_stats()
        render_presets()
        render_basket()
        render_tweet_basket()
        claim_container.clear()
        try:
            claims = fetch_claims(
                action=action_select.value or "all",
                status_filter=status_select.value or "active",
                min_score=int(min_score_select.value or 0),
                confidence=confidence_select.value or "all",
                validation=validation_select.value or "all",
                channel=channel_select.value or "all",
                video_id=video_input.value or "",
                search=search_input.value or "",
                date_range=date_select.value or "all",
                sort=sort_select.value or "verification_first",
                preset=preset_active["value"],
            )
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Błąd: {exc}", type="negative")
            return
        with claim_container:
            preset_hint = (
                f" · preset: {CLAIM_PRESET_LABELS.get(preset_active['value'], '')}"
                if preset_active["value"]
                else ""
            )
            ui.label(
                f"Wyniki: {len(claims)} claim(ów), limit {CLAIMS_LIMIT}{preset_hint}"
            ).classes("text-xs text-gray-400")
            if not claims:
                ui.label("Brak claimów w tej kolejce.").classes("text-gray-400 italic")
            for i, claim in enumerate(claims, 1):
                render_claim_card(claim, i)

    def set_status(claim_id: int, status: str) -> None:
        try:
            update_claim_status(claim_id, status)
            ui.notify(
                STATUS_NOTIFY_LABELS.get(status, f"Status → {status}"),
                type="positive",
            )
            refresh_claims()
        except Exception as exc:  # noqa: BLE001
            ui.notify(str(exc), type="negative")

    ctx.refresh_claims = refresh_claims
    ctx.refresh_article_basket = render_basket
    render_basket()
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
        saved_filters["show_upcoming_live"] = bool(upcoming_cb.value)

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
            "show_upcoming_live": bool(upcoming_cb.value),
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
            upcoming_cb = ui.checkbox("Show upcoming/live", value=bool(saved_filters.get("show_upcoming_live", False)))
            ui.button(
                "Odśwież",
                icon="refresh",
                on_click=lambda: refresh_video_list(ctx, "manual refresh button"),
            ).props("color=primary")

        for widget in (
            ch_sel, sk_sel, ts_sel, vs_sel, wf_sel,
            search_in, pub_after_in, pub_before_in, jaga_cb, claims_cb, upcoming_cb,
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
        state_info = classify_video_state(video)
        state_val = state_info["state"]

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
                        
                        if state_val == "upcoming_stream":
                            _render_status_chip("Upcoming", "jd-ts-deferred")
                        elif state_val == "live_now":
                            _render_status_chip("Live now", "jd-ts-not_started")
                        elif state_val == "post_live_only_live_chat":
                            _render_status_chip("Only live chat available", "jd-ts-deferred")
                        elif state_val == "post_live_subtitles_unavailable":
                            _render_status_chip("Ended live — captions unavailable", "jd-ts-deferred")
                        elif state_val == "post_live_captions_not_visible_to_ytdlp":
                            _render_status_chip("Ended live — captions not visible to yt-dlp", "jd-ts-deferred")
                        elif state_val == "recently_ended_waiting_for_captions":
                            _render_status_chip("Waiting for post-live captions", "jd-ts-deferred")
                        elif state_val == "no_requested_subtitles":
                            _render_status_chip("No captions found", "jd-ts-error")
                        elif state_val == "ready_for_pipeline":
                            _render_status_chip("Ready for subtitles", "jd-ts-not_started")
                        
                        deferred_states = (
                            "upcoming_stream",
                            "live_now",
                            "recently_ended_waiting_for_captions",
                            "only_live_chat_or_subtitles_not_ready",
                            "post_live_only_live_chat",
                            "post_live_subtitles_unavailable",
                            "post_live_captions_not_visible_to_ytdlp"
                        )
                        if paused and not editorial_locked and ts not in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready") and state_val not in deferred_states:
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

            if is_upcoming_or_live(video) and not editorial_locked:
                with ui.row().classes("jd-deferred-banner w-full items-center justify-between flex-wrap bg-amber-50 border border-amber-200 text-amber-900 rounded p-2 mb-2"):
                    with ui.column().classes("gap-0"):
                        ui.label(f"⚠️ {state_info['label']}").classes("font-bold text-amber-950 text-sm")
                        ui.label(state_info["description"]).classes("text-xs")
                    if deferred_info and ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
                        ui.button(
                            deferred_info["label"],
                            on_click=lambda v=vid, d=deferred_info: _resume_workflow(v, d),
                        ).props("dense color=amber")

            if editorial_locked:
                ui.label(EDITORIAL_STATUS_MESSAGES[editorial]).classes("jd-editorial-banner")

            if deferred_info and not editorial_locked and not is_upcoming_or_live(video):
                with ui.row().classes("jd-deferred-banner w-full items-center justify-between flex-wrap"):
                    with ui.column().classes("gap-0"):
                        ui.label("Wstrzymane / Deferred").classes("font-bold")
                        ui.label(deferred_info["description"]).classes("text-sm")
                    ui.button(
                        deferred_info["label"],
                        on_click=lambda v=vid, d=deferred_info: _resume_workflow(v, d),
                    ).props("dense color=amber")

            if is_running and running_job:
                if is_job_stale(running_job):
                    with ui.row().classes("items-center gap-2 mt-2 w-full p-2 border border-red-200 bg-red-50 rounded"):
                        ui.icon("warning", color="red").classes("text-lg")
                        ui.label(
                            f"Stale job #{running_job.get('job_id')} detected (no active subprocess)."
                        ).classes("text-red-950 font-bold text-xs")
                        
                        def _reset_handler(j_id=running_job.get('job_id'), v_id=vid) -> None:
                            async def _run() -> None:
                                finish_job(
                                    j_id,
                                    status="error",
                                    return_code=-2,
                                    stdout="",
                                    stderr="Job reset by user as stale.",
                                )
                                ctx.optimistic_running.discard(v_id)
                                ctx.process_to_claims_active.discard(v_id)
                                ui.notify(f"Reset job #{j_id}", type="info")
                                refresh_video_card(ctx, v_id, reason="job reset")
                            return _run
                            
                        ui.button("Reset job", icon="refresh", on_click=_reset_handler()).props("dense color=negative outline text-xs")
                else:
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
            if video.get("skip_reason"):
                _render_meta_row("ℹ️", "Powód pominięcia", video["skip_reason"])
            if video.get("live_status"):
                _render_meta_row("📡", "Live status (yt-dlp)", video["live_status"])
            
            state_info = classify_video_state(video)
            state_val = state_info["state"]
            state_desc = state_info["description"]
            suggested_action = state_info["suggested_action"]
            
            blocked_states = (
                "upcoming_stream",
                "live_now",
                "no_requested_subtitles",
                "post_live_only_live_chat",
                "post_live_subtitles_unavailable",
                "post_live_captions_not_visible_to_ytdlp",
                "recently_ended_waiting_for_captions"
            )
            
            if state_val == "upcoming_stream":
                _render_meta_row("➡️", "Stan", f"Blocked: stream starts later ({state_desc})")
            elif state_val == "live_now":
                _render_meta_row("➡️", "Stan", f"Blocked: stream is currently live ({state_desc})")
            elif state_val in blocked_states:
                _render_meta_row("➡️", "Stan", f"Blocked: {state_desc}")
            else:
                _render_meta_row("➡️", "Stan", f"Next recommended action: {suggested_action} ({state_desc})")

            primary_btn_label = "Process to claims"
            if state_val == "claims_ready":
                primary_btn_label = "Show claims"
            
            primary_props = "color=primary"
            if state_val in blocked_states or workflow_locked:
                primary_props += " disable"
                
            if state_val == "claims_ready":
                primary_props = "color=positive"

            def _primary_action_handler(v: dict[str, Any] = video) -> Any:
                async def _run() -> None:
                    if state_info["state"] == "claims_ready":
                        show_claims_for_video(ctx, v["video_id"])
                    else:
                        fresh_v = fetch_video_by_id(v["video_id"]) or v
                        ctx.process_to_claims_active.add(v["video_id"])
                        ui.notify(f"Rozpoczęto automatyczne przetwarzanie: {v['video_id']}", type="info")
                        await run_next_step_for_video_or_auto(ctx, fresh_v, is_auto=True)
                return _run

            run_props = "outline dense color=primary"
            if workflow_locked or gemini_claims_blocked or state_val in blocked_states:
                run_props += " disable"

            def _next_step_handler(v: dict[str, Any] = video) -> Any:
                async def _run() -> None:
                    await run_next_step_for_video(ctx, v)
                return _run

            with ui.row().classes("gap-2 mt-3 flex-wrap w-full"):
                ui.button(
                    primary_btn_label,
                    icon="auto_awesome" if primary_btn_label == "Process to claims" else "visibility",
                    on_click=_primary_action_handler(),
                ).props(primary_props)
                ui.button(
                    "Run next step",
                    icon="play_arrow",
                    on_click=_next_step_handler(),
                ).props(run_props)
                
                if ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready") and not editorial_locked:
                    def _make_retry_cb(v_id=vid):
                        async def _retry():
                            await run_video_step(
                                ctx,
                                v_id,
                                "subtitles",
                                ["download_subtitles.py", f"--video-id={v_id}", "--force"],
                                "Retry subtitles"
                            )
                        return _retry
                    ui.button(
                        "Resume / retry subtitles",
                        icon="refresh",
                        on_click=_make_retry_cb(),
                    ).props("outline dense color=amber")
                    
                    def _make_ignore_live_cb(v_id=vid):
                        async def _retry():
                            await run_video_step(
                                ctx,
                                v_id,
                                "subtitles",
                                ["download_subtitles.py", f"--video-id={v_id}", "--force", "--ignore-live-status"],
                                "Force subtitles ignoring live status"
                            )
                        return _retry
                    ui.button(
                        "Force subtitles ignoring live status",
                        icon="priority_high",
                        on_click=_make_ignore_live_cb(),
                    ).props("outline dense color=deep-orange text-xs")

            if paused and not editorial_locked:
                if ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
                    ui.label("Run next step wymaga Resume / retry subtitles.").classes("text-xs text-amber-700 mt-1")
                else:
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
                        "Manual segment",
                        icon="schedule",
                        on_click=lambda v=video: open_manual_segment_dialog(ctx, v),
                    ).props(f"{adv} color=orange")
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
                if info.get("transcript_status") in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
                    async def _run():
                        await run_video_step(
                            ctx,
                            video_id,
                            "subtitles",
                            ["download_subtitles.py", f"--video-id={video_id}", "--force"],
                            "Retry subtitles"
                        )
                    asyncio.create_task(_run())
                else:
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


def _ensure_db_migrations() -> None:
    """Idempotent schema patches so GUI queries work on pre-migration databases."""
    from init_db import (  # noqa: PLC0415
        migrate_article_tables,
        migrate_claims_columns,
        migrate_segments_columns,
        migrate_videos_columns,
        migrate_workflow_jobs_table,
    )

    conn = connect_db()
    try:
        migrate_videos_columns(conn)
        migrate_segments_columns(conn)
        migrate_claims_columns(conn)
        migrate_workflow_jobs_table(conn)
        migrate_article_tables(conn)
    finally:
        conn.close()


@ui.page("/")
def main_page() -> None:
    ui.add_head_html(PAGE_CSS)
    _ensure_db_migrations()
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
        videos_tab = ui.tab("Videos", icon="video_library")
        claims_tab = ui.tab("Claims", icon="article")
        articles_tab = ui.tab("Articles", icon="newspaper")
        prompts_tab = ui.tab("Prompts", icon="description")

    ctx.tabs = tabs
    ctx.claims_tab = claims_tab
    ctx.videos_tab = videos_tab
    ctx.articles_tab = articles_tab

    saved_tab = _ui_state().get("active_tab", DEFAULT_ACTIVE_TAB)
    tab_by_key = {
        "videos": videos_tab,
        "claims": claims_tab,
        "articles": articles_tab,
        "prompts": prompts_tab,
    }
    initial_tab = tab_by_key.get(saved_tab, videos_tab)

    with ui.tab_panels(tabs, value=initial_tab).classes("w-full"):
        with ui.tab_panel(videos_tab):
            build_videos_tab(ctx)
        with ui.tab_panel(claims_tab):
            build_claims_tab(ctx)
        with ui.tab_panel(articles_tab):
            build_articles_tab(ctx)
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
