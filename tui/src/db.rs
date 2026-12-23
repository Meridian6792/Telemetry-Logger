use std::fs;
use std::path::PathBuf;
use std::time::Duration;

use chrono::{DateTime, Utc};
use rusqlite::{params, Connection};

use crate::collector_proc::find_repo_root;

const DEFAULT_DB_PATH: &str = "data/telemetry.db";

const SCHEMA_SQL: &str = "
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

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
";

#[derive(Clone, Debug)]
pub struct TelemetrySample {
    pub recorded_at: DateTime<Utc>,
    pub cpu_pct: f32,
    pub ram_used_mb: i32,
    pub gpu_temp_c: Option<i16>,
    pub gpu_util_pct: Option<i16>,
    pub vram_used_mb: Option<i32>,
    pub net_down_kbps: Option<i32>,
    pub net_up_kbps: Option<i32>,
    pub top_process: Option<String>,
}

#[derive(Clone, Debug)]
pub struct SystemEvent {
    pub occurred_at: DateTime<Utc>,
    pub event_type: String,
    pub severity: String,
    pub message: Option<String>,
}

#[derive(Default, Debug)]
pub struct DashboardData {
    pub samples: Vec<TelemetrySample>,
    pub events: Vec<SystemEvent>,
    pub connected: bool,
    pub error: Option<String>,
}

pub struct DbClient {
    db_path: PathBuf,
    conn: Option<Connection>,
}

impl DbClient {
    pub fn new(db_path: PathBuf) -> Self {
        Self {
            db_path,
            conn: None,
        }
    }

    pub fn from_env() -> Self {
        let raw = std::env::var("DB_PATH").unwrap_or_else(|_| DEFAULT_DB_PATH.to_string());
        let path = PathBuf::from(raw);
        let resolved = if path.is_relative() {
            match find_repo_root() {
                Some(root) => root.join(&path),
                None => path,
            }
        } else {
            path
        };
        Self::new(resolved)
    }

    pub fn fetch(&mut self, sample_limit: i64, event_limit: i64) -> DashboardData {
        if self.conn.is_none() {
            match Self::open_db(&self.db_path) {
                Ok(c) => self.conn = Some(c),
                Err(e) => {
                    return DashboardData {
                        connected: false,
                        error: Some(format!("SQLite open error ({}): {e}", self.db_path.display())),
                        ..Default::default()
                    };
                }
            }
        }

        let conn = self.conn.as_ref().expect("connection initialized");
        match Self::query_all(conn, sample_limit, event_limit) {
            Ok((samples, events)) => DashboardData {
                samples,
                events,
                connected: true,
                error: None,
            },
            Err(e) => {
                // Reset connection so the next tick attempts a clean reopen
                self.conn = None;
                DashboardData {
                    connected: false,
                    error: Some(format!("SQLite query error: {e}")),
                    ..Default::default()
                }
            }
        }
    }

    fn open_db(path: &PathBuf) -> Result<Connection, String> {
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
        }
        let conn = Connection::open(path).map_err(|e| e.to_string())?;
        conn.busy_timeout(Duration::from_millis(5000))
            .map_err(|e| e.to_string())?;
        conn.execute_batch(SCHEMA_SQL).map_err(|e| e.to_string())?;
        Ok(conn)
    }

    fn query_all(
        conn: &Connection,
        sample_limit: i64,
        event_limit: i64,
    ) -> Result<(Vec<TelemetrySample>, Vec<SystemEvent>), rusqlite::Error> {
        let mut sample_stmt = conn.prepare(
            "SELECT recorded_at, cpu_pct, ram_used_mb, gpu_temp_c, gpu_util_pct, \
                    vram_used_mb, net_down_kbps, net_up_kbps, top_process \
             FROM telemetry_samples \
             ORDER BY recorded_at DESC \
             LIMIT ?1",
        )?;

        let sample_iter = sample_stmt.query_map(params![sample_limit], |r| {
            let recorded_at_raw: String = r.get(0)?;
            let cpu_pct: f64 = r.get(1)?;
            Ok(TelemetrySample {
                recorded_at: parse_timestamp(&recorded_at_raw),
                cpu_pct: cpu_pct as f32,
                ram_used_mb: r.get(2)?,
                gpu_temp_c: r.get(3)?,
                gpu_util_pct: r.get(4)?,
                vram_used_mb: r.get(5)?,
                net_down_kbps: r.get(6)?,
                net_up_kbps: r.get(7)?,
                top_process: r.get(8)?,
            })
        })?;

        let mut samples: Vec<TelemetrySample> = sample_iter.collect::<Result<Vec<_>, _>>()?;
        // Reverse so samples are chronological (oldest -> newest) for sparklines
        samples.reverse();

        let mut event_stmt = conn.prepare(
            "SELECT occurred_at, event_type, severity, message \
             FROM system_events \
             ORDER BY occurred_at DESC \
             LIMIT ?1",
        )?;

        let event_iter = event_stmt.query_map(params![event_limit], |r| {
            let occurred_at_raw: String = r.get(0)?;
            Ok(SystemEvent {
                occurred_at: parse_timestamp(&occurred_at_raw),
                event_type: r.get(1)?,
                severity: r.get(2)?,
                message: r.get(3)?,
            })
        })?;

        let events: Vec<SystemEvent> = event_iter.collect::<Result<Vec<_>, _>>()?;

        Ok((samples, events))
    }
}

fn parse_timestamp(raw: &str) -> DateTime<Utc> {
    DateTime::parse_from_rfc3339(raw)
        .map(|dt| dt.with_timezone(&Utc))
        .unwrap_or_else(|_| Utc::now())
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Timelike;

    #[test]
    fn parse_timestamp_handles_utc_and_offset() {
        let utc = parse_timestamp("2026-12-23T10:15:30.250Z");
        assert_eq!(utc.hour(), 10);
        assert_eq!(utc.minute(), 15);
        assert_eq!(utc.second(), 30);

        let offset = parse_timestamp("2026-12-23T17:15:30.000+07:00");
        assert_eq!(offset.hour(), 10);
        assert_eq!(offset.minute(), 15);
    }

    #[test]
    fn fetch_creates_schema_and_returns_chronological_samples_and_newest_events() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "telemetry_tui_test_{}_{}",
            std::process::id(),
            Utc::now().timestamp_nanos_opt().unwrap_or(0)
        ));
        let db_path = tmp_dir.join("telemetry.db");

        let mut client = DbClient::new(db_path.clone());
        let initial = client.fetch(10, 10);
        assert!(initial.connected);
        assert!(initial.error.is_none());
        assert!(initial.samples.is_empty());
        assert!(initial.events.is_empty());

        let conn = Connection::open(&db_path).expect("reopen test db");
        conn.execute(
            "INSERT INTO telemetry_samples (recorded_at, cpu_pct, ram_used_mb, gpu_temp_c, gpu_util_pct, vram_used_mb, net_down_kbps, net_up_kbps, top_process)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params!["2026-12-23T10:00:00.000Z", 15.0_f64, 4096_i32, 55_i16, 20_i16, 1024_i32, 100_i32, 50_i32, "a.exe"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO telemetry_samples (recorded_at, cpu_pct, ram_used_mb, gpu_temp_c, gpu_util_pct, vram_used_mb, net_down_kbps, net_up_kbps, top_process)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params!["2026-12-23T10:00:10.000Z", 45.5_f64, 6144_i32, 72_i16, 80_i16, 3072_i32, 250_i32, 80_i32, "b.exe"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO system_events (occurred_at, event_type, severity, message)
             VALUES (?1, ?2, ?3, ?4)",
            params!["2026-12-23T10:00:05.000Z", "temp_spike", "warning", "older"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO system_events (occurred_at, event_type, severity, message)
             VALUES (?1, ?2, ?3, ?4)",
            params!["2026-12-23T10:00:15.000Z", "temp_spike", "critical", "newer"],
        )
        .unwrap();
        drop(conn);

        let data = client.fetch(10, 10);
        assert!(data.connected);
        assert_eq!(data.samples.len(), 2);
        // Samples are returned oldest -> newest for sparklines
        assert_eq!(data.samples[0].top_process.as_deref(), Some("a.exe"));
        assert_eq!(data.samples[1].top_process.as_deref(), Some("b.exe"));

        assert_eq!(data.events.len(), 2);
        // Events are returned newest -> oldest
        assert_eq!(data.events[0].message.as_deref(), Some("newer"));
        assert_eq!(data.events[1].message.as_deref(), Some("older"));

        drop(client);
        let _ = fs::remove_dir_all(&tmp_dir);
    }
}
