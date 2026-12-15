#!/usr/bin/env python3
"""
Jaga Intelligence Desk — lekki panel WWW (FastAPI + jeden plik HTML).

Uruchomienie:
    ./.venv/bin/python panel_web.py            # nasłuch na [::]:8088 (IPv6, wymagane przez subdomeny Mikrusa)
    PANEL_PORT=8090 ./.venv/bin/python panel_web.py

Klipy: POST /api/clip → job async (kolejka max 5, 1 cut naraz); poll GET /api/clip/{id};
GET /api/clips (ostatnie 20); GET /api/clip/{id}/download (?inline=1 = podgląd).
Stan w tabeli panel_clip_jobs (CREATE IF NOT EXISTS).

Konfiguracja (.env w katalogu projektu lub obok tego pliku, albo zmienne środowiskowe):
    PANEL_USER=jaga              (opcjonalnie, domyślnie "jaga")
    PANEL_PASS=...               (wymagane — bez hasła panel się nie uruchomi)
    JAGA_DB_PATH=./data/jaga.sqlite   (opcjonalnie; domyślnie <repo>/data/jaga.sqlite)
    PANEL_PORT=8088
    PANEL_HOST=::
    PANEL_CLIP_TIMEOUT=600       (sekundy na wycięcie klipu przez yt-dlp)
"""
from __future__ import annotations

import base64
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = Path(__file__).resolve().parent

MAX_CLIP_SECONDS = 300
MAX_CLIP_QUEUE = 5
CLIP_READY_TTL_SECONDS = 900
CLIP_JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLACEHOLDERS = {"TUTAJ_USTAW_HASLO", "changeme", "password", "haslo"}

SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pipeline as stream_pipeline  # noqa: E402

PYTHON = sys.executable
GLOBAL_VIDEO_ID = stream_pipeline.GLOBAL_VIDEO_ID
DIGEST_JOB_ID = "__digest__"
DISCOVER_STEP = stream_pipeline.DISCOVER_STEP
MAX_WORKFLOW_OUTPUT_CHARS = stream_pipeline.MAX_WORKFLOW_OUTPUT_CHARS
WORKFLOW_TIMEOUT_SECONDS = stream_pipeline.DEFAULT_WORKFLOW_TIMEOUT
MAX_PROCESS_NEW_STREAMS = 8
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
ARCHIVE_AFTER_DAYS = 3
STREAM_DATE_ORDER_SQL = (
    "COALESCE(NULLIF(TRIM(v.upload_date), ''), '00000000') DESC, "
    "COALESCE(v.discovered_at, '') DESC"
)

# One heavy yt-dlp/ffmpeg/pipeline process at a time on Mikrus (clips + workflow).
_heavy_lock = threading.Lock()
# Cross-process flock handles held while a video is queued/running in this process.
_held_video_locks: dict[str, stream_pipeline.VideoProcessLock] = {}

PIPELINE_STATUS_MAP = {
    "discovered": ("not_started",),
    "subtitles_downloaded": ("downloaded",),
    "parsed": ("parsed",),
    "segmented": ("segmented",),
    "no_subtitles": ("no_transcript",),
    "failed": ("download_error", "parse_error", "error"),
}
DEFERRED_TRANSCRIPT = (
    "download_deferred",
    "waiting_for_post_live_captions",
    "post_live_captions_not_visible_to_ytdlp",
    "only_live_chat_or_subtitles_not_ready",
    "parse_deferred",
    "segment_deferred",
)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        else:
            v = v.split(" #", 1)[0].strip()
        values[k] = v
    return values


def load_config() -> dict[str, str]:
    merged: dict[str, str] = {}
    seen: set[Path] = set()
    for candidate in (PROJECT_ROOT / ".env", APP_DIR / ".env", Path.cwd() / ".env"):
        try:
            resolved = candidate.resolve()
            if resolved in seen or not candidate.is_file():
                continue
        except OSError:
            continue
        seen.add(resolved)
        for k, v in _parse_env_file(candidate).items():
            merged.setdefault(k, v)
    for k in (
        "PANEL_USER", "PANEL_PASS", "JAGA_DB_PATH", "PANEL_PORT", "PANEL_HOST",
        "PANEL_CLIP_TIMEOUT", "YTDLP_PATH", "GEMINI_API_KEY",
    ):
        if k in os.environ:
            merged[k] = os.environ[k]
    return merged


CFG = load_config()
# Pass Gemini key from .env into process env for pipeline subprocesses (never log the value).
_gemini_from_env = (CFG.get("GEMINI_API_KEY") or "").strip()
if _gemini_from_env and not (os.environ.get("GEMINI_API_KEY") or "").strip():
    os.environ["GEMINI_API_KEY"] = _gemini_from_env
PANEL_USER = (CFG.get("PANEL_USER") or "jaga").strip() or "jaga"
PANEL_PASS = CFG.get("PANEL_PASS", "").strip()
DB_PATH = Path(CFG.get("JAGA_DB_PATH") or str(PROJECT_ROOT / "data" / "jaga.sqlite"))
try:
    CLIP_TIMEOUT = max(60, int(CFG.get("PANEL_CLIP_TIMEOUT") or 600))
except ValueError:
    CLIP_TIMEOUT = 600


def password_problem() -> str | None:
    if not PANEL_PASS:
        return "PANEL_PASS nie jest ustawione w .env — panel nie wystartuje bez hasła."
    if PANEL_PASS in PLACEHOLDERS:
        return "PANEL_PASS to wciąż placeholder — ustaw prawdziwe hasło w .env."
    if len(PANEL_PASS) < 8:
        return "PANEL_PASS jest za krótkie (minimum 8 znaków)."
    return None


# --------------------------------------------------------------------------- #
# Database (read-only)
# --------------------------------------------------------------------------- #
def db() -> sqlite3.Connection:
    """Read-only connection for pipeline tables (videos / segments)."""
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Brak bazy danych: {DB_PATH}")
    conn = sqlite3.connect(f"file:{quote(str(DB_PATH))}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def db_rw() -> sqlite3.Connection:
    """Read-write connection for panel-only state (panel_clip_jobs)."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


_POLISH_FOLD = str.maketrans(
    {
        "ą": "a",
        "ć": "c",
        "ę": "e",
        "ł": "l",
        "ń": "n",
        "ó": "o",
        "ś": "s",
        "ź": "z",
        "ż": "z",
    }
)


def fold_polish(text: str) -> str:
    """Lowercase + fold Polish diacritics (same as term_disambiguation)."""
    return (text or "").lower().translate(_POLISH_FOLD)


def _clean_term_list(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for x in values:
        t = str(x).strip()
        if not t:
            continue
        key = fold_polish(t)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def parse_matched_terms(raw: Any) -> dict[str, Any]:
    """Parse transcript_segments.matched_terms into strong/weak/reason.

    Supports:
    - dict / JSON object: {"strong": [...], "weak": [...], "reason": "..."}
    - list / JSON array (legacy)
    - comma-separated string (legacy)
    """
    strong: list[str] = []
    weak: list[str] = []
    reason = ""

    def from_legacy_list(values: Any) -> None:
        nonlocal strong
        strong = _clean_term_list(values)

    if raw is None:
        pass
    elif isinstance(raw, dict):
        strong = _clean_term_list(raw.get("strong"))
        weak = _clean_term_list(raw.get("weak"))
        reason = str(raw.get("reason") or "").strip()
    elif isinstance(raw, (list, tuple)):
        from_legacy_list(raw)
    else:
        s = str(raw).strip()
        if s:
            try:
                val = json.loads(s)
            except (ValueError, TypeError):
                val = None
            if isinstance(val, dict):
                strong = _clean_term_list(val.get("strong"))
                weak = _clean_term_list(val.get("weak"))
                reason = str(val.get("reason") or "").strip()
            elif isinstance(val, list):
                from_legacy_list(val)
            elif isinstance(val, str) and val.strip():
                from_legacy_list([val])
            else:
                from_legacy_list([p.strip() for p in s.split(",") if p.strip()])

    matched = list(strong)
    for t in weak:
        if fold_polish(t) not in {fold_polish(x) for x in matched}:
            matched.append(t)
    return {
        "strong_terms": strong,
        "weak_terms": weak,
        "match_reason": reason,
        "matched_terms": matched,
    }


def parse_terms(raw: Any) -> list[str]:
    """Legacy flat list of matched terms (strong then weak)."""
    return list(parse_matched_terms(raw)["matched_terms"])


def load_watch_stems() -> list[str]:
    """Load watch_stems from config/watch_terms.yaml (empty if missing)."""
    path = PROJECT_ROOT / "config" / "watch_terms.yaml"
    if not path.is_file():
        return []
    try:
        import yaml  # local: PyYAML used elsewhere in the project

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    stems = data.get("watch_stems") or []
    out: list[str] = []
    seen: set[str] = set()
    for raw in stems:
        s = fold_polish(str(raw).strip())
        if len(s) < 6 or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


_WATCH_STEMS_CACHE: list[str] | None = None


def get_watch_stems() -> list[str]:
    global _WATCH_STEMS_CACHE
    if _WATCH_STEMS_CACHE is None:
        _WATCH_STEMS_CACHE = load_watch_stems()
    return _WATCH_STEMS_CACHE


def _term_search_needles(term: str, stems: list[str] | None = None) -> list[str]:
    """Folded needles for a term; optional config stems; stem length ≥ 6."""
    needle = fold_polish(term)
    if len(needle) < 2:
        return []
    out = [needle]
    # Inflection shortcuts only for long terms; never shrink below 6 chars.
    if len(needle) >= 7:
        for cut in (1, 2):
            stem = needle[:-cut]
            if len(stem) >= 6:
                out.append(stem)
    for st in stems or []:
        fs = fold_polish(st)
        if len(fs) < 6:
            continue
        # Stem belongs to this term (prefix either way: Jaga↔jagiellon, Masłowski↔masłow).
        if needle.startswith(fs) or fs.startswith(needle):
            out.append(fs)
    dedup: list[str] = []
    seen: set[str] = set()
    for n in out:
        if n != needle and len(n) < 6:
            continue
        if n not in seen:
            seen.add(n)
            dedup.append(n)
    return dedup


def _is_word_start(folded: str, idx: int) -> bool:
    return idx <= 0 or not folded[idx - 1].isalpha()


def _find_at_word_start(folded: str, needle: str, start: int = 0) -> int:
    pos = start
    while True:
        idx = folded.find(needle, pos)
        if idx < 0:
            return -1
        if _is_word_start(folded, idx):
            return idx
        pos = idx + 1


def find_term_spans(
    text: str,
    terms: list[str],
    stems: list[str] | None = None,
) -> list[tuple[int, int]]:
    """All fold-aware, word-start spans for *terms* (and related stems)."""
    if not text or not terms:
        return []
    stem_list = list(stems) if stems is not None else get_watch_stems()
    folded = fold_polish(text)
    ranges: list[tuple[int, int]] = []
    for term in terms:
        for needle in _term_search_needles(term, stem_list):
            pos = 0
            while True:
                idx = _find_at_word_start(folded, needle, pos)
                if idx < 0:
                    break
                end = idx + len(needle)
                while end < len(folded) and folded[end].isalpha():
                    end += 1
                ranges.append((idx, end))
                pos = idx + max(1, len(needle))
    if not ranges:
        return []
    ranges.sort(key=lambda r: (r[0], -r[1]))
    merged: list[tuple[int, int]] = []
    for a, b in ranges:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def find_first_term_span(
    text: str,
    terms: list[str],
    stems: list[str] | None = None,
) -> tuple[int, int] | None:
    """Return (start, end) of first fold-aware term hit in *text*, or None."""
    spans = find_term_spans(text, terms, stems)
    return spans[0] if spans else None


def term_highlights_text(
    text: str,
    terms: list[str],
    stems: list[str] | None = None,
) -> str:
    """Return the substring(s) that would be highlighted, joined; for tests."""
    spans = find_term_spans(text, terms, stems)
    return "|".join(text[a:b] for a, b in spans)


def estimate_hit_seconds(
    text: str,
    start_seconds: float,
    end_seconds: float,
    terms: list[str],
) -> float:
    """Estimate hit time from char offset; fall back to segment midpoint."""
    start = float(start_seconds or 0)
    end = float(end_seconds or start)
    if end < start:
        end = start
    span = find_first_term_span(text or "", terms)
    if span is None or not (text or "").strip():
        return start + (end - start) / 2.0
    # Map folded index back approximately via same offset (1:1 for Polish folds).
    frac = span[0] / max(len(fold_polish(text)), 1)
    return start + frac * (end - start)


def fmt_clock(seconds: float, *, force_hours: bool = False) -> str:
    """Clock without milliseconds; hours only when ≥ 1 h (unless forced)."""
    sec = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if force_hours or h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def fmt_duration_compact(seconds: float) -> str:
    """Compact duration for range labels: ``1:32`` or ``1:02:03``."""
    sec = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def fmt_range_label(start_seconds: float, end_seconds: float) -> str:
    """Human range like ``01:35–03:07 (1:32)``."""
    start = max(0, float(start_seconds or 0))
    end = max(start, float(end_seconds or start))
    dur = end - start
    use_h = end >= 3600 or start >= 3600
    left = fmt_clock(start, force_hours=use_h)
    right = fmt_clock(end, force_hours=use_h)
    return f"{left}–{right} ({fmt_duration_compact(dur)})"


def fmt_date(d: Any) -> str | None:
    if not d:
        return None
    s = str(d)
    if re.fullmatch(r"\d{8}", s):
        return f"{s[6:8]}.{s[4:6]}.{s[0:4]}"
    return s


def parse_yyyymmdd(value: Any) -> date | None:
    s = str(value or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return None
    try:
        return date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def archive_cutoff_yyyymmdd(today: date | None = None) -> str:
    """Oldest YYYYMMDD still considered fresh (≤ ARCHIVE_AFTER_DAYS ago, Warsaw)."""
    base = today or datetime.now(WARSAW_TZ).date()
    return (base - timedelta(days=ARCHIVE_AFTER_DAYS)).strftime("%Y%m%d")


def transmission_date_meta(upload_date: Any) -> dict[str, Any]:
    """Readable date, relative label, and [ARCHIWUM] flag for a stream date."""
    fmt = fmt_date(upload_date)
    parsed = parse_yyyymmdd(upload_date)
    if parsed is None:
        return {
            "upload_date_fmt": fmt,
            "upload_date_relative": None,
            "days_ago": None,
            "is_archive": False,
        }
    today = datetime.now(WARSAW_TZ).date()
    days_ago = (today - parsed).days
    if days_ago < 0:
        relative = "w przyszłości"
    elif days_ago == 0:
        relative = "dziś"
    elif days_ago == 1:
        relative = "wczoraj"
    elif days_ago <= ARCHIVE_AFTER_DAYS:
        relative = f"{days_ago} dni temu"
    else:
        relative = f"{days_ago} dni temu"
    return {
        "upload_date_fmt": fmt,
        "upload_date_relative": relative,
        "days_ago": days_ago,
        "is_archive": days_ago > ARCHIVE_AFTER_DAYS,
    }


def fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- #
# App + auth
# --------------------------------------------------------------------------- #
app = FastAPI(title="Jaga Intelligence Desk", docs_url=None, redoc_url=None, openapi_url=None)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "SAMEORIGIN",
    "Cache-Control": "no-store",
}


def _check_basic(header: str | None) -> bool:
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except Exception:
        return False
    if ":" not in decoded:
        return False
    user, pwd = decoded.split(":", 1)
    ok_user = secrets.compare_digest(user.encode("utf-8"), PANEL_USER.encode("utf-8"))
    ok_pass = secrets.compare_digest(pwd.encode("utf-8"), PANEL_PASS.encode("utf-8"))
    return ok_user and ok_pass


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if request.url.path == "/health":
        response = await call_next(request)
    elif password_problem() is not None:
        response = JSONResponse({"error": "Panel nie jest skonfigurowany (brak hasła)."}, status_code=503)
    elif not _check_basic(request.headers.get("authorization")):
        response = Response(
            "Wymagane logowanie.",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Jaga Intelligence Desk", charset="UTF-8"'},
            media_type="text/plain; charset=utf-8",
        )
    else:
        response = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    return response


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(INDEX_HTML)


# --------------------------------------------------------------------------- #
# API: meta + segments
# --------------------------------------------------------------------------- #
@app.get("/api/meta")
def api_meta() -> JSONResponse:
    try:
        conn = db()
    except (FileNotFoundError, sqlite3.Error) as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    try:
        total_videos = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE source_kind = 'streams'"
        ).fetchone()[0]
        total_segments = conn.execute(
            """
            SELECT COUNT(*) FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            WHERE v.source_kind = 'streams'
            """
        ).fetchone()[0]
        total_jaga = conn.execute(
            """
            SELECT COUNT(*) FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            WHERE s.is_jaga_related = 1 AND v.source_kind = 'streams'
            """
        ).fetchone()[0]
        latest = conn.execute(
            """
            SELECT MAX(upload_date) FROM videos
            WHERE source_kind = 'streams'
              AND upload_date IS NOT NULL AND upload_date <> ''
            """
        ).fetchone()[0]
        rows = conn.execute(
            """
            SELECT COALESCE(v.channel_name, 'Nieznany kanał') AS channel_name,
                   COUNT(*) AS segments,
                   SUM(CASE WHEN s.is_jaga_related = 1 THEN 1 ELSE 0 END) AS jaga_segments,
                   COUNT(DISTINCT s.video_id) AS videos
            FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            WHERE v.source_kind = 'streams'
            GROUP BY COALESCE(v.channel_name, 'Nieznany kanał')
            ORDER BY jaga_segments DESC, segments DESC, channel_name
            """
        ).fetchall()
        stream_channels = conn.execute(
            """
            SELECT COALESCE(channel_name, 'Nieznany kanał') AS channel_name,
                   COUNT(*) AS streams
            FROM videos
            WHERE source_kind = 'streams'
            GROUP BY COALESCE(channel_name, 'Nieznany kanał')
            ORDER BY streams DESC, channel_name
            """
        ).fetchall()
    except sqlite3.Error as exc:
        return JSONResponse({"error": f"Błąd bazy: {exc}"}, status_code=500)
    finally:
        conn.close()
    return JSONResponse(
        {
            "total_videos": total_videos,
            "total_streams": total_videos,
            "total_segments": total_segments,
            "total_jaga_segments": total_jaga,
            "latest_upload_date": latest,
            "latest_upload_date_fmt": fmt_date(latest),
            "channels": [dict(r) for r in rows],
            "stream_channels": [dict(r) for r in stream_channels],
            "max_clip_seconds": MAX_CLIP_SECONDS,
            "watch_stems": get_watch_stems(),
        }
    )


@app.get("/api/segments")
def api_segments(
    q: str = "",
    channel: str = "",
    video_id: str = "",
    jaga_only: bool = True,
    source_kind: str = "streams",
    limit: int = 60,
    offset: int = 0,
    sort: str = "newest",
) -> JSONResponse:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where: list[str] = []
    params: list[Any] = []
    sk = (source_kind or "streams").strip().lower()
    if sk and sk != "all":
        where.append("v.source_kind = ?")
        params.append(sk)
    if jaga_only:
        where.append("s.is_jaga_related = 1")
    if channel.strip():
        where.append("v.channel_name = ?")
        params.append(channel.strip())
    if video_id.strip():
        if not VIDEO_ID_RE.match(video_id.strip()):
            return JSONResponse({"error": "Nieprawidłowy video_id."}, status_code=400)
        where.append("s.video_id = ?")
        params.append(video_id.strip())
    for token in [t for t in q.split() if t][:8]:
        where.append(
            "(s.text LIKE ? ESCAPE '\\' OR v.title LIKE ? ESCAPE '\\' OR v.channel_name LIKE ? ESCAPE '\\')"
        )
        pat = _like(token)
        params.extend([pat, pat, pat])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    if sort == "relevance":
        order_sql = (
            "ORDER BY s.relevance_score DESC, "
            + STREAM_DATE_ORDER_SQL
            + ", s.video_id, s.start_seconds ASC"
        )
    else:
        sort = "newest"
        order_sql = (
            "ORDER BY "
            + STREAM_DATE_ORDER_SQL
            + ", s.video_id, s.start_seconds ASC"
        )

    try:
        conn = db()
    except (FileNotFoundError, sqlite3.Error) as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    try:
        total = conn.execute(
            f"SELECT COUNT(*) FROM transcript_segments s JOIN videos v ON v.video_id = s.video_id {where_sql}",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT s.segment_id, s.video_id, s.start_time, s.end_time,
                   s.start_seconds, s.end_seconds, s.text, s.word_count, s.char_count,
                   s.is_jaga_related, s.relevance_score, s.matched_terms,
                   s.segment_source, s.manual_note,
                   v.channel_name, v.title, v.url, v.upload_date, v.duration, v.source_kind,
                   sc.cleaned_text AS cleaned_text,
                   sc.status AS cleanup_status,
                   sc.summary_status AS summary_status,
                   sc.summary_reason AS summary_reason,
                   sc.reason AS cleanup_reason,
                   sc.attempts AS cleanup_attempts,
                   sc.corrections_json AS corrections_json,
                   sc.key_sentences_json AS key_sentences_json
            FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            LEFT JOIN segment_cleanups sc ON sc.segment_id = s.segment_id
            {where_sql}
            {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
    except sqlite3.Error as exc:
        # Older DBs without segment_cleanups: fall back without cleanup columns.
        if "segment_cleanups" in str(exc) or "cleanup_reason" in str(exc) or "no such column" in str(exc).lower():
            try:
                rows = conn.execute(
                    f"""
                    SELECT s.segment_id, s.video_id, s.start_time, s.end_time,
                           s.start_seconds, s.end_seconds, s.text, s.word_count, s.char_count,
                           s.is_jaga_related, s.relevance_score, s.matched_terms,
                           s.segment_source, s.manual_note,
                           v.channel_name, v.title, v.url, v.upload_date, v.duration, v.source_kind
                    FROM transcript_segments s
                    JOIN videos v ON v.video_id = s.video_id
                    {where_sql}
                    {order_sql}
                    LIMIT ? OFFSET ?
                    """,
                    [*params, limit, offset],
                ).fetchall()
            except sqlite3.Error as exc2:
                return JSONResponse({"error": f"Błąd bazy: {exc2}"}, status_code=500)
            finally:
                pass
        else:
            return JSONResponse({"error": f"Błąd bazy: {exc}"}, status_code=500)
    finally:
        conn.close()

    items = []
    for r in rows:
        start = float(r["start_seconds"] or 0)
        end = float(r["end_seconds"] or 0)
        date_meta = transmission_date_meta(r["upload_date"])
        terms = parse_matched_terms(r["matched_terms"])
        text = r["text"] or ""
        hit_terms = terms["strong_terms"] or terms["weak_terms"]
        # Hit time / clips always from original transcript text.
        hit_seconds = estimate_hit_seconds(text, start, end, hit_terms)
        cleaned_text = None
        cleanup_status = None
        summary_status = None
        summary_reason = None
        cleanup_reason = None
        cleanup_attempts = None
        corrections: list[Any] = []
        key_sentences: list[str] = []
        try:
            cleaned_text = r["cleaned_text"]
            cleanup_status = r["cleanup_status"]
            summary_status = r["summary_status"]
            summary_reason = r["summary_reason"]
            cleanup_reason = r["cleanup_reason"]
            cleanup_attempts = r["cleanup_attempts"]
            raw_corr = r["corrections_json"]
            raw_keys = r["key_sentences_json"]
            if raw_corr:
                try:
                    parsed = json.loads(raw_corr)
                    if isinstance(parsed, list):
                        corrections = parsed
                except (TypeError, ValueError):
                    corrections = []
            if raw_keys:
                try:
                    parsed_k = json.loads(raw_keys)
                    if isinstance(parsed_k, list):
                        key_sentences = [str(x) for x in parsed_k if str(x).strip()]
                except (TypeError, ValueError):
                    key_sentences = []
        except (IndexError, KeyError):
            pass
        if cleanup_status != "ok":
            cleaned_text = None
            key_sentences = []
            # Keep corrections only for ok cleanups in the UI.
            corrections = []
        if summary_status != "ok":
            key_sentences = []
        items.append(
            {
                "segment_id": r["segment_id"],
                "video_id": r["video_id"],
                "channel_name": r["channel_name"] or "Nieznany kanał",
                "title": r["title"] or "(bez tytułu)",
                "upload_date": r["upload_date"],
                "upload_date_fmt": date_meta["upload_date_fmt"],
                "upload_date_relative": date_meta["upload_date_relative"],
                "is_archive": date_meta["is_archive"],
                "days_ago": date_meta["days_ago"],
                "duration": r["duration"],
                "source_kind": r["source_kind"],
                "start_time": r["start_time"] or fmt_time(start),
                "end_time": r["end_time"] or fmt_time(end),
                "time_range_label": fmt_range_label(start, end),
                "start_seconds": start,
                "end_seconds": end,
                "hit_seconds": hit_seconds,
                "text": text,
                "cleaned_text": cleaned_text,
                "cleanup_status": cleanup_status,
                "cleanup_reason": cleanup_reason,
                "cleanup_attempts": cleanup_attempts,
                "summary_status": summary_status,
                "summary_reason": summary_reason,
                "corrections": corrections,
                "key_sentences": key_sentences,
                "word_count": r["word_count"],
                "is_jaga_related": bool(r["is_jaga_related"]),
                "relevance_score": r["relevance_score"] or 0,
                "strong_terms": terms["strong_terms"],
                "weak_terms": terms["weak_terms"],
                "match_reason": terms["match_reason"],
                "matched_terms": terms["matched_terms"],
                "segment_source": r["segment_source"],
                "manual_note": r["manual_note"],
                "youtube_url": f"https://www.youtube.com/watch?v={r['video_id']}&t={int(start)}s",
            }
        )
    return JSONResponse(
        {
            "total": total,
            "limit": limit,
            "offset": offset,
            "sort": sort,
            "source_kind": sk,
            "has_more": offset + len(items) < total,
            "items": items,
        }
    )


# --------------------------------------------------------------------------- #
# API: async clip jobs (yt-dlp + ffmpeg on Mikrus)
# --------------------------------------------------------------------------- #
class ClipRequest(BaseModel):
    video_id: str
    start_seconds: float
    end_seconds: float
    title_hint: str | None = None
    # Vertical 9:16 with burned-in captions
    kind: str | None = None  # "landscape" | "vertical"
    banner_title: str | None = None
    captions: list[dict[str, Any]] | None = None
    channel_label: str | None = None
    date_label: str | None = None
    segment_id: int | None = None


class VerticalPreviewRequest(BaseModel):
    video_id: str
    start_seconds: float
    end_seconds: float
    segment_id: int | None = None


_clip_queue: queue.Queue[str] = queue.Queue()
_clip_worker_started = threading.Event()
_clip_worker_lock = threading.Lock()


def _tool_env() -> dict[str, str]:
    env = dict(os.environ)
    parts = [
        str(PROJECT_ROOT / ".venv" / "bin"),
        str(APP_DIR / ".venv" / "bin"),
        "/root/.deno/bin",
        env.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
    ]
    env["PATH"] = ":".join(p for p in parts if p)
    return env


def _workflow_subprocess_env() -> dict[str, str]:
    """Env for pipeline scripts; inject GEMINI_API_KEY from panel .env if present."""
    env = dict(os.environ)
    key = (CFG.get("GEMINI_API_KEY") or env.get("GEMINI_API_KEY") or "").strip()
    if key:
        env["GEMINI_API_KEY"] = key
    env.setdefault("JAGA_DB_PATH", str(DB_PATH))
    return env


def _find_tool(name: str) -> str | None:
    candidates = []
    if name == "yt-dlp" and CFG.get("YTDLP_PATH"):
        candidates.append(CFG["YTDLP_PATH"])
    candidates += [
        str(PROJECT_ROOT / ".venv" / "bin" / name),
        str(APP_DIR / ".venv" / "bin" / name),
    ]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return shutil.which(name, path=_tool_env()["PATH"])


def _slug(text: str | None, fallback: str) -> str:
    if not text:
        return fallback
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^A-Za-z0-9]+", "-", norm).strip("-").lower()
    return norm[:48] or fallback


def _cleanup(path: str | None) -> None:
    if not path:
        return
    shutil.rmtree(path, ignore_errors=True)


def _sweep_old_tmp(max_age: float | None = None) -> None:
    """Delete orphaned jaga-clip-* temp dirs older than TTL (default 15 min)."""
    if max_age is None:
        max_age = float(CLIP_READY_TTL_SECONDS)
    now = time.time()
    for p in Path(tempfile.gettempdir()).glob("jaga-clip-*"):
        try:
            if p.is_dir() and now - p.stat().st_mtime > max_age:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _sanitize_detail(detail: str) -> str:
    # Drop signed media URLs / query strings from yt-dlp/ffmpeg output.
    lines = []
    for line in detail.splitlines():
        line = re.sub(r"https?://\S+", "[url]", line)
        if line.strip():
            lines.append(line.strip()[:300])
    return "\n".join(lines[-12:])


def _err(msg: str, status: int, detail: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"error": msg}
    if detail:
        body["detail"] = _sanitize_detail(detail)
    return JSONResponse(body, status_code=status)


def ensure_clip_jobs_table() -> None:
    """Panel-only table; does not alter pipeline schema.sql tables."""
    conn = db_rw()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS panel_clip_jobs (
                job_id         TEXT PRIMARY KEY,
                video_id       TEXT NOT NULL,
                start_seconds  REAL NOT NULL,
                end_seconds    REAL NOT NULL,
                title_hint     TEXT,
                status         TEXT NOT NULL,
                error_message  TEXT,
                filename       TEXT,
                file_path      TEXT,
                tmp_dir        TEXT,
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL,
                finished_at    TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_panel_clip_jobs_status "
            "ON panel_clip_jobs(status)"
        )
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(panel_clip_jobs)").fetchall()
        }
        migrations = [
            ("clip_kind", "ALTER TABLE panel_clip_jobs ADD COLUMN clip_kind TEXT DEFAULT 'landscape'"),
            ("banner_title", "ALTER TABLE panel_clip_jobs ADD COLUMN banner_title TEXT"),
            ("captions_json", "ALTER TABLE panel_clip_jobs ADD COLUMN captions_json TEXT"),
            ("channel_label", "ALTER TABLE panel_clip_jobs ADD COLUMN channel_label TEXT"),
            ("date_label", "ALTER TABLE panel_clip_jobs ADD COLUMN date_label TEXT"),
            ("segment_id", "ALTER TABLE panel_clip_jobs ADD COLUMN segment_id INTEGER"),
        ]
        for name, ddl in migrations:
            if name not in cols:
                conn.execute(ddl)
        conn.commit()
    finally:
        conn.close()


def _job_row(job_id: str) -> dict[str, Any] | None:
    conn = db_rw()
    try:
        row = conn.execute(
            "SELECT * FROM panel_clip_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _update_job(job_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields = dict(fields)
    fields["updated_at"] = _utc_now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn = db_rw()
    try:
        conn.execute(
            f"UPDATE panel_clip_jobs SET {cols} WHERE job_id = ?",
            [*fields.values(), job_id],
        )
        conn.commit()
    finally:
        conn.close()


def _count_active_jobs() -> int:
    conn = db_rw()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM panel_clip_jobs WHERE status IN ('queued', 'running')"
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _recover_interrupted_clip_jobs() -> None:
    """Mark leftover ``running`` jobs as error after a panel restart.

    Call ONLY once at startup (before the clip worker thread starts).
    Never call from poll/download/worker loop — that would kill live cuts.
    """
    now = _utc_now()
    conn = db_rw()
    try:
        running = conn.execute(
            "SELECT job_id, tmp_dir FROM panel_clip_jobs WHERE status = 'running'"
        ).fetchall()
        for row in running:
            _cleanup(row["tmp_dir"])
            conn.execute(
                """
                UPDATE panel_clip_jobs
                SET status = 'error',
                    error_message = ?,
                    file_path = NULL,
                    tmp_dir = NULL,
                    updated_at = ?,
                    finished_at = ?
                WHERE job_id = ?
                """,
                ("Przerwano wycinanie (restart panelu).", now, now, row["job_id"]),
            )
        if running:
            conn.commit()
    finally:
        conn.close()


def _expire_stale_clip_jobs() -> None:
    """Expire ``ready`` clips past TTL. Never touches ``running`` or ``queued``."""
    now = _utc_now()
    conn = db_rw()
    try:
        ready = conn.execute(
            """
            SELECT job_id, tmp_dir, finished_at FROM panel_clip_jobs
            WHERE status = 'ready'
            """
        ).fetchall()
        for row in ready:
            finished = row["finished_at"] or ""
            try:
                finished_dt = datetime.fromisoformat(finished.replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - finished_dt).total_seconds()
            except Exception:
                age = CLIP_READY_TTL_SECONDS + 1
            if age > CLIP_READY_TTL_SECONDS:
                _cleanup(row["tmp_dir"])
                conn.execute(
                    """
                    UPDATE panel_clip_jobs
                    SET status = 'expired',
                        file_path = NULL,
                        tmp_dir = NULL,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (now, row["job_id"]),
                )
        conn.commit()
    finally:
        conn.close()
    _sweep_old_tmp()


def _clips_cfg() -> dict[str, Any]:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    from vertical_clip import load_clips_config

    return load_clips_config()


def _validate_clip_request(req: ClipRequest) -> tuple[str, float, float, str] | JSONResponse:
    video_id = (req.video_id or "").strip()
    if not VIDEO_ID_RE.match(video_id):
        return _err("Nieprawidłowy video_id (oczekiwano 11 znaków ID YouTube).", 400)
    start, end = float(req.start_seconds), float(req.end_seconds)
    if not (start == start and end == end) or start in (float("inf"), float("-inf")) or end in (
        float("inf"),
        float("-inf"),
    ):
        return _err("Nieprawidłowe czasy.", 400)
    if start < 0:
        return _err("Czas 'Od' nie może być ujemny.", 400)
    if end <= start:
        return _err("Czas 'Do' musi być późniejszy niż 'Od'.", 400)
    kind = (req.kind or "landscape").strip().lower()
    if kind not in ("landscape", "vertical"):
        return _err("Nieznany kind klipu (landscape|vertical).", 400)
    max_sec = MAX_CLIP_SECONDS
    if kind == "vertical":
        max_sec = int(_clips_cfg().get("max_vertical_seconds") or 90)
    if end - start > max_sec:
        label = f"{max_sec} s" if kind == "vertical" else f"{MAX_CLIP_SECONDS} s (5 min)"
        return _err(f"Klip może mieć maksymalnie {label}.", 400)
    if start > 24 * 3600:
        return _err("Czas 'Od' jest poza zakresem.", 400)
    return video_id, start, end, kind


def _job_public(job: dict[str, Any]) -> dict[str, Any]:
    out = {
        "job_id": job["job_id"],
        "status": job["status"],
        "video_id": job["video_id"],
        "start_seconds": job["start_seconds"],
        "end_seconds": job["end_seconds"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "finished_at": job.get("finished_at"),
        "filename": job.get("filename"),
        "error": job.get("error_message"),
        "error_message": job.get("error_message"),
        "clip_kind": job.get("clip_kind") or "landscape",
        "download_url": None,
        "preview_url": None,
        "file_size": None,
        "expires_in_seconds": None,
    }
    if job["status"] == "ready":
        jid = job["job_id"]
        out["download_url"] = f"/api/clip/{jid}/download"
        out["preview_url"] = f"/api/clip/{jid}/download?inline=1"
        path = job.get("file_path")
        if path:
            try:
                out["file_size"] = Path(path).stat().st_size
            except OSError:
                out["file_size"] = None
        finished = job.get("finished_at") or ""
        try:
            finished_dt = datetime.fromisoformat(finished.replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - finished_dt).total_seconds()
            out["expires_in_seconds"] = max(0, int(CLIP_READY_TTL_SECONDS - age))
        except Exception:
            out["expires_in_seconds"] = CLIP_READY_TTL_SECONDS
    return out


def _cut_clip_to_tmp(
    video_id: str, start: float, end: float, title_hint: str | None
) -> tuple[str, str, str] | tuple[None, None, str]:
    """Returns (tmp_dir, file_path, filename) or (None, None, error_message)."""
    ytdlp = _find_tool("yt-dlp")
    if not ytdlp:
        return None, None, "Nie znaleziono yt-dlp na serwerze."
    if not _find_tool("ffmpeg"):
        return None, None, "Brak ffmpeg na serwerze. Zainstaluj: apt-get install -y ffmpeg"

    _sweep_old_tmp()
    tmpdir = tempfile.mkdtemp(prefix="jaga-clip-")

    def fmt_sec(x: float) -> str:
        return f"{x:.3f}".rstrip("0").rstrip(".")

    cmd = [
        ytdlp,
        "--remote-components",
        "ejs:github",
        "--ignore-no-formats-error",
        "--no-playlist",
        "--no-progress",
        "--download-sections",
        f"*{fmt_sec(start)}-{fmt_sec(end)}",
        # Prefer H.264 (avc1) stream copy — skip --force-keyframes-at-cuts
        # (full CPU re-encode on Mikrus) and heavy AV1 (itag=398).
        "-f",
        "bv*[height<=720][vcodec^=avc1][ext=mp4]+ba[ext=m4a]/bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        os.path.join(tmpdir, "clip.%(ext)s"),
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        try:
            proc = subprocess.run(
                cmd,
                cwd=tmpdir,
                env=_tool_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=CLIP_TIMEOUT,
                text=True,
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            _cleanup(tmpdir)
            return None, None, "Przekroczono czas wycinania klipu. Spróbuj krótszy fragment."

        def _has_output() -> bool:
            return any(
                p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".webm")
                for p in Path(tmpdir).iterdir()
            )

        if (proc.returncode != 0 or not _has_output()) and "403" in (proc.stderr or ""):
            for p in Path(tmpdir).iterdir():
                if p.is_file():
                    p.unlink()
            time.sleep(2)
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=tmpdir,
                    env=_tool_env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=CLIP_TIMEOUT,
                    text=True,
                    errors="replace",
                )
            except subprocess.TimeoutExpired:
                _cleanup(tmpdir)
                return None, None, "Przekroczono czas wycinania klipu. Spróbuj krótszy fragment."

        files = sorted(
            (
                p
                for p in Path(tmpdir).iterdir()
                if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".webm")
            ),
            key=lambda p: (p.suffix.lower() != ".mp4", -p.stat().st_size),
        )
        if proc.returncode != 0 or not files:
            stderr = (proc.stderr or "") + "\n" + (proc.stdout or "")
            low = stderr.lower()
            _cleanup(tmpdir)
            if "ffmpeg" in low and (
                "not installed" in low or "not found" in low or "ffmpeg-location" in low
            ):
                return None, None, "Brak ffmpeg na serwerze. Zainstaluj: apt-get install -y ffmpeg"
            if "sign in to confirm" in low or "not a bot" in low:
                return None, None, "YouTube wymaga potwierdzenia (bot-check) dla tego IP."
            if "not available" in low or "private video" in low or "removed" in low:
                return None, None, "Film jest niedostępny na YouTube."
            return None, None, "yt-dlp nie zdołał wyciąć klipu."

        src = files[0]
        name = f"jaga_{video_id}_{fmt_time(start).replace(':', '-')}_{fmt_time(end).replace(':', '-')}"
        if title_hint:
            name = f"{_slug(title_hint, 'klip')}_{name}"
        filename = f"{name}{src.suffix.lower()}"
        return tmpdir, str(src), filename
    except Exception as exc:  # noqa: BLE001
        _cleanup(tmpdir)
        return None, None, f"Błąd wycinania: {exc}"


def _process_clip_job(job_id: str) -> None:
    job = _job_row(job_id)
    if not job or job["status"] != "queued":
        return
    _update_job(job_id, status="running", error_message=None)
    kind = (job.get("clip_kind") or "landscape").strip().lower()
    with _heavy_lock:
        tmp_dir, file_path, filename_or_err = _cut_clip_to_tmp(
            job["video_id"],
            float(job["start_seconds"]),
            float(job["end_seconds"]),
            job.get("title_hint") or job.get("banner_title"),
        )
        if tmp_dir and file_path and kind == "vertical":
            vert_path, vert_name = _render_vertical_from_cut(
                cut_path=file_path, tmpdir=tmp_dir, job=job
            )
            if not vert_path:
                _cleanup(tmp_dir)
                tmp_dir, file_path, filename_or_err = None, None, vert_name
            else:
                # Drop intermediate cut to save disk; keep vertical output.
                try:
                    if Path(file_path).resolve() != Path(vert_path).resolve():
                        Path(file_path).unlink(missing_ok=True)
                except OSError:
                    pass
                file_path = vert_path
                filename_or_err = vert_name
    finished = _utc_now()
    if not tmp_dir or not file_path:
        _update_job(
            job_id,
            status="error",
            error_message=_sanitize_detail(filename_or_err or "Nieznany błąd."),
            file_path=None,
            tmp_dir=None,
            filename=None,
            finished_at=finished,
        )
        return
    _update_job(
        job_id,
        status="ready",
        error_message=None,
        file_path=file_path,
        tmp_dir=tmp_dir,
        filename=filename_or_err,
        finished_at=finished,
    )


def _clip_worker_loop() -> None:
    while True:
        job_id = _clip_queue.get()
        try:
            _expire_stale_clip_jobs()
            _process_clip_job(job_id)
        except Exception as exc:  # noqa: BLE001
            try:
                _update_job(
                    job_id,
                    status="error",
                    error_message=_sanitize_detail(f"Błąd workera: {exc}"),
                    finished_at=_utc_now(),
                    file_path=None,
                    tmp_dir=None,
                )
            except Exception:
                pass
        finally:
            _clip_queue.task_done()


def _ensure_clip_worker() -> None:
    with _clip_worker_lock:
        if _clip_worker_started.is_set():
            return
        ensure_clip_jobs_table()
        # Recover interrupted cuts from a previous process BEFORE the worker starts.
        _recover_interrupted_clip_jobs()
        _expire_stale_clip_jobs()
        # Re-queue jobs left as queued after a clean restart.
        conn = db_rw()
        try:
            rows = conn.execute(
                "SELECT job_id FROM panel_clip_jobs WHERE status = 'queued' ORDER BY created_at"
            ).fetchall()
        finally:
            conn.close()
        thread = threading.Thread(target=_clip_worker_loop, name="jaga-clip-worker", daemon=True)
        thread.start()
        _clip_worker_started.set()
        for row in rows:
            _clip_queue.put(row["job_id"])


@app.on_event("startup")
def _on_startup() -> None:
    try:
        _ensure_clip_worker()
    except Exception as exc:  # noqa: BLE001
        print(f"[jaga-panel] UWAGA: nie udało się wystartować clip workera: {exc}", file=sys.stderr)


def _load_highlight_terms() -> list[str]:
    terms: list[str] = []
    path = PROJECT_ROOT / "config" / "watch_terms.yaml"
    if path.is_file():
        try:
            import yaml

            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for key in ("strong_terms", "terms", "watch_terms"):
                for t in data.get(key) or []:
                    s = str(t).strip()
                    if s and s not in terms:
                        terms.append(s)
        except Exception:
            pass
    for fallback in ("Jagiellonia", "Jaga", "Białystok"):
        if fallback not in terms:
            terms.append(fallback)
    return terms


def _fetch_cues_for_window(
    video_id: str, start: float, end: float
) -> list[dict[str, Any]]:
    conn = db()
    try:
        rows = conn.execute(
            """
            SELECT start_seconds, end_seconds, text
            FROM transcript_cues
            WHERE video_id = ?
              AND end_seconds >= ? AND start_seconds <= ?
            ORDER BY start_seconds ASC
            """,
            (video_id, start - 0.5, end + 0.5),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _segment_cleanup_bundle(segment_id: int | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "cleaned_text": "",
        "key_sentences": [],
        "channel_name": "",
        "upload_date_fmt": "",
        "title": "",
    }
    if not segment_id:
        return out
    conn = db()
    try:
        row = conn.execute(
            """
            SELECT s.text, s.video_id, v.channel_name, v.title, v.upload_date,
                   sc.cleaned_text, sc.status AS cleanup_status,
                   sc.summary_status, sc.key_sentences_json
            FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            LEFT JOIN segment_cleanups sc ON sc.segment_id = s.segment_id
            WHERE s.segment_id = ?
            """,
            (int(segment_id),),
        ).fetchone()
        if not row:
            return out
        out["channel_name"] = row["channel_name"] or ""
        out["title"] = row["title"] or ""
        meta = transmission_date_meta(row["upload_date"])
        out["upload_date_fmt"] = meta.get("upload_date_fmt") or ""
        if (row["cleanup_status"] or "") == "ok" and row["cleaned_text"]:
            out["cleaned_text"] = row["cleaned_text"]
        if (row["summary_status"] or "") == "ok" and row["key_sentences_json"]:
            try:
                parsed = json.loads(row["key_sentences_json"] or "[]")
                if isinstance(parsed, list):
                    out["key_sentences"] = [str(x).strip() for x in parsed if str(x).strip()]
            except (TypeError, ValueError):
                pass
        return out
    finally:
        conn.close()


def _build_vertical_preview_payload(
    *,
    video_id: str,
    start: float,
    end: float,
    segment_id: int | None,
) -> dict[str, Any]:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    from caption_align import build_caption_lines, default_banner_title
    from vertical_clip import load_clips_config

    cfg = load_clips_config()
    bundle = _segment_cleanup_bundle(segment_id)
    cues = _fetch_cues_for_window(video_id, start, end)
    lines, source = build_caption_lines(
        cues=cues,
        clip_start=start,
        clip_end=end,
        cleaned_text=bundle.get("cleaned_text") or None,
        max_chars=int(cfg.get("caption_max_chars") or 32),
        max_lines=int(cfg.get("caption_max_lines") or 2),
        min_seconds=float(cfg.get("caption_min_seconds") or 1.0),
        max_seconds=float(cfg.get("caption_max_seconds") or 4.0),
        match_threshold=float(cfg.get("caption_match_threshold") or 0.70),
    )
    channel = bundle.get("channel_name") or ""
    if not channel:
        conn = db()
        try:
            row = conn.execute(
                "SELECT channel_name, title, upload_date FROM videos WHERE video_id = ?",
                (video_id,),
            ).fetchone()
            if row:
                channel = row["channel_name"] or ""
                if not bundle.get("upload_date_fmt"):
                    bundle["upload_date_fmt"] = transmission_date_meta(row["upload_date"]).get(
                        "upload_date_fmt"
                    ) or ""
                if not bundle.get("title"):
                    bundle["title"] = row["title"] or ""
        finally:
            conn.close()
    date_label = bundle.get("upload_date_fmt") or ""
    banner = default_banner_title(
        bundle.get("key_sentences") or [],
        fallback=(bundle.get("title") or "Jagiellonia"),
    )
    return {
        "video_id": video_id,
        "start_seconds": start,
        "end_seconds": end,
        "segment_id": segment_id,
        "banner_title": banner,
        "channel_label": channel,
        "date_label": date_label,
        "badge": " · ".join(p for p in (channel, date_label) if p),
        "footer": f"źródło: {channel or 'YouTube'} · YouTube",
        "captions": [c.to_dict() for c in lines],
        "caption_source": source,
        "max_vertical_seconds": int(cfg.get("max_vertical_seconds") or 90),
        "duration": end - start,
    }


def _render_vertical_from_cut(
    *,
    cut_path: str,
    tmpdir: str,
    job: dict[str, Any],
) -> tuple[str, str] | tuple[None, str]:
    """Take landscape cut MP4 → 9:16 with overlays+ASS. Returns (out_path, filename) or error."""
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    from caption_align import render_ass
    from vertical_clip import (
        build_ffmpeg_vertical_cmd,
        dicts_to_captions,
        load_clips_config,
        resolve_font_file,
    )

    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        return None, "Brak ffmpeg na serwerze. Zainstaluj: apt-get install -y ffmpeg"

    cfg = load_clips_config()
    font = resolve_font_file(cfg, bold=True)
    if not Path(font).is_file():
        return None, (
            "Brak czcionki z polskimi znakami. "
            "Zainstaluj: apt-get install -y fonts-dejavu-core "
            f"(szukano: {font})"
        )

    captions_raw = []
    try:
        captions_raw = json.loads(job.get("captions_json") or "[]")
    except (TypeError, ValueError):
        captions_raw = []
    captions = dicts_to_captions(captions_raw)
    channel = job.get("channel_label") or ""
    date_label = job.get("date_label") or ""
    badge = " · ".join(p for p in (channel, date_label) if p) or "JagaUpdates"
    title = (job.get("banner_title") or job.get("title_hint") or "Jagiellonia").strip()
    footer = f"źródło: {channel or 'YouTube'} · YouTube"

    ass_path = os.path.join(tmpdir, "captions.ass")
    ass_body = render_ass(
        captions,
        width=int(cfg["width"]),
        height=int(cfg["height"]),
        font_name=str(cfg.get("font_name") or "DejaVu Sans"),
        font_size=int(cfg.get("caption_font_size") or 48),
        margin_v=int(cfg.get("caption_margin_v") or 220),
        outline=int(cfg.get("caption_outline") or 4),
        primary_color=str(cfg.get("caption_primary_color") or "&H00FFFFFF"),
        outline_color=str(cfg.get("caption_outline_color") or "&H00000000"),
        highlight_color=str(cfg.get("caption_highlight_color") or "&H0000FFFF"),
        highlight_terms=_load_highlight_terms(),
        find_spans=find_term_spans,
    )
    Path(ass_path).write_text(ass_body, encoding="utf-8")

    out_path = os.path.join(tmpdir, "vertical.mp4")
    cmd = build_ffmpeg_vertical_cmd(
        ffmpeg=ffmpeg,
        input_path=cut_path,
        output_path=out_path,
        cfg=cfg,
        badge=badge,
        title=title,
        footer=footer,
        ass_path=ass_path,
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=tmpdir,
            env=_tool_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=CLIP_TIMEOUT,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return None, "Przekroczono czas renderu klipu pionowego."
    if proc.returncode != 0 or not Path(out_path).is_file():
        err = (proc.stderr or "")[-800:]
        return None, f"ffmpeg nie zrenderował klipu 9:16. {err}"

    start = float(job["start_seconds"])
    end = float(job["end_seconds"])
    name = (
        f"jaga_v_{job['video_id']}_"
        f"{fmt_time(start).replace(':', '-')}_{fmt_time(end).replace(':', '-')}"
    )
    if title:
        name = f"{_slug(title, 'klip')}_{name}"
    return out_path, f"{name}.mp4"


@app.post("/api/clip/vertical-preview")
def api_clip_vertical_preview(req: VerticalPreviewRequest):
    """Build editable banner title + caption lines for vertical clip."""
    video_id = (req.video_id or "").strip()
    if not VIDEO_ID_RE.match(video_id):
        return _err("Nieprawidłowy video_id.", 400)
    start, end = float(req.start_seconds), float(req.end_seconds)
    if end <= start:
        return _err("Czas 'Do' musi być późniejszy niż 'Od'.", 400)
    cfg = _clips_cfg()
    max_sec = int(cfg.get("max_vertical_seconds") or 90)
    if end - start > max_sec:
        return _err(f"Klip pionowy może mieć maksymalnie {max_sec} s.", 400)
    try:
        payload = _build_vertical_preview_payload(
            video_id=video_id,
            start=start,
            end=end,
            segment_id=req.segment_id,
        )
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie udało się przygotować napisów: {exc}", 500)
    return JSONResponse(payload)


@app.post("/api/clip")
def api_clip_create(req: ClipRequest):
    """Enqueue an async clip job; client polls GET /api/clip/{job_id}."""
    validated = _validate_clip_request(req)
    if isinstance(validated, JSONResponse):
        return validated
    video_id, start, end, kind = validated

    try:
        _ensure_clip_worker()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie można uruchomić kolejki klipów: {exc}", 503)

    if _count_active_jobs() >= MAX_CLIP_QUEUE:
        return _err(
            f"Kolejka klipów jest pełna (max {MAX_CLIP_QUEUE}). Spróbuj za chwilę.",
            429,
        )

    job_id = uuid.uuid4().hex
    now = _utc_now()
    captions_json = None
    if kind == "vertical":
        captions_json = json.dumps(req.captions or [], ensure_ascii=False)
    conn = db_rw()
    try:
        conn.execute(
            """
            INSERT INTO panel_clip_jobs (
                job_id, video_id, start_seconds, end_seconds, title_hint,
                status, created_at, updated_at,
                clip_kind, banner_title, captions_json, channel_label, date_label, segment_id
            ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                video_id,
                start,
                end,
                req.title_hint or req.banner_title,
                now,
                now,
                kind,
                req.banner_title,
                captions_json,
                req.channel_label,
                req.date_label,
                req.segment_id,
            ),
        )
        conn.commit()
    except sqlite3.Error as exc:
        return _err(f"Błąd bazy (job): {exc}", 500)
    finally:
        conn.close()

    _clip_queue.put(job_id)
    job = _job_row(job_id)
    body = _job_public(job or {"job_id": job_id, "status": "queued", "video_id": video_id,
                               "start_seconds": start, "end_seconds": end,
                               "created_at": now, "updated_at": now, "clip_kind": kind})
    body["poll_url"] = f"/api/clip/{job_id}"
    return JSONResponse(body, status_code=202)


@app.get("/api/clip/{job_id}")
def api_clip_status(job_id: str):
    if not CLIP_JOB_ID_RE.match(job_id):
        return _err("Nieprawidłowy job_id.", 400)
    try:
        _expire_stale_clip_jobs()
    except Exception:
        pass
    job = _job_row(job_id)
    if not job:
        return _err("Nie znaleziono joba klipu.", 404)
    return JSONResponse(_job_public(job))


@app.get("/api/clips")
def api_clips_list():
    """Last 20 clip jobs for the persistent queue / download panel."""
    try:
        _ensure_clip_worker()
        _expire_stale_clip_jobs()
    except Exception:
        pass
    conn = db_rw()
    try:
        rows = conn.execute(
            """
            SELECT * FROM panel_clip_jobs
            ORDER BY created_at DESC
            LIMIT 20
            """
        ).fetchall()
    except sqlite3.Error as exc:
        return _err(f"Błąd bazy (clips): {exc}", 500)
    finally:
        conn.close()
    items = [_job_public(dict(row)) for row in rows]
    return JSONResponse({"items": items, "count": len(items)})


@app.get("/api/clip/{job_id}/download")
def api_clip_download(job_id: str, inline: int = 0):
    """Serve ready MP4. ``?inline=1`` for ``<video>`` preview; default forces download."""
    if not CLIP_JOB_ID_RE.match(job_id):
        return _err("Nieprawidłowy job_id.", 400)
    try:
        _expire_stale_clip_jobs()
    except Exception:
        pass
    job = _job_row(job_id)
    if not job:
        return _err("Nie znaleziono joba klipu.", 404)
    if job["status"] == "expired":
        return _err("Klip wygasł — wytnij ponownie.", 410)
    if job["status"] != "ready":
        return _err(f"Klip jeszcze niegotowy (status: {job['status']}).", 409)
    path = job.get("file_path")
    tmp_dir = job.get("tmp_dir")
    if not path or not Path(path).is_file():
        _update_job(
            job_id,
            status="error",
            error_message="Brak pliku klipu na dysku.",
            file_path=None,
            tmp_dir=None,
        )
        _cleanup(tmp_dir)
        return _err("Brak pliku klipu na dysku — wytnij ponownie.", 404)

    filename = job.get("filename") or Path(path).name
    # ASCII-safe Content-Disposition filename (Chrome / Basic Auth downloads).
    safe_name = re.sub(r"[^\w.\-]+", "_", filename) or "jaga_clip.mp4"
    media = "video/mp4" if Path(path).suffix.lower() == ".mp4" else "application/octet-stream"
    as_inline = bool(inline)
    disposition = "inline" if as_inline else "attachment"
    resp = FileResponse(
        path,
        media_type=media,
        filename=safe_name,
        content_disposition_type=disposition,
    )
    resp.headers["Content-Disposition"] = f'{disposition}; filename="{safe_name}"'
    resp.headers["Cache-Control"] = "no-store"
    if as_inline:
        resp.headers["Accept-Ranges"] = "bytes"
    return resp


# --------------------------------------------------------------------------- #
# Streams list + workflow jobs (discover / subtitles / parse / segment)
# --------------------------------------------------------------------------- #
_workflow_queue: queue.Queue[dict[str, Any]] = queue.Queue()
_workflow_worker_started = threading.Event()
_workflow_worker_lock = threading.Lock()
# video_id → "queued" | "running" for in-flight process_stream / process_new work.
_active_process_streams: dict[str, str] = {}
_active_process_lock = threading.Lock()


def _active_process_snapshot() -> dict[str, str]:
    with _active_process_lock:
        snap = dict(_active_process_streams)
    # Streams locked by another process (e.g. systemd timer) → show as running.
    for vid in stream_pipeline.locked_video_ids_from_dir():
        if vid not in snap:
            snap[vid] = "running"
    return snap


def _active_process_get(video_id: str) -> str | None:
    with _active_process_lock:
        state = _active_process_streams.get(video_id)
    if state:
        return state
    if stream_pipeline.needs_video_file_lock(video_id) and stream_pipeline.is_video_lock_held(
        video_id
    ):
        return "running"
    return None


def _active_process_mark(video_id: str, state: str) -> None:
    with _active_process_lock:
        _active_process_streams[video_id] = state


def _active_process_clear(video_id: str) -> None:
    lock: stream_pipeline.VideoProcessLock | None = None
    with _active_process_lock:
        _active_process_streams.pop(video_id, None)
        lock = _held_video_locks.pop(video_id, None)
    if lock is not None:
        lock.release()


def _active_process_try_queue(video_id: str) -> bool:
    """Mark video as queued if free in-memory and (when needed) take cross-process lock."""
    with _active_process_lock:
        if video_id in _active_process_streams:
            return False
    held: stream_pipeline.VideoProcessLock | None = None
    if stream_pipeline.needs_video_file_lock(video_id):
        held = stream_pipeline.try_acquire_video_lock(video_id)
        if held is None:
            return False
    with _active_process_lock:
        if video_id in _active_process_streams:
            if held is not None:
                held.release()
            return False
        if held is not None:
            _held_video_locks[video_id] = held
        _active_process_streams[video_id] = "queued"
        return True


def map_pipeline_status(transcript_status: str | None) -> str:
    ts = (transcript_status or "not_started").strip() or "not_started"
    if ts in DEFERRED_TRANSCRIPT or ts.endswith("_deferred"):
        return "discovered"
    for label, values in PIPELINE_STATUS_MAP.items():
        if ts in values:
            return label
    if ts == "discovered":
        return "discovered"
    return "failed" if "error" in ts else "discovered"


def fmt_duration(seconds: Any) -> str | None:
    if seconds is None:
        return None
    try:
        return fmt_time(float(seconds))
    except (TypeError, ValueError):
        return None


def ensure_workflow_jobs_table() -> None:
    os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
    stream_pipeline.ensure_workflow_jobs_table()


def _truncate_job_output(text: str | None) -> str | None:
    return stream_pipeline.truncate_job_output(text)


def _create_workflow_job(video_id: str, step: str, command: str) -> int:
    os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
    return stream_pipeline.create_workflow_job(video_id, step, command)


def _finish_workflow_job(
    job_id: int,
    *,
    status: str,
    return_code: int | None,
    stdout: str | None,
    stderr: str | None,
) -> None:
    os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
    # Extra sanitize for panel display; pipeline already sanitizes stderr URLs.
    clean_err = _sanitize_detail(stderr) if stderr else stderr
    stream_pipeline.finish_workflow_job(
        job_id,
        status=status,
        return_code=return_code,
        stdout=stdout,
        stderr=clean_err,
    )


def _count_running_workflow_jobs() -> int:
    conn = db_rw()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM workflow_jobs WHERE status = 'running'"
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _script_cmd(script_name: str, *args: str) -> list[str]:
    return stream_pipeline.script_cmd(script_name, *args)


def _run_one_workflow_step(video_id: str, step: str, cmd: list[str]) -> tuple[int, str]:
    """Create job, run subprocess, finish job. Returns (job_id, status)."""
    os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
    return stream_pipeline.run_one_workflow_step(
        video_id,
        step,
        cmd,
        env=_workflow_subprocess_env(),
        timeout=WORKFLOW_TIMEOUT_SECONDS,
        heavy_lock=_heavy_lock,
    )


def _process_pipeline_steps_for_video(video_id: str) -> list[int]:
    """Queue is already sequential; run download → parse → segment → cleanup."""
    os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
    return stream_pipeline.process_pipeline_steps_for_video(
        video_id,
        env=_workflow_subprocess_env(),
        timeout=WORKFLOW_TIMEOUT_SECONDS,
        heavy_lock=_heavy_lock,
    )


def _run_cleanup_stream_pipeline(video_id: str) -> None:
    """Run AI cleanup only (no re-download) for an already-segmented stream."""
    _active_process_mark(video_id, "running")
    try:
        _run_one_workflow_step(
            video_id,
            "cleanup",
            stream_pipeline.cleanup_only_command(video_id),
        )
    finally:
        _active_process_clear(video_id)


def _run_build_digest_job(digest_date: str | None, *, force: bool = False) -> None:
    """Run scripts/build_digest.py for one calendar day."""
    _active_process_mark(DIGEST_JOB_ID, "running")
    try:
        _run_one_workflow_step(
            DIGEST_JOB_ID,
            "digest",
            stream_pipeline.digest_command(digest_date=digest_date, force=force),
        )
    finally:
        _active_process_clear(DIGEST_JOB_ID)


def _run_discover_job() -> int:
    os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
    job_id, _status = stream_pipeline.run_discover(
        env=_workflow_subprocess_env(),
        timeout=WORKFLOW_TIMEOUT_SECONDS,
        heavy_lock=_heavy_lock,
    )
    return job_id


def _unprocessed_stream_ids(limit: int = MAX_PROCESS_NEW_STREAMS) -> list[str]:
    conn = db()
    try:
        return stream_pipeline.select_unprocessed_stream_ids(conn, limit=limit)
    finally:
        conn.close()


def _run_process_stream_pipeline(video_id: str) -> None:
    """Run full download→parse→segment for one video; keep active until done."""
    _active_process_mark(video_id, "running")
    try:
        _process_pipeline_steps_for_video(video_id)
    finally:
        _active_process_clear(video_id)


def _workflow_worker_loop() -> None:
    while True:
        task = _workflow_queue.get()
        try:
            kind = task.get("kind")
            if kind == "discover":
                _run_discover_job()
            elif kind == "process_stream":
                _run_process_stream_pipeline(task["video_id"])
            elif kind == "cleanup_stream":
                _run_cleanup_stream_pipeline(task["video_id"])
            elif kind == "build_digest":
                _run_build_digest_job(
                    task.get("digest_date"),
                    force=bool(task.get("force")),
                )
            elif kind == "process_new":
                vids = [str(v) for v in (task.get("video_ids") or _unprocessed_stream_ids())]
                try:
                    for vid in vids:
                        if not _active_process_get(vid):
                            _active_process_mark(vid, "queued")
                        _run_process_stream_pipeline(vid)
                finally:
                    for vid in vids:
                        _active_process_clear(vid)
        except Exception as exc:  # noqa: BLE001
            print(f"[jaga-panel] workflow worker error: {exc}", file=sys.stderr)
            # Ensure process_stream / cleanup_stream never leaves a stale active entry.
            if isinstance(task, dict) and task.get("kind") in {
                "process_stream",
                "cleanup_stream",
            }:
                vid = task.get("video_id")
                if vid:
                    _active_process_clear(str(vid))
            if isinstance(task, dict) and task.get("kind") == "build_digest":
                _active_process_clear(DIGEST_JOB_ID)
        finally:
            _workflow_queue.task_done()


def _ensure_workflow_worker() -> None:
    with _workflow_worker_lock:
        if _workflow_worker_started.is_set():
            return
        ensure_workflow_jobs_table()
        # Mark orphaned running jobs after restart
        now = datetime.now(timezone.utc).isoformat()
        conn = db_rw()
        try:
            conn.execute(
                """
                UPDATE workflow_jobs
                SET status = 'error', return_code = -1, finished_at = ?,
                    stderr = COALESCE(stderr, '') || '\nInterrupted by panel restart'
                WHERE status = 'running'
                """,
                (now,),
            )
            conn.commit()
        finally:
            conn.close()
        thread = threading.Thread(
            target=_workflow_worker_loop, name="jaga-workflow-worker", daemon=True
        )
        thread.start()
        _workflow_worker_started.set()


@app.on_event("startup")
def _on_startup_workflow() -> None:
    try:
        os.environ.setdefault("JAGA_DB_PATH", str(DB_PATH))
        _ensure_workflow_worker()
    except Exception as exc:  # noqa: BLE001
        print(f"[jaga-panel] UWAGA: workflow worker: {exc}", file=sys.stderr)


@app.get("/api/streams")
def api_streams(
    q: str = "",
    channel: str = "",
    status: str = "",
    freshness: str = "all",
    jaga_only: str = "false",
    limit: int = 50,
    offset: int = 0,
) -> JSONResponse:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where = ["v.source_kind = 'streams'"]
    params: list[Any] = []
    if channel.strip():
        where.append("v.channel_name = ?")
        params.append(channel.strip())
    freshness_key = (freshness or "all").strip().lower()
    cutoff = archive_cutoff_yyyymmdd()
    if freshness_key in ("fresh", "fresh_only"):
        # ≤3 days ago (Warsaw) or missing date
        where.append(
            "(v.upload_date IS NULL OR TRIM(v.upload_date) = '' OR v.upload_date >= ?)"
        )
        params.append(cutoff)
    elif freshness_key in ("archive", "archiwum"):
        where.append(
            "(v.upload_date IS NOT NULL AND TRIM(v.upload_date) <> '' AND v.upload_date < ?)"
        )
        params.append(cutoff)
    elif freshness_key not in ("", "all"):
        return JSONResponse({"error": "Nieznany filtr świeżości."}, status_code=400)
    jaga_only_flag = (jaga_only or "").strip().lower() in ("1", "true", "yes", "on")
    if jaga_only_flag:
        where.append(
            "EXISTS ("
            "SELECT 1 FROM transcript_segments ts "
            "WHERE ts.video_id = v.video_id AND ts.is_jaga_related = 1"
            ")"
        )
    status_key = status.strip().lower()
    if status_key and status_key != "all":
        if status_key == "discovered":
            vals = (
                *PIPELINE_STATUS_MAP["discovered"],
                *DEFERRED_TRANSCRIPT,
                "discovered",
            )
            placeholders = ",".join("?" * len(vals))
            where.append(
                "("
                f"COALESCE(v.transcript_status, 'not_started') IN ({placeholders}) "
                "OR COALESCE(v.transcript_status, 'not_started') LIKE '%deferred'"
                ")"
            )
            params.extend(vals)
        elif status_key in PIPELINE_STATUS_MAP:
            vals = PIPELINE_STATUS_MAP[status_key]
            placeholders = ",".join("?" * len(vals))
            where.append(f"COALESCE(v.transcript_status, 'not_started') IN ({placeholders})")
            params.extend(vals)
        else:
            return JSONResponse({"error": "Nieznany status filtra."}, status_code=400)
    for token in [t for t in q.split() if t][:8]:
        where.append("(v.title LIKE ? ESCAPE '\\' OR v.channel_name LIKE ? ESCAPE '\\')")
        pat = _like(token)
        params.extend([pat, pat])
    where_sql = "WHERE " + " AND ".join(where)
    try:
        conn = db()
    except (FileNotFoundError, sqlite3.Error) as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    try:
        total = conn.execute(
            f"SELECT COUNT(*) FROM videos v {where_sql}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT v.video_id, v.title, v.channel_name, v.upload_date, v.duration,
                   v.transcript_status, v.live_status, v.subtitle_diagnostic, v.skip_reason,
                   v.url, v.discovered_at, v.status AS video_status,
                   COALESCE(j.jaga_segments, 0) AS jaga_segments,
                   COALESCE(j.total_segments, 0) AS total_segments
            FROM videos v
            LEFT JOIN (
                SELECT video_id,
                       COUNT(*) AS total_segments,
                       SUM(CASE WHEN is_jaga_related = 1 THEN 1 ELSE 0 END) AS jaga_segments
                FROM transcript_segments
                GROUP BY video_id
            ) j ON j.video_id = v.video_id
            {where_sql}
            ORDER BY {STREAM_DATE_ORDER_SQL}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
    except sqlite3.Error as exc:
        return JSONResponse({"error": f"Błąd bazy: {exc}"}, status_code=500)
    finally:
        conn.close()

    active_map = _active_process_snapshot()
    items = []
    for r in rows:
        ts = r["transcript_status"] or "not_started"
        date_meta = transmission_date_meta(r["upload_date"])
        vid = r["video_id"]
        active_state = active_map.get(vid)
        if active_state not in ("queued", "running"):
            active_state = None
        items.append(
            {
                "video_id": vid,
                "title": r["title"] or "(bez tytułu)",
                "channel_name": r["channel_name"] or "Nieznany kanał",
                "upload_date": r["upload_date"],
                "upload_date_fmt": date_meta["upload_date_fmt"],
                "upload_date_relative": date_meta["upload_date_relative"],
                "is_archive": date_meta["is_archive"],
                "days_ago": date_meta["days_ago"],
                "duration": r["duration"],
                "duration_fmt": fmt_duration(r["duration"]),
                "transcript_status": ts,
                "pipeline_status": map_pipeline_status(ts),
                "live_status": r["live_status"],
                "subtitle_diagnostic": r["subtitle_diagnostic"],
                "skip_reason": r["skip_reason"],
                "jaga_segments": int(r["jaga_segments"] or 0),
                "total_segments": int(r["total_segments"] or 0),
                "has_active_job": active_state is not None,
                "active_state": active_state,
                "url": r["url"]
                or f"https://www.youtube.com/watch?v={vid}",
            }
        )
    return JSONResponse(
        {
            "total": total,
            "limit": limit,
            "offset": offset,
            "freshness": freshness_key if freshness_key else "all",
            "jaga_only": jaga_only_flag,
            "archive_cutoff": cutoff,
            "has_more": offset + len(items) < total,
            "items": items,
        }
    )


class ProcessStreamRequest(BaseModel):
    video_id: str


class BuildDigestRequest(BaseModel):
    date: str | None = None
    force: bool = True


@app.post("/api/workflow/discover")
def api_workflow_discover() -> JSONResponse:
    try:
        _ensure_workflow_worker()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie można uruchomić workera: {exc}", 503)
    if _workflow_queue.qsize() >= 20:
        return _err("Kolejka workflow jest pełna. Spróbuj za chwilę.", 429)
    _workflow_queue.put({"kind": "discover"})
    return JSONResponse(
        {"ok": True, "queued": "discover", "message": "Skanowanie streamów dodane do kolejki."},
        status_code=202,
    )


@app.post("/api/workflow/process-new")
def api_workflow_process_new() -> JSONResponse:
    try:
        _ensure_workflow_worker()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie można uruchomić workera: {exc}", 503)
    try:
        ids = _unprocessed_stream_ids()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Błąd listy streamów: {exc}", 503)
    if not ids:
        return JSONResponse(
            {"ok": True, "queued": 0, "message": "Brak nieprzetworzonych streamów."}
        )
    if _workflow_queue.qsize() >= 20:
        return _err("Kolejka workflow jest pełna. Spróbuj za chwilę.", 429)
    accepted: list[str] = []
    for vid in ids:
        if _active_process_try_queue(vid):
            accepted.append(vid)
    if not accepted:
        return JSONResponse(
            {
                "ok": True,
                "queued": 0,
                "message": "Wszystkie wybrane streamy są już w kolejce lub w toku.",
            }
        )
    _workflow_queue.put({"kind": "process_new", "video_ids": accepted})
    return JSONResponse(
        {
            "ok": True,
            "queued": len(accepted),
            "video_ids": accepted,
            "message": f"Do kolejki: przetworzenie {len(accepted)} streamów.",
        },
        status_code=202,
    )


@app.post("/api/workflow/process-stream")
def api_workflow_process_stream(req: ProcessStreamRequest) -> JSONResponse:
    video_id = (req.video_id or "").strip()
    if not VIDEO_ID_RE.match(video_id):
        return _err("Nieprawidłowy video_id.", 400)
    try:
        conn = db()
        row = conn.execute(
            "SELECT video_id, source_kind FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
        conn.close()
    except (FileNotFoundError, sqlite3.Error) as exc:
        return _err(str(exc), 503)
    if not row:
        return _err("Nie znaleziono streamu w bazie.", 404)
    if (row["source_kind"] or "") != "streams":
        return _err("Ten film nie jest streamem (source_kind ≠ streams).", 400)
    try:
        _ensure_workflow_worker()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie można uruchomić workera: {exc}", 503)
    if not _active_process_try_queue(video_id):
        return _err("Ten stream jest już w kolejce lub w toku.", 409)
    if _workflow_queue.qsize() >= 20:
        _active_process_clear(video_id)
        return _err("Kolejka workflow jest pełna. Spróbuj za chwilę.", 429)
    _workflow_queue.put({"kind": "process_stream", "video_id": video_id})
    return JSONResponse(
        {
            "ok": True,
            "video_id": video_id,
            "active_state": "queued",
            "message": "Przetwarzanie streamu dodane do kolejki (napisy → parse → segmenty → cleanup).",
        },
        status_code=202,
    )


@app.post("/api/workflow/cleanup-stream")
def api_workflow_cleanup_stream(req: ProcessStreamRequest) -> JSONResponse:
    """AI cleanup only — no subtitle re-download; for already-segmented streams."""
    video_id = (req.video_id or "").strip()
    if not VIDEO_ID_RE.match(video_id):
        return _err("Nieprawidłowy video_id.", 400)
    try:
        conn = db()
        row = conn.execute(
            """
            SELECT v.video_id, v.source_kind,
                   (SELECT COUNT(*) FROM transcript_segments ts WHERE ts.video_id = v.video_id) AS seg_n
            FROM videos v WHERE v.video_id = ?
            """,
            (video_id,),
        ).fetchone()
        conn.close()
    except (FileNotFoundError, sqlite3.Error) as exc:
        return _err(str(exc), 503)
    if not row:
        return _err("Nie znaleziono streamu w bazie.", 404)
    if (row["source_kind"] or "") != "streams":
        return _err("Ten film nie jest streamem (source_kind ≠ streams).", 400)
    if int(row["seg_n"] or 0) <= 0:
        return _err("Brak segmentów — najpierw przetwórz stream (napisy → segmenty).", 400)
    try:
        _ensure_workflow_worker()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie można uruchomić workera: {exc}", 503)
    if not _active_process_try_queue(video_id):
        return _err("Ten stream jest już w kolejce lub w toku.", 409)
    if _workflow_queue.qsize() >= 20:
        _active_process_clear(video_id)
        return _err("Kolejka workflow jest pełna. Spróbuj za chwilę.", 429)
    _workflow_queue.put({"kind": "cleanup_stream", "video_id": video_id})
    return JSONResponse(
        {
            "ok": True,
            "video_id": video_id,
            "active_state": "queued",
            "message": "Oczyszczanie tekstu AI dodane do kolejki (bez ponownego pobierania napisów).",
        },
        status_code=202,
    )


@app.post("/api/workflow/build-digest")
def api_workflow_build_digest(req: BuildDigestRequest) -> JSONResponse:
    """Queue daily digest build (panel „Wygeneruj teraz”)."""
    try:
        _ensure_workflow_worker()
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nie można uruchomić workera: {exc}", 503)
    if not _active_process_try_queue(DIGEST_JOB_ID):
        return _err("Generowanie skrótu jest już w kolejce lub w toku.", 409)
    if _workflow_queue.qsize() >= 20:
        _active_process_clear(DIGEST_JOB_ID)
        return _err("Kolejka workflow jest pełna. Spróbuj za chwilę.", 429)
    digest_date = (req.date or "").strip() or None
    _workflow_queue.put(
        {
            "kind": "build_digest",
            "digest_date": digest_date,
            "force": bool(req.force),
        }
    )
    return JSONResponse(
        {
            "ok": True,
            "active_state": "queued",
            "digest_date": digest_date,
            "message": "Generowanie skrótu dodane do kolejki.",
        },
        status_code=202,
    )


@app.get("/api/digest/config")
def api_digest_config() -> JSONResponse:
    try:
        sys.path.insert(0, str(SCRIPTS_DIR))
        from build_digest import load_digest_config, warsaw_today

        cfg = load_digest_config()
        today = warsaw_today(cfg)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse(
        {
            "min_materials": cfg["min_materials"],
            "run_time": cfg["run_time"],
            "scan_times": cfg["scan_times"],
            "timezone": cfg["timezone"],
            "today": today.isoformat(),
        }
    )


@app.get("/api/digest")
def api_digest(date: str = "") -> JSONResponse:
    """Latest digest, or digest for YYYY-MM-DD. Includes preview counts before run_time."""
    try:
        sys.path.insert(0, str(SCRIPTS_DIR))
        from build_digest import (
            collect_digest_sentences,
            ensure_digests_table,
            load_digest_config,
            parse_digest_date,
            warsaw_today,
        )

        cfg = load_digest_config()
        today = warsaw_today(cfg)
        want = parse_digest_date(date or None, cfg) if date.strip() else None
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=500)

    try:
        conn = db_rw()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=503)
    try:
        ensure_digests_table(conn)
        if want is None:
            row = conn.execute(
                """
                SELECT digest_date, status, materials_count, content_json, model, created_at
                FROM digests
                ORDER BY digest_date DESC
                LIMIT 1
                """
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT digest_date, status, materials_count, content_json, model, created_at
                FROM digests WHERE digest_date = ?
                """,
                (want.isoformat(),),
            ).fetchone()

        # Neighbour dates for ← → (anchor = requested date or loaded digest)
        neighbours = {"prev": None, "next": None}
        anchor = (
            want.isoformat()
            if want is not None
            else (row["digest_date"] if row else None)
        )
        # Materials so far today (for pre-run_time banner)
        today_mats, _, _, _ = collect_digest_sentences(conn, today, cfg)
        materials_today = len(today_mats)

        now_w = datetime.now(WARSAW_TZ)
        run_h, run_m = [int(x) for x in str(cfg["run_time"]).split(":")[:2]]
        run_dt = now_w.replace(hour=run_h, minute=run_m, second=0, microsecond=0)
        before_run_today = now_w < run_dt

        if anchor:
            prev = conn.execute(
                "SELECT digest_date FROM digests WHERE digest_date < ? ORDER BY digest_date DESC LIMIT 1",
                (anchor,),
            ).fetchone()
            nxt = conn.execute(
                "SELECT digest_date FROM digests WHERE digest_date > ? ORDER BY digest_date ASC LIMIT 1",
                (anchor,),
            ).fetchone()
            neighbours["prev"] = prev["digest_date"] if prev else None
            neighbours["next"] = nxt["digest_date"] if nxt else None
            # Allow stepping to today even before a digest row exists.
            today_iso = today.isoformat()
            if neighbours["next"] is None and anchor < today_iso:
                neighbours["next"] = today_iso
            if neighbours["prev"] is None and anchor > today_iso and before_run_today:
                # keep prev from digests only
                pass
            if anchor == today_iso and neighbours["prev"] is None:
                y_iso = (today - timedelta(days=1)).isoformat()
                y_row = conn.execute(
                    "SELECT digest_date FROM digests WHERE digest_date = ?",
                    (y_iso,),
                ).fetchone()
                if y_row:
                    neighbours["prev"] = y_iso

        digest_active = _active_process_get(DIGEST_JOB_ID)

        if not row:
            return JSONResponse(
                {
                    "digest": None,
                    "config": {
                        "min_materials": cfg["min_materials"],
                        "run_time": cfg["run_time"],
                        "scan_times": cfg["scan_times"],
                        "timezone": cfg["timezone"],
                        "today": today.isoformat(),
                    },
                    "neighbours": neighbours,
                    "materials_today": materials_today,
                    "before_run_today": before_run_today,
                    "requested_date": want.isoformat() if want else None,
                    "digest_active_state": digest_active,
                }
            )

        content = {}
        try:
            content = json.loads(row["content_json"] or "{}")
        except (TypeError, ValueError):
            content = {}
        return JSONResponse(
            {
                "digest": {
                    "digest_date": row["digest_date"],
                    "status": row["status"],
                    "materials_count": row["materials_count"],
                    "content": content,
                    "model": row["model"],
                    "created_at": row["created_at"],
                },
                "config": {
                    "min_materials": cfg["min_materials"],
                    "run_time": cfg["run_time"],
                    "scan_times": cfg["scan_times"],
                    "timezone": cfg["timezone"],
                    "today": today.isoformat(),
                },
                "neighbours": neighbours,
                "materials_today": materials_today,
                "before_run_today": before_run_today,
                "requested_date": want.isoformat() if want else row["digest_date"],
                "digest_active_state": digest_active,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=500)
    finally:
        conn.close()


@app.get("/api/workflow/jobs")
def api_workflow_jobs(limit: int = 30) -> JSONResponse:
    limit = max(1, min(int(limit), 100))
    try:
        _ensure_workflow_worker()
        conn = db_rw()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=503)
    try:
        rows = conn.execute(
            """
            SELECT job_id, video_id, step, command, status, return_code,
                   substr(stdout, 1, 2000) AS stdout_preview,
                   substr(stderr, 1, 2000) AS stderr_preview,
                   started_at, finished_at, created_at
            FROM workflow_jobs
            ORDER BY job_id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        running = conn.execute(
            "SELECT COUNT(*) FROM workflow_jobs WHERE status = 'running'"
        ).fetchone()[0]
    except sqlite3.Error as exc:
        return JSONResponse({"error": f"Błąd bazy: {exc}"}, status_code=500)
    finally:
        conn.close()
    items = []
    for r in rows:
        items.append(
            {
                "job_id": r["job_id"],
                "video_id": r["video_id"],
                "step": r["step"],
                "command": r["command"],
                "status": r["status"],
                "return_code": r["return_code"],
                "stdout_preview": _sanitize_detail(r["stdout_preview"] or ""),
                "stderr_preview": _sanitize_detail(r["stderr_preview"] or ""),
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "created_at": r["created_at"],
            }
        )
    active_map = _active_process_snapshot()
    active_video_ids = [
        {"video_id": vid, "state": state}
        for vid, state in sorted(active_map.items())
        if state in ("queued", "running")
    ]
    return JSONResponse(
        {
            "running": int(running or 0),
            "queue_size": _workflow_queue.qsize(),
            "active_video_ids": active_video_ids,
            "items": items,
        }
    )


@app.get("/api/workflow/jobs/{job_id}")
def api_workflow_job_detail(job_id: int) -> JSONResponse:
    try:
        conn = db_rw()
        row = conn.execute(
            "SELECT * FROM workflow_jobs WHERE job_id = ?", (int(job_id),)
        ).fetchone()
    except (sqlite3.Error, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if not row:
        return _err("Nie znaleziono joba.", 404)
    d = dict(row)
    d["stdout"] = _sanitize_detail(d.get("stdout") or "")
    d["stderr"] = _sanitize_detail(d.get("stderr") or "")
    return JSONResponse(d)


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
INDEX_HTML = r"""<!doctype html>
<html lang="pl" class="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<title>Jaga Intelligence Desk</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='16' height='32' fill='%23facc15'/%3E%3Crect x='16' width='16' height='32' fill='%23dc2626'/%3E%3C/svg%3E">
<script src="https://cdn.tailwindcss.com"></script>
<script>
tailwind.config = { darkMode: 'class', theme: { extend: {
  colors: { jaga: { yellow: '#facc15', red: '#dc2626' }, ink: { 950:'#09090b', 900:'#111114', 850:'#16161a', 800:'#1c1c21' } },
  fontFamily: { sans: ['Inter','ui-sans-serif','system-ui','-apple-system','Segoe UI','Roboto','sans-serif'] }
}}};
</script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  html,body{background:#09090b;color:#e4e4e7}
  ::-webkit-scrollbar{width:10px;height:10px}
  ::-webkit-scrollbar-thumb{background:#27272a;border-radius:8px;border:2px solid #09090b}
  ::-webkit-scrollbar-track{background:transparent}
  .glass{background:rgba(17,17,20,.78);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
  .card{transition:border-color .15s, background .15s}
  .card:hover{border-color:#3f3f46;background:#16161a}
  .card.active{border-color:rgba(250,204,21,.55);box-shadow:0 0 0 1px rgba(250,204,21,.25), 0 10px 30px -20px rgba(250,204,21,.5)}
  .chip{transition:all .15s}
  .chip.on{background:rgba(250,204,21,.12);border-color:rgba(250,204,21,.5);color:#fde68a}
  mark{background:rgba(250,204,21,.28);color:#fef9c3;border-radius:3px;padding:0 2px}
  mark.hit{background:rgba(250,204,21,.20);color:#fde68a;border-radius:4px;padding:0 3px}
  .stripe{background:linear-gradient(90deg,#facc15 0 50%,#dc2626 50% 100%)}
  @keyframes spin{to{transform:rotate(360deg)}}
  .spin{animation:spin .8s linear infinite}
  @keyframes toastin{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
  .toast{animation:toastin .18s ease-out}
  .clamp4{display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
  .clamp2{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
  .chips-fade{position:relative}
  .chips-fade::after{content:'';position:absolute;top:0;right:0;bottom:0;width:40px;pointer-events:none;background:linear-gradient(90deg,transparent,#111114)}
  .clips-drawer{transform:translateX(100%);transition:transform .22s ease;pointer-events:none}
  .clips-drawer.open{transform:translateX(0);pointer-events:auto}
  @keyframes clipPulse{0%,100%{opacity:1}50%{opacity:.35}}
  .clip-dot{width:7px;height:7px;border-radius:9999px;background:#facc15;animation:clipPulse 1.1s ease-in-out infinite}
  .stream-thumb{width:120px;height:68px;object-fit:cover;border-radius:8px;background:#27272a;flex-shrink:0}
  .stream-row{transition:background .12s}
  .stream-row:hover{background:#16161a}
  .stream-menu{position:relative}
  .stream-menu-panel{display:none;position:absolute;right:0;top:calc(100% + 4px);z-index:20;min-width:160px;border-radius:10px;border:1px solid #3f3f46;background:#111114;box-shadow:0 12px 30px -12px rgba(0,0,0,.7);padding:4px}
  .stream-menu.open .stream-menu-panel{display:block}
  #bulkBar{transform:translateY(120%);transition:transform .2s ease}
  #bulkBar.show{transform:translateY(0)}
</style>
</head>
<body class="font-sans antialiased min-h-screen">
<div class="h-[3px] stripe w-full"></div>

<header class="sticky top-0 z-30 glass border-b border-zinc-800/80">
  <div class="max-w-[1600px] mx-auto px-4 sm:px-6 py-3 flex flex-wrap items-center gap-3">
    <div class="flex items-center gap-3 min-w-0">
      <div class="w-9 h-9 rounded-xl overflow-hidden flex shadow-lg shadow-black/40 ring-1 ring-white/10 shrink-0">
        <div class="w-1/2 bg-jaga-yellow"></div><div class="w-1/2 bg-jaga-red"></div>
      </div>
      <div class="min-w-0">
        <div class="font-semibold tracking-tight text-[15px] sm:text-base truncate">Jaga Intelligence Desk</div>
        <div class="text-xs text-zinc-400 truncate">Minione streamy · panel na Mikrusie</div>
      </div>
    </div>
    <div class="inline-flex rounded-xl border border-zinc-800 bg-ink-950 p-1 text-xs font-medium" id="mainTabs">
      <button data-tab="streams" class="tab-btn px-3 py-1.5 rounded-lg bg-zinc-800 text-jaga-yellow">Streamy</button>
      <button data-tab="segments" class="tab-btn px-3 py-1.5 rounded-lg text-zinc-400 hover:text-zinc-200">Segmenty</button>
      <button data-tab="digest" class="tab-btn px-3 py-1.5 rounded-lg text-zinc-400 hover:text-zinc-200">Skrót</button>
    </div>
    <div class="ml-auto hidden md:flex items-center gap-2 text-xs" id="stats"></div>
    <button id="btnClips" type="button" class="inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 px-3 py-2 text-xs sm:text-sm font-medium text-zinc-200 whitespace-nowrap" title="Kolejka i gotowe klipy MP4">
      <svg class="w-4 h-4 text-jaga-yellow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 13h8M8 17h5"/></svg>
      Klipy
      <span id="clipsBusyDot" class="clip-dot hidden shrink-0" title="Wycinanie w toku"></span>
      <span id="clipsCount" class="hidden rounded-md bg-zinc-800 text-zinc-300 px-1.5 py-0.5 text-[11px] font-semibold tabular-nums">0</span>
    </button>
    <button id="btnCustom" class="inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 px-3 py-2 text-xs sm:text-sm font-medium text-zinc-200 whitespace-nowrap">
      <svg class="w-4 h-4 text-jaga-yellow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 5v14M5 12h14"/></svg>
      Własny link YT
    </button>
  </div>
  <div class="md:hidden max-w-[1600px] mx-auto px-4 pb-3 flex items-center gap-2 text-xs overflow-x-auto" id="statsMobile"></div>
</header>

<!-- ========== TAB: Streamy ========== -->
<div id="tabStreams" class="max-w-[1600px] mx-auto px-4 sm:px-6 py-5 space-y-4 pb-24">
  <div class="flex flex-wrap gap-2 items-center">
    <button id="btnScanStreams" class="rounded-xl bg-jaga-yellow text-zinc-950 font-semibold px-4 py-2 text-sm hover:bg-yellow-300">Skanuj nowe streamy</button>
    <button id="btnProcessNew" class="rounded-xl border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 px-4 py-2 text-sm font-medium">Przetwórz nowe</button>
    <span id="workflowBadge" class="text-xs text-zinc-400"></span>
  </div>
  <div class="rounded-2xl border border-zinc-800 bg-ink-900 p-3 sm:p-4">
    <div class="flex flex-col sm:flex-row gap-2 sm:items-center flex-wrap">
      <div class="relative flex-1 min-w-[12rem]">
        <input id="streamSearch" type="search" autocomplete="off" placeholder="Szukaj po tytule / kanale…"
          class="w-full rounded-xl bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-3 py-2.5 text-sm placeholder:text-zinc-600">
      </div>
      <select id="streamStatus" class="rounded-xl bg-ink-950 border border-zinc-800 px-3 py-2 text-xs font-medium outline-none">
        <option value="">Wszystkie statusy</option>
        <option value="discovered">discovered</option>
        <option value="subtitles_downloaded">subtitles_downloaded</option>
        <option value="parsed">parsed</option>
        <option value="segmented">segmented</option>
        <option value="no_subtitles">no_subtitles</option>
        <option value="failed">failed</option>
      </select>
      <div class="inline-flex rounded-xl border border-zinc-800 bg-ink-950 p-1 text-xs font-medium" id="freshnessToggle">
        <button data-fresh="all" class="px-3 py-1.5 rounded-lg">Wszystkie</button>
        <button data-fresh="fresh" class="px-3 py-1.5 rounded-lg">Tylko świeże (≤3 dni)</button>
        <button data-fresh="archive" class="px-3 py-1.5 rounded-lg">Tylko [ARCHIWUM]</button>
      </div>
      <button id="streamJagaOnly" type="button" class="rounded-xl border border-zinc-800 bg-ink-950 px-3 py-2 text-xs font-medium text-zinc-400 hover:text-zinc-200">Tylko z Jagą</button>
    </div>
    <div id="streamChannels" class="mt-3 flex gap-2 overflow-x-auto pb-1"></div>
  </div>
  <div class="flex items-center justify-between px-1 text-xs text-zinc-400">
    <div id="streamResultInfo">Ładowanie streamów…</div>
    <button id="streamRefresh" class="hover:text-zinc-200">Odśwież</button>
  </div>
  <div id="streamList" class="space-y-4"></div>
  <div class="py-2 text-center"><button id="streamMore" class="hidden rounded-xl border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 px-4 py-2 text-sm">Pokaż więcej</button></div>

  <div id="bulkBar" class="fixed bottom-4 left-1/2 -translate-x-1/2 z-40 pointer-events-none">
    <div class="pointer-events-auto flex flex-wrap items-center gap-3 rounded-2xl border border-zinc-700 bg-ink-900/95 backdrop-blur px-4 py-2.5 shadow-2xl text-sm">
      <span id="bulkCount" class="text-zinc-300">Zaznaczono 0</span>
      <button id="bulkProcess" type="button" class="rounded-lg border border-zinc-600 hover:bg-zinc-800 px-3 py-1.5 text-xs font-medium">Przetwórz zaznaczone</button>
      <button id="bulkCleanup" type="button" class="rounded-lg border border-zinc-600 hover:bg-zinc-800 px-3 py-1.5 text-xs font-medium">Oczyść tekst AI</button>
      <button id="bulkClear" type="button" class="rounded-lg border border-zinc-700 hover:bg-zinc-800 px-3 py-1.5 text-xs text-zinc-400">Wyczyść zaznaczenie</button>
    </div>
  </div>

  <section class="rounded-2xl border border-zinc-800 bg-ink-900 overflow-hidden">
    <div class="px-4 py-3 border-b border-zinc-800 flex items-center justify-between gap-2">
      <div>
        <div class="font-semibold text-sm">Kolejka i logi zadań</div>
        <div class="text-xs text-zinc-400">Ostatnie wpisy z <code class="text-zinc-400">workflow_jobs</code></div>
      </div>
      <button id="jobsRefresh" class="text-xs rounded-lg border border-zinc-700 px-2.5 py-1.5 hover:bg-zinc-800">Odśwież logi</button>
    </div>
    <div id="jobsList" class="divide-y divide-zinc-800/80 max-h-[420px] overflow-y-auto text-sm"></div>
  </section>
</div>

<!-- ========== TAB: Segmenty ========== -->
<main id="tabSegments" class="hidden max-w-[1600px] mx-auto px-4 sm:px-6 py-5 grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_440px] xl:grid-cols-[minmax(0,1fr)_500px] gap-5">
  <section class="min-w-0">
    <div id="segVideoFilter" class="hidden mb-3 rounded-xl border border-jaga-yellow/30 bg-jaga-yellow/10 px-3 py-2 text-xs text-yellow-100 flex items-center gap-2">
      <span>Filtr streamu: <strong id="segVideoFilterLabel"></strong></span>
      <button id="segVideoFilterClear" class="ml-auto underline decoration-dotted">Wyczyść</button>
    </div>
    <div class="rounded-2xl border border-zinc-800 bg-ink-900 p-3 sm:p-4 mb-4">
      <div class="flex flex-col sm:flex-row gap-2 sm:items-center">
        <div class="relative flex-1">
          <svg class="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 text-zinc-500" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
          <input id="search" type="search" autocomplete="off" placeholder="Szukaj w cytatach, tytułach, kanałach…  ( / )"
            class="w-full rounded-xl bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 focus:ring-2 focus:ring-jaga-yellow/15 outline-none pl-9 pr-3 py-2.5 text-sm placeholder:text-zinc-600">
        </div>
        <div class="flex items-center gap-2">
          <div class="inline-flex rounded-xl border border-zinc-800 bg-ink-950 p-1 text-xs font-medium" id="jagaToggle">
            <button data-jaga="1" class="px-3 py-1.5 rounded-lg">Tylko Jagiellonia</button>
            <button data-jaga="0" class="px-3 py-1.5 rounded-lg">Wszystkie</button>
          </div>
          <select id="sort" class="rounded-xl bg-ink-950 border border-zinc-800 px-3 py-2 text-xs font-medium outline-none focus:border-jaga-yellow/60">
            <option value="newest">Najnowsze</option>
            <option value="relevance">Najwyższa ocena</option>
          </select>
        </div>
      </div>
      <div class="chips-fade mt-3">
        <div id="channels" class="flex gap-2 overflow-x-auto pb-1 pr-8"></div>
      </div>
    </div>

    <div class="flex items-center justify-between px-1 mb-2 text-xs text-zinc-400">
      <div id="resultInfo">Ładowanie…</div>
      <button id="refresh" class="hover:text-zinc-200 inline-flex items-center gap-1">
        <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>Odśwież
      </button>
    </div>

    <div id="list" class="space-y-2.5"></div>
    <div class="py-5 text-center">
      <button id="more" class="hidden rounded-xl border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 px-4 py-2 text-sm">Pokaż więcej</button>
    </div>
  </section>

  <aside class="hidden lg:block">
    <div id="inspectorDesktop" class="sticky top-[76px] max-h-[calc(100vh-92px)] overflow-y-auto rounded-2xl"></div>
  </aside>
</main>

<!-- ========== TAB: Skrót ========== -->
<div id="tabDigest" class="hidden max-w-[900px] mx-auto px-4 sm:px-6 py-5 space-y-4 pb-24">
  <div class="flex flex-wrap items-center gap-2">
    <button id="digestPrev" type="button" class="rounded-lg border border-zinc-700 hover:bg-zinc-800 w-9 h-9 text-sm" aria-label="Poprzedni dzień">←</button>
    <button id="digestNext" type="button" class="rounded-lg border border-zinc-700 hover:bg-zinc-800 w-9 h-9 text-sm" aria-label="Następny dzień">→</button>
    <div class="min-w-0 flex-1">
      <h2 id="digestTitle" class="text-lg font-semibold tracking-tight">Skrót</h2>
      <p id="digestMeta" class="text-xs text-zinc-400"></p>
    </div>
    <button id="digestGenerate" type="button" class="rounded-xl border border-zinc-600 hover:bg-zinc-800 px-3 py-2 text-xs font-medium">Wygeneruj teraz</button>
    <button id="digestCopy" type="button" class="rounded-xl border border-zinc-700 hover:bg-zinc-800 px-3 py-2 text-xs font-medium">Kopiuj skrót</button>
  </div>
  <div id="digestBanner" class="hidden rounded-xl border border-zinc-800 bg-ink-900 px-4 py-3 text-sm text-zinc-300"></div>
  <div id="digestStatus" class="hidden text-xs text-zinc-500"></div>
  <div id="digestBody" class="space-y-6"></div>
</div>

<div id="inspector" class="rounded-2xl border border-zinc-800 bg-ink-900 overflow-hidden">
  <div id="inspEmpty" class="p-10 text-center text-sm text-zinc-500">
    <div class="mx-auto mb-3 w-12 h-12 rounded-2xl bg-ink-950 border border-zinc-800 grid place-items-center">
      <svg class="w-6 h-6 text-zinc-600" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
    </div>
    Kliknij segment z listy, żeby odsłuchać go tutaj<br>i wyciąć klip MP4 na Mikrusie.
  </div>
  <div id="inspBody" class="hidden">
    <div class="aspect-video bg-black relative">
      <iframe id="player" class="absolute inset-0 w-full h-full" src="" title="YouTube"
        allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture" allowfullscreen referrerpolicy="strict-origin-when-cross-origin"></iframe>
    </div>
    <div class="p-4 space-y-4">
      <div>
        <div class="flex items-center gap-2 text-xs text-zinc-400 flex-wrap">
          <span id="iChannel" class="rounded-md bg-zinc-800/80 text-zinc-300 border border-zinc-700/80 px-2 py-0.5 font-medium"></span>
          <span id="iDate"></span>
          <a id="iLink" href="#" target="_blank" rel="noopener" class="ml-auto text-jaga-yellow hover:underline inline-flex items-center gap-1">Otwórz na YouTube ↗</a>
        </div>
        <h2 id="iTitle" class="mt-2 font-semibold leading-snug text-[15px]"></h2>
      </div>
      <div class="rounded-xl bg-ink-950 border border-zinc-800 p-3">
        <div id="iKeyBox" class="hidden mb-3">
          <div class="flex items-center justify-between mb-1.5">
            <span class="text-xs font-semibold text-zinc-300">Najważniejsze</span>
          </div>
          <ul id="iKeySentences" class="space-y-1.5 text-sm leading-relaxed text-zinc-200"></ul>
        </div>
        <div class="flex items-center justify-between mb-2 gap-2 flex-wrap">
          <span id="iTime" class="font-mono text-xs rounded-md bg-zinc-800/80 text-zinc-200 px-2 py-0.5"></span>
          <div class="flex items-center gap-1.5 flex-wrap">
            <span id="iCleanBadge" class="hidden text-[11px] text-jaga-yellow/90">✦ oczyszczony AI</span>
            <div id="iTextMode" class="hidden inline-flex rounded-lg border border-zinc-700 overflow-hidden text-[11px]">
              <button type="button" data-text-mode="cleaned" class="px-2 py-1 bg-zinc-800 text-zinc-100">Oczyszczony</button>
              <button type="button" data-text-mode="original" class="px-2 py-1 text-zinc-400 hover:text-zinc-200">Oryginał</button>
            </div>
            <button id="btnCopy" class="text-xs inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 hover:bg-zinc-800 px-2.5 py-1.5">
              <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/></svg>
              Kopiuj cytat + link
            </button>
          </div>
        </div>
        <p id="iText" class="text-sm leading-relaxed text-zinc-200 whitespace-pre-wrap max-h-64 overflow-y-auto"></p>
        <details id="iTechDetails" class="mt-3 group">
          <summary class="cursor-pointer text-xs text-zinc-400 hover:text-zinc-200 select-none">Szczegóły techniczne</summary>
          <div class="mt-2 space-y-2">
            <div id="iTerms" class="flex flex-wrap gap-1.5"></div>
            <p id="iReason" class="hidden text-xs text-zinc-400 whitespace-pre-wrap"></p>
            <p id="iCleanupReason" class="hidden text-xs text-zinc-400 whitespace-pre-wrap font-mono"></p>
            <div id="iCorrectionsWrap" class="hidden">
              <div class="text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Poprawki nazw</div>
              <ul id="iCorrections" class="text-xs text-zinc-300 space-y-0.5 font-mono"></ul>
            </div>
          </div>
        </details>
      </div>

      <div class="rounded-xl border border-zinc-800 bg-gradient-to-b from-ink-850 to-ink-950 p-3">
        <div class="flex items-center gap-2 mb-3">
          <svg class="w-4 h-4 text-jaga-yellow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4 8.12 15.88M14.47 14.48 20 20M8.12 8.12 12 12"/></svg>
          <div class="text-sm font-semibold">Wycinarka MP4 <span class="text-zinc-500 font-normal">(na Mikrusie)</span></div>
          <span id="durBadge" class="ml-auto whitespace-nowrap font-mono text-xs rounded-md px-2 py-0.5 bg-zinc-800 text-zinc-300"></span>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="block text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Od (HH:MM:SS)</label>
            <div class="flex items-center gap-1">
              <button data-nudge="start" data-d="-5" class="nudge shrink-0 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 w-9 h-9 text-xs">−5s</button>
              <input id="cutStart" inputmode="numeric" class="timein w-full min-w-0 rounded-lg bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-2 h-9 font-mono text-sm text-center">
              <button data-nudge="start" data-d="5" class="nudge shrink-0 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 w-9 h-9 text-xs">+5s</button>
            </div>
          </div>
          <div>
            <label class="block text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Do (HH:MM:SS)</label>
            <div class="flex items-center gap-1">
              <button data-nudge="end" data-d="-5" class="nudge shrink-0 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 w-9 h-9 text-xs">−5s</button>
              <input id="cutEnd" inputmode="numeric" class="timein w-full min-w-0 rounded-lg bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-2 h-9 font-mono text-sm text-center">
              <button data-nudge="end" data-d="5" class="nudge shrink-0 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 w-9 h-9 text-xs">+5s</button>
            </div>
          </div>
        </div>
        <div class="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-zinc-500">
          <button id="btnHitWindow" type="button" class="hover:text-zinc-200 underline decoration-dotted">±30 s wokół trafienia</button>
          <button id="btnResetCut" class="hover:text-zinc-200 underline decoration-dotted">Przywróć czasy segmentu</button>
          <button id="btnPreview" class="ml-auto hover:text-zinc-200 underline decoration-dotted">▶ Odtwórz od „Od”</button>
        </div>
        <div id="cutWarn" class="hidden mt-2 text-xs text-red-400"></div>
        <button id="btnCut" class="mt-3 w-full rounded-xl bg-jaga-yellow text-zinc-950 font-semibold py-2.5 text-sm hover:bg-yellow-300 disabled:opacity-60 disabled:cursor-not-allowed inline-flex items-center justify-center gap-2 shadow-lg shadow-yellow-500/10">
          <svg class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0 4-4m-4 4-4-4"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
          <span>Wytnij i pobierz MP4</span>
        </button>
        <button id="btnCutVertical" type="button" class="mt-2 w-full rounded-xl border border-zinc-600 hover:bg-zinc-800 text-zinc-100 font-medium py-2.5 text-sm disabled:opacity-60 disabled:cursor-not-allowed inline-flex items-center justify-center gap-2">
          <span>Pionowy z napisami</span>
          <span class="text-[10px] uppercase tracking-wide text-zinc-400">9:16</span>
        </button>
        <div id="cutProgress" class="hidden mt-2">
          <div class="h-1 rounded-full bg-zinc-800 overflow-hidden"><div class="h-full w-1/3 bg-jaga-yellow/80 animate-pulse rounded-full"></div></div>
          <div id="cutProgressLabel" class="mt-1.5 text-[11px] text-zinc-500 text-center">Klip w kolejce na Mikrusie…</div>
        </div>
        <div id="cutDownload" class="hidden mt-3"></div>
      </div>
    </div>
  </div>
</div>

<div id="drawer" class="lg:hidden fixed inset-0 z-40 hidden">
  <div id="drawerBg" class="absolute inset-0 bg-black/70"></div>
  <div class="absolute inset-x-0 bottom-0 max-h-[92vh] overflow-y-auto rounded-t-2xl bg-ink-950 border-t border-zinc-800 p-2">
    <div class="flex items-center justify-between px-2 py-1.5">
      <div class="w-10 h-1 rounded-full bg-zinc-700 mx-auto"></div>
      <button id="drawerClose" class="absolute right-3 top-2 rounded-lg border border-zinc-700 px-2 py-1 text-xs">Zamknij</button>
    </div>
    <div id="inspectorMobile"></div>
  </div>
</div>

<div id="modal" class="fixed inset-0 z-50 hidden">
  <div id="modalBg" class="absolute inset-0 bg-black/70 backdrop-blur-sm"></div>
  <div class="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 w-[calc(100%-2rem)] max-w-lg rounded-2xl border border-zinc-800 bg-ink-900 p-5 shadow-2xl">
    <div class="flex items-center justify-between mb-4">
      <h3 class="font-semibold">Ręczny klip z dowolnego linku YT</h3>
      <button id="modalClose" class="rounded-lg border border-zinc-700 px-2 py-1 text-xs hover:bg-zinc-800">✕</button>
    </div>
    <label class="block text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Link YouTube lub ID filmu</label>
    <input id="cUrl" placeholder="https://www.youtube.com/watch?v=…" class="w-full rounded-lg bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-3 py-2 text-sm">
    <div class="grid grid-cols-2 gap-3 mt-3">
      <div>
        <label class="block text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Od (HH:MM:SS)</label>
        <input id="cStart" value="00:00:00" inputmode="numeric" class="timein w-full rounded-lg bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-2 py-2 font-mono text-sm text-center">
      </div>
      <div>
        <label class="block text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Do (HH:MM:SS)</label>
        <input id="cEnd" value="00:00:30" inputmode="numeric" class="timein w-full rounded-lg bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-2 py-2 font-mono text-sm text-center">
      </div>
    </div>
    <div class="mt-2 flex items-center justify-between text-xs text-zinc-500">
      <span>Maks. 5 minut na klip.</span><span id="cDur" class="font-mono"></span>
    </div>
    <div id="cWarn" class="hidden mt-2 text-xs text-red-400"></div>
    <div class="mt-4 flex gap-2">
      <button id="cPreview" class="flex-1 rounded-xl border border-zinc-700 hover:bg-zinc-800 py-2.5 text-sm disabled:opacity-50">Pokaż w panelu</button>
      <button id="cCut" class="flex-1 rounded-xl bg-jaga-yellow text-zinc-950 font-semibold py-2.5 text-sm hover:bg-yellow-300 disabled:opacity-60 inline-flex items-center justify-center gap-2"><span>Wytnij i pobierz MP4</span></button>
    </div>
    <div id="cDownload" class="hidden mt-3"></div>
  </div>
</div>

<div id="verticalModal" class="fixed inset-0 z-50 hidden">
  <div id="verticalModalBg" class="absolute inset-0 bg-black/70 backdrop-blur-sm"></div>
  <div class="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 w-[calc(100%-2rem)] max-w-xl max-h-[90vh] overflow-y-auto rounded-2xl border border-zinc-800 bg-ink-900 p-5 shadow-2xl">
    <div class="flex items-center justify-between mb-3 gap-2">
      <h3 class="font-semibold">Pionowy klip 9:16 z napisami</h3>
      <button id="verticalModalClose" type="button" class="rounded-lg border border-zinc-700 px-2 py-1 text-xs hover:bg-zinc-800">✕</button>
    </div>
    <p id="verticalMeta" class="text-xs text-zinc-500 mb-3"></p>
    <label class="block text-[11px] uppercase tracking-wide text-zinc-500 mb-1">Tytuł na pasku (maks. 2 linie)</label>
    <textarea id="verticalTitle" rows="2" class="w-full rounded-lg bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/60 outline-none px-3 py-2 text-sm resize-y"></textarea>
    <div class="mt-4 flex items-center justify-between gap-2">
      <div class="text-[11px] uppercase tracking-wide text-zinc-500">Napisy (edytuj tekst, czasy stałe)</div>
      <div id="verticalCapSource" class="text-[11px] text-zinc-500"></div>
    </div>
    <div id="verticalCaptions" class="mt-2 space-y-2 max-h-[40vh] overflow-y-auto"></div>
    <div id="verticalWarn" class="hidden mt-2 text-xs text-red-400"></div>
    <div class="mt-4 flex gap-2">
      <button id="verticalCancel" type="button" class="flex-1 rounded-xl border border-zinc-700 hover:bg-zinc-800 py-2.5 text-sm">Anuluj</button>
      <button id="verticalRender" type="button" class="flex-1 rounded-xl bg-jaga-yellow text-zinc-950 font-semibold py-2.5 text-sm hover:bg-yellow-300 disabled:opacity-60">Renderuj</button>
    </div>
  </div>
</div>

<aside id="clipsDrawer" class="clips-drawer fixed inset-y-0 right-0 z-40 w-full max-w-md bg-ink-950 border-l border-zinc-800 shadow-2xl flex flex-col" aria-hidden="true">
  <div class="px-4 py-3 border-b border-zinc-800 flex items-center justify-between gap-2">
    <div>
      <div class="font-semibold text-sm">Kolejka i gotowe klipy MP4</div>
      <div class="text-[11px] text-zinc-500">Ostatnie 20 jobów · polling przy aktywnym wycinaniu</div>
    </div>
    <div class="flex items-center gap-2">
      <button id="clipsRefresh" type="button" class="text-xs rounded-lg border border-zinc-700 px-2.5 py-1.5 hover:bg-zinc-800">Odśwież</button>
      <button id="clipsClose" type="button" class="text-xs rounded-lg border border-zinc-700 px-2.5 py-1.5 hover:bg-zinc-800">Zamknij</button>
    </div>
  </div>
  <div id="clipsList" class="divide-y divide-zinc-800/80 flex-1 overflow-y-auto text-sm">
    <div class="px-4 py-6 text-center text-zinc-500 text-xs">Ładowanie kolejki klipów…</div>
  </div>
  <div class="px-4 py-2 border-t border-zinc-800 text-[11px] text-zinc-500">
    <button id="clipsToggleExpired" type="button" class="hover:text-zinc-200 underline decoration-dotted">pokaż wygasłe</button>
  </div>
</aside>

<div id="toasts" class="fixed bottom-4 left-1/2 -translate-x-1/2 z-[60] flex flex-col gap-2 items-center pointer-events-none"></div>

<script>
(() => {
  const el = (id) => document.getElementById(id);
  const MAX_CLIP = 300;
  const state = { q: '', channel: '', jaga: true, sort: 'newest', offset: 0, limit: 40, total: 0, items: [], selected: null, loading: false, source_kind: 'streams', video_id: '', tab: 'streams' };
  const streams = { q: '', channel: '', status: '', freshness: 'all', jagaOnly: false, offset: 0, limit: 40, total: 0, items: [], loading: false, selected: new Set() };
  /** @type {Map<string, 'queued'|'running'>} server-sourced active process_stream ids */
  const activeVideoStates = new Map();
  const MONTHS_PL = ['stycznia','lutego','marca','kwietnia','maja','czerwca','lipca','sierpnia','września','października','listopada','grudnia'];
  let jobsPollTimer = null;
  let streamsReloadTimer = null;
  let clipsPollTimer = null;
  const clipPreviewOpen = new Set();
  let clipsShowExpired = false;
  let clipsDrawerOpen = false;
  let lastClipStatuses = {};
  const clipsAutoOpenedReady = new Set();
  const clipsDismissedJobs = new Set();
  let latestClipItems = [];
  let watchStems = [];

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const pad = (n) => String(n).padStart(2, '0');
  const fmt = (sec) => { sec = Math.max(0, Math.floor(sec || 0)); return pad(Math.floor(sec / 3600)) + ':' + pad(Math.floor((sec % 3600) / 60)) + ':' + pad(sec % 60); };
  const POLISH_FOLD = {'ą':'a','ć':'c','ę':'e','ł':'l','ń':'n','ó':'o','ś':'s','ź':'z','ż':'z'};
  function foldPl(s) {
    return String(s || '').toLowerCase().replace(/[ąćęłńóśźż]/g, (c) => POLISH_FOLD[c] || c);
  }
  function isWordStart(folded, idx) {
    return idx <= 0 || !/[a-z]/.test(folded[idx - 1]);
  }
  function findAtWordStart(folded, needle, from) {
    let pos = from || 0;
    while (pos <= folded.length - needle.length) {
      const idx = folded.indexOf(needle, pos);
      if (idx < 0) return -1;
      if (isWordStart(folded, idx)) return idx;
      pos = idx + 1;
    }
    return -1;
  }
  function fmtClock(sec, forceHours) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    if (forceHours || h > 0) return pad(h) + ':' + pad(m) + ':' + pad(s);
    return pad(m) + ':' + pad(s);
  }
  function fmtDuration(sec) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    if (h > 0) return h + ':' + pad(m) + ':' + pad(s);
    return m + ':' + pad(s);
  }
  function fmtRangeLabel(a, b) {
    a = Math.max(0, Number(a) || 0); b = Math.max(a, Number(b) || a);
    const useH = a >= 3600 || b >= 3600;
    return fmtClock(a, useH) + '–' + fmtClock(b, useH) + ' (' + fmtDuration(b - a) + ')';
  }
  function termNeedles(term) {
    const needle = foldPl(term);
    if (needle.length < 2) return [];
    const out = [needle];
    if (needle.length >= 7) {
      for (const cut of [1, 2]) {
        const stem = needle.slice(0, -cut);
        if (stem.length >= 6) out.push(stem);
      }
    }
    for (const st of (watchStems || [])) {
      const fs = foldPl(st);
      if (fs.length < 6) continue;
      if (needle.startsWith(fs) || fs.startsWith(needle)) out.push(fs);
    }
    return out.filter((n, i, arr) => (n === needle || n.length >= 6) && arr.indexOf(n) === i);
  }
  function scoreBadge(score) {
    const n = Number(score) || 0;
    if (!n) return '';
    let cls = 'border-zinc-700/80 bg-zinc-900/60 text-zinc-500';
    if (n >= 8) cls = 'border-jaga-yellow/40 bg-jaga-yellow/10 text-yellow-200';
    else if (n >= 5) cls = 'border-zinc-600 bg-zinc-800/80 text-zinc-300';
    return '<span class="rounded-md border px-1.5 py-0.5 text-[11px] font-medium ' + cls + '" title="Trafność ' + esc(n) + '/10">★ ' + esc(n) + '</span>';
  }
  function matchChip(s) {
    const strong = s.strong_terms || [];
    const weak = s.weak_terms || [];
    if (strong.length) {
      const rest = strong.length - 1;
      const label = esc(strong[0]) + (rest > 0 ? (' · mocne +' + rest) : ' · mocne');
      return '<span class="rounded-md border border-jaga-yellow/35 bg-jaga-yellow/10 text-yellow-100 px-1.5 py-0.5 text-[11px] font-medium">' + label + '</span>';
    }
    if (weak.length) {
      return '<span class="rounded-md border border-zinc-700 bg-zinc-800/70 text-zinc-400 px-1.5 py-0.5 text-[11px]">słabe trafienie: ' + esc(weak[0]) + '</span>';
    }
    return '';
  }
  function highlightTerms(text, terms) {
    const raw = String(text || '');
    const termList = (terms || []).map((t) => String(t || '').trim()).filter((t) => foldPl(t).length >= 2);
    if (!raw || !termList.length) return esc(raw);
    const folded = foldPl(raw);
    const ranges = [];
    for (const term of termList) {
      for (const needle of termNeedles(term)) {
        let from = 0;
        while (true) {
          const idx = findAtWordStart(folded, needle, from);
          if (idx < 0) break;
          let end = idx + needle.length;
          while (end < folded.length && /[a-z]/.test(folded[end])) end++;
          ranges.push([idx, end]);
          from = idx + Math.max(1, needle.length);
        }
      }
    }
    if (!ranges.length) return esc(raw);
    ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
    const merged = [];
    for (const r of ranges) {
      const last = merged[merged.length - 1];
      if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
      else merged.push(r.slice());
    }
    let out = '', cursor = 0;
    for (const [a, b] of merged) {
      out += esc(raw.slice(cursor, a));
      out += '<mark class="hit">' + esc(raw.slice(a, b)) + '</mark>';
      cursor = b;
    }
    out += esc(raw.slice(cursor));
    return out;
  }
  function snippetAroundHit(text, terms, radius) {
    const raw = String(text || '');
    const termList = (terms || []).map((t) => String(t || '').trim()).filter((t) => foldPl(t).length >= 2);
    if (!raw) return '';
    if (!termList.length) return highlight(raw, state.q);
    const folded = foldPl(raw);
    let best = -1, bestEnd = -1;
    for (const term of termList) {
      for (const needle of termNeedles(term)) {
        const idx = findAtWordStart(folded, needle, 0);
        if (idx < 0) continue;
        let end = idx + needle.length;
        while (end < folded.length && /[a-z]/.test(folded[end])) end++;
        if (best < 0 || idx < best) { best = idx; bestEnd = end; }
        break;
      }
    }
    if (best < 0) {
      const head = raw.slice(0, Math.min(raw.length, (radius || 200) * 2));
      return highlight(head, state.q);
    }
    const r = radius || 200;
    let a = Math.max(0, best - r);
    let b = Math.min(raw.length, bestEnd + r);
    while (a > 0 && raw[a] && !/\s/.test(raw[a])) a--;
    while (b < raw.length && raw[b] && !/\s/.test(raw[b])) b++;
    const prefix = a > 0 ? '…' : '';
    const suffix = b < raw.length ? '…' : '';
    return prefix + highlightTerms(raw.slice(a, b), termList) + suffix;
  }
  function parseTime(str) {
    str = String(str || '').trim().replace(',', '.');
    if (!str) return NaN;
    if (/^\d+(\.\d+)?$/.test(str)) return parseFloat(str);
    const p = str.split(':').map((x) => x.trim());
    if (p.length < 2 || p.length > 3 || p.some((x) => !/^\d+(\.\d+)?$/.test(x))) return NaN;
    const nums = p.map(parseFloat);
    return p.length === 2 ? nums[0] * 60 + nums[1] : nums[0] * 3600 + nums[1] * 60 + nums[2];
  }
  function ytId(input) {
    input = String(input || '').trim();
    if (/^[A-Za-z0-9_-]{11}$/.test(input)) return input;
    try {
      const u = new URL(input.startsWith('http') ? input : 'https://' + input);
      const host = u.hostname.replace(/^www\.|^m\./, '');
      if (host === 'youtu.be') { const id = u.pathname.slice(1).split('/')[0]; return /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null; }
      if (host.endsWith('youtube.com') || host.endsWith('youtube-nocookie.com')) {
        const v = u.searchParams.get('v');
        if (v && /^[A-Za-z0-9_-]{11}$/.test(v)) return v;
        const m = u.pathname.match(/\/(live|shorts|embed|v)\/([A-Za-z0-9_-]{11})/);
        if (m) return m[2];
      }
    } catch (e) {}
    return null;
  }
  function highlight(text, q) {
    let out = esc(text);
    const tokens = q.split(/\s+/).filter((t) => t.length >= 2).slice(0, 6);
    for (const t of tokens) {
      const safe = esc(t).replace(/[.*+?^\${}()|[\]\\]/g, '\\$&');
      out = out.replace(new RegExp('(' + safe + ')', 'gi'), '<mark>$1</mark>');
    }
    return out;
  }
  function toast(msg, kind = 'ok', ms = 3200) {
    const t = document.createElement('div');
    t.className = 'toast pointer-events-auto rounded-xl border px-4 py-2.5 text-sm shadow-xl ' +
      (kind === 'err' ? 'bg-red-950/90 border-red-800 text-red-100' : 'bg-zinc-900/95 border-zinc-700 text-zinc-100');
    t.textContent = msg;
    el('toasts').appendChild(t);
    setTimeout(() => t.remove(), ms);
  }
  async function api(url, opts) {
    const r = await fetch(url, Object.assign({ credentials: 'same-origin' }, opts || {}));
    if (r.status === 401) { toast('Sesja wygasła — odśwież stronę i zaloguj się.', 'err'); throw new Error('401'); }
    return r;
  }

  // ---------- meta ----------
  function setTab(tab) {
    state.tab = tab;
    el('tabStreams').classList.toggle('hidden', tab !== 'streams');
    el('tabSegments').classList.toggle('hidden', tab !== 'segments');
    el('tabDigest').classList.toggle('hidden', tab !== 'digest');
    document.querySelectorAll('#mainTabs .tab-btn').forEach((b) => {
      const on = b.dataset.tab === tab;
      b.className = 'tab-btn px-3 py-1.5 rounded-lg ' + (on ? 'bg-zinc-800 text-jaga-yellow' : 'text-zinc-400 hover:text-zinc-200');
    });
    if (tab === 'streams') { stopDigestPoll(); loadStreams(); loadJobs(); startJobsPoll(); }
    else if (tab === 'digest') { stopJobsPoll(); loadDigest(); }
    else { stopDigestPoll(); stopJobsPoll(); loadMeta(); loadSegments(); }
  }
  function startJobsPoll() {
    stopJobsPoll();
    jobsPollTimer = setInterval(() => { if (state.tab === 'streams') loadJobs(true); }, 4000);
  }
  function stopJobsPoll() { if (jobsPollTimer) { clearInterval(jobsPollTimer); jobsPollTimer = null; } }

  // ---------- digest (Skrót) ----------
  const digestState = { date: null, payload: null, pollTimer: null, weekdayFmt: null };
  const WEEKDAYS_PL = ['poniedziałek', 'wtorek', 'środa', 'czwartek', 'piątek', 'sobota', 'niedziela'];
  function stopDigestPoll() {
    if (digestState.pollTimer) { clearInterval(digestState.pollTimer); digestState.pollTimer = null; }
  }
  function startDigestPoll() {
    stopDigestPoll();
    digestState.pollTimer = setInterval(() => {
      if (state.tab !== 'digest') return;
      const st = digestState.payload && digestState.payload.digest_active_state;
      if (st === 'queued' || st === 'running') loadDigest(digestState.date, { quiet: true });
      else stopDigestPoll();
    }, 2500);
  }
  function formatDigestDayTitle(iso) {
    if (!iso) return 'Skrót';
    const parts = iso.split('-').map(Number);
    const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    const wd = WEEKDAYS_PL[(d.getUTCDay() + 6) % 7];
    const dd = String(parts[2]).padStart(2, '0');
    const mm = String(parts[1]).padStart(2, '0');
    return wd + ', ' + dd + '.' + mm + '.' + parts[0];
  }
  function digestSentenceHtml(s) {
    const text = s.text || '';
    const hitTerms = (s.matched_terms && s.matched_terms.length)
      ? s.matched_terms
      : (watchStems.length ? watchStems : ['Jagiellonia', 'Jaga']);
    const uncleaned = s.uncleaned ? '<span class="ml-1 text-[10px] uppercase tracking-wide text-amber-400/90">nieoczyszczony</span>' : '';
    const ch = '<span class="shrink-0 rounded-md bg-zinc-800/80 text-zinc-300 px-1.5 py-0.5 text-[11px]">' + esc(s.channel_name || '') + '</span>';
    const yt = s.youtube_url
      ? '<a class="shrink-0 text-[11px] text-jaga-yellow hover:underline" href="' + esc(s.youtube_url) + '" target="_blank" rel="noopener" data-digest-yt="1">YouTube</a>'
      : '';
    return '<button type="button" data-digest-seg="' + esc(String(s.segment_id)) + '" data-digest-vid="' + esc(s.video_id || '') + '" class="w-full text-left rounded-xl border border-zinc-800/80 hover:border-zinc-600 bg-ink-950/40 px-3 py-2.5 space-y-1.5">' +
      '<div class="text-sm leading-relaxed text-zinc-100">' + highlightTerms(text, hitTerms) + uncleaned + '</div>' +
      '<div class="flex flex-wrap items-center gap-2">' + ch + yt + '</div>' +
    '</button>';
  }
  function renderDigestTopics(topics) {
    if (!topics || !topics.length) return '';
    return topics.map((t) => {
      const sents = (t.sentences || []).map(digestSentenceHtml).join('');
      return '<section class="space-y-2">' +
        '<h3 class="text-base font-semibold text-zinc-100 tracking-tight">' + esc(t.title || 'Temat') + '</h3>' +
        '<div class="space-y-2">' + sents + '</div>' +
      '</section>';
    }).join('');
  }
  function digestPlainText(payload) {
    const d = payload && payload.digest;
    if (!d) return '';
    const c = d.content || {};
    const lines = [];
    lines.push('Co mówiono o Jadze — ' + formatDigestDayTitle(d.digest_date));
    lines.push((d.materials_count || 0) + ' materiałów · ' + (c.sentence_count || 0) + ' zdań');
    lines.push('');
    (c.topics || []).forEach((t) => {
      lines.push(t.title || 'Temat');
      (t.sentences || []).forEach((s) => {
        lines.push('- ' + (s.text || '') + (s.uncleaned ? ' [nieoczyszczony]' : ''));
        if (s.channel_name) lines.push('  ' + s.channel_name);
        if (s.youtube_url) lines.push('  ' + s.youtube_url);
      });
      lines.push('');
    });
    if ((c.late_topics || []).length) {
      lines.push(c.late_section_title || 'Dopisane');
      (c.late_topics || []).forEach((t) => {
        lines.push(t.title || 'Temat');
        (t.sentences || []).forEach((s) => {
          lines.push('- ' + (s.text || ''));
          if (s.youtube_url) lines.push('  ' + s.youtube_url);
        });
        lines.push('');
      });
    }
    return lines.join('\\n').trim();
  }
  function renderDigest() {
    const p = digestState.payload || {};
    const cfg = p.config || {};
    const dig = p.digest;
    const runTime = cfg.run_time || '—';
    const minM = cfg.min_materials != null ? cfg.min_materials : 3;
    const today = cfg.today;
    const req = p.requested_date || (dig && dig.digest_date) || digestState.date || today;
    digestState.date = req || null;
    const banner = el('digestBanner');
    const statusEl = el('digestStatus');
    const body = el('digestBody');
    const genBtn = el('digestGenerate');
    const copyBtn = el('digestCopy');
    const prevBtn = el('digestPrev');
    const nextBtn = el('digestNext');

    el('digestTitle').textContent = formatDigestDayTitle(req);
    const active = p.digest_active_state;
    const busy = active === 'queued' || active === 'running';
    genBtn.disabled = busy;
    genBtn.textContent = busy
      ? (active === 'queued' ? 'W kolejce…' : 'Przetwarzanie…')
      : 'Wygeneruj teraz';
    genBtn.classList.toggle('opacity-60', busy);
    const isToday = req && today && req === today;
    genBtn.classList.toggle('hidden', !isToday);
    copyBtn.disabled = !(dig && (dig.status === 'ok' || dig.status === 'ok_fallback'));
    prevBtn.disabled = !(p.neighbours && p.neighbours.prev);
    nextBtn.disabled = !(p.neighbours && p.neighbours.next);
    prevBtn.dataset.date = (p.neighbours && p.neighbours.prev) || '';
    nextBtn.dataset.date = (p.neighbours && p.neighbours.next) || '';

    banner.classList.add('hidden');
    banner.innerHTML = '';
    statusEl.classList.add('hidden');
    statusEl.textContent = '';

    if (isToday && p.before_run_today && !dig) {
      const yLink = p.neighbours && p.neighbours.prev
        ? ' <button type="button" data-digest-goto="' + esc(p.neighbours.prev) + '" class="underline decoration-dotted text-jaga-yellow">Zobacz wczorajszy</button>'
        : '';
      banner.classList.remove('hidden');
      banner.innerHTML = 'Dzisiejszy skrót pojawi się o ' + esc(runTime) +
        ' (materiały do tej pory: ' + esc(String(p.materials_today != null ? p.materials_today : 0)) + ').' + yLink;
      el('digestMeta').textContent = '';
      body.innerHTML = '<div class="rounded-2xl border border-dashed border-zinc-800 p-8 text-center text-sm text-zinc-500">Skrót jeszcze nie wygenerowany.</div>';
      return;
    }

    if (!dig) {
      el('digestMeta').textContent = '';
      body.innerHTML = '<div class="rounded-2xl border border-dashed border-zinc-800 p-8 text-center text-sm text-zinc-500">Brak skrótu dla tego dnia.</div>';
      return;
    }

    const c = dig.content || {};
    const sentN = c.sentence_count != null ? c.sentence_count : 0;
    el('digestMeta').textContent = (dig.materials_count || 0) + ' materiałów · ' + sentN + ' zdań';

    if (dig.status === 'ok_fallback') {
      statusEl.classList.remove('hidden');
      statusEl.textContent = 'pogrupowano bez AI';
    }

    if (dig.status === 'insufficient') {
      const msg = (c.message || ((dig.materials_count || 0) + '/' + minM));
      let html = '<p class="text-sm text-zinc-300">Za mało materiałów (' + esc(String(msg)) + ').</p>';
      const mats = c.materials || [];
      if (mats.length) {
        html += '<ul class="mt-3 space-y-1 text-sm text-zinc-400">' + mats.map((m) =>
          '<li>' + esc(m.channel_name || '') + ' — ' + esc(m.title || m.video_id || '') + '</li>'
        ).join('') + '</ul>';
      }
      if ((c.late_topics || []).length) {
        html += '<section class="space-y-3 mt-6 pt-4 border-t border-zinc-800">' +
          '<h3 class="text-sm font-medium text-zinc-300">' + esc(c.late_section_title || ('Dopisane po ' + runTime + ' (wczoraj)')) + '</h3>' +
          renderDigestTopics(c.late_topics) +
        '</section>';
      }
      body.innerHTML = html;
      return;
    }

    if (dig.status === 'error') {
      body.innerHTML = '<div class="text-sm text-red-300">Błąd generowania skrótu.</div>';
      return;
    }

    let html = renderDigestTopics(c.topics || []);
    if ((c.late_topics || []).length) {
      html += '<section class="space-y-3 pt-2 border-t border-zinc-800">' +
        '<h3 class="text-sm font-medium text-zinc-300">' + esc(c.late_section_title || ('Dopisane po ' + runTime + ' (wczoraj)')) + '</h3>' +
        renderDigestTopics(c.late_topics) +
      '</section>';
    }
    body.innerHTML = html || '<div class="text-sm text-zinc-500">Brak zdań w skrócie.</div>';
  }
  async function loadDigest(dateIso, opts) {
    const quiet = opts && opts.quiet;
    try {
      const q = dateIso ? ('?date=' + encodeURIComponent(dateIso)) : '';
      const r = await api('/api/digest' + q);
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || 'Błąd');
      digestState.payload = d;
      if (!dateIso && d.digest) digestState.date = d.digest.digest_date;
      else if (dateIso) digestState.date = dateIso;
      else if (d.requested_date) digestState.date = d.requested_date;
      else if (d.config && d.config.today) digestState.date = d.config.today;
      renderDigest();
      const st = d.digest_active_state;
      if (st === 'queued' || st === 'running') startDigestPoll();
      else stopDigestPoll();
    } catch (e) {
      if (!quiet) toast(e.message || 'Błąd skrótu', 'err');
      el('digestBody').innerHTML = '<div class="text-sm text-red-300">Błąd: ' + esc(e.message || '') + '</div>';
    }
  }
  async function openDigestSegment(segmentId, videoId) {
    state.jaga = true;
    state.video_id = videoId || '';
    state.channel = '';
    state.q = '';
    if (videoId) {
      el('segVideoFilter').classList.remove('hidden');
      el('segVideoFilterLabel').textContent = videoId;
    } else {
      el('segVideoFilter').classList.add('hidden');
    }
    renderToggle();
    state.tab = 'segments';
    el('tabStreams').classList.add('hidden');
    el('tabDigest').classList.add('hidden');
    el('tabSegments').classList.remove('hidden');
    document.querySelectorAll('#mainTabs .tab-btn').forEach((b) => {
      const on = b.dataset.tab === 'segments';
      b.className = 'tab-btn px-3 py-1.5 rounded-lg ' + (on ? 'bg-zinc-800 text-jaga-yellow' : 'text-zinc-400 hover:text-zinc-200');
    });
    stopDigestPoll();
    stopJobsPoll();
    loadMeta();
    await loadSegments(false);
    const sid = Number(segmentId);
    let found = state.items.find((x) => x.segment_id === sid);
    while (!found && el('more') && !el('more').classList.contains('hidden')) {
      await loadSegments(true);
      found = state.items.find((x) => x.segment_id === sid);
    }
    if (found) selectSegment(found);
    else toast('Nie znaleziono segmentu #' + segmentId, 'err');
  }

  async function loadMeta() {
    try {
      const r = await api('/api/meta');
      const m = await r.json();
      if (!r.ok) throw new Error(m.error || 'Błąd');
      watchStems = Array.isArray(m.watch_stems) ? m.watch_stems : [];
      const stat = (label, val, attrs) => '<div class="whitespace-nowrap text-xs text-zinc-400' + (attrs ? ' ' + attrs : '') + '"><span>' + label + ':</span> <span class="text-zinc-200 tabular-nums">' + esc(val) + '</span></div>';
      const html = stat('Streamy', m.total_streams || m.total_videos) +
        '<button type="button" data-goto-jaga-segments class="whitespace-nowrap text-xs text-zinc-400 hover:text-jaga-yellow underline decoration-dotted underline-offset-2">Segmenty o Jadze: <span class="text-zinc-200 tabular-nums">' + esc(m.total_jaga_segments) + '</span></button>' +
        stat('Ostatni stream', m.latest_upload_date_fmt || '—');
      el('stats').innerHTML = html; el('statsMobile').innerHTML = html;
      const chips = ['<button class="chip shrink-0 rounded-full border border-zinc-800 bg-ink-950 px-3 py-1 text-xs ' + (state.channel === '' ? 'on' : 'text-zinc-400') + '" data-ch="">Wszystkie kanały</button>'];
      for (const c of m.channels) {
        const n = state.jaga ? c.jaga_segments : c.segments;
        chips.push('<button class="chip shrink-0 rounded-full border border-zinc-800 bg-ink-950 px-3 py-1 text-xs ' + (state.channel === c.channel_name ? 'on' : 'text-zinc-400') + ' hover:text-zinc-100" data-ch="' + esc(c.channel_name) + '">' + esc(c.channel_name) + ' <span class="text-zinc-400">' + n + '</span></button>');
      }
      el('channels').innerHTML = chips.join('');
      const schips = ['<button class="chip shrink-0 rounded-full border border-zinc-800 bg-ink-950 px-3 py-1 text-xs ' + (streams.channel === '' ? 'on' : 'text-zinc-400') + '" data-sch="">Wszystkie kanały</button>'];
      for (const c of (m.stream_channels || [])) {
        schips.push('<button class="chip shrink-0 rounded-full border border-zinc-800 bg-ink-950 px-3 py-1 text-xs ' + (streams.channel === c.channel_name ? 'on' : 'text-zinc-400') + ' hover:text-zinc-100" data-sch="' + esc(c.channel_name) + '">' + esc(c.channel_name) + ' <span class="text-zinc-400">' + c.streams + '</span></button>');
      }
      el('streamChannels').innerHTML = schips.join('');
      renderJagaOnly();
    } catch (e) {
      el('resultInfo').textContent = 'Nie udało się wczytać statystyk: ' + e.message;
    }
  }

  function archiveBadge(isArchive) {
    return isArchive ? '<span class="rounded-md border border-zinc-500/60 bg-zinc-800/80 text-zinc-300 px-1.5 py-0.5 text-[11px] font-semibold tracking-wide">[ARCHIWUM]</span>' : '';
  }
  function channelBadge(name) {
    return '<span class="rounded-md bg-zinc-800/80 text-zinc-300 border border-zinc-700/80 px-2 py-0.5 text-xs font-medium">' + esc(name) + '</span>';
  }
  function dateLabel(s) {
    const d = s.upload_date_fmt || '';
    const rel = s.upload_date_relative || '';
    if (!d && !rel) return 'brak daty';
    return d + (rel ? ' · ' + rel : '');
  }
  function renderFreshness() {
    document.querySelectorAll('#freshnessToggle button').forEach((b) => {
      const on = b.dataset.fresh === streams.freshness;
      b.className = 'px-3 py-1.5 rounded-lg ' + (on ? 'bg-zinc-800 text-jaga-yellow' : 'text-zinc-400 hover:text-zinc-200');
    });
  }
  function renderJagaOnly() {
    const b = el('streamJagaOnly');
    if (!b) return;
    b.className = 'rounded-xl border px-3 py-2 text-xs font-medium ' +
      (streams.jagaOnly ? 'border-jaga-yellow/50 bg-jaga-yellow/10 text-jaga-yellow' : 'border-zinc-800 bg-ink-950 text-zinc-400 hover:text-zinc-200');
  }
  function warsawTodayYmd() {
    try {
      return new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Warsaw', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date()).replace(/-/g, '');
    } catch (e) {
      const d = new Date();
      return String(d.getFullYear()) + String(d.getMonth() + 1).padStart(2, '0') + String(d.getDate()).padStart(2, '0');
    }
  }
  function streamDayKey(s) {
    const u = String(s.upload_date || '').trim();
    if (/^\d{8}$/.test(u)) return u;
    return 'unknown';
  }
  function streamDayLabel(dayKey, todayKey) {
    if (!dayKey || dayKey === 'unknown') return 'Bez daty';
    const y = Number(dayKey.slice(0, 4)), m = Number(dayKey.slice(4, 6)), d = Number(dayKey.slice(6, 8));
    if (dayKey === todayKey) return 'Dziś';
    const yDate = new Date(Date.UTC(y, m - 1, d));
    const tDate = new Date(Date.UTC(Number(todayKey.slice(0, 4)), Number(todayKey.slice(4, 6)) - 1, Number(todayKey.slice(6, 8))));
    const diff = Math.round((tDate - yDate) / 86400000);
    if (diff === 1) return 'Wczoraj';
    const month = MONTHS_PL[m - 1] || String(m);
    const yearNow = Number(todayKey.slice(0, 4));
    return d + ' ' + month + (y !== yearNow ? (' ' + y) : '');
  }
  function pluralStreamy(n) {
    const abs = Math.abs(n);
    if (abs === 1) return '1 stream';
    const mod10 = abs % 10, mod100 = abs % 100;
    if (mod10 >= 2 && mod10 <= 4 && !(mod100 >= 12 && mod100 <= 14)) return abs + ' streamy';
    return abs + ' streamów';
  }
  function groupStreamsByDay(items) {
    const todayKey = warsawTodayYmd();
    const order = [];
    const map = new Map();
    for (const s of items) {
      const key = streamDayKey(s);
      if (!map.has(key)) {
        map.set(key, []);
        order.push(key);
      }
      map.get(key).push(s);
    }
    return order.map((key) => {
      const groupItems = map.get(key) || [];
      const jagaCount = groupItems.filter((x) => (Number(x.jaga_segments) || 0) > 0).length;
      return {
        key,
        label: streamDayLabel(key, todayKey),
        items: groupItems,
        count: groupItems.length,
        jagaCount
      };
    });
  }
  function isDeferredTranscript(ts) {
    const t = String(ts || '');
    if (!t) return false;
    if (t.includes('deferred')) return true;
    return t === 'waiting_for_post_live_captions' || t === 'post_live_captions_not_visible_to_ytdlp' || t === 'only_live_chat_or_subtitles_not_ready';
  }
  function streamActiveState(s) {
    if (!s) return null;
    const fromPoll = activeVideoStates.get(s.video_id);
    if (fromPoll === 'queued' || fromPoll === 'running') return fromPoll;
    if (s.active_state === 'queued' || s.active_state === 'running') return s.active_state;
    return null;
  }
  function isStreamProcessing(s) {
    return streamActiveState(s) != null;
  }
  function isStreamProcessed(s) {
    const n = Number(s.total_segments) || 0;
    if (n > 0) return true;
    return s.pipeline_status === 'segmented';
  }
  function isStreamUnprocessed(s) {
    if (isStreamProcessing(s)) return false;
    if (s.pipeline_status === 'failed') return false;
    if (isDeferredTranscript(s.transcript_status)) return false;
    if (s.transcript_status === 'no_transcript' || s.pipeline_status === 'no_subtitles') return false;
    return !isStreamProcessed(s);
  }
  function mapStreamUiStatus(s) {
    const diag = s.skip_reason || s.subtitle_diagnostic || '';
    const active = streamActiveState(s);
    if (active === 'queued') {
      return { kind: 'queued', label: 'W kolejce', title: diag || 'Oczekuje w kolejce workflow', html:
        '<span class="rounded-md border border-zinc-600 bg-zinc-900 text-zinc-300 px-1.5 py-0.5 text-xs font-medium">W kolejce</span>' };
    }
    if (active === 'running') {
      return { kind: 'processing', label: 'Przetwarzanie…', title: diag || 'Job workflow w toku', html:
        '<span class="inline-flex items-center gap-1.5 rounded-md border border-jaga-yellow/40 bg-jaga-yellow/10 text-yellow-100 px-1.5 py-0.5 text-xs font-medium">' +
        '<svg class="w-3 h-3 spin" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2v4M12 18v4M4.9 4.9l2.8 2.8M16.3 16.3l2.8 2.8M2 12h4M18 12h4M4.9 19.1l2.8-2.8M16.3 7.7l2.8-2.8"/></svg>Przetwarzanie…</span>' };
    }
    if (s.pipeline_status === 'failed') {
      return { kind: 'error', label: 'Błąd', title: diag || 'Błąd przetwarzania', html:
        '<span class="rounded-md border border-red-700/70 bg-red-950/40 text-red-300 px-1.5 py-0.5 text-xs font-medium" title="' + esc(diag || 'Błąd') + '">Błąd</span>' };
    }
    if (s.transcript_status === 'no_transcript' || s.pipeline_status === 'no_subtitles') {
      return { kind: 'no_subs', label: 'Brak napisów', title: diag || 'Brak napisów', html:
        '<span class="rounded-md border border-zinc-700 bg-zinc-900/80 text-zinc-400 px-1.5 py-0.5 text-xs font-medium" title="' + esc(diag || 'Brak napisów') + '">Brak napisów</span>' };
    }
    if (isDeferredTranscript(s.transcript_status)) {
      return { kind: 'deferred', label: 'Czeka na napisy', title: diag || String(s.transcript_status || ''), html:
        '<span class="rounded-md border border-zinc-600 bg-zinc-900 text-zinc-300 px-1.5 py-0.5 text-xs font-medium" title="' + esc(diag || s.transcript_status || '') + '">Czeka na napisy</span>' };
    }
    if (isStreamProcessed(s)) {
      const jn = Number(s.jaga_segments) || 0;
      const tot = Number(s.total_segments) || 0;
      const tip = 'Segmentów łącznie: ' + tot;
      if (jn > 0) {
        return { kind: 'processed_jaga', label: jn + ' o Jadze', title: tip, html:
          '<span class="rounded-md border border-jaga-yellow/45 bg-jaga-yellow/15 text-yellow-100 px-1.5 py-0.5 text-xs font-semibold tabular-nums" title="' + esc(tip) + '">' + jn + ' o Jadze</span>' };
      }
      return { kind: 'processed_zero', label: '0 o Jadze', title: tip, html:
        '<span class="rounded-md border border-zinc-700 bg-zinc-900 text-zinc-400 px-1.5 py-0.5 text-xs tabular-nums" title="' + esc(tip) + '">0 o Jadze</span>' };
    }
    return { kind: 'unprocessed', label: 'Nieprzetworzony', title: diag || 'Brak segmentów i aktywnego joba', html:
      '<span class="rounded-md border border-zinc-700 bg-zinc-900/80 text-zinc-400 px-1.5 py-0.5 text-xs font-medium">Nieprzetworzony</span>' };
  }
  function streamThumb(s) {
    const src = 'https://i.ytimg.com/vi/' + encodeURIComponent(s.video_id) + '/mqdefault.jpg';
    return '<a href="' + esc(s.url) + '" target="_blank" rel="noopener" class="block shrink-0" title="Otwórz na YouTube">' +
      '<img class="stream-thumb" src="' + esc(src) + '" width="120" height="68" loading="lazy" alt="" ' +
      'onerror="this.onerror=null;this.removeAttribute(\'src\');this.classList.add(\'bg-zinc-800\');">' +
      '</a>';
  }
  function streamRow(s) {
    const ui = mapStreamUiStatus(s);
    const diag = s.skip_reason || s.subtitle_diagnostic || '';
    const tip = [s.video_id, s.live_status ? ('live_status=' + s.live_status) : ''].filter(Boolean).join(' · ');
    const checked = streams.selected.has(s.video_id) ? ' checked' : '';
    const processed = isStreamProcessed(s) && !isStreamProcessing(s);
    const actions = processed
      ? ('<button data-show-seg="' + esc(s.video_id) + '" data-title="' + esc(s.title) + '" class="rounded-lg border border-zinc-600 hover:bg-zinc-800 px-2.5 py-1.5 text-xs font-medium whitespace-nowrap">Pokaż segmenty</button>' +
         '<div class="stream-menu">' +
           '<button type="button" data-menu-toggle class="rounded-lg border border-zinc-700 hover:bg-zinc-800 w-8 h-8 text-xs" aria-label="Więcej">⋯</button>' +
           '<div class="stream-menu-panel">' +
             '<button type="button" data-cleanup="' + esc(s.video_id) + '" class="w-full text-left rounded-lg px-3 py-2 text-xs hover:bg-zinc-800">Oczyść tekst AI</button>' +
             '<button type="button" data-process="' + esc(s.video_id) + '" class="w-full text-left rounded-lg px-3 py-2 text-xs hover:bg-zinc-800">Przetwórz ponownie</button>' +
             '<a href="' + esc(s.url) + '" target="_blank" rel="noopener" class="block rounded-lg px-3 py-2 text-xs hover:bg-zinc-800 text-jaga-yellow">YouTube ↗</a>' +
           '</div></div>')
      : ('<button data-process="' + esc(s.video_id) + '" class="rounded-lg border border-zinc-600 hover:bg-zinc-800 px-2.5 py-1.5 text-xs font-medium whitespace-nowrap">Przetwórz</button>' +
         '<button data-show-seg="' + esc(s.video_id) + '" data-title="' + esc(s.title) + '" class="rounded-lg border border-zinc-700 hover:bg-zinc-800 px-2.5 py-1.5 text-xs whitespace-nowrap">Pokaż segmenty</button>');
    return '<article class="stream-row rounded-xl border border-zinc-800/90 bg-ink-900/60 px-2 py-1.5 sm:px-2.5 sm:py-2" data-video-id="' + esc(s.video_id) + '" title="' + esc(tip) + '">' +
      '<div class="flex items-start gap-2 sm:gap-2.5">' +
        '<input type="checkbox" class="stream-check mt-6 sm:mt-7 accent-yellow-400 shrink-0" data-check="' + esc(s.video_id) + '"' + checked + '>' +
        streamThumb(s) +
        '<div class="min-w-0 flex-1 flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-2.5">' +
          '<div class="min-w-0 flex-1">' +
            '<div class="flex flex-wrap items-center gap-1.5 mb-0.5">' + channelBadge(s.channel_name) + archiveBadge(s.is_archive) +
              (diag ? '<span class="text-amber-300/90 text-xs cursor-help" title="' + esc(diag) + '">⚠</span>' : '') +
            '</div>' +
            '<div class="text-sm font-medium text-zinc-100 clamp2 leading-snug">' + esc(s.title) + '</div>' +
          '</div>' +
          '<div class="flex flex-wrap items-center gap-1.5 sm:gap-2 sm:shrink-0">' +
            (s.duration_fmt ? '<span class="font-mono text-xs text-zinc-400 tabular-nums">' + esc(s.duration_fmt) + '</span>' : '') +
            ui.html +
            '<div class="flex items-center gap-1.5">' + actions + '</div>' +
          '</div>' +
        '</div>' +
      '</div></article>';
  }
  function dayGroupHeader(group) {
    const unprocessed = group.items.filter(isStreamUnprocessed);
    return '<div class="flex flex-wrap items-center gap-2 px-1 pt-1">' +
      '<div class="text-sm font-semibold text-zinc-200">' + esc(group.label) +
        ' <span class="font-normal text-zinc-400">· ' + esc(pluralStreamy(group.count)) +
        ' · ' + esc(group.jagaCount) + ' z Jagą</span></div>' +
      (unprocessed.length
        ? '<button type="button" data-select-day="' + esc(group.key) + '" class="text-xs text-zinc-400 hover:text-zinc-200 underline decoration-dotted">zaznacz wszystkie nieprzetworzone</button>'
        : '') +
      '</div>';
  }
  function renderStreamList() {
    if (!streams.items.length) {
      el('streamList').innerHTML = '<div class="rounded-2xl border border-dashed border-zinc-800 p-10 text-center text-sm text-zinc-400">Brak streamów dla tych filtrów.</div>';
      updateBulkBar();
      return;
    }
    const groups = groupStreamsByDay(streams.items);
    el('streamList').innerHTML = groups.map((g) =>
      '<section class="space-y-1.5" data-day-group="' + esc(g.key) + '">' + dayGroupHeader(g) + g.items.map(streamRow).join('') + '</section>'
    ).join('');
    updateBulkBar();
  }
  function updateBulkBar() {
    const n = streams.selected.size;
    const bar = el('bulkBar');
    if (!bar) return;
    bar.classList.toggle('show', n > 0);
    el('bulkCount').textContent = 'Zaznaczono ' + n;
  }
  function applyActiveStatesToItems() {
    for (const s of streams.items) {
      const st = activeVideoStates.get(s.video_id) || null;
      s.active_state = st;
      s.has_active_job = st != null;
    }
  }
  async function loadStreams(append = false, opts = {}) {
    if (streams.loading) return;
    const preserve = !!opts.preserve;
    const prevSelected = preserve ? new Set(streams.selected) : null;
    const scrollY = preserve ? window.scrollY : null;
    streams.loading = true;
    if (!append) {
      streams.offset = 0;
      if (!preserve) streams.selected.clear();
      if (!preserve) {
        el('streamList').innerHTML = '<div class="space-y-2">' + [1,2,3,4,5].map(() => '<div class="h-[76px] rounded-xl border border-zinc-800 bg-ink-900 animate-pulse"></div>').join('') + '</div>';
      }
    }
    const fetchLimit = append ? streams.limit : Math.max(streams.limit, streams.items.length || streams.limit);
    const p = new URLSearchParams({
      q: streams.q, channel: streams.channel, status: streams.status,
      freshness: streams.freshness || 'all', jaga_only: streams.jagaOnly ? 'true' : 'false',
      limit: fetchLimit, offset: append ? streams.offset : 0
    });
    try {
      const r = await api('/api/streams?' + p);
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || 'Błąd');
      streams.total = d.total;
      streams.items = append ? streams.items.concat(d.items) : d.items;
      streams.offset = streams.items.length;
      for (const s of streams.items) {
        if (s.active_state === 'queued' || s.active_state === 'running') {
          activeVideoStates.set(s.video_id, s.active_state);
        } else if (!activeVideoStates.has(s.video_id)) {
          s.active_state = null;
          s.has_active_job = false;
        }
      }
      applyActiveStatesToItems();
      if (preserve && prevSelected) {
        streams.selected = new Set([...prevSelected].filter((id) => streams.items.some((s) => s.video_id === id)));
      }
      renderStreamList();
      el('streamResultInfo').textContent = 'Pokazano ' + streams.items.length + ' z ' + d.total + ' streamów';
      el('streamMore').classList.toggle('hidden', !d.has_more);
      if (preserve && scrollY != null) window.scrollTo(0, scrollY);
    } catch (e) {
      if (!preserve) {
        el('streamList').innerHTML = '<div class="rounded-2xl border border-red-900/60 bg-red-950/30 p-6 text-sm text-red-200">Błąd: ' + esc(e.message) + '</div>';
      }
    } finally { streams.loading = false; }
  }
  function scheduleStreamsReload() {
    if (streamsReloadTimer) clearTimeout(streamsReloadTimer);
    streamsReloadTimer = setTimeout(() => {
      streamsReloadTimer = null;
      if (state.tab === 'streams') loadStreams(false, { preserve: true });
    }, 350);
  }
  async function loadJobs(silent) {
    try {
      const r = await api('/api/workflow/jobs?limit=40');
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || 'Błąd');
      el('workflowBadge').textContent = 'Kolejka: ' + (d.queue_size || 0) + ' · running: ' + (d.running || 0);
      const prev = new Map(activeVideoStates);
      const next = new Map();
      for (const entry of (d.active_video_ids || [])) {
        const vid = entry && entry.video_id;
        const st = entry && entry.state;
        if (vid && (st === 'queued' || st === 'running')) next.set(vid, st);
      }
      let changed = prev.size !== next.size;
      if (!changed) {
        for (const [k, v] of next) {
          if (prev.get(k) !== v) { changed = true; break; }
        }
      }
      const finished = [];
      for (const id of prev.keys()) {
        if (!next.has(id)) finished.push(id);
      }
      activeVideoStates.clear();
      for (const [k, v] of next) activeVideoStates.set(k, v);
      applyActiveStatesToItems();
      if (finished.length && state.tab === 'streams') scheduleStreamsReload();
      else if (changed && state.tab === 'streams' && streams.items.length) renderStreamList();
      if (!d.items.length) {
        el('jobsList').innerHTML = '<div class="p-6 text-xs text-zinc-400 text-center">Brak zadań — uruchom skan lub przetwarzanie.</div>';
        return;
      }
      el('jobsList').innerHTML = d.items.map((j) => {
        const st = j.status === 'running' ? 'text-jaga-yellow' : (j.status === 'success' ? 'text-emerald-400' : (j.status === 'error' ? 'text-red-400' : 'text-zinc-400'));
        const preview = (j.stderr_preview || j.stdout_preview || '').slice(0, 280);
        return '<div class="px-4 py-3">' +
          '<div class="flex flex-wrap items-center gap-2 text-xs">' +
            '<span class="font-mono text-zinc-400">#' + j.job_id + '</span>' +
            '<span class="rounded-md bg-zinc-800 px-1.5 py-0.5">' + esc(j.step) + '</span>' +
            '<span class="font-medium ' + st + '">' + esc(j.status) + '</span>' +
            '<span class="text-zinc-400 truncate">' + esc(j.video_id) + '</span>' +
            '<span class="ml-auto text-zinc-400">' + esc((j.finished_at || j.started_at || '').replace('T', ' ').slice(0, 19)) + '</span>' +
          '</div>' +
          (preview ? '<pre class="mt-1.5 text-xs text-zinc-400 whitespace-pre-wrap break-words max-h-20 overflow-hidden">' + esc(preview) + '</pre>' : '') +
        '</div>';
      }).join('');
    } catch (e) {
      if (!silent) el('jobsList').innerHTML = '<div class="p-4 text-xs text-red-300">Błąd logów: ' + esc(e.message) + '</div>';
    }
  }
  async function queueWorkflow(url, body) {
    const r = await api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : '{}' });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('Błąd ' + r.status));
    toast(j.message || 'Dodano do kolejki.');
    loadJobs();
    startJobsPoll();
  }

  // ---------- list ----------
  function renderToggle() {
    document.querySelectorAll('#jagaToggle button').forEach((b) => {
      const on = (b.dataset.jaga === '1') === state.jaga;
      b.className = 'px-3 py-1.5 rounded-lg ' + (on ? 'bg-zinc-800 text-jaga-yellow' : 'text-zinc-400 hover:text-zinc-200');
    });
  }
  function displayTextForSegment(s, preferCleaned) {
    if (preferCleaned && s.cleaned_text && s.cleanup_status === 'ok') return s.cleaned_text;
    return s.text || '';
  }
  function cardBodyHtml(s) {
    const hitTerms = (s.strong_terms && s.strong_terms.length) ? s.strong_terms : (s.weak_terms || s.matched_terms || []);
    const keys = (s.key_sentences || []).filter(Boolean);
    if (keys.length && s.summary_status === 'ok') {
      return keys.map((line) => '<div class="leading-snug">' + highlightTerms(line, hitTerms) + '</div>').join('');
    }
    const bodySrc = displayTextForSegment(s, true);
    return snippetAroundHit(bodySrc, hitTerms, 200);
  }
  function cardHtml(s) {
    const chip = matchChip(s);
    const rel = scoreBadge(s.relevance_score);
    const jaga = s.is_jaga_related ? '' : '<span class="rounded-md border border-zinc-700 text-zinc-500 px-1.5 py-0.5 text-[11px]">spoza Jagi</span>';
    const cleaned = (s.cleaned_text && s.cleanup_status === 'ok')
      ? '<span class="rounded-md border border-jaga-yellow/30 bg-jaga-yellow/10 text-yellow-100 px-1.5 py-0.5 text-[11px]">✦ oczyszczony AI</span>'
      : '';
    const cleanupFail = (s.cleanup_status === 'error' || s.cleanup_status === 'failed_validation')
      ? '<span class="rounded-md border border-zinc-700 bg-zinc-900/80 text-zinc-500 px-1.5 py-0.5 text-[11px]" title="' + esc(s.cleanup_reason || s.cleanup_status) + '">AI: nie oczyszczono</span>'
      : '';
    const active = state.selected && state.selected.segment_id === s.segment_id ? 'active' : '';
    const dim = s.is_archive ? 'opacity-70' : '';
    const range = s.time_range_label || fmtRangeLabel(s.start_seconds, s.end_seconds);
    const body = cardBodyHtml(s);
    return '<article class="card cursor-pointer rounded-2xl border border-zinc-800 bg-ink-900 p-3.5 sm:p-4 ' + active + ' ' + dim + '" data-id="' + s.segment_id + '">' +
      '<div class="flex items-center gap-2 text-xs flex-wrap">' +
        channelBadge(s.channel_name) +
        '<span class="text-zinc-400">' + esc(dateLabel(s)) + '</span>' +
        '<span class="font-mono rounded-md bg-zinc-800/80 text-zinc-200 px-2 py-0.5">' + esc(range) + '</span>' +
        rel + jaga + cleaned + cleanupFail + chip +
      '</div>' +
      '<div class="mt-1.5 text-[13px] text-zinc-400 truncate flex items-center gap-2">' + archiveBadge(s.is_archive) + '<span class="truncate">' + esc(s.title) + '</span></div>' +
      '<div class="mt-2 text-sm leading-relaxed text-zinc-200 clamp4 space-y-0.5">' + body + '</div>' +
    '</article>';
  }
  async function loadSegments(append = false) {
    if (state.loading) return;
    state.loading = true;
    if (!append) {
      state.offset = 0;
      el('list').innerHTML = '<div class="space-y-2.5">' + [1, 2, 3].map(() => '<div class="h-28 rounded-2xl border border-zinc-800 bg-ink-900 animate-pulse"></div>').join('') + '</div>';
    }
    const p = new URLSearchParams({ q: state.q, channel: state.channel, jaga_only: state.jaga ? 'true' : 'false', limit: state.limit, offset: state.offset, sort: state.sort, source_kind: state.source_kind || 'streams' });
    if (state.video_id) p.set('video_id', state.video_id);
    try {
      const r = await api('/api/segments?' + p);
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || 'Błąd');
      state.total = d.total;
      state.items = append ? state.items.concat(d.items) : d.items;
      state.offset = state.items.length;
      el('list').innerHTML = state.items.length ? state.items.map(cardHtml).join('') :
        '<div class="rounded-2xl border border-dashed border-zinc-800 p-10 text-center text-sm text-zinc-500">Brak segmentów dla tych filtrów.</div>';
      el('resultInfo').textContent = 'Pokazano ' + state.items.length + ' z ' + d.total + ' segmentów';
      el('more').classList.toggle('hidden', !d.has_more);
    } catch (e) {
      el('list').innerHTML = '<div class="rounded-2xl border border-red-900/60 bg-red-950/30 p-6 text-sm text-red-200">Błąd: ' + esc(e.message) + '</div>';
    } finally { state.loading = false; }
  }

  // ---------- inspector placement ----------
  const mq = window.matchMedia('(min-width: 1024px)');
  function placeInspector() {
    const insp = el('inspector');
    if (mq.matches) { el('inspectorDesktop').appendChild(insp); closeDrawer(); }
    else if (!el('drawer').classList.contains('hidden')) { el('inspectorMobile').appendChild(insp); }
    else { el('inspectorDesktop').appendChild(insp); }
  }
  function openDrawer() { if (mq.matches) return; el('drawer').classList.remove('hidden'); el('inspectorMobile').appendChild(el('inspector')); document.body.style.overflow = 'hidden'; }
  function closeDrawer() { el('drawer').classList.add('hidden'); document.body.style.overflow = ''; if (!mq.matches) el('inspectorDesktop').appendChild(el('inspector')); }
  mq.addEventListener('change', placeInspector);

  // ---------- selection ----------
  state.textMode = 'cleaned';
  function renderInspectorText() {
    const s = state.selected; if (!s) return;
    const hitTerms = (s.strong_terms && s.strong_terms.length) ? s.strong_terms : (s.weak_terms || s.matched_terms || []);
    const hasClean = !!(s.cleaned_text && s.cleanup_status === 'ok');
    const preferCleaned = hasClean && state.textMode !== 'original';
    el('iText').innerHTML = highlightTerms(displayTextForSegment(s, preferCleaned), hitTerms);
    el('iCleanBadge').classList.toggle('hidden', !hasClean);
    el('iTextMode').classList.toggle('hidden', !hasClean);
    if (hasClean) {
      el('iTextMode').querySelectorAll('[data-text-mode]').forEach((b) => {
        const on = b.dataset.textMode === (preferCleaned ? 'cleaned' : 'original');
        b.className = 'px-2 py-1 ' + (on ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200');
      });
    }
    const keys = (s.key_sentences || []).filter(Boolean);
    const keyBox = el('iKeyBox');
    const keyList = el('iKeySentences');
    if (keys.length && s.summary_status === 'ok') {
      keyBox.classList.remove('hidden');
      keyList.innerHTML = keys.map((line, idx) =>
        '<li class="flex gap-2 items-start">' +
          '<span class="flex-1">' + highlightTerms(line, hitTerms) + '</span>' +
          '<button type="button" data-copy-key="' + idx + '" class="shrink-0 text-[11px] text-zinc-400 hover:text-zinc-200 underline decoration-dotted">kopiuj</button>' +
        '</li>'
      ).join('');
    } else {
      keyBox.classList.add('hidden');
      keyList.innerHTML = '';
    }
    const corr = Array.isArray(s.corrections) ? s.corrections : [];
    const corrWrap = el('iCorrectionsWrap');
    const corrList = el('iCorrections');
    if (corr.length && hasClean) {
      corrWrap.classList.remove('hidden');
      corrList.innerHTML = corr.map((c) => {
        const frm = (c && c.from) ? String(c.from) : '';
        const to = (c && c.to) ? String(c.to) : '';
        return '<li>' + esc(frm) + ' → ' + esc(to) + '</li>';
      }).join('');
    } else {
      corrWrap.classList.add('hidden');
      corrList.innerHTML = '';
    }
    const cuEl = el('iCleanupReason');
    const cuParts = [];
    if (s.cleanup_status && s.cleanup_status !== 'ok') {
      cuParts.push('Cleanup: ' + s.cleanup_status + (s.cleanup_reason ? (' — ' + s.cleanup_reason) : ''));
    } else if (s.cleanup_reason && String(s.cleanup_reason).indexOf('summary:') >= 0) {
      cuParts.push('Cleanup: ' + s.cleanup_reason);
    }
    if (s.summary_status === 'failed_validation') {
      cuParts.push('Skrót: failed_validation' + (s.summary_reason ? (' — ' + s.summary_reason) : ''));
    }
    if (s.cleanup_attempts != null && Number(s.cleanup_attempts) > 0 && s.cleanup_status && s.cleanup_status !== 'ok') {
      cuParts.push('Próby: ' + s.cleanup_attempts);
    }
    if (cuParts.length) {
      cuEl.textContent = cuParts.join('\n');
      cuEl.classList.remove('hidden');
    } else {
      cuEl.textContent = '';
      cuEl.classList.add('hidden');
    }
  }
  function selectSegment(s) {
    state.selected = s;
    state.textMode = (s.cleaned_text && s.cleanup_status === 'ok') ? 'cleaned' : 'original';
    document.querySelectorAll('.card').forEach((c) => c.classList.toggle('active', Number(c.dataset.id) === s.segment_id));
    el('inspEmpty').classList.add('hidden');
    el('inspBody').classList.remove('hidden');
    el('iChannel').textContent = s.channel_name;
    el('iDate').textContent = (s.is_archive ? '[ARCHIWUM] ' : '') + dateLabel(s);
    el('iTitle').textContent = s.title;
    el('iLink').href = s.youtube_url;
    el('iTime').textContent = s.time_range_label || fmtRangeLabel(s.start_seconds, s.end_seconds);
    renderInspectorText();
    const strong = s.strong_terms || [];
    const weak = s.weak_terms || [];
    const termChips = [];
    strong.forEach((t) => termChips.push('<span class="rounded-md border border-jaga-yellow/30 bg-jaga-yellow/10 text-yellow-100 px-1.5 py-0.5 text-[11px]">mocne: ' + esc(t) + '</span>'));
    weak.forEach((t) => termChips.push('<span class="rounded-md bg-zinc-800/70 text-zinc-400 px-1.5 py-0.5 text-[11px]">słabe: ' + esc(t) + '</span>'));
    if (!termChips.length && (s.matched_terms || []).length) {
      (s.matched_terms || []).forEach((t) => termChips.push('<span class="rounded-md bg-zinc-800/70 text-zinc-400 px-1.5 py-0.5 text-[11px]">' + esc(t) + '</span>'));
    }
    el('iTerms').innerHTML = termChips.join('') || '<span class="text-[11px] text-zinc-500">Brak zapisanych termów</span>';
    const reason = (s.match_reason || '').trim();
    const reasonEl = el('iReason');
    if (reason) { reasonEl.textContent = 'Powód: ' + reason; reasonEl.classList.remove('hidden'); }
    else { reasonEl.textContent = ''; reasonEl.classList.add('hidden'); }
    loadPlayer(s.video_id, Math.floor(s.start_seconds));
    const st = Math.max(0, Math.floor(s.start_seconds));
    let en = Math.ceil(s.end_seconds);
    if (en <= st) en = st + 30;
    el('cutStart').value = fmt(st);
    el('cutEnd').value = fmt(en);
    updateDur();
    openDrawer();
  }
  function loadPlayer(videoId, start) {
    el('player').src = 'https://www.youtube.com/embed/' + encodeURIComponent(videoId) + '?start=' + Math.max(0, start | 0) + '&autoplay=0&rel=0';
  }

  // ---------- cutter ----------
  function cutValues() { return [parseTime(el('cutStart').value), parseTime(el('cutEnd').value)]; }
  function updateDur() {
    const [a, b] = cutValues();
    const warn = el('cutWarn');
    let msg = '';
    if (isNaN(a) || isNaN(b)) msg = 'Nieprawidłowy format czasu (użyj HH:MM:SS).';
    else if (b <= a) msg = '„Do” musi być później niż „Od”.';
    else if (b - a > MAX_CLIP) msg = 'Klip może mieć maksymalnie 5 minut.';
    const d = (!isNaN(a) && !isNaN(b)) ? Math.max(0, b - a) : 0;
    el('durBadge').textContent = fmt(d) + ' (' + Math.round(d) + ' s)';
    el('durBadge').className = 'ml-auto font-mono text-xs rounded-md px-2 py-0.5 ' + (msg ? 'bg-red-950 text-red-300' : 'bg-zinc-800 text-zinc-300');
    warn.textContent = msg; warn.classList.toggle('hidden', !msg);
    el('btnCut').disabled = !!msg || !state.selected;
    if (el('btnCutVertical')) el('btnCutVertical').disabled = !!msg || !state.selected;
    return !msg;
  }
  document.querySelectorAll('.nudge').forEach((btn) => btn.addEventListener('click', () => {
    const input = btn.dataset.nudge === 'start' ? el('cutStart') : el('cutEnd');
    const v = parseTime(input.value);
    input.value = fmt((isNaN(v) ? 0 : v) + Number(btn.dataset.d));
    updateDur();
  }));
  ['cutStart', 'cutEnd'].forEach((id) => el(id).addEventListener('input', updateDur));
  document.querySelectorAll('.timein').forEach((inp) => inp.addEventListener('blur', () => { const v = parseTime(inp.value); if (!isNaN(v)) inp.value = fmt(v); }));
  el('btnResetCut').addEventListener('click', () => { if (state.selected) selectSegment(state.selected); });
  el('btnHitWindow').addEventListener('click', () => {
    if (!state.selected) return;
    const s = state.selected;
    let hit = Number(s.hit_seconds);
    if (!Number.isFinite(hit)) {
      hit = (Number(s.start_seconds) + Number(s.end_seconds)) / 2;
    }
    let a = Math.max(0, Math.floor(hit - 30));
    let b = Math.ceil(hit + 30);
    if (b - a > MAX_CLIP) b = a + MAX_CLIP;
    el('cutStart').value = fmt(a);
    el('cutEnd').value = fmt(b);
    updateDur();
  });
  el('btnPreview').addEventListener('click', () => {
    const [a] = cutValues();
    if (state.selected && !isNaN(a)) el('player').src = 'https://www.youtube.com/embed/' + state.selected.video_id + '?start=' + Math.floor(a) + '&autoplay=1&rel=0';
  });

  function setCutProgress(msg) {
    const n = el('cutProgressLabel');
    if (n) n.textContent = msg;
  }
  function fmtClipRange(job) {
    return fmt(job.start_seconds) + '–' + fmt(job.end_seconds);
  }
  function clipStatusLabel(st) {
    if (st === 'ready') return 'gotowy';
    if (st === 'queued') return 'w kolejce';
    if (st === 'running') return 'wycina';
    if (st === 'error') return 'błąd';
    if (st === 'expired') return 'wygasł';
    return st || '?';
  }
  function clipStatusClass(st) {
    if (st === 'ready') return 'bg-emerald-950 text-emerald-300 border-emerald-800/60';
    if (st === 'queued') return 'bg-zinc-800 text-zinc-300 border-zinc-700';
    if (st === 'running') return 'bg-jaga-yellow/15 text-jaga-yellow border-jaga-yellow/40';
    if (st === 'error') return 'bg-red-950 text-red-300 border-red-900/60';
    return 'bg-zinc-900 text-zinc-500 border-zinc-800';
  }
  function updateClipsCount(items) {
    const active = (items || []).filter((j) => j.status === 'queued' || j.status === 'running').length;
    const ready = (items || []).filter((j) => j.status === 'ready').length;
    const badge = el('clipsCount');
    const dot = el('clipsBusyDot');
    if (dot) dot.classList.toggle('hidden', active === 0);
    if (!badge) return;
    const parts = [];
    if (active) parts.push(active + ' w toku');
    if (ready) parts.push(ready + (ready === 1 ? ' gotowy' : ' gotowe'));
    if (!parts.length) {
      badge.classList.add('hidden');
      badge.textContent = '';
      badge.removeAttribute('title');
      return;
    }
    badge.classList.remove('hidden');
    badge.textContent = parts.join(' · ');
    badge.title = 'W toku (queued/running): ' + active + ' · gotowe: ' + ready;
  }
  function maybeAutoOpenClips(items) {
    let open = false;
    for (const job of (items || [])) {
      const jid = job.job_id;
      const prev = lastClipStatuses[jid];
      if (job.status === 'ready' && prev !== undefined && prev !== 'ready'
          && !clipsAutoOpenedReady.has(jid) && !clipsDismissedJobs.has(jid)) {
        clipsAutoOpenedReady.add(jid);
        open = true;
      }
    }
    const next = {};
    (items || []).forEach((j) => { next[j.job_id] = j.status; });
    lastClipStatuses = next;
    if (open) openClipsDrawer(false);
  }
  function openClipsDrawer(manual) {
    clipsDrawerOpen = true;
    const drawer = el('clipsDrawer');
    drawer.setAttribute('aria-hidden', 'false');
    requestAnimationFrame(() => drawer.classList.add('open'));
  }
  function closeClipsDrawer() {
    clipsDrawerOpen = false;
    for (const job of latestClipItems) {
      if (job && job.job_id != null) clipsDismissedJobs.add(job.job_id);
    }
    const drawer = el('clipsDrawer');
    drawer.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
  }
  function renderClips(items) {
    const box = el('clipsList');
    if (!box) return;
    latestClipItems = items || [];
    updateClipsCount(items);
    const visible = (items || []).filter((j) => clipsShowExpired || j.status !== 'expired');
    const expiredN = (items || []).filter((j) => j.status === 'expired').length;
    const toggle = el('clipsToggleExpired');
    if (toggle) {
      toggle.textContent = clipsShowExpired ? 'ukryj wygasłe' : ('pokaż wygasłe' + (expiredN ? ' (' + expiredN + ')' : ''));
      toggle.classList.toggle('hidden', !expiredN && !clipsShowExpired);
    }
    if (!visible.length) {
      box.innerHTML = '<div class="px-4 py-6 text-center text-zinc-500 text-xs">Brak jobów klipów — wytnij fragment z segmentu lub własnego linku.</div>';
      return;
    }
    box.innerHTML = visible.map((job) => {
      const jid = job.job_id;
      const mb = (job.file_size != null) ? (Number(job.file_size) / 1048576).toFixed(1) : '?';
      const mins = (job.expires_in_seconds != null) ? Math.max(0, Math.round(Number(job.expires_in_seconds) / 60)) : null;
      const href = job.download_url || ('/api/clip/' + encodeURIComponent(jid) + '/download');
      const preview = job.preview_url || (href + (href.includes('?') ? '&' : '?') + 'inline=1');
      const fname = job.filename || ('jaga_' + (job.video_id || 'clip') + '.mp4');
      const open = clipPreviewOpen.has(jid);
      let actions = '';
      if (job.status === 'ready') {
        actions =
          '<div class="mt-2 flex flex-wrap gap-2">' +
            '<a href="' + esc(href) + '" download="' + esc(fname) + '" ' +
              'class="inline-flex items-center gap-1.5 rounded-lg border border-jaga-yellow/50 bg-jaga-yellow/15 hover:bg-jaga-yellow/25 text-jaga-yellow font-semibold px-3 py-1.5 text-xs">' +
              'Pobierz MP4 (' + esc(mb) + ' MB)</a>' +
            '<button type="button" data-clip-preview="' + esc(jid) + '" ' +
              'class="inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 hover:bg-zinc-800 px-3 py-1.5 text-xs">' +
              (open ? 'Ukryj podgląd' : 'Podgląd') + '</button>' +
          '</div>' +
          (mins != null ? '<div class="mt-1 text-[11px] text-zinc-500">Link ważny ok. ' + esc(mins) + ' min.</div>' : '') +
          '<div id="clipPrev-' + esc(jid) + '" class="' + (open ? '' : 'hidden') + ' mt-2">' +
            (open
              ? '<video controls preload="metadata" class="w-full max-h-56 rounded-lg bg-black" src="' + esc(preview) + '"></video>'
              : '') +
          '</div>';
      } else if (job.status === 'error') {
        actions = '<div class="mt-1.5 text-xs text-red-400">' + esc(job.error_message || job.error || 'Błąd wycinania') + '</div>';
      }
      const kindBadge = (job.clip_kind === 'vertical')
        ? '<span class="rounded-md border border-zinc-600 bg-zinc-900 text-zinc-300 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide">9:16</span>'
        : '';
      return '<div class="px-4 py-3" data-clip-job="' + esc(jid) + '">' +
        '<div class="flex flex-wrap items-center gap-2">' +
          '<span class="rounded-md border px-2 py-0.5 text-[11px] font-medium ' + clipStatusClass(job.status) + '">' + esc(clipStatusLabel(job.status)) + '</span>' +
          kindBadge +
          '<span class="font-mono text-xs text-zinc-300">' + esc(fmtClipRange(job)) + '</span>' +
          '<span class="text-[11px] text-zinc-500 truncate">YT ' + esc(job.video_id || '') + '</span>' +
          '<span class="ml-auto text-[11px] text-zinc-600">' + esc((job.created_at || '').replace('T', ' ').slice(0, 19)) + '</span>' +
        '</div>' + actions +
      '</div>';
    }).join('');
  }
  function scheduleClipsPoll(items) {
    const busy = (items || []).some((j) => j.status === 'queued' || j.status === 'running');
    if (clipsPollTimer) { clearTimeout(clipsPollTimer); clipsPollTimer = null; }
    if (busy) clipsPollTimer = setTimeout(() => loadClips(true), 2000);
  }
  async function loadClips(silent) {
    try {
      const r = await api('/api/clips');
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || ('Błąd ' + r.status));
      const items = d.items || [];
      maybeAutoOpenClips(items);
      renderClips(items);
      scheduleClipsPoll(items);
    } catch (e) {
      if (!silent) {
        const box = el('clipsList');
        if (box) box.innerHTML = '<div class="px-4 py-4 text-center text-red-400 text-xs">' + esc(e.message) + '</div>';
      }
      scheduleClipsPoll([{ status: 'running' }]);
    }
  }
  el('clipsList').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-clip-preview]');
    if (!btn) return;
    const jid = btn.dataset.clipPreview;
    if (clipPreviewOpen.has(jid)) clipPreviewOpen.delete(jid);
    else clipPreviewOpen.add(jid);
    loadClips(true);
  });
  el('clipsRefresh').addEventListener('click', () => loadClips(false));
  el('btnClips').addEventListener('click', () => openClipsDrawer(true));
  el('clipsClose').addEventListener('click', () => closeClipsDrawer());
  el('clipsToggleExpired').addEventListener('click', () => {
    clipsShowExpired = !clipsShowExpired;
    loadClips(true);
  });
  function showClipDownloadLink(job, container) {
    if (!container || !job) return;
    const href = job.download_url || ('/api/clip/' + encodeURIComponent(job.job_id) + '/download');
    const preview = job.preview_url || (href + (href.includes('?') ? '&' : '?') + 'inline=1');
    const fname = job.filename || ('jaga_' + (job.video_id || 'clip') + '.mp4');
    const mb = (job.file_size != null) ? (Number(job.file_size) / 1048576).toFixed(1) : '?';
    const mins = (job.expires_in_seconds != null) ? Math.max(1, Math.round(Number(job.expires_in_seconds) / 60)) : 15;
    const jid = job.job_id;
    container.innerHTML =
      '<a href="' + esc(href) + '" download="' + esc(fname) + '" ' +
      'class="w-full inline-flex items-center justify-center gap-2 rounded-xl border border-jaga-yellow/50 bg-jaga-yellow/15 hover:bg-jaga-yellow/25 text-jaga-yellow font-semibold py-2.5 text-sm">' +
      '<svg class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0 4-4m-4 4-4-4"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>' +
      'Pobierz MP4 (' + esc(mb) + ' MB)</a>' +
      '<button type="button" data-insp-preview="' + esc(jid) + '" class="mt-2 w-full rounded-xl border border-zinc-700 hover:bg-zinc-800 py-2 text-xs">Podgląd</button>' +
      '<div id="inspPrev-' + esc(jid) + '" class="hidden mt-2"><video controls preload="metadata" class="w-full max-h-48 rounded-lg bg-black" src="' + esc(preview) + '"></video></div>' +
      '<div class="mt-1.5 text-[11px] text-zinc-500 text-center">Kliknij „Pobierz MP4”, żeby zapisać w Pobranych (Chrome). Link ważny ok. ' + esc(mins) + ' min.</div>';
    container.classList.remove('hidden');
    const pbtn = container.querySelector('[data-insp-preview]');
    if (pbtn) pbtn.addEventListener('click', () => {
      const box = el('inspPrev-' + jid);
      if (box) box.classList.toggle('hidden');
    });
  }
  async function pollClipJob(jobId, onStatus) {
    const started = Date.now();
    const maxMs = 15 * 60 * 1000;
    while (Date.now() - started < maxMs) {
      const r = await api('/api/clip/' + encodeURIComponent(jobId));
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || ('Błąd ' + r.status));
      if (onStatus) onStatus(j);
      if (j.status === 'ready') return j;
      if (j.status === 'error' || j.status === 'expired') throw new Error(j.error || ('Job: ' + j.status));
      await new Promise((res) => setTimeout(res, 1500));
    }
    throw new Error('Timeout oczekiwania na klip (15 min).');
  }
  async function downloadClip(videoId, start, end, titleHint, btn, progress) {
    const label = btn.querySelector('span');
    const orig = label.textContent;
    const dlBox = btn.id === 'cCut' ? el('cDownload') : el('cutDownload');
    if (dlBox) { dlBox.classList.add('hidden'); dlBox.innerHTML = ''; }
    btn.disabled = true; label.textContent = 'Kolejka…';
    const spinner = document.createElement('span');
    spinner.className = 'spin inline-block w-4 h-4 rounded-full border-2 border-zinc-950/30 border-t-zinc-950';
    btn.prepend(spinner);
    if (progress) { progress.classList.remove('hidden'); setCutProgress('Dodawanie do kolejki na Mikrusie…'); }
    try {
      const r = await api('/api/clip', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ video_id: videoId, start_seconds: start, end_seconds: end, title_hint: titleHint || null }) });
      let created = {};
      try { created = await r.json(); } catch (e) { created = {}; }
      if (!r.ok) {
        let msg = created.error || ('Błąd ' + r.status);
        if (created.detail) console.warn(created.detail);
        if (!created.error && (r.status === 502 || r.status === 504)) msg = 'Serwer/bramka zwróciła błąd ' + r.status + '. Spróbuj krótszy klip.';
        throw new Error(msg);
      }
      const jobId = created.job_id;
      if (!jobId) throw new Error('Brak job_id w odpowiedzi.');
      label.textContent = 'W kolejce…';
      setCutProgress('Klip w kolejce — Mikrus wycina max. 1 fragment naraz.');
      loadClips(true);
      const job = await pollClipJob(jobId, (j) => {
        if (j.status === 'queued') { label.textContent = 'W kolejce…'; setCutProgress('Czeka w kolejce na Mikrusie…'); }
        else if (j.status === 'running') { label.textContent = 'Wycina…'; setCutProgress('Mikrus pobiera i wycina fragment (zwykle 10–60 s). Nie zamykaj karty.'); }
      });
      setCutProgress('Klip gotowy — kliknij „Pobierz MP4”.');
      showClipDownloadLink(job, dlBox);
      loadClips(true);
      const mb = (job.file_size != null) ? (Number(job.file_size) / 1048576).toFixed(1) : '?';
      toast('Klip gotowy (' + mb + ' MB) — użyj „Pobierz MP4” w kolejce lub poniżej.');
    } catch (e) {
      toast('Nie udało się wyciąć klipu: ' + e.message, 'err', 6000);
      loadClips(true);
    } finally {
      spinner.remove(); label.textContent = orig; btn.disabled = false;
      if (progress) progress.classList.add('hidden');
      if (btn.id === 'btnCut') updateDur();
      if (btn.id === 'cCut') customCheck();
    }
  }
  el('btnCut').addEventListener('click', () => {
    if (!state.selected || !updateDur()) return;
    const [a, b] = cutValues();
    downloadClip(state.selected.video_id, a, b, state.selected.channel_name, el('btnCut'), el('cutProgress'));
  });

  // ---------- vertical 9:16 ----------
  let verticalPreview = null;
  function closeVerticalModal() {
    el('verticalModal').classList.add('hidden');
    verticalPreview = null;
  }
  function openVerticalModal() { el('verticalModal').classList.remove('hidden'); }
  function fmtCapTime(sec) {
    sec = Math.max(0, Number(sec) || 0);
    const m = Math.floor(sec / 60), s = (sec % 60);
    return m + ':' + (s < 10 ? '0' : '') + s.toFixed(1);
  }
  function renderVerticalCaptionEditors(captions) {
    const box = el('verticalCaptions');
    if (!captions || !captions.length) {
      box.innerHTML = '<div class="text-xs text-zinc-500 rounded-lg border border-dashed border-zinc-800 p-3">Brak napisów w wybranym zakresie — klip powstanie bez napisów.</div>';
      return;
    }
    box.innerHTML = captions.map((c, idx) => {
      const text = String(c.text || '').replace(/\\N/g, '\n');
      return '<div class="rounded-lg border border-zinc-800 bg-ink-950/60 p-2.5" data-cap-idx="' + idx + '">' +
        '<div class="flex items-center justify-between gap-2 mb-1">' +
          '<span class="font-mono text-[11px] text-zinc-400">' + esc(fmtCapTime(c.start)) + ' – ' + esc(fmtCapTime(c.end)) + '</span>' +
        '</div>' +
        '<textarea data-cap-text="' + idx + '" rows="2" class="w-full rounded-md bg-ink-950 border border-zinc-800 focus:border-jaga-yellow/50 outline-none px-2 py-1.5 text-sm resize-y">' + esc(text) + '</textarea>' +
      '</div>';
    }).join('');
  }
  function collectVerticalCaptions() {
    const base = (verticalPreview && verticalPreview.captions) || [];
    return base.map((c, idx) => {
      const ta = document.querySelector('textarea[data-cap-text="' + idx + '"]');
      const text = ta ? ta.value : (c.text || '');
      return { text: text, start: c.start, end: c.end };
    }).filter((c) => String(c.text || '').trim());
  }
  async function openVerticalPreviewFlow() {
    if (!state.selected || !updateDur()) return;
    const [a, b] = cutValues();
    const s = state.selected;
    el('verticalWarn').classList.add('hidden');
    el('verticalWarn').textContent = '';
    el('verticalTitle').value = '';
    el('verticalCaptions').innerHTML = '<div class="text-xs text-zinc-500">Przygotowuję napisy…</div>';
    el('verticalMeta').textContent = '';
    el('verticalCapSource').textContent = '';
    openVerticalModal();
    try {
      const r = await api('/api/clip/vertical-preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          video_id: s.video_id,
          start_seconds: a,
          end_seconds: b,
          segment_id: s.segment_id || null,
        }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || ('Błąd ' + r.status));
      verticalPreview = d;
      el('verticalTitle').value = d.banner_title || '';
      el('verticalMeta').textContent = (d.badge || '') + ' · ' + fmtDuration(d.duration || (b - a)) +
        ' · maks. ' + (d.max_vertical_seconds || 90) + ' s';
      el('verticalCapSource').textContent = d.caption_source === 'cleaned' ? 'z oczyszczonego tekstu' : 'z oryginalnych napisów';
      renderVerticalCaptionEditors(d.captions || []);
    } catch (e) {
      el('verticalWarn').textContent = e.message || 'Błąd';
      el('verticalWarn').classList.remove('hidden');
    }
  }
  async function renderVerticalClip() {
    if (!state.selected || !verticalPreview) return;
    const [a, b] = cutValues();
    const title = (el('verticalTitle').value || '').trim();
    const captions = collectVerticalCaptions();
    const btn = el('verticalRender');
    const progress = el('cutProgress');
    btn.disabled = true;
    closeVerticalModal();
    const label = btn; // progress on cutter
    const cutBtn = el('btnCutVertical');
    const span = cutBtn.querySelector('span');
    const orig = span ? span.textContent : 'Pionowy z napisami';
    cutBtn.disabled = true;
    if (span) span.textContent = 'Kolejka…';
    if (progress) { progress.classList.remove('hidden'); setCutProgress('Pionowy klip w kolejce…'); }
    const dlBox = el('cutDownload');
    if (dlBox) { dlBox.classList.add('hidden'); dlBox.innerHTML = ''; }
    try {
      const r = await api('/api/clip', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          video_id: state.selected.video_id,
          start_seconds: a,
          end_seconds: b,
          kind: 'vertical',
          title_hint: title || state.selected.channel_name,
          banner_title: title,
          captions: captions,
          channel_label: verticalPreview.channel_label || state.selected.channel_name,
          date_label: verticalPreview.date_label || '',
          segment_id: state.selected.segment_id || null,
        }),
      });
      const created = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(created.error || ('Błąd ' + r.status));
      if (!created.job_id) throw new Error('Brak job_id');
      if (span) span.textContent = 'W kolejce…';
      loadClips(true);
      const job = await pollClipJob(created.job_id, (j) => {
        if (j.status === 'queued') { if (span) span.textContent = 'W kolejce…'; setCutProgress('Czeka w kolejce (9:16)…'); }
        else if (j.status === 'running') { if (span) span.textContent = 'Render…'; setCutProgress('Wycinanie + napisy 9:16 (dłużej niż zwykły klip).'); }
      });
      setCutProgress('Klip 9:16 gotowy.');
      showClipDownloadLink(job, dlBox);
      loadClips(true);
      toast('Klip pionowy gotowy — oznaczony 9:16 w kolejce.');
    } catch (e) {
      toast('Nie udało się wyrenderować klipu 9:16: ' + e.message, 'err', 6000);
      loadClips(true);
    } finally {
      btn.disabled = false;
      if (span) span.textContent = orig;
      cutBtn.disabled = false;
      if (progress) progress.classList.add('hidden');
      updateDur();
    }
  }
  el('btnCutVertical').addEventListener('click', () => openVerticalPreviewFlow());
  el('verticalModalClose').addEventListener('click', closeVerticalModal);
  el('verticalCancel').addEventListener('click', closeVerticalModal);
  el('verticalModalBg').addEventListener('click', closeVerticalModal);
  el('verticalRender').addEventListener('click', () => renderVerticalClip());

  // ---------- copy ----------
  async function copyText(text, okMsg) {
    try { await navigator.clipboard.writeText(text); toast(okMsg || 'Skopiowano.'); }
    catch (e) {
      const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); toast(okMsg || 'Skopiowano.'); } catch (e2) { toast('Nie udało się skopiować.', 'err'); }
      ta.remove();
    }
  }
  function buildQuotePayload(body, { edited } = {}) {
    const s = state.selected; if (!s) return '';
    const note = edited ? '\n(zredagowana transkrypcja AI)' : '';
    return '„' + String(body || '').trim() + '”' + note + '\n— ' + s.channel_name + ', ' + s.title + ' [' + (s.time_range_label || s.start_time) + ']\n' + s.youtube_url;
  }
  el('btnCopy').addEventListener('click', async () => {
    const s = state.selected; if (!s) return;
    const keys = (s.key_sentences || []).filter(Boolean);
    let body = '';
    let edited = false;
    if (keys.length && s.summary_status === 'ok') {
      body = keys.join('\n');
      edited = !!(s.cleaned_text && s.cleanup_status === 'ok');
    } else if (s.cleaned_text && s.cleanup_status === 'ok' && state.textMode !== 'original') {
      body = s.cleaned_text;
      edited = true;
    } else {
      body = s.text || '';
    }
    await copyText(buildQuotePayload(body, { edited }), 'Skopiowano cytat + link.');
  });
  el('iTextMode').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-text-mode]');
    if (!btn) return;
    state.textMode = btn.dataset.textMode === 'original' ? 'original' : 'cleaned';
    renderInspectorText();
  });
  el('iKeySentences').addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-copy-key]');
    if (!btn || !state.selected) return;
    const idx = Number(btn.dataset.copyKey);
    const line = (state.selected.key_sentences || [])[idx];
    if (line) await copyText(line, 'Skopiowano zdanie.');
  });

  // ---------- custom modal ----------
  function customCheck() {
    const id = ytId(el('cUrl').value);
    const a = parseTime(el('cStart').value), b = parseTime(el('cEnd').value);
    let msg = '';
    if (el('cUrl').value.trim() && !id) msg = 'Nie rozpoznaję linku YouTube.';
    else if (isNaN(a) || isNaN(b)) msg = 'Nieprawidłowy format czasu (HH:MM:SS).';
    else if (b <= a) msg = '„Do” musi być później niż „Od”.';
    else if (b - a > MAX_CLIP) msg = 'Klip może mieć maksymalnie 5 minut.';
    el('cDur').textContent = (!isNaN(a) && !isNaN(b) && b > a) ? fmt(b - a) : '';
    el('cWarn').textContent = msg; el('cWarn').classList.toggle('hidden', !msg);
    const ok = !!id && !msg;
    el('cCut').disabled = !ok; el('cPreview').disabled = !ok;
    return ok ? { id, a, b } : null;
  }
  ['cUrl', 'cStart', 'cEnd'].forEach((id) => el(id).addEventListener('input', customCheck));
  function openModal() { el('modal').classList.remove('hidden'); setTimeout(() => el('cUrl').focus(), 50); customCheck(); }
  function closeModal() { el('modal').classList.add('hidden'); }
  el('btnCustom').addEventListener('click', openModal);
  el('modalClose').addEventListener('click', closeModal);
  el('modalBg').addEventListener('click', closeModal);
  el('cPreview').addEventListener('click', () => {
    const c = customCheck(); if (!c) return;
    closeModal();
    selectSegment({ segment_id: -1, video_id: c.id, channel_name: 'Własny link', title: 'YouTube: ' + c.id, upload_date_fmt: '', start_time: fmt(c.a), end_time: fmt(c.b), time_range_label: fmtRangeLabel(c.a, c.b), start_seconds: c.a, end_seconds: c.b, hit_seconds: (c.a + c.b) / 2, text: '(fragment z własnego linku — ustaw Od/Do w wycinarce)', strong_terms: [], weak_terms: [], match_reason: '', matched_terms: [], youtube_url: 'https://www.youtube.com/watch?v=' + c.id + '&t=' + Math.floor(c.a) + 's' });
  });
  el('cCut').addEventListener('click', () => { const c = customCheck(); if (c) downloadClip(c.id, c.a, c.b, 'klip', el('cCut'), null); });

  // ---------- events ----------
  let deb;
  let sdeb;
  el('mainTabs').addEventListener('click', (e) => { const b = e.target.closest('[data-tab]'); if (b) setTab(b.dataset.tab); });
  el('search').addEventListener('input', (e) => { clearTimeout(deb); deb = setTimeout(() => { state.q = e.target.value.trim(); loadSegments(); }, 280); });
  el('channels').addEventListener('click', (e) => { const b = e.target.closest('[data-ch]'); if (!b) return; state.channel = b.dataset.ch; loadMeta(); loadSegments(); });
  el('jagaToggle').addEventListener('click', (e) => { const b = e.target.closest('button'); if (!b) return; state.jaga = b.dataset.jaga === '1'; renderToggle(); loadMeta(); loadSegments(); });
  el('sort').addEventListener('change', (e) => { state.sort = e.target.value; loadSegments(); });
  el('more').addEventListener('click', () => loadSegments(true));
  el('refresh').addEventListener('click', () => { loadMeta(); loadSegments(); });
  el('list').addEventListener('click', (e) => {
    const card = e.target.closest('.card'); if (!card) return;
    if (window.getSelection && String(window.getSelection())) return;
    const s = state.items.find((x) => x.segment_id === Number(card.dataset.id));
    if (s) selectSegment(s);
  });
  el('streamSearch').addEventListener('input', (e) => { clearTimeout(sdeb); sdeb = setTimeout(() => { streams.q = e.target.value.trim(); loadStreams(); }, 280); });
  el('streamStatus').addEventListener('change', (e) => { streams.status = e.target.value; loadStreams(); });
  el('freshnessToggle').addEventListener('click', (e) => {
    const b = e.target.closest('[data-fresh]'); if (!b) return;
    streams.freshness = b.dataset.fresh; renderFreshness(); loadStreams();
  });
  el('streamJagaOnly').addEventListener('click', () => {
    streams.jagaOnly = !streams.jagaOnly;
    renderJagaOnly();
    loadStreams();
  });
  el('streamChannels').addEventListener('click', (e) => { const b = e.target.closest('[data-sch]'); if (!b) return; streams.channel = b.dataset.sch; loadMeta(); loadStreams(); });
  el('streamMore').addEventListener('click', () => loadStreams(true));
  el('streamRefresh').addEventListener('click', () => { loadMeta(); loadStreams(); loadJobs(); });
  el('jobsRefresh').addEventListener('click', () => loadJobs());
  el('btnScanStreams').addEventListener('click', async () => {
    try { await queueWorkflow('/api/workflow/discover'); setTimeout(() => loadStreams(), 2000); }
    catch (e) { toast(e.message, 'err'); }
  });
  el('btnProcessNew').addEventListener('click', async () => {
    try { await queueWorkflow('/api/workflow/process-new'); setTimeout(() => { loadStreams(); loadJobs(); }, 1500); }
    catch (e) { toast(e.message, 'err'); }
  });
  async function enqueueProcessStream(videoId, { quiet } = {}) {
    const r = await api('/api/workflow/process-stream', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ video_id: videoId })
    });
    const j = await r.json().catch(() => ({}));
    if (r.status === 429) {
      const err = new Error(j.error || 'Kolejka pełna');
      err.code = 429;
      throw err;
    }
    if (r.status === 409) {
      const err = new Error(j.error || 'Już w kolejce');
      err.code = 409;
      throw err;
    }
    if (!r.ok) throw new Error(j.error || ('Błąd ' + r.status));
    activeVideoStates.set(videoId, 'queued');
    applyActiveStatesToItems();
    if (!quiet) toast(j.message || 'Dodano do kolejki.');
    return j;
  }
  async function enqueueCleanupStream(videoId, { quiet } = {}) {
    const r = await api('/api/workflow/cleanup-stream', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ video_id: videoId })
    });
    const j = await r.json().catch(() => ({}));
    if (r.status === 429) {
      const err = new Error(j.error || 'Kolejka pełna');
      err.code = 429;
      throw err;
    }
    if (r.status === 409) {
      const err = new Error(j.error || 'Już w kolejce');
      err.code = 409;
      throw err;
    }
    if (!r.ok) throw new Error(j.error || ('Błąd ' + r.status));
    activeVideoStates.set(videoId, 'queued');
    applyActiveStatesToItems();
    if (!quiet) toast(j.message || 'Oczyszczanie dodane do kolejki.');
    return j;
  }
  el('streamList').addEventListener('click', async (e) => {
    const menuBtn = e.target.closest('[data-menu-toggle]');
    if (menuBtn) {
      const menu = menuBtn.closest('.stream-menu');
      document.querySelectorAll('.stream-menu.open').forEach((m) => { if (m !== menu) m.classList.remove('open'); });
      if (menu) menu.classList.toggle('open');
      e.stopPropagation();
      return;
    }
    const selectDay = e.target.closest('[data-select-day]');
    if (selectDay) {
      const key = selectDay.dataset.selectDay;
      const group = groupStreamsByDay(streams.items).find((g) => g.key === key);
      if (group) {
        for (const s of group.items) {
          if (isStreamUnprocessed(s)) streams.selected.add(s.video_id);
        }
        renderStreamList();
      }
      return;
    }
    const cleanupBtn = e.target.closest('[data-cleanup]');
    if (cleanupBtn) {
      const vid = cleanupBtn.dataset.cleanup;
      if (activeVideoStates.has(vid)) { toast('Ten stream jest już w kolejce lub w toku.', 'err'); return; }
      try {
        await enqueueCleanupStream(vid);
        renderStreamList();
        loadJobs();
        startJobsPoll();
      } catch (err) {
        if (err.code === 409) toast(err.message || 'Już w kolejce', 'err');
        else toast(err.message, 'err');
      }
      return;
    }
    const proc = e.target.closest('[data-process]');
    if (proc) {
      const vid = proc.dataset.process;
      if (activeVideoStates.has(vid)) { toast('Ten stream jest już w kolejce lub w toku.', 'err'); return; }
      try {
        await enqueueProcessStream(vid);
        renderStreamList();
        loadJobs();
        startJobsPoll();
      } catch (err) {
        if (err.code === 409) toast(err.message || 'Już w kolejce', 'err');
        else toast(err.message, 'err');
      }
      return;
    }
    const show = e.target.closest('[data-show-seg]');
    if (show) {
      state.video_id = show.dataset.showSeg;
      el('segVideoFilter').classList.remove('hidden');
      el('segVideoFilterLabel').textContent = show.dataset.title || state.video_id;
      setTab('segments');
    }
  });
  el('streamList').addEventListener('change', (e) => {
    const cb = e.target.closest('[data-check]');
    if (!cb) return;
    if (cb.checked) streams.selected.add(cb.dataset.check);
    else streams.selected.delete(cb.dataset.check);
    updateBulkBar();
  });
  el('bulkClear').addEventListener('click', () => {
    streams.selected.clear();
    renderStreamList();
  });
  el('bulkProcess').addEventListener('click', async () => {
    const ids = Array.from(streams.selected);
    const toSend = ids.filter((id) => !activeVideoStates.has(id));
    if (!toSend.length) { toast('Brak streamów do przetworzenia (pominięto już w toku).'); return; }
    let added = 0;
    let skipped = 0;
    for (let i = 0; i < toSend.length; i++) {
      const vid = toSend[i];
      try {
        await enqueueProcessStream(vid, { quiet: true });
        added += 1;
        streams.selected.delete(vid);
      } catch (err) {
        if (err.code === 409) {
          skipped += 1;
          streams.selected.delete(vid);
          continue;
        }
        if (err.code === 429) {
          toast('Dodano ' + added + ' z ' + toSend.length + ', kolejka pełna – spróbuj za chwilę', 'err', 5000);
          renderStreamList();
          loadJobs();
          startJobsPoll();
          return;
        }
        toast(err.message, 'err');
        break;
      }
    }
    if (added) toast('Dodano do kolejki: ' + added + (skipped ? (' · pominięto ' + skipped) : ''));
    else if (skipped) toast('Pominięto ' + skipped + ' (już w kolejce lub w toku).');
    renderStreamList();
    loadJobs();
    startJobsPoll();
  });
  el('bulkCleanup').addEventListener('click', async () => {
    const ids = Array.from(streams.selected);
    const toSend = ids.filter((id) => {
      if (activeVideoStates.has(id)) return false;
      const s = streams.items.find((x) => x.video_id === id);
      return s && isStreamProcessed(s);
    });
    if (!toSend.length) { toast('Zaznacz posegmentowane streamy (pomijam w toku / bez segmentów).'); return; }
    let added = 0;
    let skipped = 0;
    for (let i = 0; i < toSend.length; i++) {
      const vid = toSend[i];
      try {
        await enqueueCleanupStream(vid, { quiet: true });
        added += 1;
        streams.selected.delete(vid);
      } catch (err) {
        if (err.code === 409) {
          skipped += 1;
          streams.selected.delete(vid);
          continue;
        }
        if (err.code === 429) {
          toast('Oczyszczanie: dodano ' + added + ' z ' + toSend.length + ', kolejka pełna', 'err', 5000);
          renderStreamList();
          loadJobs();
          startJobsPoll();
          return;
        }
        toast(err.message, 'err');
        break;
      }
    }
    if (added) toast('Oczyszczanie AI w kolejce: ' + added + (skipped ? (' · pominięto ' + skipped) : ''));
    else if (skipped) toast('Pominięto ' + skipped + ' (już w kolejce lub w toku).');
    renderStreamList();
    loadJobs();
    startJobsPoll();
  });
  function gotoJagaSegments() {
    state.jaga = true;
    state.video_id = '';
    el('segVideoFilter').classList.add('hidden');
    renderToggle();
    setTab('segments');
  }
  el('stats').addEventListener('click', (e) => {
    if (e.target.closest('[data-goto-jaga-segments]')) gotoJagaSegments();
  });
  el('statsMobile').addEventListener('click', (e) => {
    if (e.target.closest('[data-goto-jaga-segments]')) gotoJagaSegments();
  });
  document.addEventListener('click', (e) => {
    if (!e.target.closest('.stream-menu')) {
      document.querySelectorAll('.stream-menu.open').forEach((m) => m.classList.remove('open'));
    }
  });
  el('segVideoFilterClear').addEventListener('click', () => {
    state.video_id = '';
    el('segVideoFilter').classList.add('hidden');
    loadSegments();
  });
  el('drawerClose').addEventListener('click', closeDrawer);
  el('drawerBg').addEventListener('click', closeDrawer);
  el('digestPrev').addEventListener('click', () => {
    const d = el('digestPrev').dataset.date;
    if (d) loadDigest(d);
  });
  el('digestNext').addEventListener('click', () => {
    const d = el('digestNext').dataset.date;
    if (d) loadDigest(d);
  });
  el('digestCopy').addEventListener('click', async () => {
    const text = digestPlainText(digestState.payload);
    if (!text) { toast('Brak skrótu do skopiowania', 'err'); return; }
    try {
      await navigator.clipboard.writeText(text);
      toast('Skrót skopiowany');
    } catch (_) {
      toast('Nie udało się skopiować', 'err');
    }
  });
  el('digestGenerate').addEventListener('click', async () => {
    const dateIso = digestState.date || (digestState.payload && digestState.payload.config && digestState.payload.config.today);
    if (!dateIso) return;
    el('digestGenerate').disabled = true;
    el('digestGenerate').textContent = 'W kolejce…';
    try {
      const r = await api('/api/workflow/build-digest', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ date: dateIso, force: true }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || 'Błąd kolejki');
      toast(d.message || 'Skrót w kolejce');
      startDigestPoll();
      await loadDigest(dateIso);
    } catch (e) {
      toast(e.message || 'Błąd', 'err');
      el('digestGenerate').disabled = false;
      el('digestGenerate').textContent = 'Wygeneruj teraz';
    }
  });
  el('digestBody').addEventListener('click', (e) => {
    if (e.target.closest('[data-digest-yt]')) return;
    const goto = e.target.closest('[data-digest-goto]');
    if (goto && goto.dataset.digestGoto) {
      loadDigest(goto.dataset.digestGoto);
      return;
    }
    const btn = e.target.closest('[data-digest-seg]');
    if (!btn) return;
    openDigestSegment(btn.dataset.digestSeg, btn.dataset.digestVid || '');
  });
  el('digestBanner').addEventListener('click', (e) => {
    const goto = e.target.closest('[data-digest-goto]');
    if (goto && goto.dataset.digestGoto) loadDigest(goto.dataset.digestGoto);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { closeModal(); closeVerticalModal(); closeDrawer(); }
    if (e.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) {
      e.preventDefault();
      (state.tab === 'streams' ? el('streamSearch') : el('search')).focus();
    }
  });

  renderToggle();
  renderFreshness();
  renderJagaOnly();
  placeInspector();
  loadMeta();
  loadClips(false);
  setTab('streams');
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main() -> int:
    problem = password_problem()
    if problem:
        print("[jaga-panel] BŁĄD: " + problem, file=sys.stderr)
        print(
            "[jaga-panel] Dodaj do "
            + str(PROJECT_ROOT / ".env")
            + " np.:\n"
            "    PANEL_USER=jaga\n"
            "    PANEL_PASS=twoje-mocne-haslo",
            file=sys.stderr,
        )
        return 2
    if not DB_PATH.exists():
        print("[jaga-panel] UWAGA: nie znaleziono bazy " + str(DB_PATH) + " (API zwróci 503).", file=sys.stderr)

    import uvicorn

    host = CFG.get("PANEL_HOST") or "::"
    try:
        port = int(CFG.get("PANEL_PORT") or 8088)
    except ValueError:
        port = 8088
    print("[jaga-panel] Start na [" + host + "]:" + str(port) + ", baza: " + str(DB_PATH), file=sys.stderr)
    config = uvicorn.Config(app, host=host, port=port, log_level="info", proxy_headers=True)
    server = uvicorn.Server(config)
    if host in ("::", "[::]"):
        # Dual-stack socket: reachable over IPv6 (Mikrus subdomains) and IPv4 (127.0.0.1, forwarded ports).
        import socket

        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        sock.bind(("::", port))
        sock.set_inheritable(True)
        server.run(sockets=[sock])
    else:
        server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
