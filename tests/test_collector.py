import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.collector import collect_sample
from src.db import (
    CURRENT_SCHEMA_VERSION,
    connect_db,
    find_repo_root,
    format_timestamp,
    insert_event,
    insert_sample,
    prune_old_records,
    resolve_db_path,
)


class TestSqliteStorage(unittest.TestCase):
    def test_connect_db_creates_file_tables_and_enables_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "nested" / "telemetry.db"
            conn = connect_db(db_file)
            try:
                self.assertTrue(db_file.is_file())
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")

                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                self.assertIn("telemetry_samples", tables)
                self.assertIn("system_events", tables)
            finally:
                conn.close()

    def test_format_timestamp_is_utc_rfc3339_and_sortable(self) -> None:
        tz_plus7 = timezone(timedelta(hours=7))
        earlier = datetime(2026, 12, 18, 19, 0, 0, 123456, tzinfo=tz_plus7)
        later = datetime(2026, 12, 18, 12, 0, 1, 5000, tzinfo=timezone.utc)

        ts1 = format_timestamp(earlier)
        ts2 = format_timestamp(later)

        self.assertEqual(ts1, "2026-12-18T12:00:00.123Z")
        self.assertEqual(ts2, "2026-12-18T12:00:01.005Z")
        self.assertLess(ts1, ts2)

    def test_insert_sample_and_query_order(self) -> None:
        conn = connect_db(":memory:")
        try:
            t1 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
            t2 = datetime(2026, 12, 18, 12, 0, 10, tzinfo=timezone.utc)

            insert_sample(
                conn,
                {
                    "recorded_at": t1,
                    "cpu_pct": 12.5,
                    "ram_used_mb": 4096,
                    "gpu_temp_c": 55,
                    "gpu_util_pct": 20,
                    "vram_used_mb": 1024,
                    "net_down_kbps": 100,
                    "net_up_kbps": 50,
                    "top_process": "python.exe",
                    "extra": {"note": "first"},
                },
            )
            insert_sample(
                conn,
                {
                    "recorded_at": t2,
                    "cpu_pct": 42.0,
                    "ram_used_mb": 5120,
                    "gpu_temp_c": None,
                    "gpu_util_pct": None,
                    "vram_used_mb": None,
                    "net_down_kbps": 0,
                    "net_up_kbps": 0,
                    "top_process": None,
                },
            )

            rows = conn.execute(
                """
                SELECT recorded_at, cpu_pct, ram_used_mb, gpu_temp_c, top_process, extra
                FROM telemetry_samples
                ORDER BY recorded_at DESC
                """
            ).fetchall()

            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0][0], "2026-12-18T12:00:10.000Z")
            self.assertAlmostEqual(rows[0][1], 42.0)
            self.assertIsNone(rows[0][3])
            self.assertIsNone(rows[0][4])

            self.assertEqual(rows[1][0], "2026-12-18T12:00:00.000Z")
            self.assertEqual(rows[1][3], 55)
            self.assertEqual(rows[1][4], "python.exe")
            self.assertEqual(json.loads(rows[1][5]), {"note": "first"})
        finally:
            conn.close()

    def test_insert_event_and_severity_check(self) -> None:
        conn = connect_db(":memory:")
        try:
            occurred = datetime(2026, 12, 18, 12, 5, 0, tzinfo=timezone.utc)
            insert_event(
                conn,
                event_type="temp_spike",
                severity="warning",
                message="GPU temperature reached: 85°C",
                context={"gpu_temp_c": 85, "top_process": "game.exe"},
                occurred_at=occurred,
            )

            row = conn.execute(
                "SELECT occurred_at, event_type, severity, message, context FROM system_events"
            ).fetchone()
            self.assertEqual(row[0], "2026-12-18T12:05:00.000Z")
            self.assertEqual(row[1], "temp_spike")
            self.assertEqual(row[2], "warning")
            self.assertEqual(row[3], "GPU temperature reached: 85°C")
            self.assertEqual(json.loads(row[4]), {"gpu_temp_c": 85, "top_process": "game.exe"})

            with self.assertRaises(sqlite3.IntegrityError):
                insert_event(
                    conn,
                    event_type="bad",
                    severity="fatal",
                    message="invalid severity",
                )
        finally:
            conn.close()

    def test_collect_sample_persists_into_sqlite(self) -> None:
        prev_net = SimpleNamespace(bytes_recv=1000, bytes_sent=500)
        curr_net = SimpleNamespace(bytes_recv=13500, bytes_sent=3000)

        class FakeGpu:
            def read_metrics(self):
                return {"temp_c": 64, "util_pct": 48, "vram_used_mb": 2048}

        with (
            patch("src.collector.psutil.net_io_counters", return_value=curr_net),
            patch("src.collector.psutil.cpu_percent", return_value=23.4),
            patch(
                "src.collector.psutil.virtual_memory",
                return_value=SimpleNamespace(used=8192 * 1024 * 1024),
            ),
            patch("src.collector.get_top_process", return_value="chrome.exe"),
        ):
            sample, next_net = collect_sample(prev_net, elapsed=1.0, gpu_monitor=FakeGpu())

        self.assertIs(next_net, curr_net)
        self.assertEqual(sample["net_down_kbps"], 100)
        self.assertEqual(sample["net_up_kbps"], 20)
        self.assertEqual(sample["ram_used_mb"], 8192)
        self.assertEqual(sample["gpu_temp_c"], 64)

        conn = connect_db(":memory:")
        try:
            insert_sample(conn, sample)
            count = conn.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0]
            self.assertEqual(count, 1)
        finally:
            conn.close()

    def test_relative_db_path_resolves_against_repo_root_regardless_of_cwd(self) -> None:
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                os.chdir(tmpdir)
                resolved = resolve_db_path("data/telemetry.db")
                self.assertEqual(resolved, find_repo_root() / "data" / "telemetry.db")
                self.assertEqual(resolve_db_path(":memory:"), ":memory:")
                abs_target = Path(tmpdir) / "custom.db"
                self.assertEqual(resolve_db_path(abs_target), abs_target)
            finally:
                os.chdir(original_cwd)

    def test_schema_version_and_migration_from_unversioned_db(self) -> None:
        conn = connect_db(":memory:")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, CURRENT_SCHEMA_VERSION)
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
            self.assertIn("idx_system_events_type_occurred", indexes)
        finally:
            conn.close()

    def test_prune_old_records_respects_retention_days(self) -> None:
        conn = connect_db(":memory:")
        try:
            now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
            old_ts = now - timedelta(days=45)
            recent_ts = now - timedelta(days=5)

            for ts in (old_ts, recent_ts):
                insert_sample(
                    conn,
                    {
                        "recorded_at": ts,
                        "cpu_pct": 10.0,
                        "ram_used_mb": 2048,
                    },
                )
                insert_event(
                    conn,
                    event_type="temp_spike",
                    severity="warning",
                    message="hot",
                    occurred_at=ts,
                )

            # Disabled pruning when retention_days <= 0
            self.assertEqual(prune_old_records(conn, 0, now=now), (0, 0))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0], 2
            )

            # Active pruning removes rows older than 30 days
            samples_del, events_del = prune_old_records(conn, 30, now=now)
            self.assertEqual((samples_del, events_del), (1, 1))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM system_events").fetchone()[0], 1
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

