"""SQLite storage helpers for Telemetry-Logger."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = "data/telemetry.db"

SCHEMA_SQL = """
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
"""


def format_timestamp(dt: datetime) -> str:
    """Format a datetime as UTC RFC 3339 with millisecond precision."""
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def resolve_db_path(db_path: str | Path | None = None) -> Path | str:
    """Resolve the SQLite database path from an argument or DB_PATH env var."""
    raw = str(db_path) if db_path is not None else os.getenv("DB_PATH", DEFAULT_DB_PATH)
    if raw == ":memory:":
        return raw
    return Path(raw)


def connect_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open (and initialize if needed) the SQLite database in WAL mode."""
    target = resolve_db_path(db_path)
    if isinstance(target, Path):
        target.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(target, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA_SQL)
    return conn


def insert_sample(conn: sqlite3.Connection, sample: dict[str, Any]) -> None:
    """Insert a single telemetry sample row."""
    recorded_at = sample["recorded_at"]
    if isinstance(recorded_at, datetime):
        recorded_at = format_timestamp(recorded_at)

    extra = sample.get("extra")
    if extra is not None and not isinstance(extra, str):
        extra = json.dumps(extra)

    conn.execute(
        """
        INSERT INTO telemetry_samples (
            recorded_at, cpu_pct, ram_used_mb,
            gpu_temp_c, gpu_util_pct, vram_used_mb,
            net_down_kbps, net_up_kbps, top_process, extra
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recorded_at,
            sample["cpu_pct"],
            sample["ram_used_mb"],
            sample.get("gpu_temp_c"),
            sample.get("gpu_util_pct"),
            sample.get("vram_used_mb"),
            sample.get("net_down_kbps"),
            sample.get("net_up_kbps"),
            sample.get("top_process"),
            extra,
        ),
    )


def insert_event(
    conn: sqlite3.Connection,
    event_type: str,
    severity: str,
    message: str,
    context: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> None:
    """Insert a system event row."""
    ts = format_timestamp(occurred_at or datetime.now(timezone.utc))
    context_json = json.dumps(context) if context is not None else None
    conn.execute(
        """
        INSERT INTO system_events (occurred_at, event_type, severity, message, context)
        VALUES (?, ?, ?, ?, ?)
        """,
        (ts, event_type, severity, message, context_json),
    )
