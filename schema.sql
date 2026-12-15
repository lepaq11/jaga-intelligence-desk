-- Jaga Intelligence Desk - database schema
-- Stage 1 MVP: YouTube Discovery

CREATE TABLE IF NOT EXISTS channels (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL,
    type        TEXT,
    active      INTEGER DEFAULT 1,
    max_latest  INTEGER DEFAULT 3
);

CREATE TABLE IF NOT EXISTS videos (
    video_id          TEXT PRIMARY KEY,
    channel_id        TEXT,
    channel_name      TEXT,
    source_kind       TEXT,
    source_url        TEXT,
    title             TEXT,
    url               TEXT,
    upload_date       TEXT,
    duration          INTEGER,
    discovered_at     TEXT,
    status            TEXT DEFAULT 'discovered',
    transcript_status TEXT DEFAULT 'not_started',
    transcript_path   TEXT,
    processed_at      TEXT,
    live_status       TEXT,
    scheduled_start   TEXT,
    subtitle_diagnostic TEXT,
    skip_reason       TEXT,
    process_attempts  INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (channel_id) REFERENCES channels(id)
);

CREATE INDEX IF NOT EXISTS idx_videos_channel_id ON videos(channel_id);
CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);

CREATE TABLE IF NOT EXISTS transcript_cues (
    cue_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id       TEXT NOT NULL,
    start_time     TEXT NOT NULL,
    end_time       TEXT NOT NULL,
    start_seconds  REAL NOT NULL,
    end_seconds    REAL NOT NULL,
    text           TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    UNIQUE(video_id, start_time, end_time, text),
    FOREIGN KEY (video_id) REFERENCES videos(video_id)
);

CREATE INDEX IF NOT EXISTS idx_transcript_cues_video_id
ON transcript_cues(video_id);

CREATE INDEX IF NOT EXISTS idx_transcript_cues_start_seconds
ON transcript_cues(start_seconds);

CREATE TABLE IF NOT EXISTS transcript_segments (
    segment_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id          TEXT NOT NULL,
    start_time        TEXT NOT NULL,
    end_time          TEXT NOT NULL,
    start_seconds     REAL NOT NULL,
    end_seconds       REAL NOT NULL,
    text              TEXT NOT NULL,
    word_count        INTEGER NOT NULL,
    char_count        INTEGER NOT NULL,
    is_jaga_related   INTEGER DEFAULT 0,
    relevance_score   INTEGER DEFAULT 0,
    matched_terms     TEXT,
    claims_status     TEXT DEFAULT 'pending',
    segment_source    TEXT DEFAULT 'auto',
    manual_timestamp  TEXT,
    manual_note       TEXT,
    created_at        TEXT NOT NULL,
    UNIQUE(video_id, start_time, end_time, text),
    FOREIGN KEY (video_id) REFERENCES videos(video_id)
);

CREATE INDEX IF NOT EXISTS idx_transcript_segments_video_id
ON transcript_segments(video_id);

CREATE INDEX IF NOT EXISTS idx_transcript_segments_start_seconds
ON transcript_segments(start_seconds);

CREATE INDEX IF NOT EXISTS idx_transcript_segments_is_jaga_related
ON transcript_segments(is_jaga_related);

CREATE TABLE IF NOT EXISTS transcript_claims (
    claim_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id        INTEGER NOT NULL,
    video_id          TEXT NOT NULL,

    channel_name      TEXT,
    video_title       TEXT,
    video_url         TEXT,

    start_time        TEXT NOT NULL,
    end_time          TEXT NOT NULL,
    start_seconds     REAL NOT NULL,
    end_seconds       REAL NOT NULL,

    topic             TEXT,
    claim             TEXT NOT NULL,
    claim_type        TEXT,
    quote             TEXT,

    entities          TEXT,
    people            TEXT,
    clubs             TEXT,

    tone              TEXT,
    confidence        TEXT,
    importance_score  INTEGER,
    action            TEXT,

    tweet_draft       TEXT,
    article_angle     TEXT,
    clip_command      TEXT,

    source_model      TEXT DEFAULT 'mock',
    status            TEXT DEFAULT 'new',
    validation_warning TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT,

    FOREIGN KEY (segment_id) REFERENCES transcript_segments(segment_id),
    FOREIGN KEY (video_id) REFERENCES videos(video_id)
);

CREATE INDEX IF NOT EXISTS idx_transcript_claims_segment_id
ON transcript_claims(segment_id);

CREATE INDEX IF NOT EXISTS idx_transcript_claims_video_id
ON transcript_claims(video_id);

CREATE INDEX IF NOT EXISTS idx_transcript_claims_importance_score
ON transcript_claims(importance_score);

CREATE INDEX IF NOT EXISTS idx_transcript_claims_status
ON transcript_claims(status);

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

CREATE TABLE IF NOT EXISTS article_drafts (
    article_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT,
    lead          TEXT,
    body          TEXT,
    summary       TEXT,
    angle         TEXT,
    status        TEXT DEFAULT 'draft',
    draft_key     TEXT,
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

CREATE TABLE IF NOT EXISTS claim_assets (
    asset_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id        INTEGER NOT NULL,
    video_id        TEXT NOT NULL,
    asset_type      TEXT NOT NULL,
    local_path      TEXT,
    file_size_bytes INTEGER,
    drive_file_id   TEXT,
    drive_url       TEXT,
    drive_folder_id TEXT,
    status          TEXT DEFAULT 'pending',
    error_message   TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT,
    FOREIGN KEY (claim_id) REFERENCES transcript_claims(claim_id)
);

CREATE INDEX IF NOT EXISTS idx_claim_assets_claim_id
ON claim_assets(claim_id);

CREATE INDEX IF NOT EXISTS idx_claim_assets_status
ON claim_assets(status);

-- AI cleanup of transcript segments (Gemini); original text stays on transcript_segments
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

-- Daily digest „Co mówiono o Jadze”
CREATE TABLE IF NOT EXISTS digests (
    digest_date     TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    materials_count INTEGER NOT NULL DEFAULT 0,
    content_json    TEXT,
    model           TEXT,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_digests_created_at ON digests(created_at);
