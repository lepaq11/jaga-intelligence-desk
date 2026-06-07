#!/usr/bin/env python3
"""Copy data/jaga.sqlite to backups/jaga-YYYYMMDD-HHMMSS.sqlite."""
from __future__ import annotations

import argparse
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


def prune_old_backups(keep_last: int) -> int:
    """Delete older backups, keeping the newest *keep_last* files. Returns count removed."""
    if keep_last < 1:
        raise ValueError("--keep-last must be at least 1")

    files = sorted(
        BACKUPS_DIR.glob("jaga-*.sqlite"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for old in files[keep_last:]:
        old.unlink()
        logger.info("Removed old backup: %s", old)
        removed += 1
    return removed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backup data/jaga.sqlite to backups/jaga-YYYYMMDD-HHMMSS.sqlite."
    )
    parser.add_argument(
        "--keep-last",
        type=int,
        metavar="N",
        default=None,
        help=(
            "After backup, delete older files and keep only the newest N backups "
            "(default: do not delete any existing backups)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        dest = backup_database()
        if args.keep_last is not None:
            removed = prune_old_backups(args.keep_last)
            if removed:
                logger.info("Pruned %d old backup(s); kept last %d", removed, args.keep_last)
        print(dest)
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error("Backup failed: %s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
