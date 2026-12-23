mod collector_proc;
mod db;
mod ui;

use std::io;
use std::time::{Duration, Instant};

use chrono::Local;
use crossterm::event::{self, Event, KeyCode, KeyEventKind};
use ratatui::widgets::TableState;

use collector_proc::CollectorProcess;
use db::{DashboardData, DbClient};
use ui::UiState;

const SAMPLE_HISTORY_LIMIT: i64 = 60;
const EVENT_HISTORY_LIMIT: i64 = 30;
const REFRESH_INTERVAL: Duration = Duration::from_secs(2);
const POLL_TIMEOUT: Duration = Duration::from_millis(250);

fn main() -> io::Result<()> {
    dotenvy::dotenv().ok();

    let mut db = DbClient::from_env();
    let mut collector = CollectorProcess::new();

    let mut data = db.fetch(SAMPLE_HISTORY_LIMIT, EVENT_HISTORY_LIMIT);
    let mut state = UiState {
        events_state: TableState::default(),
        collector_pid: collector.pid(),
        collector_error: collector.last_error.clone(),
        last_refresh_label: Local::now().format("%H:%M:%S").to_string(),
    };
    if !data.events.is_empty() {
        state.events_state.select(Some(0));
    }

    let mut terminal = ratatui::init();
    let result = run_loop(&mut terminal, &mut db, &mut collector, &mut data, &mut state);
    ratatui::restore();

    collector.stop();
    result
}

fn run_loop(
    terminal: &mut ratatui::DefaultTerminal,
    db: &mut DbClient,
    collector: &mut CollectorProcess,
    data: &mut DashboardData,
    state: &mut UiState,
) -> io::Result<()> {
    let mut last_refresh = Instant::now();
    let mut dirty = true;

    loop {
        if dirty {
            state.collector_pid = collector.pid();
            state.collector_error = collector.last_error.clone();
            terminal.draw(|frame| ui::render(frame, data, state))?;
            dirty = false;
        }

        if event::poll(POLL_TIMEOUT)? {
            match event::read()? {
                Event::Key(key) if key.kind == KeyEventKind::Press => match key.code {
                    KeyCode::Char('q') | KeyCode::Esc => break,
                    KeyCode::Char('r') => {
                        refresh_data(db, data, state);
                        last_refresh = Instant::now();
                        dirty = true;
                    }
                    KeyCode::Char('c') => {
                        collector.toggle();
                        dirty = true;
                    }
                    KeyCode::Down | KeyCode::Char('j') => {
                        move_selection(&mut state.events_state, data.events.len(), 1);
                        dirty = true;
                    }
                    KeyCode::Up | KeyCode::Char('k') => {
                        move_selection(&mut state.events_state, data.events.len(), -1);
                        dirty = true;
                    }
                    _ => {}
                },
                Event::Resize(_, _) => {
                    dirty = true;
                }
                _ => {}
            }
        }

        if last_refresh.elapsed() >= REFRESH_INTERVAL {
            refresh_data(db, data, state);
            last_refresh = Instant::now();
            dirty = true;
        }
    }

    Ok(())
}

fn refresh_data(db: &mut DbClient, data: &mut DashboardData, state: &mut UiState) {
    *data = db.fetch(SAMPLE_HISTORY_LIMIT, EVENT_HISTORY_LIMIT);
    state.last_refresh_label = Local::now().format("%H:%M:%S").to_string();
    if data.events.is_empty() {
        state.events_state.select(None);
    } else if state.events_state.selected().is_none() {
        state.events_state.select(Some(0));
    }
}

fn move_selection(table_state: &mut TableState, len: usize, delta: isize) {
    if len == 0 {
        table_state.select(None);
        return;
    }
    let current = table_state.selected().unwrap_or(0) as isize;
    let next = (current + delta).rem_euclid(len as isize) as usize;
    table_state.select(Some(next));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn move_selection_handles_empty_and_wraparound() {
        let mut state = TableState::default();
        move_selection(&mut state, 0, 1);
        assert_eq!(state.selected(), None);

        state.select(Some(0));
        move_selection(&mut state, 3, -1);
        assert_eq!(state.selected(), Some(2));

        move_selection(&mut state, 3, 1);
        assert_eq!(state.selected(), Some(0));

        move_selection(&mut state, 3, 1);
        assert_eq!(state.selected(), Some(1));
    }
}
