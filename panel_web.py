#!/usr/bin/env python3
"""
Jaga Intelligence Desk — lekki panel WWW (FastAPI + jeden plik HTML).

Uruchomienie:
    ./.venv/bin/python panel_web.py            # nasłuch na [::]:8088 (IPv6, wymagane przez subdomeny Mikrusa)
    PANEL_PORT=8090 ./.venv/bin/python panel_web.py

Klipy: POST /api/clip → job async (kolejka max 5, 1 cut naraz); poll GET /api/clip/{id};
potem GET /api/clip/{id}/download. Stan w tabeli panel_clip_jobs (CREATE IF NOT EXISTS).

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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import BackgroundTasks, FastAPI, Request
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
        "PANEL_CLIP_TIMEOUT", "YTDLP_PATH",
    ):
        if k in os.environ:
            merged[k] = os.environ[k]
    return merged


CFG = load_config()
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


def parse_terms(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x).strip()]
    s = str(raw).strip()
    if not s:
        return []
    try:
        val = json.loads(s)
        if isinstance(val, list):
            return [str(x) for x in val if str(x).strip()]
        if isinstance(val, str):
            return [val]
    except (ValueError, TypeError):
        pass
    return [p.strip() for p in s.split(",") if p.strip()]


def fmt_date(d: Any) -> str | None:
    if not d:
        return None
    s = str(d)
    if re.fullmatch(r"\d{8}", s):
        return f"{s[6:8]}.{s[4:6]}.{s[0:4]}"
    return s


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
        total_videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
        total_segments = conn.execute("SELECT COUNT(*) FROM transcript_segments").fetchone()[0]
        total_jaga = conn.execute(
            "SELECT COUNT(*) FROM transcript_segments WHERE is_jaga_related = 1"
        ).fetchone()[0]
        latest = conn.execute(
            "SELECT MAX(upload_date) FROM videos WHERE upload_date IS NOT NULL AND upload_date <> ''"
        ).fetchone()[0]
        rows = conn.execute(
            """
            SELECT COALESCE(v.channel_name, 'Nieznany kanał') AS channel_name,
                   COUNT(*) AS segments,
                   SUM(CASE WHEN s.is_jaga_related = 1 THEN 1 ELSE 0 END) AS jaga_segments,
                   COUNT(DISTINCT s.video_id) AS videos
            FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            GROUP BY COALESCE(v.channel_name, 'Nieznany kanał')
            ORDER BY jaga_segments DESC, segments DESC, channel_name
            """
        ).fetchall()
    except sqlite3.Error as exc:
        return JSONResponse({"error": f"Błąd bazy: {exc}"}, status_code=500)
    finally:
        conn.close()
    return JSONResponse(
        {
            "total_videos": total_videos,
            "total_segments": total_segments,
            "total_jaga_segments": total_jaga,
            "latest_upload_date": latest,
            "latest_upload_date_fmt": fmt_date(latest),
            "channels": [dict(r) for r in rows],
            "max_clip_seconds": MAX_CLIP_SECONDS,
        }
    )


@app.get("/api/segments")
def api_segments(
    q: str = "",
    channel: str = "",
    video_id: str = "",
    jaga_only: bool = True,
    limit: int = 60,
    offset: int = 0,
    sort: str = "newest",
) -> JSONResponse:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where: list[str] = []
    params: list[Any] = []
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
            "ORDER BY s.relevance_score DESC, v.upload_date DESC, s.video_id, s.start_seconds ASC"
        )
    else:
        sort = "newest"
        order_sql = "ORDER BY v.upload_date DESC, s.video_id, s.start_seconds ASC"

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
                   v.channel_name, v.title, v.url, v.upload_date, v.duration
            FROM transcript_segments s
            JOIN videos v ON v.video_id = s.video_id
            {where_sql}
            {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
    except sqlite3.Error as exc:
        return JSONResponse({"error": f"Błąd bazy: {exc}"}, status_code=500)
    finally:
        conn.close()

    items = []
    for r in rows:
        start = float(r["start_seconds"] or 0)
        end = float(r["end_seconds"] or 0)
        items.append(
            {
                "segment_id": r["segment_id"],
                "video_id": r["video_id"],
                "channel_name": r["channel_name"] or "Nieznany kanał",
                "title": r["title"] or "(bez tytułu)",
                "upload_date": r["upload_date"],
                "upload_date_fmt": fmt_date(r["upload_date"]),
                "duration": r["duration"],
                "start_time": r["start_time"] or fmt_time(start),
                "end_time": r["end_time"] or fmt_time(end),
                "start_seconds": start,
                "end_seconds": end,
                "text": r["text"] or "",
                "word_count": r["word_count"],
                "is_jaga_related": bool(r["is_jaga_related"]),
                "relevance_score": r["relevance_score"] or 0,
                "matched_terms": parse_terms(r["matched_terms"]),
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


def _sweep_old_tmp(max_age: float = 3600) -> None:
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


def _expire_stale_clip_jobs() -> None:
    """Drop ready files past TTL; mark interrupted running jobs as error."""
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


def _validate_clip_request(req: ClipRequest) -> tuple[str, float, float] | JSONResponse:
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
    if end - start > MAX_CLIP_SECONDS:
        return _err(f"Klip może mieć maksymalnie {MAX_CLIP_SECONDS} s (5 min).", 400)
    if start > 24 * 3600:
        return _err("Czas 'Od' jest poza zakresem.", 400)
    return video_id, start, end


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
        "download_url": None,
    }
    if job["status"] == "ready":
        out["download_url"] = f"/api/clip/{job['job_id']}/download"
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
        "--force-keyframes-at-cuts",
        "-f",
        "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/best",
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
    tmp_dir, file_path, filename_or_err = _cut_clip_to_tmp(
        job["video_id"],
        float(job["start_seconds"]),
        float(job["end_seconds"]),
        job.get("title_hint"),
    )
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


@app.post("/api/clip")
def api_clip_create(req: ClipRequest):
    """Enqueue an async clip job; client polls GET /api/clip/{job_id}."""
    validated = _validate_clip_request(req)
    if isinstance(validated, JSONResponse):
        return validated
    video_id, start, end = validated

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
    conn = db_rw()
    try:
        conn.execute(
            """
            INSERT INTO panel_clip_jobs (
                job_id, video_id, start_seconds, end_seconds, title_hint,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)
            """,
            (job_id, video_id, start, end, req.title_hint, now, now),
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
                               "created_at": now, "updated_at": now})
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


@app.get("/api/clip/{job_id}/download")
def api_clip_download(job_id: str, background_tasks: BackgroundTasks):
    if not CLIP_JOB_ID_RE.match(job_id):
        return _err("Nieprawidłowy job_id.", 400)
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
    media = "video/mp4" if Path(path).suffix.lower() == ".mp4" else "application/octet-stream"
    resp = FileResponse(path, media_type=media, filename=filename)

    def _after_download() -> None:
        _cleanup(tmp_dir)
        _update_job(
            job_id,
            status="downloaded",
            file_path=None,
            tmp_dir=None,
            updated_at=_utc_now(),
        )

    background_tasks.add_task(_after_download)
    return resp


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
  .stripe{background:linear-gradient(90deg,#facc15 0 50%,#dc2626 50% 100%)}
  @keyframes spin{to{transform:rotate(360deg)}}
  .spin{animation:spin .8s linear infinite}
  @keyframes toastin{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
  .toast{animation:toastin .18s ease-out}
  .clamp4{display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
</style>
</head>
<body class="font-sans antialiased min-h-screen">
<div class="h-[3px] stripe w-full"></div>

<header class="sticky top-0 z-30 glass border-b border-zinc-800/80">
  <div class="max-w-[1600px] mx-auto px-4 sm:px-6 py-3 flex items-center gap-3">
    <div class="flex items-center gap-3 min-w-0">
      <div class="w-9 h-9 rounded-xl overflow-hidden flex shadow-lg shadow-black/40 ring-1 ring-white/10 shrink-0">
        <div class="w-1/2 bg-jaga-yellow"></div><div class="w-1/2 bg-jaga-red"></div>
      </div>
      <div class="min-w-0">
        <div class="font-semibold tracking-tight text-[15px] sm:text-base truncate">Jaga Intelligence Desk</div>
        <div class="text-[11px] text-zinc-500 truncate">Cytaty ze streamów · panel na Mikrusie</div>
      </div>
    </div>
    <div class="ml-auto hidden md:flex items-center gap-2 text-xs" id="stats"></div>
    <button id="btnCustom" class="ml-auto md:ml-2 inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 px-3 py-2 text-xs sm:text-sm font-medium text-zinc-200 whitespace-nowrap">
      <svg class="w-4 h-4 text-jaga-yellow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 5v14M5 12h14"/></svg>
      Własny link YT
    </button>
  </div>
  <div class="md:hidden max-w-[1600px] mx-auto px-4 pb-3 flex items-center gap-2 text-xs overflow-x-auto" id="statsMobile"></div>
</header>

<main class="max-w-[1600px] mx-auto px-4 sm:px-6 py-5 grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_440px] xl:grid-cols-[minmax(0,1fr)_500px] gap-5">
  <section class="min-w-0">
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
            <option value="relevance">Trafność</option>
          </select>
        </div>
      </div>
      <div id="channels" class="mt-3 flex gap-2 overflow-x-auto pb-1"></div>
    </div>

    <div class="flex items-center justify-between px-1 mb-2 text-xs text-zinc-500">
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
          <span id="iChannel" class="rounded-md bg-jaga-red/15 text-red-300 border border-jaga-red/30 px-2 py-0.5 font-medium"></span>
          <span id="iDate"></span>
          <a id="iLink" href="#" target="_blank" rel="noopener" class="ml-auto text-jaga-yellow hover:underline inline-flex items-center gap-1">Otwórz na YouTube ↗</a>
        </div>
        <h2 id="iTitle" class="mt-2 font-semibold leading-snug text-[15px]"></h2>
      </div>
      <div class="rounded-xl bg-ink-950 border border-zinc-800 p-3">
        <div class="flex items-center justify-between mb-2">
          <span id="iTime" class="font-mono text-xs rounded-md bg-zinc-800/80 text-zinc-200 px-2 py-0.5"></span>
          <button id="btnCopy" class="text-xs inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 hover:bg-zinc-800 px-2.5 py-1.5">
            <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/></svg>
            Kopiuj cytat + link
          </button>
        </div>
        <p id="iText" class="text-sm leading-relaxed text-zinc-200 whitespace-pre-wrap max-h-64 overflow-y-auto"></p>
        <div id="iTerms" class="mt-2 flex flex-wrap gap-1.5"></div>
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
        <div class="mt-2 flex items-center gap-2 text-[11px] text-zinc-500">
          <button id="btnResetCut" class="hover:text-zinc-200 underline decoration-dotted">Przywróć czasy segmentu</button>
          <button id="btnPreview" class="ml-auto hover:text-zinc-200 underline decoration-dotted">▶ Odtwórz od „Od”</button>
        </div>
        <div id="cutWarn" class="hidden mt-2 text-xs text-red-400"></div>
        <button id="btnCut" class="mt-3 w-full rounded-xl bg-jaga-yellow text-zinc-950 font-semibold py-2.5 text-sm hover:bg-yellow-300 disabled:opacity-60 disabled:cursor-not-allowed inline-flex items-center justify-center gap-2 shadow-lg shadow-yellow-500/10">
          <svg class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0 4-4m-4 4-4-4"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
          <span>Wytnij i pobierz MP4</span>
        </button>
        <div id="cutProgress" class="hidden mt-2">
          <div class="h-1 rounded-full bg-zinc-800 overflow-hidden"><div class="h-full w-1/3 bg-jaga-yellow/80 animate-pulse rounded-full"></div></div>
          <div id="cutProgressLabel" class="mt-1.5 text-[11px] text-zinc-500 text-center">Klip w kolejce na Mikrusie…</div>
        </div>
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
  </div>
</div>

<div id="toasts" class="fixed bottom-4 left-1/2 -translate-x-1/2 z-[60] flex flex-col gap-2 items-center pointer-events-none"></div>

<script>
(() => {
  const el = (id) => document.getElementById(id);
  const MAX_CLIP = 300;
  const state = { q: '', channel: '', jaga: true, sort: 'newest', offset: 0, limit: 40, total: 0, items: [], selected: null, loading: false };

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const pad = (n) => String(n).padStart(2, '0');
  const fmt = (sec) => { sec = Math.max(0, Math.floor(sec || 0)); return pad(Math.floor(sec / 3600)) + ':' + pad(Math.floor((sec % 3600) / 60)) + ':' + pad(sec % 60); };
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
  async function loadMeta() {
    try {
      const r = await api('/api/meta');
      const m = await r.json();
      if (!r.ok) throw new Error(m.error || 'Błąd');
      const stat = (label, val) => '<div class="rounded-lg border border-zinc-800 bg-ink-900 px-2.5 py-1.5 whitespace-nowrap"><span class="text-zinc-500">' + label + '</span> <span class="font-semibold text-zinc-100">' + esc(val) + '</span></div>';
      const html = stat('Filmy', m.total_videos) + stat('Segmenty o Jadze', m.total_jaga_segments) + stat('Ostatni film', m.latest_upload_date_fmt || '—');
      el('stats').innerHTML = html; el('statsMobile').innerHTML = html;
      const chips = ['<button class="chip shrink-0 rounded-full border border-zinc-800 bg-ink-950 px-3 py-1 text-xs ' + (state.channel === '' ? 'on' : 'text-zinc-400') + '" data-ch="">Wszystkie kanały</button>'];
      for (const c of m.channels) {
        const n = state.jaga ? c.jaga_segments : c.segments;
        chips.push('<button class="chip shrink-0 rounded-full border border-zinc-800 bg-ink-950 px-3 py-1 text-xs ' + (state.channel === c.channel_name ? 'on' : 'text-zinc-400') + ' hover:text-zinc-100" data-ch="' + esc(c.channel_name) + '">' + esc(c.channel_name) + ' <span class="text-zinc-500">' + n + '</span></button>');
      }
      el('channels').innerHTML = chips.join('');
    } catch (e) {
      el('resultInfo').textContent = 'Nie udało się wczytać statystyk: ' + e.message;
    }
  }

  // ---------- list ----------
  function renderToggle() {
    document.querySelectorAll('#jagaToggle button').forEach((b) => {
      const on = (b.dataset.jaga === '1') === state.jaga;
      b.className = 'px-3 py-1.5 rounded-lg ' + (on ? 'bg-zinc-800 text-jaga-yellow' : 'text-zinc-400 hover:text-zinc-200');
    });
  }
  function cardHtml(s) {
    const terms = (s.matched_terms || []).slice(0, 5).map((t) => '<span class="rounded-md bg-zinc-800/70 text-zinc-400 px-1.5 py-0.5 text-[11px]">' + esc(t) + '</span>').join('');
    const rel = s.relevance_score ? '<span class="rounded-md border border-jaga-yellow/30 bg-jaga-yellow/10 text-yellow-200 px-1.5 py-0.5 text-[11px] font-medium">★ ' + esc(s.relevance_score) + '</span>' : '';
    const jaga = s.is_jaga_related ? '' : '<span class="rounded-md border border-zinc-700 text-zinc-500 px-1.5 py-0.5 text-[11px]">spoza Jagi</span>';
    const active = state.selected && state.selected.segment_id === s.segment_id ? 'active' : '';
    return '<article class="card cursor-pointer rounded-2xl border border-zinc-800 bg-ink-900 p-3.5 sm:p-4 ' + active + '" data-id="' + s.segment_id + '">' +
      '<div class="flex items-center gap-2 text-xs flex-wrap">' +
        '<span class="rounded-md bg-jaga-red/15 text-red-300 border border-jaga-red/30 px-2 py-0.5 font-medium">' + esc(s.channel_name) + '</span>' +
        '<span class="text-zinc-500">' + esc(s.upload_date_fmt || '') + '</span>' +
        '<span class="font-mono rounded-md bg-zinc-800/80 text-zinc-200 px-2 py-0.5">' + esc(s.start_time) + ' – ' + esc(s.end_time) + '</span>' +
        rel + jaga +
      '</div>' +
      '<div class="mt-1.5 text-[13px] text-zinc-400 truncate">' + esc(s.title) + '</div>' +
      '<p class="mt-2 text-sm leading-relaxed text-zinc-200 clamp4">' + highlight(s.text, state.q) + '</p>' +
      (terms ? '<div class="mt-2 flex flex-wrap gap-1.5">' + terms + '</div>' : '') +
    '</article>';
  }
  async function loadSegments(append = false) {
    if (state.loading) return;
    state.loading = true;
    if (!append) {
      state.offset = 0;
      el('list').innerHTML = '<div class="space-y-2.5">' + [1, 2, 3].map(() => '<div class="h-28 rounded-2xl border border-zinc-800 bg-ink-900 animate-pulse"></div>').join('') + '</div>';
    }
    const p = new URLSearchParams({ q: state.q, channel: state.channel, jaga_only: state.jaga ? 'true' : 'false', limit: state.limit, offset: state.offset, sort: state.sort });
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
  function selectSegment(s) {
    state.selected = s;
    document.querySelectorAll('.card').forEach((c) => c.classList.toggle('active', Number(c.dataset.id) === s.segment_id));
    el('inspEmpty').classList.add('hidden');
    el('inspBody').classList.remove('hidden');
    el('iChannel').textContent = s.channel_name;
    el('iDate').textContent = s.upload_date_fmt || '';
    el('iTitle').textContent = s.title;
    el('iLink').href = s.youtube_url;
    el('iTime').textContent = s.start_time + ' – ' + s.end_time;
    el('iText').textContent = s.text;
    el('iTerms').innerHTML = (s.matched_terms || []).map((t) => '<span class="rounded-md bg-zinc-800/70 text-zinc-400 px-1.5 py-0.5 text-[11px]">' + esc(t) + '</span>').join('');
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
  el('btnPreview').addEventListener('click', () => {
    const [a] = cutValues();
    if (state.selected && !isNaN(a)) el('player').src = 'https://www.youtube.com/embed/' + state.selected.video_id + '?start=' + Math.floor(a) + '&autoplay=1&rel=0';
  });

  function setCutProgress(msg) {
    const n = el('cutProgressLabel');
    if (n) n.textContent = msg;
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
      if (j.status === 'downloaded') throw new Error('Klip został już pobrany.');
      await new Promise((res) => setTimeout(res, 1500));
    }
    throw new Error('Timeout oczekiwania na klip (15 min).');
  }
  async function downloadClip(videoId, start, end, titleHint, btn, progress) {
    const label = btn.querySelector('span');
    const orig = label.textContent;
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
      const job = await pollClipJob(jobId, (j) => {
        if (j.status === 'queued') { label.textContent = 'W kolejce…'; setCutProgress('Czeka w kolejce na Mikrusie…'); }
        else if (j.status === 'running') { label.textContent = 'Wycina…'; setCutProgress('Mikrus pobiera i wycina fragment (zwykle 10–60 s). Nie zamykaj karty.'); }
      });
      label.textContent = 'Pobieranie…';
      setCutProgress('Pobieranie gotowego MP4…');
      const dr = await api(job.download_url || ('/api/clip/' + encodeURIComponent(jobId) + '/download'));
      if (!dr.ok) {
        let msg = 'Błąd pobierania ' + dr.status;
        try { const jj = await dr.json(); msg = jj.error || msg; } catch (e) {}
        throw new Error(msg);
      }
      const blob = await dr.blob();
      const cd = dr.headers.get('content-disposition') || '';
      const m = cd.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i);
      const fname = m ? decodeURIComponent(m[1]) : (job.filename || ('jaga_' + videoId + '.mp4'));
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a'); a.href = url; a.download = fname; document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      toast('Klip gotowy (' + (blob.size / 1048576).toFixed(1) + ' MB) — pobieranie rozpoczęte.');
    } catch (e) {
      toast('Nie udało się wyciąć klipu: ' + e.message, 'err', 6000);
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

  // ---------- copy ----------
  el('btnCopy').addEventListener('click', async () => {
    const s = state.selected; if (!s) return;
    const text = '„' + s.text.trim() + '”\n— ' + s.channel_name + ', ' + s.title + ' [' + s.start_time + ']\n' + s.youtube_url;
    try { await navigator.clipboard.writeText(text); toast('Skopiowano cytat + link.'); }
    catch (e) {
      const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); toast('Skopiowano cytat + link.'); } catch (e2) { toast('Nie udało się skopiować.', 'err'); }
      ta.remove();
    }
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
    selectSegment({ segment_id: -1, video_id: c.id, channel_name: 'Własny link', title: 'YouTube: ' + c.id, upload_date_fmt: '', start_time: fmt(c.a), end_time: fmt(c.b), start_seconds: c.a, end_seconds: c.b, text: '(fragment z własnego linku — ustaw Od/Do w wycinarce)', matched_terms: [], youtube_url: 'https://www.youtube.com/watch?v=' + c.id + '&t=' + Math.floor(c.a) + 's' });
  });
  el('cCut').addEventListener('click', () => { const c = customCheck(); if (c) downloadClip(c.id, c.a, c.b, 'klip', el('cCut'), null); });

  // ---------- events ----------
  let deb;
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
  el('drawerClose').addEventListener('click', closeDrawer);
  el('drawerBg').addEventListener('click', closeDrawer);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { closeModal(); closeDrawer(); }
    if (e.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) { e.preventDefault(); el('search').focus(); }
  });

  renderToggle();
  placeInspector();
  loadMeta();
  loadSegments();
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
