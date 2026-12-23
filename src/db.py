"""SQLite storage helpers for Telemetry-Logger."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = "data/telemetry.db"
CURRENT_SCHEMA_VERSION = 1

# Incremental SQL migrations keyed by target user_version (for versions > 1).
MIGRATIONS: list[tuple[int, str]] = []


def find_repo_root() -> Path:
    """Return the repository root containing `db/init.sql` and `src/`."""
    return Path(__file__).resolve().parent.parent


def load_schema_sql() -> str:
    """Load the canonical SQLite DDL from `db/init.sql`."""
    schema_path = find_repo_root() / "db" / "init.sql"
    return schema_path.read_text(encoding="utf-8")


def format_timestamp(dt: datetime) -> str:
    """Format a datetime as UTC RFC 3339 with millisecond precision."""
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def resolve_db_path(db_path: str | Path | None = None) -> Path | str:
    """Resolve the SQLite database path from an argument or DB_PATH env var.

    Relative paths are always anchored to the repository root so Python and
    the Rust TUI agree on the same file regardless of working directory.
    """
    raw = str(db_path) if db_path is not None else os.getenv("DB_PATH", DEFAULT_DB_PATH)
    if raw == ":memory:":
        return raw
    path = Path(raw)
    if not path.is_absolute():
        return find_repo_root() / path
    return path


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Ensure base schema and any incremental migrations are applied."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < 1:
        conn.executescript(load_schema_sql())
        conn.execute("PRAGMA user_version = 1")
        version = 1

    for target_version, sql in MIGRATIONS:
        if version < target_version:
            conn.executescript(sql)
            conn.execute(f"PRAGMA user_version = {int(target_version)}")
            version = target_version

    return version


def connect_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open (and initialize/migrate if needed) the SQLite database in WAL mode."""
    target = resolve_db_path(db_path)
    if isinstance(target, Path):
        target.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(target, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    apply_migrations(conn)
    return conn


def prune_old_records(
    conn: sqlite3.Connection,
    retention_days: int,
    *,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Delete samples and events older than `retention_days`.

    Returns `(samples_deleted, events_deleted)`. Passing `retention_days <= 0`
    disables pruning and returns `(0, 0)`.
    """
    if retention_days <= 0:
        return 0, 0

    reference = now or datetime.now(timezone.utc)
    cutoff = format_timestamp(reference - timedelta(days=retention_days))

    cur_samples = conn.execute(
        "DELETE FROM telemetry_samples WHERE recorded_at < ?",
        (cutoff,),
    )
    cur_events = conn.execute(
        "DELETE FROM system_events WHERE occurred_at < ?",
        (cutoff,),
    )
    samples_deleted = cur_samples.rowcount if cur_samples.rowcount != -1 else 0
    events_deleted = cur_events.rowcount if cur_events.rowcount != -1 else 0

    if samples_deleted > 0 or events_deleted > 0:
        conn.execute("PRAGMA optimize")

    return samples_deleted, events_deleted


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
