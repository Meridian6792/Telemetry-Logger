use std::collections::VecDeque;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const MAX_STDERR_LINES: usize = 20;
const GRACEFUL_STOP_TIMEOUT: Duration = Duration::from_secs(2);
const GRACEFUL_STOP_POLL: Duration = Duration::from_millis(25);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CollectorStatus {
    Managed(u32),
    External(u32),
    Stopped,
}

pub struct CollectorProcess {
    child: Option<Child>,
    pid_file: Option<PathBuf>,
    stderr_tail: Arc<Mutex<VecDeque<String>>>,
    pub last_error: Option<String>,
}

impl CollectorProcess {
    pub fn new(db_path: Option<&Path>) -> Self {
        let pid_file = resolve_pid_file(db_path);
        Self {
            child: None,
            pid_file,
            stderr_tail: Arc::new(Mutex::new(VecDeque::with_capacity(MAX_STDERR_LINES))),
            last_error: None,
        }
    }

    pub fn status(&mut self) -> CollectorStatus {
        if let Some(pid) = self.poll_managed() {
            return CollectorStatus::Managed(pid);
        }
        if let Some(pid) = self.detect_external_pid() {
            return CollectorStatus::External(pid);
        }
        CollectorStatus::Stopped
    }

    fn poll_managed(&mut self) -> Option<u32> {
        let child = self.child.as_mut()?;
        match child.try_wait() {
            Ok(None) => Some(child.id()),
            Ok(Some(exit_status)) => {
                self.child = None;
                if !exit_status.success() {
                    let detail = self.latest_stderr_line();
                    let code_label = exit_status
                        .code()
                        .map_or_else(|| "signal".to_string(), |c| format!("code {c}"));
                    self.last_error = Some(match detail {
                        Some(msg) => format!("Collector exited ({code_label}): {msg}"),
                        None => format!("Collector exited unexpectedly ({code_label})"),
                    });
                }
                None
            }
            Err(e) => {
                self.child = None;
                self.last_error = Some(format!("Failed to check collector status: {e}"));
                None
            }
        }
    }

    fn detect_external_pid(&self) -> Option<u32> {
        let pid_file = self.pid_file.as_deref()?;
        let raw = fs::read_to_string(pid_file).ok()?;
        let pid: u32 = raw.trim().parse().ok()?;
        if is_pid_alive(pid) {
            Some(pid)
        } else {
            None
        }
    }

    fn latest_stderr_line(&self) -> Option<String> {
        let guard = self.stderr_tail.lock().ok()?;
        guard.back().cloned()
    }

    pub fn toggle(&mut self) {
        match self.status() {
            CollectorStatus::Managed(_) => self.stop(),
            CollectorStatus::External(pid) => {
                self.last_error = Some(format!(
                    "Collector is already running externally (PID {pid}); stop it in its own terminal"
                ));
            }
            CollectorStatus::Stopped => self.start(),
        }
    }

    pub fn start(&mut self) {
        match self.status() {
            CollectorStatus::Managed(_) => return,
            CollectorStatus::External(pid) => {
                self.last_error = Some(format!(
                    "Collector is already running externally (PID {pid})"
                ));
                return;
            }
            CollectorStatus::Stopped => {}
        }

        self.last_error = None;
        if let Ok(mut buf) = self.stderr_tail.lock() {
            buf.clear();
        }

        let Some(repo_root) = find_repo_root() else {
            self.last_error = Some("Could not locate src/collector.py".to_string());
            return;
        };

        let python_bin = find_python(&repo_root);
        let script = repo_root.join("src").join("collector.py");

        let mut cmd = Command::new(&python_bin);
        cmd.arg(script)
            .current_dir(&repo_root)
            .env("TELEMETRY_STOP_ON_STDIN_EOF", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());

        if let Some(pid_file) = &self.pid_file {
            cmd.env("COLLECTOR_PID_FILE", pid_file);
        }

        match cmd.spawn() {
            Ok(mut child) => {
                if let Some(stderr) = child.stderr.take() {
                    let sink = Arc::clone(&self.stderr_tail);
                    thread::spawn(move || {
                        let reader = BufReader::new(stderr);
                        for line in reader.lines().map_while(Result::ok) {
                            let trimmed = line.trim();
                            if trimmed.is_empty() {
                                continue;
                            }
                            if let Ok(mut buf) = sink.lock() {
                                if buf.len() >= MAX_STDERR_LINES {
                                    buf.pop_front();
                                }
                                buf.push_back(trimmed.to_string());
                            }
                        }
                    });
                }
                self.child = Some(child);
            }
            Err(e) => {
                self.last_error = Some(format!("Failed to start collector ({python_bin}): {e}"));
            }
        }
    }

    pub fn stop(&mut self) {
        let Some(mut child) = self.child.take() else {
            return;
        };

        // Close piped stdin to signal cooperative shutdown so collector.py runs its finally block.
        drop(child.stdin.take());

        let deadline = Instant::now() + GRACEFUL_STOP_TIMEOUT;
        while Instant::now() < deadline {
            match child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) => thread::sleep(GRACEFUL_STOP_POLL),
                Err(_) => break,
            }
        }

        // Fall back to forceful termination if graceful shutdown timed out.
        let _ = child.kill();
        let _ = child.wait();
    }
}

impl Drop for CollectorProcess {
    fn drop(&mut self) {
        self.stop();
    }
}

fn resolve_pid_file(db_path: Option<&Path>) -> Option<PathBuf> {
    if let Ok(raw) = std::env::var("COLLECTOR_PID_FILE") {
        let trimmed = raw.trim();
        return if trimmed.is_empty() {
            None
        } else {
            Some(PathBuf::from(trimmed))
        };
    }
    if let Some(db) = db_path {
        if let Some(parent) = db.parent() {
            if !parent.as_os_str().is_empty() {
                return Some(parent.join("collector.pid"));
            }
        }
    }
    find_repo_root().map(|root| root.join("data").join("collector.pid"))
}

#[cfg(windows)]
fn is_pid_alive(pid: u32) -> bool {
    use std::ffi::c_void;

    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const STILL_ACTIVE: u32 = 259;

    extern "system" {
        fn OpenProcess(desired_access: u32, inherit_handle: i32, process_id: u32) -> *mut c_void;
        fn GetExitCodeProcess(process: *mut c_void, exit_code: *mut u32) -> i32;
        fn CloseHandle(handle: *mut c_void) -> i32;
    }

    if pid == 0 {
        return false;
    }

    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let mut exit_code: u32 = 0;
        let ok = GetExitCodeProcess(handle, &mut exit_code);
        CloseHandle(handle);
        ok != 0 && exit_code == STILL_ACTIVE
    }
}

#[cfg(target_os = "linux")]
fn is_pid_alive(pid: u32) -> bool {
    pid > 0 && Path::new(&format!("/proc/{pid}")).exists()
}

#[cfg(all(unix, not(target_os = "linux")))]
fn is_pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

pub(crate) fn find_repo_root() -> Option<PathBuf> {
    let mut dir = std::env::current_dir().ok()?;
    for _ in 0..5 {
        if dir.join("src").join("collector.py").is_file() {
            return Some(dir);
        }
        if !dir.pop() {
            break;
        }
    }
    None
}

fn find_python(repo_root: &Path) -> String {
    let win_venv = repo_root.join(".venv").join("Scripts").join("python.exe");
    if win_venv.is_file() {
        return win_venv.to_string_lossy().into_owned();
    }
    let unix_venv = repo_root.join(".venv").join("bin").join("python");
    if unix_venv.is_file() {
        return unix_venv.to_string_lossy().into_owned();
    }
    if cfg!(windows) {
        "python".to_string()
    } else {
        "python3".to_string()
    }
}
