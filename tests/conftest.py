"""Pytest fixtures: isolated temp DB and import path for scripts/."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
APPS_DIR = ROOT / "apps"
SCHEMA_PATH = ROOT / "schema.sql"
PROD_DB = ROOT / "data" / "jaga.sqlite"

for _path in (SCRIPTS_DIR, APPS_DIR):
    _s = str(_path)
    if _s not in sys.path:
        sys.path.insert(0, _s)


@pytest.fixture(autouse=True)
def tmp_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Create a temp SQLite DB from schema.sql and point JAGA_DB_PATH at it.

    Also fail the test if ``data/jaga.sqlite`` is created or its mtime changes.
    """
    existed = PROD_DB.exists()
    mtime_before = PROD_DB.stat().st_mtime if existed else None

    db_path = tmp_path / "jaga_test.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("JAGA_DB_PATH", str(db_path))
    yield db_path

    if existed:
        if not PROD_DB.exists():
            pytest.fail("Production database data/jaga.sqlite was deleted during the test")
        if PROD_DB.stat().st_mtime != mtime_before:
            pytest.fail("Production database data/jaga.sqlite was modified during the test")
    elif PROD_DB.exists():
        pytest.fail("Test created production database data/jaga.sqlite")
