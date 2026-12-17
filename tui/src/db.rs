use chrono::{DateTime, Utc};
use postgres::{Client, NoTls};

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
    conn_str: String,
    client: Option<Client>,
}

impl DbClient {
    pub fn new(conn_str: String) -> Self {
        Self {
            conn_str,
            client: None,
        }
    }

    pub fn from_env() -> Self {
        let conn_str = std::env::var("READONLY_DATABASE_URL")
            .or_else(|_| std::env::var("DATABASE_URL"))
            .unwrap_or_else(|_| {
                "postgresql://telemetry_reader:reader_pass@127.0.0.1:5432/telemetry".to_string()
            });
        Self::new(conn_str)
    }

    pub fn fetch(&mut self, sample_limit: i64, event_limit: i64) -> DashboardData {
        if self.client.is_none() {
            match Client::connect(&self.conn_str, NoTls) {
                Ok(c) => self.client = Some(c),
                Err(e) => {
                    return DashboardData {
                        connected: false,
                        error: Some(format!("DB connect error: {e}")),
                        ..Default::default()
                    };
                }
            }
        }

        let client = self.client.as_mut().expect("client initialized");
        match Self::query_all(client, sample_limit, event_limit) {
            Ok((samples, events)) => DashboardData {
                samples,
                events,
                connected: true,
                error: None,
            },
            Err(e) => {
                // Reset connection so the next tick attempts a clean reconnect
                self.client = None;
                DashboardData {
                    connected: false,
                    error: Some(format!("DB query error: {e}")),
                    ..Default::default()
                }
            }
        }
    }

    fn query_all(
        client: &mut Client,
        sample_limit: i64,
        event_limit: i64,
    ) -> Result<(Vec<TelemetrySample>, Vec<SystemEvent>), postgres::Error> {
        let sample_rows = client.query(
            "SELECT recorded_at, cpu_pct, ram_used_mb, gpu_temp_c, gpu_util_pct, \
                    vram_used_mb, net_down_kbps, net_up_kbps, top_process \
             FROM telemetry_samples \
             ORDER BY recorded_at DESC \
             LIMIT $1",
            &[&sample_limit],
        )?;

        let mut samples: Vec<TelemetrySample> = sample_rows
            .into_iter()
            .map(|r| TelemetrySample {
                recorded_at: r.get(0),
                cpu_pct: r.get(1),
                ram_used_mb: r.get(2),
                gpu_temp_c: r.get(3),
                gpu_util_pct: r.get(4),
                vram_used_mb: r.get(5),
                net_down_kbps: r.get(6),
                net_up_kbps: r.get(7),
                top_process: r.get(8),
            })
            .collect();
        // Reverse so samples are chronological (oldest -> newest) for sparklines
        samples.reverse();

        let event_rows = client.query(
            "SELECT occurred_at, event_type, severity, message \
             FROM system_events \
             ORDER BY occurred_at DESC \
             LIMIT $1",
            &[&event_limit],
        )?;

        let events = event_rows
            .into_iter()
            .map(|r| SystemEvent {
                occurred_at: r.get(0),
                event_type: r.get(1),
                severity: r.get(2),
                message: r.get(3),
            })
            .collect();

        Ok((samples, events))
    }
}
