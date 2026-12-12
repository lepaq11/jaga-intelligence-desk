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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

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
STREAM_DATE_FETCH_TIMEOUT = 45
STREAM_DATE_BACKFILL_LIMIT = 15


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


def fetch_stream_upload_date(
    video_id: str,
    *,
    url: str | None = None,
    timeout: int = STREAM_DATE_FETCH_TIMEOUT,
) -> str | None:
    """Probe a single video for its real stream/transmission date via yt-dlp."""
    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return None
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
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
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


def update_video_upload_date(conn: sqlite3.Connection, video_id: str, upload_date: str) -> None:
    conn.execute(
        "UPDATE videos SET upload_date = ? WHERE video_id = ?",
        (upload_date, video_id),
    )
