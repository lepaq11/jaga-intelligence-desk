#!/usr/bin/env python3
"""Copy data/jaga.sqlite to backups/jaga-YYYYMMDD-HHMMSS.sqlite."""
from __future__ import annotations

import shutil
import sys
from datetime import datetime

from common import BACKUPS_DIR, DB_PATH, setup_logging

logger = setup_logging("backup_db")


def backup_database() -> str:
    """Create a timestamped backup; return path to the new file."""
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Database not found: {DB_PATH}")

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = BACKUPS_DIR / f"jaga-{stamp}.sqlite"
    shutil.copy2(DB_PATH, dest)
    logger.info("Backup created: %s", dest)
    return str(dest)


def main() -> int:
    try:
        dest = backup_database()
        print(dest)
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error("Backup failed: %s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
