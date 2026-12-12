"""Shared helpers: project paths, logging and config loading.

All paths are resolved relative to the project root so the scripts work
regardless of the current working directory or absolute install location.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

_log = logging.getLogger("common")

# Project root = parent of the "scripts" directory that holds this file.
PROJECT_ROOT = Path(__file__).resolve().parent.parent

CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
TRANSCRIPTS_DIR = PROJECT_ROOT / "transcripts"
RAW_TRANSCRIPTS_DIR = TRANSCRIPTS_DIR / "raw"

SCHEMA_PATH = PROJECT_ROOT / "schema.sql"
CHANNELS_CONFIG_PATH = CONFIG_DIR / "channels.yaml"
DB_PATH = DATA_DIR / "jaga.sqlite"
BACKUPS_DIR = PROJECT_ROOT / "backups"
DB_PATH_ENV = "JAGA_DB_PATH"


def resolve_db_path() -> Path:
    """Production DB, or override from JAGA_DB_PATH (tests / tooling)."""
    override = os.environ.get(DB_PATH_ENV, "").strip()
    if override:
        return Path(override)
    return DB_PATH


def assert_not_production_db(db_path: Path) -> None:
    """Refuse to run destructive test setup on the live database."""
    if db_path.resolve() == DB_PATH.resolve():
        raise RuntimeError(
            f"Refusing to use production database at {DB_PATH}. "
            f"Tests must use a temporary database (see create_test_database())."
        )


def create_test_database() -> Path:
    """Create an isolated SQLite file under the system temp dir with schema applied."""
    fd, name = tempfile.mkstemp(suffix=".sqlite", prefix="jaga_test_")
    os.close(fd)
    path = Path(name)
    assert_not_production_db(path)
    conn = sqlite3.connect(path)
    try:
        if SCHEMA_PATH.exists():
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            conn.commit()
    finally:
        conn.close()
    return path


def setup_logging(name: str) -> logging.Logger:
    """Configure logging to both stderr and a per-script log file.

    Logs go to stderr (not stdout) so that the JSON emitted on stdout by the
    discovery script stays clean and parseable by n8n.
    """
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    stream_handler = logging.StreamHandler()  # defaults to stderr
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    file_handler = logging.FileHandler(LOGS_DIR / f"{name}.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    return logger


def load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML file and return its parsed contents as a dict."""
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected a mapping at the top level of {path}")
    return data


def connect_db(db_path: Path | None = None) -> sqlite3.Connection:
    """Open a SQLite connection with row access by column name."""
    path = db_path if db_path is not None else resolve_db_path()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


# --------------------------------------------------------------------------- #
# Stream transmission dates (YYYYMMDD)
# --------------------------------------------------------------------------- #
_YYYYMMDD_RE = re.compile(r"^\d{8}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STREAM_DATE_FETCH_TIMEOUT = 45
STREAM_DATE_HTML_TIMEOUT = 10
STREAM_DATE_BACKFILL_LIMIT = 50
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
# Prefer broadcast start, then publish, then upload — all as ISO YYYY-MM-DD in page JSON-LD.
_WATCH_HTML_DATE_PATTERNS = (
    re.compile(r'"startDate"\s*:\s*"(\d{4}-\d{2}-\d{2})'),
    re.compile(r'"publishDate"\s*:\s*"(\d{4}-\d{2}-\d{2})'),
    re.compile(r'"uploadDate"\s*:\s*"(\d{4}-\d{2}-\d{2})'),
)


def _iso_date_to_yyyymmdd(value: str) -> str | None:
    text = (value or "").strip()
    if not _ISO_DATE_RE.fullmatch(text):
        return None
    return text.replace("-", "")


def _epoch_to_yyyymmdd(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            epoch = int(value)
        else:
            text = str(value).strip()
            if not text or text.lower() in {"na", "none", "null"}:
                return None
            if not text.lstrip("-").isdigit():
                return None
            epoch = int(text)
        if epoch > 1_000_000_000_000:
            epoch //= 1000
        if epoch <= 0:
            return None
        return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y%m%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _yyyymmdd_from_raw(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in {"", "na", "none", "null"}:
        return None
    if len(text) >= 8 and text[:8].isdigit() and _YYYYMMDD_RE.match(text[:8]):
        return text[:8]
    return None


def normalize_stream_upload_date(
    *,
    release_date: Any = None,
    upload_date: Any = None,
    release_timestamp: Any = None,
    timestamp: Any = None,
) -> str | None:
    """Prefer stream release_* fields, then upload_date / timestamp → YYYYMMDD."""
    for raw in (release_date, upload_date):
        parsed = _yyyymmdd_from_raw(raw)
        if parsed:
            return parsed
    for raw in (release_timestamp, timestamp):
        parsed = _epoch_to_yyyymmdd(raw)
        if parsed:
            return parsed
    return None


def normalize_stream_upload_date_from_mapping(data: dict[str, Any] | None) -> str | None:
    if not data:
        return None
    return normalize_stream_upload_date(
        release_date=data.get("release_date"),
        upload_date=data.get("upload_date"),
        release_timestamp=data.get("release_timestamp"),
        timestamp=data.get("timestamp"),
    )


def youtube_watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _yt_dlp_env() -> dict[str, str]:
    """Ensure yt-dlp finds Deno / venv binaries on Mikrus."""
    env = dict(os.environ)
    parts = [
        str(PROJECT_ROOT / ".venv" / "bin"),
        "/root/.deno/bin",
        env.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
    ]
    env["PATH"] = ":".join(p for p in parts if p)
    return env


def _fetch_stream_upload_date_from_html(
    video_id: str,
    *,
    url: str | None = None,
    timeout: int = STREAM_DATE_HTML_TIMEOUT,
) -> str | None:
    """Fast path: scrape startDate / publishDate / uploadDate from the watch page."""
    target = (url or "").strip() or youtube_watch_url(video_id)
    req = urllib.request.Request(
        target,
        headers={
            "User-Agent": _BROWSER_UA,
            "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            # Watch pages are HTML; decode lossily so rare encoding glitches don't abort.
            raw = resp.read()
            html = raw.decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        _log.info("HTML date fetch failed for %s: %s", video_id, exc)
        return None
    for pattern in _WATCH_HTML_DATE_PATTERNS:
        match = pattern.search(html)
        if not match:
            continue
        dated = _iso_date_to_yyyymmdd(match.group(1))
        if dated:
            return dated
    return None


def _fetch_stream_upload_date_via_ytdlp(
    video_id: str,
    *,
    url: str | None = None,
    timeout: int = STREAM_DATE_FETCH_TIMEOUT,
) -> str | None:
    """Fallback: single-video yt-dlp metadata probe."""
    target = (url or "").strip() or youtube_watch_url(video_id)
    cmd = [
        "yt-dlp",
        "--skip-download",
        "--no-warnings",
        "--print",
        "%(release_date)s|%(upload_date)s|%(release_timestamp)s|%(timestamp)s",
        target,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_yt_dlp_env(),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        _log.warning("yt-dlp date probe failed for %s: %s", video_id, exc)
        return None
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        _log.warning(
            "yt-dlp date probe exit=%s for %s: %s",
            result.returncode,
            video_id,
            err[-800:] if err else "(no stderr)",
        )
    line = (result.stdout or "").strip().splitlines()
    if not line:
        return None
    parts = line[0].split("|")
    while len(parts) < 4:
        parts.append("")
    return normalize_stream_upload_date(
        release_date=parts[0],
        upload_date=parts[1],
        release_timestamp=parts[2],
        timestamp=parts[3],
    )


def fetch_stream_upload_date(
    video_id: str,
    *,
    url: str | None = None,
    timeout: int = STREAM_DATE_FETCH_TIMEOUT,
) -> str | None:
    """Resolve real stream/transmission date: HTML first, then yt-dlp fallback."""
    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return None
    dated = _fetch_stream_upload_date_from_html(video_id, url=url)
    if dated:
        return dated
    return _fetch_stream_upload_date_via_ytdlp(video_id, url=url, timeout=timeout)


def update_video_upload_date(conn: sqlite3.Connection, video_id: str, upload_date: str) -> None:
    conn.execute(
        "UPDATE videos SET upload_date = ? WHERE video_id = ?",
        (upload_date, video_id),
    )
