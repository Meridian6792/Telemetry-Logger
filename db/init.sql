CREATE TABLE IF NOT EXISTS telemetry_samples (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    cpu_pct         REAL NOT NULL,
    ram_used_mb     INTEGER NOT NULL,
    gpu_temp_c      INTEGER,
    gpu_util_pct    INTEGER,
    vram_used_mb    INTEGER,
    net_down_kbps   INTEGER,
    net_up_kbps     INTEGER,
    top_process     TEXT,
    extra           TEXT
);

CREATE INDEX IF NOT EXISTS idx_telemetry_recorded_at
    ON telemetry_samples (recorded_at DESC);

CREATE TABLE IF NOT EXISTS system_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    event_type      TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    message         TEXT,
    context         TEXT
);

CREATE INDEX IF NOT EXISTS idx_system_events_occurred_at
    ON system_events (occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_system_events_type_occurred
    ON system_events (event_type, occurred_at DESC);
