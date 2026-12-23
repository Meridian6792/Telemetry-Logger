use chrono::Local;
use ratatui::{
    layout::{Constraint, Layout, Rect},
    style::{Color, Modifier, Style},
    text::{Line, Span},
    widgets::{Block, Cell, Gauge, Paragraph, Row, Sparkline, Table, TableState},
    Frame,
};

use crate::db::{DashboardData, TelemetrySample};

pub struct UiState {
    pub events_state: TableState,
    pub collector_pid: Option<u32>,
    pub collector_error: Option<String>,
    pub last_refresh_label: String,
}

pub fn render(frame: &mut Frame, data: &DashboardData, state: &mut UiState) {
    let root = Layout::vertical([
        Constraint::Length(3), // Header / status bar
        Constraint::Length(5), // Live gauges & summary cards
        Constraint::Length(6), // Sparklines row
        Constraint::Min(8),    // Events & Recent samples
    ])
    .split(frame.area());

    render_header(frame, root[0], data, state);
    render_live_cards(frame, root[1], data.samples.last());
    render_sparklines(frame, root[2], &data.samples);
    render_bottom_tables(frame, root[3], data, &mut state.events_state);
}

fn render_header(frame: &mut Frame, area: Rect, data: &DashboardData, state: &UiState) {
    let db_span = if data.connected {
        Span::styled(" DB: Connected ", Style::default().fg(Color::Black).bg(Color::Green).add_modifier(Modifier::BOLD))
    } else {
        Span::styled(" DB: Disconnected ", Style::default().fg(Color::White).bg(Color::Red).add_modifier(Modifier::BOLD))
    };

    let collector_span = match state.collector_pid {
        Some(pid) => Span::styled(
            format!(" Collector: Running (PID {pid}) "),
            Style::default().fg(Color::Black).bg(Color::Cyan).add_modifier(Modifier::BOLD),
        ),
        None => Span::styled(
            " Collector: Stopped ",
            Style::default().fg(Color::Black).bg(Color::DarkGray),
        ),
    };

    let status_msg = data
        .error
        .as_deref()
        .or(state.collector_error.as_deref())
        .unwrap_or("Keys: [q] Quit  [r] Refresh  [c] Start/Stop Collector  [↑/↓] Scroll Events");

    let line = Line::from(vec![
        Span::styled(" Telemetry Logger ", Style::default().fg(Color::Yellow).add_modifier(Modifier::BOLD)),
        Span::raw(" "),
        db_span,
        Span::raw(" "),
        collector_span,
        Span::raw(format!("  Updated: {}  |  {status_msg}", state.last_refresh_label)),
    ]);

    let header = Paragraph::new(line).block(Block::bordered().title("Status"));
    frame.render_widget(header, area);
}

fn render_live_cards(frame: &mut Frame, area: Rect, latest: Option<&TelemetrySample>) {
    let cols = Layout::horizontal([
        Constraint::Percentage(24),
        Constraint::Percentage(24),
        Constraint::Percentage(24),
        Constraint::Percentage(28),
    ])
    .split(area);

    let Some(s) = latest else {
        for (i, title) in ["CPU", "GPU Load", "GPU Temp / VRAM", "System / Network"]
            .iter()
            .enumerate()
        {
            let empty = Paragraph::new("Waiting for samples...")
                .block(Block::bordered().title(*title))
                .style(Style::default().fg(Color::DarkGray));
            frame.render_widget(empty, cols[i]);
        }
        return;
    };

    // 1. CPU Gauge
    let cpu_pct = s.cpu_pct.clamp(0.0, 100.0).round() as u16;
    let cpu_color = usage_color(cpu_pct);
    let cpu_gauge = Gauge::default()
        .block(Block::bordered().title("CPU Usage"))
        .gauge_style(Style::default().fg(cpu_color).bg(Color::Black))
        .percent(cpu_pct)
        .label(format!("{:.1}%", s.cpu_pct));
    frame.render_widget(cpu_gauge, cols[0]);

    // 2. GPU Load Gauge
    let gpu_pct = s.gpu_util_pct.unwrap_or(0).clamp(0, 100) as u16;
    let gpu_label = s
        .gpu_util_pct
        .map_or_else(|| "N/A".to_string(), |v| format!("{v}%"));
    let gpu_gauge = Gauge::default()
        .block(Block::bordered().title("GPU Utilization"))
        .gauge_style(Style::default().fg(usage_color(gpu_pct)).bg(Color::Black))
        .percent(gpu_pct)
        .label(gpu_label);
    frame.render_widget(gpu_gauge, cols[1]);

    // 3. GPU Temp & VRAM
    let temp_color = match s.gpu_temp_c {
        Some(t) if t >= 80 => Color::Red,
        Some(t) if t >= 70 => Color::Yellow,
        Some(_) => Color::Green,
        None => Color::DarkGray,
    };
    let temp_str = s
        .gpu_temp_c
        .map_or_else(|| "N/A".to_string(), |t| format!("{t} °C"));
    let vram_str = s
        .vram_used_mb
        .map_or_else(|| "N/A".to_string(), |v| format!("{v} MB"));

    let gpu_info = Paragraph::new(vec![
        Line::from(vec![
            Span::raw("Temp : "),
            Span::styled(temp_str, Style::default().fg(temp_color).add_modifier(Modifier::BOLD)),
        ]),
        Line::from(format!("VRAM : {vram_str}")),
        Line::from(format!(
            "Time : {}",
            s.recorded_at.with_timezone(&Local).format("%H:%M:%S")
        )),
    ])
    .block(Block::bordered().title("GPU Thermal & VRAM"));
    frame.render_widget(gpu_info, cols[2]);

    // 4. RAM, Network, Top Process
    let down = s.net_down_kbps.unwrap_or(0);
    let up = s.net_up_kbps.unwrap_or(0);
    let top_proc = s.top_process.as_deref().unwrap_or("-");

    let sys_info = Paragraph::new(vec![
        Line::from(format!("RAM  : {} MB", s.ram_used_mb)),
        Line::from(format!("Net  : ↓ {down} / ↑ {up} kbps")),
        Line::from(format!("Top  : {top_proc}")),
    ])
    .block(Block::bordered().title("Memory / Network / Process"));
    frame.render_widget(sys_info, cols[3]);
}

fn render_sparklines(frame: &mut Frame, area: Rect, samples: &[TelemetrySample]) {
    let cols = Layout::horizontal([
        Constraint::Percentage(25),
        Constraint::Percentage(25),
        Constraint::Percentage(25),
        Constraint::Percentage(25),
    ])
    .split(area);

    let cpu_data: Vec<u64> = samples
        .iter()
        .map(|s| s.cpu_pct.max(0.0).round() as u64)
        .collect();
    let gpu_util_data: Vec<u64> = samples
        .iter()
        .map(|s| s.gpu_util_pct.unwrap_or(0).max(0) as u64)
        .collect();
    let gpu_temp_data: Vec<u64> = samples
        .iter()
        .map(|s| s.gpu_temp_c.unwrap_or(0).max(0) as u64)
        .collect();
    let net_down_data: Vec<u64> = samples
        .iter()
        .map(|s| s.net_down_kbps.unwrap_or(0).max(0) as u64)
        .collect();

    frame.render_widget(
        Sparkline::default()
            .block(Block::bordered().title("CPU % Trend"))
            .style(Style::default().fg(Color::Cyan))
            .max(100)
            .data(&cpu_data),
        cols[0],
    );
    frame.render_widget(
        Sparkline::default()
            .block(Block::bordered().title("GPU % Trend"))
            .style(Style::default().fg(Color::Green))
            .max(100)
            .data(&gpu_util_data),
        cols[1],
    );
    frame.render_widget(
        Sparkline::default()
            .block(Block::bordered().title("GPU Temp (°C) Trend"))
            .style(Style::default().fg(Color::Yellow))
            .max(110)
            .data(&gpu_temp_data),
        cols[2],
    );
    frame.render_widget(
        Sparkline::default()
            .block(Block::bordered().title("Net Down (kbps) Trend"))
            .style(Style::default().fg(Color::Magenta))
            .data(&net_down_data),
        cols[3],
    );
}

fn render_bottom_tables(
    frame: &mut Frame,
    area: Rect,
    data: &DashboardData,
    events_state: &mut TableState,
) {
    let cols = Layout::horizontal([Constraint::Percentage(55), Constraint::Percentage(45)]).split(area);

    // Left: System Events
    let event_rows: Vec<Row> = data
        .events
        .iter()
        .map(|ev| {
            let sev_style = match ev.severity.as_str() {
                "critical" => Style::default().fg(Color::Red).add_modifier(Modifier::BOLD),
                "warning" => Style::default().fg(Color::Yellow).add_modifier(Modifier::BOLD),
                _ => Style::default().fg(Color::Cyan),
            };
            Row::new(vec![
                Cell::from(ev.occurred_at.with_timezone(&Local).format("%m-%d %H:%M:%S").to_string()),
                Cell::from(ev.severity.clone()).style(sev_style),
                Cell::from(ev.event_type.clone()),
                Cell::from(ev.message.clone().unwrap_or_default()),
            ])
        })
        .collect();

    let events_table = Table::new(
        event_rows,
        [
            Constraint::Length(15),
            Constraint::Length(9),
            Constraint::Length(12),
            Constraint::Min(10),
        ],
    )
    .block(Block::bordered().title("System Events"))
    .header(
        Row::new(vec!["Time", "Severity", "Type", "Message"])
            .style(Style::default().fg(Color::Yellow).add_modifier(Modifier::BOLD)),
    )
    .row_highlight_style(Style::default().bg(Color::DarkGray));

    frame.render_stateful_widget(events_table, cols[0], events_state);

    // Right: Recent Telemetry Samples (newest first)
    let sample_rows: Vec<Row> = data
        .samples
        .iter()
        .rev()
        .take(20)
        .map(|s| {
            let gpu_t = s.gpu_temp_c.map_or_else(|| "-".to_string(), |v| format!("{v}°C"));
            let gpu_u = s.gpu_util_pct.map_or_else(|| "-".to_string(), |v| format!("{v}%"));
            let vram = s.vram_used_mb.map_or_else(|| "-".to_string(), |v| format!("{v}M"));
            Row::new(vec![
                Cell::from(s.recorded_at.with_timezone(&Local).format("%H:%M:%S").to_string()),
                Cell::from(format!("{:.1}%", s.cpu_pct)),
                Cell::from(format!("{}M", s.ram_used_mb)),
                Cell::from(gpu_t),
                Cell::from(gpu_u),
                Cell::from(vram),
                Cell::from(s.top_process.clone().unwrap_or_else(|| "-".to_string())),
            ])
        })
        .collect();

    let samples_table = Table::new(
        sample_rows,
        [
            Constraint::Length(9),
            Constraint::Length(6),
            Constraint::Length(7),
            Constraint::Length(5),
            Constraint::Length(5),
            Constraint::Length(6),
            Constraint::Min(8),
        ],
    )
    .block(Block::bordered().title("Recent Samples"))
    .header(
        Row::new(vec!["Time", "CPU", "RAM", "Temp", "GPU", "VRAM", "Top Proc"])
            .style(Style::default().fg(Color::Yellow).add_modifier(Modifier::BOLD)),
    );

    frame.render_widget(samples_table, cols[1]);
}

fn usage_color(pct: u16) -> Color {
    if pct >= 85 {
        Color::Red
    } else if pct >= 65 {
        Color::Yellow
    } else {
        Color::Green
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::SystemEvent;
    use chrono::Utc;
    use ratatui::{backend::TestBackend, Terminal};

    #[test]
    fn usage_color_thresholds() {
        assert_eq!(usage_color(0), Color::Green);
        assert_eq!(usage_color(64), Color::Green);
        assert_eq!(usage_color(65), Color::Yellow);
        assert_eq!(usage_color(84), Color::Yellow);
        assert_eq!(usage_color(85), Color::Red);
        assert_eq!(usage_color(100), Color::Red);
    }

    #[test]
    fn render_handles_empty_and_populated_dashboards() {
        let backend = TestBackend::new(120, 35);
        let mut terminal = Terminal::new(backend).unwrap();

        let empty_data = DashboardData::default();
        let mut state = UiState {
            events_state: TableState::default(),
            collector_pid: None,
            collector_error: None,
            last_refresh_label: "12:00:00".to_string(),
        };
        terminal
            .draw(|frame| render(frame, &empty_data, &mut state))
            .unwrap();

        let populated = DashboardData {
            samples: vec![TelemetrySample {
                recorded_at: Utc::now(),
                cpu_pct: 42.5,
                ram_used_mb: 8192,
                gpu_temp_c: Some(82),
                gpu_util_pct: Some(90),
                vram_used_mb: Some(4096),
                net_down_kbps: Some(1500),
                net_up_kbps: Some(250),
                top_process: Some("game.exe".to_string()),
            }],
            events: vec![SystemEvent {
                occurred_at: Utc::now(),
                event_type: "temp_spike".to_string(),
                severity: "warning".to_string(),
                message: Some("GPU temperature reached: 82°C".to_string()),
            }],
            connected: true,
            error: None,
        };
        state.collector_pid = Some(1234);
        state.events_state.select(Some(0));
        terminal
            .draw(|frame| render(frame, &populated, &mut state))
            .unwrap();
    }
}
