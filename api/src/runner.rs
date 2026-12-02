use std::collections::HashMap;
use std::future::Future;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::AsyncReadExt;
use tokio::process::Command;

pub const DEFAULT_FETCH_TIMEOUT: Duration = Duration::from_secs(300);

#[derive(Debug, Clone)]
pub struct RunOutput {
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

/// Run `program` + `args` in `repo_dir` in its own POSIX session (`setsid`) so
/// timeouts cleanly terminate the entire process group (SIGTERM -> 3s -> SIGKILL).
pub async fn run_command(
    program: &str,
    args: &[&str],
    repo_dir: &Path,
    env_extra: &[(&str, String)],
    timeout: Duration,
) -> RunOutput {
    let mut cmd = Command::new(program);
    cmd.args(args)
        .current_dir(repo_dir)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    for (k, v) in env_extra {
        cmd.env(k, v);
    }

    // Put child in its own session / process group, matching Python start_new_session=True.
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(err) => {
            return RunOutput {
                code: None,
                stdout: String::new(),
                stderr: format!("spawn failed: {err}"),
            };
        }
    };

    let pid = child.id();
    let mut stdout_pipe = child.stdout.take();
    let mut stderr_pipe = child.stderr.take();

    let stdout_task = tokio::spawn(async move {
        let mut buf = Vec::new();
        if let Some(ref mut pipe) = stdout_pipe {
            let _ = pipe.read_to_end(&mut buf).await;
        }
        String::from_utf8_lossy(&buf).into_owned()
    });

    let stderr_task = tokio::spawn(async move {
        let mut buf = Vec::new();
        if let Some(ref mut pipe) = stderr_pipe {
            let _ = pipe.read_to_end(&mut buf).await;
        }
        String::from_utf8_lossy(&buf).into_owned()
    });

    match tokio::time::timeout(timeout, child.wait()).await {
        Ok(Ok(status)) => {
            let out = stdout_task.await.unwrap_or_default();
            let err = stderr_task.await.unwrap_or_default();
            RunOutput {
                code: status.code(),
                stdout: out,
                stderr: err,
            }
        }
        Ok(Err(err)) => {
            let _ = stdout_task.await;
            let _ = stderr_task.await;
            RunOutput {
                code: None,
                stdout: String::new(),
                stderr: format!("wait failed: {err}"),
            }
        }
        Err(_) => {
            // Timed out: terminate the entire process group cleanly.
            if let Some(pid_u32) = pid {
                let pgid = pid_u32 as libc::pid_t;
                unsafe {
                    libc::killpg(pgid, libc::SIGTERM);
                }
            }
            match tokio::time::timeout(Duration::from_secs(3), child.wait()).await {
                Ok(_) => {}
                Err(_) => {
                    if let Some(pid_u32) = pid {
                        let pgid = pid_u32 as libc::pid_t;
                        unsafe {
                            libc::killpg(pgid, libc::SIGKILL);
                        }
                    }
                    let _ = child.wait().await;
                }
            }
            stdout_task.abort();
            stderr_task.abort();
            RunOutput {
                code: None,
                stdout: String::new(),
                stderr: format!("timed out after {}s", format_timeout_secs(timeout)),
            }
        }
    }
}

fn format_timeout_secs(d: Duration) -> String {
    if d.subsec_nanos() == 0 {
        d.as_secs().to_string()
    } else {
        format!("{:.3}", d.as_secs_f64())
            .trim_end_matches('0')
            .trim_end_matches('.')
            .to_string()
    }
}

/// UTF-8 safe equivalent of Python's `s[-max_chars:]`.
pub fn tail_chars(s: &str, max_chars: usize) -> &str {
    if max_chars == 0 {
        return "";
    }
    match s.char_indices().rev().nth(max_chars.saturating_sub(1)) {
        Some((idx, _)) => &s[idx..],
        None => s,
    }
}

/// Parse `manual push (test|status) (<channels>): <k=v ...>` from script stdout.
pub fn parse_push_results(out: &str) -> Option<HashMap<String, bool>> {
    for raw_line in out.split('\n') {
        let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
        let mut search_from = 0;
        while let Some(rel) = line[search_from..].find("manual push ") {
            let start = search_from + rel + "manual push ".len();
            let rest = &line[start..];
            let after_mode = rest
                .strip_prefix("test (")
                .or_else(|| rest.strip_prefix("status ("));
            if let Some(after_paren) = after_mode {
                if let Some(close_idx) = after_paren.find("): ") {
                    let tail = &after_paren[close_idx + "): ".len()..];
                    let mut results = HashMap::new();
                    for part in tail.split_whitespace() {
                        if let Some((k, v)) = part.split_once('=') {
                            results.insert(k.to_string(), v == "True");
                        }
                    }
                    return Some(results);
                }
            }
            search_from = start;
        }
    }
    None
}

fn read_json_value(path: &Path) -> Option<Value> {
    let text = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&text).ok()
}

pub async fn do_refresh(repo_dir: PathBuf, data_dir: PathBuf, timeout: Duration) -> Value {
    let out = run_command(
        "bash",
        &["scripts/push_data.sh"],
        &repo_dir,
        &[("MM_OUT_DIR", data_dir.to_string_lossy().into_owned())],
        timeout,
    )
    .await;

    let data = read_json_value(&data_dir.join("data.json"));
    let alert_state = read_json_value(&data_dir.join("alert_state.json"));
    let alert_history = read_json_value(&data_dir.join("alert_history.json"));

    if out.code != Some(0) || data.is_none() {
        let err_trim = out.stderr.trim();
        let detail = if !err_trim.is_empty() {
            tail_chars(err_trim, 300)
        } else {
            tail_chars(out.stdout.trim(), 300)
        };
        return json!({
            "ok": false,
            "error": format!("fetch failed: {detail}"),
        });
    }

    let mut obj = serde_json::Map::new();
    obj.insert("ok".into(), Value::Bool(true));
    obj.insert("data".into(), data.unwrap());
    if let Some(v) = alert_state {
        obj.insert("alert_state".into(), v);
    }
    if let Some(v) = alert_history {
        obj.insert("alert_history".into(), v);
    }
    Value::Object(obj)
}

pub async fn do_push(
    repo_dir: &Path,
    data_dir: &Path,
    mode: &str,
    channels: &[String],
    timeout: Duration,
) -> Value {
    let mut filtered: Vec<String> = channels
        .iter()
        .filter(|c| *c == "feishu" || *c == "bark")
        .cloned()
        .collect();
    if filtered.is_empty() {
        filtered = vec!["feishu".to_string(), "bark".to_string()];
    }

    let manual_push = match mode {
        "test" => "test",
        "status" => "status-cached",
        _ => {
            return json!({
                "ok": false,
                "error": "mode must be test or status",
            });
        }
    };

    let env_extra = [
        ("MM_OUT_DIR", data_dir.to_string_lossy().into_owned()),
        ("MANUAL_PUSH", manual_push.to_string()),
        ("MANUAL_CHANNELS", filtered.join(",")),
    ];

    let out = run_command(
        "python3",
        &["scripts/fetch_dashboard.py"],
        repo_dir,
        &env_extra,
        timeout,
    )
    .await;

    let results = parse_push_results(&out.stdout);
    if out.code != Some(0) || results.is_none() {
        let err_trim = out.stderr.trim();
        let detail = if !err_trim.is_empty() {
            tail_chars(err_trim, 300)
        } else {
            tail_chars(out.stdout.trim(), 300)
        };
        return json!({
            "ok": false,
            "error": format!("push failed: {detail}"),
        });
    }

    let results = results.unwrap();
    let any_sent = filtered
        .iter()
        .any(|ch| results.get(ch).copied().unwrap_or(false));

    let mut obj = serde_json::Map::new();
    obj.insert("ok".into(), Value::Bool(any_sent));
    obj.insert("mode".into(), Value::String(mode.to_string()));
    obj.insert("channels".into(), json!(filtered));
    obj.insert(
        "feishu".into(),
        results.get("feishu").copied().map(Value::Bool).unwrap_or(Value::Null),
    );
    obj.insert(
        "bark".into(),
        results.get("bark").copied().map(Value::Bool).unwrap_or(Value::Null),
    );
    if !any_sent {
        obj.insert(
            "error".into(),
            Value::String("all requested channels failed (check the service log)".to_string()),
        );
    }
    Value::Object(obj)
}

#[derive(Debug, Default)]
struct JobSlot {
    running: Option<String>,
    result: Option<Value>,
}

#[derive(Debug, Default, Clone)]
pub struct JobManager {
    slot: Arc<Mutex<JobSlot>>,
}

struct JobGuard {
    slot: Arc<Mutex<JobSlot>>,
    completed: bool,
}

impl Drop for JobGuard {
    fn drop(&mut self) {
        if !self.completed {
            let mut guard = self.slot.lock().unwrap();
            guard.running = None;
            guard.result = Some(json!({
                "ok": false,
                "error": "job crashed: background task aborted",
            }));
        }
    }
}

impl JobManager {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn snapshot(&self) -> Value {
        let guard = self.slot.lock().unwrap();
        json!({
            "running": guard.running,
            "last_result": guard.result,
        })
    }

    pub fn start_job<F, Fut>(&self, kind: &str, task_fn: F) -> Value
    where
        F: FnOnce() -> Fut + Send + 'static,
        Fut: Future<Output = Value> + Send + 'static,
    {
        {
            let mut guard = self.slot.lock().unwrap();
            if let Some(ref existing) = guard.running {
                return json!({
                    "ok": false,
                    "error": format!("a {existing} job is already running"),
                });
            }
            guard.running = Some(kind.to_string());
            guard.result = None;
        }

        let slot = Arc::clone(&self.slot);
        tokio::spawn(async move {
            let mut guard = JobGuard {
                slot: Arc::clone(&slot),
                completed: false,
            };
            let res = task_fn().await;
            {
                let mut locked = slot.lock().unwrap();
                locked.running = None;
                locked.result = Some(res);
            }
            guard.completed = true;
        });

        json!({
            "ok": true,
            "status": "started",
            "job": kind,
        })
    }
}
