use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};

pub struct CollectorProcess {
    child: Option<Child>,
    pub last_error: Option<String>,
}

impl CollectorProcess {
    pub fn new() -> Self {
        Self {
            child: None,
            last_error: None,
        }
    }

    pub fn is_running(&mut self) -> bool {
        if let Some(child) = self.child.as_mut() {
            match child.try_wait() {
                Ok(None) => return true,
                Ok(Some(_)) | Err(_) => {
                    self.child = None;
                }
            }
        }
        false
    }

    pub fn pid(&mut self) -> Option<u32> {
        if self.is_running() {
            self.child.as_ref().map(Child::id)
        } else {
            None
        }
    }

    pub fn toggle(&mut self) {
        if self.is_running() {
            self.stop();
        } else {
            self.start();
        }
    }

    pub fn start(&mut self) {
        if self.is_running() {
            return;
        }
        self.last_error = None;

        let Some(repo_root) = find_repo_root() else {
            self.last_error = Some("Could not locate src/collector.py".to_string());
            return;
        };

        let python_bin = find_python(&repo_root);
        let script = repo_root.join("src").join("collector.py");

        match Command::new(&python_bin)
            .arg(script)
            .current_dir(&repo_root)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(child) => self.child = Some(child),
            Err(e) => {
                self.last_error = Some(format!("Failed to start collector ({python_bin}): {e}"));
            }
        }
    }

    pub fn stop(&mut self) {
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

impl Drop for CollectorProcess {
    fn drop(&mut self) {
        self.stop();
    }
}

pub(crate) fn find_repo_root() -> Option<PathBuf> {
    if let Ok(cwd) = std::env::current_dir() {
        if let Some(root) = walk_up_for_repo_root(cwd) {
            return Some(root);
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            if let Some(root) = walk_up_for_repo_root(parent.to_path_buf()) {
                return Some(root);
            }
        }
    }
    None
}

fn walk_up_for_repo_root(mut dir: PathBuf) -> Option<PathBuf> {
    for _ in 0..6 {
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
