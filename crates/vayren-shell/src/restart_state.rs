//! Explicit EC2 gateway restart state machine.
//!
//! Enforces:
//! - Duplicate RESTART click prevention while a restart cycle is active.
//! - Real post-restart verification: never treats `restart` ACK as success, never
//!   relies on an old WebSocket connection surviving a restart, requires an observed
//!   disconnect/reconnect or a new `gateway_instance_id`/`gateway_pid`, a fresh
//!   non-stale snapshot, and an explicit passing `health` verification check.
//! - Bounded deadlines for every stage with actionable failure messages.

use std::time::{Duration, Instant};

pub const TOTAL_RESTART_TIMEOUT: Duration = Duration::from_secs(45);
pub const ACCEPT_TIMEOUT: Duration = Duration::from_secs(12);
pub const DISCONNECT_TIMEOUT: Duration = Duration::from_secs(12);
pub const HEALTH_RETRY_INTERVAL: Duration = Duration::from_secs(3);
pub const MAX_HEALTH_RETRIES: u8 = 3;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RestartPhase {
    Idle,
    RestartRequested,
    RestartAccepted,
    ConnectionLostExpected,
    Reconnecting,
    VerifyingHealth,
    RestartSuccess,
    RestartFailed,
    RestartTimedOut,
}

impl RestartPhase {
    pub fn is_active(self) -> bool {
        matches!(
            self,
            Self::RestartRequested
                | Self::RestartAccepted
                | Self::ConnectionLostExpected
                | Self::Reconnecting
                | Self::VerifyingHealth
        )
    }

    pub fn is_terminal(self) -> bool {
        matches!(
            self,
            Self::RestartSuccess | Self::RestartFailed | Self::RestartTimedOut
        )
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Idle => "IDLE",
            Self::RestartRequested => "RESTART_REQUESTED",
            Self::RestartAccepted => "RESTART_ACCEPTED",
            Self::ConnectionLostExpected => "CONNECTION_LOST_EXPECTED",
            Self::Reconnecting => "RECONNECTING",
            Self::VerifyingHealth => "VERIFYING_HEALTH",
            Self::RestartSuccess => "RESTART_SUCCESS",
            Self::RestartFailed => "RESTART_FAILED",
            Self::RestartTimedOut => "TIMED_OUT",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RestartDirective {
    None,
    SendHealthVerify,
}

#[derive(Debug, Clone)]
pub struct RestartStateMachine {
    pub phase: RestartPhase,
    pub feedback: String,
    pub tone: i32,
    /// Separated previous restart/gateway timeout note so an old timeout never
    /// shadows a healthy connected gateway banner once recovery succeeds.
    pub history: String,
    started_at: Option<Instant>,
    phase_entered_at: Option<Instant>,
    last_click_at: Option<Instant>,
    pre_restart_instance_id: Option<String>,
    pre_restart_pid: Option<u64>,
    current_instance_id: Option<String>,
    current_pid: Option<u64>,
    saw_disconnect: bool,
    saw_fresh_snapshot: bool,
    health_sent_post_reconnect: bool,
    health_attempts: u8,
    last_health_sent_at: Option<Instant>,
}

impl Default for RestartStateMachine {
    fn default() -> Self {
        Self::new()
    }
}

impl RestartStateMachine {
    pub fn new() -> Self {
        Self {
            phase: RestartPhase::Idle,
            feedback: String::new(),
            tone: 0,
            history: String::new(),
            started_at: None,
            phase_entered_at: None,
            last_click_at: None,
            pre_restart_instance_id: None,
            pre_restart_pid: None,
            current_instance_id: None,
            current_pid: None,
            saw_disconnect: false,
            saw_fresh_snapshot: false,
            health_sent_post_reconnect: false,
            health_attempts: 0,
            last_health_sent_at: None,
        }
    }

    /// Record the latest gateway identity seen on `welcome`, `pong`, or `snapshot`.
    pub fn observe_gateway_identity(&mut self, instance_id: &str, pid: u64, now: Instant) {
        let trimmed = instance_id.trim();
        let active_or_timed_out = self.phase.is_active()
            || matches!(
                self.phase,
                RestartPhase::RestartTimedOut | RestartPhase::RestartFailed
            );
        if !trimmed.is_empty() {
            let changed = self
                .current_instance_id
                .as_deref()
                .is_some_and(|prev| prev != trimmed);
            if changed && active_or_timed_out {
                self.saw_disconnect = true;
            }
            self.current_instance_id = Some(trimmed.to_string());
        }
        if pid > 0 {
            if self.current_pid.is_some_and(|prev| prev != pid) && active_or_timed_out {
                self.saw_disconnect = true;
            }
            self.current_pid = Some(pid);
        }
        let _ = now;
    }

    pub fn is_busy(&self) -> bool {
        self.phase.is_active()
    }

    fn archive_previous_issue(&mut self, note: &str) {
        let trimmed = note.trim();
        if !trimmed.is_empty() {
            self.history = trimmed.to_string();
        }
    }

    /// Start a restart sequence; returns Err if one is already running or just triggered.
    pub fn begin_restart(&mut self, now: Instant) -> Result<(), &'static str> {
        if self.phase.is_active() {
            return Err("Gateway restart already in progress — please wait.");
        }
        if matches!(self.phase, RestartPhase::RestartSuccess)
            && self.last_click_at.is_some_and(|prev| {
                now.saturating_duration_since(prev) < Duration::from_millis(800)
            })
        {
            return Err("Gateway restart just completed — wait a moment before restarting again.");
        }
        if matches!(
            self.phase,
            RestartPhase::RestartTimedOut | RestartPhase::RestartFailed
        ) {
            let prev = self.feedback.clone();
            self.archive_previous_issue(&prev);
        }
        self.phase = RestartPhase::RestartRequested;
        self.tone = 2;
        self.feedback = "● Requesting EC2 gateway restart…".to_string();
        self.started_at = Some(now);
        self.phase_entered_at = Some(now);
        self.last_click_at = Some(now);
        self.pre_restart_instance_id = self.current_instance_id.clone();
        self.pre_restart_pid = self.current_pid;
        self.saw_disconnect = false;
        self.saw_fresh_snapshot = false;
        self.health_sent_post_reconnect = false;
        self.health_attempts = 0;
        self.last_health_sent_at = None;
        Ok(())
    }

    pub fn on_restart_ack(
        &mut self,
        ok: bool,
        detail: &str,
        payload: &serde_json::Value,
        now: Instant,
    ) {
        if !self.phase.is_active() {
            return;
        }
        if !ok {
            let reason = if !detail.trim().is_empty() {
                detail.trim().to_string()
            } else if let Some(err) = payload.get("error").and_then(|v| v.as_str()) {
                err.to_string()
            } else {
                "Gateway restart refused".to_string()
            };
            self.phase = RestartPhase::RestartFailed;
            self.tone = 3;
            self.feedback = format!("✕ Restart refused: {reason}");
            self.phase_entered_at = Some(now);
            return;
        }
        if self.pre_restart_instance_id.is_none() {
            if let Some(inst) = payload
                .get("pre_restart_instance_id")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
            {
                self.pre_restart_instance_id = Some(inst.to_string());
            }
        }
        if self.pre_restart_pid.is_none() {
            if let Some(pid) = payload
                .get("pre_restart_pid")
                .and_then(|v| v.as_u64())
                .filter(|p| *p > 0)
            {
                self.pre_restart_pid = Some(pid);
            }
        }
        self.phase = RestartPhase::RestartAccepted;
        self.phase_entered_at = Some(now);
        self.tone = 2;
        self.feedback = "● Restart accepted — waiting for gateway disconnect…".to_string();
        if !self.saw_disconnect {
            self.phase = RestartPhase::ConnectionLostExpected;
        }
    }

    fn has_new_process(&self) -> bool {
        match (&self.pre_restart_instance_id, &self.current_instance_id) {
            (Some(pre), Some(cur)) => pre != cur,
            _ => match (self.pre_restart_pid, self.current_pid) {
                (Some(pre), Some(cur)) => pre != cur,
                _ => self.saw_disconnect,
            },
        }
    }

    fn is_proven_old_process(&self) -> bool {
        match (&self.pre_restart_instance_id, &self.current_instance_id) {
            (Some(pre), Some(cur)) => pre == cur,
            _ => match (self.pre_restart_pid, self.current_pid) {
                (Some(pre), Some(cur)) => pre == cur,
                _ => false,
            },
        }
    }

    pub fn on_link_update(&mut self, label: &str, now: Instant) -> RestartDirective {
        if !self.phase.is_active() {
            return RestartDirective::None;
        }
        match label {
            "OFFLINE" | "ERROR" | "RECONNECTING" | "AUTHENTICATING" => {
                self.saw_disconnect = true;
                self.saw_fresh_snapshot = false;
                if self.phase != RestartPhase::Reconnecting {
                    self.phase = RestartPhase::Reconnecting;
                    self.phase_entered_at = Some(now);
                }
                self.tone = 2;
                self.feedback = if label == "AUTHENTICATING" {
                    "● Gateway reconnecting — authenticating new session…".to_string()
                } else {
                    "● Gateway restarting — reconnecting WebSocket…".to_string()
                };
                RestartDirective::None
            }
            "CONNECTED" | "STALE" => {
                if self.is_proven_old_process() {
                    self.tone = 2;
                    self.feedback =
                        "● Waiting for old gateway process to recycle before verifying…"
                            .to_string();
                    return RestartDirective::None;
                }
                if (self.saw_disconnect || self.has_new_process()) && self.saw_fresh_snapshot {
                    self.enter_verifying(now)
                } else if self.saw_disconnect || self.has_new_process() {
                    self.phase = RestartPhase::Reconnecting;
                    self.phase_entered_at = Some(now);
                    self.tone = 2;
                    self.feedback = "● Connected — awaiting fresh gateway snapshot…".to_string();
                    RestartDirective::None
                } else {
                    RestartDirective::None
                }
            }
            _ => RestartDirective::None,
        }
    }

    pub fn on_fresh_snapshot(
        &mut self,
        sections: &serde_json::Value,
        stale: bool,
        now: Instant,
    ) -> RestartDirective {
        if let Some(sys) = sections.get("system").and_then(|v| v.as_object()) {
            let inst = sys
                .get("gateway_instance_id")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let pid = sys.get("gateway_pid").and_then(|v| v.as_u64()).unwrap_or(0);
            self.observe_gateway_identity(inst, pid, now);
        }
        if stale {
            return RestartDirective::None;
        }
        if matches!(
            self.phase,
            RestartPhase::RestartTimedOut | RestartPhase::RestartFailed
        ) {
            // Gateway recovered with a new instance/PID (or after disconnect) —
            // archive the old timeout into separate history and verify health.
            if self.has_new_process() && !self.is_proven_old_process() {
                let prev = self.feedback.clone();
                self.archive_previous_issue(&prev);
                self.saw_fresh_snapshot = true;
                self.health_sent_post_reconnect = false;
                self.health_attempts = 0;
                self.started_at = Some(now);
                return self.enter_verifying(now);
            }
            return RestartDirective::None;
        }
        if !self.phase.is_active() {
            return RestartDirective::None;
        }
        if self.is_proven_old_process() {
            return RestartDirective::None;
        }
        if self.saw_disconnect || self.has_new_process() {
            self.saw_fresh_snapshot = true;
            if self.phase != RestartPhase::VerifyingHealth {
                return self.enter_verifying(now);
            }
        }
        RestartDirective::None
    }

    fn enter_verifying(&mut self, now: Instant) -> RestartDirective {
        self.phase = RestartPhase::VerifyingHealth;
        self.phase_entered_at = Some(now);
        self.tone = 2;
        self.feedback = "● Reconnected — verifying gateway + worker health…".to_string();
        if !self.health_sent_post_reconnect {
            self.health_sent_post_reconnect = true;
            self.health_attempts = 1;
            self.last_health_sent_at = Some(now);
            return RestartDirective::SendHealthVerify;
        }
        RestartDirective::None
    }

    /// Move any prior restart timeout/failure note into separate history when a
    /// live manual or background health check confirms a healthy connected gateway.
    pub fn acknowledge_healthy_gateway(&mut self, payload: &serde_json::Value, now: Instant) {
        if let Some(inst) = payload.get("gateway_instance_id").and_then(|v| v.as_str()) {
            let pid = payload
                .get("gateway_pid")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            self.observe_gateway_identity(inst, pid, now);
        }
        if matches!(
            self.phase,
            RestartPhase::RestartTimedOut | RestartPhase::RestartFailed
        ) {
            let prev = self.feedback.clone();
            self.archive_previous_issue(&prev);
            self.phase = RestartPhase::Idle;
            self.tone = 1;
            self.feedback.clear();
            self.phase_entered_at = Some(now);
        }
    }

    pub fn on_health_result(
        &mut self,
        ok: bool,
        detail: &str,
        payload: &serde_json::Value,
        now: Instant,
    ) {
        if let Some(inst) = payload.get("gateway_instance_id").and_then(|v| v.as_str()) {
            let pid = payload
                .get("gateway_pid")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            self.observe_gateway_identity(inst, pid, now);
        }
        let recovering_from_timeout = matches!(
            self.phase,
            RestartPhase::RestartTimedOut | RestartPhase::RestartFailed
        ) && ok
            && !self.is_proven_old_process()
            && self.has_new_process();
        if recovering_from_timeout {
            let prev = self.feedback.clone();
            self.archive_previous_issue(&prev);
        } else if !self.phase.is_active() || self.phase != RestartPhase::VerifyingHealth {
            // Health response from BEFORE disconnect/reconnect cannot prove restart.
            return;
        }
        if self.is_proven_old_process() {
            return;
        }
        if !ok {
            if self.health_attempts < MAX_HEALTH_RETRIES {
                self.tone = 2;
                self.feedback = format!(
                    "● Health check retrying ({}/{}): {}",
                    self.health_attempts,
                    MAX_HEALTH_RETRIES,
                    detail.trim()
                );
                return;
            }
            self.phase = RestartPhase::RestartFailed;
            self.tone = 3;
            let err = if detail.trim().is_empty() {
                "Post-restart health check failed"
            } else {
                detail.trim()
            };
            self.feedback = format!("✕ Restart verification failed: {err}");
            self.phase_entered_at = Some(now);
            return;
        }

        let gw_status = payload
            .get("gateway_status")
            .and_then(|v| v.as_str())
            .unwrap_or("ACTIVE");
        let worker_status = payload
            .get("trading_worker_status")
            .and_then(|v| v.as_str())
            .unwrap_or("STOPPED");
        let gw_pid = payload
            .get("gateway_pid")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let code_status = payload
            .get("server_code")
            .and_then(|v| v.get("status"))
            .and_then(|v| v.as_str())
            .unwrap_or("SERVER CODE: UNKNOWN");

        if !gw_status.eq_ignore_ascii_case("ACTIVE") && !gw_status.eq_ignore_ascii_case("HEALTHY") {
            self.phase = RestartPhase::RestartFailed;
            self.tone = 3;
            self.feedback =
                format!("✕ Gateway restarted but reported {gw_status} (Worker {worker_status})");
            self.phase_entered_at = Some(now);
            return;
        }

        self.phase = RestartPhase::RestartSuccess;
        self.tone = 1;
        let raw_code = code_status
            .strip_prefix("SERVER CODE: ")
            .unwrap_or(code_status);
        let short_code = if raw_code.eq_ignore_ascii_case("UNKNOWN") || raw_code.trim().is_empty() {
            "Unknown"
        } else {
            raw_code
        };
        self.feedback = format!(
            "✓ Gateway restarted (PID {gw_pid}) · Worker {worker_status} · Code {short_code}"
        );
        self.phase_entered_at = Some(now);
    }

    pub fn tick(&mut self, now: Instant) -> RestartDirective {
        if !self.phase.is_active() {
            return RestartDirective::None;
        }
        if let Some(started) = self.started_at {
            if now.saturating_duration_since(started) >= TOTAL_RESTART_TIMEOUT {
                let stage_msg = match self.phase {
                    RestartPhase::RestartRequested => {
                        "✕ Restart timed out waiting for gateway acknowledgement."
                    }
                    RestartPhase::RestartAccepted | RestartPhase::ConnectionLostExpected => {
                        "✕ Gateway accepted restart but did not recycle within 45s — check server logs."
                    }
                    RestartPhase::Reconnecting => {
                        "✕ Restart timed out while reconnecting to EC2 gateway."
                    }
                    RestartPhase::VerifyingHealth => {
                        "✕ Gateway reconnected, but health verification timed out — run HEALTH."
                    }
                    _ => "✕ Gateway restart timed out.",
                };
                self.phase = RestartPhase::RestartTimedOut;
                self.tone = 3;
                self.feedback = stage_msg.to_string();
                self.phase_entered_at = Some(now);
                return RestartDirective::None;
            }
        }
        if let Some(entered) = self.phase_entered_at {
            let phase_elapsed = now.saturating_duration_since(entered);
            match self.phase {
                RestartPhase::RestartRequested if phase_elapsed >= ACCEPT_TIMEOUT => {
                    self.phase = RestartPhase::RestartTimedOut;
                    self.tone = 3;
                    self.feedback =
                        "✕ Gateway did not acknowledge restart request within 12s.".to_string();
                    self.phase_entered_at = Some(now);
                    return RestartDirective::None;
                }
                RestartPhase::RestartAccepted | RestartPhase::ConnectionLostExpected
                    if !self.saw_disconnect && phase_elapsed >= DISCONNECT_TIMEOUT =>
                {
                    self.phase = RestartPhase::RestartFailed;
                    self.tone = 3;
                    self.feedback =
                        "✕ Gateway stayed on old socket after restart ACK — service may not have restarted; run HEALTH or LOGS."
                            .to_string();
                    self.phase_entered_at = Some(now);
                    return RestartDirective::None;
                }
                RestartPhase::VerifyingHealth => {
                    let retry_due = self.last_health_sent_at.map_or(true, |t| {
                        now.saturating_duration_since(t) >= HEALTH_RETRY_INTERVAL
                    });
                    if retry_due && self.health_attempts < MAX_HEALTH_RETRIES {
                        self.health_attempts += 1;
                        self.last_health_sent_at = Some(now);
                        return RestartDirective::SendHealthVerify;
                    }
                    if retry_due && self.health_attempts >= MAX_HEALTH_RETRIES {
                        self.phase = RestartPhase::RestartTimedOut;
                        self.tone = 3;
                        self.feedback =
                            "✕ Post-restart health verification did not answer after retries — click HEALTH."
                                .to_string();
                        self.phase_entered_at = Some(now);
                        return RestartDirective::None;
                    }
                }
                _ => {}
            }
        }
        RestartDirective::None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn duplicate_restart_is_refused_while_active() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        assert!(sm.begin_restart(t0).is_ok());
        assert!(sm.is_busy());
        assert!(sm.begin_restart(t0 + Duration::from_secs(1)).is_err());
    }

    #[test]
    fn full_restart_happy_path_requires_disconnect_new_instance_and_health() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        sm.observe_gateway_identity("inst-1", 1001, t0);
        sm.begin_restart(t0).unwrap();
        assert_eq!(sm.phase, RestartPhase::RestartRequested);

        sm.on_restart_ack(
            true,
            "",
            &json!({"op": "restart", "pre_restart_instance_id": "inst-1", "pre_restart_pid": 1001}),
            t0 + Duration::from_millis(100),
        );
        assert_eq!(sm.phase, RestartPhase::ConnectionLostExpected);

        // Premature health result on OLD socket must never mark success.
        sm.on_health_result(
            true,
            "",
            &json!({"op": "health", "gateway_status": "ACTIVE", "gateway_instance_id": "inst-1", "gateway_pid": 1001}),
            t0 + Duration::from_millis(200),
        );
        assert_eq!(sm.phase, RestartPhase::ConnectionLostExpected);

        // Link drops cleanly -> RECONNECTING.
        assert_eq!(
            sm.on_link_update("OFFLINE", t0 + Duration::from_secs(1)),
            RestartDirective::None
        );
        assert_eq!(sm.phase, RestartPhase::Reconnecting);

        // New gateway instance connects and delivers fresh snapshot -> VERIFYING_HEALTH.
        sm.observe_gateway_identity("inst-2", 2002, t0 + Duration::from_secs(3));
        assert_eq!(
            sm.on_fresh_snapshot(
                &json!({"system": {"gateway_instance_id": "inst-2", "gateway_pid": 2002}}),
                false,
                t0 + Duration::from_secs(3)
            ),
            RestartDirective::SendHealthVerify
        );
        assert_eq!(sm.phase, RestartPhase::VerifyingHealth);

        // Health response confirms ACTIVE new process.
        sm.on_health_result(
            true,
            "",
            &json!({
                "op": "health",
                "gateway_status": "ACTIVE",
                "gateway_pid": 2002,
                "gateway_instance_id": "inst-2",
                "trading_worker_status": "STOPPED",
                "server_code": {"status": "SERVER CODE: UPDATED"}
            }),
            t0 + Duration::from_secs(4),
        );
        assert_eq!(sm.phase, RestartPhase::RestartSuccess);
        assert!(!sm.is_busy());
        assert_eq!(sm.tone, 1);
        assert!(sm.feedback.contains("PID 2002"));
        assert!(sm.feedback.contains("STOPPED"));
    }

    #[test]
    fn old_instance_cannot_pass_health_verification() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        sm.observe_gateway_identity("inst-old", 500, t0);
        sm.begin_restart(t0).unwrap();
        sm.on_restart_ack(
            true,
            "",
            &json!({"op": "restart"}),
            t0 + Duration::from_millis(50),
        );
        assert_eq!(
            sm.on_link_update("CONNECTED", t0 + Duration::from_secs(1)),
            RestartDirective::None
        );
        assert_ne!(sm.phase, RestartPhase::VerifyingHealth);
        assert_eq!(
            sm.on_fresh_snapshot(
                &json!({"system": {"gateway_instance_id": "inst-old", "gateway_pid": 500}}),
                false,
                t0 + Duration::from_secs(2)
            ),
            RestartDirective::None
        );
        assert!(sm.is_busy());
    }

    #[test]
    fn refused_restart_immediately_fails_with_reason() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        sm.begin_restart(t0).unwrap();
        sm.on_restart_ack(
            false,
            "Cannot restart while LIVE trading is RUNNING.",
            &json!({"op": "restart", "error": "Cannot restart while LIVE trading is RUNNING."}),
            t0 + Duration::from_millis(100),
        );
        assert_eq!(sm.phase, RestartPhase::RestartFailed);
        assert!(!sm.is_busy());
        assert_eq!(sm.tone, 3);
        assert!(sm.feedback.contains("LIVE trading"));
    }

    #[test]
    fn restart_times_out_when_gateway_never_recovers() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        sm.begin_restart(t0).unwrap();
        sm.on_restart_ack(
            true,
            "",
            &json!({"op": "restart"}),
            t0 + Duration::from_millis(50),
        );
        sm.on_link_update("OFFLINE", t0 + Duration::from_secs(1));
        assert_eq!(
            sm.tick(t0 + Duration::from_secs(46)),
            RestartDirective::None
        );
        assert_eq!(sm.phase, RestartPhase::RestartTimedOut);
        assert!(!sm.is_busy());
        assert!(sm.feedback.contains("reconnecting"));
    }

    #[test]
    fn health_retry_succeeds_after_initial_transient_failure() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        sm.observe_gateway_identity("inst-1", 100, t0);
        sm.begin_restart(t0).unwrap();
        sm.on_restart_ack(
            true,
            "",
            &json!({"op": "restart"}),
            t0 + Duration::from_millis(20),
        );
        sm.on_link_update("RECONNECTING", t0 + Duration::from_secs(1));
        sm.observe_gateway_identity("inst-2", 200, t0 + Duration::from_secs(2));
        assert_eq!(
            sm.on_fresh_snapshot(
                &json!({"system": {"gateway_instance_id": "inst-2", "gateway_pid": 200}}),
                false,
                t0 + Duration::from_secs(2)
            ),
            RestartDirective::SendHealthVerify
        );
        // Transient health failure -> retries via tick
        sm.on_health_result(false, "warming up", &json!({}), t0 + Duration::from_secs(3));
        assert_eq!(sm.phase, RestartPhase::VerifyingHealth);
        assert_eq!(
            sm.tick(t0 + Duration::from_secs(6)),
            RestartDirective::SendHealthVerify
        );
        sm.on_health_result(
            true,
            "",
            &json!({"gateway_status": "ACTIVE", "gateway_pid": 200, "trading_worker_status": "STOPPED"}),
            t0 + Duration::from_secs(7),
        );
        assert_eq!(sm.phase, RestartPhase::RestartSuccess);
    }

    #[test]
    fn timeout_moves_to_history_and_clears_when_new_gateway_recovers_healthy() {
        let mut sm = RestartStateMachine::new();
        let t0 = Instant::now();
        sm.observe_gateway_identity("inst-1", 100, t0);
        sm.begin_restart(t0).unwrap();
        sm.on_restart_ack(
            true,
            "",
            &json!({"op": "restart"}),
            t0 + Duration::from_millis(20),
        );
        assert_eq!(
            sm.tick(t0 + Duration::from_secs(46)),
            RestartDirective::None
        );
        assert_eq!(sm.phase, RestartPhase::RestartTimedOut);
        let timeout_msg = sm.feedback.clone();
        assert!(timeout_msg.contains("timed out") || timeout_msg.contains("recycle"));

        // Gateway finishes rebooting onto a new instance and emits a fresh snapshot.
        let d = sm.on_fresh_snapshot(
            &json!({"system": {"gateway_instance_id": "inst-2", "gateway_pid": 202}}),
            false,
            t0 + Duration::from_secs(52),
        );
        assert_eq!(d, RestartDirective::SendHealthVerify);
        assert_eq!(sm.phase, RestartPhase::VerifyingHealth);
        assert_eq!(sm.history, timeout_msg);

        sm.on_health_result(
            true,
            "",
            &json!({
                "gateway_status": "ACTIVE",
                "gateway_pid": 202,
                "gateway_instance_id": "inst-2",
                "trading_worker_status": "STOPPED",
                "server_code": {"status": "SERVER CODE: UNKNOWN"}
            }),
            t0 + Duration::from_secs(53),
        );
        assert_eq!(sm.phase, RestartPhase::RestartSuccess);
        assert_eq!(sm.tone, 1);
        assert!(sm.feedback.contains("Code Unknown"));
        assert_eq!(sm.history, timeout_msg);
    }
}
