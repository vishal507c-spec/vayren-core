//! Python backend bridge — IPC via JSON over stdin/stdout.
//!
//! Spawns the headless Python backend process and communicates via newline-
//! delimited JSON. The bridge is fail-closed: any protocol violation or
//! backend crash is immediately visible (no silent fallback).
//!
//! Every blocking read is DEADLINE-BOUNDED. A plain `read_line` on a pipe
//! blocks forever if the child wedges (deadlocked backend, hung worker
//! thread, machine suspend), which froze the whole UI behind a permanent
//! "RUNNING". A pipe read cannot be interrupted portably, so the read runs on
//! its own thread and the caller waits on a channel with a timeout; on expiry
//! the WATCHDOG KILLS the child (closing the pipe, which unblocks the reader)
//! and returns an error. The child is never left running and the caller is
//! never left waiting.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fmt;
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Deadline for a plain request/response round-trip (snapshot, connect).
/// Generous enough for a cold multi-thousand-bar fetch, short enough that a
/// wedged backend surfaces as an error instead of freezing the UI.
const RESPONSE_TIMEOUT: Duration = Duration::from_secs(120);

/// Idle deadline while STREAMING a run. A 500+ symbol run legitimately takes
/// minutes, so this bounds the gap BETWEEN messages, not the total: the
/// backend publishes progress every ~100ms, so two minutes of silence means
/// it is stuck, not slow.
const STREAM_IDLE_TIMEOUT: Duration = Duration::from_secs(120);

/// How long a clean `shutdown` may take before the child is killed.
const SHUTDOWN_GRACE: Duration = Duration::from_secs(5);
const SHUTDOWN_POLL: Duration = Duration::from_millis(50);

/// Bridge failure — carries the human-readable reason.
///
/// Implements [`std::error::Error`] so binaries returning
/// `Result<T, Box<dyn std::error::Error>>` can propagate with `?`.
#[derive(Debug, Clone)]
pub struct BridgeError(pub String);

impl fmt::Display for BridgeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "python bridge: {}", self.0)
    }
}

impl std::error::Error for BridgeError {}

/// Shorthand for bridge results.
pub type BridgeResult<T> = Result<T, BridgeError>;

fn bridge_error(message: impl fmt::Display) -> BridgeError {
    BridgeError(message.to_string())
}

/// Read ONE newline-terminated line from `reader` under a deadline.
///
/// The read itself is blocking and cannot be cancelled, so it runs on a
/// detached thread that owns the lock and reports the line over a channel.
/// The `Arc` is CLONED into the thread, never consumed, so the caller's
/// handle (and the buffered stream behind it) stays usable afterwards. On
/// expiry `on_timeout` is invoked (the caller kills the child, which closes
/// the pipe and lets the reader finish) and the error is returned
/// immediately — the UI thread is released either way.
fn read_line_within<R>(
    reader: &Arc<Mutex<R>>,
    timeout: Duration,
    on_timeout: impl FnOnce(),
) -> BridgeResult<String>
where
    R: BufRead + Send + 'static,
{
    let (tx, rx) = mpsc::channel::<BridgeResult<String>>();
    let mut on_timeout = Some(on_timeout);
    let reader = Arc::clone(reader);
    std::thread::spawn(move || {
        let mut guard = match reader.lock() {
            Ok(guard) => guard,
            Err(err) => {
                let _ = tx.send(Err(bridge_error(format!("reader lock: {err}"))));
                return;
            }
        };
        let mut line = String::new();
        match guard.read_line(&mut line) {
            Ok(0) => {
                let _ = tx.send(Err(bridge_error("backend closed the stream")));
            }
            Ok(_) => {
                let _ = tx.send(Ok(line));
            }
            Err(err) => {
                let _ = tx.send(Err(bridge_error(format!("read: {err}"))));
            }
        }
        // `line`/`tx` dropped here: the lock is released so a later call (or
        // the next command after a kill) is not wedged behind this thread.
    });
    match rx.recv_timeout(timeout) {
        Ok(result) => result,
        Err(mpsc::RecvTimeoutError::Timeout) => {
            if let Some(kill) = on_timeout.take() {
                kill();
            }
            Err(bridge_error(format!(
                "backend produced no response within {}s — watchdog killed it",
                timeout.as_secs()
            )))
        }
        // The reader thread died without answering (lock poisoned, thread
        // panicked). Never fall back to blocking.
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            Err(bridge_error("backend reader stopped before responding"))
        }
    }
}

/// Command sent to the Python backend.
#[derive(Debug, Clone, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum BackendCommand {
    ListSymbols,
    GetMarketSnapshot {
        symbol: Option<String>,
        timeframe: Option<String>,
        limit: Option<i64>,
        /// One-shot versioned `market_chart` restore payload. Omitted on all
        /// subsequent fetches; the Python service treats it authoritatively.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        restore: Option<serde_json::Value>,
        /// Fast switch controls: avoid resending 530 watchlist sparklines or
        /// blocking on full-history strategy compute during phase-1 render.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        include_symbols: Option<bool>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        include_strategy: Option<bool>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        fast_switch: Option<bool>,
    },
    /// Pure viewport change: recompile the overlay for a new visible bar
    /// window WITHOUT re-sending bars, watchlist quotes or download state.
    /// The backend echoes symbol/timeframe/generation so a stale answer can
    /// be dropped before it touches the current chart.
    ViewportUpdate {
        symbol: Option<String>,
        timeframe: Option<String>,
        limit: Option<i64>,
        visible_start: i64,
        visible_end: i64,
        generation: u64,
    },
    /// Keyset-paginated read of older historical candles strictly before `before`.
    LoadOlderBars {
        symbol: String,
        timeframe: String,
        before: String,
        limit: i64,
        generation: u64,
    },
    /// Read-only sliced OHLCV window + exact MARKET indicator overlays for
    /// Strategy Lab's docked Trade Forensic Chart.
    LoadTradeBars {
        symbol: String,
        timeframe: String,
        entry_ts: String,
        exit_ts: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        strategy: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        mode: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        parameters: Option<serde_json::Map<String, serde_json::Value>>,
        pre_bars: usize,
        post_bars: usize,
        request_id: u64,
    },
    /// Incremental live 15m candle delta for the active MARKET symbol/timeframe.
    GetMarketDelta {
        symbol: String,
        timeframe: String,
    },
    /// Read-only recovery, capacity, and gap health status for the active MARKET symbol.
    GetRecoveryHealth {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        symbol: Option<String>,
    },
    /// Explicitly run bounded gap recovery for one symbol (never activates collector).
    RunRecovery {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        symbol: Option<String>,
    },
    /// Route a central `indicator:*` chart action through MarketStrategyService
    /// and return an updated read-only Market snapshot.
    MarketAction {
        action: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        symbol: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        timeframe: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        limit: Option<i64>,
        /// Explicit restore retry payload (normally only the startup snapshot
        /// carries it). Idempotent: replaces, never appends.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        restore: Option<serde_json::Value>,
        /// Visible bar window for viewport-only recompiles (no strategy rerun).
        #[serde(default, skip_serializing_if = "Option::is_none")]
        visible_start: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        visible_end: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        compact: Option<bool>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        fast_switch: Option<bool>,
    },
    GetDownloadSnapshot,
    CancelDownload,
    /// Forward SYSTEM's verified remote broker session to the local worker so
    /// Historical Download reads the exact same verified broker state/version.
    SyncBrokerSession {
        gateway_instance_id: String,
        session: serde_json::Value,
    },
    /// One Historical-Download console wire (`dl:*`), applied by the
    /// composition service that owns the preserved Python engine.
    DownloadAction {
        action: serde_json::Value,
    },
    GetSystemSnapshot {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        selected_id: Option<String>,
    },
    ConnectBroker {
        broker_id: String,
        credentials: std::collections::HashMap<String, String>,
    },
    /// Save-only: store credentials in the vault WITHOUT authenticating.
    /// Connecting is a separate explicit action.
    SaveBrokerCredentials {
        broker_id: String,
        credentials: std::collections::HashMap<String, String>,
    },
    DisconnectBroker {
        broker_id: String,
    },
    GetPortfolioSnapshot,
    GetLiveSnapshot,
    /// A host-mode UI action for the live service (setup/mode/start/stop/
    /// halt/arm). The Live view never mutates state in Rust — it queues the
    /// action and the backend applies it and answers with a fresh snapshot.
    LiveAction {
        action: serde_json::Value,
    },
    GetResearchSnapshot,
    GetLabSnapshot,
    SelectLabStrategy {
        strategy: String,
        symbols: Vec<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        timeframe: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        start: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        end: Option<String>,
        capital: f64,
        mode: String,
        /// Param Socket values; omitted from JSON when empty (defaults apply).
        #[serde(default, skip_serializing_if = "std::collections::HashMap::is_empty")]
        parameters: std::collections::HashMap<String, f64>,
    },
    RunBacktest {
        strategy: String,
        symbols: Vec<String>,
        timeframe: Option<String>,
        start: Option<String>,
        end: Option<String>,
        capital: f64,
        mode: String,
        #[serde(default, skip_serializing_if = "std::collections::HashMap::is_empty")]
        parameters: std::collections::HashMap<String, f64>,
    },
    /// Measured data-completeness probe for the Lab config strip. The backend
    /// counts real rows; the percentage is derived in `lab_coverage` (Rust).
    LabCoverage {
        symbols: Vec<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        timeframe: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        start: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        end: Option<String>,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        full: bool,
    },
    /// Cooperative stop of an in-flight run. The backend polls the flag
    /// between symbols, so a cancel can never leave a half-written result.
    CancelBacktest,
    SaveLabStrategy {
        strategy: String,
        code: String,
    },
    CreateStrategy {
        name: String,
        code: String,
    },
    DuplicateStrategy {
        source_name: String,
        copy_name: String,
    },
    ArchiveStrategy {
        strategy: String,
    },
    ValidateStrategy {
        code: String,
    },
    AiAssistStrategy {
        prompt: String,
        name: String,
    },
    /// Save the shared research selection. Strategy is correlation/display only.
    SaveLabUniverse {
        strategy: String,
        symbols: Vec<String>,
        expected_revision: u64,
    },
    Shutdown,
}

/// Response from the Python backend.
#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum BackendResponse {
    Ready { data: ReadyData },
    SymbolsListed { data: SymbolsData },
    MarketSnapshot { data: serde_json::Value },
    MarketDelta { data: serde_json::Value },
    RecoveryHealth { data: serde_json::Value },
    ViewportUpdate { data: serde_json::Value },
    OlderBars { data: serde_json::Value },
    TradeBars { data: serde_json::Value },
    DownloadSnapshot { data: serde_json::Value },
    SystemSnapshot { data: serde_json::Value },
    PortfolioSnapshot { data: serde_json::Value },
    LiveSnapshot { data: serde_json::Value },
    ResearchSnapshot { data: serde_json::Value },
    LabSnapshot { data: serde_json::Value },
    LabCoverage { data: serde_json::Value },
    LabUniverse { data: serde_json::Value },
    StrategyCreated { data: serde_json::Value },
    StrategyDuplicated { data: serde_json::Value },
    StrategyArchived { data: serde_json::Value },
    StrategyValidated { data: serde_json::Value },
    AiStrategyAssisted { data: serde_json::Value },
    Error { data: ErrorData },
}

#[derive(Debug, Clone, Deserialize)]
pub struct ReadyData {
    pub backend: String,
    pub version: String,
    pub data_dir: String,
    pub strategy_dir: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SymbolsData {
    pub symbols: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ErrorData {
    pub message: String,
}

enum PendingSink {
    OneShot(mpsc::Sender<BridgeResult<String>>),
    Stream(mpsc::Sender<BridgeResult<String>>),
}

fn splice_req_id(json: &str, req_id: u64) -> String {
    let trimmed = json.trim_start();
    if let Some(rest) = trimmed.strip_prefix('{') {
        format!("{{\"req_id\":{req_id},{rest}")
    } else {
        json.to_string()
    }
}

fn is_msg_type(line: &str, msg_type: &str) -> bool {
    let trimmed = line.trim_start();
    let compact = format!(r#"{{"type":"{msg_type}""#);
    let spaced = format!(r#"{{"type": "{msg_type}""#);
    if let Some(rest) = trimmed
        .strip_prefix(&compact)
        .or_else(|| trimmed.strip_prefix(&spaced))
    {
        return matches!(
            rest.as_bytes().first(),
            Some(b',') | Some(b'}') | Some(b' ')
        );
    }
    if trimmed.len() < 32_768 && line.contains(msg_type) {
        if let Ok(value) = serde_json::from_str::<serde_json::Value>(trimmed) {
            return value.get("type").and_then(|v| v.as_str()) == Some(msg_type);
        }
    }
    false
}

fn extract_req_id(line: &str) -> Option<u64> {
    let idx = line.rfind("\"req_id\"")?;
    let after_key = line.get(idx + "\"req_id\"".len()..)?;
    let colon = after_key.find(':')?;
    let trimmed = after_key.get(colon + 1..)?.trim_start();
    let end = trimmed
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(trimmed.len());
    if end == 0 {
        return None;
    }
    trimmed[..end].parse::<u64>().ok()
}

/// Python backend process handle (thread-safe multiplexed stdin/stdout router).
/// Owns a Windows Job Object configured with `KILL_ON_JOB_CLOSE` so closing
/// or crashing the desktop shell tears down Python AND any spawned descendant
/// processes with zero orphans left behind.
#[cfg(target_os = "windows")]
struct JobGuard(*mut std::ffi::c_void);

#[cfg(target_os = "windows")]
unsafe impl Send for JobGuard {}
#[cfg(target_os = "windows")]
unsafe impl Sync for JobGuard {}

#[cfg(target_os = "windows")]
impl Drop for JobGuard {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                job_win32::CloseHandle(self.0);
            }
            self.0 = std::ptr::null_mut();
        }
    }
}

#[cfg(target_os = "windows")]
mod job_win32 {
    use std::ffi::c_void;

    const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION: i32 = 9;
    const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;

    #[repr(C)]
    #[derive(Default)]
    struct IoCounters {
        read_operation_count: u64,
        write_operation_count: u64,
        other_operation_count: u64,
        read_transfer_count: u64,
        write_transfer_count: u64,
        other_transfer_count: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct JobObjectBasicLimitInformation {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: u32,
        scheduling_class: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct JobObjectExtendedLimitInformation {
        basic_limit_information: JobObjectBasicLimitInformation,
        io_info: IoCounters,
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(lp_job_attributes: *mut c_void, lp_name: *const u16) -> *mut c_void;
        fn SetInformationJobObject(
            h_job: *mut c_void,
            job_object_information_class: i32,
            lp_job_object_information: *const c_void,
            cb_job_object_information_length: u32,
        ) -> i32;
        fn AssignProcessToJobObject(h_job: *mut c_void, h_process: *mut c_void) -> i32;
        pub fn CloseHandle(h_object: *mut c_void) -> i32;
    }

    pub fn attach_kill_on_close(process_handle: *mut c_void) -> Option<super::JobGuard> {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null_mut(), std::ptr::null());
            if job.is_null() {
                return None;
            }
            let mut info = JobObjectExtendedLimitInformation::default();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                job,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                (&info as *const JobObjectExtendedLimitInformation).cast::<c_void>(),
                std::mem::size_of::<JobObjectExtendedLimitInformation>() as u32,
            );
            if ok == 0 || AssignProcessToJobObject(job, process_handle) == 0 {
                CloseHandle(job);
                return None;
            }
            Some(super::JobGuard(job))
        }
    }
}

pub struct PythonBackend {
    process: Arc<Mutex<Child>>,
    #[cfg(target_os = "windows")]
    _job: Option<JobGuard>,
    stdin: Arc<Mutex<ChildStdin>>,
    next_req_id: AtomicU64,
    waiters: Arc<Mutex<HashMap<u64, PendingSink>>>,
    default_stream: Arc<Mutex<Option<mpsc::Sender<BridgeResult<String>>>>>,
    push_stream: Arc<Mutex<Option<mpsc::Sender<BridgeResult<String>>>>>,
    reader_error: Arc<Mutex<Option<String>>>,
}

impl PythonBackend {
    /// Chapter dirs of the repo this binary was built from, derived from the
    /// executable path (`<root>/rust/target/<profile>/vayren-shell`).
    /// The backend must always run THESE chapters — never whatever editable
    /// install happens to be active globally (several checkouts share one
    /// interpreter, and a stale pointer serves ancient backend code).
    fn chapter_paths() -> Option<std::ffi::OsString> {
        const CHAPTERS: [&str; 9] = [
            "app",
            "core",
            "data",
            "market",
            "strategy",
            "backtest",
            "risk",
            "execution",
            "broker",
        ];
        // Dev/test fallback: when the binary has been relocated away from the
        // source tree (some CI runners), resolve the chapters from the crate's
        // compile-time manifest directory instead. This is never used by a
        // shipped release binary (debug_assertions only).
        #[cfg(debug_assertions)]
        if let Some(manifest_dir) = option_env!("CARGO_MANIFEST_DIR") {
            let manifest_dir = std::path::PathBuf::from(manifest_dir);
            for candidate in [manifest_dir.clone(), manifest_dir.join("../..")] {
                let repo_root = candidate;
                if repo_root.join("src").join("app").is_dir() {
                    let src_dir = repo_root.join("src");
                    let mut paths: Vec<std::path::PathBuf> = vec![src_dir.clone()];
                    paths.extend(CHAPTERS.iter().map(|c| src_dir.join(c)));
                    if let Some(existing) = std::env::var_os("PYTHONPATH") {
                        paths.extend(std::env::split_paths(&existing));
                    }
                    if let Ok(joined) = std::env::join_paths(paths) {
                        return Some(joined);
                    }
                }
            }
        }

        let mut dir = std::env::current_exe().ok()?;
        dir.pop();
        for _ in 0..12 {
            if dir.join("src").join("app").is_dir() {
                let src_dir = dir.join("src");
                let mut paths: Vec<std::path::PathBuf> = vec![src_dir.clone()];
                paths.extend(CHAPTERS.iter().map(|c| src_dir.join(c)));
                if let Some(existing) = std::env::var_os("PYTHONPATH") {
                    paths.extend(std::env::split_paths(&existing));
                }
                return std::env::join_paths(paths).ok();
            }
            if dir.join("vayren-core").join("src").join("app").is_dir() {
                let src_dir = dir.join("vayren-core").join("src");
                let mut paths: Vec<std::path::PathBuf> = vec![src_dir.clone()];
                paths.extend(CHAPTERS.iter().map(|c| src_dir.join(c)));
                if let Some(existing) = std::env::var_os("PYTHONPATH") {
                    paths.extend(std::env::split_paths(&existing));
                }
                return std::env::join_paths(paths).ok();
            }
            if !dir.pop() {
                break;
            }
        }
        None
    }

    /// Spawn one backend child process with no console window ever.
    fn spawn_child(program: &str, data_dir: &str, strategy_dir: &str) -> BridgeResult<Child> {
        let mut command = Command::new(program);
        match Self::chapter_paths() {
            Some(paths) => {
                command.env("PYTHONPATH", paths);
            }
            None => {
                return Err(bridge_error(format!(
                    "chapter layout unresolvable from {} — refusing to start a possibly stale backend",
                    std::env::current_exe()
                        .map(|p| p.display().to_string())
                        .unwrap_or_else(|_| "<unknown exe>".to_string())
                )));
            }
        }
        #[cfg(target_os = "windows")]
        {
            // CREATE_NO_WINDOW: a console-subsystem child of a GUI parent
            // would otherwise pop its own terminal (the exact black window
            // users reported). Pipes carry the protocol; no console needed.
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        command
            .arg("-m")
            .arg("app.headless")
            .arg("--data-dir")
            .arg(data_dir)
            .arg("--strategy-dir")
            .arg(strategy_dir)
            .arg("--log-level")
            .arg("INFO")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit()) // Python logs go to stderr
            .spawn()
            .map_err(|e| bridge_error(format!("spawn python backend ({program}): {e}")))
    }

    /// Spawn the headless Python backend with no console window ever.
    ///
    /// Prefers `python` with `CREATE_NO_WINDOW` (fast startup and working
    /// stderr pipe with zero console flash); falls back to `pythonw` if
    /// `python` fails to spawn or complete the ready handshake.
    pub fn spawn(data_dir: &str, strategy_dir: &str) -> BridgeResult<(Self, ReadyData)> {
        match Self::spawn_ready("python", data_dir, strategy_dir) {
            Ok(ready) => Ok(ready),
            Err(first) => match Self::spawn_ready("pythonw", data_dir, strategy_dir) {
                Ok(ready) => Ok(ready),
                Err(_) => Err(first),
            },
        }
    }

    /// Spawn one interpreter and complete the `ready` handshake with it.
    fn spawn_ready(
        program: &str,
        data_dir: &str,
        strategy_dir: &str,
    ) -> BridgeResult<(Self, ReadyData)> {
        let mut child = Self::spawn_child(program, data_dir, strategy_dir)?;
        #[cfg(target_os = "windows")]
        let job = {
            use std::os::windows::io::AsRawHandle;
            job_win32::attach_kill_on_close(child.as_raw_handle().cast())
        };

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| bridge_error("backend stdin not captured"))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| bridge_error("backend stdout not captured"))?;

        let reader = Arc::new(Mutex::new(BufReader::new(stdout)));

        // Wait for the "ready" message, under the same deadline every other
        // read uses: an interpreter that starts but never speaks the protocol
        // (a `pythonw` stub) must fail fast instead of hanging startup.
        let line = match read_line_within(&reader, RESPONSE_TIMEOUT, || {
            let _ = child.kill();
        }) {
            Ok(line) => line,
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(err);
            }
        };

        let response: BackendResponse = serde_json::from_str(&line)
            .map_err(|e| bridge_error(format!("parse ready message: {e}")))?;

        match response {
            BackendResponse::Ready { data } => {
                let waiters: Arc<Mutex<HashMap<u64, PendingSink>>> =
                    Arc::new(Mutex::new(HashMap::new()));
                let default_stream: Arc<Mutex<Option<mpsc::Sender<BridgeResult<String>>>>> =
                    Arc::new(Mutex::new(None));
                let push_stream: Arc<Mutex<Option<mpsc::Sender<BridgeResult<String>>>>> =
                    Arc::new(Mutex::new(None));
                let reader_error: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
                let r_waiters = Arc::clone(&waiters);
                let r_stream = Arc::clone(&default_stream);
                let r_push = Arc::clone(&push_stream);
                let r_err = Arc::clone(&reader_error);
                let _ = std::thread::Builder::new()
                    .name("vayren-ipc-reader".to_string())
                    .spawn(move || {
                        let Ok(mut guard) = reader.lock() else {
                            return;
                        };
                        let mut buf = String::new();
                        loop {
                            buf.clear();
                            match guard.read_line(&mut buf) {
                                Ok(0) => {
                                    let msg = "backend closed the stream".to_string();
                                    if let Ok(mut err_slot) = r_err.lock() {
                                        *err_slot = Some(msg.clone());
                                    }
                                    if let Ok(mut map) = r_waiters.lock() {
                                        for (_, sink) in map.drain() {
                                            let err = Err(bridge_error(&msg));
                                            let _ = match sink {
                                                PendingSink::OneShot(tx) => tx.send(err),
                                                PendingSink::Stream(tx) => tx.send(err),
                                            };
                                        }
                                    }
                                    if let Ok(mut ds) = r_stream.lock() {
                                        if let Some(tx) = ds.take() {
                                            let _ = tx.send(Err(bridge_error(&msg)));
                                        }
                                    }
                                    break;
                                }
                                Ok(_) => {
                                    let line = std::mem::take(&mut buf);
                                    let is_progress = is_msg_type(&line, "lab_progress");
                                    let is_delta_push = is_msg_type(&line, "market_delta_push");
                                    let req_id = extract_req_id(&line);
                                    if let Some(id) = req_id {
                                        if let Ok(mut map) = r_waiters.lock() {
                                            if is_progress {
                                                if let Some(PendingSink::Stream(tx)) = map.get(&id)
                                                {
                                                    let _ = tx.send(Ok(line));
                                                }
                                            } else if let Some(sink) = map.remove(&id) {
                                                let _ = match sink {
                                                    PendingSink::OneShot(tx) => tx.send(Ok(line)),
                                                    PendingSink::Stream(tx) => tx.send(Ok(line)),
                                                };
                                            }
                                        }
                                    } else if is_delta_push {
                                        if let Ok(ps) = r_push.lock() {
                                            if let Some(ref tx) = *ps {
                                                let _ = tx.send(Ok(line));
                                            }
                                        }
                                    } else if is_progress {
                                        if let Ok(ds) = r_stream.lock() {
                                            if let Some(ref tx) = *ds {
                                                let _ = tx.send(Ok(line));
                                            }
                                        }
                                    }
                                }
                                Err(err) => {
                                    let msg = format!("read: {err}");
                                    if let Ok(mut err_slot) = r_err.lock() {
                                        *err_slot = Some(msg.clone());
                                    }
                                    if let Ok(mut map) = r_waiters.lock() {
                                        for (_, sink) in map.drain() {
                                            let err = Err(bridge_error(&msg));
                                            let _ = match sink {
                                                PendingSink::OneShot(tx) => tx.send(err),
                                                PendingSink::Stream(tx) => tx.send(err),
                                            };
                                        }
                                    }
                                    break;
                                }
                            }
                        }
                    });
                let backend = Self {
                    process: Arc::new(Mutex::new(child)),
                    #[cfg(target_os = "windows")]
                    _job: job,
                    stdin: Arc::new(Mutex::new(stdin)),
                    next_req_id: AtomicU64::new(1),
                    waiters,
                    default_stream,
                    push_stream,
                    reader_error,
                };
                Ok((backend, data))
            }
            BackendResponse::Error { data } => Err(bridge_error(format!(
                "backend startup failed: {}",
                data.message
            ))),
            _ => Err(bridge_error("expected ready, got another response")),
        }
    }

    /// Register the sink for unsolicited `market_delta_push` lines (live
    /// provisional-candle updates emitted by the worker between polls).
    pub fn set_push_sink(&self, tx: mpsc::Sender<BridgeResult<String>>) {
        if let Ok(mut slot) = self.push_stream.lock() {
            *slot = Some(tx);
        }
    }

    /// Send a command and wait for its `req_id`-matched response under a deadline.
    pub fn send_command(&self, command: BackendCommand) -> BridgeResult<BackendResponse> {
        if let Ok(err) = self.reader_error.lock() {
            if let Some(ref msg) = *err {
                return Err(bridge_error(msg));
            }
        }
        let is_shutdown = matches!(command, BackendCommand::Shutdown);
        let req_id = self.next_req_id.fetch_add(1, Ordering::Relaxed);
        let raw_json =
            serde_json::to_string(&command).map_err(|e| bridge_error(format!("encode: {e}")))?;
        let json = splice_req_id(&raw_json, req_id);

        let (tx, rx) = mpsc::channel::<BridgeResult<String>>();
        if !is_shutdown {
            self.waiters
                .lock()
                .map_err(|e| bridge_error(format!("waiter lock: {e}")))?
                .insert(req_id, PendingSink::OneShot(tx));
        }

        {
            let mut stdin = self
                .stdin
                .lock()
                .map_err(|e| bridge_error(format!("stdin lock: {e}")))?;
            if let Err(err) = writeln!(stdin, "{json}").and_then(|()| stdin.flush()) {
                if let Ok(mut map) = self.waiters.lock() {
                    map.remove(&req_id);
                }
                return Err(bridge_error(format!("write: {err}")));
            }
        }

        if is_shutdown {
            return Ok(BackendResponse::SystemSnapshot {
                data: serde_json::Value::Null,
            });
        }

        let line = match rx.recv_timeout(RESPONSE_TIMEOUT) {
            Ok(res) => res?,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                if let Ok(mut map) = self.waiters.lock() {
                    map.remove(&req_id);
                }
                self.kill_child("response timeout");
                return Err(bridge_error(format!(
                    "backend produced no response within {}s — watchdog killed it",
                    RESPONSE_TIMEOUT.as_secs()
                )));
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                if let Ok(mut map) = self.waiters.lock() {
                    map.remove(&req_id);
                }
                return Err(bridge_error("backend reader stopped before responding"));
            }
        };

        let response: BackendResponse =
            serde_json::from_str(&line).map_err(|e| bridge_error(format!("decode: {e}")))?;
        Ok(response)
    }

    /// Send a command that STREAMS while it runs without blocking parallel market IPC.
    pub fn send_command_streaming(
        &self,
        command: BackendCommand,
        mut on_progress: impl FnMut(serde_json::Value),
        mut on_error: impl FnMut(String),
    ) -> BridgeResult<BackendResponse> {
        if let Ok(err) = self.reader_error.lock() {
            if let Some(ref msg) = *err {
                return Err(bridge_error(msg));
            }
        }
        let req_id = self.next_req_id.fetch_add(1, Ordering::Relaxed);
        let raw_json =
            serde_json::to_string(&command).map_err(|e| bridge_error(format!("encode: {e}")))?;
        let json = splice_req_id(&raw_json, req_id);

        let (tx, rx) = mpsc::channel::<BridgeResult<String>>();
        {
            self.waiters
                .lock()
                .map_err(|e| bridge_error(format!("waiter lock: {e}")))?
                .insert(req_id, PendingSink::Stream(tx.clone()));
            if let Ok(mut ds) = self.default_stream.lock() {
                *ds = Some(tx);
            }
        }

        {
            let mut stdin = self
                .stdin
                .lock()
                .map_err(|e| bridge_error(format!("stdin lock: {e}")))?;
            if let Err(err) = writeln!(stdin, "{json}").and_then(|()| stdin.flush()) {
                if let Ok(mut map) = self.waiters.lock() {
                    map.remove(&req_id);
                }
                if let Ok(mut ds) = self.default_stream.lock() {
                    *ds = None;
                }
                return Err(bridge_error(format!("write: {err}")));
            }
        }

        let res = loop {
            let line = match rx.recv_timeout(STREAM_IDLE_TIMEOUT) {
                Ok(r) => r?,
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    self.kill_child("stream idle timeout");
                    break Err(bridge_error(format!(
                        "stream idle for {}s — watchdog killed backend",
                        STREAM_IDLE_TIMEOUT.as_secs()
                    )));
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    break Err(bridge_error("backend stream disconnected"));
                }
            };
            if is_msg_type(&line, "lab_progress") {
                let value: serde_json::Value = serde_json::from_str(&line)
                    .map_err(|e| bridge_error(format!("decode: {e}")))?;
                match value.get("data") {
                    Some(data) => on_progress(data.clone()),
                    None => on_error("lab_progress without data".to_string()),
                }
                continue;
            }
            let response: BackendResponse =
                serde_json::from_str(&line).map_err(|e| bridge_error(format!("decode: {e}")))?;
            break Ok(response);
        };

        if let Ok(mut map) = self.waiters.lock() {
            map.remove(&req_id);
        }
        if let Ok(mut ds) = self.default_stream.lock() {
            *ds = None;
        }
        res
    }

    /// Force-kill the backend child. A kill closes its stdout pipe, which is
    /// what unblocks any in-flight reader thread. Best-effort: an already-dead
    /// child is not an error (there is nothing left to clean up).
    pub fn kill_child(&self, reason: &str) {
        if let Ok(mut process) = self.process.lock() {
            match process.kill() {
                Ok(()) => eprintln!("python bridge: killed backend ({reason})"),
                Err(err) => eprintln!("python bridge: kill failed ({reason}): {err}"),
            }
        }
    }

    /// Concurrent multiplexed command round-trip through a shared handle.
    pub fn lock_send(
        backend: &Arc<PythonBackend>,
        command: BackendCommand,
    ) -> BridgeResult<BackendResponse> {
        backend.send_command(command)
    }

    /// Fire-and-forget cancellation: writes `cancel_backtest` without registering
    /// a `OneShot` waiter, because `headless.py` sets `_LAB_CANCEL` and emits no
    /// standalone response line. Blocking in `send_command` caused a 120s timeout
    /// that killed the healthy Python backend process.
    pub fn send_cancel(&self) -> BridgeResult<()> {
        if let Ok(err) = self.reader_error.lock() {
            if let Some(ref msg) = *err {
                return Err(bridge_error(msg));
            }
        }
        let req_id = self.next_req_id.fetch_add(1, Ordering::Relaxed);
        let raw_json = serde_json::to_string(&BackendCommand::CancelBacktest)
            .map_err(|e| bridge_error(format!("encode: {e}")))?;
        let json = splice_req_id(&raw_json, req_id);
        let mut stdin = self
            .stdin
            .lock()
            .map_err(|e| bridge_error(format!("stdin lock: {e}")))?;
        writeln!(stdin, "{json}")
            .and_then(|()| stdin.flush())
            .map_err(|err| bridge_error(format!("write: {err}")))
    }

    pub fn lock_send_cancel(backend: &Arc<PythonBackend>) -> BridgeResult<()> {
        backend.send_cancel()
    }

    /// Concurrent multiplexed streaming round-trip through a shared handle.
    pub fn lock_send_streaming(
        backend: &Arc<PythonBackend>,
        command: BackendCommand,
        on_progress: impl FnMut(serde_json::Value),
        on_error: impl FnMut(String),
    ) -> BridgeResult<BackendResponse> {
        backend.send_command_streaming(command, on_progress, on_error)
    }

    /// Shut the backend down gracefully, then FORCE it down if it hangs.
    ///
    /// A bare `process.wait()` blocks forever when the backend ignores the
    /// shutdown command (wedged worker thread, blocked native call). The app
    /// window would already be closed at that point, so an infinite wait means
    /// a process nobody can get rid of. After a bounded grace period the
    /// child is killed and the shutdown is reported as an error — the caller
    /// sees what happened instead of hanging.
    pub fn shutdown(&self) -> BridgeResult<()> {
        let _ = self.send_command(BackendCommand::Shutdown);

        let mut process = self
            .process
            .lock()
            .map_err(|e| bridge_error(format!("process lock: {e}")))?;

        let deadline = Instant::now() + SHUTDOWN_GRACE;
        loop {
            match process.try_wait() {
                Ok(Some(_status)) => return Ok(()),
                Ok(None) => {}
                Err(err) => return Err(bridge_error(format!("wait: {err}"))),
            }
            if Instant::now() >= deadline {
                let _ = process.kill();
                // Reap the killed child so no zombie is left behind.
                let _ = process.wait();
                return Err(bridge_error(format!(
                    "backend did not exit within {}s after shutdown — killed it",
                    SHUTDOWN_GRACE.as_secs()
                )));
            }
            std::thread::sleep(SHUTDOWN_POLL);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_command_serialization() {
        let cmd = BackendCommand::ListSymbols;
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(json, r#"{"type":"list_symbols"}"#);
    }

    #[test]
    fn test_download_command_and_response_wire_shape() {
        let cmd = BackendCommand::DownloadAction {
            action: serde_json::Value::String("dl:download".to_string()),
        };
        assert_eq!(
            serde_json::to_string(&cmd).unwrap(),
            r#"{"type":"download_action","action":"dl:download"}"#
        );
        let snapshot = BackendCommand::GetDownloadSnapshot;
        assert_eq!(
            serde_json::to_string(&snapshot).unwrap(),
            r#"{"type":"get_download_snapshot"}"#
        );
        let response: BackendResponse = serde_json::from_str(
            r#"{"type":"download_snapshot","data":{"busy":false,"interval_items":["1m"]}}"#,
        )
        .unwrap();
        match response {
            BackendResponse::DownloadSnapshot { data } => {
                assert_eq!(data["interval_items"][0], "1m");
            }
            _ => panic!("Expected DownloadSnapshot response"),
        }
    }

    #[test]
    fn test_response_deserialization() {
        let json = r#"{"type":"ready","data":{"backend":"vayren-headless","version":"1.18.0","data_dir":"/tmp","strategy_dir":"/tmp"}}"#;
        let response: BackendResponse = serde_json::from_str(json).unwrap();
        match response {
            BackendResponse::Ready { data } => {
                assert_eq!(data.backend, "vayren-headless");
                assert_eq!(data.version, "1.18.0");
            }
            _ => panic!("Expected Ready response"),
        }
    }

    #[test]
    fn test_trade_bars_response_deserialization() {
        let json = r#"{"type":"trade_bars","data":{"symbol":"AARTIIND","timeframe":"30m","bars":[{"time":"2016-06-14 13:45:00","open":124.7,"high":125.1,"low":124.5,"close":124.9,"volume":1200}]}}"#;
        let response: BackendResponse = serde_json::from_str(json).unwrap();
        match response {
            BackendResponse::TradeBars { data } => {
                assert_eq!(data["symbol"], "AARTIIND");
                assert_eq!(data["bars"].as_array().unwrap().len(), 1);
            }
            _ => panic!("Expected TradeBars response"),
        }
    }

    #[test]
    fn test_market_snapshot_command_serialization() {
        let cmd = BackendCommand::GetMarketSnapshot {
            symbol: Some("RELIANCE".to_string()),
            timeframe: None,
            limit: Some(150),
            restore: None,
            include_symbols: None,
            include_strategy: None,
            fast_switch: None,
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(
            json,
            r#"{"type":"get_market_snapshot","symbol":"RELIANCE","timeframe":null,"limit":150}"#
        );
    }

    #[test]
    fn test_market_snapshot_ingestion() {
        let data = serde_json::json!({
            "symbols": [{"symbol": "RELIANCE", "price": 2500.0, "change_pct": 1.5}],
            "selected_symbol": "RELIANCE",
            "timeframes": ["15m", "30m"],
            "timeframe": "",
            "exchange": "",
            "bars": [
                {"time": "2026-09-18 09:15:00", "open": 1.0, "high": 2.0, "low": 0.5,
                 "close": 1.5, "volume": 100},
                {"time": "2026-09-18 09:30:00", "open": 1.5, "high": 2.5, "low": 1.0,
                 "close": 2.0, "volume": 200}
            ]
        });
        let mut state = crate::market::MarketState::default();
        crate::market::apply_snapshot_json(&mut state, &data);
        assert_eq!(state.selected_symbol, "RELIANCE");
        assert_eq!(state.bars.len(), 2);
        assert_eq!(state.symbols.len(), 1);
        assert!(matches!(state.status, crate::market::MarketStatus::Ready));
    }

    #[test]
    fn test_system_snapshot_command_serialization() {
        let json = serde_json::to_string(&BackendCommand::GetSystemSnapshot { selected_id: None })
            .unwrap();
        assert_eq!(json, r#"{"type":"get_system_snapshot"}"#);
    }

    #[test]
    fn test_connect_broker_command_serialization() {
        let mut creds = std::collections::HashMap::new();
        creds.insert("app_id".to_string(), "TEST_ID".to_string());
        let cmd = BackendCommand::ConnectBroker {
            broker_id: "fyers".to_string(),
            credentials: creds,
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert!(json.contains(r#""type":"connect_broker""#));
        assert!(json.contains(r#""broker_id":"fyers""#));
        assert!(json.contains(r#""app_id":"TEST_ID""#));
    }

    #[test]
    fn test_disconnect_broker_command_serialization() {
        let cmd = BackendCommand::DisconnectBroker {
            broker_id: "fyers".to_string(),
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(json, r#"{"type":"disconnect_broker","broker_id":"fyers"}"#);
    }

    #[test]
    fn test_system_snapshot_ingestion() {
        let data = serde_json::json!({
            "brokers": [
                {"id": "zerodha", "display_name": "Zerodha", "status": "CONNECTED",
                 "selected": false},
                {"id": "fyers", "display_name": "Fyers", "status": "LOGIN_REQUIRED",
                 "selected": true}
            ],
            "selected_id": "fyers",
            "environment": "paper",
            "status_raw": "LOGIN_REQUIRED",
            "configured": true,
            "can_login": true,
            "can_disconnect": false,
            "credential_fields": [
                {"key": "app_id", "label": "App ID", "secret": false, "required": true}
            ]
        });
        let ws = crate::broker_connection::BrokerWorkspace::from_json(&data);
        assert_eq!(ws.selected_id, "fyers");
        assert_eq!(ws.brokers.len(), 2);
        assert_eq!(ws.display_name, "Fyers");
        assert_eq!(ws.fields.len(), 1);
    }

    #[test]
    fn test_portfolio_snapshot_command_serialization() {
        let json = serde_json::to_string(&BackendCommand::GetPortfolioSnapshot).unwrap();
        assert_eq!(json, r#"{"type":"get_portfolio_snapshot"}"#);
    }

    #[test]
    fn test_portfolio_snapshot_ingestion() {
        let data = serde_json::json!({
            "mode": "PAPER",
            "lifecycle": "STOPPED",
            "broker": {"name": "paper", "connected": false},
            "positions": [],
            "orders": [],
            "fills": [],
            "pnl": {"realized": 0.0, "unrealized": 0.0, "total": 0.0},
            "risk": {"status": "READY"},
            "kill": {"halted": false}
        });
        let snapshot = crate::portfolio::PortfolioSnapshot::from_json(&data);
        assert_eq!(snapshot.mode, "PAPER");
        assert!(snapshot.positions.is_empty());
        assert!(!crate::portfolio::is_configured(&snapshot));
    }

    #[test]
    fn test_live_snapshot_command_serialization() {
        let json = serde_json::to_string(&BackendCommand::GetLiveSnapshot).unwrap();
        assert_eq!(json, r#"{"type":"get_live_snapshot"}"#);
    }

    #[test]
    fn test_live_snapshot_ingestion() {
        let data = serde_json::json!({
            "mode": "PAPER",
            "session_status": "STOPPED",
            "market_symbol": "RELIANCE",
            "market_timeframe": "15m",
            "market_bars": [{"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}],
            "positions": []
        });
        let mut state = crate::shell::demo_live_state();
        state.apply_snapshot(&data);
        assert_eq!(state.market_symbol, "RELIANCE");
        assert_eq!(state.market_bar_count, 1);
        assert_eq!(state.market_last_price, Some(1.5));
    }

    #[test]
    fn test_research_snapshot_command_serialization() {
        let json = serde_json::to_string(&BackendCommand::GetResearchSnapshot).unwrap();
        assert_eq!(json, r#"{"type":"get_research_snapshot"}"#);
    }

    #[test]
    fn test_research_snapshot_ingestion() {
        let data = serde_json::json!({
            "strategies": [{"name": "OBR", "description": "", "version": "v3"}],
            "experiments": [{"id": "exp1", "strategy": "OBR", "status": "COMPLETED"}],
            "selected_id": "",
            "running": false
        });
        let mut state = crate::research_state::demo_research_state();
        state.apply_host_snapshot(&data);
        assert_eq!(state.strategies.len(), 1);
        assert_eq!(state.strategies[0].name, "OBR");
        assert_eq!(state.experiments.len(), 1);
    }

    #[test]
    fn test_lab_snapshot_command_serialization() {
        let json = serde_json::to_string(&BackendCommand::GetLabSnapshot).unwrap();
        assert_eq!(json, r#"{"type":"get_lab_snapshot"}"#);
    }

    #[test]
    fn test_lab_snapshot_ingestion() {
        let data = serde_json::json!({
            "strategies": [{"name": "OBR", "modified": "18 Sep 26"}],
            "selected_name": "OBR",
            "mode": "buy",
            "run": "ready",
            "engine_wired": true,
            "config": {"universe": "NO UNIVERSE"},
            "results": null
        });
        let mut state = crate::shell::demo_lab_state();
        crate::lab::apply_snapshot_json(&mut state, &data);
        assert_eq!(state.strategies.len(), 1);
        assert_eq!(state.strategies[0].name, "OBR");
        assert_eq!(state.selected, Some(0));
    }

    #[test]
    fn test_save_lab_universe_command_serialization() {
        let cmd = BackendCommand::SaveLabUniverse {
            strategy: "OBR".to_string(),
            symbols: vec!["RELIANCE".to_string(), "TCS".to_string()],
            expected_revision: 3,
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(
            json,
            r#"{"type":"save_lab_universe","strategy":"OBR","symbols":["RELIANCE","TCS"],"expected_revision":3}"#
        );
    }

    #[test]
    fn test_select_lab_strategy_command_serialization() {
        let cmd = BackendCommand::SelectLabStrategy {
            strategy: "SMA Crossover".to_string(),
            symbols: vec!["RELIANCE".to_string()],
            timeframe: Some("15m".to_string()),
            start: Some("2026-01-01".to_string()),
            end: None,
            capital: 10000.0,
            mode: "buy".to_string(),
            parameters: std::collections::HashMap::new(),
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(
            json,
            r#"{"type":"select_lab_strategy","strategy":"SMA Crossover","symbols":["RELIANCE"],"timeframe":"15m","start":"2026-01-01","capital":10000.0,"mode":"buy"}"#
        );
    }

    #[test]
    fn test_lab_coverage_command_serialization() {
        let cmd = BackendCommand::LabCoverage {
            symbols: vec!["RELIANCE".to_string(), "TCS".to_string()],
            timeframe: Some("30m".to_string()),
            start: Some("2019-09-19".to_string()),
            end: Some("2026-08-18".to_string()),
            full: false,
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(
            json,
            r#"{"type":"lab_coverage","symbols":["RELIANCE","TCS"],"timeframe":"30m","start":"2019-09-19","end":"2026-08-18"}"#
        );
    }

    #[test]
    fn test_lab_coverage_response_is_its_own_kind() {
        let parsed: BackendResponse =
            serde_json::from_str(r#"{"type":"lab_coverage","data":{"bars_present":10}}"#).unwrap();
        assert!(matches!(parsed, BackendResponse::LabCoverage { .. }));
    }

    #[test]
    fn test_is_msg_type_ignores_payload_text_matches() {
        assert!(is_msg_type(
            r#"{"type":"lab_progress","data":{"completed":1},"req_id":7}"#,
            "lab_progress"
        ));
        assert!(is_msg_type(
            r#"{"data":{"completed":1},"type":"lab_progress","req_id":7}"#,
            "lab_progress"
        ));
        assert!(!is_msg_type(
            r##"{"type":"lab_snapshot","data":{"code":"# my note says \"lab_progress\""},"req_id":7}"##,
            "lab_progress"
        ));
    }

    #[test]
    fn test_run_backtest_command_serialization() {
        let cmd = BackendCommand::RunBacktest {
            strategy: "SMA Crossover".to_string(),
            symbols: vec!["RELIANCE".to_string()],
            timeframe: Some("15m".to_string()),
            start: Some("2026-01-01".to_string()),
            end: None,
            capital: 10000.0,
            mode: "buy".to_string(),
            parameters: std::collections::HashMap::from([("fast_period".to_string(), 9.0)]),
        };
        let json = serde_json::to_string(&cmd).unwrap();
        assert_eq!(
            json,
            r#"{"type":"run_backtest","strategy":"SMA Crossover","symbols":["RELIANCE"],"timeframe":"15m","start":"2026-01-01","end":null,"capital":10000.0,"mode":"buy","parameters":{"fast_period":9.0}}"#
        );
    }

    #[test]
    fn test_lab_run_result_ingestion() {
        let data = serde_json::json!({
            "strategies": [{"name": "SMA Crossover", "modified": "built-in"}],
            "selected_name": "SMA Crossover",
            "mode": "buy",
            "run": "complete",
            "engine_wired": true,
            "config": {"universe": "RELIANCE", "timeframe": "15m"},
            "results": {
                "metrics": {"net_profit": 1234.5, "total_trades": 10,
                    "win_rate": 60.0, "profit_factor": 1.5, "expectancy": 123.4,
                    "max_drawdown_pct": 2.5, "sharpe_ratio": 1.1, "avg_trade": 123.4},
                "ranking": [{"rank": 1, "symbol": "RELIANCE", "status": "ranked",
                    "net_profit": 1234.5, "return_pct": 1.2, "total_trades": 10,
                    "win_rate": 60.0, "profit_factor": 1.5, "max_drawdown_pct": 2.5,
                    "sharpe_ratio": 1.1}],
                "trades": [{"symbol": "RELIANCE", "side": "LONG",
                    "entry_time": "2026-01-02T09:15:00", "exit_time": "2026-01-02T15:30:00",
                    "entry_px": 100.0, "exit_px": 101.0, "pnl": 100.0,
                    "r_multiple": 1.0, "bars": 5, "reason": "SIGNAL", "winning": true}],
                "equity_curve": [{"equity": 1000000.0, "drawdown_pct": 0.0},
                    {"equity": 1001234.5, "drawdown_pct": 0.0}],
                "risk_notes": []
            }
        });
        let mut state = crate::shell::demo_lab_state();
        crate::lab::apply_snapshot_json(&mut state, &data);
        assert_eq!(state.run, crate::lab::RunState::Complete);
        let view = crate::lab::project(&state);
        assert!(view.show_results);
        assert_eq!(view.ranking.len(), 1);
        assert_eq!(view.trades.len(), 1);
        assert!(!view.equity.is_empty());
    }

    #[test]
    fn test_chapter_paths_resolves_repo_chapters() {
        // Test binaries run from target/debug/deps: walking up must reach
        // the repo root holding the src dirs.
        let paths = PythonBackend::chapter_paths().expect("repo root not found");
        let joined = paths.to_string_lossy();
        for chapter in ["app", "market", "strategy"] {
            assert!(joined.contains(chapter), "missing {chapter} in {joined}");
        }
    }

    #[test]
    fn test_bridge_error_converts_to_boxed_error() {
        let err = bridge_error("boom");
        let boxed: Box<dyn std::error::Error> = err.into();
        assert_eq!(boxed.to_string(), "python bridge: boom");
    }

    #[test]
    fn a_reader_that_never_answers_is_cut_off_not_waited_on_forever() {
        // The whole point of the deadline: a backend that stops talking must
        // not freeze the caller. The watchdog fires and the error returns
        // promptly instead of blocking on the pipe read.
        use std::io::Read;
        struct Silent;
        impl Read for Silent {
            fn read(&mut self, _buf: &mut [u8]) -> std::io::Result<usize> {
                // Block long past the test's deadline; killing the reader is
                // what normally ends this, and here the channel timeout does.
                std::thread::sleep(std::time::Duration::from_secs(30));
                Ok(0)
            }
        }
        let reader = Arc::new(Mutex::new(std::io::BufReader::new(Silent)));
        let started = std::time::Instant::now();
        let killed = Arc::new(Mutex::new(false));
        let flag = Arc::clone(&killed);
        let result: BridgeResult<String> =
            read_line_within(&reader, std::time::Duration::from_millis(100), move || {
                *flag.lock().expect("flag lock") = true;
            });
        let elapsed = started.elapsed();
        assert!(result.is_err(), "a silent backend is an error, not a hang");
        assert!(
            elapsed < std::time::Duration::from_secs(5),
            "must return at the deadline, took {elapsed:?}"
        );
        assert!(*killed.lock().expect("flag lock"), "watchdog must fire");
    }

    #[test]
    fn a_reader_that_answers_returns_the_line_within_the_deadline() {
        let reader = Arc::new(Mutex::new(std::io::BufReader::new(std::io::Cursor::new(
            b"{\"type\":\"ready\"}\n".to_vec(),
        ))));
        let line = read_line_within(&reader, std::time::Duration::from_secs(5), || {
            panic!("the watchdog must not fire when the backend answers");
        })
        .expect("line");
        assert_eq!(line, "{\"type\":\"ready\"}\n");
    }

    #[test]
    fn a_closed_stream_is_reported_not_treated_as_a_timeout() {
        let reader = Arc::new(Mutex::new(std::io::BufReader::new(std::io::Cursor::new(
            Vec::new(),
        ))));
        let result = read_line_within(&reader, std::time::Duration::from_secs(5), || {
            panic!("EOF is not a timeout")
        });
        assert!(result.is_err());
        assert!(result.unwrap_err().0.contains("closed the stream"));
    }

    #[test]
    fn market_action_command_serializes_cleanly() {
        let cmd = BackendCommand::MarketAction {
            action: "indicator:add:OBR C1C4".to_string(),
            symbol: Some("TEXRAIL".to_string()),
            timeframe: Some("30m".to_string()),
            limit: Some(500),
            restore: None,
            visible_start: None,
            visible_end: None,
            compact: None,
            fast_switch: None,
        };
        let raw = serde_json::to_value(&cmd).expect("serialize");
        assert_eq!(raw["type"], "market_action");
        assert_eq!(raw["action"], "indicator:add:OBR C1C4");
        assert_eq!(raw["symbol"], "TEXRAIL");
        assert_eq!(raw["timeframe"], "30m");
        assert_eq!(raw["limit"], 500);
    }
}
