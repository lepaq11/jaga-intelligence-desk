#!/usr/bin/env python3
"""Initialize the SQLite database and load channels from channels.yaml.

Safe to run multiple times: schema uses IF NOT EXISTS and channels are
upserted, so re-running does not create duplicates.
"""
from __future__ import annotations

import sqlite3
import sys

from common import (
    CHANNELS_CONFIG_PATH,
    DATA_DIR,
    DB_PATH,
    SCHEMA_PATH,
    connect_db,
    load_yaml,
    setup_logging,
)

logger = setup_logging("init_db")


def apply_schema(conn: sqlite3.Connection) -> None:
    """Execute the SQL schema file against the connection."""
    if not SCHEMA_PATH.exists():
        raise FileNotFoundError(f"Schema file not found: {SCHEMA_PATH}")
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(sql)
    conn.commit()
    logger.info("Schema applied from %s", SCHEMA_PATH)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    cur = conn.execute(f"PRAGMA table_info({table_name})")
    return {row[1] for row in cur.fetchall()}


def migrate_videos_columns(conn: sqlite3.Connection) -> None:
    """Ensure optional source columns exist on already-created databases."""
    columns = _table_columns(conn, "videos")
    if "source_kind" not in columns:
        conn.execute("ALTER TABLE videos ADD COLUMN source_kind TEXT")
        logger.info("Migration applied: added videos.source_kind")
    if "source_url" not in columns:
        conn.execute("ALTER TABLE videos ADD COLUMN source_url TEXT")
        logger.info("Migration applied: added videos.source_url")
    if "live_status" not in columns:
        conn.execute("ALTER TABLE videos ADD COLUMN live_status TEXT")
        logger.info("Migration applied: added videos.live_status")
    if "scheduled_start" not in columns:
        conn.execute("ALTER TABLE videos ADD COLUMN scheduled_start TEXT")
        logger.info("Migration applied: added videos.scheduled_start")
    if "subtitle_diagnostic" not in columns:
        conn.execute("ALTER TABLE videos ADD COLUMN subtitle_diagnostic TEXT")
        logger.info("Migration applied: added videos.subtitle_diagnostic")
    if "skip_reason" not in columns:
        conn.execute("ALTER TABLE videos ADD COLUMN skip_reason TEXT")
        logger.info("Migration applied: added videos.skip_reason")
    if "process_attempts" not in columns:
        conn.execute(
            "ALTER TABLE videos ADD COLUMN process_attempts INTEGER NOT NULL DEFAULT 0"
        )
        logger.info("Migration applied: added videos.process_attempts")
    conn.commit()


def migrate_workflow_jobs_table(conn: sqlite3.Connection) -> None:
    """Ensure workflow_jobs exists (GUI job tracking)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS workflow_jobs (
            job_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id    TEXT NOT NULL,
            step        TEXT NOT NULL,
            command     TEXT,
            status      TEXT NOT NULL,
            return_code INTEGER,
            stdout      TEXT,
            stderr      TEXT,
            started_at  TEXT NOT NULL,
            finished_at TEXT,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_workflow_jobs_video_id
        ON workflow_jobs(video_id);
        CREATE INDEX IF NOT EXISTS idx_workflow_jobs_status
        ON workflow_jobs(status);
        """
    )
    conn.commit()
    logger.info("Migration checked: workflow_jobs table")


def migrate_segments_columns(conn: sqlite3.Connection) -> None:
    """Ensure optional columns exist on already-created transcript_segments tables."""
    columns = _table_columns(conn, "transcript_segments")
    if not columns:
        logger.info("Migration checked: transcript_segments (table missing)")
        return
    if "claims_status" not in columns:
        conn.execute(
            "ALTER TABLE transcript_segments ADD COLUMN claims_status TEXT DEFAULT 'pending'"
        )
        logger.info("Migration applied: added transcript_segments.claims_status")
    columns = _table_columns(conn, "transcript_segments")
    if "segment_source" not in columns:
        conn.execute(
            "ALTER TABLE transcript_segments ADD COLUMN segment_source TEXT DEFAULT 'auto'"
        )
        logger.info("Migration applied: added transcript_segments.segment_source")
    columns = _table_columns(conn, "transcript_segments")
    if "manual_timestamp" not in columns:
        conn.execute("ALTER TABLE transcript_segments ADD COLUMN manual_timestamp TEXT")
        logger.info("Migration applied: added transcript_segments.manual_timestamp")
    columns = _table_columns(conn, "transcript_segments")
    if "manual_note" not in columns:
        conn.execute("ALTER TABLE transcript_segments ADD COLUMN manual_note TEXT")
        logger.info("Migration applied: added transcript_segments.manual_note")
    conn.commit()
    logger.info("Migration checked: transcript_segments editorial columns")


def migrate_claims_columns(conn: sqlite3.Connection) -> None:
    """Ensure optional editorial columns exist on transcript_claims (idempotent)."""
    columns = _table_columns(conn, "transcript_claims")
    if not columns:
        logger.info("Migration checked: transcript_claims (table missing)")
        return
    if "validation_warning" not in columns:
        conn.execute("ALTER TABLE transcript_claims ADD COLUMN validation_warning TEXT")
        conn.commit()
        logger.info("Migration applied: added transcript_claims.validation_warning")
    logger.info("Migration checked: transcript_claims.validation_warning")
    columns = _table_columns(conn, "transcript_claims")
    if "updated_at" not in columns:
        conn.execute("ALTER TABLE transcript_claims ADD COLUMN updated_at TEXT")
        conn.commit()
        logger.info("Migration applied: added transcript_claims.updated_at")
    logger.info("Migration checked: transcript_claims.updated_at")


def migrate_segment_cleanups_table(conn: sqlite3.Connection) -> None:
    """Ensure segment_cleanups exists with key_sentences/reason columns (idempotent)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS segment_cleanups (
            segment_id         INTEGER PRIMARY KEY,
            cleaned_text       TEXT,
            corrections_json   TEXT,
            key_sentences_json TEXT,
            model              TEXT,
            prompt_version     TEXT,
            input_hash         TEXT,
            status             TEXT NOT NULL DEFAULT 'ok',
            summary_status     TEXT,
            summary_reason     TEXT,
            reason             TEXT,
            attempts           INTEGER NOT NULL DEFAULT 0,
            created_at         TEXT NOT NULL,
            FOREIGN KEY (segment_id) REFERENCES transcript_segments(segment_id)
        );
        CREATE INDEX IF NOT EXISTS idx_segment_cleanups_status
        ON segment_cleanups(status);
        CREATE INDEX IF NOT EXISTS idx_segment_cleanups_hash
        ON segment_cleanups(input_hash, prompt_version);
        """
    )
    for col, ddl, label in (
        (
            "key_sentences_json",
            "ALTER TABLE segment_cleanups ADD COLUMN key_sentences_json TEXT",
            "key_sentences_json",
        ),
        (
            "summary_status",
            "ALTER TABLE segment_cleanups ADD COLUMN summary_status TEXT",
            "summary_status",
        ),
        (
            "summary_reason",
            "ALTER TABLE segment_cleanups ADD COLUMN summary_reason TEXT",
            "summary_reason",
        ),
        ("reason", "ALTER TABLE segment_cleanups ADD COLUMN reason TEXT", "reason"),
        (
            "attempts",
            "ALTER TABLE segment_cleanups ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
            "attempts",
        ),
    ):
        columns = _table_columns(conn, "segment_cleanups")
        if columns and col not in columns:
            conn.execute(ddl)
            logger.info("Migration applied: added segment_cleanups.%s", label)
    conn.commit()
    logger.info("Migration checked: segment_cleanups")


def migrate_digests_table(conn: sqlite3.Connection) -> None:
    """Ensure digests table exists (idempotent)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS digests (
            digest_date     TEXT PRIMARY KEY,
            status          TEXT NOT NULL,
            materials_count INTEGER NOT NULL DEFAULT 0,
            content_json    TEXT,
            model           TEXT,
            created_at      TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_digests_created_at ON digests(created_at);
        """
    )
    conn.commit()
    logger.info("Migration checked: digests")


def migrate_article_tables(conn: sqlite3.Connection) -> None:
    """Ensure article workspace tables exist (idempotent)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS article_drafts (
            article_id    INTEGER PRIMARY KEY AUTOINCREMENT,
            title         TEXT,
            lead          TEXT,
            body          TEXT,
            summary       TEXT,
            angle         TEXT,
            status        TEXT DEFAULT 'draft',
            source_model  TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT,
            exported_at   TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_article_drafts_status
        ON article_drafts(status);

        CREATE TABLE IF NOT EXISTS article_draft_claims (
            article_id  INTEGER NOT NULL,
            claim_id    INTEGER NOT NULL,
            position    INTEGER DEFAULT 0,
            PRIMARY KEY (article_id, claim_id),
            FOREIGN KEY (article_id) REFERENCES article_drafts(article_id),
            FOREIGN KEY (claim_id) REFERENCES transcript_claims(claim_id)
        );
        CREATE INDEX IF NOT EXISTS idx_article_draft_claims_claim_id
        ON article_draft_claims(claim_id);
        """
    )
    conn.commit()
    columns = _table_columns(conn, "article_drafts")
    if columns:
        if "draft_key" not in columns:
            conn.execute("ALTER TABLE article_drafts ADD COLUMN draft_key TEXT")
            conn.commit()
            logger.info("Migration applied: added article_drafts.draft_key")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_article_drafts_draft_key "
            "ON article_drafts(draft_key)"
        )
        conn.commit()
    logger.info("Migration checked: article_drafts")
    logger.info("Migration checked: article_draft_claims")


def load_channels(conn: sqlite3.Connection) -> int:
    """Insert/update channels from channels.yaml. Returns count processed."""
    config = load_yaml(CHANNELS_CONFIG_PATH)
    channels = config.get("channels", [])
    if not channels:
        logger.warning("No channels found in %s", CHANNELS_CONFIG_PATH)
        return 0

    rows = []
    for ch in channels:
        sources = ch.get("sources") or []
        default_url = ch.get("url")
        if not default_url and isinstance(sources, list) and sources:
            default_url = sources[0].get("url")
        if not default_url:
            logger.warning("Skipping channel %s: missing both url and sources", ch.get("id"))
            continue

        rows.append(
            (
                ch["id"],
                ch["name"],
                default_url,
                ch.get("type"),
                1 if ch.get("active", True) else 0,
                int(ch.get("max_latest", 3)),
            )
        )

    # Upsert so re-running keeps a single row per channel id.
    conn.executemany(
        """
        INSERT INTO channels (id, name, url, type, active, max_latest)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            url = excluded.url,
            type = excluded.type,
            active = excluded.active,
            max_latest = excluded.max_latest
        """,
        rows,
    )
    conn.commit()
    logger.info("Loaded %d channel(s) into the database", len(rows))
    return len(rows)


def main() -> int:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        logger.info("Using database at %s", DB_PATH)

        conn = connect_db()
        try:
            apply_schema(conn)
            migrate_videos_columns(conn)
            migrate_segments_columns(conn)
            migrate_claims_columns(conn)
            migrate_workflow_jobs_table(conn)
            migrate_article_tables(conn)
            migrate_segment_cleanups_table(conn)
            migrate_digests_table(conn)
            load_channels(conn)
        finally:
            conn.close()

        logger.info("Database initialization complete")
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level guard for a CLI script
        logger.exception("Database initialization failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
