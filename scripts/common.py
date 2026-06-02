"""Shared helpers: project paths, logging and config loading.

All paths are resolved relative to the project root so the scripts work
regardless of the current working directory or absolute install location.
"""
from __future__ import annotations

import logging
import sqlite3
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


def connect_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with row access by column name."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn
