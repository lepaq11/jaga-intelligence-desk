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
