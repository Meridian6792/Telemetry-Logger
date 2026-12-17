CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE telemetry_samples (
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    cpu_pct         REAL NOT NULL,
    ram_used_mb     INTEGER NOT NULL,
    gpu_temp_c      SMALLINT,
    gpu_util_pct    SMALLINT,
    vram_used_mb    INTEGER,
    net_down_kbps   INTEGER,
    net_up_kbps     INTEGER,
    top_process     TEXT,
    extra           JSONB
);

CREATE INDEX idx_telemetry_recorded_at
    ON telemetry_samples (recorded_at DESC);

CREATE TABLE system_events (
    id              BIGSERIAL PRIMARY KEY,
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    event_type      TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    message         TEXT,
    context         JSONB,
    embedding       VECTOR(768)
);

CREATE TABLE daily_digests (
    digest_date     DATE PRIMARY KEY,
    stats_json      JSONB NOT NULL,
    summary_text    TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Read-only role for Text-to-SQL queries
CREATE ROLE telemetry_reader WITH LOGIN PASSWORD 'reader_pass';
GRANT CONNECT ON DATABASE telemetry TO telemetry_reader;
GRANT USAGE ON SCHEMA public TO telemetry_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO telemetry_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO telemetry_reader;
ALTER ROLE telemetry_reader SET statement_timeout = '5s';
