import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psutil

from src.collector import collect_sample, get_top_process, read_gpu_metrics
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

    def test_insert_sample_accepts_iso_string_and_pre_serialized_extra(self) -> None:
        conn = connect_db(":memory:")
        try:
            insert_sample(
                conn,
                {
                    "recorded_at": "2026-12-23T01:02:03.456Z",
                    "cpu_pct": 5.5,
                    "ram_used_mb": 2048,
                    "extra": '{"source":"manual"}',
                },
            )
            row = conn.execute(
                "SELECT recorded_at, extra FROM telemetry_samples"
            ).fetchone()
            self.assertEqual(row[0], "2026-12-23T01:02:03.456Z")
            self.assertEqual(json.loads(row[1]), {"source": "manual"})
        finally:
            conn.close()


class TestCollectorHelpers(unittest.TestCase):
    def test_get_top_process_picks_highest_rss_and_skips_errors(self) -> None:
        class BrokenProc:
            @property
            def info(self):
                raise psutil.AccessDenied(pid=99)

        procs = [
            SimpleNamespace(info={"name": "idle", "memory_info": None}),
            BrokenProc(),
            SimpleNamespace(info={"name": "small.exe", "memory_info": SimpleNamespace(rss=500)}),
            SimpleNamespace(info={"name": "big.exe", "memory_info": SimpleNamespace(rss=5000)}),
            SimpleNamespace(info={"name": "mid.exe", "memory_info": SimpleNamespace(rss=1200)}),
        ]
        with patch("src.collector.psutil.process_iter", return_value=procs):
            self.assertEqual(get_top_process(), "big.exe")

    def test_get_top_process_returns_none_when_empty(self) -> None:
        with patch("src.collector.psutil.process_iter", return_value=[]):
            self.assertIsNone(get_top_process())

    def test_read_gpu_metrics_returns_fresh_empty_copy_when_none(self) -> None:
        m1 = read_gpu_metrics(None)
        m1["temp_c"] = 99
        m2 = read_gpu_metrics(None)
        self.assertEqual(m2, {"temp_c": None, "util_pct": None, "vram_used_mb": None})

    def test_collect_sample_clamps_negative_network_deltas(self) -> None:
        prev_net = SimpleNamespace(bytes_recv=5000, bytes_sent=4000)
        curr_net = SimpleNamespace(bytes_recv=1000, bytes_sent=500)
        with (
            patch("src.collector.psutil.net_io_counters", return_value=curr_net),
            patch("src.collector.psutil.cpu_percent", return_value=15.0),
            patch(
                "src.collector.psutil.virtual_memory",
                return_value=SimpleNamespace(used=2048 * 1024 * 1024),
            ),
            patch("src.collector.get_top_process", return_value="app.exe"),
        ):
            sample, _ = collect_sample(prev_net, elapsed=10.0, gpu_monitor=None)

        self.assertEqual(sample["net_down_kbps"], 0)
        self.assertEqual(sample["net_up_kbps"], 0)


if __name__ == "__main__":
    unittest.main()

