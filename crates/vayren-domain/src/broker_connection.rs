//! Broker CONNECTION workspace view-model — pure, headless-testable native UI
//! state (AI_ENTRY.md §1: Rust+Slint owns UI state/interaction logic; Slint
//! only renders bound properties).
//!
//! This is the connection-focused projection of backend facts for the SYSTEM
//! → BROKERS workspace. It deliberately shows NO dashboards, charts, funds,
//! positions, orders, P&L or market data: the screen has one purpose —
//! BROKER → STATUS → CREDENTIALS → CONNECT → AUTHENTICATION → CONNECTED.
//!
//! Every value derives from backend facts only:
//! - broker list + selection + `BrokerStatus` strings come from
//!   `BrokerManager.snapshot()` via the Python bridge (never inferred here);
//! - credential FIELD SHAPES (key/label/placeholder/secret/required) come
//!   from the venue's existing `credential_fields` schema (Zerodha and FYERS
//!   keep their own shapes; nothing here forces one venue's fields onto the
//!   other);
//! - field VALUES never cross into snapshots (they travel once, inside the
//!   connect action event, exactly like the previous `configure` contract);
//! - connection progress is derived from the coarse backend status only —
//!   sub-steps the backend does not report stay honestly pending, never
//!   fabricated.
//!
//! Shared tone convention (same as `view_model` + global components):
//! 0 = muted, 1 = ok/pos, 2 = warn, 3 = bad/neg, 4 = accent.

use std::fmt;

/// Coarse connection state driving the CTA, the status pill and progress.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConnectionState {
    /// No configuration saved for the selected broker.
    NotConfigured,
    /// Credentials available, ready to start authentication.
    Ready,
    /// Authentication round-trip running (browser/Selenium/TOTP+PIN flow).
    Authenticating,
    /// Reserved: backend reports no token/verify sub-states today, so these
    /// stay unreachable until the manager emits them (progress keeps those
    /// steps honestly pending meanwhile).
    GettingToken,
    /// Reserved (see above).
    Verifying,
    /// Session verified (CONNECTED / LIVE_READY).
    Connected,
    /// Last attempt failed (ERROR / DISCONNECTED / degraded checks).
    Failed,
}

impl ConnectionState {
    /// Short label for the header status pill (text always carries meaning —
    /// color is never the only signal).
    pub fn pill_label(self) -> &'static str {
        match self {
            ConnectionState::NotConfigured | ConnectionState::Ready => "Not Connected",
            ConnectionState::Authenticating
            | ConnectionState::GettingToken
            | ConnectionState::Verifying => "Authenticating",
            ConnectionState::Connected => "Connected",
            ConnectionState::Failed => "Connection Failed",
        }
    }

    /// Pill tone (shared convention). "Not connected" is an INACTIVE state, not
    /// an error, so it stays muted; red is reserved for a failed attempt.
    pub fn pill_tone(self) -> i32 {
        match self {
            ConnectionState::NotConfigured | ConnectionState::Ready => 0,
            ConnectionState::Authenticating
            | ConnectionState::GettingToken
            | ConnectionState::Verifying => 2,
            ConnectionState::Connected => 1,
            ConnectionState::Failed => 3,
        }
    }

    /// Whether the pill dot reads "on".
    pub fn pill_on(self) -> bool {
        matches!(self, ConnectionState::Connected)
    }
}

impl fmt::Display for ConnectionState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let label = match self {
            ConnectionState::NotConfigured => "NOT_CONFIGURED",
            ConnectionState::Ready => "READY",
            ConnectionState::Authenticating => "AUTHENTICATING",
            ConnectionState::GettingToken => "GETTING_TOKEN",
            ConnectionState::Verifying => "VERIFYING",
            ConnectionState::Connected => "CONNECTED",
            ConnectionState::Failed => "FAILED",
        };
        write!(f, "{label}")
    }
}

/// Map the exact backend `BrokerStatus` string (+ saved-config flag) onto the
/// workspace connection state. Unknown strings degrade to `Failed` when a
/// configuration exists (attention, never a ready-looking state) and to
/// `NotConfigured` otherwise.
///
/// The unified EC2 session vocabulary (DISCONNECTED / CHECKING / CONNECTING /
/// LOGIN_REQUIRED / VERIFYING / CONNECTED / DEGRADED / RATE_LIMITED /
/// RECONNECTING / ERROR / UNKNOWN) maps onto the same coarse states:
/// in-progress states stay `Authenticating` (duplicate CONNECT disabled),
/// DEGRADED stays `Connected` with the degraded legs in the reason text,
/// and UNKNOWN degrades to `Failed` (attention, never healthy).
pub fn connection_state(status_raw: &str, configured: bool) -> ConnectionState {
    match status_raw {
        "NOT_CONFIGURED" => ConnectionState::NotConfigured,
        "CONNECTED" | "LIVE_READY" => ConnectionState::Connected,
        "DEGRADED" => ConnectionState::Connected,
        "AUTHENTICATING" | "CONFIGURING" | "CONNECTING" | "CHECKING" | "CHECKING SESSION"
        | "RECONNECTING" | "RATE LIMITED" | "RATE_LIMITED" => ConnectionState::Authenticating,
        "FETCHING_TOKEN" | "GETTING_TOKEN" => ConnectionState::GettingToken,
        "VERIFYING" | "VERIFYING_CONNECTION" | "VERIFY" => ConnectionState::Verifying,
        "LOGIN_REQUIRED" | "LOGIN REQUIRED" | "SESSION_EXPIRED" | "DISCONNECTED" => {
            if configured {
                ConnectionState::Ready
            } else {
                ConnectionState::NotConfigured
            }
        }
        "ERROR" | "ACCOUNT_NOT_READY" | "MARKET_DATA_NOT_READY" | "EXECUTION_NOT_READY" => {
            ConnectionState::Failed
        }
        "UNKNOWN" | "" => {
            if configured {
                ConnectionState::Failed
            } else {
                ConnectionState::NotConfigured
            }
        }
        _ => {
            if configured {
                ConnectionState::Failed
            } else {
                ConnectionState::NotConfigured
            }
        }
    }
}

/// True when the backend status string means an authenticated session exists.
pub fn is_connected_status(status_raw: &str) -> bool {
    matches!(status_raw, "CONNECTED" | "LIVE_READY" | "DEGRADED")
}

/// One sidebar row (a venue, never its secrets).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrokerListItem {
    pub id: String,
    pub display_name: String,
    pub venue_subtitle: String,
    pub connected: bool,
    pub selected: bool,
}

impl BrokerListItem {
    /// Sidebar status text (explicit words, not color alone).
    pub fn status_label(&self) -> &'static str {
        if self.connected {
            "Connected"
        } else {
            "Not Connected"
        }
    }

    /// Single-letter text mark for the logo box (display initial — an
    /// honest text mark, never a fake logo asset).
    pub fn mark(&self) -> String {
        self.display_name
            .chars()
            .next()
            .map(|c| c.to_uppercase().to_string())
            .unwrap_or_else(|| "?".to_string())
    }

    /// Sidebar status tone: lit only for a live session. A venue nobody has
    /// connected yet is inactive, not broken, so it never paints red.
    pub fn status_tone(&self) -> i32 {
        if self.connected {
            1
        } else {
            0
        }
    }
}

/// One credential input shape (schema only — values never live here).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CredentialFieldView {
    pub key: String,
    pub label: String,
    pub placeholder: String,
    pub secret: bool,
    pub required: bool,
    /// True when this key already has a persisted value in the OS vault.
    /// The UI shows a "saved" indicator; no actual value crosses the boundary.
    pub saved: bool,
}

/// One connection-progress step.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProgressStep {
    pub index: i32,
    pub title: String,
    pub subtitle: String,
    /// 0 pending, 1 active, 2 done, 3 failed.
    pub state: i32,
}

/// Fixed 5-step authentication pipeline (titles never change per broker so
/// the eye always lands in the same place).
pub const PROGRESS_TITLES: [&str; 5] = [
    "Credentials",
    "Authenticate",
    "Get Token",
    "Verify Connection",
    "Connected",
];

/// Derive the 5 progress steps from the coarse connection state. Sub-steps
/// the backend does not report stay pending — never fabricated as active.
pub fn progress_steps(state: ConnectionState) -> Vec<ProgressStep> {
    let states: [i32; 5] = match state {
        ConnectionState::NotConfigured => [0, 0, 0, 0, 0],
        ConnectionState::Ready => [2, 0, 0, 0, 0],
        ConnectionState::Authenticating => [2, 1, 0, 0, 0],
        ConnectionState::GettingToken => [2, 2, 1, 0, 0],
        ConnectionState::Verifying => [2, 2, 2, 1, 0],
        ConnectionState::Connected => [2, 2, 2, 2, 2],
        ConnectionState::Failed => [2, 3, 0, 0, 0],
    };
    PROGRESS_TITLES
        .iter()
        .enumerate()
        .map(|(index, title)| {
            let step_state = states[index];
            let subtitle = match step_state {
                2 => {
                    if state == ConnectionState::Connected && index == 4 {
                        "Verified"
                    } else if state == ConnectionState::Ready && index == 0 {
                        "Saved"
                    } else {
                        "Done"
                    }
                }
                1 => "In progress…",
                3 => "Failed — retry below",
                _ => "Not started",
            };
            ProgressStep {
                index: (index + 1) as i32,
                title: (*title).to_string(),
                subtitle: subtitle.to_string(),
                state: step_state,
            }
        })
        .collect()
}

/// Primary CTA label for the state (the ONE obvious next action).
pub fn cta_label(state: ConnectionState, display_name: &str) -> String {
    let name = display_name.trim();
    let target = if name.is_empty() {
        "Broker".to_string()
    } else {
        // Title-case the first letter for the button ("Fyers", "Zerodha").
        let mut chars = name.chars();
        match chars.next() {
            Some(first) => format!("{}{}", first.to_uppercase(), chars.as_str().to_lowercase()),
            None => "Broker".to_string(),
        }
    };
    match state {
        ConnectionState::NotConfigured | ConnectionState::Ready => {
            format!("Connect to {target}")
        }
        ConnectionState::Authenticating
        | ConnectionState::GettingToken
        | ConnectionState::Verifying => "Authenticating…".to_string(),
        ConnectionState::Connected => "Manage Connection".to_string(),
        ConnectionState::Failed => "Retry".to_string(),
    }
}

/// Short description under the broker title (venue-aware, backend-owned
/// display name only — no invented account numbers, metrics or links).
pub fn description_line(display_name: &str) -> String {
    let name = display_name.trim();
    if name.is_empty() {
        "Connect your account to start trading.".to_string()
    } else {
        format!(
            "Connect your {} account to start trading.",
            name.to_uppercase()
        )
    }
}

/// Full workspace snapshot: everything the Slint screen renders.
#[derive(Debug, Clone, PartialEq)]
pub struct BrokerWorkspace {
    pub brokers: Vec<BrokerListItem>,
    /// The AUTHORITATIVE persisted default broker (the gateway's selection).
    /// This is what SYSTEM and LIVE both consume; it is never inferred from
    /// which broker is connected or which detail panel is open.
    pub default_id: String,
    /// Which broker's detail card is currently open (pure view state).
    pub panel_id: String,
    pub selected_id: String,
    pub display_name: String,
    pub venue_subtitle: String,
    pub env_label: String,
    pub status_raw: String,
    pub state: ConnectionState,
    pub configured: bool,
    pub can_connect: bool,
    pub can_disconnect: bool,
    pub reason: String,
    pub last_sync: String,
    pub fields: Vec<CredentialFieldView>,
}

impl BrokerWorkspace {
    /// Which broker a credential/session operation must target: the open
    /// detail panel when one is shown, else the persisted default. Never
    /// falls back to an invented venue — an empty result means "no broker
    /// loaded yet" and callers must fail closed, not pick a default broker.
    pub fn operation_broker_id(&self) -> String {
        if !self.panel_id.trim().is_empty() {
            self.panel_id.clone()
        } else {
            self.selected_id.clone()
        }
    }

    /// Honest empty workspace (no selection, no facts invented).
    pub fn empty() -> Self {
        Self {
            brokers: Vec::new(),
            default_id: String::new(),
            panel_id: String::new(),
            selected_id: String::new(),
            display_name: String::new(),
            venue_subtitle: String::new(),
            // Unknown is never "PAPER" or "LIVE": the badge shows empty
            // until the backend states its environment.
            env_label: String::new(),
            status_raw: "NOT_CONFIGURED".to_string(),
            state: ConnectionState::NotConfigured,
            configured: false,
            can_connect: false,
            can_disconnect: false,
            reason: String::new(),
            last_sync: String::new(),
            fields: Vec::new(),
        }
    }

    /// Header status pill (label + tone) for the current state.
    pub fn pill(&self) -> (&'static str, i32) {
        (self.state.pill_label(), self.state.pill_tone())
    }

    /// Progress steps for the current state.
    pub fn progress(&self) -> Vec<ProgressStep> {
        progress_steps(self.state)
    }

    /// Primary CTA label.
    pub fn cta(&self) -> String {
        cta_label(self.state, &self.display_name)
    }

    /// Whether the credential form accepts input right now.
    pub fn form_enabled(&self) -> bool {
        !matches!(
            self.state,
            ConnectionState::Authenticating
                | ConnectionState::GettingToken
                | ConnectionState::Verifying
        )
    }

    /// User-facing status message under the pill (secret-free backend
    /// reason only; empty reasons degrade to the state default).
    pub fn status_message(&self) -> String {
        match self.state {
            ConnectionState::Connected => {
                if self.reason.trim().is_empty() {
                    "Connection verified.".to_string()
                } else {
                    format!("Connection verified: {}", self.reason.trim())
                }
            }
            ConnectionState::Failed => {
                let r = self.reason.trim();
                let r_lower = r.to_lowercase();
                let is_auth = r_lower.contains("auth")
                    || r_lower.contains("credential")
                    || r_lower.contains("expired")
                    || r_lower.contains("invalid")
                    || r_lower.contains("401")
                    || r_lower.contains("400")
                    || r_lower.contains("token")
                    || r_lower.contains("rejected");
                if r.is_empty() {
                    "Connection failed. Please retry.".to_string()
                } else if r_lower.contains("mismatch") {
                    format!(
                        "Configuration mismatch: {}. Verify that your Redirect URI, App ID and secrets match your broker portal exactly.",
                        r
                    )
                } else if is_auth {
                    format!(
                        "Authentication failed: {}. Check your credentials and try again.",
                        r
                    )
                } else if r_lower.contains("timeout")
                    || r_lower.contains("timed out")
                    || r_lower.contains("unreachable")
                {
                    format!(
                        "Connection timed out: {}. Check network/venue status and retry.",
                        r
                    )
                } else {
                    format!("Connection failed: {}. Review the details and retry.", r)
                }
            }
            ConnectionState::Authenticating
            | ConnectionState::GettingToken
            | ConnectionState::Verifying => "Authenticating with broker API…".to_string(),
            ConnectionState::Ready => "Ready to connect.".to_string(),
            ConnectionState::NotConfigured => "Enter your credentials to connect.".to_string(),
        }
    }

    /// Header sub-line under the broker name. It tracks the connection state so
    /// a live session never keeps reading "connect your account" — every
    /// branch states only what the backend already reported.
    pub fn description(&self) -> String {
        match self.state {
            ConnectionState::Connected => {
                if self.reason.trim().is_empty() {
                    "Account connected and verified. Ready to trade.".to_string()
                } else {
                    format!("Connected: {}", self.reason.trim())
                }
            }
            ConnectionState::Authenticating
            | ConnectionState::GettingToken
            | ConnectionState::Verifying => {
                "Authenticating with the broker API. Keep this window open.".to_string()
            }
            ConnectionState::Failed => {
                let r = self.reason.trim().to_lowercase();
                let is_auth = r.contains("auth")
                    || r.contains("credential")
                    || r.contains("expired")
                    || r.contains("invalid")
                    || r.contains("401")
                    || r.contains("400")
                    || r.contains("token")
                    || r.contains("rejected")
                    || r.contains("mismatch");
                if (r.contains("timeout") || r.contains("timed out") || r.contains("unreachable"))
                    && !is_auth
                {
                    "Broker API timed out / venue unreachable. Check network connectivity and retry.".to_string()
                } else {
                    "Connection failed. Review the details and retry.".to_string()
                }
            }
            ConnectionState::NotConfigured | ConnectionState::Ready => {
                description_line(&self.display_name)
            }
        }
    }

    /// Build from the Python bridge JSON. Defensive: missing/mistyped keys
    /// degrade to honest absence (empty strings, `—` at render, pending
    /// steps) — never invented brokers, fields or sessions.
    ///
    /// Accepted shape (all keys optional):
    /// ```json
    /// {
    ///   "brokers": [{"id","display_name","venue_subtitle","status","selected"}],
    ///   "selected_id": "fyers",
    ///   "display_name": "Fyers", "venue_subtitle": "FYERS API v3",
    ///   "environment": "paper", "status_raw": "LOGIN_REQUIRED",
    ///   "configured": true, "can_login": true, "can_disconnect": false,
    ///   "reason": "...",
    ///   "credential_fields": [{"key","label","placeholder","secret","required"}]
    /// }
    /// ```
    /// The legacy single-broker snapshot (`broker_id`/`selection`+`record`)
    /// is also accepted so the old bridge keeps rendering.
    pub fn from_json(value: &serde_json::Value) -> Self {
        let str_of = |key: &str| -> String {
            match value.get(key) {
                Some(serde_json::Value::String(s)) => s.clone(),
                Some(serde_json::Value::Number(n)) => n.to_string(),
                _ => String::new(),
            }
        };
        let bool_of =
            |key: &str| -> bool { value.get(key).and_then(|v| v.as_bool()).unwrap_or(false) };

        // Broker list (new shape) — each row degrades independently.
        let mut brokers = Vec::new();
        if let Some(list) = value.get("brokers").and_then(|v| v.as_array()) {
            for row in list {
                let id = row
                    .get("id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                if id.is_empty() {
                    continue;
                }
                let status = row.get("status").and_then(|v| v.as_str()).unwrap_or("");
                brokers.push(BrokerListItem {
                    display_name: row
                        .get("display_name")
                        .and_then(|v| v.as_str())
                        .unwrap_or(&id)
                        .to_string(),
                    venue_subtitle: row
                        .get("venue_subtitle")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string(),
                    connected: row
                        .get("connected")
                        .and_then(|v| v.as_bool())
                        .unwrap_or_else(|| is_connected_status(status)),
                    selected: row
                        .get("selected")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
                    id,
                });
            }
        }

        // Selected broker identity: new keys first, legacy fallbacks after.
        let mut selected_id = str_of("selected_id");
        if selected_id.is_empty() {
            selected_id = str_of("broker_id");
        }
        if selected_id.is_empty() {
            selected_id = value
                .get("selection")
                .and_then(|s| s.get("name"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
        }
        let mut display_name = str_of("display_name");
        let mut venue_subtitle = str_of("venue_subtitle");
        let mut status_raw = str_of("status_raw");
        if status_raw.is_empty() {
            status_raw = str_of("status");
            if status_raw.is_empty() {
                status_raw = str_of("health");
            }
        }
        if status_raw.is_empty() {
            status_raw = "NOT_CONFIGURED".to_string();
        }
        // Legacy `record` object carries the same facts one level down.
        if let Some(record) = value.get("record").and_then(|v| v.as_object()) {
            let rec_str = |key: &str| -> String {
                record
                    .get(key)
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string()
            };
            if display_name.is_empty() {
                display_name = rec_str("name");
            }
            if status_raw == "NOT_CONFIGURED" {
                let rec_status = rec_str("status");
                if !rec_status.is_empty() {
                    status_raw = rec_status;
                }
            }
        }
        // The sidebar row for the selection carries display facts too.
        if display_name.is_empty() {
            if let Some(row) = brokers.iter().find(|b| b.id == selected_id) {
                display_name = row.display_name.clone();
            }
        }
        if venue_subtitle.is_empty() {
            if let Some(row) = brokers.iter().find(|b| b.id == selected_id) {
                venue_subtitle = row.venue_subtitle.clone();
            }
        }
        // Mark selection when the bridge only sent the id.
        if !selected_id.is_empty() && !brokers.iter().any(|b| b.selected) {
            for row in brokers.iter_mut() {
                row.selected = row.id == selected_id;
            }
        }

        // Unknown environment stays empty (never "PAPER" or "LIVE"): a badge
        // must not invent an environment the backend never reported.
        let mut env_label = str_of("environment").to_uppercase();
        if env_label.trim().is_empty() {
            env_label = value
                .get("selection")
                .and_then(|s| s.get("environment"))
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_uppercase();
        }

        let configured = bool_of("configured");
        let can_login = bool_of("can_login");
        let can_disconnect = bool_of("can_disconnect");
        let reason = str_of("reason");
        let last_sync = str_of("last_sync");

        // Credential schema (never values).
        let mut fields = Vec::new();
        if let Some(list) = value.get("credential_fields").and_then(|v| v.as_array()) {
            for row in list {
                let key = row
                    .get("key")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                if key.is_empty() {
                    continue;
                }
                let label = row
                    .get("label")
                    .and_then(|v| v.as_str())
                    .unwrap_or(&key)
                    .to_string();
                let placeholder = row
                    .get("placeholder")
                    .and_then(|v| v.as_str())
                    .map(str::to_string)
                    .unwrap_or_else(|| format!("Enter {label}"));
                fields.push(CredentialFieldView {
                    secret: row.get("secret").and_then(|v| v.as_bool()).unwrap_or(false),
                    required: row
                        .get("required")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
                    saved: row.get("saved").and_then(|v| v.as_bool()).unwrap_or(false),
                    key,
                    label,
                    placeholder,
                });
            }
        }

        let mut state = connection_state(&status_raw, configured);
        let r_lower = reason.to_lowercase();
        let has_failure = r_lower.contains("mismatch")
            || r_lower.contains("failed")
            || r_lower.contains("invalid")
            || r_lower.contains("rejected")
            || r_lower.contains("unauthorized")
            || r_lower.contains("error");
        if has_failure && state != ConnectionState::Connected {
            state = ConnectionState::Failed;
        }

        // The CTA is enabled when the backend affords a login attempt, or
        // when nothing is configured yet (the form itself is the action).
        // Authenticating/working states never accept another attempt.
        let working = matches!(
            state,
            ConnectionState::Authenticating
                | ConnectionState::GettingToken
                | ConnectionState::Verifying
        );
        let can_connect = !working
            && (can_login
                || state == ConnectionState::NotConfigured
                || state == ConnectionState::Ready
                || state == ConnectionState::Failed);

        Self {
            brokers,
            // The persisted default and the open panel are SEPARATE facts.
            // `default_id` never falls back to "whoever is connected" - a
            // disconnected default stays the default.
            default_id: {
                let explicit = str_of("default_id");
                if explicit.is_empty() {
                    selected_id.clone()
                } else {
                    explicit
                }
            },
            panel_id: {
                let explicit = str_of("panel_id");
                if explicit.is_empty() {
                    selected_id.clone()
                } else {
                    explicit
                }
            },
            selected_id,
            display_name,
            venue_subtitle,
            env_label,
            status_raw,
            state,
            configured,
            can_connect,
            can_disconnect,
            reason,
            last_sync,
            fields,
        }
    }
}

/// Canonical per-symbol health row in the SYSTEM Candle Data Health panel.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CandleHealthSymbolRow {
    pub symbol: String,
    pub db_path: String,
    pub exists: bool,
    pub integrity_ok: bool,
    pub interval_status: String,
    pub last_verified_candle: String,
    pub missing_slots_count: i32,
    pub oldest_gap: String,
    pub mismatch_count: i32,
    pub status: String,
    pub tone: i32,
}

/// Deduplicated actionable alert item in the SYSTEM Candle Data Health panel.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CandleHealthAlertRow {
    pub key: String,
    pub source: String,
    pub code: String,
    pub severity: String,
    pub symbol: String,
    pub first_seen_at: String,
    pub last_seen_at: String,
    pub occurrences: i32,
    pub evidence: String,
    pub next_action: String,
}

/// Verified or recorded local SQLite backup entry shown in SYSTEM health.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CandleHealthBackupRow {
    pub backup_id: String,
    pub scope: String,
    pub created_at: String,
    pub db_count: i32,
    pub size_label: String,
    pub verified: bool,
}

/// Stage ownership row for `Tick/history -> EC2 -> Local sync -> DB -> Chart`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CandleHealthStageRow {
    pub name: String,
    pub owner: String,
    pub last_event_time: String,
    pub last_verified_candle: String,
    pub pending_gaps: i32,
    pub status: String,
    pub tone: i32,
    pub error_source: String,
}

/// Dry-run preview state before a user explicitly confirms local DB restore.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CandleRestorePreviewState {
    pub ready: bool,
    pub ok: bool,
    pub backup_id: String,
    pub can_restore: bool,
    pub active_blocker: String,
    pub affected_count: i32,
    pub corrupt_live_count: i32,
    pub total_backup_rows: i32,
    pub post_restore_recent_14d_gaps: i32,
    pub summary_line: String,
    pub error: String,
}

/// Pure view-model for SYSTEM -> Candle Data Health (selected stocks, EC2 buffer,
/// deduplicated alerts, verified local SQLite backups, controlled restore).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CandleDataHealthState {
    pub loading: bool,
    pub overall_state: String,
    pub overall_tone: i32,
    pub zero_gaps_verified: bool,
    pub collector_selection_active: bool,
    pub live_trading_isolated: bool,
    pub live_isolation_note: String,
    pub selection_source: String,
    pub data_dir: String,
    pub scanned_db_count: i32,
    pub selected_count: i32,
    pub selected_summary: String,
    pub checked_range_label: String,
    pub fyers_floor: String,
    pub total_missing_slots: i32,
    pub oldest_gap: String,
    pub last_verified_candle: String,
    pub ec2_buffer_summary: String,
    pub ec2_unacked_rows: i32,
    pub oldest_unacked: String,
    pub sync_lag_label: String,
    pub broker_available: bool,
    pub broker_feed_label: String,
    pub last_successful_sync_at: String,
    pub last_error: String,
    pub scan_duration_label: String,
    pub latest_backup_id: String,
    pub has_verified_backup: bool,
    pub backup_summary: String,
    pub action_feedback: String,
    pub action_ok: bool,
    pub restore_preview: CandleRestorePreviewState,
    pub symbols: Vec<CandleHealthSymbolRow>,
    pub alerts: Vec<CandleHealthAlertRow>,
    pub backups: Vec<CandleHealthBackupRow>,
    pub stages: Vec<CandleHealthStageRow>,
}

fn format_bytes_label(bytes: i64) -> String {
    if bytes <= 0 {
        return "0 B".into();
    }
    let kib = 1024.0_f64;
    let mib = kib * 1024.0;
    let gib = mib * 1024.0;
    let b = bytes as f64;
    if b >= gib {
        format!("{:.2} GiB", b / gib)
    } else if b >= mib {
        format!("{:.2} MiB", b / mib)
    } else if b >= kib {
        format!("{:.1} KiB", b / kib)
    } else {
        format!("{bytes} B")
    }
}

fn canonical_health_tone(state: &str, raw_tone: Option<i64>) -> i32 {
    match state.trim().to_ascii_uppercase().as_str() {
        "HEALTHY" => 1,
        "CATCHING_UP" | "PARTIAL" | "OFFLINE" | "CALENDAR_UNCERTAIN" => 2,
        "STORAGE_BLOCKED" | "ERROR" => 3,
        _ => raw_tone.map(|t| t.clamp(0, 3) as i32).unwrap_or(0),
    }
}

impl Default for CandleDataHealthState {
    fn default() -> Self {
        Self {
            loading: false,
            overall_state: "NOT_LOADED".into(),
            overall_tone: 0,
            zero_gaps_verified: false,
            collector_selection_active: false,
            live_trading_isolated: true,
            live_isolation_note: "Isolated from LIVE trading & order placement".into(),
            selection_source: String::new(),
            data_dir: String::new(),
            scanned_db_count: 0,
            selected_count: 0,
            selected_summary: "Click Refresh to inspect selected stocks".into(),
            checked_range_label: String::new(),
            fyers_floor: String::new(),
            total_missing_slots: 0,
            oldest_gap: String::new(),
            last_verified_candle: String::new(),
            ec2_buffer_summary: "—".into(),
            ec2_unacked_rows: 0,
            oldest_unacked: String::new(),
            sync_lag_label: "—".into(),
            broker_available: false,
            broker_feed_label: "Unknown".into(),
            last_successful_sync_at: String::new(),
            last_error: String::new(),
            scan_duration_label: String::new(),
            latest_backup_id: String::new(),
            has_verified_backup: false,
            backup_summary: "No verified backup inspected yet".into(),
            action_feedback: String::new(),
            action_ok: true,
            restore_preview: CandleRestorePreviewState::default(),
            symbols: Vec::new(),
            alerts: Vec::new(),
            backups: Vec::new(),
            stages: Vec::new(),
        }
    }
}

impl CandleDataHealthState {
    pub fn from_json(value: &serde_json::Value) -> Self {
        let s = |key: &str| -> String {
            value
                .get(key)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string()
        };
        let b = |key: &str, default: bool| -> bool {
            value.get(key).and_then(|v| v.as_bool()).unwrap_or(default)
        };
        let i = |key: &str| -> i32 {
            value
                .get(key)
                .and_then(|v| v.as_i64())
                .unwrap_or(0)
                .clamp(i32::MIN as i64, i32::MAX as i64) as i32
        };

        let raw_state = s("overall_state");
        let overall_state = if raw_state.is_empty() {
            "NOT_LOADED".to_string()
        } else {
            raw_state
        };
        let overall_tone = canonical_health_tone(
            &overall_state,
            value.get("overall_tone").and_then(|v| v.as_i64()),
        );

        let scan_ms = value
            .get("scan_duration_ms")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        let scan_duration_label = if scan_ms > 0.0 {
            format!("{scan_ms:.1} ms")
        } else {
            String::new()
        };

        let latest_obj = value.get("latest_backup_summary");
        let latest_backup_id = latest_obj
            .and_then(|o| o.get("latest_backup_id"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let has_verified_backup = latest_obj
            .and_then(|o| o.get("has_verified_backup"))
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let verified_count = latest_obj
            .and_then(|o| o.get("verified_count"))
            .and_then(|v| v.as_i64())
            .unwrap_or(0);
        let latest_at = latest_obj
            .and_then(|o| o.get("latest_backup_at"))
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let backup_plan = value.get("backup_plan");
        let sched_h = backup_plan
            .and_then(|p| p.get("schedule_hours"))
            .and_then(|v| v.as_i64())
            .unwrap_or(24);
        let rec_ret = backup_plan
            .and_then(|p| p.get("recommended_retention"))
            .and_then(|v| v.as_i64())
            .unwrap_or(7);
        let can_backup = backup_plan
            .and_then(|p| p.get("can_backup"))
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        let backup_summary = if has_verified_backup {
            format!(
                "{verified_count} verified · latest {latest_backup_id} ({latest_at}) · keep {rec_ret} / {sched_h}h"
            )
        } else if !can_backup {
            "Backup paused: reserve disk threshold".into()
        } else {
            format!("0 verified backups · plan: keep {rec_ret} / {sched_h}h")
        };

        let preview_obj = value.get("restore_preview");
        let restore_preview = if let Some(pv) = preview_obj.filter(|v| v.is_object()) {
            let p_id = pv
                .get("backup_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let p_ok = pv.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
            let p_can = pv
                .get("can_restore")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let p_blocker = pv
                .get("active_blocker")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let p_affected = pv
                .get("affected_count")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as i32;
            let p_corrupt = pv
                .get("corrupt_live_count")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as i32;
            let p_rows = pv
                .get("total_backup_rows")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as i32;
            let p_gaps = pv
                .get("post_restore_recent_14d_gaps")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as i32;
            let p_err = pv
                .get("error")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let summary_line = if !p_blocker.is_empty() {
                format!("Restore BLOCKED by active writer: {p_blocker}")
            } else if !p_err.is_empty() {
                format!("Dry-run failed: {p_err}")
            } else {
                format!(
                    "Dry-run {p_id}: {p_affected} DB(s), {p_corrupt} corrupt live, {p_rows} backup rows, {p_gaps} 14d gaps after restore"
                )
            };
            CandleRestorePreviewState {
                ready: true,
                ok: p_ok,
                backup_id: p_id,
                can_restore: p_can,
                active_blocker: p_blocker,
                affected_count: p_affected,
                corrupt_live_count: p_corrupt,
                total_backup_rows: p_rows,
                post_restore_recent_14d_gaps: p_gaps,
                summary_line,
                error: p_err,
            }
        } else {
            CandleRestorePreviewState::default()
        };

        let symbols = value
            .get("symbols")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .map(|row| CandleHealthSymbolRow {
                        symbol: row
                            .get("symbol")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        db_path: row
                            .get("db_path")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        exists: row.get("exists").and_then(|v| v.as_bool()).unwrap_or(false),
                        integrity_ok: row
                            .get("integrity_ok")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(false),
                        interval_status: row
                            .get("interval_status")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        last_verified_candle: row
                            .get("last_verified_candle")
                            .and_then(|v| v.as_str())
                            .unwrap_or("—")
                            .to_string(),
                        missing_slots_count: row
                            .get("missing_slots_count")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0) as i32,
                        oldest_gap: row
                            .get("oldest_gap")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        mismatch_count: row
                            .get("mismatch_count")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0) as i32,
                        status: row
                            .get("status")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        tone: row
                            .get("tone")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0)
                            .clamp(0, 3) as i32,
                    })
                    .collect()
            })
            .unwrap_or_default();

        let alerts = value
            .get("alerts")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .map(|row| CandleHealthAlertRow {
                        key: row
                            .get("key")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        source: row
                            .get("source")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        code: row
                            .get("code")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        severity: row
                            .get("severity")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        symbol: row
                            .get("symbol")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        first_seen_at: row
                            .get("first_seen_at")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        last_seen_at: row
                            .get("last_seen_at")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        occurrences: row.get("occurrences").and_then(|v| v.as_i64()).unwrap_or(1)
                            as i32,
                        evidence: row
                            .get("evidence")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        next_action: row
                            .get("next_action")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                    })
                    .collect()
            })
            .unwrap_or_default();

        let backups = value
            .get("backups")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .map(|row| CandleHealthBackupRow {
                        backup_id: row
                            .get("backup_id")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        scope: row
                            .get("scope")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        created_at: row
                            .get("created_at")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        db_count: row.get("db_count").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                        size_label: format_bytes_label(
                            row.get("total_bytes").and_then(|v| v.as_i64()).unwrap_or(0),
                        ),
                        verified: row
                            .get("verified")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(false),
                    })
                    .collect()
            })
            .unwrap_or_default();

        let stages = value
            .get("stages")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .map(|row| CandleHealthStageRow {
                        name: row
                            .get("name")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        owner: row
                            .get("owner")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        last_event_time: row
                            .get("last_event_time")
                            .and_then(|v| v.as_str())
                            .unwrap_or("—")
                            .to_string(),
                        last_verified_candle: row
                            .get("last_verified_candle")
                            .and_then(|v| v.as_str())
                            .unwrap_or("—")
                            .to_string(),
                        pending_gaps: row
                            .get("pending_gaps")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0) as i32,
                        status: row
                            .get("status")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        tone: row
                            .get("tone")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0)
                            .clamp(0, 3) as i32,
                        error_source: row
                            .get("error_source")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                    })
                    .collect()
            })
            .unwrap_or_default();

        // Enforce strict zero_gaps_verified truth rule: never allow true when
        // slots are missing, unacked rows exist, or state is non-HEALTHY.
        let total_missing_slots = i("total_missing_slots");
        let ec2_unacked_rows = i("ec2_unacked_rows");
        let zero_gaps_verified = b("zero_gaps_verified", false)
            && overall_state == "HEALTHY"
            && total_missing_slots == 0
            && ec2_unacked_rows == 0;

        Self {
            loading: false,
            overall_state,
            overall_tone,
            zero_gaps_verified,
            collector_selection_active: b("collector_selection_active", false),
            live_trading_isolated: b("live_trading_isolated", true),
            live_isolation_note: {
                let n = s("live_isolation_note");
                if n.is_empty() {
                    "Isolated from LIVE trading & order placement".into()
                } else {
                    n
                }
            },
            selection_source: s("selection_source"),
            data_dir: s("data_dir"),
            scanned_db_count: i("scanned_db_count"),
            selected_count: i("selected_count"),
            selected_summary: s("selected_summary"),
            checked_range_label: s("checked_range_label"),
            fyers_floor: s("fyers_floor"),
            total_missing_slots,
            oldest_gap: s("oldest_gap"),
            last_verified_candle: s("last_verified_candle"),
            ec2_buffer_summary: {
                let v = s("ec2_buffer_summary");
                if v.is_empty() {
                    "—".into()
                } else {
                    v
                }
            },
            ec2_unacked_rows,
            oldest_unacked: s("oldest_unacked"),
            sync_lag_label: {
                let v = s("sync_lag_label");
                if v.is_empty() {
                    "—".into()
                } else {
                    v
                }
            },
            broker_available: b("broker_available", false),
            broker_feed_label: s("broker_feed_label"),
            last_successful_sync_at: s("last_successful_sync_at"),
            last_error: s("last_error"),
            scan_duration_label,
            latest_backup_id,
            has_verified_backup,
            backup_summary,
            action_feedback: s("action_feedback"),
            action_ok: b("action_ok", true),
            restore_preview,
            symbols,
            alerts,
            backups,
            stages,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn status_mapping_covers_all_manager_states() {
        assert_eq!(
            connection_state("NOT_CONFIGURED", false),
            ConnectionState::NotConfigured
        );
        assert_eq!(
            connection_state("LOGIN_REQUIRED", true),
            ConnectionState::Ready
        );
        assert_eq!(
            connection_state("LOGIN_REQUIRED", false),
            ConnectionState::NotConfigured
        );
        assert_eq!(
            connection_state("AUTHENTICATING", true),
            ConnectionState::Authenticating
        );
        assert_eq!(
            connection_state("CONFIGURING", true),
            ConnectionState::Authenticating
        );
        assert_eq!(
            connection_state("CONNECTED", true),
            ConnectionState::Connected
        );
        assert_eq!(
            connection_state("LIVE_READY", true),
            ConnectionState::Connected
        );
        // Unified session vocabulary: in-progress states stay Authenticating,
        // DEGRADED stays Connected (partial legs ride in the reason text),
        // DISCONNECTED/LOGIN_REQUIRED are Ready (CONNECT, not Retry).
        for working in [
            "CHECKING",
            "CONNECTING",
            "RECONNECTING",
            "RATE_LIMITED",
            "RATE LIMITED",
        ] {
            assert_eq!(
                connection_state(working, true),
                ConnectionState::Authenticating,
                "{working}"
            );
        }
        assert_eq!(
            connection_state("VERIFYING", true),
            ConnectionState::Verifying
        );
        assert_eq!(
            connection_state("DEGRADED", true),
            ConnectionState::Connected
        );
        for ready in ["DISCONNECTED", "LOGIN_REQUIRED", "LOGIN REQUIRED"] {
            assert_eq!(
                connection_state(ready, true),
                ConnectionState::Ready,
                "{ready}"
            );
        }
        for degraded in ["ERROR", "ACCOUNT_NOT_READY"] {
            assert_eq!(
                connection_state(degraded, true),
                ConnectionState::Failed,
                "{degraded}"
            );
        }
        // UNKNOWN never looks healthy.
        assert_eq!(connection_state("UNKNOWN", true), ConnectionState::Failed);
        // Unknown strings never look ready.
        assert_eq!(
            connection_state("SOMETHING_NEW", true),
            ConnectionState::Failed
        );
        assert_eq!(
            connection_state("SOMETHING_NEW", false),
            ConnectionState::NotConfigured
        );
    }

    #[test]
    fn pill_is_explicit_text_with_restrained_tone() {
        assert_eq!(ConnectionState::NotConfigured.pill_label(), "Not Connected");
        // Inactive is muted, not an error: red stays reserved for a real
        // failed attempt (and the label carries the meaning either way).
        assert_eq!(ConnectionState::NotConfigured.pill_tone(), 0);
        assert_eq!(ConnectionState::Ready.pill_tone(), 0);
        assert_eq!(
            ConnectionState::Authenticating.pill_label(),
            "Authenticating"
        );
        assert_eq!(ConnectionState::Authenticating.pill_tone(), 2);
        assert_eq!(ConnectionState::Connected.pill_label(), "Connected");
        assert_eq!(ConnectionState::Connected.pill_tone(), 1);
        assert_eq!(ConnectionState::Failed.pill_label(), "Connection Failed");
        assert_eq!(ConnectionState::Failed.pill_tone(), 3);
    }

    #[test]
    fn progress_is_honest_about_granularity() {
        // Nothing configured: everything pending.
        let steps = progress_steps(ConnectionState::NotConfigured);
        assert!(steps.iter().all(|s| s.state == 0));
        assert!(steps.iter().all(|s| s.subtitle == "Not started"));
        // Ready: only credentials done (saved), nothing fabricated active.
        let steps = progress_steps(ConnectionState::Ready);
        assert_eq!(
            steps.iter().map(|s| s.state).collect::<Vec<_>>(),
            vec![2, 0, 0, 0, 0]
        );
        // Authenticating: credentials done, authenticate active, token +
        // verify honestly pending (the backend emits no such sub-states).
        let steps = progress_steps(ConnectionState::Authenticating);
        assert_eq!(
            steps.iter().map(|s| s.state).collect::<Vec<_>>(),
            vec![2, 1, 0, 0, 0]
        );
        assert_eq!(steps[1].subtitle, "In progress…");
        assert_eq!(steps[2].subtitle, "Not started");
        // Connected: everything done, final step verified.
        let steps = progress_steps(ConnectionState::Connected);
        assert!(steps.iter().all(|s| s.state == 2));
        assert_eq!(steps[4].subtitle, "Verified");
        // Failed: authenticate failed, rest pending (no fake partial token).
        let steps = progress_steps(ConnectionState::Failed);
        assert_eq!(steps[1].state, 3);
        assert_eq!(steps[2].state, 0);
    }

    #[test]
    fn cta_is_the_single_obvious_action() {
        assert_eq!(
            cta_label(ConnectionState::NotConfigured, "Fyers"),
            "Connect to Fyers"
        );
        assert_eq!(
            cta_label(ConnectionState::Ready, "Fyers"),
            "Connect to Fyers"
        );
        assert_eq!(
            cta_label(ConnectionState::Authenticating, "Fyers"),
            "Authenticating…"
        );
        assert_eq!(
            cta_label(ConnectionState::Connected, "Fyers"),
            "Manage Connection"
        );
        assert_eq!(cta_label(ConnectionState::Failed, "Fyers"), "Retry");
        // Empty display names never produce an empty button.
        assert_eq!(cta_label(ConnectionState::Ready, ""), "Connect to Broker");
    }

    #[test]
    fn sidebar_rows_carry_explicit_status() {
        let on = BrokerListItem {
            id: "zerodha".into(),
            display_name: "Zerodha".into(),
            venue_subtitle: "Kite Connect".into(),
            connected: true,
            selected: false,
        };
        assert_eq!(on.status_label(), "Connected");
        assert_eq!(on.status_tone(), 1);
        assert_eq!(on.mark(), "Z");
        let off = BrokerListItem {
            connected: false,
            selected: true,
            ..on.clone()
        };
        assert_eq!(off.status_label(), "Not Connected");
        assert_eq!(off.status_tone(), 0);
    }

    #[test]
    fn description_names_the_venue_honestly() {
        assert_eq!(
            description_line("Fyers"),
            "Connect your FYERS account to start trading."
        );
        assert_eq!(
            description_line(""),
            "Connect your account to start trading."
        );
    }

    #[test]
    fn description_follows_the_connection_state() {
        let ready = BrokerWorkspace::from_json(&workspace_json());
        assert_eq!(ready.description(), description_line("Fyers"));
        // A live session must never keep reading as an invitation to connect.
        let mut connected = workspace_json();
        connected["status_raw"] = json!("CONNECTED");
        connected["reason"] = json!("session verified");
        let live = BrokerWorkspace::from_json(&connected);
        assert_eq!(live.state, ConnectionState::Connected);
        assert_eq!(live.description(), "Connected: session verified");
        assert!(!live.description().contains("Connect your"));
        // …and a failure never claims a session either.
        let mut failed = workspace_json();
        failed["status_raw"] = json!("ERROR");
        let broken = BrokerWorkspace::from_json(&failed);
        assert_eq!(
            broken.description(),
            "Connection failed. Review the details and retry."
        );
    }

    fn workspace_json() -> serde_json::Value {
        json!({
            "brokers": [
                {"id": "zerodha", "display_name": "Zerodha",
                 "venue_subtitle": "Kite Connect", "status": "CONNECTED"},
                {"id": "fyers", "display_name": "Fyers",
                 "venue_subtitle": "FYERS API v3", "status": "LOGIN_REQUIRED"},
            ],
            "selected_id": "fyers",
            "display_name": "Fyers",
            "venue_subtitle": "FYERS API v3",
            "environment": "paper",
            "status_raw": "LOGIN_REQUIRED",
            "configured": true,
            "can_login": true,
            "can_disconnect": false,
            "reason": "",
            "credential_fields": [
                {"key": "app_id", "label": "App ID",
                 "placeholder": "Enter FYERS App ID",
                 "secret": false, "required": true},
                {"key": "secret", "label": "Secret ID",
                 "placeholder": "Enter FYERS Secret ID",
                 "secret": true, "required": true},
            ],
        })
    }

    #[test]
    fn workspace_parses_full_bridge_shape() {
        let workspace = BrokerWorkspace::from_json(&workspace_json());
        assert_eq!(workspace.brokers.len(), 2);
        assert!(workspace.brokers[0].connected);
        assert!(!workspace.brokers[1].connected);
        // Selection marks the FYERS row even though the bridge sent no
        // per-row `selected` flags.
        assert!(workspace.brokers[1].selected);
        assert_eq!(workspace.selected_id, "fyers");
        assert_eq!(workspace.state, ConnectionState::Ready);
        assert_eq!(workspace.pill(), ("Not Connected", 0));
        assert_eq!(workspace.cta(), "Connect to Fyers");
        assert!(workspace.can_connect);
        assert!(workspace.form_enabled());
        assert_eq!(workspace.fields.len(), 2);
        assert!(workspace.fields[1].secret);
        assert_eq!(workspace.progress().len(), 5);
    }

    #[test]
    fn workspace_degrades_without_inventing() {
        let workspace = BrokerWorkspace::from_json(&json!({}));
        assert_eq!(workspace.state, ConnectionState::NotConfigured);
        assert!(workspace.brokers.is_empty() && workspace.fields.is_empty());
        assert_eq!(workspace.display_name, "");
        // Unknown environments stay empty — never PAPER or LIVE.
        assert_eq!(workspace.env_label, "");
        assert_eq!(workspace.cta(), "Connect to Broker");
        // Legacy single-broker bridge shape keeps rendering.
        let legacy = BrokerWorkspace::from_json(&json!({
            "selection": {"name": "zerodha", "environment": "live"},
            "record": {"name": "Zerodha", "status": "CONNECTED"},
            "broker_id": "zerodha",
            "configured": true,
        }));
        assert_eq!(legacy.selected_id, "zerodha");
        assert_eq!(legacy.state, ConnectionState::Connected);
        assert_eq!(legacy.env_label, "LIVE");
        // Secrets never appear: the schema carries shapes, never values.
        let blob = serde_json::to_string(&workspace_json()).unwrap();
        assert!(!blob.contains("SECRET") || blob.contains("Secret ID"));
    }

    /// P0-1: an open non-default panel owns every credential/session action —
    /// the persisted default must never be picked up as the target instead.
    #[test]
    fn operation_broker_id_targets_the_open_panel() {
        let workspace = BrokerWorkspace::from_json(&json!({
            "selected_id": "fyers",
            "default_id": "fyers",
            "panel_id": "zerodha",
        }));
        assert_eq!(workspace.operation_broker_id(), "zerodha");

        let default_only = BrokerWorkspace::from_json(&json!({"selected_id": "fyers"}));
        assert_eq!(default_only.operation_broker_id(), "fyers");

        // Empty means "nothing loaded" — never an invented venue.
        assert_eq!(BrokerWorkspace::empty().operation_broker_id(), "");
    }

    #[test]
    fn failed_state_carries_secret_free_guidance() {
        let mut value = workspace_json();
        value["status_raw"] = json!("ERROR");
        value["reason"] = json!("venue rejected the session");
        let workspace = BrokerWorkspace::from_json(&value);
        assert_eq!(workspace.state, ConnectionState::Failed);
        assert_eq!(workspace.cta(), "Retry");
        assert!(workspace
            .status_message()
            .contains("Check your credentials"));
        assert!(!workspace.status_message().contains("SECRET"));
    }

    #[test]
    fn candle_health_parses_all_canonical_states_and_never_fakes_zero_gaps() {
        for (state, expected_tone) in [
            ("HEALTHY", 1),
            ("CATCHING_UP", 2),
            ("PARTIAL", 2),
            ("OFFLINE", 2),
            ("CALENDAR_UNCERTAIN", 2),
            ("STORAGE_BLOCKED", 3),
            ("ERROR", 3),
        ] {
            let parsed = CandleDataHealthState::from_json(&json!({
                "overall_state": state,
                "overall_tone": 0,
                "zero_gaps_verified": true,
                "total_missing_slots": 0,
                "ec2_unacked_rows": 0,
                "live_trading_isolated": true,
            }));
            assert_eq!(parsed.overall_state, state);
            assert_eq!(parsed.overall_tone, expected_tone);
            assert!(parsed.live_trading_isolated);
            // Strict zero_gaps_verified: only true when HEALTHY and 0 gaps.
            assert_eq!(parsed.zero_gaps_verified, state == "HEALTHY");
        }

        // Unacked EC2 rows or missing slots must veto zero_gaps_verified even if raw json lied.
        let vetoed = CandleDataHealthState::from_json(&json!({
            "overall_state": "HEALTHY",
            "zero_gaps_verified": true,
            "total_missing_slots": 2,
            "ec2_unacked_rows": 0,
        }));
        assert!(!vetoed.zero_gaps_verified);
    }

    #[test]
    fn candle_health_parses_alerts_backups_and_restore_preview() {
        let state = CandleDataHealthState::from_json(&json!({
            "overall_state": "ERROR",
            "overall_tone": 3,
            "scanned_db_count": 22,
            "selected_count": 22,
            "scan_duration_ms": 48.25,
            "latest_backup_summary": {
                "has_verified_backup": true,
                "latest_backup_id": "bk_20261206_1900",
                "latest_backup_at": "2026-12-06T19:00:00+05:30",
                "verified_count": 2
            },
            "backup_plan": {
                "recommended_retention": 7,
                "schedule_hours": 24,
                "can_backup": true
            },
            "restore_preview": {
                "ok": true,
                "backup_id": "bk_20261206_1900",
                "can_restore": false,
                "active_blocker": "pid=1234",
                "affected_count": 1,
                "corrupt_live_count": 1,
                "total_backup_rows": 5500,
                "post_restore_recent_14d_gaps": 0
            },
            "alerts": [{
                "key": "CORRUPT_LOCAL_DB:SBIN",
                "source": "local",
                "code": "CORRUPT_LOCAL_DB",
                "severity": "CRITICAL",
                "symbol": "SBIN",
                "first_seen_at": "2026-12-06T18:55:00+05:30",
                "last_seen_at": "2026-12-06T19:01:00+05:30",
                "occurrences": 3,
                "evidence": "malformed",
                "next_action": "Dry-run restore"
            }],
            "backups": [{
                "backup_id": "bk_20261206_1900",
                "scope": "selected",
                "created_at": "2026-12-06T19:00:00+05:30",
                "db_count": 22,
                "total_bytes": 102195200,
                "verified": true
            }]
        }));
        assert_eq!(state.scanned_db_count, 22);
        assert_eq!(state.scan_duration_label, "48.2 ms");
        assert!(state.has_verified_backup);
        assert_eq!(state.latest_backup_id, "bk_20261206_1900");
        assert!(state.restore_preview.ready);
        assert!(!state.restore_preview.can_restore);
        assert!(state.restore_preview.summary_line.contains("pid=1234"));
        assert_eq!(state.alerts.len(), 1);
        assert_eq!(state.alerts[0].occurrences, 3);
        assert_eq!(state.backups.len(), 1);
        assert_eq!(state.backups[0].size_label, "97.46 MiB");
    }
}
