import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.collector import (
    collect_sample,
    compute_next_tick,
    load_config,
    should_emit_temp_alert,
)
from src.db import connect_db, format_timestamp, insert_event, insert_sample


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


class TestCollectorResilienceAndAlerts(unittest.TestCase):
    def test_first_temp_alert_fires_even_right_after_boot(self) -> None:
        # System uptime (monotonic) is 45s while cooldown is 300s
        self.assertTrue(
            should_emit_temp_alert(
                gpu_temp_c=85,
                threshold_c=80,
                now_mono=45.0,
                last_alert_mono=None,
                cooldown_sec=300,
            )
        )

    def test_temp_alert_respects_cooldown_and_threshold(self) -> None:
        self.assertFalse(
            should_emit_temp_alert(
                gpu_temp_c=79,
                threshold_c=80,
                now_mono=500.0,
                last_alert_mono=None,
                cooldown_sec=300,
            )
        )
        self.assertFalse(
            should_emit_temp_alert(
                gpu_temp_c=None,
                threshold_c=80,
                now_mono=500.0,
                last_alert_mono=None,
                cooldown_sec=300,
            )
        )
        self.assertFalse(
            should_emit_temp_alert(
                gpu_temp_c=84,
                threshold_c=80,
                now_mono=200.0,
                last_alert_mono=45.0,
                cooldown_sec=300,
            )
        )
        self.assertTrue(
            should_emit_temp_alert(
                gpu_temp_c=84,
                threshold_c=80,
                now_mono=345.0,
                last_alert_mono=45.0,
                cooldown_sec=300,
            )
        )

    def test_compute_next_tick_prevents_drift_and_resyncs_after_sleep(self) -> None:
        # Normal execution: slightly past target 20.0 -> next target is 30.0 (no drift)
        self.assertAlmostEqual(compute_next_tick(20.15, 20.0, 10.0), 30.0)
        # Fell behind (e.g. host hibernation): resync from current monotonic time
        self.assertAlmostEqual(compute_next_tick(125.0, 20.0, 10.0), 135.0)

    def test_collect_sample_handles_missing_network_counters(self) -> None:
        with (
            patch("src.collector.psutil.net_io_counters", return_value=None),
            patch("src.collector.psutil.cpu_percent", return_value=10.0),
            patch(
                "src.collector.psutil.virtual_memory",
                return_value=SimpleNamespace(used=4096 * 1024 * 1024),
            ),
            patch("src.collector.get_top_process", return_value=None),
        ):
            sample, next_net = collect_sample(None, elapsed=10.0, gpu_monitor=None)

        self.assertIsNone(next_net)
        self.assertIsNone(sample["net_down_kbps"])
        self.assertIsNone(sample["net_up_kbps"])

    def test_load_config_validates_env_vars(self) -> None:
        with patch.dict(
            os.environ,
            {
                "DB_PATH": "data/telemetry.db",
                "SAMPLE_INTERVAL_SEC": "5",
                "GPU_TEMP_ALERT_C": "85",
                "ALERT_COOLDOWN_SEC": "60",
                "LOG_LEVEL": "debug",
            },
            clear=False,
        ):
            cfg = load_config()
            self.assertEqual(cfg.interval_sec, 5)
            self.assertEqual(cfg.gpu_temp_alert_c, 85)
            self.assertEqual(cfg.alert_cooldown_sec, 60)
            self.assertEqual(cfg.log_level, "DEBUG")

        with patch.dict(os.environ, {"SAMPLE_INTERVAL_SEC": "0"}, clear=False):
            with self.assertRaises(ValueError):
                load_config()

        with patch.dict(os.environ, {"SAMPLE_INTERVAL_SEC": "abc"}, clear=False):
            with self.assertRaises(ValueError):
                load_config()

        with patch.dict(os.environ, {"LOG_LEVEL": "VERBOSE"}, clear=False):
            with self.assertRaises(ValueError):
                load_config()


if __name__ == "__main__":
    unittest.main()

