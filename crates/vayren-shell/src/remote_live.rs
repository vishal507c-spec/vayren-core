//! Remote live feed for the graphical client (`--remote-ui`, read-only).
//!
//! The companion smoke probe lives in [`crate::remote_source`] (`--remote`
//! proves handshake + snapshot, then exits). This module goes one step
//! further: it feeds the EXISTING graphical UI from the private EC2 gateway
//! (`wss://…/vayren/v1`, schema v1) so the Windows EXE works as a remote
//! client with zero UI redesign.
//!
//! Steady state per connection:
//! ```text
//! initial_connect: hello → welcome → snapshot → subscribe
//! pump: snapshot | state_update | event | pong …
//! drop: RECONNECTING (backoff) → subscribe{channels, last_seq} → replay | resync
//! ```
//! Rules (non-negotiable, enforced by construction):
//! - The token comes from [`vayren_remote_client::resolve_remote_token`]
//!   (process env, then the OS credential store). It is never hardcoded,
//!   never a CLI flag (process lists are world-readable), never logged, and
//!   dropped right after the `hello` frame on the initial connect; reconnects
//!   re-resolve it instead of retaining it.
//! - Command authority comes from the gateway's own `welcome` role: a
//!   `trade` credential makes START/STOP live (each command still
//!   re-authorized server-side and refused with its exact reason), a `read`
//!   credential leaves them honestly inert. The gateway authorizes every
//!   command independently — the UI gate is presentation, never authority.
//! - Remote sections are translated into the LOCAL live-snapshot shape and
//!   applied through the existing [`LiveState::apply_snapshot`] — one mapping,
//!   no second projection, no UI change. Unknown stays unknown: absent keys
//!   leave current state untouched, and unreported capital fails closed to
//!   NOT READY instead of rendering assumed funds.
//! - TLS validation is enforced by the transport (rustls + webpki roots);
//!   plain `ws://` is accepted for loopback probes only.

use std::sync::mpsc;
use std::time::{Duration, Instant};
use vayren_domain::live::{Gate, GateStatus, LiveEvent, LiveState, RiskStatus};
use vayren_remote_client::{
    launch::{bootstrap_backoff, enrollment_note, Enrollment},
    resolve_remote_token, Backoff, ClientError, ClientEvent, RemoteClient,
};

/// Canonical gateway URL + env override live in the launch contract (one
/// source of truth); re-exported here so existing paths keep working.
pub use vayren_remote_client::launch::{REMOTE_DEFAULT_URL, REMOTE_URL_ENV_VAR};

/// Deadline for the initial hello → welcome → snapshot handshake.
pub const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(15);

/// Idle deadline inside the pump; expiry sends a heartbeat `ping`.
pub const PUMP_IDLE_TIMEOUT: Duration = Duration::from_secs(30);
/// Sub-second poll slice to immediately drain and dispatch control commands without waiting.
pub const PUMP_POLL_SLICE: Duration = Duration::from_millis(20);
/// Heartbeat cadence when no traffic is observed.
pub const PUMP_HEARTBEAT_INTERVAL: Duration = Duration::from_secs(10);
/// Maximum wait for a gateway `pong` after sending `ping` before declaring link dead.
pub const PONG_DEADLINE: Duration = Duration::from_secs(15);
/// Desktop freshness expiry when no fresh snapshot/update/healthy heartbeat lands.
pub const SNAPSHOT_STALE_AFTER: Duration = Duration::from_secs(35);
/// Gateway backend snapshot age threshold (ms) reported in `pong.health` before flagging STALE.
pub const SERVER_SNAPSHOT_STALE_MS: f64 = 20_000.0;

/// Bounded remote-event buffer (oldest dropped first, totals stay truthful).
pub const REMOTE_EVENT_CAP: usize = 200;

/// Name of the synthetic readiness gate carrying the order-stream fact.
pub const ORDER_STREAM_GATE: &str = "ORDER STREAM";

/// Name of the risk line carrying the SL-protection fact.
pub const STOP_PROTECTION_LINE: &str = "STOP PROTECTION";

/// Extract `--remote-ui <url>` / `--remote-ui=<url>` from the binary argv.
/// A bare `--remote-ui` means the default private endpoint.
pub fn remote_ui_url_from_argv(argv: &[String]) -> Option<String> {
    let mut index = 0;
    while index < argv.len() {
        let arg = argv[index].as_str();
        if let Some(value) = arg.strip_prefix("--remote-ui=") {
            return Some(if value.trim().is_empty() {
                remote_url_default()
            } else {
                value.to_string()
            });
        }
        if arg == "--remote-ui" {
            if index + 1 < argv.len() && !argv[index + 1].starts_with("--") {
                return Some(argv[index + 1].clone());
            }
            return Some(remote_url_default());
        }
        index += 1;
    }
    None
}

/// Effective gateway URL: explicit flag value, then env, then the default
/// (canonical rule lives in the launch contract).
fn remote_url_default() -> String {
    vayren_remote_client::launch::default_remote_url()
}

fn section<'a>(sections: &'a serde_json::Value, name: &str) -> &'a serde_json::Value {
    sections.get(name).unwrap_or(&serde_json::Value::Null)
}

fn text_at(sections: &serde_json::Value, section_name: &str, key: &str) -> String {
    section(sections, section_name)
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

fn num_at(sections: &serde_json::Value, section_name: &str, key: &str) -> Option<f64> {
    section(sections, section_name)
        .get(key)
        .and_then(|v| v.as_f64())
        .filter(|v| v.is_finite())
}

/// One authoritative broker-session reading shared by the SYSTEM panel and
/// the LIVE screen. The gateway ships the unified EC2 session both as the
/// top-level `broker_session` section (every snapshot, not only after
/// commands) and inside each `brokers[]` row (`session`); both come from the
/// same manager snapshot, so either is the same truth. The legacy `broker`
/// section (a coarse connected flag + reason) is only a fallback for older
/// gateways. Reading two different sections is what once painted SYSTEM
/// "Connected" while LIVE read "expired" from the same snapshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrokerAuthority {
    pub broker_id: String,
    pub display_name: String,
    pub session: serde_json::Value,
    pub field_keys: Vec<String>,
    pub field_labels: Vec<String>,
    pub field_secret: Vec<bool>,
    pub field_required: Vec<bool>,
    pub fields_configured: bool,
}

/// Pending CONNECT input: which EC2 venue the form targets plus the
/// schema key order its values map onto. Values travel only inside the
/// authenticated `connect_broker` command; nothing is stored client-side.
/// The retry fields are a CLIENT-side guard: they stop repeated CONNECT
/// clicks from hammering a venue that just answered HTTP 429, including
/// against older gateways that report the 429 only as a login failure.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RemoteBrokerForm {
    pub broker_id: String,
    pub keys: Vec<String>,
    pub retry_until: Option<Instant>,
    pub rate_limit_version: u64,
    pub rate_limit_streak: u32,
}

impl RemoteBrokerForm {
    /// Remaining seconds on the client-side venue cooldown (0 = none).
    pub fn retry_remaining_s(&self) -> u64 {
        self.retry_until
            .map(|until| {
                let left = until.saturating_duration_since(Instant::now());
                left.as_secs() + u64::from(left.subsec_nanos() > 0)
            })
            .unwrap_or(0)
    }

    /// Track the venue's rate-limit cooldown from one authoritative session.
    ///
    /// A current gateway reports `state: RATE_LIMITED` plus `retry_after_s`.
    /// An older gateway may report the same HTTP 429 as `LOGIN_REQUIRED`
    /// with only `last_error_kind` / `last_error` evidence, so both shapes
    /// are honoured. Each new session version while rate-limited arms an
    /// escalating delay (5s → 60s max); the same version counts down
    /// locally instead of resetting the deadline on every snapshot.
    pub fn observe_session(&mut self, session: &serde_json::Value) -> u64 {
        let state = session_text(session, "state").to_uppercase();
        if matches!(
            state.as_str(),
            "AUTHENTICATING"
                | "CONNECTING"
                | "CHECKING"
                | "VALIDATING_SESSION"
                | "FETCHING_TOKEN"
                | "VERIFYING"
                | "VERIFYING_CONNECTION"
                | "RECONNECTING"
        ) {
            // A real attempt is running; keep any armed deadline, never re-arm.
            return self.retry_remaining_s();
        }
        let kind = session_text(session, "last_error_kind").to_uppercase();
        let last_error = session_text(session, "last_error").to_lowercase();
        let reason = session_text(session, "reason").to_lowercase();
        let rate_limited = matches!(state.as_str(), "RATE_LIMITED" | "RATE LIMITED")
            || kind == "RATE_LIMITED"
            || last_error.contains("rate limited")
            || last_error.contains("http 429")
            || reason.contains("rate limited")
            || reason.contains("http 429");
        if !rate_limited {
            self.retry_until = None;
            self.rate_limit_version = 0;
            self.rate_limit_streak = 0;
            return 0;
        }
        let version = session.get("version").and_then(|v| v.as_u64()).unwrap_or(0);
        if self.retry_until.is_none() || version != self.rate_limit_version {
            if version != self.rate_limit_version || self.rate_limit_streak == 0 {
                self.rate_limit_streak = self.rate_limit_streak.saturating_add(1);
            }
            self.rate_limit_version = version;
            let base = rate_limit_hint_seconds(session);
            let shift = self.rate_limit_streak.saturating_sub(1).min(3);
            let delay = base.saturating_mul(1u64 << shift).clamp(5, 60);
            self.retry_until = Some(Instant::now() + Duration::from_secs(delay));
        }
        self.retry_remaining_s()
    }
}

/// Venue-advertised cooldown, else the ``retry in Ns`` text, else 5s.
fn rate_limit_hint_seconds(session: &serde_json::Value) -> u64 {
    if let Some(value) = session.get("retry_after_s").and_then(|v| v.as_f64()) {
        if value.is_finite() && value > 0.0 {
            return (value.ceil() as u64).max(5);
        }
    }
    let text = format!(
        "{} {}",
        session_text(session, "last_error"),
        session_text(session, "reason")
    )
    .to_lowercase();
    if let Some(position) = text.find("retry in") {
        let digits: String = text[position + "retry in".len()..]
            .trim_start()
            .chars()
            .take_while(|c| c.is_ascii_digit())
            .collect();
        if let Ok(seconds) = digits.parse::<u64>() {
            return seconds.max(5);
        }
    }
    5
}

fn session_text(session: &serde_json::Value, key: &str) -> String {
    session
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

fn schema_rows(row: &serde_json::Value) -> Vec<serde_json::Value> {
    row.get("credential_schema")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default()
}

/// Monotonic guard preventing late/out-of-order older `broker_session`
/// responses from overwriting newer verified state within the same gateway instance.
#[derive(Debug, Clone, Default)]
pub struct BrokerSessionVersionGuard {
    gateway_instance_id: String,
    versions: std::collections::HashMap<String, u64>,
}

impl BrokerSessionVersionGuard {
    pub fn should_accept(
        &mut self,
        gateway_instance_id: &str,
        session: &serde_json::Value,
    ) -> bool {
        let Some(obj) = session.as_object() else {
            return true;
        };
        let inst = gateway_instance_id.trim();
        if !inst.is_empty() && inst != self.gateway_instance_id {
            self.gateway_instance_id = inst.to_string();
            self.versions.clear();
        }
        let bid = obj
            .get("broker_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_lowercase();
        if bid.is_empty() {
            return true;
        }
        let version = obj.get("version").and_then(|v| v.as_u64()).unwrap_or(0);
        if version == 0 {
            return true;
        }
        if let Some(&prev) = self.versions.get(&bid) {
            if version < prev {
                return false;
            }
        }
        self.versions.insert(bid, version);
        true
    }
}

/// Read the authoritative broker object that matches the active broker session
/// (or explicit operator selection in SYSTEM), ignoring any stale fallback row.
pub fn authoritative_broker(sections: &serde_json::Value) -> Option<BrokerAuthority> {
    authoritative_broker_for(sections, None)
}

pub fn authoritative_broker_for(
    sections: &serde_json::Value,
    preferred_id: Option<&str>,
) -> Option<BrokerAuthority> {
    let empty = serde_json::Value::Null;
    let top = sections.get("broker_session").unwrap_or(&empty);
    let top_obj = top.as_object();
    let top_state = top_obj
        .and_then(|o| o.get("state"))
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let top_id = session_text(top, "broker_id").to_lowercase();
    let legacy_name = sections
        .get("broker")
        .and_then(|b| b.get("name"))
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let rows: Vec<serde_json::Value> = sections
        .get("brokers")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();

    let mut candidate: Option<serde_json::Value> = None;
    let mut candidate_row: Option<serde_json::Value> = None;
    let wanted = preferred_id
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_lowercase);

    if let Some(sel) = wanted {
        if let Some(row) = rows.iter().find(|r| {
            r.get("id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_lowercase()
                == sel
        }) {
            candidate_row = Some(row.clone());
            if top_obj.is_some() && top_id == sel && (!top_state.is_empty() || !top_id.is_empty()) {
                candidate = Some(top.clone());
            } else if let Some(sess) = row.get("session").and_then(|v| v.as_object()) {
                if !sess.is_empty() {
                    candidate = Some(serde_json::Value::Object(sess.clone()));
                }
            }
            if candidate.is_none() {
                let row_status = row
                    .get("status")
                    .and_then(|v| v.as_str())
                    .unwrap_or("DISCONNECTED");
                let row_reason = row.get("reason").and_then(|v| v.as_str()).unwrap_or("");
                candidate = Some(serde_json::json!({
                    "broker_id": sel,
                    "state": row_status,
                    "reason": row_reason,
                }));
            }
        }
    }

    // Fallback to active/top-level authority when no override is selected.
    if candidate.is_none() && top_obj.is_some() && (!top_state.is_empty() || !top_id.is_empty()) {
        candidate = Some(top.clone());
        candidate_row = rows
            .iter()
            .find(|r| {
                r.get("id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase()
                    == top_id
            })
            .cloned();
    }
    if candidate.is_none() && !rows.is_empty() {
        let lname = legacy_name.to_lowercase();
        candidate_row = rows
            .iter()
            .find(|r| {
                let id = r
                    .get("id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                let nm = r
                    .get("name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                (!lname.is_empty() && (id == lname || nm == lname))
                    || (lname.is_empty() && rows.len() == 1)
            })
            .cloned();
        // Single-row snapshots carry the only venue even without a name.
        if candidate_row.is_none() && rows.len() == 1 {
            candidate_row = rows.first().cloned();
        }
        if let Some(row) = candidate_row.clone() {
            if let Some(sess) = row.get("session").and_then(|v| v.as_object()) {
                if !sess.is_empty() {
                    candidate = Some(serde_json::Value::Object(sess.clone()));
                }
            }
        }
    }
    let session = candidate?;
    let row = candidate_row.unwrap_or(serde_json::Value::Null);
    let mut broker_id = session_text(&session, "broker_id").to_lowercase();
    if broker_id.is_empty() {
        broker_id = row
            .get("id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_lowercase();
    }
    if broker_id.is_empty() {
        broker_id = legacy_name.to_lowercase();
    }
    if broker_id.is_empty() {
        broker_id = "fyers".to_string();
    }
    let display_name = row
        .get("display_name")
        .or_else(|| row.get("name"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| {
            if legacy_name.is_empty() {
                broker_id.to_uppercase()
            } else {
                legacy_name.to_string()
            }
        });
    let mut field_keys = Vec::new();
    let mut field_labels = Vec::new();
    let mut field_secret = Vec::new();
    let mut field_required = Vec::new();
    for field in schema_rows(&row) {
        let key = field.get("key").and_then(|v| v.as_str()).unwrap_or("");
        if key.is_empty() {
            continue;
        }
        field_keys.push(key.to_string());
        field_labels.push(
            field
                .get("label")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or(key)
                .to_string(),
        );
        field_secret.push(
            field
                .get("secret")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
        );
        field_required.push(
            field
                .get("required")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
        );
    }
    let fields_configured = row
        .get("configured")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    Some(BrokerAuthority {
        broker_id,
        display_name,
        session,
        field_keys,
        field_labels,
        field_secret,
        field_required,
        fields_configured,
    })
}

/// One shared verdict from a unified session state, so SYSTEM and LIVE can
/// never disagree: the same state maps to the same words, pill, and flags
/// on both screens.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrokerVerdict {
    pub connected: bool,
    pub is_degraded: bool,
    pub failed: bool,
    /// In-progress states (checking/connecting/verifying/…) paint activity
    /// without claiming success or failure.
    pub in_progress: bool,
    pub pill_label: String,
    pub pill_tone: i32,
    pub status_message: String,
    pub description: String,
}

pub fn session_verdict(authority: &BrokerAuthority) -> BrokerVerdict {
    let session = &authority.session;
    let state = session_text(session, "state").to_uppercase();
    let reason = session_text(session, "reason");
    let next_action = session_text(session, "next_action");
    let account_id = session_text(session, "account_id");
    let last_verified = session_text(session, "last_verified");
    let venue = if authority.display_name.is_empty() {
        authority.broker_id.to_uppercase()
    } else {
        authority.display_name.clone()
    };
    let status_or = |fallback: &str| {
        if !reason.is_empty() {
            reason.clone()
        } else if !next_action.is_empty() {
            next_action.clone()
        } else {
            fallback.to_string()
        }
    };
    match state.as_str() {
        "CONNECTED" => BrokerVerdict {
            connected: true,
            is_degraded: false,
            failed: false,
            in_progress: false,
            pill_label: "Connected".to_string(),
            pill_tone: 1,
            status_message: if reason.is_empty() {
                "Connection verified.".to_string()
            } else {
                format!("Connection verified: {reason}")
            },
            description: if account_id.is_empty() && last_verified.is_empty() {
                "Account connected and verified. Ready to trade.".to_string()
            } else if account_id.is_empty() {
                format!("Connected & verified · Last verified: {last_verified}")
            } else if last_verified.is_empty() {
                format!("Connected: authenticated as {account_id}")
            } else {
                format!("Connected: authenticated as {account_id} · Last verified: {last_verified}")
            },
        },
        "DEGRADED" => BrokerVerdict {
            connected: true,
            is_degraded: true,
            failed: false,
            in_progress: false,
            pill_label: "Connected (Degraded)".to_string(),
            pill_tone: 2,
            status_message: status_or("Connected with a degraded leg."),
            description: if next_action.is_empty() {
                format!("{venue} is connected; one connection leg needs attention.")
            } else {
                next_action.clone()
            },
        },
        "RATE_LIMITED" | "RATE LIMITED" => {
            let retry_s = session
                .get("retry_after_s")
                .and_then(|v| v.as_f64())
                .filter(|v| v.is_finite() && *v > 0.0)
                .map(|v| v.ceil() as u64)
                .unwrap_or(0);
            let base = status_or("Rate limited by the venue.");
            BrokerVerdict {
                connected: false,
                is_degraded: false,
                failed: true,
                in_progress: false,
                pill_label: "Rate Limited".to_string(),
                pill_tone: 3,
                status_message: if retry_s > 0 {
                    format!("{base} Retry in {retry_s}s.")
                } else {
                    base
                },
                description: if next_action.is_empty() {
                    format!("{venue} rate limited the request — wait before retrying.")
                } else {
                    next_action.clone()
                },
            }
        }
        "CHECKING" | "CONNECTING" | "VERIFYING" | "RECONNECTING" | "AUTHENTICATING"
        | "CONFIGURING" | "CHECKING SESSION" => {
            let msg = {
                let m = status_or("Checking broker session (जाँच जारी है)…");
                if m.to_lowercase().contains("all checks passed") {
                    "Checking broker session (जाँच जारी है)…".to_string()
                } else {
                    m
                }
            };
            let verified_note = if last_verified.is_empty() {
                format!("Checking {venue} — no prior verified check yet")
            } else {
                format!("Checking {venue} (जाँच जारी है) · Last verified: {last_verified}")
            };
            BrokerVerdict {
                connected: false,
                is_degraded: false,
                failed: false,
                in_progress: true,
                pill_label: "Connecting…".to_string(),
                pill_tone: 2,
                status_message: msg,
                description: if next_action.is_empty() {
                    verified_note
                } else if last_verified.is_empty() {
                    next_action.clone()
                } else {
                    format!("{next_action} · Last verified: {last_verified}")
                },
            }
        }
        "LOGIN_REQUIRED" | "AUTH_REQUIRED" => BrokerVerdict {
            connected: false,
            is_degraded: false,
            failed: false,
            in_progress: false,
            pill_label: "Login Required".to_string(),
            pill_tone: 2,
            // The venue's actual reason wins over the generic next action:
            // "Review error and RETRY" hid a real HTTP 429 from the operator.
            status_message: status_or("Broker login required."),
            description: if next_action.is_empty() {
                format!("{venue} saved session is missing or expired.")
            } else {
                next_action.clone()
            },
        },
        "SESSION_EXPIRED" => BrokerVerdict {
            connected: false,
            is_degraded: false,
            failed: false,
            in_progress: false,
            pill_label: "Session Expired".to_string(),
            pill_tone: 2,
            status_message: status_or("Daily broker session expired."),
            description: if next_action.is_empty() {
                format!("{venue} session expired — click CONNECT in SYSTEM → BROKERS.")
            } else {
                next_action.clone()
            },
        },
        "DISCONNECTED" => BrokerVerdict {
            connected: false,
            is_degraded: false,
            failed: false,
            in_progress: false,
            pill_label: "Not Connected".to_string(),
            pill_tone: 0,
            status_message: status_or("Not connected."),
            description: if next_action.is_empty() {
                format!("Connect {venue} from SYSTEM → BROKERS.")
            } else {
                next_action.clone()
            },
        },
        _ => BrokerVerdict {
            connected: false,
            is_degraded: false,
            failed: true,
            in_progress: false,
            pill_label: "Connection Failed".to_string(),
            pill_tone: 3,
            status_message: status_or("Connection failed."),
            description: if next_action.is_empty() {
                "Connection failed. Review the details and retry.".to_string()
            } else {
                next_action.clone()
            },
        },
    }
}

/// Whether the authoritative broker session is still connected.
///
/// A failed safe disconnect deliberately keeps the venue link up. The SYSTEM
/// panel must not repaint the whole connection as failed when the same
/// snapshot still proves the session is CONNECTED/DEGRADED.
pub fn broker_connected(sections: &serde_json::Value) -> bool {
    authoritative_broker(sections)
        .map(|authority| session_verdict(&authority).connected)
        .unwrap_or(false)
}

/// Zip form values onto schema keys for `connect_broker`. Empty inputs and
/// saved-value sentinels (•••) are dropped so untouched fields keep the
/// gateway's stored values — a blank retype can never wipe saved secrets.
pub fn zip_broker_credentials(keys: &[String], values: &[String]) -> serde_json::Value {
    let mut map = serde_json::Map::new();
    for (index, key) in keys.iter().enumerate() {
        let raw = values.get(index).map(|s| s.as_str()).unwrap_or("");
        let clean = raw.replace('•', "").trim().to_string();
        if key.is_empty() || clean.is_empty() {
            continue;
        }
        map.insert(key.clone(), serde_json::Value::String(clean));
    }
    serde_json::Value::Object(map)
}

/// Format an uptime-seconds count as `HH:MM:SS` for the runtime line.
fn format_hms(secs: u64) -> String {
    let h = secs / 3600;
    let m = (secs % 3600) / 60;
    let s = secs % 60;
    format!("{h:02}:{m:02}:{s:02}")
}

/// Translate gateway sections into the LOCAL live-snapshot shape, then apply
/// through the existing [`LiveState::apply_snapshot`].
///
/// Only keys the gateway actually sent are translated; everything else keeps
/// its current value (unknown remains unknown, never zero-filled). Tables
/// (`orders`/`positions`/`fills`) and blockers replace when present, so a
/// `resync: true` snapshot heals a gappy stream by construction.
pub fn apply_remote_sections(state: &mut LiveState, sections: &serde_json::Value, resync: bool) {
    let mut translated = serde_json::Map::new();

    let mode = text_at(sections, "strategy", "mode");
    if !mode.is_empty() {
        translated.insert("mode".to_string(), serde_json::Value::String(mode));
    }
    let strategy_status = text_at(sections, "strategy", "status").to_uppercase();
    if !strategy_status.is_empty() {
        let worker_dead = sections
            .get("worker")
            .and_then(|w| w.as_object())
            .is_some_and(|w| {
                w.get("alive").and_then(|v| v.as_bool()) == Some(false)
                    || w.get("running").and_then(|v| v.as_bool()) == Some(false)
            });
        // BLOCKED is ambiguous at the gateway: a RUNNING backend whose
        // reconciliation blocks live and a STOPPED backend carrying
        // blockers both arrive as BLOCKED. worker.status carries the
        // RAW backend session_status and worker.alive confirms the
        // timer, so a still-running engine stays RUNNING here (its
        // blockers still gate execution) instead of being repainted
        // STOPPED. RUNNING also requires worker confirmation.
        let worker_backend_running = text_at(sections, "worker", "status")
            .eq_ignore_ascii_case("RUNNING")
            && sections
                .get("worker")
                .and_then(|w| w.get("alive"))
                .and_then(|v| v.as_bool())
                == Some(true);
        // Gateway vocabulary (RUNNING/STOPPED/BLOCKED/ERROR) → session
        // lifecycle.
        let session = match strategy_status.as_str() {
            "RUNNING" if !worker_dead => "RUNNING",
            "RUNNING" => "STOPPED",
            "BLOCKED" if worker_backend_running => "RUNNING",
            "STARTING" => "STARTING",
            "STOPPING" => "STOPPING",
            "ERROR" => "ERROR",
            _ => "STOPPED",
        };
        translated.insert(
            "session_status".to_string(),
            serde_json::Value::String(session.to_string()),
        );
        let strat_id = text_at(sections, "strategy", "id");
        let strat_name = if strat_id.is_empty() {
            text_at(sections, "strategy", "name")
        } else {
            strat_id
        };
        if !strat_name.is_empty() {
            translated.insert(
                "strategy".to_string(),
                serde_json::json!({
                    "id": strat_name,
                    "name": strat_name,
                    "status": strategy_status,
                    "mode": text_at(sections, "strategy", "mode")
                }),
            );
        }
    }
    // Forward the reason VERBATIM whenever the gateway states it, including
    // the empty string. Clearing matters: a pre-START reason such as
    // "live confirmation required (explicit operator consent)" is appended
    // to the displayed blockers, so leaving it behind made a RUNNING session
    // keep showing the already-satisfied consent line even though the backend
    // had cleared it and `start_blockers` was empty.
    if let Some(reason) = sections
        .get("strategy")
        .and_then(|s| s.get("reason"))
        .and_then(|r| r.as_str())
    {
        translated.insert(
            "status_reason".to_string(),
            serde_json::Value::String(reason.to_string()),
        );
    }

    if let Some(armed) = sections
        .get("broker_session")
        .and_then(|b| b.get("live_armed"))
        .and_then(|v| v.as_bool())
    {
        translated.insert("live_armed".to_string(), serde_json::Value::Bool(armed));
    }
    // Async lifecycle progress rides on every snapshot so a reconnect (or a
    // late-joining client) still shows the real START/STOP stage instead of
    // a button stuck in limbo.
    if let Some(progress) = sections.get("lifecycle_progress") {
        if progress.is_object() {
            translated.insert("lifecycle_progress".to_string(), progress.clone());
        }
    }

    if let Some(auth) = authoritative_broker(sections) {
        // Authoritative EC2 session first: the same snapshot SYSTEM reads.
        // Legacy `broker` stays as the fallback below for older gateways.
        let verdict = session_verdict(&auth);
        let state = session_text(&auth.session, "state");
        let reason = session_text(&auth.session, "reason");
        let reason = if reason.is_empty() {
            verdict.status_message.clone()
        } else {
            reason
        };
        translated.insert(
            "broker".to_string(),
            serde_json::json!({
                "name": auth.display_name,
                "account_id": session_text(&auth.session, "account_id"),
                "status": if state.is_empty() { "UNKNOWN".to_string() } else { state },
                "reason": reason,
                "connected": verdict.connected,
                "last_heartbeat": text_at(sections, "broker", "last_sync"),
            }),
        );
    } else if !section(sections, "broker").is_null() {
        let status = text_at(sections, "broker", "status");
        let name = text_at(sections, "broker", "name");
        let bname = if name.is_empty() {
            state.broker.name.clone()
        } else {
            name
        };
        let reason = text_at(sections, "broker", "reason");
        let r_lower = reason.to_lowercase();
        let has_failure = r_lower.contains("timeout")
            || r_lower.contains("timed out")
            || r_lower.contains("unreachable")
            || r_lower.contains("failed")
            || r_lower.contains("rejected")
            || r_lower.contains("expired");
        let is_conn = if has_failure
            || status == "DISCONNECTED"
            || status == "ERROR"
            || status == "CONNECTION FAILED"
        {
            false
        } else {
            sections
                .get("broker")
                .and_then(|b| b.get("connected"))
                .and_then(|c| c.as_bool())
                .unwrap_or(status == "CONNECTED")
        };
        let last_sync = text_at(sections, "broker", "last_sync");
        translated.insert(
            "broker".to_string(),
            serde_json::json!({
                "name": bname,
                "account_id": text_at(sections, "broker", "account_id"),
                "status": status,
                "reason": reason,
                "connected": is_conn,
                "last_heartbeat": last_sync,
            }),
        );
    }
    if !section(sections, "risk").is_null() {
        let status = text_at(sections, "risk", "status");
        translated.insert(
            "risk".to_string(),
            serde_json::json!({"status": if status.is_empty() { "NOT READY".to_string() } else { status }}),
        );
    }
    if !section(sections, "capital").is_null() {
        // Fail closed: a capital block that names no source (or NOT
        // REPORTED) with no funds is mapped onto the broker source with no
        // numbers, so `has_valid_capital` is false and the UI reads NOT
        // READY instead of assuming the default sizing basis.
        let mut source = text_at(sections, "capital", "capital_source");
        if source.is_empty() {
            source = text_at(sections, "capital", "source");
        }
        let unknown_source = source.is_empty() || source == "NOT REPORTED";
        let mut capital = serde_json::Map::new();
        capital.insert(
            "source".to_string(),
            serde_json::Value::String(if unknown_source {
                "broker".to_string()
            } else {
                source
            }),
        );
        if !unknown_source {
            if let Some(v) = num_at(sections, "capital", "broker_capital") {
                capital.insert("broker_capital".to_string(), v.into());
            }
            let avail = num_at(sections, "capital", "available_margin")
                .or_else(|| num_at(sections, "capital", "available"));
            if let Some(v) = avail {
                capital.insert("available_margin".to_string(), v.into());
            }
            let used = num_at(sections, "capital", "used_margin")
                .or_else(|| num_at(sections, "capital", "used"));
            if let Some(v) = used {
                capital.insert("used_margin".to_string(), v.into());
            }
            if let Some(v) = num_at(sections, "capital", "configured_capital") {
                capital.insert("configured_capital".to_string(), v.into());
            }
            let bname = text_at(sections, "capital", "broker_name");
            if !bname.is_empty() {
                capital.insert("broker_name".to_string(), serde_json::Value::String(bname));
            }
            let cstatus = text_at(sections, "capital", "status");
            if !cstatus.is_empty() {
                capital.insert("status".to_string(), serde_json::Value::String(cstatus));
            }
            let clabel = text_at(sections, "capital", "label");
            if !clabel.is_empty() {
                capital.insert("label".to_string(), serde_json::Value::String(clabel));
            }
            let clast = text_at(sections, "capital", "last_updated");
            if !clast.is_empty() {
                capital.insert("last_updated".to_string(), serde_json::Value::String(clast));
            }
            let ccurr = text_at(sections, "capital", "currency");
            if !ccurr.is_empty() {
                capital.insert("currency".to_string(), serde_json::Value::String(ccurr));
            }
        }
        translated.insert("capital".to_string(), serde_json::Value::Object(capital));
    }
    if !section(sections, "reconciliation").is_null() {
        let recon = section(sections, "reconciliation");
        let detail = text_at(sections, "reconciliation", "detail");
        let reason = text_at(sections, "reconciliation", "reason");
        translated.insert(
            "reconciliation".to_string(),
            serde_json::json!({
                "status": text_at(sections, "reconciliation", "status"),
                // The venue's own words for WHY it is in this state, so the
                // LIVE panel can show the reason and not just a status word.
                "detail": if detail.is_empty() { reason } else { detail },
                "blocks_live": recon
                    .get("blocks_live").and_then(|v| v.as_bool()).unwrap_or(true),
            }),
        );
    }
    if !section(sections, "market").is_null() {
        let status = text_at(sections, "market", "status");
        translated.insert(
            "market_data".to_string(),
            serde_json::json!({
                "status": if status.is_empty() { "NOT REPORTED".to_string() } else { status },
                "exchange": text_at(sections, "market", "exchange"),
                "timeframe": text_at(sections, "market", "timeframe"),
            }),
        );
        let feed = text_at(sections, "market", "feed");
        if !feed.is_empty() {
            translated.insert("feed".to_string(), serde_json::Value::String(feed));
        }
    }
    if let Some(ws_val) = sections.get("websocket").filter(|v| v.is_object()) {
        translated.insert("websocket".to_string(), ws_val.clone());
    } else if !section(sections, "system").is_null() {
        let ws = text_at(sections, "system", "websocket");
        if !ws.is_empty() {
            translated.insert("websocket".to_string(), serde_json::json!({"status": ws}));
        }
    }
    if !section(sections, "system").is_null() {
        if let Some(halted) = section(sections, "system")
            .get("kill_halted")
            .and_then(|v| v.as_bool())
        {
            translated.insert("kill".to_string(), serde_json::json!({"halted": halted}));
        }
    }
    for key in ["orders", "positions", "fills"] {
        if let Some(list) = sections.get(key).and_then(|v| v.as_array()) {
            translated.insert(key.to_string(), serde_json::Value::Array(list.clone()));
        }
    }
    for key in [
        "quotes",
        "events",
        "gates",
        "available_strategies",
        "available_symbols",
        "selected_symbols",
        "available_timeframes",
    ] {
        if let Some(list) = sections.get(key).and_then(|v| v.as_array()) {
            translated.insert(key.to_string(), serde_json::Value::Array(list.clone()));
        }
    }
    if let Some(pnl) = sections.get("pnl").filter(|v| v.is_object()) {
        translated.insert("pnl".to_string(), pnl.clone());
    }
    if let Some(risk_engine) = sections.get("risk_engine").filter(|v| v.is_object()) {
        translated.insert("risk_engine".to_string(), risk_engine.clone());
    }
    // Bug 4 fix: Forward `as_of` timestamp from server snapshot into translated
    // map so that domain state `state.snapshot_time` is updated honestly.
    if let Some(as_of) = sections.get("as_of") {
        if let Some(s) = as_of.as_str() {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                translated.insert(
                    "as_of".to_string(),
                    serde_json::Value::String(trimmed.to_string()),
                );
            }
        } else if let Some(n) = as_of.as_f64() {
            if n > 0.0 && n.is_finite() {
                translated.insert(
                    "as_of".to_string(),
                    serde_json::Value::String(n.to_string()),
                );
            }
        }
    } else if let Some(s) = sections.get("server_time").and_then(|v| v.as_str()) {
        let trimmed = s.trim();
        if !trimmed.is_empty() {
            translated.insert(
                "as_of".to_string(),
                serde_json::Value::String(trimmed.to_string()),
            );
        }
    }
    let stf = sections
        .get("selected_timeframe")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            sections
                .get("market_timeframe")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
        })
        .or_else(|| {
            sections
                .get("market")
                .and_then(|m| m.get("timeframe"))
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
        })
        .or_else(|| {
            sections
                .get("strategy")
                .and_then(|m| m.get("timeframe"))
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
        });
    if let Some(stf) = stf {
        translated.insert(
            "selected_timeframe".to_string(),
            serde_json::Value::String(stf.to_string()),
        );
    }
    // `available_timeframes` is forwarded ONLY when the gateway states it.
    // The client never fabricates a fallback ladder: a synthesized list let
    // the picker offer values no candle store could serve (the 2026-10-18
    // "3m"-against-30m drift class). An absent key leaves the previous
    // server-stated ladder in place downstream.
    if let Some(qty) = sections.get("quantity").and_then(|v| v.as_f64()) {
        if qty > 0.0 {
            translated.insert("quantity".to_string(), serde_json::json!(qty));
        }
    }
    if let Some(ss) = sections.get("selected_symbol").and_then(|v| v.as_str()) {
        translated.insert(
            "selected_symbol".to_string(),
            serde_json::Value::String(ss.to_string()),
        );
    }
    if let Some(blockers) = sections.get("blockers").and_then(|v| v.as_array()) {
        // The backend's own start verdict, shown verbatim — it is what
        // decides readiness, not the link's role.
        let honest: Vec<serde_json::Value> = blockers
            .iter()
            .filter_map(|v| v.as_str())
            .map(|s| serde_json::Value::String(s.to_string()))
            .collect();
        translated.insert(
            "start_blockers".to_string(),
            serde_json::Value::Array(honest),
        );
    }

    // Authoritative worker timing → the local `session_timing` shape. The
    // gateway ships uptime/start facts under `worker`; without this mapping a
    // remote session could never compute elapsed time, so the LIVE card read
    // "Start time unavailable" no matter what the backend reported.
    if let Some(worker) = sections.get("worker").filter(|v| v.is_object()) {
        let mut timing = serde_json::Map::new();
        let started = text_at(sections, "worker", "started_at");
        if !started.is_empty() {
            timing.insert("started_at".to_string(), serde_json::Value::String(started));
        }
        let stopped = text_at(sections, "worker", "stopped_at");
        if !stopped.is_empty() {
            timing.insert("stopped_at".to_string(), serde_json::Value::String(stopped));
        }
        // The client ticks locally from the backend epoch; only a positive
        // finite value is accepted — a missing/zero epoch is never invented.
        if let Some(epoch) = worker.get("start_epoch").and_then(|v| v.as_f64()) {
            if epoch > 0.0 && epoch.is_finite() {
                timing.insert("start_epoch".to_string(), serde_json::json!(epoch));
            }
        }
        // Terminal display duration derives from the backend's own uptime
        // count, never from the client clock.
        if let Some(uptime) = worker.get("uptime_seconds").and_then(|v| v.as_u64()) {
            if uptime > 0 {
                timing.insert(
                    "duration".to_string(),
                    serde_json::Value::String(format_hms(uptime)),
                );
            }
        }
        if !timing.is_empty() {
            translated.insert(
                "session_timing".to_string(),
                serde_json::Value::Object(timing),
            );
        }
    }

    if let Some(sc) = sections.get("server_code") {
        translated.insert("server_code".to_string(), sc.clone());
    }
    if let Some(da) = sections.get("daily_auto_start") {
        translated.insert("daily_auto_start".to_string(), da.clone());
    }
    for key in [
        "today_session_date",
        "orders_submitted",
        "orders_pending",
        "orders_filled",
        "orders_rejected",
        "orders_cancelled",
        "orders_today_count",
        "fills_today_count",
        "orders_session_scope",
    ] {
        if let Some(val) = sections.get(key) {
            translated.insert(key.to_string(), val.clone());
        }
    }

    state.apply_snapshot(&serde_json::Value::Object(translated));
    if matches!(
        state.gateway.status.as_str(),
        "" | "CONNECTING" | "AUTHENTICATING"
    ) {
        state.gateway.status = "CONNECTED".to_string();
        state.gateway.connected = true;
        state.gateway.last_error.clear();
    }
    // Command capability is the ROLE the gateway granted, never an optimistic
    // guess: `bridge_wired` drives `can_start`/`can_stop`, so a
    // `read` credential must stay false (controls honestly inert) while a
    // `trade` credential becomes true (controls live). The gateway re-checks
    // the role on every command, so this is presentation, not authority.
    state.bridge_wired = state.remote_commands_allowed
        && state.unreconciled_commands.is_empty()
        && !state.snapshot_stale;
    if !state.host_mode {
        state.host_mode = true;
    }
    if !state.has_valid_capital() {
        state.risk_status = RiskStatus::NotReady;
    }
    // No strategy list is ever fabricated here. `available_strategies` is
    // forwarded only when the gateway states it (see the translation loop
    // above), an explicitly empty list means "the server registered none",
    // and an absent key leaves the last server-stated list untouched — the
    // picker simply stays empty until the server names a strategy. A
    // hardcoded list here once claimed strategies existed that the backend
    // registry may not have.

    // Order-stream fact rides as a readiness gate (extra gates never affect
    // the five named venue gates; the backend's own `start_blockers` verdict
    // is what gates readiness).
    if !section(sections, "order_stream").is_null() {
        let status = text_at(sections, "order_stream", "status");
        state.gates.retain(|g| g.name != ORDER_STREAM_GATE);
        state.gates.push(Gate {
            name: ORDER_STREAM_GATE.to_string(),
            status: match status.as_str() {
                "CONNECTED" => GateStatus::Ready,
                "DISCONNECTED" => GateStatus::Blocked,
                "DEGRADED" => GateStatus::Warning,
                _ => GateStatus::Unknown,
            },
            reason: text_at(sections, "order_stream", "detail"),
        });
    }
    // SL protection is derived server-side from working STOP orders; surface
    // it as a risk line (the orders table itself already holds the rows).
    if !section(sections, "stops").is_null() {
        let status = text_at(sections, "stops", "status");
        let detail = text_at(sections, "stops", "detail");
        state
            .risk_lines
            .retain(|(name, _)| name != STOP_PROTECTION_LINE);
        if !status.is_empty() {
            state.risk_lines.push((
                STOP_PROTECTION_LINE.to_string(),
                if detail.is_empty() {
                    status
                } else {
                    format!("{status} — {detail}")
                },
            ));
        }
    }
    // A resync means the stream had a gap: drop the local event tail rather
    // than imply a continuity the client did not observe.
    if resync {
        state.events.clear();
    }
}

/// Append one gateway `event` frame to the bounded tail (oldest first out).
pub fn push_remote_event(state: &mut LiveState, name: &str, payload: &serde_json::Value) {
    let str_field = |key: &str| {
        payload
            .get(key)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };
    state.events.push(LiveEvent {
        timestamp: str_field("timestamp"),
        strategy: str_field("strategy"),
        symbol: str_field("symbol"),
        event: {
            let detail = str_field("detail");
            if detail.is_empty() {
                name.to_string()
            } else {
                detail
            }
        },
        status: str_field("status"),
        category: name.to_string(),
    });
    while state.events.len() > REMOTE_EVENT_CAP {
        state.events.remove(0);
    }
}

/// Honest pre-snapshot state: the demo defaults claim CONNECTED/STREAMING
/// transports, which would be a fabricated link before the first server
/// snapshot lands. `bridge_wired` stays false until the gateway grants a
/// command-capable role (see [`apply_role`]).
pub fn init_remote_state() -> LiveState {
    let mut state = LiveState::default();
    state.quantity = 1.0;
    state.host_mode = true;
    state.bridge_wired = false;
    // No strategy names are seeded: before the first server snapshot the
    // backend's registry list is UNKNOWN, and an empty picker says exactly
    // that. A fabricated list would claim strategies the server may not have.
    // Unknown venue funds ⇒ sizing NOT READY, never the default basis.
    state.capital.source = "broker".to_string();
    state.capital.broker_capital = None;
    state.capital.available_margin = None;
    state.capital.used_margin = None;
    state.capital.configured_capital = None;
    state.risk_status = RiskStatus::NotReady;
    state.websocket.status = "CONNECTING".to_string();
    state.websocket.latency_ms = None;
    state.websocket.channel = String::new();
    state.websocket.timeframe = String::new();
    state.websocket.subscribed_symbols = 0;
    state.websocket.last_tick_time = String::new();
    state.websocket.last_error = "dialling private gateway…".to_string();
    state.market_data.status = "CONNECTING".to_string();
    state.market_data.exchange = String::new();
    state.market_data.timeframe = String::new();
    state.market_data.subscribed_symbols = 0;
    state.market_data.last_tick_time = String::new();
    state.market_data.freshness_age_s = None;
    state.broker.connected = None;
    state.gateway.connected = false;
    state.gateway.status = "CONNECTING".to_string();
    state.gateway.last_error = "dialling private gateway…".to_string();
    state.gateway.latency_ms = None;
    state.gateway.last_heartbeat = String::new();
    state
}

/// Pre-snapshot link words: before the first server snapshot the status line
/// truthfully IS the client link state (CONNECTING → AUTHENTICATING →
/// CONNECTED on success; OFFLINE while the bootstrap waits on a credential
/// or transport; RECONNECTING only after a drop).
const PRE_SNAPSHOT: [&str; 6] = [
    "",
    "CONNECTING",
    "AUTHENTICATING",
    "OFFLINE",
    "RECONNECTING",
    "ERROR",
];

/// Record a client-link transition. Before the first server snapshot the
/// status line truthfully IS the client link state; afterwards the server
/// facts own `status` and only the counters/notes move.
pub fn mark_link(state: &mut LiveState, label: &str, detail: &str, reconnects: usize) {
    state.websocket.reconnect_count = reconnects;
    if label == "CONNECTED" {
        state.websocket.last_error.clear();
    } else {
        state.websocket.last_error = detail.to_string();
    }
    if PRE_SNAPSHOT.contains(&state.websocket.status.as_str()) {
        state.websocket.status = label.to_string();
    }
    if ["", "CONNECTING", "RECONNECTING"].contains(&state.market_data.status.as_str())
        && label == "CONNECTED"
    {
        // Server facts have not arrived yet; keep the link word until the
        // first snapshot overwrites both cards with EC2-side truth.
        state.market_data.status = label.to_string();
    }

    state.gateway.reconnect_count = reconnects;
    state.gateway.status = label.to_string();
    if label == "CONNECTED" {
        state.gateway.connected = true;
        state.gateway.last_error.clear();
        state.snapshot_stale = false;
        state.snapshot_stale_reason.clear();
        state.bridge_wired =
            state.remote_commands_allowed && state.unreconciled_commands.is_empty();
    } else if label == "STALE" {
        state.gateway.connected = false;
        state.gateway.last_error = detail.to_string();
        state.snapshot_stale = true;
        state.snapshot_stale_reason = detail.to_string();
        state.bridge_wired = false;
        state.live_confirmed = false;
    } else {
        state.gateway.connected = false;
        state.gateway.last_error = detail.to_string();
        // A dropped/unverified link can carry no command: fail controls closed
        // and never leave local LIVE confirmation armed across reconnects.
        state.bridge_wired = false;
        if matches!(label, "RECONNECTING" | "OFFLINE" | "ERROR") {
            state.live_confirmed = false;
        }
        if state.pending_action.is_some() {
            state.pending_action = None;
            state.pending_since = None;
            if state.unreconciled_commands.is_empty() {
                state.action_note = Some(format!(
                    "gateway link lost ({label}) — request not delivered"
                ));
            }
        }
    }
}

/// Record commands that were already written on the wire before a disconnect so
/// they cannot be silently retried or falsely acknowledged prior to snapshot sync.
pub fn mark_unknown_commands(state: &mut LiveState, actions: &[String]) {
    for action in actions {
        let trimmed = action.trim();
        if !trimmed.is_empty() && !state.unreconciled_commands.iter().any(|a| a == trimmed) {
            state.unreconciled_commands.push(trimmed.to_string());
        }
    }
    if state.unreconciled_commands.is_empty() {
        return;
    }
    state.pending_action = None;
    state.pending_since = None;
    state.bridge_wired = false;
    state.live_confirmed = false;
    state.action_note = Some(format!(
        "connection dropped while awaiting [{}] — outcome UNKNOWN; reconciling snapshot before retry",
        state.unreconciled_commands.join(", ")
    ));
}

/// Apply one gateway `Snapshot` frame with explicit staleness & post-drop reconciliation.
pub fn apply_remote_snapshot_outcome(
    state: &mut LiveState,
    sections: &serde_json::Value,
    resync: bool,
    stale: bool,
    stale_reason: Option<&str>,
) {
    apply_remote_sections(state, sections, resync);
    if stale {
        state.snapshot_stale = true;
        state.snapshot_stale_reason = stale_reason
            .unwrap_or("gateway returned stale snapshot fallback")
            .to_string();
        state.bridge_wired = false;
        state.live_confirmed = false;
        state.gateway.status = "STALE".to_string();
        state.gateway.connected = false;
    } else {
        state.snapshot_stale = false;
        state.snapshot_stale_reason.clear();
        if !state.unreconciled_commands.is_empty() {
            let reconciled = std::mem::take(&mut state.unreconciled_commands);
            state.pending_action = None;
            state.pending_since = None;
            state.action_note = Some(format!(
                "reconciled [{}] from authoritative gateway snapshot (session: {}) — review before retry",
                reconciled.join(", "),
                state.session.label(),
            ));
        }
        state.bridge_wired = state.remote_commands_allowed;
    }
}

/// Apply the role the gateway granted in `welcome`.
///
/// `trade` makes the trading controls live; `read` (or anything unexpected)
/// leaves them honestly inert. The gateway authorizes every command on its own
/// — this only decides what the UI offers, and a `read` credential still gets
/// a visible refusal rather than a silently dead button.
pub fn apply_role(state: &mut LiveState, role: &str) {
    state.remote_commands_allowed = role == vayren_remote_client::ROLE_TRADE;
    state.bridge_wired = state.remote_commands_allowed
        && state.unreconciled_commands.is_empty()
        && !state.snapshot_stale;
    state.action_note = if state.remote_commands_allowed {
        None
    } else {
        Some(
            "read-only credential — START/STOP execution controls are disabled on this link".into(),
        )
    };
}

/// One UI-thread arrival from the pump thread.
#[derive(Debug)]
pub enum RemoteUiUpdate {
    /// The role the gateway granted (`trade` / `read`). Drives whether the
    /// trading controls are live or honestly inert.
    Role {
        role: String,
    },
    /// Gateway instance identity from `welcome` / `pong` health metadata.
    WelcomeMeta {
        gateway_instance_id: String,
        gateway_pid: u64,
    },
    Snapshot {
        sections: serde_json::Value,
        resync: bool,
        stale: bool,
        stale_reason: Option<String>,
        snapshot_age_ms: Option<f64>,
    },
    StateUpdate {
        sections: serde_json::Value,
    },
    StreamEvent {
        name: String,
        payload: serde_json::Value,
    },
    Link {
        label: String,
        detail: String,
        reconnects: usize,
    },
    Heartbeat {
        rtt_ms: Option<f64>,
        timestamp: String,
    },
    /// The gateway accepted an async lifecycle command (immediate ack).
    /// Pending state is painted from this frame, before the backend build
    /// finishes, so START/STOP never looks like a dead click.
    CommandAccepted {
        action: String,
        payload: serde_json::Value,
    },
    /// One lifecycle progress stage for an accepted command.
    CommandProgress {
        action: String,
        payload: serde_json::Value,
    },
    /// The gateway answered a control command (`command_result`): `ok` plus
    /// the reason text when it was refused. This is what clears a pending
    /// START/STOP and paints the real outcome.
    CommandAck {
        action: String,
        ok: bool,
        detail: String,
        payload: serde_json::Value,
    },
    /// Socket dropped while commands were in flight — must reconcile via fresh snapshot.
    CommandUnknown {
        actions: Vec<String>,
    },
}

/// A control command the UI thread wants the pump thread to send. The pump
/// owns the socket, so intents cross as messages rather than direct calls.
#[derive(Debug, Clone)]
pub struct RemoteCommand {
    pub action: String,
    pub params: serde_json::Value,
}

/// Drain actions from a LiveState and immediately dispatch to the remote command channel.
pub fn dispatch_pending_actions(state: &mut LiveState, command_tx: &mpsc::Sender<RemoteCommand>) {
    for raw in state.drain_actions() {
        let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
            eprintln!("remote: ignoring malformed live action: {raw}");
            continue;
        };
        let action = value
            .get("action")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if action.is_empty() {
            continue;
        }
        let is_read_only = matches!(action.as_str(), "refresh" | "server_op" | "broker_status");
        if !state.unreconciled_commands.is_empty() && !is_read_only {
            state.action_note = Some(format!(
                "command outcome UNKNOWN ([{}]) — waiting for authoritative snapshot before sending '{action}'",
                state.unreconciled_commands.join(", ")
            ));
            continue;
        }
        let mut params = serde_json::Map::new();
        if let Some(map) = value.as_object() {
            for (key, val) in map {
                if key != "action" {
                    params.insert(key.clone(), val.clone());
                }
            }
        }
        if command_tx
            .send(RemoteCommand {
                action,
                params: serde_json::Value::Object(params),
            })
            .is_err()
        {
            eprintln!("remote: command channel closed — command not sent");
            state.action_note = Some("gateway link closed — command not sent".into());
        }
    }
}

struct ConnectSnapshot {
    client: RemoteClient,
    role: String,
    sections: serde_json::Value,
    stale: bool,
    stale_reason: Option<String>,
    snapshot_age_ms: Option<f64>,
}

fn initial_connect_detailed(url: &str) -> Result<ConnectSnapshot, String> {
    let token = resolve_remote_token().map_err(|err| format!("remote token: {err}"))?;
    let (mut client, welcome, snapshot) = RemoteClient::connect(url, &token, HANDSHAKE_TIMEOUT)
        .map_err(|err| match &err {
            ClientError::Protocol(pe) => format!("remote protocol [{}]: {}", pe.code, pe.detail),
            ClientError::Auth(msg) => format!("remote auth: {msg}"),
            other => format!("remote connect failed: {other}"),
        })?;
    drop(token);
    let role = match &welcome {
        ClientEvent::Welcome { role, .. } => role.clone(),
        other => return Err(format!("remote handshake: expected welcome, got {other:?}")),
    };
    let (sections, stale, stale_reason, snapshot_age_ms) = match &snapshot {
        ClientEvent::Snapshot {
            sections,
            stale,
            stale_reason,
            snapshot_age_ms,
            ..
        } => (
            sections.clone(),
            *stale,
            stale_reason.clone(),
            *snapshot_age_ms,
        ),
        other => {
            return Err(format!(
                "remote handshake: expected snapshot, got {other:?}"
            ))
        }
    };
    client
        .subscribe(&[], None)
        .map_err(|err| format!("remote subscribe failed: {err}"))?;
    Ok(ConnectSnapshot {
        client,
        role,
        sections,
        stale,
        stale_reason,
        snapshot_age_ms,
    })
}

/// Blocking initial connect: hello → welcome → snapshot → subscribe.
/// Resolves the token inside, drops it before returning, and never logs it.
/// Errors name the STAGE only, never the credential.
pub fn initial_connect(url: &str) -> Result<(RemoteClient, String, serde_json::Value), String> {
    let ok = initial_connect_detailed(url)?;
    Ok((ok.client, ok.role, ok.sections))
}

/// Pre-connect bootstrap for the packaged client: the window opens FIRST
/// (CONNECTING) and the credential is proven in the background.
///
/// Each attempt re-resolves the token (never retained, never logged) and runs
/// the deadline-bounded [`initial_connect`]. On success the first snapshot is
/// forwarded, the link is marked CONNECTED, and the live client is handed to
/// [`spawn_remote_pump`] — which owns all later reconnects and every command
/// send — before this thread exits. On failure the UI holds OFFLINE with the
/// enrollment or transport note while the loop retries with backoff, so a
/// credential provisioned after first launch (or a gateway restart) connects
/// with zero restart and zero manual step.
fn current_time_str() -> String {
    use std::time::{SystemTime, UNIX_EPOCH};
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let day_secs = (secs + 19800) % 86400; // IST: UTC + 5:30
    let h = day_secs / 3600;
    let m = (day_secs % 3600) / 60;
    let s = day_secs % 60;
    format!("{:02}:{:02}:{:02}", h, m, s)
}

pub fn spawn_remote_bootstrap(
    url: String,
    tx: mpsc::Sender<RemoteUiUpdate>,
    commands: mpsc::Receiver<RemoteCommand>,
) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut backoff = bootstrap_backoff();
        let mut reconnects: usize = 0;
        loop {
            let _ = tx.send(RemoteUiUpdate::Link {
                label: "AUTHENTICATING".to_string(),
                detail: "proving credential & awaiting initial snapshot...".to_string(),
                reconnects,
            });
            match initial_connect_detailed(&url) {
                Ok(opened) => {
                    let role = opened.role;
                    let stale = opened.stale;
                    let stale_reason = opened.stale_reason.clone();
                    let gw_instance_id = opened.client.gateway_instance_id().to_string();
                    let gw_pid = opened.client.gateway_pid();
                    let _ = tx.send(RemoteUiUpdate::Role { role: role.clone() });
                    let _ = tx.send(RemoteUiUpdate::WelcomeMeta {
                        gateway_instance_id: gw_instance_id,
                        gateway_pid: gw_pid,
                    });
                    let _ = tx.send(RemoteUiUpdate::Snapshot {
                        sections: opened.sections,
                        resync: false,
                        stale,
                        stale_reason: stale_reason.clone(),
                        snapshot_age_ms: opened.snapshot_age_ms,
                    });
                    let _ = tx.send(RemoteUiUpdate::Link {
                        label: if stale { "STALE" } else { "CONNECTED" }.to_string(),
                        detail: if stale {
                            stale_reason.unwrap_or_else(|| "gateway warm cache stale".to_string())
                        } else {
                            format!("role {role}")
                        },
                        reconnects,
                    });
                    let _ = tx.send(RemoteUiUpdate::Heartbeat {
                        rtt_ms: None,
                        timestamp: current_time_str(),
                    });
                    spawn_remote_pump(opened.client, url, tx, commands);
                    return;
                }
                Err(err) => {
                    reconnects += 1;
                    let wait = backoff.next_wait();
                    let (label, detail) = if err.starts_with("remote token:") {
                        ("OFFLINE", enrollment_note(Enrollment::Missing).to_string())
                    } else if err.contains("AUTH_FAILED") || err.starts_with("remote auth:") {
                        ("OFFLINE", enrollment_note(Enrollment::Rejected).to_string())
                    } else if err.starts_with("remote protocol [") {
                        ("ERROR", format!("{err} — retrying in {}s", wait.as_secs()))
                    } else {
                        (
                            "OFFLINE",
                            format!("transport down — retrying in {}s", wait.as_secs()),
                        )
                    };
                    let _ = tx.send(RemoteUiUpdate::Link {
                        label: label.to_string(),
                        detail,
                        reconnects,
                    });
                    std::thread::sleep(wait);
                }
            }
        }
    })
}

/// Own the connected client on a worker thread: pump arrivals to the UI,
/// send control commands the UI asked for, heartbeat on idle, verify pong +
/// snapshot freshness, and reconnect with `subscribe{last_seq}` on drops.
pub fn spawn_remote_pump(
    mut client: RemoteClient,
    url: String,
    tx: mpsc::Sender<RemoteUiUpdate>,
    commands: mpsc::Receiver<RemoteCommand>,
) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut backoff = Backoff::new(Duration::from_secs(1), Duration::from_secs(30));
        let mut reconnects: usize = 0;
        // Monotonic per-action counter: a retry reuses the SAME id (the
        // gateway replays its cached result) while a second click gets a new
        // one (it is a genuinely new intent).
        let mut request_seq: u64 = 0;
        let initial_stale = client.state() == vayren_remote_client::ConnectionState::Stale;
        let pump = |client: &mut RemoteClient,
                    tx: &mpsc::Sender<RemoteUiUpdate>,
                    commands: &mpsc::Receiver<RemoteCommand>,
                    request_seq: &mut u64,
                    reconnects: usize,
                    start_stale: bool|
         -> Vec<String> {
            let mut in_flight: std::collections::HashMap<String, String> =
                std::collections::HashMap::new();
            let mut last_ping: Option<std::time::Instant> = None;
            let mut last_outbound_ping = std::time::Instant::now();
            let mut last_fresh_snapshot = std::time::Instant::now();
            let mut reported_stale = start_stale;
            loop {
                // Drain queued commands before blocking on the socket: a START
                // pressed between two frames must not wait for the next one.
                while let Ok(command) = commands.try_recv() {
                    *request_seq += 1;
                    let request_id = format!("ui-{}", *request_seq);
                    if let Err(err) =
                        client.send_command(&command.action, command.params.clone(), &request_id)
                    {
                        let _ = tx.send(RemoteUiUpdate::CommandAck {
                            action: command.action.clone(),
                            ok: false,
                            detail: format!("send failed: {err}"),
                            payload: serde_json::Value::Null,
                        });
                    } else {
                        in_flight.insert(request_id, command.action.clone());
                    }
                }
                match client.next(PUMP_POLL_SLICE) {
                    Ok(ClientEvent::Snapshot {
                        sections,
                        resync,
                        stale,
                        stale_reason,
                        snapshot_age_ms,
                    }) => {
                        let reason_note = stale_reason
                            .clone()
                            .unwrap_or_else(|| "gateway returned stale snapshot".to_string());
                        let _ = tx.send(RemoteUiUpdate::Snapshot {
                            sections,
                            resync,
                            stale,
                            stale_reason,
                            snapshot_age_ms,
                        });
                        if stale {
                            if !reported_stale {
                                reported_stale = true;
                                let _ = tx.send(RemoteUiUpdate::Link {
                                    label: "STALE".to_string(),
                                    detail: reason_note,
                                    reconnects,
                                });
                            }
                        } else {
                            last_fresh_snapshot = std::time::Instant::now();
                            if reported_stale {
                                reported_stale = false;
                                let _ = tx.send(RemoteUiUpdate::Link {
                                    label: "CONNECTED".to_string(),
                                    detail: "authoritative snapshot synchronized".to_string(),
                                    reconnects,
                                });
                            }
                        }
                        let _ = tx.send(RemoteUiUpdate::Heartbeat {
                            rtt_ms: None,
                            timestamp: current_time_str(),
                        });
                    }
                    Ok(ClientEvent::StateUpdate { sections, .. }) => {
                        last_fresh_snapshot = std::time::Instant::now();
                        let _ = tx.send(RemoteUiUpdate::StateUpdate { sections });
                        if reported_stale {
                            reported_stale = false;
                            let _ = tx.send(RemoteUiUpdate::Link {
                                label: "CONNECTED".to_string(),
                                detail: "stream recovered".to_string(),
                                reconnects,
                            });
                        }
                        let _ = tx.send(RemoteUiUpdate::Heartbeat {
                            rtt_ms: None,
                            timestamp: current_time_str(),
                        });
                    }
                    Ok(ClientEvent::StreamEvent { name, payload, .. }) => {
                        let _ = tx.send(RemoteUiUpdate::StreamEvent { name, payload });
                    }
                    Ok(ClientEvent::Pong) => {
                        let rtt = last_ping
                            .take()
                            .map(|t0| t0.elapsed().as_secs_f64() * 1000.0);
                        let age_ms = client
                            .last_pong_health
                            .as_ref()
                            .and_then(|h| h.get("snapshot_age_ms"))
                            .and_then(|v| v.as_f64());
                        if let Some(age) = age_ms {
                            if age >= SERVER_SNAPSHOT_STALE_MS {
                                if !reported_stale {
                                    reported_stale = true;
                                    let _ = tx.send(RemoteUiUpdate::Link {
                                        label: "STALE".to_string(),
                                        detail: format!(
                                            "gateway snapshot aged {:.1}s",
                                            age / 1000.0
                                        ),
                                        reconnects,
                                    });
                                }
                            } else {
                                last_fresh_snapshot = std::time::Instant::now();
                                if reported_stale {
                                    reported_stale = false;
                                    let _ = tx.send(RemoteUiUpdate::Link {
                                        label: "CONNECTED".to_string(),
                                        detail: "fresh heartbeat verified".to_string(),
                                        reconnects,
                                    });
                                }
                            }
                        } else if !reported_stale
                            && last_fresh_snapshot.elapsed() >= SNAPSHOT_STALE_AFTER
                        {
                            reported_stale = true;
                            let _ = tx.send(RemoteUiUpdate::Link {
                                label: "STALE".to_string(),
                                detail: "no fresh snapshot within freshness window".to_string(),
                                reconnects,
                            });
                        }
                        let _ = tx.send(RemoteUiUpdate::WelcomeMeta {
                            gateway_instance_id: client.gateway_instance_id().to_string(),
                            gateway_pid: client.gateway_pid(),
                        });
                        let _ = tx.send(RemoteUiUpdate::Heartbeat {
                            rtt_ms: rtt,
                            timestamp: current_time_str(),
                        });
                    }
                    Ok(ClientEvent::CommandAccepted {
                        request_id,
                        payload,
                    }) => {
                        let action = payload
                            .get("action")
                            .and_then(|v| v.as_str())
                            .map(|s| s.to_string())
                            .or_else(|| {
                                request_id
                                    .as_deref()
                                    .and_then(|id| in_flight.get(id).cloned())
                            })
                            .unwrap_or_default();
                        let _ = tx.send(RemoteUiUpdate::CommandAccepted { action, payload });
                    }
                    Ok(ClientEvent::CommandProgress {
                        request_id,
                        payload,
                    }) => {
                        let action = payload
                            .get("action")
                            .and_then(|v| v.as_str())
                            .map(|s| s.to_string())
                            .or_else(|| {
                                request_id
                                    .as_deref()
                                    .and_then(|id| in_flight.get(id).cloned())
                            })
                            .unwrap_or_default();
                        let _ = tx.send(RemoteUiUpdate::CommandProgress { action, payload });
                    }
                    Ok(ClientEvent::CommandResult {
                        request_id,
                        payload,
                    }) => {
                        // The gateway's own verdict on a control command:
                        // `ok` false carries the refusal reasons, which is
                        // what clears the pending action honestly.
                        let req_action = request_id.as_deref().and_then(|id| in_flight.remove(id));
                        let action = payload
                            .get("action")
                            .and_then(|v| v.as_str())
                            .map(|s| s.to_string())
                            .or(req_action)
                            .unwrap_or_default();
                        let ok = payload.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
                        // The gateway's own verdict keys (`start_blockers` /
                        // `status_reason`); fall back through them in order so
                        // the operator sees the service's exact reason.
                        let detail = if ok {
                            String::new()
                        } else {
                            let explicit_detail =
                                payload.get("detail").and_then(|v| v.as_str()).unwrap_or("");
                            if !explicit_detail.is_empty() {
                                explicit_detail.to_string()
                            } else {
                                let reason = payload
                                    .get("status_reason")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                if !reason.is_empty() {
                                    reason
                                } else {
                                    let err =
                                        payload.get("error").and_then(|v| v.as_str()).unwrap_or("");
                                    if !err.is_empty() {
                                        err.to_string()
                                    } else {
                                        let join = |key: &str| {
                                            payload
                                                .get(key)
                                                .and_then(|v| v.as_array())
                                                .map(|list| {
                                                    list.iter()
                                                        .filter_map(|v| v.as_str())
                                                        .collect::<Vec<_>>()
                                                        .join("; ")
                                                })
                                                .unwrap_or_default()
                                        };
                                        let blockers = join("start_blockers");
                                        if !blockers.is_empty() {
                                            blockers
                                        } else {
                                            "refused by backend".to_string()
                                        }
                                    }
                                }
                            }
                        };
                        let _ = tx.send(RemoteUiUpdate::CommandAck {
                            action,
                            ok,
                            detail,
                            payload,
                        });
                    }
                    Ok(ClientEvent::GatewayError {
                        code,
                        detail,
                        request_id,
                    }) => {
                        // A per-command refusal (NOT_AUTHORIZED, UNKNOWN_COMMAND,
                        // COMMAND_REJECTED…) arrives as an error correlated by
                        // id. Surface it so the control stops looking pending.
                        let action = request_id
                            .as_deref()
                            .and_then(|id| in_flight.remove(id))
                            .unwrap_or_default();
                        let _ = tx.send(RemoteUiUpdate::CommandAck {
                            action,
                            ok: false,
                            detail: format!("{code}: {detail}"),
                            payload: serde_json::Value::Null,
                        });
                        if request_id.is_none() {
                            eprintln!("remote pump: gateway error [{code}]: {detail}");
                        }
                    }
                    Ok(ClientEvent::Closed) => break,
                    Ok(ClientEvent::Welcome { .. }) => {}
                    Err(ClientError::Timeout) => {
                        if last_ping.is_some_and(|sent| sent.elapsed() >= PONG_DEADLINE) {
                            eprintln!(
                                "remote pump: heartbeat pong deadline exceeded — reconnecting"
                            );
                            break;
                        }
                        if !reported_stale && last_fresh_snapshot.elapsed() >= SNAPSHOT_STALE_AFTER
                        {
                            reported_stale = true;
                            let _ = tx.send(RemoteUiUpdate::Link {
                                label: "STALE".to_string(),
                                detail: "snapshot freshness expired — awaiting gateway update"
                                    .to_string(),
                                reconnects,
                            });
                        }
                        if last_ping.is_none()
                            && last_outbound_ping.elapsed() >= PUMP_HEARTBEAT_INTERVAL
                        {
                            last_ping = Some(std::time::Instant::now());
                            last_outbound_ping = std::time::Instant::now();
                            if client.ping().is_err() {
                                break;
                            }
                        }
                    }
                    // A malformed frame is a per-message refusal, not a dead
                    // link — the contract test proves the stream survives it.
                    Err(ClientError::Protocol(err)) => {
                        eprintln!("remote pump: protocol refusal: {err}");
                    }
                    Err(_) => break,
                }
            }
            in_flight.into_values().collect()
        };
        let mut dropped_in_flight = pump(
            &mut client,
            &tx,
            &commands,
            &mut request_seq,
            reconnects,
            initial_stale,
        );
        // Reconnect loop: re-resolve the token per attempt (never retained),
        // resume from the last delivered seq, reconcile any unknown-outcome commands.
        loop {
            if !dropped_in_flight.is_empty() {
                let _ = tx.send(RemoteUiUpdate::CommandUnknown {
                    actions: std::mem::take(&mut dropped_in_flight),
                });
            }
            reconnects += 1;
            let wait = backoff.next_wait();
            let _ = tx.send(RemoteUiUpdate::Link {
                label: "RECONNECTING".to_string(),
                detail: format!("link lost — retrying in {}s", wait.as_secs()),
                reconnects,
            });
            std::thread::sleep(wait);
            let _ = tx.send(RemoteUiUpdate::Link {
                label: "AUTHENTICATING".to_string(),
                detail: "re-authenticating and awaiting fresh snapshot...".to_string(),
                reconnects,
            });
            let last_seq = client.last_seq;
            let token = match resolve_remote_token() {
                Ok(token) => token,
                Err(err) => {
                    eprintln!("remote pump: reconnect without token: {err}");
                    let _ = tx.send(RemoteUiUpdate::Link {
                        label: "OFFLINE".to_string(),
                        detail: enrollment_note(Enrollment::Missing).to_string(),
                        reconnects,
                    });
                    continue;
                }
            };
            match RemoteClient::connect(&url, &token, HANDSHAKE_TIMEOUT) {
                Ok(opened) => {
                    drop(token);
                    let (mut fresh, welcome, snapshot) = opened;
                    backoff.reset();
                    if fresh.subscribe(&[], last_seq).is_err() {
                        continue;
                    }
                    client = fresh;
                    let mut snap_stale = false;
                    let mut snap_reason: Option<String> = None;
                    if let ClientEvent::Snapshot {
                        sections,
                        resync,
                        stale,
                        stale_reason,
                        snapshot_age_ms,
                    } = snapshot
                    {
                        snap_stale = stale;
                        snap_reason = stale_reason.clone();
                        let _ = tx.send(RemoteUiUpdate::Snapshot {
                            sections,
                            resync,
                            stale,
                            stale_reason,
                            snapshot_age_ms,
                        });
                    }
                    let _ = tx.send(RemoteUiUpdate::Role {
                        role: match &welcome {
                            ClientEvent::Welcome { role, .. } => role.clone(),
                            _ => String::new(),
                        },
                    });
                    let _ = tx.send(RemoteUiUpdate::WelcomeMeta {
                        gateway_instance_id: client.gateway_instance_id().to_string(),
                        gateway_pid: client.gateway_pid(),
                    });
                    let _ = tx.send(RemoteUiUpdate::Link {
                        label: if snap_stale { "STALE" } else { "CONNECTED" }.to_string(),
                        detail: if snap_stale {
                            snap_reason.unwrap_or_else(|| "gateway warm cache stale".to_string())
                        } else {
                            "resumed".to_string()
                        },
                        reconnects,
                    });
                    let _ = tx.send(RemoteUiUpdate::Heartbeat {
                        rtt_ms: None,
                        timestamp: current_time_str(),
                    });
                    dropped_in_flight = pump(
                        &mut client,
                        &tx,
                        &commands,
                        &mut request_seq,
                        reconnects,
                        snap_stale,
                    );
                }
                Err(err) => {
                    drop(token);
                    eprintln!("remote pump: reconnect failed: {err}");
                    let (label, detail) = match &err {
                        ClientError::Auth(_) => {
                            ("OFFLINE", enrollment_note(Enrollment::Rejected).to_string())
                        }
                        ClientError::Protocol(pe) => {
                            ("ERROR", format!("[{}] {} — retrying", pe.code, pe.detail))
                        }
                        _ => ("RECONNECTING", format!("reconnect failed: {err}")),
                    };
                    let _ = tx.send(RemoteUiUpdate::Link {
                        label: label.to_string(),
                        detail,
                        reconnects,
                    });
                }
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn args(words: &[&str]) -> Vec<String> {
        words.iter().map(|w| w.to_string()).collect()
    }

    fn sections() -> serde_json::Value {
        json!({
            "broker": {"status": "DISCONNECTED", "name": "", "reason": "not started"},
            "market": {"status": "STREAMING", "feed": "live", "exchange": "NSE",
                "timeframe": "15m"},
            "order_stream": {"status": "CONNECTED", "detail": "broker order stream"},
            "strategy": {"status": "BLOCKED", "mode": "PAPER",
                "reason": "no strategy selected"},
            "risk": {"status": "NOT READY", "sizing_status": "BLOCKED",
                "sizing_reason": "no capital"},
            "capital": {"available": null, "effective": null, "max_risk": null,
                "broker_capital": null, "capital_source": "NOT REPORTED"},
            "orders": [], "positions": [], "fills": [],
            "stops": {"status": "NONE", "detail": "no open positions"},
            "reconciliation": {"status": "NOT REPORTED", "blocks_live": true},
            "system": {"execution_ready": false, "execution_reason": "",
                "kill_halted": false, "websocket": "CONNECTED"},
            "blockers": ["no strategy selected"],
            "gates": [],
            "as_of": "2026-10-06T00:00:00",
        })
    }

    #[test]
    fn remote_server_code_updated_is_translated_to_live_state() {
        let mut s = sections();
        s["server_code"] = json!({
            "status": "SERVER CODE: UPDATED",
            "updated": true,
            "github_sha": "4cdf067585283271fcd4d900aa85752b300ac25f",
            "deployed_sha": "4cdf067585283271fcd4d900aa85752b300ac25f",
            "running_sha": "4cdf067585283271fcd4d900aa85752b300ac25f",
        });
        let mut state = LiveState::default();
        apply_remote_sections(&mut state, &s, false);
        assert_eq!(state.server_code_status, "SERVER CODE: UPDATED");
    }

    #[test]
    fn remote_server_code_not_updated_when_running_process_differs() {
        let mut s = sections();
        s["server_code"] = json!({
            "status": "SERVER CODE: NOT UPDATED",
            "updated": false,
            "github_sha": "4cdf067585283271fcd4d900aa85752b300ac25f",
            "deployed_sha": "4cdf067585283271fcd4d900aa85752b300ac25f",
            "running_sha": "9c886bd000000000000000000000000000000000",
        });
        let mut state = LiveState::default();
        apply_remote_sections(&mut state, &s, false);
        assert_eq!(state.server_code_status, "SERVER CODE: NOT UPDATED");
    }

    #[test]
    fn reconciliation_detail_is_carried_to_the_live_panel() {
        // The venue's own reason must reach the UI: the panel shows WHY the
        // reconciliation is in its state, not only a status word.
        let mut sections = sections();
        sections["reconciliation"] = json!({
            "status": "REQUIRED",
            "detail": "reconcile transport error: rate limited by venue (HTTP 429)",
            "blocks_live": true
        });
        let mut state = LiveState::default();
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.reconciliation.status, "REQUIRED");
        assert_eq!(
            state.reconciliation.reason,
            "reconcile transport error: rate limited by venue (HTTP 429)"
        );
        assert!(state.reconciliation.blocks_live);
    }

    #[test]
    fn remote_ui_flag_parses_forms_and_defaults() {
        assert_eq!(
            remote_ui_url_from_argv(&args(&["--remote-ui", "wss://h/vayren/v1"])).as_deref(),
            Some("wss://h/vayren/v1")
        );
        assert_eq!(
            remote_ui_url_from_argv(&args(&["--remote-ui=wss://h/vayren/v1"])).as_deref(),
            Some("wss://h/vayren/v1")
        );
        assert_eq!(remote_ui_url_from_argv(&args(&["--data-dir", "x"])), None);
        // Bare flag falls back to env/default, never to empty.
        let bare = remote_ui_url_from_argv(&args(&["--remote-ui"])).expect("bare flag");
        assert!(!bare.trim().is_empty());
        assert!(bare.starts_with("ws"));
    }

    #[test]
    fn snapshot_maps_server_facts_and_stays_read_only() {
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &sections(), false);
        assert_eq!(state.broker.status, "DISCONNECTED");
        assert_eq!(state.broker.connected, Some(false));
        assert_eq!(state.mode, vayren_domain::live::ExecMode::Backtest);
        // BLOCKED strategy ⇒ stopped session with the backend reason kept.
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Stopped);
        assert_eq!(state.status_reason, "no strategy selected");
        // No role granted yet ⇒ every control stays honestly inert.
        assert!(!state.remote_commands_allowed);
        assert!(!state.bridge_wired);
        assert!(!state.can_start());
        assert!(!state.start_clickable());
        assert_eq!(
            state.backend_start_blockers.as_deref(),
            Some(&["no strategy selected".to_string()][..])
        );
        // Unreported capital fails closed, never assumed.
        assert!(!state.has_valid_capital());
        assert_eq!(state.risk_status, RiskStatus::NotReady);
        // Order stream + SL protection arrive as first-class facts.
        assert!(state
            .gates
            .iter()
            .any(|g| g.name == ORDER_STREAM_GATE && g.status == GateStatus::Ready));
        assert!(state
            .risk_lines
            .iter()
            .any(|(name, _)| name == STOP_PROTECTION_LINE));
        // Market + feed + kill switch map through.
        assert_eq!(state.market_data.status, "STREAMING");
        assert_eq!(state.feed_kind, "live");
        assert!(!state.kill_halted);
        assert_eq!(state.websocket.status, "CONNECTED");
    }

    #[test]
    fn a_dropped_link_fails_the_controls_closed_and_clears_pending() {
        let mut state = init_remote_state();
        apply_role(&mut state, "trade");
        let mut sec = sections();
        sec["blockers"] = json!([]);
        apply_remote_sections(&mut state, &sec, false);
        assert!(state.bridge_wired);
        state.start();
        assert_eq!(state.pending_action.as_deref(), Some("start"));
        // Link drops mid-request: the command cannot be delivered.
        mark_link(&mut state, "RECONNECTING", "link lost", 1);
        assert!(!state.bridge_wired, "a dead link must not offer START");
        assert!(!state.start_clickable());
        assert!(
            state.pending_action.is_none(),
            "an undelivered request must not strand STARTING…"
        );
        assert!(state.action_note.is_some());
        // Reconnect restores command capability without a new role.
        mark_link(&mut state, "CONNECTED", "resumed", 1);
        assert!(state.bridge_wired);
    }

    #[test]
    fn unknown_sections_leave_state_untouched() {
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &sections(), false);
        let before = state.clone();
        apply_remote_sections(&mut state, &json!({}), false);
        assert_eq!(state, before);
    }

    #[test]
    fn remote_sections_never_synthesize_a_timeframe_ladder() {
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &sections(), false);
        assert!(
            state.timeframes.is_empty(),
            "the gateway did not state a ladder — none may be invented"
        );
        assert_eq!(
            state.selected_timeframe(),
            None,
            "a selected value outside the (absent) ladder cannot be selected"
        );

        let mut live = sections();
        live["available_timeframes"] = json!(["30m", "1h"]);
        live["selected_timeframe"] = json!("30m");
        apply_remote_sections(&mut state, &live, false);
        assert_eq!(state.timeframes, vec!["30m".to_string(), "1h".to_string()]);
        assert_eq!(state.selected_timeframe(), Some("30m"));
    }

    #[test]
    fn remote_sections_never_fabricate_a_strategy_list() {
        let mut state = init_remote_state();
        assert!(
            state.strategies.is_empty(),
            "a pre-snapshot state must not claim strategies exist"
        );
        apply_remote_sections(&mut state, &sections(), false);
        assert!(
            state.strategies.is_empty(),
            "the gateway stated no strategy list — none may be invented"
        );

        let mut live = sections();
        live["available_strategies"] = json!(["OBR C1C4", "SMA Crossover"]);
        apply_remote_sections(&mut state, &live, false);
        assert_eq!(
            state.strategies,
            vec!["OBR C1C4".to_string(), "SMA Crossover".to_string()],
            "server values are authoritative and shown verbatim"
        );

        // An explicitly empty list means "the server registered none": it
        // replaces the previous server-stated list instead of keeping it.
        let mut none = sections();
        none["available_strategies"] = json!([]);
        apply_remote_sections(&mut state, &none, false);
        assert!(
            state.strategies.is_empty(),
            "an explicit empty list must clear the picker"
        );
    }

    #[test]
    fn running_session_maps_without_enabling_controls() {
        let mut state = init_remote_state();
        let mut live = sections();
        live["strategy"] = json!({"status": "RUNNING", "mode": "LIVE", "reason": ""});
        live["broker"] = json!({"status": "CONNECTED", "name": "FYERS", "reason": ""});
        apply_remote_sections(&mut state, &live, false);
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Running);
        assert_eq!(state.broker.connected, Some(true));
        // Without a granted role the controls stay inert even while RUNNING.
        assert!(!state.bridge_wired);
        assert!(!state.can_start());
    }

    #[test]
    fn running_live_session_with_recorded_consent_filters_stale_start_consent_blocker() {
        let mut state = init_remote_state();
        apply_role(&mut state, "trade");

        // 1. Pre-START: the backend reason names the consent gate, so the
        // client stores it beside the blocker list.
        let stopped_before = json!({
            "strategy": {
                "status": "BLOCKED",
                "mode": "LIVE",
                "id": "OBR C1C4",
                "name": "OBR C1C4",
                "reason": "live confirmation required (explicit operator consent)"
            },
            "broker_session": {"live_armed": false},
            "blockers": ["live confirmation required (explicit operator consent)"]
        });
        apply_remote_sections(&mut state, &stopped_before, false);
        assert_eq!(
            state.status_reason,
            "live confirmation required (explicit operator consent)"
        );
        let stopped_view = vayren_domain::live::project(&state);
        assert_eq!(
            stopped_view.setup.blockers,
            vec!["live confirmation required (explicit operator consent)".to_string()]
        );

        // 2. START is confirmed and the backend is RUNNING with recorded
        // arming. The empty backend reason must CLEAR the stale pre-START
        // reason; RUNNING + consent is authoritative, so the obsolete blocker
        // must not survive into the running readiness display.
        let running = json!({
            "strategy": {
                "status": "RUNNING",
                "mode": "LIVE",
                "id": "OBR C1C4",
                "name": "OBR C1C4",
                "reason": ""
            },
            "broker_session": {"live_armed": true},
            "worker": {"status": "RUNNING", "running": true},
            "blockers": []
        });
        apply_remote_sections(&mut state, &running, false);
        assert!(
            state.status_reason.is_empty(),
            "an explicit empty backend reason must clear the stale START reason"
        );
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Running);
        assert!(
            state.live_confirmed,
            "recorded backend consent must synchronize live_confirmed"
        );
        assert!(
            state.start_blockers().is_empty(),
            "RUNNING must filter the stale START-time consent blocker"
        );
        let view = vayren_domain::live::project(&state);
        assert!(view.setup.blockers.is_empty());
        assert!(view.setup.can_stop);
        assert!(!view.setup.needs_live_confirm);

        // STOP resets consent; the next START must explicitly confirm again.
        let stopped = json!({
            "strategy": {"status": "STOPPED", "mode": "LIVE", "reason": ""},
            "broker_session": {"live_armed": false},
            "blockers": ["live confirmation required (explicit operator consent)"]
        });
        apply_remote_sections(&mut state, &stopped, false);
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Stopped);
        assert!(!state.live_confirmed);
        assert_eq!(
            state.start_blockers(),
            vec!["live confirmation required (explicit operator consent)".to_string()]
        );
        let stopped_view = vayren_domain::live::project(&state);
        assert_eq!(
            stopped_view.setup.blockers,
            vec!["live confirmation required (explicit operator consent)".to_string()]
        );
        assert!(stopped_view.setup.needs_live_confirm);
    }

    #[test]
    fn remote_blocked_backend_running_stays_running_not_stopped() {
        // Gateway BLOCKED is ambiguous: a RUNNING backend whose
        // reconciliation blocks live and a STOPPED backend carrying
        // blockers both arrive as BLOCKED. worker.status carries the raw
        // backend session_status, so a live engine must keep painting
        // RUNNING (its blockers still gate execution) — never STOPPED.
        let mut state = init_remote_state();
        let sections = json!({
            "strategy": {"status": "BLOCKED", "mode": "LIVE", "id": "OBR C1C4", "reason": "reconciliation blocks live"},
            "worker": {"status": "RUNNING", "running": false, "alive": true},
            "broker_session": {"live_armed": true},
            "reconciliation": {"status": "REQUIRED", "blocks_live": true, "detail": "NSE:SCI: candle interval alignment failed"},
            "blockers": []
        });
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Running);
        assert!(
            state
                .start_blockers()
                .iter()
                .any(|b| b.contains("reconciliation blocks live")),
            "the recon blocker must stay visible: {:?}",
            state.start_blockers()
        );
        let view = vayren_domain::live::project(&state);
        assert_eq!(view.setup.session_label, "● RUNNING");
        assert!(
            view.setup
                .blockers_line
                .contains("reconciliation blocks live"),
            "banner line must carry the blocker: {:?}",
            view.setup.blockers_line
        );

        // The same BLOCKED verdict with a stopped backend stays STOPPED.
        let stopped = json!({
            "strategy": {"status": "BLOCKED", "mode": "LIVE", "id": "OBR C1C4", "reason": "live confirmation required (explicit operator consent)"},
            "worker": {"status": "STOPPED", "running": false, "alive": false},
            "broker_session": {"live_armed": false},
            "blockers": ["live confirmation required (explicit operator consent)"]
        });
        apply_remote_sections(&mut state, &stopped, false);
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Stopped);
    }

    #[test]
    fn remote_worker_timing_feeds_the_engine_uptime_timer() {
        let mut state = init_remote_state();
        let sections = json!({
            "strategy": {"status": "RUNNING", "mode": "PAPER", "id": "OBR", "name": "OBR"},
            "worker": {
                "status": "RUNNING",
                "running": true,
                "uptime_seconds": 755,
                "started_at": "2026-10-13T10:25:33+05:30",
                "stopped_at": "",
                "start_epoch": 1760415933.0_f64
            }
        });
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.session, vayren_domain::live::SessionStatus::Running);
        assert_eq!(state.start_epoch_secs, Some(1760415933.0));
        assert_eq!(state.started_at, "2026-10-13T10:25:33+05:30");
        assert_eq!(state.session_duration, "00:12:35");
        let view = vayren_domain::live::project(&state);
        assert!(view.active_strat.engine_running);
        assert!(
            !view.active_strat.engine_clock.is_empty(),
            "the timer must have an uptime once the epoch arrives"
        );
    }

    #[test]
    fn remote_worker_without_epoch_never_invents_one() {
        let mut state = init_remote_state();
        apply_remote_sections(
            &mut state,
            &json!({"worker": {"status": "RUNNING", "running": true, "start_epoch": 0.0_f64}}),
            false,
        );
        assert!(
            state.start_epoch_secs.is_none(),
            "zero epoch must not be accepted"
        );

        // A stopped worker still reports the run's final duration from the
        // backend's own uptime count — and still no invented epoch.
        apply_remote_sections(
            &mut state,
            &json!({"worker": {"status": "STOPPED", "running": false,
                               "uptime_seconds": 120, "start_epoch": null}}),
            false,
        );
        assert!(state.start_epoch_secs.is_none());
        assert_eq!(state.session_duration, "00:02:00");
    }

    #[test]
    fn a_trade_role_makes_the_controls_live_and_a_read_role_does_not() {
        // THE regression: the packaged remote client used to force
        // `bridge_wired = false`, which made `can_start()` permanently false,
        // which disabled the START button — so the control could never be
        // pressed and never reported why. Authority now comes from the
        // gateway's own granted role.
        let mut state = init_remote_state();
        apply_role(&mut state, "trade");
        assert!(state.remote_commands_allowed);
        assert!(state.bridge_wired);

        let mut read_only = init_remote_state();
        apply_role(&mut read_only, "read");
        assert!(!read_only.remote_commands_allowed);
        assert!(
            !read_only.bridge_wired,
            "a read credential must leave trading controls inert"
        );
        assert!(
            read_only.action_note.is_some(),
            "read-only must explain itself instead of looking broken"
        );

        // An unknown/absent role fails closed.
        let mut unknown = init_remote_state();
        apply_role(&mut unknown, "");
        assert!(!unknown.bridge_wired);
    }

    #[test]
    fn granted_role_survives_later_snapshots() {
        let mut state = init_remote_state();
        apply_role(&mut state, "trade");
        apply_remote_sections(&mut state, &sections(), false);
        assert!(
            state.bridge_wired,
            "a later snapshot must not revoke the granted role"
        );
        // …and readiness stays fail-closed on the backend's own verdict.
        assert!(!state.can_start(), "backend still reports blockers");
        assert!(
            state.start_clickable(),
            "the operator can press and get the exact reason"
        );
    }

    #[test]
    fn resync_replaces_tables_and_clears_the_gappy_tail() {
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &sections(), false);
        push_remote_event(&mut state, "FILL", &json!({"detail": "FILLED 1 @ 100"}));
        assert_eq!(state.events.len(), 1);
        apply_remote_sections(&mut state, &sections(), true);
        assert!(state.events.is_empty());
    }

    #[test]
    fn event_tail_is_bounded_and_oldest_first_out() {
        let mut state = init_remote_state();
        for seq in 0..(REMOTE_EVENT_CAP + 40) {
            push_remote_event(
                &mut state,
                "MARKET_TICK",
                &json!({"detail": format!("tick {seq}")}),
            );
        }
        assert_eq!(state.events.len(), REMOTE_EVENT_CAP);
        assert!(state
            .events
            .first()
            .expect("tail")
            .event
            .contains("tick 40"));
        assert!(state.events.iter().all(|e| e.category == "MARKET_TICK"));
    }

    #[test]
    fn pre_snapshot_state_claims_no_link_or_funds() {
        let state = init_remote_state();
        assert!(!state.bridge_wired);
        assert!(!state.has_valid_capital());
        assert_eq!(state.risk_status, RiskStatus::NotReady);
        assert_eq!(state.websocket.status, "CONNECTING");
        assert_eq!(state.market_data.status, "CONNECTING");
        assert_eq!(state.broker.connected, None);
        // START is inert with honest feedback, queuing nothing.
        let mut state = state;
        state.start();
        assert!(state.host_actions.is_empty());
        assert_eq!(
            state.action_note.as_deref(),
            Some("No execution backend attached.")
        );
    }

    #[test]
    fn link_notes_track_reconnects_without_touching_server_facts() {
        let mut state = init_remote_state();
        mark_link(&mut state, "RECONNECTING", "link lost — retrying in 2s", 3);
        assert_eq!(state.websocket.status, "RECONNECTING");
        assert_eq!(state.websocket.reconnect_count, 3);
        assert!(state.websocket.last_error.contains("retrying"));
        // Server snapshot lands: facts own the status from here on.
        apply_remote_sections(&mut state, &sections(), false);
        mark_link(&mut state, "RECONNECTING", "link lost — retrying in 4s", 4);
        assert_eq!(state.websocket.status, "CONNECTED");
        assert_eq!(state.websocket.reconnect_count, 4);
    }

    #[test]
    fn bootstrap_labels_walk_connecting_to_offline_without_server_facts() {
        let mut state = init_remote_state();
        assert_eq!(state.websocket.status, "CONNECTING");
        mark_link(&mut state, "AUTHENTICATING", "proving credential...", 0);
        assert_eq!(state.websocket.status, "AUTHENTICATING");
        assert!(state.websocket.last_error.contains("proving"));
        // No credential in the store: OFFLINE carries the one-time setup note.
        mark_link(
            &mut state,
            "OFFLINE",
            enrollment_note(Enrollment::Missing),
            1,
        );
        assert_eq!(state.websocket.status, "OFFLINE");
        assert_eq!(state.websocket.reconnect_count, 1);
        assert!(state.websocket.last_error.contains("vayren-remote"));
        // Labels never arm controls or invent funds.
        assert!(!state.bridge_wired);
        assert!(!state.has_valid_capital());
    }

    #[test]
    fn quotes_pnl_and_symbols_translate_to_model() {
        let mut state = init_remote_state();
        let payload = json!({
            "broker": {"name": "FYERS", "status": "CONNECTED"},
            "capital": {"capital_source": "broker", "broker_capital": 500000.0, "available": 500000.0},
            "quotes": [
                {
                    "symbol": "NSE:KAYNES",
                    "ltp": 4500.0,
                    "change_pct": 2.5,
                    "entry_price": 4450.0,
                    "stop_price": 4400.0,
                    "quantity": 10.0,
                    "planned_risk": 500.0
                }
            ],
            "pnl": {
                "realized": 1200.0,
                "unrealized": 300.0,
                "exposure": 45000.0,
                "orders": 2,
                "fills": 1,
                "wins": 1,
                "losses": 0
            },
            "available_strategies": ["OBR C1C4"],
            "available_symbols": ["NSE:KAYNES", "NSE:DREDGECORP"]
        });
        apply_remote_sections(&mut state, &payload, false);
        assert_eq!(state.watchlist_rows.len(), 1);
        assert_eq!(state.watchlist_rows[0].symbol, "NSE:KAYNES");
        assert_eq!(state.watchlist_rows[0].ltp, Some(4500.0));
        assert_eq!(state.pnl.realized, Some(1200.0));
        assert_eq!(state.pnl.unrealized, Some(300.0));
        assert_eq!(state.strategies, vec!["OBR C1C4".to_string()]);
        assert_eq!(state.symbols.len(), 2);
    }

    #[test]
    fn gateway_facts_track_remote_connection_lifecycle() {
        let mut state = init_remote_state();
        assert_eq!(state.gateway.status, "CONNECTING");
        assert!(!state.gateway.connected);
        assert_eq!(state.gateway.last_error, "dialling private gateway…");

        // Authenticating
        mark_link(&mut state, "AUTHENTICATING", "proving credential...", 0);
        assert_eq!(state.gateway.status, "AUTHENTICATING");
        assert!(!state.gateway.connected);

        // Connected
        mark_link(&mut state, "CONNECTED", "role client", 0);
        assert_eq!(state.gateway.status, "CONNECTED");
        assert!(state.gateway.connected);
        assert!(state.gateway.last_error.is_empty());

        // Snapshot arrives
        apply_remote_sections(&mut state, &sections(), false);
        assert_eq!(state.gateway.status, "CONNECTED");
        assert!(state.gateway.connected);

        // Reconnecting
        mark_link(&mut state, "RECONNECTING", "link lost — retrying in 2s", 1);
        assert_eq!(state.gateway.status, "RECONNECTING");
        assert!(!state.gateway.connected);
        assert_eq!(state.gateway.reconnect_count, 1);
        assert_eq!(state.gateway.last_error, "link lost — retrying in 2s");
    }

    #[test]
    fn remote_mode_fails_closed_without_silent_local_fallback() {
        let mut state = init_remote_state();

        // 1. Missing credential: held OFFLINE with enrollment guidance, never falling back to local
        mark_link(
            &mut state,
            "OFFLINE",
            enrollment_note(Enrollment::Missing),
            1,
        );
        assert_eq!(state.gateway.status, "OFFLINE");
        assert!(!state.gateway.connected);
        assert!(
            !state.bridge_wired,
            "no proven credential means no command capability"
        );
        assert!(
            !state.can_start(),
            "START must remain blocked without a proven credential"
        );
        assert!(
            !state.start_clickable(),
            "and must not offer a click that could never be delivered"
        );

        // 2. Transport down / gateway failure: held OFFLINE with retry timetable
        mark_link(&mut state, "OFFLINE", "transport down — retrying in 4s", 2);
        assert_eq!(state.gateway.status, "OFFLINE");
        assert_eq!(state.gateway.reconnect_count, 2);
        assert!(!state.gateway.connected);
        assert!(
            !state.bridge_wired,
            "a dropped link cannot deliver a command"
        );

        // 3. User attempts start while offline: rejected with honest notice, never executes locally
        state.start();
        assert!(
            state.host_actions.is_empty(),
            "No host actions queued while offline"
        );
        assert_eq!(
            state.action_note.as_deref(),
            Some("No execution backend attached.")
        );
    }

    fn authoritative_sections() -> serde_json::Value {
        json!({
            "broker": {"status": "CONNECTED", "name": "Fyers",
                "reason": "session expired — invalid token", "connected": true,
                "account_id": "", "last_sync": ""},
            "broker_session": {"broker_id": "fyers", "state": "LOGIN_REQUIRED",
                "reason": "session expired — invalid token",
                "next_action": "Complete FYERS login from SYSTEM → BROKERS",
                "account_id": "", "version": 7},
            "brokers": [{"id": "fyers", "name": "Fyers", "display_name": "FYERS",
                "configured": true,
                "credential_schema": [
                    {"key": "app_id", "label": "App ID", "secret": false, "required": true},
                    {"key": "secret", "label": "Secret", "secret": true, "required": true}
                ],
                "session": {"broker_id": "fyers", "state": "LOGIN_REQUIRED", "version": 7}}],
        })
    }

    #[test]
    fn authority_prefers_top_level_session_over_legacy_flag() {
        // The reported split: legacy says connected=true while the unified
        // session says expired. Both screens must read the session.
        let auth = authoritative_broker(&authoritative_sections()).expect("authority");
        assert_eq!(auth.broker_id, "fyers");
        assert_eq!(auth.display_name, "FYERS");
        let verdict = session_verdict(&auth);
        assert!(!verdict.connected);
        assert!(!verdict.failed);
        assert_eq!(verdict.pill_label, "Login Required");
        // The real failure is the headline; the generic next action is the
        // description. Previously the panel replaced the reason with
        // "Review error and RETRY", hiding the actual HTTP 429.
        assert_eq!(verdict.status_message, "session expired — invalid token");
        assert_eq!(
            verdict.description,
            "Complete FYERS login from SYSTEM → BROKERS"
        );
    }

    #[test]
    fn broker_connected_follows_the_authoritative_session() {
        let mut sections = authoritative_sections();
        assert!(
            !broker_connected(&sections),
            "LOGIN_REQUIRED is not connected"
        );
        sections["broker_session"]["state"] = json!("CONNECTED");
        assert!(broker_connected(&sections));
        sections["broker_session"]["state"] = json!("DEGRADED");
        assert!(broker_connected(&sections));
        sections["broker_session"]["state"] = json!("ERROR");
        assert!(!broker_connected(&sections));
    }

    #[test]
    fn authority_falls_back_to_matching_row_session() {
        let mut sections = authoritative_sections();
        sections.as_object_mut().unwrap().remove("broker_session");
        let auth = authoritative_broker(&sections).expect("row authority");
        assert_eq!(auth.broker_id, "fyers");
        assert_eq!(
            auth.field_keys,
            vec!["app_id".to_string(), "secret".to_string()]
        );
        assert_eq!(auth.field_secret, vec![false, true]);
        assert!(auth.fields_configured);
        assert_eq!(session_verdict(&auth).pill_label, "Login Required");
    }

    #[test]
    fn authority_absent_without_any_session() {
        assert!(authoritative_broker(&sections()).is_none());
    }

    #[test]
    fn verdict_covers_the_session_vocabulary() {
        let base = authoritative_broker(&authoritative_sections()).expect("authority");
        let with_state = |state: &str| {
            let mut auth = base.clone();
            auth.session["state"] = serde_json::Value::String(state.to_string());
            session_verdict(&auth)
        };
        let connected = with_state("CONNECTED");
        assert!(connected.connected && !connected.failed);
        assert_eq!(connected.pill_label, "Connected");
        let degraded = with_state("DEGRADED");
        assert!(degraded.connected && !degraded.failed);
        for s in ["CHECKING", "CONNECTING", "VERIFYING", "RECONNECTING"] {
            let v = with_state(s);
            assert!(!v.connected && !v.failed && v.in_progress, "{s}");
            assert_eq!(v.pill_label, "Connecting…");
        }
        let limited = with_state("RATE_LIMITED");
        assert!(!limited.connected && limited.failed && !limited.in_progress);
        assert_eq!(limited.pill_label, "Rate Limited");
        let expired = with_state("LOGIN_REQUIRED");
        assert!(!expired.connected && !expired.failed);
        let down = with_state("DISCONNECTED");
        assert!(!down.connected && !down.failed);
        assert_eq!(down.pill_label, "Not Connected");
        let broken = with_state("ERROR");
        assert!(!broken.connected && broken.failed);
        assert_eq!(broken.pill_label, "Connection Failed");
        let unknown = with_state("UNKNOWN");
        assert!(!unknown.connected && unknown.failed);
    }

    #[test]
    fn rate_limited_verdict_shows_the_countdown() {
        let base = authoritative_broker(&authoritative_sections()).expect("authority");
        let mut auth = base;
        auth.session["state"] = json!("RATE_LIMITED");
        auth.session["reason"] = json!("FYERS login failed: rate limited by venue (HTTP 429)");
        auth.session["retry_after_s"] = json!(12.0);
        let verdict = session_verdict(&auth);
        assert!(verdict.failed);
        assert_eq!(verdict.pill_label, "Rate Limited");
        assert!(verdict.status_message.contains("429"));
        assert!(verdict.status_message.contains("12s"));
    }

    #[test]
    fn rate_limit_cooldown_escalates_and_resets() {
        let mut form = RemoteBrokerForm::default();
        let session = json!({
            "broker_id": "fyers",
            "state": "RATE_LIMITED",
            "reason": "FYERS login failed: rate limited by venue (HTTP 429, retry in 5s)",
            "last_error": "FYERS login failed: rate limited by venue (HTTP 429, retry in 5s)",
            "last_error_kind": "RATE_LIMITED",
            "retry_after_s": 5.0,
            "version": 7,
        });
        let first = form.observe_session(&session);
        assert!((4..=5).contains(&first), "first cooldown was {first}s");
        let deadline = form.retry_until;
        // The same session version must not slide the deadline forwards.
        let again = form.observe_session(&session);
        assert_eq!(form.retry_until, deadline);
        assert!(again <= first);
        // A new rate-limited attempt escalates (5s → 10s).
        let mut next = session.clone();
        next["version"] = json!(9);
        let escalated = form.observe_session(&next);
        assert!((9..=10).contains(&escalated), "escalated to {escalated}s");
        // A verified session clears the guard immediately.
        assert_eq!(
            form.observe_session(&json!({"state": "CONNECTED", "version": 10})),
            0
        );
        assert!(form.retry_until.is_none());
        assert_eq!(form.rate_limit_streak, 0);
    }

    #[test]
    fn older_gateway_429_evidence_also_arms_the_client_cooldown() {
        let mut form = RemoteBrokerForm::default();
        // The deployed gateway reports the 429 as LOGIN_REQUIRED with only
        // last_error_kind/last_error evidence and no retry_after_s.
        let session = json!({
            "broker_id": "fyers",
            "state": "LOGIN_REQUIRED",
            "last_error": "FYERS login failed: rate limited by venue (HTTP 429, retry in 5s)",
            "last_error_kind": "RATE_LIMITED",
            "version": 7,
        });
        assert!((4..=5).contains(&form.observe_session(&session)));
        assert!(form.retry_until.is_some());
        // An in-progress attempt keeps the remaining time but never re-arms.
        let deadline = form.retry_until;
        let connecting = json!({"state": "AUTHENTICATING", "version": 8});
        form.observe_session(&connecting);
        assert_eq!(form.retry_until, deadline);
    }

    #[test]
    fn live_translation_follows_the_authoritative_session() {
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &authoritative_sections(), false);
        // Legacy flag claims connected=true; the session overrules it.
        assert_eq!(state.broker.connected, Some(false));
        assert_eq!(state.broker.status, "LOGIN_REQUIRED");
        assert!(state.broker.reason.contains("session expired"));
    }

    #[test]
    fn zip_credentials_skips_blanks_and_vault_sentinels() {
        let keys = [
            "app_id".to_string(),
            "secret".to_string(),
            "pin".to_string(),
        ];
        let values = vec!["APP1".to_string(), "••••••••".to_string(), "".to_string()];
        let zipped = zip_broker_credentials(&keys, &values);
        assert_eq!(zipped, json!({"app_id": "APP1"}));
        let empty =
            zip_broker_credentials(&keys, &["".to_string(), "".to_string(), "".to_string()]);
        assert_eq!(empty, json!({}));
    }

    #[test]
    fn system_and_live_agree_on_the_reported_mismatch_shape() {
        // Exact shape from the field report: the legacy section claims
        // connected/CONNECTED while the unified session says the saved
        // token is expired. Both screens must refuse success AND agree
        // with each other — never SYSTEM green beside LIVE red.
        let sections = json!({
            "broker": {"status": "CONNECTED", "name": "Fyers",
                "reason": "session expired — invalid token", "connected": true,
                "account_id": "AB12", "last_sync": ""},
            "broker_session": {"broker_id": "fyers", "state": "LOGIN_REQUIRED",
                "auth_valid": false,
                "reason": "session expired — invalid token",
                "next_action": "Complete FYERS login from SYSTEM → BROKERS",
                "account_id": "", "version": 7},
            "brokers": [{"id": "fyers", "name": "Fyers", "display_name": "FYERS",
                "connected": true, "configured": true, "credential_schema": [],
                "session": {"broker_id": "fyers", "state": "LOGIN_REQUIRED",
                    "auth_valid": false, "version": 7}}],
        });
        let auth = authoritative_broker(&sections).expect("authority");
        let verdict = session_verdict(&auth);
        assert!(!verdict.connected, "SYSTEM must not show success");
        assert_eq!(verdict.pill_label, "Login Required");
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(
            state.broker.connected,
            Some(false),
            "LIVE must not show success"
        );
        assert_eq!(state.broker.status, "LOGIN_REQUIRED");
        assert_eq!(
            state.broker.connected,
            Some(verdict.connected),
            "SYSTEM and LIVE must agree with each other"
        );
    }

    #[test]
    fn capital_mapping_preserves_zero_available_margin_and_broker_source() {
        let mut sections = sections();
        sections.as_object_mut().unwrap().insert(
            "capital".to_string(),
            json!({
                "source": "broker",
                "broker_name": "FYERS",
                "broker_capital": 0.0,
                "available_margin": 0.0,
                "used_margin": 0.0,
                "status": "CONNECTED",
                "label": "Available margin",
                "last_updated": "21:00:00",
            }),
        );
        let mut state = init_remote_state();
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.capital.source, "broker");
        assert_eq!(state.capital.available_margin, Some(0.0));
        assert_eq!(state.capital.broker_capital, Some(0.0));
        assert_eq!(state.capital.used_margin, Some(0.0));
        assert_eq!(state.capital.status, "CONNECTED");
        assert_eq!(state.capital.label, "Available margin");
        // Sizing gate must stay blocked when broker balance is zero
        assert!(!state.has_valid_capital());
    }

    #[test]
    fn test_remote_live_snapshot_as_of_forwarding() {
        let mut sections = sections();
        let mut state = init_remote_state();

        // 1. Snapshot with as_of timestamp is forwarded into domain state
        sections
            .as_object_mut()
            .unwrap()
            .insert("as_of".to_string(), json!("2026-10-23T15:30:00+00:00"));
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.snapshot_time, "2026-10-23T15:30:00+00:00");

        // 2. Subsequent snapshot with updated as_of refreshes snapshot_time
        sections
            .as_object_mut()
            .unwrap()
            .insert("as_of".to_string(), json!("2026-10-23T15:35:00+00:00"));
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.snapshot_time, "2026-10-23T15:35:00+00:00");

        // 3. Snapshot without as_of does not overwrite with fabricated or empty value
        sections.as_object_mut().unwrap().remove("as_of");
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.snapshot_time, "2026-10-23T15:35:00+00:00");

        // 4. Snapshot with empty as_of does not overwrite
        sections
            .as_object_mut()
            .unwrap()
            .insert("as_of".to_string(), json!("   "));
        apply_remote_sections(&mut state, &sections, false);
        assert_eq!(state.snapshot_time, "2026-10-23T15:35:00+00:00");
    }

    #[test]
    fn stale_snapshot_and_unknown_command_reconcile_safely_on_reconnect() {
        let mut state = init_remote_state();
        apply_role(&mut state, "trade");
        let mut sec = sections();
        sec["mode"] = json!("LIVE");
        sec["blockers"] = json!([]);
        sec["positions"] = json!([{"symbol": "NSE:KAYNES", "side": "SELL", "quantity": 10}]);
        apply_remote_snapshot_outcome(&mut state, &sec, false, false, None);
        state.live_confirmed = true;
        assert!(state.bridge_wired);
        assert!(!state.snapshot_stale);
        assert_eq!(state.positions.len(), 1);

        // Stale snapshot preserves data, clears live_confirmed, and locks controls.
        apply_remote_snapshot_outcome(&mut state, &sec, false, true, Some("backend warm cache"));
        assert!(state.snapshot_stale);
        assert!(!state.bridge_wired);
        assert!(!state.live_confirmed);
        assert_eq!(state.gateway.status, "STALE");
        assert_eq!(state.positions.len(), 1);

        // Connection drops while a command is already in flight on the wire.
        mark_unknown_commands(&mut state, &["start".to_string()]);
        mark_link(&mut state, "RECONNECTING", "link lost", 1);
        assert_eq!(state.unreconciled_commands, vec!["start".to_string()]);
        assert!(!state.bridge_wired);
        assert!(!state.live_confirmed);

        // Link reports CONNECTED before authoritative snapshot arrives: stays locked!
        mark_link(&mut state, "CONNECTED", "resumed", 1);
        assert!(!state.bridge_wired);

        // Attempting to dispatch another mutating command before reconciliation refuses safely.
        let (tx, rx) = mpsc::channel();
        state.push_host_action(json!({"action": "start"}));
        dispatch_pending_actions(&mut state, &tx);
        assert!(rx.try_recv().is_err());

        // Fresh non-stale authoritative snapshot reconciles & re-enables trade role controls.
        apply_remote_snapshot_outcome(&mut state, &sec, true, false, None);
        assert!(!state.snapshot_stale);
        assert!(state.unreconciled_commands.is_empty());
        assert!(state.bridge_wired);
        assert!(state
            .action_note
            .as_deref()
            .is_some_and(|n| n.contains("reconciled [start]")));
    }

    #[test]
    fn authoritative_broker_for_allows_inspecting_non_default_venue() {
        let sec = json!({
            "broker_session": {
                "broker_id": "fyers",
                "state": "CONNECTED",
                "account_id": "FY1234",
            },
            "brokers": [
                {
                    "id": "zerodha",
                    "display_name": "Zerodha",
                    "configured": true,
                    "connected": false,
                    "status": "DISCONNECTED",
                    "reason": "not logged in",
                    "credential_schema": [{"key": "api_key", "label": "API Key", "secret": false, "required": true}]
                },
                {
                    "id": "fyers",
                    "display_name": "Fyers",
                    "configured": true,
                    "connected": true,
                    "status": "CONNECTED",
                    "credential_schema": [{"key": "app_id", "label": "App ID", "secret": false, "required": true}]
                }
            ]
        });
        let fyers = authoritative_broker_for(&sec, None).expect("default");
        assert_eq!(fyers.broker_id, "fyers");
        assert_eq!(session_verdict(&fyers).pill_tone, 1);

        let zerodha = authoritative_broker_for(&sec, Some("zerodha")).expect("selected zerodha");
        assert_eq!(zerodha.broker_id, "zerodha");
        assert_eq!(zerodha.field_keys, vec!["api_key"]);
        let z_verdict = session_verdict(&zerodha);
        assert_eq!(z_verdict.pill_label, "Not Connected");
        assert_eq!(z_verdict.pill_tone, 0);

        let mut expired = zerodha;
        expired.session["state"] = json!("SESSION_EXPIRED");
        let exp_verdict = session_verdict(&expired);
        assert_eq!(exp_verdict.pill_label, "Session Expired");
        assert_eq!(exp_verdict.pill_tone, 2);
    }

    #[test]
    fn broker_session_guard_rejects_older_version_same_instance_only() {
        let mut guard = BrokerSessionVersionGuard::default();
        assert!(guard.should_accept(
            "inst-1",
            &json!({"broker_id": "fyers", "state": "CONNECTED", "version": 5})
        ));
        // Late/out-of-order response for same instance with older version must lose.
        assert!(!guard.should_accept(
            "inst-1",
            &json!({"broker_id": "fyers", "state": "LOGIN_REQUIRED", "version": 4})
        ));
        // Newer version passes.
        assert!(guard.should_accept(
            "inst-1",
            &json!({"broker_id": "fyers", "state": "LOGIN_REQUIRED", "version": 6})
        ));
        // New gateway instance resets version floor.
        assert!(guard.should_accept(
            "inst-2",
            &json!({"broker_id": "fyers", "state": "CONNECTED", "version": 1})
        ));
    }
}
