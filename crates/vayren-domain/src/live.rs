//! Live execution workspace native view-model — pure, headless-testable UI
//! state (AI_ENTRY.md §1: Rust owns view-model + interaction state; Slint
//! renders bound properties only).
//!
//! This is the presentation-side model of the LIVE workstation. It mirrors
//! the authoritative backend contracts without duplicating their machinery:
//! - the state-dict schema of `app.ui.live_workspace.LiveWorkspace`,
//! - the five named venue gates of `execution.broker.gates`
//!   (BROKER_ADAPTER_READY … EXECUTION_SAFETY_ENABLED),
//! - the mode/arm semantics of `execution.modes` (PAPER default; LIVE without
//!   every gate fails closed; consent is never inferred).
//!
//! Safety invariants (the classes of bug this surface must never regress):
//! - CONNECTED / READY / RUNNING appear ONLY when a backend-fed fact says so
//!   — the model never infers them from UI intent;
//! - start/stop/arm/halt actions validate against the same fail-closed rules
//!   the services use; refusals carry the exact blocking reason;
//! - with no execution bridge attached (`bridge_wired == false`) every
//!   mutating action is honestly inert — no fake session transitions;
//! - missing values render `N/A` / `—` / `NOT CONFIGURED`, never zero-filled.

// ── vocabularies (backend-authoritative strings) ───────────────────────────

/// How long a dispatched control action may stay pending before the model
/// clears it. Generous enough for a broker round-trip + venue re-auth + socket
/// setup (each `command_progress` also resets this window — see
/// `touch_pending`), short enough that a truly dropped answer does not leave
/// the operator staring at `STARTING…` forever.
pub const PENDING_ACTION_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(60);

/// Note shown when a control is pressed with no execution backend attached.
/// Named once so the UI, the arm panel and the tests agree on the wording.
pub const NO_BACKEND_NOTE: &str = "No execution backend attached.";

/// Execution mode — mirrors `execution.modes.ExecutionMode`. PAPER default.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ExecMode {
    #[default]
    Backtest,
    Live,
}

impl ExecMode {
    pub fn kind(self) -> i32 {
        match self {
            ExecMode::Backtest => 0,
            ExecMode::Live => 1,
        }
    }
    pub fn label(self) -> &'static str {
        match self {
            ExecMode::Backtest => "BACKTEST",
            ExecMode::Live => "LIVE",
        }
    }
    pub fn from_kind(kind: i32) -> Self {
        match kind {
            1 | 2 => ExecMode::Live,
            _ => ExecMode::Backtest,
        }
    }
    /// Badge tone (§3.1 semantics): PAPER accent, SANDBOX warn, LIVE bad.
    pub fn badge(self) -> i32 {
        match self {
            ExecMode::Backtest => 1,
            ExecMode::Live => 3,
        }
    }
}

/// Session lifecycle as surfaced by the service `session_status` key.
/// STARTING/STOPPING exist for bridge-driven transitions only — the model
/// never advances them itself.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum SessionStatus {
    #[default]
    Stopped,
    Starting,
    Running,
    Stopping,
    Halted,
    Error,
}

impl SessionStatus {
    pub fn label(self) -> &'static str {
        match self {
            SessionStatus::Stopped => "● STOPPED",
            SessionStatus::Starting => "● STARTING…",
            SessionStatus::Running => "● RUNNING",
            SessionStatus::Stopping => "● STOPPING…",
            SessionStatus::Halted => "■ HALTED",
            SessionStatus::Error => "✕ ERROR",
        }
    }
    pub fn badge(self) -> i32 {
        match self {
            SessionStatus::Running => 1,
            SessionStatus::Starting | SessionStatus::Stopping => 2,
            SessionStatus::Halted | SessionStatus::Error => 3,
            SessionStatus::Stopped => 0,
        }
    }
}

/// Readiness gate verdict — the READY / NOT READY / WARNING / UNKNOWN /
/// BLOCKED / NOT CONFIGURED vocabulary of the LIVE readiness panel.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GateStatus {
    Ready,
    NotReady,
    Warning,
    Unknown,
    Blocked,
    NotConfigured,
}

impl GateStatus {
    pub fn label(self) -> &'static str {
        match self {
            GateStatus::Ready => "READY",
            GateStatus::NotReady => "NOT READY",
            GateStatus::Warning => "WARNING",
            GateStatus::Unknown => "UNKNOWN",
            GateStatus::Blocked => "BLOCKED",
            GateStatus::NotConfigured => "NOT CONFIGURED",
        }
    }
    pub fn badge(self) -> i32 {
        match self {
            GateStatus::Ready => 1,
            GateStatus::Warning => 2,
            GateStatus::NotReady | GateStatus::Blocked => 3,
            GateStatus::Unknown | GateStatus::NotConfigured => 0,
        }
    }
}

/// Market-data state for the chart region (NoData/Loading/Ready/Stale/Error lifecycle).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum DataState {
    #[default]
    NoData,
    Loading,
    Ready,
    Stale,
    Error,
}

impl DataState {
    pub fn label(self) -> &'static str {
        match self {
            DataState::NoData => "NO DATA",
            DataState::Loading => "LOADING",
            DataState::Ready => "READY",
            DataState::Stale => "STALE",
            DataState::Error => "ERROR",
        }
    }
    pub fn badge(self) -> i32 {
        match self {
            DataState::Ready => 1,
            DataState::Loading | DataState::Stale => 2,
            DataState::Error => 3,
            DataState::NoData => 0,
        }
    }
}

/// Risk engine status (`risk.status` vocabulary of the service snapshot).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RiskStatus {
    #[default]
    Ready,
    Warning,
    Blocked,
    Halted,
    NotReady,
}

impl RiskStatus {
    pub fn label(self) -> &'static str {
        match self {
            RiskStatus::Ready => "READY",
            RiskStatus::Warning => "WARNING",
            RiskStatus::Blocked => "BLOCKED",
            RiskStatus::Halted => "HALTED",
            RiskStatus::NotReady => "NOT READY",
        }
    }
    pub fn badge(self) -> i32 {
        match self {
            RiskStatus::Ready => 1,
            RiskStatus::Warning => 2,
            RiskStatus::Blocked | RiskStatus::Halted | RiskStatus::NotReady => 3,
        }
    }
    pub fn from_str(value: &str) -> Self {
        // Fail closed: an unrecognised status word is NOT evidence of a
        // healthy engine. Only explicit literals (backend-quoted, trimmed)
        // may read green.
        let trimmed = value.trim();
        match trimmed {
            "READY" => RiskStatus::Ready,
            "WARNING" => RiskStatus::Warning,
            "BLOCKED" => RiskStatus::Blocked,
            "HALTED" => RiskStatus::Halted,
            "NOT READY" | "NOT_READY" => RiskStatus::NotReady,
            _ => RiskStatus::NotReady,
        }
    }
}

// ── backend-fed facts (the snapshot schema of the live state provider) ─────

/// One readiness row: name + verdict + the actual reason (visible text).
#[derive(Debug, Clone, PartialEq)]
pub struct Gate {
    pub name: String,
    pub status: GateStatus,
    pub reason: String,
}

/// One symbol in the market-store watchlist with its session selection.
/// Quote facts ride along (the market-store tail read): `ltp`/`change_pct`
/// are `None` when the store has no readable quote — never zero-filled —
/// and `in_store` is false when no store file exists at all.
#[derive(Debug, Clone, PartialEq)]
pub struct SymbolPick {
    pub symbol: String,
    pub checked: bool,
    pub ltp: Option<f64>,
    pub change_pct: Option<f64>,
    pub in_store: bool,
}

/// Open position fact (pre-formatted numbers arrive as strings; the model
/// never computes P&L — the ledger does).
#[derive(Debug, Clone, PartialEq)]
pub struct PositionRow {
    pub symbol: String,
    pub side: String,
    pub quantity: String,
    pub entry: String,
    pub current: String,
    pub pnl: String,
    pub status: String,
    /// Signed P&L percent from the ledger (None = unknown, renders —).
    pub pnl_pct: Option<f64>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct OrderRow {
    pub order_id: String,
    pub strategy: String,
    pub symbol: String,
    pub side: String,
    pub quantity: String,
    pub order_type: String,
    pub price: String,
    pub status: String,
    pub time: String,
    pub broker: String,
    /// The engine's own rejection text (`BrokerOrder::reason`) — empty when
    /// the order did not fail. Shown verbatim; never a UI-authored excuse.
    pub reason: String,
    /// Filled quantity from the venue (`filled_qty`), so a partial fill
    /// reports how much actually landed instead of implying the full size.
    pub filled_qty: String,
    /// The real transition sequence the engine recorded for this order
    /// (`OrderSnapshot::history`). This IS the order pipeline — the UI walks
    /// it rather than assuming a lifecycle.
    pub history: Vec<String>,
    /// Venue order id, kept separate from the merged display id so the
    /// technical details panel can show the authoritative broker reference.
    pub broker_order_id: String,
    /// Authoritative IST trading date and first genuine recorded time.
    /// Empty means the backend has no real timestamp — never a guess.
    pub session_date: String,
    pub submitted_at: String,
    pub updated_at: String,
    /// `"HH:MM:SS — REAL_STATE"` for each genuinely recorded transition.
    pub timeline: Vec<String>,
    pub limit_price: String,
    pub intent_id: String,
    pub remaining_qty: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct FillRow {
    pub time: String,
    pub symbol: String,
    pub side: String,
    pub quantity: String,
    pub price: String,
    pub order_id: String,
    pub strategy: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct LiveEvent {
    pub timestamp: String,
    pub strategy: String,
    pub symbol: String,
    pub event: String,
    pub status: String,
    /// Fixed filter bucket from the backend (`BROKER`, `MARKET DATA`,
    /// `STRATEGY`, `ORDERS`, `RISK`, `SYSTEM`); snapshots that predate the
    /// key ingest as `SYSTEM`, the same default the backend applies.
    pub category: String,
}

/// One real OHLC bar for the chart region. The projection applies only a
/// view-normalization (price -> 0..1) — it never invents candles (the same
/// presentation-transform precedent as the Strategy Lab chart series).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Candle {
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
}

/// P&L block — `None` means "not reported" and renders N/A, never 0.
#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub struct Pnl {
    pub realized: Option<f64>,
    pub unrealized: Option<f64>,
    pub exposure: Option<f64>,
    pub orders: Option<i64>,
    pub fills: Option<i64>,
    pub wins: Option<i64>,
    pub losses: Option<i64>,
}

/// Active-strategy facts (the `strategy` block of the snapshot).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StrategyFacts {
    pub id: String,
    pub version: String,
    pub status: String,
    pub mode: String,
    pub instrument: String,
    pub timeframe: String,
    pub live_supported: Option<bool>,
    pub warmup: Option<i64>,
    pub state: String,
    pub params: Vec<String>,
    /// Registry direction (`SHORT`, …); empty when the backend omits it.
    pub direction: String,
    /// Registry runtime state (`ACTIVE`, …).
    pub runtime_state: String,
    /// Registry reference window (`10:15–10:45`, …).
    pub reference_window: String,
    /// Configured universe size (symbols).
    pub universe: Option<i64>,
}

/// Single-position facts (execution-critical; mirrors the `position` block).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct PositionFacts {
    pub instrument: String,
    pub side: String,
    pub quantity: String,
    pub avg_price: String,
    pub current_price: String,
    pub unrealized: String,
    pub realized: String,
    pub exposure: String,
    pub risk_utilization: String,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct BrokerFacts {
    pub name: String,
    pub status: String,
    pub connected: Option<bool>,
    pub reason: String,
    pub environment: String,
    pub capabilities: Vec<String>,
    pub latency_ms: Option<f64>,
    pub last_heartbeat: String,
    /// Safe venue account identifier (never a secret); empty when unknown.
    pub account_id: String,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct ReconciliationFacts {
    pub status: String,
    /// Why the venue's reconciliation is in this state (its own words), so the
    /// LIVE panel can say WHAT blocks live instead of only that something
    /// does. Empty when the venue reports no reason.
    pub reason: String,
    pub positions: String,
    pub orders: String,
    pub last_check: String,
    pub mismatches: String,
    pub blocks_live: bool,
}

/// True when a reconciliation status means "the venue's books agree".
///
/// The venues speak several status vocabularies (the gateway reports SAFE /
/// SYNCED / REQUIRED, the workspace reports CLEAN / MISMATCH / BLOCKED), so
/// health is decided by the WORD SET, never by one literal string.
pub fn reconciliation_is_healthy(status: &str) -> bool {
    const HEALTHY: [&str; 6] = ["CLEAN", "SAFE", "SYNCED", "OK", "MATCHED", "CLEAR"];
    HEALTHY.contains(&status.trim().to_ascii_uppercase().as_str())
}

/// Tone of a reconciliation row: 1 = healthy, 3 = blocking, 0 = neutral.
///
/// Health is decided by HEALTH, not by one literal word — otherwise a
/// blocking reconciliation can render in a neutral colour.
fn reconciliation_tone(status: &str, blocks_live: bool) -> i32 {
    let text = status.trim().to_ascii_uppercase();
    const BLOCKING: [&str; 6] = [
        "MISMATCH", "BLOCKED", "REQUIRED", "ERROR", "FAILED", "UNSAFE",
    ];
    if reconciliation_is_healthy(status) {
        return 1;
    }
    if BLOCKING.contains(&text.as_str()) {
        return 3;
    }
    // Unknown word: trust the venue's own "does this block live" answer.
    if blocks_live {
        3
    } else {
        0
    }
}

/// Capital facts for the Account & Risk card (the snapshot `capital`
/// block). Venue numbers are `None` until a RUNNING session reports real
/// funds — the projection renders NOT REPORTED, never 0. Leverage and
/// per-trade risk have no canonical source on this path, so they are
/// absent here by design (not zeroed, not hardcoded).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct CapitalFacts {
    /// `broker` (venue funds) or `configured` (paper sizing basis).
    pub source: String,
    pub broker_capital: Option<f64>,
    pub available_margin: Option<f64>,
    pub used_margin: Option<f64>,
    pub configured_capital: Option<f64>,
    pub broker_name: String,
    pub currency: String,
    pub status: String,
    pub label: String,
    pub last_updated: String,
}

/// WebSocket status model for the first-class connection card.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct WebSocketFacts {
    pub status: String,
    pub latency_ms: Option<f64>,
    pub channel: String,
    pub timeframe: String,
    pub subscribed_symbols: usize,
    pub last_tick_time: String,
    pub reconnect_count: usize,
    pub last_error: String,
    pub session_desc: String,
}

/// Market data streaming metrics model.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct MarketDataFacts {
    pub status: String,
    pub exchange: String,
    pub timeframe: String,
    pub subscribed_symbols: usize,
    pub last_tick_time: String,
    pub freshness_age_s: Option<f64>,
}

/// Remote gateway (EC2 / Gateway WSS) connection facts.
#[derive(Debug, Clone, PartialEq)]
pub struct GatewayFacts {
    pub connected: bool,
    pub status: String,
    pub url: String,
    pub latency_ms: Option<f64>,
    pub last_heartbeat: String,
    pub reconnect_count: usize,
    pub last_error: String,
}

impl Default for GatewayFacts {
    fn default() -> Self {
        Self {
            connected: false,
            status: "DISCONNECTED".to_string(),
            url: String::new(),
            latency_ms: None,
            last_heartbeat: String::new(),
            reconnect_count: 0,
            last_error: String::new(),
        }
    }
}

/// Authoritative CapitalRiskEngine for position sizing and limit checks.
#[derive(Debug, Clone, PartialEq)]
pub struct CapitalRiskEngine {
    pub raw_capital: f64,
    pub leverage: f64,
    pub per_trade_risk_pct: f64,
}

impl Default for CapitalRiskEngine {
    fn default() -> Self {
        Self {
            raw_capital: 100_000.0,
            leverage: 4.0,
            per_trade_risk_pct: 0.0015,
        }
    }
}

impl CapitalRiskEngine {
    pub fn new(raw_capital: f64, leverage: f64, per_trade_risk_pct: f64) -> Self {
        Self {
            raw_capital,
            leverage,
            per_trade_risk_pct,
        }
    }

    pub fn effective_capital(&self) -> f64 {
        self.raw_capital * self.leverage
    }

    pub fn max_allowed_risk(&self) -> f64 {
        self.effective_capital() * self.per_trade_risk_pct
    }

    pub fn compute_qty(&self, entry_price: f64, stop_price: f64) -> (i64, f64, f64, f64) {
        let risk_per_share = (stop_price - entry_price).abs();
        if risk_per_share <= 0.0 {
            return (0, 0.0, 0.0, 0.0);
        }
        let max_risk = self.max_allowed_risk();
        let qty = (max_risk / risk_per_share).floor() as i64;
        let planned_risk = qty as f64 * risk_per_share;
        let risk_util = if max_risk > 0.0 {
            (planned_risk / max_risk) * 100.0
        } else {
            0.0
        };
        (qty, risk_per_share, planned_risk, risk_util)
    }

    pub fn validate_planned_risk(
        &self,
        qty: i64,
        entry_price: f64,
        stop_price: f64,
    ) -> (bool, String) {
        if qty <= 0 {
            return (false, "Invalid quantity: must be positive".to_string());
        }
        if !entry_price.is_finite() || entry_price <= 0.0 {
            return (false, "Invalid entry price: must be positive".to_string());
        }
        if !stop_price.is_finite() || stop_price <= 0.0 {
            return (false, "Invalid stop price: must be positive".to_string());
        }
        let risk_per_share = (stop_price - entry_price).abs();
        if risk_per_share <= 0.0 {
            return (
                false,
                "Invalid stop price: must not equal entry price".to_string(),
            );
        }
        let planned = qty as f64 * risk_per_share;
        let max_risk = self.max_allowed_risk();
        if planned <= max_risk {
            (
                true,
                format!(
                    "Position size within risk limit (≤ {:.2}% of capital)",
                    self.per_trade_risk_pct * 100.0
                ),
            )
        } else {
            (
                false,
                format!(
                    "Position risk ₹{:.2} exceeds limit ₹{:.2}",
                    planned, max_risk
                ),
            )
        }
    }
}

/// One stock row for the Strategy Watchlist table.
#[derive(Debug, Clone, PartialEq)]
pub struct WatchlistStockRow {
    pub symbol: String,
    pub clean_symbol: String,
    pub ltp: Option<f64>,
    pub change_pct: Option<f64>,
    pub ref_high: Option<f64>,
    pub ref_low: Option<f64>,
    pub break_low: Option<f64>,
    pub entry_price: Option<f64>,
    pub stop_price: Option<f64>,
    pub risk_per_share: Option<f64>,
    pub qty: Option<i64>,
    pub planned_risk: Option<f64>,
    pub risk_util: Option<f64>,
    pub position: String,
    pub status: String,
    pub signal: String,
    pub order: Option<String>,
    pub pnl: Option<f64>,
    pub last_update: String,
    pub tick_trigger: i32,
}

// ── the single LIVE presentation state source ──────────────────────────────

#[derive(Debug, Clone, PartialEq)]
pub struct LiveState {
    // Connection / mode facts (backend-fed; PAPER default).
    pub mode: ExecMode,
    pub broker: BrokerFacts,
    pub gates: Vec<Gate>,
    pub risk_status: RiskStatus,
    pub risk_lines: Vec<(String, String)>,
    pub reconciliation: ReconciliationFacts,
    pub kill_halted: bool,

    // WebSocket + Market Data + Remote Gateway first-class status.
    pub websocket: WebSocketFacts,
    pub market_data: MarketDataFacts,
    pub gateway: GatewayFacts,
    pub risk_engine: CapitalRiskEngine,
    pub watchlist_rows: Vec<WatchlistStockRow>,
    pub selected_symbol: String,
    pub filter_chip_index: usize,
    pub search_query: String,

    // Session runtime (driven by the bridge snapshot only).
    pub session: SessionStatus,
    pub lifecycle: String,
    pub status_reason: String,

    // Session setup selections (user-editable; the backend validates).
    pub strategies: Vec<String>,
    pub strategy_index: Option<usize>,
    pub symbols: Vec<SymbolPick>,
    pub symbol_filter: String,
    pub timeframes: Vec<String>,
    pub timeframe_index: Option<usize>,
    pub quantity: f64,

    // Explicit LIVE operator consent (never inferred).
    pub live_confirmed: bool,

    // Execution-critical tables (real rows only; empty means empty).
    pub positions: Vec<PositionRow>,
    pub orders: Vec<OrderRow>,
    /// Backend's authoritative IST trading date for Today/History grouping.
    pub today_session_date: String,
    pub fills: Vec<FillRow>,
    pub pnl: Pnl,
    pub strategy_facts: Option<StrategyFacts>,
    pub position_facts: Option<PositionFacts>,
    pub events: Vec<LiveEvent>,
    pub event_category: String,
    pub event_filter: String,

    // Market workspace facts.
    pub market_state: DataState,
    pub market_symbol: String,
    pub market_timeframe: String,
    pub market_last_price: Option<f64>,
    pub market_bar_count: usize,
    pub bars: Vec<Candle>,
    /// Session feed kind from the backend (`live` broker feed, `local`
    /// SQLite tail, `none` when no session runs); drives the market card's
    /// honest streaming line.
    pub feed_kind: String,
    /// Capital facts for the Account & Risk card (venue truth only).
    pub capital: CapitalFacts,
    /// Backend snapshot timestamp (ISO); drives the card "Last" lines.
    pub snapshot_time: String,
    /// True symbol count in the market store (the displayed watchlist may be
    /// a head slice — the count label always states the truth).
    pub store_total: Option<usize>,
    /// Execution bridge present (false until the native bridge is wired —

    /// every mutating control stays honestly inert, same contract as the
    /// Strategy Lab RUN gate).
    pub bridge_wired: bool,
    /// Host-embedded mode: the legacy shell's Slint viewport feeds real backend
    /// facts via [`LiveState::apply_snapshot`]. Runtime fields (session,
    /// kill, halt/arm verdicts, setup config) are then BACKEND facts and UI
    /// actions only report intent outward — the model never pre-applies a
    /// transition the backend has not confirmed.
    pub host_mode: bool,
    /// Backend-authoritative verdicts (the service `validate()` output). `None`
    /// outside host mode keeps the locally derived fail-closed verdicts.
    pub backend_start_blockers: Option<Vec<String>>,
    /// True open-order count from the backend (`open_orders` key). The
    /// `orders` table is capped at the last 50 rows, so its length is NOT
    /// the open count — `None` outside host mode keeps the local length.
    pub open_order_count: Option<usize>,
    /// Action intents accepted in host mode (JSON objects), drained by the
    /// embedding host via [`LiveState::take_action`] and dispatched to the
    /// Python services. The model never mutates runtime state from these.
    pub host_actions: std::collections::VecDeque<String>,
    /// Whether the remote link granted a credential that may send control
    /// commands (gateway role `trade`). `false` keeps every control honestly
    /// inert; the gateway re-authorizes each command regardless.
    pub remote_commands_allowed: bool,
    /// Currently pending action intent awaiting backend confirmation (e.g. "start", "stop", "halt").
    pub pending_action: Option<String>,
    /// When `pending_action` was dispatched. Drives [`LiveState::expire_pending_action`]
    /// so an unanswered request cannot pin the button in `STARTING…` forever.
    pub pending_since: Option<std::time::Instant>,
    /// Truthful session timing facts.
    pub started_at: String,
    pub stopped_at: String,
    pub session_duration: String,
    /// Unix epoch seconds when the strategy started (authoritative backend timestamp).
    /// `None` when never started, unavailable, or session is terminal.
    /// Used for client-side elapsed timer computation in `project()`.
    pub start_epoch_secs: Option<f64>,
    /// Truthful counter facts.
    pub signals_generated: usize,
    pub orders_submitted: usize,
    pub orders_pending: usize,
    pub orders_filled: usize,
    pub orders_rejected: usize,
    pub orders_cancelled: usize,
    pub orders_today_count: Option<usize>,
    pub fills_today_count: Option<usize>,
    pub orders_session_scope: String,
    /// Secondary-panel (inspector) drawer state for narrow recomposition.
    pub inspector_open: bool,
    /// Last action feedback note (arm/halt/mode refusals); never fabricated.
    pub action_note: Option<String>,
    /// Async lifecycle progress (START/STOP worker). `stage` is a stable
    /// machine word (`validating`, `probing`, `history`, `sessions`,
    /// `arming`, `disarming`, `timer`, `teardown`, `done`, `cancelled`);
    /// `done`/`total` drive the progress bar (0 when unreported).
    pub lifecycle_stage: String,
    pub lifecycle_detail: String,
    pub lifecycle_done: i64,
    pub lifecycle_total: i64,
    /// Unified eligibility facts (Phase-6/7 backend section). Unreported
    /// until a snapshot carries it — the UI prints "NOT REPORTED".
    pub eligibility: EligibilityFacts,
    /// Explicit operator confirmation dialog open state for LIVE mode.
    pub confirm_dialog_open: bool,
    /// Explicit clock override for deterministic tests (if None, reads system time).
    pub test_clock: Option<String>,
    /// Server code synchronization status ("SERVER CODE: UPDATED" / "NOT UPDATED" / "CHECKING" / "UNKNOWN").
    pub server_code_status: String,
    /// True when snapshot freshness expired or the gateway sent a stale fallback.
    pub snapshot_stale: bool,
    /// Explanation surfaced while last-known data is preserved with STALE branding.
    pub snapshot_stale_reason: String,
    /// Commands transmitted before a link drop whose server outcome is UNKNOWN
    /// and must be reconciled by an authoritative snapshot before retry.
    pub unreconciled_commands: Vec<String>,
    /// Daily auto-start indicator state from the backend snapshot
    /// (`daily_auto_start.state`): 0 disabled, 1 enabled, 2 started today
    /// by the 09:00 schedule, 3 blocked today. Backend facts only — never
    /// inferred from the local session state.
    pub daily_auto_status: i32,
    /// In-flight debounce guard so repeated rapid Auto clicks don't spam RPCs.
    pub daily_auto_pending_at: Option<std::time::Instant>,
}

impl Default for LiveState {
    fn default() -> Self {
        Self {
            mode: ExecMode::Backtest,
            broker: BrokerFacts::default(),
            gates: Vec::new(),
            risk_status: RiskStatus::Ready,
            risk_lines: Vec::new(),
            reconciliation: ReconciliationFacts {
                status: "NOT CONFIGURED".into(),
                blocks_live: true,
                ..ReconciliationFacts::default()
            },
            kill_halted: false,
            websocket: WebSocketFacts {
                status: "CONNECTED".into(),
                latency_ms: Some(42.0),
                channel: "NSE Live".into(),
                timeframe: "15s".into(),
                subscribed_symbols: 1312,
                last_tick_time: "12:14:25".into(),
                reconnect_count: 0,
                last_error: String::new(),
                session_desc: String::new(),
            },
            market_data: MarketDataFacts {
                status: "STREAMING".into(),
                exchange: "NSE Cash".into(),
                timeframe: "15s".into(),
                subscribed_symbols: 1312,
                last_tick_time: "12:14:25".into(),
                freshness_age_s: Some(0.4),
            },
            gateway: GatewayFacts::default(),
            risk_engine: CapitalRiskEngine::default(),
            watchlist_rows: Vec::new(),
            selected_symbol: "NSE:KAYNES".into(),
            filter_chip_index: 0,
            search_query: String::new(),
            session: SessionStatus::Stopped,
            lifecycle: "STOPPED".into(),
            status_reason: String::new(),
            strategies: Vec::new(),
            strategy_index: None,
            symbols: Vec::new(),
            symbol_filter: String::new(),
            timeframes: Vec::new(),
            timeframe_index: None,
            quantity: 0.0,
            live_confirmed: false,
            positions: Vec::new(),
            orders: Vec::new(),
            today_session_date: String::new(),
            fills: Vec::new(),
            pnl: Pnl::default(),
            strategy_facts: None,
            position_facts: None,
            events: Vec::new(),
            event_category: "ALL".into(),
            event_filter: String::new(),
            market_state: DataState::NoData,
            market_symbol: String::new(),
            market_timeframe: String::new(),
            market_last_price: None,
            market_bar_count: 0,
            bars: Vec::new(),
            feed_kind: String::new(),
            capital: CapitalFacts::default(),
            snapshot_time: String::new(),
            store_total: None,
            bridge_wired: false,
            host_mode: false,
            backend_start_blockers: None,
            open_order_count: None,
            host_actions: std::collections::VecDeque::new(),
            remote_commands_allowed: false,
            pending_action: None,
            pending_since: None,
            started_at: "—".into(),
            stopped_at: "—".into(),
            session_duration: "—".into(),
            start_epoch_secs: None,
            signals_generated: 0,
            orders_submitted: 0,
            orders_pending: 0,
            orders_filled: 0,
            orders_rejected: 0,
            orders_cancelled: 0,
            orders_today_count: None,
            fills_today_count: None,
            orders_session_scope: String::new(),
            // The inspector (session setup + LIVE readiness) is the most
            // important panel on an execution workstation, so it starts
            // open; the responsive layer collapses it to a drawer when the
            // viewport cannot fit it beside the workspace.
            inspector_open: true,
            action_note: None,
            lifecycle_stage: String::new(),
            lifecycle_detail: String::new(),
            lifecycle_done: 0,
            lifecycle_total: 0,
            eligibility: EligibilityFacts::default(),
            confirm_dialog_open: false,
            test_clock: None,
            server_code_status: "SERVER CODE: UNKNOWN".to_string(),
            snapshot_stale: false,
            snapshot_stale_reason: String::new(),
            unreconciled_commands: Vec::new(),
            daily_auto_status: 0,
            daily_auto_pending_at: None,
        }
    }
}

/// The five venue gates from `execution.broker.gates.GATE_NAMES` — the LIVE
/// readiness spine. Display rows may append more (STRATEGY, MARKET DATA, …).
pub const VENUE_GATES: [&str; 5] = [
    "BROKER_ADAPTER_READY",
    "CREDENTIALS_READY",
    "ACCOUNT_CONFIRMED",
    "RISK_CONFIGURATION_VALID",
    "EXECUTION_SAFETY_ENABLED",
];

pub fn is_venue_gate_name(name: &str, canonical: &str) -> bool {
    if name.eq_ignore_ascii_case(canonical) {
        return true;
    }
    match canonical {
        "BROKER_ADAPTER_READY" => {
            name.eq_ignore_ascii_case("Broker Connected") || name.eq_ignore_ascii_case("BROKER")
        }
        "CREDENTIALS_READY" => {
            name.eq_ignore_ascii_case("Credentials Valid")
                || name.eq_ignore_ascii_case("CREDENTIALS")
        }
        "ACCOUNT_CONFIRMED" => {
            name.eq_ignore_ascii_case("Account Confirmed")
                || name.eq_ignore_ascii_case("Operator Confirmation")
                || name.eq_ignore_ascii_case("Arming")
        }
        "RISK_CONFIGURATION_VALID" => {
            name.eq_ignore_ascii_case("Risk Engine Ready") || name.eq_ignore_ascii_case("RISK")
        }
        "EXECUTION_SAFETY_ENABLED" => {
            name.eq_ignore_ascii_case("Execution Safety Enabled")
                || name.eq_ignore_ascii_case("EXECUTION")
        }
        _ => false,
    }
}

/// Fixed LIVE event filter buckets (the backend tags every activity entry
/// with exactly one; the UI renders one chip per bucket, never per-row
/// inventions).
pub const EVENT_CATEGORIES: [&str; 6] = [
    "BROKER",
    "MARKET DATA",
    "STRATEGY",
    "ORDERS",
    "RISK",
    "SYSTEM",
];

// ── order pipeline (driven ONLY by the engine's recorded state machine) ────

/// The order lifecycle as `vayren-core/src/order_state.rs` defines it, in the
/// order the engine is allowed to walk them. The UI is a READER of this
/// machine: a step is complete only when the order's own `history` says the
/// engine reached that state. Nothing here is inferred, so the pipeline can
/// never show a step the backend did not actually perform.
pub const ORDER_PIPELINE_STAGES: [&str; 8] = [
    "CREATED",
    "VALIDATED",
    "SUBMITTED",
    "ACKNOWLEDGED",
    "FILLED",
    "REJECTED",
    "CANCELLED",
    "EXPIRED",
];

/// Pipeline step rendered for the selected stock. `reached` is the ENGINE's
/// own verdict for that stage; `current` marks the one live step.
#[derive(Debug, Clone, PartialEq)]
pub struct PipelineStep {
    pub label: &'static str,
    pub reached: bool,
    pub current: bool,
    pub failed: bool,
}

/// Build the pipeline from real facts only.
///
/// `history` is the transition sequence the engine actually recorded;
/// `position_open` / `sl_known` come from the live book. A stage the engine
/// never reached is `reached: false` and renders dim, which is precisely how
/// "do not show a pipeline if its backend state does not exist" is honoured:
/// with no order there is no history, so every step stays unreached.
pub fn order_pipeline(
    order: Option<&OrderRow>,
    signal_present: bool,
    position_open: bool,
    sl_known: bool,
) -> Vec<PipelineStep> {
    let reached: Vec<&str> = order
        .map(|o| o.history.iter().map(String::as_str).collect())
        .unwrap_or_default();
    let contains = |s: &str| reached.iter().any(|r| r.eq_ignore_ascii_case(s));
    let failed = order
        .map(|o| {
            matches!(
                o.status.to_ascii_uppercase().as_str(),
                "REJECTED" | "CANCELLED" | "EXPIRED"
            )
        })
        .unwrap_or(false);

    // The order pipeline proper: engine states only. `signal_present` gates the
    // two pre-order steps, which live OUTSIDE the engine (strategy + risk).
    let mut steps: Vec<PipelineStep> = Vec::new();
    let push = |steps: &mut Vec<PipelineStep>, label: &'static str, reached: bool, failed: bool| {
        steps.push(PipelineStep {
            label,
            reached,
            // `current` is resolved after the walk: exactly ONE step is live,
            // the furthest the engine actually got.
            current: false,
            failed,
        });
    };

    push(
        &mut steps,
        "SIGNAL",
        signal_present || contains("CREATED"),
        false,
    );
    push(
        &mut steps,
        "RISK VALIDATED",
        contains("VALIDATED") || contains("CREATED"),
        false,
    );
    for label in ["CREATED", "SUBMITTED", "ACKNOWLEDGED"] {
        let r = contains(label);
        push(&mut steps, label, r, false);
    }
    // FILLED and the failure states are mutually exclusive outcomes, so only
    // the one the engine actually reached is present.
    if contains("FILLED") || contains("PARTIALLY_FILLED") {
        push(&mut steps, "FILLED", true, false);
    } else if failed {
        let label: &'static str = match order.map(|o| o.status.to_ascii_uppercase()) {
            Some(ref s) if s == "REJECTED" => "REJECTED",
            Some(ref s) if s == "CANCELLED" => "CANCELLED",
            Some(ref s) if s == "EXPIRED" => "EXPIRED",
            _ => "REJECTED",
        };
        push(&mut steps, label, true, true);
    }
    push(&mut steps, "POSITION OPEN", position_open, false);
    if position_open {
        push(&mut steps, "SL PROTECTED", sl_known, false);
    }
    // The live step is the LAST one the engine reached, and a failure is never
    // "current" (it is terminal, and is styled as such). With nothing reached
    // there is no current step at all, so the screen cannot point at a stage
    // the backend never entered.
    if let Some(index) = steps.iter().rposition(|s| s.reached && !s.failed) {
        steps[index].current = true;
    }
    steps
}

impl LiveState {
    /// Does the REAL risk engine agree this row could be sized and sent?
    ///
    /// Used by the READY and RISK BLOCKED filters so both counts come from one
    /// verdict instead of a status string that may lag the capital state. A row
    /// with no entry/stop has nothing to validate, so it is not "blocked" —
    /// it is simply not ready either, and the WAITING bucket owns it.
    pub fn risk_engine_agrees(&self, row: &WatchlistStockRow) -> bool {
        if row.entry_price.is_none() || row.stop_price.is_none() {
            return false;
        }
        self.has_valid_capital()
    }

    // ── derived safety verdicts (fail-closed, computed from facts only) ──

    pub fn selected_strategy(&self) -> Option<&str> {
        self.strategy_index
            .and_then(|i| self.strategies.get(i))
            .map(String::as_str)
    }

    pub fn selected_timeframe(&self) -> Option<&str> {
        self.timeframe_index
            .and_then(|i| self.timeframes.get(i))
            .map(String::as_str)
    }

    pub fn checked_symbols(&self) -> Vec<&str> {
        self.symbols
            .iter()
            .filter(|s| s.checked)
            .map(|s| s.symbol.as_str())
            .collect()
    }

    /// Check if a blocker string represents the operator confirmation / consent / ACCOUNT_CONFIRMED gate.
    pub fn is_confirmation_blocker(b: &str) -> bool {
        let lower = b.to_lowercase();
        lower.contains("live confirmation required")
            || lower.contains("operator consent")
            || lower.contains("disarmed")
            || lower.contains("confirm in start dialog")
    }

    /// Deduplicate blockers list while normalizing prefixes like "START blocked:" and whitespace.
    pub fn deduplicate_blockers(blockers: &[String], status_reason: &str) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        let normalize = |s: &str| -> String {
            s.trim()
                .trim_start_matches("START blocked:")
                .trim_start_matches("start blocked:")
                .trim_start_matches("blocked:")
                .trim_start_matches('•')
                .trim()
                .to_lowercase()
        };
        for b in blockers {
            let b_norm = normalize(b);
            if b_norm.is_empty() {
                continue;
            }
            if !out.iter().any(|existing| normalize(existing) == b_norm) {
                out.push(b.clone());
            }
        }
        let reason_norm = normalize(status_reason);
        if !reason_norm.is_empty()
            && !out
                .iter()
                .any(|existing| normalize(existing) == reason_norm)
        {
            let parts: Vec<&str> = status_reason.split(';').map(|s| s.trim()).collect();
            let all_present = parts.iter().all(|p| {
                let p_norm = normalize(p);
                p_norm.is_empty() || out.iter().any(|existing| normalize(existing) == p_norm)
            });
            if !all_present {
                out.push(status_reason.trim().to_string());
            }
        }
        out
    }

    /// All five named venue gates report READY — never assumed, only facts.
    /// In host mode, if the backend snapshot has evaluated readiness and only
    /// explicit operator consent / account confirmation remains blocking, venue gates are also satisfied.
    pub fn venue_gates_ready(&self) -> bool {
        let market_data_unready = self.gates.iter().any(|g| {
            (g.name.eq_ignore_ascii_case("Market Data Streaming")
                || g.name.eq_ignore_ascii_case("MARKET DATA"))
                && g.status != GateStatus::Ready
                && !g.reason.to_lowercase().contains("market closed")
        });
        if market_data_unready {
            return false;
        }
        let broker_unready = self.gates.iter().any(|g| {
            (g.name.eq_ignore_ascii_case("Broker Connected")
                || g.name.eq_ignore_ascii_case("BROKER_ADAPTER_READY")
                || g.name.eq_ignore_ascii_case("BROKER"))
                && g.status != GateStatus::Ready
        });
        if broker_unready {
            return false;
        }
        let has_all_gates = VENUE_GATES.iter().all(|canonical| {
            if *canonical == "ACCOUNT_CONFIRMED" {
                // Operator confirmation / arming is performed during the START confirmation flow
                return true;
            }
            self.gates
                .iter()
                .any(|g| is_venue_gate_name(&g.name, canonical) && g.status == GateStatus::Ready)
        });
        if has_all_gates {
            return true;
        }
        if self.host_mode {
            if let Some(blockers) = &self.backend_start_blockers {
                return blockers.is_empty()
                    || blockers.iter().all(|s| {
                        Self::is_confirmation_blocker(s)
                            || s.to_lowercase().contains("market closed")
                    });
            }
        }
        false
    }

    /// Extract all active unready gate reasons for truthful operator reporting.
    pub fn venue_unready_blockers(&self) -> Vec<String> {
        let mut list = Vec::new();
        if let Some(blockers) = &self.backend_start_blockers {
            for b in blockers {
                if !Self::is_confirmation_blocker(b)
                    && !b.to_lowercase().contains("market closed")
                    && !list.contains(b)
                {
                    list.push(b.clone());
                }
            }
        }
        for gate in &self.gates {
            if gate.name.eq_ignore_ascii_case("Operator Confirmation")
                || gate.name.eq_ignore_ascii_case("ACCOUNT_CONFIRMED")
                || gate.name.eq_ignore_ascii_case("Arming")
            {
                continue;
            }
            if gate.status != GateStatus::Ready {
                if (gate.name.eq_ignore_ascii_case("Market Data Streaming")
                    || gate.name.eq_ignore_ascii_case("MARKET DATA"))
                    && gate.reason.to_lowercase().contains("market closed")
                {
                    continue;
                }
                let desc = if !gate.reason.is_empty() {
                    format!("{}: {}", gate.name, gate.reason)
                } else {
                    format!("{}: NOT READY", gate.name)
                };
                if !list.iter().any(|b| b.contains(&gate.name)) {
                    list.push(desc);
                }
            }
        }
        list
    }

    /// Capital sufficiency check: in LIVE mode, broker capital must be explicitly
    /// reported and positive (> 0). In non-live modes, broker capital is preferred,
    /// or a valid configured capital / positive risk engine capital when source is not broker.
    pub fn has_valid_capital(&self) -> bool {
        if self.mode == ExecMode::Live {
            self.capital.broker_capital.map_or(false, |c| c > 0.0)
        } else if let Some(bc) = self.capital.broker_capital {
            bc > 0.0
        } else if let Some(cc) = self.capital.configured_capital {
            cc > 0.0
        } else if self.capital.source != "broker" && self.risk_engine.raw_capital > 0.0 {
            true
        } else {
            false
        }
    }

    /// The venue's own reconciliation verdict, as a blocker line.
    ///
    /// The venue says whether its books agree (`blocks_live`). When they do
    /// not, that is a blocker the operator must SEE — with the venue's own
    /// reason — even when the backend's blocker list did not repeat it.
    /// `None` when the reconciliation is healthy or was never reported.
    fn reconciliation_blocker(&self) -> Option<String> {
        let r = &self.reconciliation;
        if !r.blocks_live {
            return None;
        }
        let status = r.status.trim();
        if status.is_empty() || status == "NOT REPORTED" || status == "NOT CONFIGURED" {
            return None;
        }
        let mut text = String::from("reconciliation blocks live");
        let reason = r.reason.trim();
        if !reason.is_empty() {
            // The blocker list renders elided, so the line is bounded: the
            // reason must fit on one row without cutting the status word.
            const MAX_REASON: usize = 88;
            let mut shown: String = reason.chars().take(MAX_REASON).collect();
            if reason.chars().count() > MAX_REASON {
                shown.push('…');
            }
            text.push_str(" — ");
            text.push_str(&shown);
        }
        Some(text)
    }

    /// Setup + venue validation, mirroring the service `validate()` order.
    /// An unconnected bridge always blocks (no fake enabled states). In host
    /// mode the backend's verdict is authoritative when present (same
    /// contract the legacy workspace consumed: `start_blockers` from the
    /// service, `status_reason` shown beside them).
    pub fn start_blockers(&self) -> Vec<String> {
        if self.host_mode {
            if let Some(blockers) = &self.backend_start_blockers {
                let mut list = blockers.clone();
                // Market closed is never a start blocker under Always-On Engine architecture
                list.retain(|b| !b.to_lowercase().contains("market closed"));
                if self.live_confirmed || self.session == SessionStatus::Running {
                    list.retain(|b| !Self::is_confirmation_blocker(b));
                }
                if self.mode == ExecMode::Live {
                    if let Some(gate) = self.gates.iter().find(|g| {
                        (g.name.eq_ignore_ascii_case("Market Data Streaming")
                            || g.name.eq_ignore_ascii_case("MARKET DATA"))
                            && g.status != GateStatus::Ready
                            && !g.reason.to_lowercase().contains("market closed")
                    }) {
                        let msg = if !gate.reason.is_empty() {
                            format!("market data streaming is not ready: {}", gate.reason)
                        } else {
                            "market data streaming is not ready (see LIVE READINESS)".to_string()
                        };
                        if !list.iter().any(|b| b.contains("market data")) {
                            list.push(msg);
                        }
                    }
                }
                // The venue's reconciliation verdict is its OWN truth: a
                // blocking reconciliation must be visible even when the
                // backend's list did not repeat it (otherwise the screen can
                // read "READY TO START" while the venue blocks live).
                if let Some(line) = self.reconciliation_blocker() {
                    if !list.iter().any(|b| b.contains("reconciliation")) {
                        list.push(line);
                    }
                }
                return list;
            }
        }
        let mut blockers: Vec<String> = Vec::new();
        if let Some(line) = self.reconciliation_blocker() {
            blockers.push(line);
        }
        if self.selected_strategy().is_none() {
            blockers.push("no strategy selected".into());
        }
        if self.checked_symbols().is_empty() {
            blockers.push("no symbols selected (pick from Market Watchlist)".into());
        }
        if self.selected_timeframe().is_none() {
            blockers.push("no timeframe selected".into());
        }
        if self.quantity <= 0.0 {
            blockers.push("quantity must be positive".into());
        }
        if self.mode == ExecMode::Live {
            if let Some(gate) = self.gates.iter().find(|g| {
                (g.name.eq_ignore_ascii_case("Market Data Streaming")
                    || g.name.eq_ignore_ascii_case("MARKET DATA"))
                    && g.status != GateStatus::Ready
                    && !g.reason.to_lowercase().contains("market closed")
            }) {
                let msg = if !gate.reason.is_empty() {
                    format!("market data streaming is not ready: {}", gate.reason)
                } else {
                    "market data streaming is not ready (see LIVE READINESS)".to_string()
                };
                blockers.push(msg);
            }
            if !self.venue_gates_ready() {
                let unready = self.venue_unready_blockers();
                if unready.is_empty() {
                    blockers.push("live gates not satisfied (see LIVE READINESS)".into());
                } else {
                    for u in unready {
                        if !blockers.contains(&u) {
                            blockers.push(u);
                        }
                    }
                }
            }
            if !self.live_confirmed {
                blockers.push("live confirmation required (explicit operator consent)".into());
            }
        }
        if !self.bridge_wired {
            blockers.push("execution backend not connected".into());
        }
        blockers
    }

    pub fn can_start(&self) -> bool {
        matches!(self.session, SessionStatus::Stopped | SessionStatus::Error)
            && self.bridge_wired
            && !self.snapshot_stale
            && self.unreconciled_commands.is_empty()
            && self.start_blockers().is_empty()
            && self.pending_action.is_none()
    }

    /// Whether the START control accepts a click: a stopped (or errored)
    /// session with no action in flight and an attached backend. Blockers do
    /// NOT disable it — pressing START while blocked is how the operator gets
    /// the exact reason, and `start()` records it instead of doing nothing.
    pub fn start_clickable(&self) -> bool {
        matches!(self.session, SessionStatus::Stopped | SessionStatus::Error)
            && self.bridge_wired
            && !self.snapshot_stale
            && self.unreconciled_commands.is_empty()
            && self.pending_action.is_none()
    }

    pub fn can_stop(&self) -> bool {
        matches!(
            self.session,
            SessionStatus::Running | SessionStatus::Starting
        ) && self.pending_action.as_deref() != Some("stop")
            && self.session != SessionStatus::Stopping
    }

    // ── actions (validate centrally; Slint only reports intent) ──────────

    /// Drain the next host action intent (JSON), if one was accepted.
    pub fn take_action(&mut self) -> Option<String> {
        self.host_actions.pop_front()
    }

    /// Drain EVERY queued host action in the order the operator produced it.
    ///
    /// Hosts must dispatch a batch through one ordered worker, never one
    /// concurrent thread per action: threads race for the backend lock, the
    /// service then applies intents in an arbitrary order, and a
    /// latest-wins sequence guard then paints a snapshot the backend does not
    /// actually hold. One queue, one order, one truth.
    pub fn drain_actions(&mut self) -> Vec<String> {
        self.host_actions.drain(..).collect()
    }

    /// Re-queue an action at the front (host buffer was too small).
    pub fn push_front_action(&mut self, action: String) {
        self.host_actions.push_front(action);
    }

    /// Public entry for host wiring intents that are always forwarded.
    pub fn push_host_action(&mut self, action: serde_json::Value) {
        self.push_action(action);
    }

    fn push_action(&mut self, action: serde_json::Value) {
        if let Ok(text) = serde_json::to_string(&action) {
            self.host_actions.push_back(text);
        }
    }

    /// The setup payload mirrors the legacy workspace's `setup_changed` dict:
    /// the full current selection, emitted after every accepted edit.
    fn push_setup_action(&mut self) {
        if !self.host_mode {
            return;
        }
        let checked = self.checked_symbols();
        let mut map = serde_json::Map::new();
        map.insert("action".into(), serde_json::json!("setup"));
        map.insert(
            "strategy_name".into(),
            serde_json::json!(self.selected_strategy().unwrap_or("")),
        );
        map.insert(
            "timeframe".into(),
            serde_json::json!(self.selected_timeframe().unwrap_or("")),
        );
        map.insert("quantity".into(), serde_json::json!(self.quantity));
        map.insert("symbols".into(), serde_json::json!(checked));
        self.push_action(serde_json::Value::Object(map));
    }

    pub fn set_mode(&mut self, mode: ExecMode) {
        if mode == self.mode {
            return;
        }
        if self.can_stop() {
            self.action_note = Some("stop the running session before changing mode".into());
            return;
        }
        if self.host_mode {
            // The backend owns the effective mode (resolve_mode semantics):
            // report the request; the next snapshot reflects what was
            // actually accepted — never a locally claimed mode.
            self.push_action(serde_json::json!({"action": "mode", "mode": mode.label()}));
            self.action_note = Some(format!(
                "{} mode requested — awaiting backend",
                mode.label()
            ));
            return;
        }
        if mode == ExecMode::Live && !self.venue_gates_ready() {
            // Mirrors resolve_mode: LIVE without every gate fails to PAPER
            // semantics — recorded, never silently accepted.
            self.live_confirmed = false;
            self.action_note =
                Some("LIVE refused — venue gates not satisfied (see LIVE READINESS)".into());
            return;
        }
        self.mode = mode;
        if mode != ExecMode::Live {
            self.live_confirmed = false;
        }
        self.action_note = None;
    }

    /// Persistent LIVE authorization ("LIVE ARMED") — the one-click consent
    /// control that replaces the per-START confirmation modal.
    ///
    /// Arming is explicit and persists until STOP (which always disarms) or
    /// the operator toggles it off. It never starts execution by itself:
    /// START is still a separate click and every venue gate/blocker is still
    /// enforced by the backend. In host mode the arm is also persisted in
    /// the backend (``confirm_live`` action) so a gateway restart cannot
    /// silently forget the operator's authorization.
    pub fn confirm_live(&mut self) {
        if self.mode != ExecMode::Live {
            self.action_note = Some("LIVE ARMED requires LIVE execution mode".into());
            return;
        }
        if !self.venue_gates_ready() {
            self.action_note =
                Some("LIVE ARMED refused — venue safety gates are not satisfied".into());
            return;
        }
        self.live_confirmed = true;
        self.confirm_dialog_open = false;
        self.action_note = Some("LIVE ARMED — starting execution".into());
        if self.host_mode {
            self.push_action(serde_json::json!({"action": "confirm_live"}));
            if self.can_start() {
                self.start();
            }
        }
    }

    pub fn open_confirm_dialog(&mut self) {
        if self.mode == ExecMode::Live && !self.live_confirmed {
            self.confirm_dialog_open = true;
        }
    }

    pub fn close_confirm_dialog(&mut self) {
        self.confirm_dialog_open = false;
        self.action_note = Some("LIVE execution cancelled by operator.".into());
    }

    /// Toggle persistent LIVE authorization OFF without touching a running
    /// session. The backend mirrors this: no new order can dispatch while
    /// disarmed, but existing working orders stay tracked (never cancelled).
    pub fn disarm_live(&mut self) {
        self.live_confirmed = false;
        self.confirm_dialog_open = false;
        self.action_note = Some("LIVE DISARMED — ARM required before the next START".into());
        if self.host_mode {
            self.push_action(serde_json::json!({"action": "disarm_live"}));
        }
    }

    /// ⏰ Auto indicator tap: toggle the standing daily auto-start
    /// preference on the backend (09:00 IST scheduled START on eligible
    /// trading days). Toggling off is the explicit revoke; a normal manual
    /// STOP never touches this preference. The indicator state itself only
    /// changes when the next backend snapshot confirms it.
    pub fn toggle_daily_auto_start(&mut self) {
        if self
            .daily_auto_pending_at
            .is_some_and(|t| t.elapsed() < std::time::Duration::from_millis(2500))
        {
            self.action_note = Some("daily auto-start toggle already in flight…".into());
            return;
        }
        let currently_on = self.daily_auto_status != 0;
        self.daily_auto_pending_at = Some(std::time::Instant::now());
        self.action_note = Some(if currently_on {
            "daily auto-start DISABLED — no scheduled 09:00 STARTs".into()
        } else {
            "daily auto-start ENABLED — next eligible 09:00 IST scheduled START".into()
        });
        if self.host_mode {
            self.push_action(serde_json::json!({
                "action": "set_daily_auto_start",
                "enabled": !currently_on,
            }));
        }
    }

    pub fn select_watchlist_symbol(&mut self, symbol: &str) {
        if !symbol.trim().is_empty() {
            self.selected_symbol = symbol.to_string();
            if self.host_mode {
                self.push_action(serde_json::json!({
                    "action": "select_symbol",
                    "symbol": symbol,
                }));
            }
        }
    }

    pub fn set_filter_chip(&mut self, chip: usize) {
        self.filter_chip_index = chip;
    }

    pub fn set_watchlist_search(&mut self, query: &str) {
        self.search_query = query.to_lowercase();
    }

    pub fn select_strategy(&mut self, index: usize) {
        if index < self.strategies.len() {
            self.strategy_index = Some(index);
        } else {
            self.strategy_index = None;
        }
        self.symbols.clear();
        self.store_total = None;
        self.watchlist_rows.clear();
        self.selected_symbol.clear();
        self.action_note = None;
        self.push_setup_action();
    }

    pub fn select_strategy_value(&mut self, value: &str) {
        let trimmed = value.trim();
        if trimmed.is_empty()
            || trimmed == "— Select Strategy —"
            || trimmed == "Select Strategy"
            || trimmed == "None Selected"
            || trimmed == "—"
        {
            self.strategy_index = None;
            self.symbols.clear();
            self.store_total = None;
            self.watchlist_rows.clear();
            self.selected_symbol.clear();
            self.action_note = None;
            self.push_setup_action();
            return;
        }
        if let Some(i) = self.strategies.iter().position(|s| {
            s == value
                || s.eq_ignore_ascii_case(value)
                || s.replace([' ', '_'], "-").eq_ignore_ascii_case(value)
        }) {
            self.select_strategy(i);
        } else {
            self.strategy_index = None;
            self.symbols.clear();
            self.store_total = None;
            self.watchlist_rows.clear();
            self.selected_symbol.clear();
            self.action_note = None;
            self.push_setup_action();
        }
    }

    pub fn refresh_universe(&mut self) {
        if self.host_mode {
            self.push_action(serde_json::json!({"action": "refresh"}));
        }
    }

    pub fn universe_exchange(&self) -> String {
        self.symbols
            .iter()
            .find_map(|s| {
                if s.symbol.contains(':') {
                    Some(s.symbol.split(':').next().unwrap_or("NSE").to_string())
                } else {
                    None
                }
            })
            .unwrap_or_else(|| "NSE".to_string())
    }

    pub fn toggle_symbol(&mut self, index: usize) {
        // Universe configuration is disabled until a strategy is selected:
        // a check with no owning strategy could never be saved anywhere
        // honest, so it is refused here as well as in the backend.
        if self.selected_strategy().is_none() {
            return;
        }
        if let Some(pick) = self.symbols.get_mut(index) {
            pick.checked = !pick.checked;
            self.action_note = None;
            self.push_setup_action();
        }
    }

    /// Explicit universe save: re-sends the current selection as a setup
    /// action so the backend validates + persists it and the next snapshot
    /// confirms. Toggles already auto-save; this is the operator's
    /// deliberate "persist now" gesture with backend confirmation.
    pub fn save_universe(&mut self) {
        if self.selected_strategy().is_none() {
            return;
        }
        self.action_note = None;
        self.push_setup_action();
    }

    pub fn set_symbol_filter(&mut self, filter: &str) {
        self.symbol_filter = filter.to_lowercase();
    }

    pub fn select_timeframe(&mut self, index: usize) {
        if index < self.timeframes.len() {
            self.timeframe_index = Some(index);
            self.action_note = None;
            self.push_setup_action();
        }
    }

    pub fn select_timeframe_value(&mut self, value: &str) {
        if let Some(i) = self.timeframes.iter().position(|t| t == value) {
            self.select_timeframe(i);
        }
    }

    pub fn refresh_broker_capital(&mut self) {
        self.push_action(serde_json::json!({"action": "refresh_capital"}));
    }

    /// Quantity edits parse honestly: garbage is rejected with a note, the
    /// old value survives; execution calculations are never recomputed here.
    /// The projection renders grouped thousands ("1,250.00"), so separators
    /// are stripped before parsing — otherwise re-committing the displayed
    /// value fails. Zero is rejected: the service raises on it, which used
    /// to degrade the whole page over a typo.
    pub fn set_quantity(&mut self, raw: &str) {
        let digits: String = raw
            .trim()
            .chars()
            .filter(|c| !matches!(c, ',' | '_' | ' '))
            .collect();
        match digits.parse::<f64>() {
            Ok(v) if v.is_finite() && v > 0.0 => {
                self.quantity = v;
                self.action_note = None;
                self.push_setup_action();
            }
            _ => self.action_note = Some("invalid quantity — value must be a number > 0".into()),
        }
    }

    pub fn toggle_inspector(&mut self) {
        self.inspector_open = !self.inspector_open;
    }

    pub fn start(&mut self) {
        if !self.bridge_wired {
            self.action_note = Some(NO_BACKEND_NOTE.into());
            return;
        }
        if self.session == SessionStatus::Running
            || self.session == SessionStatus::Starting
            || self.pending_action.is_some()
        {
            // One action in flight at a time. A second click is a no-op, NOT
            // a second request — the backend must never see two starts.
            return;
        }
        // START is the single LIVE authorization click — no separate ARM step.
        // Venue safety gates still refuse an unready venue; once ready we arm
        // (host mode queues confirm_live) and START carries confirmed=true.
        if self.mode == ExecMode::Live && !self.live_confirmed {
            if !self.venue_gates_ready() {
                let unready = self.venue_unready_blockers();
                let note = if unready.is_empty() {
                    "START BLOCKED: live safety gates not satisfied (see LIVE READINESS)".into()
                } else if unready.len() == 1 {
                    format!("START BLOCKED: {}", unready[0])
                } else {
                    format!(
                        "START BLOCKED: {}",
                        unready
                            .iter()
                            .enumerate()
                            .map(|(i, b)| format!("[{}] {}", i + 1, b))
                            .collect::<Vec<_>>()
                            .join(" · ")
                    )
                };
                self.action_note = Some(note);
                return;
            }
            self.confirm_dialog_open = true;
            self.action_note =
                Some("Explicit operator confirmation required for LIVE execution.".into());
            return;
        }
        // Start safety check: consult can_start() and backend blockers
        if !self.can_start() {
            let blockers = self.start_blockers();
            let note = if blockers.is_empty() {
                "START BLOCKED: preconditions not met".into()
            } else if blockers.len() == 1 {
                format!("START BLOCKED: {}", blockers[0])
            } else {
                format!(
                    "START BLOCKED: {}",
                    blockers
                        .iter()
                        .enumerate()
                        .map(|(i, b)| format!("[{}] {}", i + 1, b))
                        .collect::<Vec<_>>()
                        .join(" · ")
                )
            };
            self.action_note = Some(note);
            return;
        }
        if self.host_mode {
            // Never optimistically mark RUNNING before backend confirmation
            self.session = SessionStatus::Starting;
            self.set_pending("start");
            self.lifecycle_stage = "accepted".into();
            self.lifecycle_detail = "waiting for gateway acknowledgement".into();
            self.lifecycle_done = 0;
            self.lifecycle_total = 0;
            let confirmed = match self.mode {
                ExecMode::Live => true, // Operator clicking START in Live mode explicitly confirms execution
                _ => true,
            };
            self.push_action(serde_json::json!({
                "action": "start",
                "confirmed": confirmed,
            }));
            self.action_note = Some("start requested — awaiting confirmation".into());
            return;
        }
        self.session = SessionStatus::Starting;
        self.action_note = Some("start requested — awaiting engine bridge".into());
    }

    /// Record a pending action and stamp its dispatch time so a backend that
    /// never answers cannot strand the button in `STARTING…` forever.
    fn set_pending(&mut self, action: &str) {
        self.pending_action = Some(action.to_string());
        self.pending_since = Some(std::time::Instant::now());
    }

    /// Restart the pending-action timeout window while the backend is still
    /// answering with progress (broker auth, socket setup, per-session build).
    /// The timeout must only fire when the gateway goes genuinely silent — a
    /// slow START must never be reported as "backend did not answer".
    pub fn touch_pending(&mut self) {
        if self.pending_action.is_some() {
            self.pending_since = Some(std::time::Instant::now());
        }
    }

    /// Drop a pending action whose backend never answered. Returns `true` when
    /// something was actually cleared, so the host can repaint.
    ///
    /// Without this a lost/failed answer pinned `pending_action` for the life
    /// of the process: START re-read as `STARTING…` forever and STOP/HALT
    /// stayed disabled because `can_start`/`can_stop` both test it.
    pub fn expire_pending_action(&mut self) -> bool {
        let expired = match self.pending_since {
            Some(at) => at.elapsed() >= PENDING_ACTION_TIMEOUT,
            None => false,
        };
        if expired {
            let was_action = self.pending_action.take();
            self.pending_since = None;
            if self.session == SessionStatus::Starting {
                self.session = SessionStatus::Error;
                self.action_note = Some(
                    "START timed out — backend did not answer (check connection / gateway)".into(),
                );
            } else if self.session == SessionStatus::Stopping {
                self.session = SessionStatus::Error;
                self.action_note =
                    Some("STOP timed out — engine state uncertain, do not assume stopped!".into());
            } else {
                if self.session == SessionStatus::Running {
                    self.session = SessionStatus::Stopped;
                }
                self.action_note = Some(format!(
                    "{} timed out — backend did not answer",
                    was_action.as_deref().unwrap_or("request")
                ));
            }
        }
        expired
    }

    /// Compute elapsed seconds since the strategy start epoch using `wall_now_secs`.
    /// Returns `None` when no valid start epoch is held or the clock appears to
    /// have gone backwards (protects against bogus display values).
    /// `wall_now_secs` is passed in rather than read from `SystemTime` so that
    /// tests can inject any clock value without side-effects.
    pub fn elapsed_secs_since_start(&self, wall_now_secs: f64) -> Option<u64> {
        let epoch = self.start_epoch_secs?;
        if epoch <= 0.0 || wall_now_secs < epoch {
            return None;
        }
        Some((wall_now_secs - epoch).max(0.0) as u64)
    }

    pub fn stop(&mut self) {
        if !self.bridge_wired {
            self.action_note = Some(NO_BACKEND_NOTE.into());
            return;
        }
        if !self.can_stop() {
            return;
        }
        if self.host_mode {
            self.session = SessionStatus::Stopping;
            self.live_confirmed = false;
            self.confirm_dialog_open = false;
            self.set_pending("stop");
            self.lifecycle_stage = "disarming".into();
            self.lifecycle_detail = "STOP requested — disarming before teardown".into();
            self.lifecycle_done = 0;
            self.lifecycle_total = 0;
            self.push_action(serde_json::json!({"action": "stop"}));
            self.action_note = Some("stop requested — disarming and halting engine".into());
            return;
        }
        self.session = SessionStatus::Stopping;
        self.live_confirmed = false;
        self.confirm_dialog_open = false;
        self.action_note = Some("stop requested — halting ticks".into());
    }

    pub fn set_event_category(&mut self, kind: &str) {
        self.event_category = kind.to_string();
    }

    /// Drop the UI event history ONLY — backend trading state (sessions,
    /// positions, orders, journal) is untouched; this never queues a host
    /// action because there is nothing for the backend to do.
    pub fn clear_events(&mut self) {
        self.events.clear();
    }

    // ── host bridge ingest (the legacy app's live-state provider → here) ─────

    /// Apply one backend snapshot from the real live-state provider
    /// (`bootstrap._live_state_provider` schema — the SAME dict the retained
    /// legacy workspace consumed). Defensive: missing/mistyped keys degrade to
    /// honest absence, never invented facts. Numbers arrive raw; ALL
    /// formatting/derivation happens here. Sets `host_mode` + `bridge_wired`.
    pub fn apply_snapshot(&mut self, v: &serde_json::Value) {
        self.host_mode = true;
        self.bridge_wired = true;

        if let Some(mode) = v.get("mode").and_then(|m| m.as_str()) {
            self.mode = match mode {
                "LIVE" => ExecMode::Live,
                _ => ExecMode::Backtest,
            };
            if self.mode != ExecMode::Live {
                self.live_confirmed = false;
            }
        }
        if let Some(b) = v.get("broker") {
            self.broker.name = str_of(b, "name");
            self.broker.status = str_of(b, "status");
            self.broker.reason = str_of(b, "reason");
            self.broker.environment = str_of(b, "environment");
            self.broker.connected = b.get("connected").and_then(|c| c.as_bool());
            self.broker.latency_ms = b.get("latency_ms").and_then(|c| c.as_f64());
            self.broker.last_heartbeat = str_of(b, "last_heartbeat");
            self.broker.capabilities = str_vec_of(b, "capabilities");
            self.broker.account_id = str_of(b, "account_id");
        }
        if let Some(gs) = v.get("gates").and_then(|g| g.as_array()) {
            self.gates = gs
                .iter()
                .filter_map(|g| {
                    let name = str_of(g, "name");
                    if name.is_empty() {
                        return None;
                    }
                    Some(Gate {
                        status: match str_of(g, "status").as_str() {
                            "READY" => GateStatus::Ready,
                            "NOT READY" => GateStatus::NotReady,
                            "WARNING" => GateStatus::Warning,
                            "BLOCKED" => GateStatus::Blocked,
                            "NOT CONFIGURED" => GateStatus::NotConfigured,
                            _ => GateStatus::Unknown,
                        },
                        name,
                        reason: str_of(g, "reason"),
                    })
                })
                .collect();
        }
        if let Some(s) = v.get("session_status").and_then(|s| s.as_str()) {
            let new_session = match s {
                "RUNNING" => Some(SessionStatus::Running),
                "STARTING" => Some(SessionStatus::Starting),
                "STOPPING" => Some(SessionStatus::Stopping),
                "HALTED" => Some(SessionStatus::Halted),
                "ERROR" => Some(SessionStatus::Error),
                "STOPPED" => Some(SessionStatus::Stopped),
                _ => None,
            };
            if let Some(ns) = new_session {
                let status_reason = v
                    .get("status_reason")
                    .and_then(|r| r.as_str())
                    .unwrap_or("");
                let is_start_refusal = status_reason.starts_with("START blocked")
                    || status_reason.starts_with("start blocked");
                let update_session = match (self.pending_action.as_deref(), ns) {
                    (Some("start"), SessionStatus::Stopped) => is_start_refusal,
                    (Some("stop"), SessionStatus::Running | SessionStatus::Starting) => false,
                    (Some("halt"), SessionStatus::Running | SessionStatus::Starting) => false,
                    _ => true,
                };
                if update_session {
                    self.session = ns;
                    if ns == SessionStatus::Starting
                        && self.pending_action.as_deref() == Some("start")
                    {
                        self.pending_since = Some(std::time::Instant::now());
                        self.action_note =
                            Some("START in progress — initializing live engine".into());
                    }
                    if matches!(
                        ns,
                        SessionStatus::Running | SessionStatus::Halted | SessionStatus::Error
                    ) || (ns == SessionStatus::Stopped
                        && (self.pending_action.as_deref() != Some("start") || is_start_refusal))
                    {
                        self.pending_action = None;
                        self.pending_since = None;
                    }
                    if self.mode == ExecMode::Live {
                        if ns == SessionStatus::Running {
                            self.live_confirmed = true;
                        } else if matches!(
                            ns,
                            SessionStatus::Stopped | SessionStatus::Halted | SessionStatus::Error
                        ) {
                            if self.pending_action.as_deref() != Some("start") {
                                self.live_confirmed = false;
                            }
                        }
                    }
                }
            }
        }
        if self.mode == ExecMode::Live {
            if v.get("live_armed") == Some(&serde_json::Value::Bool(true)) {
                self.live_confirmed = true;
            } else if v.get("live_armed") == Some(&serde_json::Value::Bool(false))
                && !matches!(self.session, SessionStatus::Running)
                && self.pending_action.as_deref() != Some("start")
            {
                self.live_confirmed = false;
            }
        }
        if v.get("status_reason").is_some() {
            self.status_reason = str_of(v, "status_reason");
        }
        if let Some(auto) = v.get("daily_auto_start") {
            let state_word = auto.get("state").and_then(|s| s.as_str()).unwrap_or("");
            let pref_enabled = auto
                .get("preference_enabled")
                .and_then(|b| b.as_bool())
                .unwrap_or(false);
            self.daily_auto_status = daily_auto_status_code(state_word, pref_enabled);
            self.daily_auto_pending_at = None;
        }
        if let Some(k) = v.get("kill") {
            if let Some(h) = k.get("halted").and_then(|h| h.as_bool()) {
                self.kill_halted = h;
            }
        }
        if let Some(n) = v.get("open_orders").and_then(|n| n.as_u64()) {
            self.open_order_count = Some(n as usize);
        }
        if let Some(list) = v.get("start_blockers").and_then(|a| a.as_array()) {
            self.backend_start_blockers = Some(list.iter().map(value_to_text).collect());
        }
        if let Some(list) = v.get("lifecycle") {
            self.lifecycle = value_to_text(list);
        }
        if let Some(st) = v.get("session_timing") {
            let started = str_of(st, "started_at");
            if !started.is_empty() {
                self.started_at = started;
            }
            let stopped = str_of(st, "stopped_at");
            if !stopped.is_empty() {
                self.stopped_at = stopped;
            }
            let dur = str_of(st, "duration");
            if !dur.is_empty() {
                self.session_duration = dur;
            }
            // Authoritative backend start epoch for client-side elapsed timer.
            // Accept only a valid positive epoch; never invent one.
            if let Some(epoch) = st.get("start_epoch").and_then(|e| e.as_f64()) {
                if epoch > 0.0 {
                    self.start_epoch_secs = Some(epoch);
                }
            }
            // Clear the live epoch when the backend confirms the session is terminal
            // (STOPPED / ERROR / HALTED).  `started_at` + `session_duration` hold
            // the final facts for display; the elapsed counter must not keep ticking.
            let is_terminal = matches!(
                str_of(v, "session_status").as_str(),
                "STOPPED" | "ERROR" | "HALTED"
            );
            if is_terminal && !matches!(self.session, SessionStatus::Running) {
                self.start_epoch_secs = None;
            }
        } else if let Some(s) = v.get("strategy") {
            let started = str_of(s, "started_at");
            if !started.is_empty() && (self.started_at.is_empty() || self.started_at == "—") {
                self.started_at = started;
            }
            let stopped = str_of(s, "stopped_at");
            if !stopped.is_empty() && (self.stopped_at.is_empty() || self.stopped_at == "—") {
                self.stopped_at = stopped;
            }
            let dur = str_of(s, "duration");
            if !dur.is_empty() && (self.session_duration.is_empty() || self.session_duration == "—")
            {
                self.session_duration = dur;
            }
        }
        if let Some(sg) = v.get("signals_generated").and_then(|n| n.as_u64()) {
            self.signals_generated = sg as usize;
        }
        if let Some(os) = v.get("orders_submitted").and_then(|n| n.as_u64()) {
            self.orders_submitted = os as usize;
        }
        if let Some(op) = v.get("orders_pending").and_then(|n| n.as_u64()) {
            self.orders_pending = op as usize;
        }
        if let Some(of) = v.get("orders_filled").and_then(|n| n.as_u64()) {
            self.orders_filled = of as usize;
        }
        if let Some(or) = v.get("orders_rejected").and_then(|n| n.as_u64()) {
            self.orders_rejected = or as usize;
        }
        if let Some(oc) = v.get("orders_cancelled").and_then(|n| n.as_u64()) {
            self.orders_cancelled = oc as usize;
        }
        if let Some(ot) = v.get("orders_today_count").and_then(|n| n.as_u64()) {
            self.orders_today_count = Some(ot as usize);
        }
        if let Some(ft) = v.get("fills_today_count").and_then(|n| n.as_u64()) {
            self.fills_today_count = Some(ft as usize);
        }
        if let Some(scope) = v.get("orders_session_scope").and_then(|s| s.as_str()) {
            self.orders_session_scope = scope.to_string();
        }

        if let Some(strat) = v.get("strategy").and_then(|s| s.as_object()) {
            if self.orders_submitted == 0 {
                if let Some(os) = strat
                    .get("orders_submitted")
                    .or_else(|| strat.get("orders_submitted_count"))
                    .and_then(|n| n.as_u64())
                {
                    self.orders_submitted = os as usize;
                }
            }
            if self.orders_filled == 0 {
                if let Some(of) = strat
                    .get("orders_filled")
                    .or_else(|| strat.get("orders_filled_count"))
                    .or_else(|| strat.get("signals_executed"))
                    .and_then(|n| n.as_u64())
                {
                    self.orders_filled = of as usize;
                }
            }
            if self.orders_rejected == 0 {
                if let Some(or) = strat
                    .get("orders_rejected")
                    .or_else(|| strat.get("orders_rejected_count"))
                    .or_else(|| strat.get("signals_rejected"))
                    .and_then(|n| n.as_u64())
                {
                    self.orders_rejected = or as usize;
                }
            }
            if self.orders_pending == 0 {
                if let Some(op) = strat
                    .get("orders_pending")
                    .or_else(|| strat.get("orders_working_count"))
                    .and_then(|n| n.as_u64())
                {
                    self.orders_pending = op as usize;
                }
            }
        }

        // ── unified eligibility (Phase-6/7 backend section) ──
        // The whole section is optional: older backends and degraded
        // snapshots carry no eligibility, and the UI must print
        // "NOT REPORTED" rather than invent a verdict. Every field below
        // is backend text passed through verbatim.
        if let Some(e) = v.get("eligibility").and_then(|e| e.as_object()) {
            let mut facts = EligibilityFacts {
                reported: true,
                enforcement: e
                    .get("enforcement")
                    .and_then(|b| b.as_bool())
                    .unwrap_or(false),
                ..EligibilityFacts::default()
            };
            if let Some(system) = e.get("system").and_then(|s| s.as_object()) {
                let final_label = map_str(system, "final");
                facts.final_label = if final_label.is_empty() {
                    "NOT REPORTED".into()
                } else {
                    final_label
                };
                facts.final_tone = match facts.final_label.as_str() {
                    "TRADING_ALLOWED" => 1,
                    "TRADING_BLOCKED" => 3,
                    _ => 0,
                };
                facts.reason = map_str(system, "reason");
                facts.market = map_str(system, "market_data");
                if facts.market.is_empty() {
                    facts.market = "—".into();
                }
                facts.execution = map_str(system, "execution");
                if facts.execution.is_empty() {
                    facts.execution = "—".into();
                }
                facts.risk = map_str(system, "risk");
                if facts.risk.is_empty() {
                    facts.risk = "—".into();
                }
            }
            if let Some(strategy) = e.get("strategy").and_then(|s| s.as_object()) {
                let total = strategy.get("TOTAL").and_then(|n| n.as_u64()).unwrap_or(0);
                let ready = strategy.get("READY").and_then(|n| n.as_u64()).unwrap_or(0);
                let blocked: u64 = ["BLOCKED", "RISK_BLOCKED", "EXECUTION_BLOCKED"]
                    .iter()
                    .map(|k| strategy.get(*k).and_then(|n| n.as_u64()).unwrap_or(0))
                    .sum();
                facts.strategy_line = format!("{ready} ready · {blocked} blocked · {total} total");
            }
            if let Some(instruments) = e.get("instruments").and_then(|i| i.as_object()) {
                let mut rows: Vec<EligibilityRow> = instruments
                    .iter()
                    .map(|(symbol, entry)| {
                        let level = str_of(entry, "level");
                        let allowed = entry
                            .get("allowed")
                            .and_then(|a| a.as_bool())
                            .unwrap_or(false);
                        let reasons = entry
                            .get("blocking_reasons")
                            .and_then(|r| r.as_array())
                            .map(|list| {
                                list.iter()
                                    .map(value_to_text)
                                    .filter(|s| !s.is_empty())
                                    .collect::<Vec<_>>()
                                    .join("; ")
                            })
                            .unwrap_or_default();
                        EligibilityRow {
                            symbol: symbol.clone(),
                            level: if level.is_empty() {
                                "UNKNOWN".into()
                            } else {
                                level
                            },
                            allowed,
                            reasons,
                        }
                    })
                    .collect();
                rows.sort_by(|a, b| a.symbol.cmp(&b.symbol));
                facts.rows = rows;
            }
            self.eligibility = facts;
        }

        // ── session setup (selection = service config, the single source) ──
        // Server-authoritative strategy list, same rule as the timeframe
        // ladder: an explicit empty list means "the registry holds none", a
        // payload without the key leaves the previous server-stated list in
        // place, and NOTHING is synthesized here — a hardcoded list claimed
        // strategies the backend registry may not contain.
        if let Some(list) = v.get("available_strategies").and_then(|a| a.as_array()) {
            self.strategies = list
                .iter()
                .map(value_to_text)
                .filter(|s| !s.is_empty())
                .collect();
        }
        let active_strategy = v
            .get("strategy")
            .and_then(|s| s.get("id").or_else(|| s.get("name")))
            .and_then(|i| i.as_str())
            .map(str::to_string);
        self.strategy_index = match active_strategy.as_deref() {
            // A named strategy resolves against the option list; an unknown
            // name keeps the previous in-range selection (list races the
            // snapshot), while an EMPTY id is the backend's explicit "none
            // selected" — a stale local selection is cleared, never retained.
            Some(name) if !name.is_empty() => self
                .strategies
                .iter()
                .position(|s| {
                    s == name
                        || s.eq_ignore_ascii_case(name)
                        || s.replace([' ', '_'], "-").eq_ignore_ascii_case(name)
                })
                .or_else(|| self.strategy_index.filter(|i| *i < self.strategies.len())),
            Some(_) => None,
            None => self.strategy_index.filter(|i| *i < self.strategies.len()),
        };
        if let Some(list) = v.get("available_symbols").and_then(|a| a.as_array()) {
            let selected: Vec<String> = v
                .get("selected_symbols")
                .and_then(|a| a.as_array())
                .map(|list| list.iter().map(value_to_text).collect())
                .unwrap_or_default();
            self.symbols = list
                .iter()
                .map(value_to_text)
                .map(|symbol| SymbolPick {
                    checked: selected.iter().any(|s| *s == symbol),
                    symbol,
                    // Quote facts arrive in the same snapshot (`quotes`
                    // ingested below); a bare universe row is NOT FOUND
                    // until the quotes say otherwise.
                    ltp: None,
                    change_pct: None,
                    in_store: false,
                })
                .collect();
            self.store_total = Some(self.symbols.len());
        }
        // The backend's `available_timeframes` is the ONLY ladder source. An
        // explicit empty list means "nothing supported yet" and is honored as
        // such; a payload WITHOUT the key leaves the previous ladder in place.
        // The client never synthesizes a fallback ladder — a fabricated "3m"
        // was cycled into setups the candle stores could not serve
        // (2026-10-18 drift class).
        let previous_timeframe = self.selected_timeframe().map(str::to_string);
        if let Some(list) = v.get("available_timeframes").and_then(|a| a.as_array()) {
            self.timeframes = list
                .iter()
                .map(value_to_text)
                .filter(|s| !s.is_empty())
                .collect();
        }
        let tf_candidate = v
            .get("selected_timeframe")
            .and_then(|t| t.as_str())
            .filter(|s| !s.is_empty())
            .or_else(|| {
                v.get("market_timeframe")
                    .and_then(|t| t.as_str())
                    .filter(|s| !s.is_empty())
            })
            .or_else(|| {
                v.get("market_data")
                    .and_then(|m| m.get("timeframe"))
                    .and_then(|t| t.as_str())
                    .filter(|s| !s.is_empty())
            })
            .or_else(|| {
                v.get("strategy")
                    .and_then(|s| s.get("timeframe"))
                    .and_then(|t| t.as_str())
                    .filter(|s| !s.is_empty())
            });

        // Server values only: the backend's `selected_timeframe` selects when
        // — and only when — its ladder can serve it. A server-unknown value
        // is NEVER appended to the cycle list; the picker simply stays
        // unselected until the operator picks a supported value.
        if let Some(tf) = tf_candidate {
            self.timeframe_index = self.timeframes.iter().position(|t| t == tf);
        } else if let Some(prev) = previous_timeframe {
            // A replaced ladder invalidates indices, never values: re-resolve
            // the previous selection in the new list (None when it is gone).
            self.timeframe_index = self.timeframes.iter().position(|t| *t == prev);
        } else if self.timeframe_index.is_none() && !self.timeframes.is_empty() {
            if let Some(pos) = self.timeframes.iter().position(|t| t == "15m") {
                self.timeframe_index = Some(pos);
            } else {
                self.timeframe_index = Some(0);
            }
        }
        if let Some(i) = self.timeframe_index {
            if i >= self.timeframes.len() {
                self.timeframe_index = None;
            }
        }
        if let Some(q) = v.get("quantity").and_then(|q| q.as_f64()) {
            if q.is_finite() && q > 0.0 {
                self.quantity = q;
            }
        }

        // ── execution tables (real rows; formatting derived here) ──
        if let Some(list) = v.get("positions").and_then(|a| a.as_array()) {
            self.positions = list
                .iter()
                .map(|p| PositionRow {
                    symbol: str_of(p, "symbol"),
                    side: str_of(p, "side"),
                    quantity: grouped_v(p, "quantity"),
                    entry: grouped_v(p, "entry_price"),
                    current: grouped_v(p, "current_price"),
                    pnl: money_v(p, "pnl"),
                    status: str_of(p, "status"),
                    pnl_pct: p.get("pnl_pct").and_then(|x| x.as_f64()),
                })
                .collect();
        }
        self.today_session_date = str_of(v, "today_session_date");
        if let Some(list) = v.get("orders").and_then(|a| a.as_array()) {
            self.orders = list
                .iter()
                .map(|o| OrderRow {
                    broker_order_id: str_of(o, "broker_order_id"),
                    session_date: str_of(o, "session_date"),
                    submitted_at: str_of(o, "time"),
                    updated_at: str_of(o, "updated_at"),
                    timeline: o
                        .get("timeline")
                        .and_then(|t| t.as_array())
                        .map(|events| {
                            events
                                .iter()
                                .filter_map(|e| e.as_object())
                                .map(|e| {
                                    format!(
                                        "{} — {}",
                                        e.get("time").map(value_to_text).unwrap_or_default(),
                                        e.get("state").map(value_to_text).unwrap_or_default()
                                    )
                                })
                                .collect()
                        })
                        .unwrap_or_default(),
                    limit_price: o
                        .get("limit_price")
                        .and_then(|v| v.as_f64())
                        .map_or_else(|| "Not available".into(), |v| grouped(v)),
                    intent_id: str_of(o, "intent_id"),
                    remaining_qty: o
                        .get("remaining_qty")
                        .and_then(|v| v.as_f64())
                        .map_or_else(|| "Not available".into(), |v| grouped(v)),
                    order_id: {
                        let cl_id = str_of(o, "order_id");
                        let br_id = str_of(o, "broker_order_id");
                        if !br_id.is_empty() && br_id != "—" {
                            if !cl_id.is_empty() && cl_id != "—" && cl_id != br_id {
                                format!("{cl_id} · {br_id}")
                            } else {
                                br_id
                            }
                        } else {
                            cl_id
                        }
                    },
                    strategy: str_of(o, "strategy"),
                    symbol: str_of(o, "symbol"),
                    side: str_of(o, "side"),
                    quantity: grouped_v(o, "quantity"),
                    order_type: str_of(o, "type"),
                    price: grouped_v(o, "price"),
                    status: str_of(o, "status"),
                    time: str_of(o, "time"),
                    broker: str_of(o, "broker"),
                    reason: str_of(o, "reason"),
                    filled_qty: o
                        .get("filled_qty")
                        .and_then(|v| v.as_f64())
                        .map_or_else(|| "—".into(), |v| grouped(v)),
                    history: o
                        .get("history")
                        .and_then(|h| h.as_array())
                        .map(|list| list.iter().map(value_to_text).collect())
                        .unwrap_or_default(),
                    ..Default::default()
                })
                .collect();
        }
        if let Some(list) = v.get("fills").and_then(|a| a.as_array()) {
            self.fills = list
                .iter()
                .map(|f| FillRow {
                    time: str_of(f, "time"),
                    symbol: str_of(f, "symbol"),
                    side: str_of(f, "side"),
                    quantity: grouped_v(f, "quantity"),
                    price: grouped_v(f, "price"),
                    order_id: str_of(f, "order_id"),
                    strategy: str_of(f, "strategy"),
                })
                .collect();
        }
        if let Some(p) = v.get("pnl") {
            self.pnl = Pnl {
                realized: p.get("realized").and_then(|x| x.as_f64()),
                unrealized: p.get("unrealized").and_then(|x| x.as_f64()),
                exposure: p.get("exposure").and_then(|x| x.as_f64()),
                orders: p.get("orders").and_then(|x| x.as_i64()),
                fills: p.get("fills").and_then(|x| x.as_i64()),
                wins: p.get("wins").and_then(|x| x.as_i64()),
                losses: p.get("losses").and_then(|x| x.as_i64()),
            };
        }
        if let Some(s) = v.get("strategy").filter(|val| !val.is_null()) {
            let params = s
                .get("params")
                .and_then(|p| p.as_object())
                .map(|map| {
                    let mut keys: Vec<&String> = map.keys().collect();
                    keys.sort();
                    keys.into_iter()
                        .map(|k| format!("{k}={}", value_to_text(&map[k])))
                        .collect()
                })
                .unwrap_or_default();
            self.strategy_facts = Some(StrategyFacts {
                id: str_of(s, "id"),
                version: str_of(s, "version"),
                status: str_of(s, "status"),
                mode: str_of(s, "mode"),
                instrument: str_of(s, "instrument"),
                timeframe: str_of(s, "timeframe"),
                live_supported: s.get("live_supported").and_then(|x| x.as_bool()),
                warmup: s.get("warmup").and_then(|x| x.as_i64()),
                state: str_of(s, "state"),
                params,
                direction: str_of(s, "direction"),
                runtime_state: str_of(s, "runtime_state"),
                reference_window: str_of(s, "reference_window"),
                universe: s.get("universe").and_then(|x| x.as_i64()),
            });
        } else if v.get("strategy").is_some() {
            self.strategy_facts = None;
        }
        let position = v.get("position").filter(|p| !p.is_null());
        match position {
            Some(p) if p.get("flat").and_then(|f| f.as_bool()).unwrap_or(false) => {
                self.position_facts = None;
            }
            Some(p) => {
                self.position_facts = Some(PositionFacts {
                    instrument: str_of(p, "symbol"),
                    side: str_of(p, "side"),
                    quantity: grouped_v(p, "quantity"),
                    avg_price: grouped_v(p, "avg_price"),
                    current_price: grouped_v(p, "current_price"),
                    unrealized: money_v(p, "unrealized"),
                    realized: money_v(p, "realized"),
                    exposure: grouped_v(p, "exposure"),
                    risk_utilization: str_of(p, "risk_utilization"),
                });
            }
            None => {
                if v.get("position").is_some() {
                    self.position_facts = None;
                }
            }
        }
        if let Some(r) = v.get("risk") {
            self.risk_status = RiskStatus::from_str(&str_of(r, "status"));
            let mut lines: Vec<(String, String)> = Vec::new();
            if let Some(limits) = r.get("limits").and_then(|l| l.as_array()) {
                for entry in limits {
                    if let Some(pair) = entry.as_array() {
                        let name = pair.first().map(value_to_text).unwrap_or_default();
                        let value = pair.get(1).map(value_to_text).unwrap_or_default();
                        lines.push((name, value));
                    } else {
                        lines.push((value_to_text(entry), String::new()));
                    }
                }
            }
            if let Some(decisions) = r.get("decisions").and_then(|d| d.as_array()) {
                for entry in decisions {
                    if let Some(pair) = entry.as_array() {
                        let name = pair.first().map(value_to_text).unwrap_or_default();
                        let ok = pair.get(1).and_then(|x| x.as_bool()).unwrap_or(false);
                        let reason = pair.get(2).map(value_to_text).unwrap_or_default();
                        lines.push((
                            format!("[{}] {}", if ok { "ok" } else { "FAIL" }, name),
                            reason,
                        ));
                    }
                }
            }
            self.risk_lines = lines;
        }
        if let Some(r) = v.get("reconciliation") {
            self.reconciliation = ReconciliationFacts {
                status: str_of(r, "status"),
                // The venue's own reason for this state ("detail" on the
                // gateway path, "reason" elsewhere). Empty when it reports none.
                reason: {
                    let detail = str_of(r, "detail");
                    if detail.is_empty() {
                        str_of(r, "reason")
                    } else {
                        detail
                    }
                },
                positions: value_to_text(&r["positions"]),
                orders: value_to_text(&r["orders"]),
                last_check: str_of(r, "last_check"),
                mismatches: match r.get("mismatches") {
                    Some(serde_json::Value::Array(list)) => list.len().to_string(),
                    Some(other) => value_to_text(other),
                    None => String::new(),
                },
                blocks_live: r
                    .get("blocks_live")
                    .and_then(|b| b.as_bool())
                    .unwrap_or(true),
            };
        }
        if let Some(list) = v.get("events").and_then(|a| a.as_array()) {
            self.events = list
                .iter()
                .map(|e| LiveEvent {
                    timestamp: str_of(e, "timestamp"),
                    strategy: str_of(e, "strategy"),
                    symbol: str_of(e, "symbol"),
                    event: str_of(e, "event"),
                    status: str_of(e, "status"),
                    category: {
                        let raw = str_of(e, "category");
                        if raw.trim().is_empty() {
                            "SYSTEM".into()
                        } else {
                            raw
                        }
                    },
                })
                .collect();
        }
        // WebSocket status ingest
        if let Some(w) = v.get("websocket") {
            let session_desc = str_of(w, "session_desc");
            let session_desc = if session_desc.is_empty() {
                v.get("market_session")
                    .map(|ms| str_of(ms, "description"))
                    .unwrap_or_default()
            } else {
                session_desc
            };
            self.websocket = WebSocketFacts {
                status: str_of(w, "status"),
                latency_ms: w.get("latency_ms").and_then(|x| x.as_f64()),
                channel: str_of(w, "channel"),
                timeframe: str_of(w, "timeframe"),
                subscribed_symbols: w
                    .get("subscribed_symbols")
                    .and_then(|x| x.as_u64())
                    .unwrap_or(0) as usize,
                last_tick_time: str_of(w, "last_tick_time"),
                reconnect_count: w
                    .get("reconnect_count")
                    .and_then(|x| x.as_u64())
                    .unwrap_or(0) as usize,
                last_error: str_of(w, "last_error"),
                session_desc,
            };
        }

        // Market data status ingest
        if let Some(m) = v.get("market_data") {
            self.market_data = MarketDataFacts {
                status: str_of(m, "status"),
                exchange: str_of(m, "exchange"),
                timeframe: str_of(m, "timeframe"),
                subscribed_symbols: m
                    .get("subscribed_symbols")
                    .and_then(|x| x.as_u64())
                    .unwrap_or(0) as usize,
                last_tick_time: str_of(m, "last_tick_time"),
                freshness_age_s: m.get("freshness_age_s").and_then(|x| x.as_f64()),
            };
        }

        // Capital facts ingest (determines raw_capital and sizing availability)
        if let Some(c) = v.get("capital") {
            let avail = c
                .get("available_margin")
                .or_else(|| c.get("available"))
                .and_then(|x| x.as_f64());
            let broker_capital = c.get("broker_capital").and_then(|x| x.as_f64()).or(avail);
            self.capital = CapitalFacts {
                source: str_of(c, "source"),
                broker_capital,
                available_margin: avail.or(broker_capital),
                used_margin: c.get("used_margin").and_then(|x| x.as_f64()),
                configured_capital: c.get("configured_capital").and_then(|x| x.as_f64()),
                broker_name: str_of(c, "broker_name"),
                currency: str_of(c, "currency"),
                status: str_of(c, "status"),
                label: str_of(c, "label"),
                last_updated: str_of(c, "last_updated"),
            };
            if let Some(bc) = self.capital.broker_capital {
                if bc > 0.0 {
                    self.risk_engine.raw_capital = bc;
                }
            }
        }

        // Risk engine config ingest
        if let Some(r) = v.get("risk_engine") {
            let parsed_raw = r.get("raw_capital").and_then(|x| x.as_f64());
            let raw_cap = self
                .capital
                .broker_capital
                .or(parsed_raw)
                .unwrap_or(100_000.0);
            self.risk_engine = CapitalRiskEngine {
                raw_capital: raw_cap,
                leverage: r.get("leverage").and_then(|x| x.as_f64()).unwrap_or(4.0),
                per_trade_risk_pct: r
                    .get("per_trade_risk_pct")
                    .and_then(|x| x.as_f64())
                    .unwrap_or(0.0015),
            };
        }

        if !self.has_valid_capital() {
            self.risk_status = RiskStatus::NotReady;
        }

        // Selected symbol ingest
        if let Some(sel) = v.get("selected_symbol").and_then(|s| s.as_str()) {
            if !sel.trim().is_empty() {
                self.selected_symbol = sel.to_string();
            }
        }

        // Per-symbol quote facts (the watchlist's LTP source). Snapshots
        // that predate the key keep whatever the state already holds —
        // absence degrades per-row, never to invented prices.
        if let Some(list) = v.get("quotes").and_then(|a| a.as_array()) {
            let mut wl_rows: Vec<WatchlistStockRow> = Vec::new();
            let cap_valid = self.has_valid_capital();
            for q in list {
                let name = str_of(q, "symbol");
                if name.is_empty() {
                    continue;
                }
                let ltp = q.get("ltp").and_then(|x| x.as_f64());
                let change_pct = q.get("change_pct").and_then(|x| x.as_f64());
                if let Some(pick) = self.symbols.iter_mut().find(|s| s.symbol == name) {
                    pick.ltp = ltp;
                    pick.change_pct = change_pct;
                    pick.in_store = str_of(q, "status") != "NOT FOUND";
                }
                let status_val = {
                    let ws = str_of(q, "watchlist_status");
                    if !ws.is_empty() {
                        ws
                    } else {
                        str_of(q, "status")
                    }
                };
                let prev_row = self.watchlist_rows.iter().find(|r| r.symbol == name);
                let tick_trigger = match (ltp, prev_row.and_then(|r| r.ltp)) {
                    (Some(new_val), Some(old_val)) if new_val > old_val => {
                        let prev_trig = prev_row.map(|r| r.tick_trigger).unwrap_or(0);
                        if prev_trig <= 0 {
                            1
                        } else {
                            (prev_trig % 100_000) + 1
                        }
                    }
                    (Some(new_val), Some(old_val)) if new_val < old_val => {
                        let prev_trig = prev_row.map(|r| r.tick_trigger).unwrap_or(0);
                        if prev_trig >= 0 {
                            -1
                        } else {
                            -((-prev_trig % 100_000) + 1)
                        }
                    }
                    _ => 0,
                };
                let ep = q.get("entry_price").and_then(|x| x.as_f64());
                let sp = q.get("stop_price").and_then(|x| x.as_f64());
                let rps = q
                    .get("risk_per_share")
                    .and_then(|x| x.as_f64())
                    .or_else(|| match (ep, sp) {
                        (Some(e), Some(s)) => Some((s - e).abs()),
                        _ => None,
                    });
                let qty_val = if cap_valid {
                    q.get("qty").and_then(|x| x.as_i64())
                } else {
                    None
                };
                let planned_risk_val = if cap_valid {
                    q.get("planned_risk").and_then(|x| x.as_f64())
                } else {
                    None
                };
                let risk_util_val = if cap_valid {
                    q.get("risk_util").and_then(|x| x.as_f64())
                } else {
                    None
                };
                wl_rows.push(WatchlistStockRow {
                    symbol: name.clone(),
                    clean_symbol: str_of(q, "clean_symbol"),
                    ltp,
                    change_pct,
                    ref_high: q.get("ref_high").and_then(|x| x.as_f64()),
                    ref_low: q.get("ref_low").and_then(|x| x.as_f64()),
                    break_low: q.get("break_low").and_then(|x| x.as_f64()),
                    entry_price: ep,
                    stop_price: sp,
                    risk_per_share: rps,
                    qty: qty_val,
                    planned_risk: planned_risk_val,
                    risk_util: risk_util_val,
                    position: str_of(q, "position"),
                    status: status_val,
                    signal: str_of(q, "signal"),
                    order: q.get("order").and_then(|x| x.as_str()).map(str::to_string),
                    pnl: q.get("pnl").and_then(|x| x.as_f64()),
                    last_update: str_of(q, "last_update"),
                    tick_trigger,
                });
            }
            self.watchlist_rows = wl_rows;
        }
        if let Some(feed) = v.get("feed").and_then(|f| f.as_str()) {
            self.feed_kind = feed.to_string();
        }
        // The backend's own action note (e.g. the armed-consent line) is a
        // first-class fact; snapshots without the key keep the local note.
        if let Some(note) = v.get("action_note").and_then(|n| n.as_str()) {
            self.action_note = if note.trim().is_empty() {
                None
            } else {
                Some(note.to_string())
            };
        }
        // Async lifecycle progress: the same stage/detail the gateway streams
        // as `command_progress`, mirrored in every snapshot so a reconnect
        // (or a late-joining client) still sees where START/STOP stands.
        if let Some(progress) = v.get("lifecycle_progress") {
            if let Some(stage) = progress.get("stage").and_then(|s| s.as_str()) {
                self.lifecycle_stage = stage.to_string();
            }
            self.lifecycle_detail = progress
                .get("detail")
                .and_then(|d| d.as_str())
                .unwrap_or("")
                .to_string();
            self.lifecycle_done = progress.get("done").and_then(|d| d.as_i64()).unwrap_or(0);
            self.lifecycle_total = progress.get("total").and_then(|d| d.as_i64()).unwrap_or(0);
        }
        if self.session == SessionStatus::Running {
            // The backend confirmed RUNNING, so any lingering request note,
            // progress note, or premature timeout note must be cleared.
            if let Some(note) = &self.action_note {
                if note.starts_with("start requested")
                    || note.starts_with("arm requested")
                    || note.starts_with("START in progress")
                    || note.starts_with("START timed out")
                    || note.contains("timed out after")
                    || note.contains("synchronizing")
                    || note.contains("verifying")
                {
                    self.action_note = None;
                }
            }
        } else if self.session == SessionStatus::Stopped {
            if let Some(note) = &self.action_note {
                if note.starts_with("stop requested") {
                    self.action_note = None;
                }
            }
        } else if self.session == SessionStatus::Halted {
            if let Some(note) = &self.action_note {
                if note.starts_with("halt requested") {
                    self.action_note = None;
                }
            }
        }

        // ── market region ──
        if let Some(stamp) = v.get("as_of").and_then(|s| s.as_str()) {
            self.snapshot_time = stamp.to_string();
        }
        if v.get("market_symbol").is_some() {
            self.market_symbol = str_of(v, "market_symbol");
        }
        if v.get("market_timeframe").is_some() {
            self.market_timeframe = str_of(v, "market_timeframe");
        }
        if let Some(list) = v.get("market_bars").and_then(|a| a.as_array()) {
            let bars: Vec<Candle> = list
                .iter()
                .filter_map(|b| {
                    let open = b.get("o").or_else(|| b.get("open"))?.as_f64()?;
                    let high = b.get("h").or_else(|| b.get("high"))?.as_f64()?;
                    let low = b.get("l").or_else(|| b.get("low"))?.as_f64()?;
                    let close = b.get("c").or_else(|| b.get("close"))?.as_f64()?;
                    Some(Candle {
                        open,
                        high,
                        low,
                        close,
                    })
                })
                .collect();
            // `market_bars` now carries only the LAST candle (the LIVE view has
            // no chart — the series was 500 rows of encode/parse/model per
            // poll to draw nothing). The real total arrives beside it as
            // `market_bar_count`, so "N bars" stays the true count rather than
            // collapsing to 1; an absent count falls back to what we received.
            let reported = v
                .get("market_bar_count")
                .and_then(|n| n.as_u64())
                .map(|n| n as usize);
            self.market_bar_count = reported.unwrap_or(bars.len());
            self.market_last_price = bars.last().map(|b| b.close);
            self.market_state = if bars.is_empty() {
                DataState::NoData
            } else {
                DataState::Ready
            };
            self.bars = bars.into_iter().rev().take(500).collect::<Vec<_>>();
            self.bars.reverse();
        }

        if let Some(sc) = v.get("server_code") {
            if let Some(status) = sc.get("status").and_then(|s| s.as_str()) {
                self.server_code_status = status.to_string();
            }
        } else if let Some(status) = v.get("server_code_status").and_then(|s| s.as_str()) {
            self.server_code_status = status.to_string();
        }
    }

    /// The event-category chip reports the selected bucket; accept only the
    /// fixed filter vocabulary (unknown values are honest no-ops).
    pub fn apply_event_category(&mut self, value: &str) {
        if value == "ALL" || EVENT_CATEGORIES.contains(&value) {
            self.event_category = value.to_string();
        }
    }

    pub fn set_event_filter(&mut self, filter: &str) {
        self.event_filter = filter.to_lowercase();
    }

    fn visible_events(&self) -> Vec<&LiveEvent> {
        self.events
            .iter()
            .filter(|e| self.event_category == "ALL" || e.category == self.event_category)
            .filter(|e| {
                self.event_filter.is_empty()
                    || format!(
                        "{} {} {} {} {} {}",
                        e.timestamp, e.strategy, e.symbol, e.event, e.status, e.category
                    )
                    .to_lowercase()
                    .contains(&self.event_filter)
            })
            .collect()
    }
}

// ── financial number rendering (mirrors app.ui.ui_kit text/money) ──────────

/// Honest scalar rendering: empty -> N/A (never zero-filled).
pub fn text_or_na(value: &str) -> String {
    if value.trim().is_empty() {
        "N/A".into()
    } else {
        value.to_string()
    }
}

/// Signed 2dp money rendering (ui_kit.money).
pub fn money(value: f64) -> String {
    format!("{:+.2}", value)
}

fn money_opt(value: Option<f64>) -> String {
    value.map_or_else(|| "N/A".into(), money)
}

/// Map the backend `daily_auto_start.state` word (+ preference flag) to the
/// indicator code: 0 disabled, 1 enabled, 2 started today (scheduled),
/// 3 blocked today. Unknown words fail closed to the preference flag.
fn daily_auto_status_code(state_word: &str, preference_enabled: bool) -> i32 {
    match state_word {
        "started" => 2,
        "blocked" => 3,
        "enabled" => 1,
        _ if preference_enabled => 1,
        _ => 0,
    }
}

/// JSON string field with honest "" default (null/missing/wrong type).
fn str_of(v: &serde_json::Value, key: &str) -> String {
    match v.get(key) {
        Some(serde_json::Value::String(s)) => s.clone(),
        Some(serde_json::Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

fn str_vec_of(v: &serde_json::Value, key: &str) -> Vec<String> {
    v.get(key)
        .and_then(|a| a.as_array())
        .map(|list| list.iter().map(value_to_text).collect())
        .unwrap_or_default()
}

/// `str_of` for an already-unwrapped JSON object (bridge sub-sections).
fn map_str(map: &serde_json::Map<String, serde_json::Value>, key: &str) -> String {
    match map.get(key) {
        Some(serde_json::Value::String(s)) => s.clone(),
        Some(serde_json::Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

/// Honest scalar rendering for bridge values (mirrors ui_kit.text).
fn value_to_text(v: &serde_json::Value) -> String {
    match v {
        serde_json::Value::Null => String::new(),
        serde_json::Value::Bool(b) => {
            if *b {
                "YES".to_string()
            } else {
                "NO".to_string()
            }
        }
        serde_json::Value::Number(n) => n.to_string(),
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Array(list) => list
            .iter()
            .map(value_to_text)
            .collect::<Vec<_>>()
            .join(", "),
        serde_json::Value::Object(_) => String::new(),
    }
}

/// Number field rendered like `ui_kit.text` for floats (grouped, 2dp);
/// non-numbers pass through as text, missing renders N/A — never zero-filled.
fn grouped_v(v: &serde_json::Value, key: &str) -> String {
    match v.get(key) {
        Some(serde_json::Value::Number(n)) => match n.as_f64() {
            Some(f) => grouped(f),
            None => n.to_string(),
        },
        Some(serde_json::Value::String(s)) => s.clone(),
        _ => "N/A".to_string(),
    }
}

/// Signed 2dp money rendering (ui_kit.money); missing -> N/A.
fn money_v(v: &serde_json::Value, key: &str) -> String {
    v.get(key)
        .and_then(|x| x.as_f64())
        .map(money)
        .unwrap_or_else(|| "N/A".to_string())
}

/// Backend poll clock (`HH:MM:SS`) from the snapshot ISO timestamp — the
/// card "Last" line. Unparseable/missing renders empty, never a guess.
fn snapshot_clock(state: &LiveState) -> String {
    let stamp = state.snapshot_time.trim();
    let time_part = stamp.split('T').nth(1).unwrap_or("");
    let prefix: String = time_part.chars().take(8).collect();
    if prefix.chars().count() == 8 {
        prefix
    } else {
        String::new()
    }
}

/// Grouped 2dp plain number (ui_kit.text for floats).
pub fn grouped(value: f64) -> String {
    let negative = value < 0.0;
    let digits = format!("{:.2}", value.abs());
    let (int_part, frac) = digits.split_once('.').unwrap_or((&digits, "00"));
    let mut grouped_int = String::new();
    for (i, ch) in int_part.chars().enumerate() {
        if i > 0 && (int_part.len() - i) % 3 == 0 {
            grouped_int.push(',');
        }
        grouped_int.push(ch);
    }
    format!(
        "{}{}.{}",
        if negative { "-" } else { "" },
        grouped_int,
        frac
    )
}

/// Formats a float as Indian Rupees with Indian comma grouping (e.g. ₹5,40,250.00).
pub fn format_inr(value: f64) -> String {
    let negative = value < 0.0;
    let abs_val = value.abs();
    let digits = format!("{:.2}", abs_val);
    let (int_part, frac) = digits.split_once('.').unwrap_or((&digits, "00"));
    if int_part.len() <= 3 {
        return format!("{}{}.{}", if negative { "-₹" } else { "₹" }, int_part, frac);
    }
    let last_three = &int_part[int_part.len() - 3..];
    let remaining = &int_part[..int_part.len() - 3];
    let mut grouped_rem = String::new();
    let rem_len = remaining.len();
    for (i, ch) in remaining.chars().enumerate() {
        if i > 0 && (rem_len - i) % 2 == 0 {
            grouped_rem.push(',');
        }
        grouped_rem.push(ch);
    }
    format!(
        "{}{},{}.{}",
        if negative { "-₹" } else { "₹" },
        grouped_rem,
        last_three,
        frac
    )
}

// ── projection: LiveState -> flat render data (testable) ───────────────────

/// Presentation caps — viewport policy only; count labels always state the
/// true totals (same precedent as the Strategy Lab ranking cap).
pub const SYMBOL_VIEW_CAP: usize = 200;
pub const BLOTTER_VIEW_CAP: usize = 50;

#[derive(Debug, Clone, PartialEq)]
pub struct KvRow {
    pub key: String,
    pub value: String,
    pub tone: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Stat {
    pub label: String,
    pub value: String,
    pub tone: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SymbolRow {
    pub real_index: i32,
    pub name: String,
    pub checked: bool,
    /// Formatted LTP (`7,234.80`) or `—` when the store reports no quote.
    pub ltp: String,
    /// Signed session change (`+1.25%`) or `—` when unknown.
    pub change: String,
    pub change_tone: i32,
    /// `AVAILABLE`, `NO MARKET DATA` or `NOT FOUND` (backend-derived).
    pub status: String,
    pub status_tone: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct GateRow {
    pub name: String,
    pub status: String,
    pub tone: i32,
    pub reason: String,
}

/// One instrument's eligibility verdict, exactly as the backend reported
/// it (Phase-6 `eligibility_snapshot` "instruments" entries). Levels are
/// backend words (`READY`, `STALE`, `BLOCKED`, …) — the projection only
/// maps them to tones, it never re-derives or softens them.
#[derive(Debug, Clone, PartialEq)]
pub struct EligibilityRow {
    pub symbol: String,
    pub level: String,
    pub allowed: bool,
    pub reasons: String,
}

/// Unified eligibility facts (Phase-6/7 backend truth). `reported` is
/// false until a snapshot actually carries the section — the UI then
/// prints "NOT REPORTED", never a fabricated READY.
#[derive(Debug, Clone, PartialEq)]
pub struct EligibilityFacts {
    pub reported: bool,
    pub final_label: String,
    pub final_tone: i32,
    pub reason: String,
    pub market: String,
    pub execution: String,
    pub risk: String,
    pub strategy_line: String,
    pub enforcement: bool,
    pub rows: Vec<EligibilityRow>,
}

impl Default for EligibilityFacts {
    fn default() -> Self {
        Self {
            reported: false,
            final_label: "NOT REPORTED".into(),
            final_tone: 0,
            reason: String::new(),
            market: "—".into(),
            execution: "—".into(),
            risk: "—".into(),
            strategy_line: "—".into(),
            enforcement: false,
            rows: Vec::new(),
        }
    }
}

/// Eligibility level → badge tone. Unknown words stay neutral (0) —
/// an unread verdict is never painted as good or bad news.
pub fn eligibility_tone(level: &str) -> i32 {
    match level {
        "READY" => 1,
        "WAITING" | "STALE" | "DEGRADED" => 2,
        "BLOCKED" | "UNAVAILABLE" | "RISK_BLOCKED" | "EXECUTION_BLOCKED" | "ERROR" => 3,
        _ => 0,
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct PositionRowView {
    pub symbol: String,
    pub side: String,
    /// Domain-signed side tone (`BUY`/`LONG` → 1, `SELL`/`SHORT` → 3):
    /// surfaces must pass it through, never re-derive it from a string.
    pub side_tone: i32,
    pub qty: String,
    pub entry: String,
    pub current: String,
    pub pnl: String,
    pub pnl_tone: i32,
    /// Signed P&L percent (`+1.12%`) or `—` when the ledger omits it.
    pub pnl_pct: String,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct OrderRowView {
    pub order_id: String,
    pub strategy: String,
    pub symbol: String,
    pub side: String,
    /// Domain-signed side tone (see `PositionRowView::side_tone`).
    pub side_tone: i32,
    pub qty: String,
    pub order_type: String,
    pub price: String,
    pub status: String,
    pub time: String,
    pub broker: String,
    pub status_tone: i32,
    pub reason: String,
    /// Human-readable outcome (`Completed`, `Rejected — Not executed`, ...).
    /// The exact backend status stays in `status` for the details panel.
    pub plain_status: String,
    pub plain_detail: String,
    /// 0 = Today, 1 = Needs Attention, 2 = History.
    pub bucket: i32,
    /// `"YYYY-MM-DD HH:MM:SS IST"` or `"Not available"` — one honest label.
    pub record_time: String,
    pub filled_qty: String,
    pub remaining_qty: String,
    pub broker_order_id: String,
    pub limit_price: String,
    pub intent_id: String,
    pub session_date: String,
    pub timeline: Vec<String>,
    pub details: Vec<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct FillRowView {
    pub time: String,
    pub symbol: String,
    pub side: String,
    pub qty: String,
    pub price: String,
    pub order_id: String,
    pub strategy: String,
    pub side_tone: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct EventRowView {
    pub timestamp: String,
    pub time: String,
    pub strategy: String,
    pub symbol: String,
    pub event: String,
    pub status: String,
    pub status_tone: i32,
    /// Uppercase status word (`INFO`, `OK`, `ERROR`) — the Level column.
    pub level: String,
    /// Fixed filter bucket (`BROKER`, `ORDERS`, …) — the Category column.
    pub category: String,
}

/// Flat command-bar facts (compact safety strip; always rendered).
#[derive(Debug, Clone, PartialEq)]
pub struct BarView {
    pub mode: i32,
    pub broker_label: String,
    pub broker_tone: i32,
    pub conn_label: String,
    pub conn_tone: i32,
    pub strategy_label: String,
    pub strategy_tone: i32,
    /// Strategy sub-line (`STATUS · TIMEFRAME`); empty when unknown.
    pub strategy_sub: String,
    pub risk_label: String,
    pub risk_tone: i32,
    pub risk_sub: String,
    pub recon_label: String,
    pub recon_tone: i32,
    /// Reconciliation sub-line (`Positions: N | Orders: M`).
    pub recon_sub: String,
    pub exec_label: String,
    pub exec_tone: i32,
    pub inspector_open: bool,
    pub note: String,
    pub note_tone: i32,
    pub capital_broker_name: String,
    pub capital_value: String,
    pub capital_sub: String,
    pub capital_status: String,
    pub capital_tone: i32,
    pub capital_last_updated: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SetupView {
    pub quantity: String,
    pub session_label: String,
    pub session_tone: i32,
    pub can_start: bool,
    /// Whether START accepts a click RIGHT NOW.
    ///
    /// Deliberately weaker than `can_start`: it does not require the blockers
    /// to be empty. A disabled button that never explains itself is the defect
    /// this replaces — the operator must be able to ask, and get the exact
    /// reason back (either the model's own note or the backend's refusal).
    /// Readiness itself stays fail-closed in `can_start`/`start_blockers`.
    pub start_clickable: bool,
    pub can_stop: bool,
    pub needs_live_confirm: bool,
    pub confirmed_live: bool,
    pub confirm_dialog_open: bool,
    pub blockers: Vec<String>,
    /// Every active blocker as one banner-ready line (`a • b • c`).
    /// The banner may print only a single message, so it must never
    /// silently drop blockers behind the first one.
    pub blockers_line: String,
    pub venue_blockers: Vec<String>,
    pub symbol_total: String,
    pub strategy_names: Vec<String>,
    pub strategy_selected: i32,
    /// Read-only stock list of the selected strategy: the saved universe
    /// from Strategy Lab, as delivered by the live snapshot
    /// (`available_symbols` for the active strategy). No second source.
    pub stock_universe: Vec<String>,
    pub universe_exchange: String,
    pub timeframe_names: Vec<String>,
    pub timeframe_selected: i32,
    pub pending_start: bool,
    pub pending_stop: bool,
    /// Daily auto-start indicator: 0 disabled, 1 enabled, 2 started today
    /// by the 09:00 schedule, 3 blocked today (backend facts only).
    pub daily_auto_status: i32,
    /// Standing preference on/off (any non-disabled indicator state).
    pub daily_auto_enabled: bool,
    /// Async lifecycle progress (same facts as the gateway's
    /// `command_progress` frames, mirrored in every snapshot).
    pub lifecycle_stage: String,
    pub lifecycle_detail: String,
    pub lifecycle_done: i32,
    pub lifecycle_total: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MarketView {
    pub has_data: bool,
    pub state_label: String,
    pub tone: i32,
    pub title: String,
    pub detail: String,
    pub header: String,
    /// Honest streaming line from the session feed kind (`FEED: BROKER
    /// LIVE`, `FEED: LOCAL TAIL`, `FEED: NONE`); empty when unknown.
    pub feed_label: String,
    pub feed_tone: i32,
    /// Backend poll time (`HH:MM:SS`) — the "Last" line of the card.
    pub updated_label: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct WebSocketView {
    pub status: String,
    pub tone: i32,
    pub latency: String,
    pub sub: String,
    pub last_tick: String,
    pub last_error: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MarketDataView {
    pub status: String,
    pub tone: i32,
    pub sub: String,
    pub last_tick: String,
    pub freshness: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct GatewayView {
    pub status: String,
    pub tone: i32,
    pub conn_state: String,
    pub rtt: String,
    pub last_heartbeat: String,
    pub detail: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ActiveStrategyView {
    pub name: String,
    pub status: String,
    pub status_tone: i32,
    pub mode: String,
    pub mode_tone: i32,
    pub started_at: String,
    pub stopped_at: String,
    pub duration: String,
    /// True while the backend reports the engine RUNNING — the lamp the
    /// `ENGINE RUNNING` / `ENGINE STOPPED` line keys off.
    pub engine_running: bool,
    /// Live engine uptime clock `HH:MM:SS` derived from the backend start
    /// epoch. Empty while stopped or when no authoritative epoch is held
    /// (the UI prints its own placeholder — never an invented time). Hosts
    /// re-apply the projection every second while RUNNING, so this ticks
    /// without any UI-local counter.
    pub engine_clock: String,
    pub symbols_count: String,
    pub today_signals: String,
    pub current_position: String,
    pub orders_today: String,
    pub orders_detail: String,
    pub strategy_logic: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct WatchlistRowView {
    pub index: i32,
    pub symbol: String,
    pub full_symbol: String,
    pub ltp: String,
    pub change: String,
    pub change_tone: i32,
    pub ref_high: String,
    pub ref_low: String,
    pub break_low: String,
    pub entry: String,
    pub risk_share: String,
    pub qty: String,
    /// Per-stock rupee ceiling from the SAME engine every other size uses
    /// (STEP 9: never one global number reused across rows).
    pub max_allowed_risk: String,
    pub planned_risk: String,
    pub risk_util: String,
    /// 3 once planned risk approaches the ceiling — the row states its own
    /// pressure instead of the operator comparing two numbers by eye.
    pub risk_util_tone: i32,
    pub position: String,
    pub status: String,
    pub status_tone: i32,
    pub signal: String,
    pub signal_tone: i32,
    pub order: String,
    pub order_tone: i32,
    pub pnl: String,
    pub pnl_tone: i32,
    pub last_update: String,
    pub selected: bool,
    /// Backend eligibility verdict for this symbol, joined by display
    /// symbol (`—` when the backend reported no verdict for the row).
    pub eligibility: String,
    pub eligibility_tone: i32,
    pub tick_trigger: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct StockDetailView {
    pub symbol: String,
    pub ltp: String,
    pub change: String,
    pub change_tone: i32,
    pub ref_high: String,
    pub ref_low: String,
    pub break_low: String,
    pub entry_price: String,
    pub stop_price: String,
    pub risk_share: String,
    pub calculated_qty: String,
    pub planned_risk: String,
    pub risk_util: String,
    /// STEP 11/27: SIGNAL, ORDER and POSITION are three INDEPENDENT facts and
    /// each gets its own field. Previously only POSITION had one, so the panel
    /// could not answer "is there a signal?" or "what happened to my order?"
    /// without the operator cross-reading the watchlist row.
    pub signal: String,
    /// The real order state for this symbol (`NONE` when the backend has no
    /// order). Never inferred from the position or the signal.
    pub order: String,
    pub current_position: String,
    pub avg_price: String,
    pub qty: String,
    pub unrealized_pnl: String,
    pub realized_pnl: String,
    pub recent_orders: String,
    pub risk_validated: bool,
    pub risk_banner_text: String,
    /// Engine-derived pipeline. Empty means the backend has no order for this
    /// symbol, and the screen then renders NO pipeline rather than a
    /// decorative one (STEP 12's explicit "use real state" rule).
    pub pipeline: Vec<PipelineStep>,
    /// Real rejection text from the engine, or the risk verdict that stopped
    /// the order from being created. Empty when the order is fine.
    pub order_reason: String,
    /// STEP 29: PLANNED risk (the pre-trade ceiling for this symbol) versus
    /// CURRENT open risk (what the live position actually stands to lose at
    /// the present stop). `None` renders `—`: the backend does not expose a
    /// live stop distance for an open position, and guessing one from LTP
    /// would invent the single number an operator most needs to be true.
    pub current_open_risk: Option<f64>,
    pub pipeline_stage: String,
    pub broker_capital: String,
    pub effective_capital: String,
    pub max_allowed_risk: String,
    pub capital_source: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct FooterView {
    pub broker: String,
    pub websocket: String,
    pub market_data: String,
    pub strategy: String,
    pub risk: String,
    pub reconciliation: String,
    pub clock: String,
    pub snapshot_time: String,
    pub server_code_status: String,
}

/// Unified eligibility panel (Phase-6/7 backend section, projected
/// verbatim). When `reported` is false the screen prints the
/// "NOT REPORTED" fallbacks — the projection invents no verdict.
#[derive(Debug, Clone, PartialEq)]
pub struct EligibilityView {
    pub reported: bool,
    pub final_label: String,
    pub final_tone: i32,
    pub reason: String,
    pub market: String,
    pub execution: String,
    pub risk: String,
    pub strategy_counts: String,
    pub enforcement: bool,
    pub rows: Vec<EligibilityRowView>,
}

/// One instrument verdict row for the eligibility panel.
#[derive(Debug, Clone, PartialEq)]
pub struct EligibilityRowView {
    pub symbol: String,
    pub level: String,
    pub level_tone: i32,
    pub allowed: bool,
    pub reasons: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct LiveView {
    pub bar: BarView,
    pub setup: SetupView,
    pub market: MarketView,
    pub symbols: Vec<SymbolRow>,
    pub symbol_filter: String,
    pub gates: Vec<GateRow>,
    pub strategy_rows: Vec<KvRow>,
    pub position_rows: Vec<KvRow>,
    pub risk_rows: Vec<KvRow>,
    pub broker_rows: Vec<KvRow>,
    pub recon_rows: Vec<KvRow>,
    pub account_rows: Vec<KvRow>,
    pub positions: Vec<PositionRowView>,
    pub has_positions: bool,
    pub orders: Vec<OrderRowView>,
    pub has_orders: bool,
    /// Three reconciled views over the same recorded orders. An order may
    /// appear in both Today and Needs Attention — the counts are independent.
    pub orders_today_rows: Vec<OrderRowView>,
    pub orders_attention_rows: Vec<OrderRowView>,
    pub orders_history_rows: Vec<OrderRowView>,
    pub has_orders_today: bool,
    pub has_orders_attention: bool,
    pub has_orders_history: bool,
    pub orders_today_count: String,
    pub orders_attention_count: String,
    pub orders_history_count: String,
    pub open_positions_count: String,
    pub orders_summary: String,
    pub fills: Vec<FillRowView>,
    pub has_fills: bool,
    pub stats: Vec<Stat>,
    pub events: Vec<EventRowView>,
    pub has_events: bool,
    pub event_types: Vec<String>,
    pub event_type_index: i32,
    pub event_filter: String,
    pub ws: WebSocketView,
    pub md: MarketDataView,
    pub gateway: GatewayView,
    pub active_strat: ActiveStrategyView,
    pub watchlist: Vec<WatchlistRowView>,
    pub selected_stock: StockDetailView,
    pub eligibility: EligibilityView,
    pub footer: FooterView,
    pub filter_chip_selected: i32,
    pub filter_chip_counts: String,
    pub filter_chips: Vec<String>,
}

fn side_tone(side: &str) -> i32 {
    match side.to_ascii_uppercase().as_str() {
        "BUY" | "LONG" => 1,
        "SELL" | "SHORT" => 3,
        _ => 0,
    }
}

fn order_status_tone(status: &str) -> i32 {
    match status.to_ascii_uppercase().as_str() {
        "COMPLETE" | "FILLED" => 1,
        "REJECTED" | "UNKNOWN" | "CANCELLED" | "EXPIRED" => 3,
        "PENDING" | "PARTIAL" | "PARTIALLY_FILLED" | "OPEN" | "CREATED" | "VALIDATED"
        | "SUBMITTED" | "ACKNOWLEDGED" | "WORKING" | "CANCEL_PENDING" | "MODIFY_PENDING"
        | "MODIFIED" => 2,
        _ => 0,
    }
}

/// Plain-language outcome. The exact backend status is preserved in `status`.
fn plain_order_status(status: &str) -> &'static str {
    match status.to_ascii_uppercase().as_str() {
        "COMPLETE" | "FILLED" => "Completed",
        "REJECTED" => "Rejected — Not executed",
        "PARTIALLY_FILLED" | "PARTIAL" => "Partially completed",
        "CANCELLED" | "CANCEL_PENDING" => "Cancelled",
        "EXPIRED" => "Expired",
        "UNKNOWN" => "Needs review — outcome unknown",
        "CREATED" | "VALIDATED" | "SUBMITTED" | "ACKNOWLEDGED" | "WORKING" | "PENDING" | "OPEN"
        | "MODIFY_PENDING" | "MODIFIED" => "Waiting for execution",
        _ => "Status not available",
    }
}

/// One sentence explaining the outcome, using only recorded backend facts.
fn plain_order_detail(o: &OrderRow) -> String {
    let status = o.status.to_ascii_uppercase();
    let reason = o.reason.trim();
    match status.as_str() {
        "COMPLETE" | "FILLED" => {
            if o.price == "—" || o.price == "0" || o.price.is_empty() {
                "Execution price not available".to_string()
            } else {
                format!("Executed at ₹{}", o.price)
            }
        }
        "PARTIALLY_FILLED" | "PARTIAL" => format!(
            "Partially completed — {} of {} filled",
            o.filled_qty, o.quantity
        ),
        "REJECTED" => {
            let low = reason.to_ascii_lowercase();
            if low.contains("ordertag") || low.contains("alphanumeric") {
                "FYERS did not accept the order because the order tag contained invalid characters."
                    .to_string()
            } else if reason.is_empty() {
                "Rejected by the venue. Reason: Not available".to_string()
            } else {
                format!("Reason: {reason}")
            }
        }
        "CANCELLED" | "CANCEL_PENDING" => {
            if reason.to_ascii_lowercase().contains("venue") {
                "Order cancelled by venue. Execution: Not confirmed from available data."
                    .to_string()
            } else if reason.is_empty() {
                "Order cancelled. Execution: Not confirmed from available data.".to_string()
            } else {
                format!("Reason: {reason}. Execution: Not confirmed from available data.")
            }
        }
        "UNKNOWN" => "Execution: Not confirmed from available data — review in SYSTEM.".to_string(),
        _ => {
            if reason.is_empty() {
                "Waiting for execution — no fill confirmed yet.".to_string()
            } else {
                format!("Reason: {reason}")
            }
        }
    }
}

/// An order needs review only when its outcome is uncertain or unresolved.
fn order_needs_attention(o: &OrderRow) -> bool {
    let status = o.status.to_ascii_uppercase();
    matches!(
        status.as_str(),
        "UNKNOWN" | "REJECTED" | "CANCEL_PENDING" | "EXPIRED" | "PARTIALLY_FILLED" | "PARTIAL"
    )
}

fn order_record_time(o: &OrderRow) -> String {
    if o.session_date.is_empty() && o.submitted_at.is_empty() {
        "Not available".to_string()
    } else {
        let date = if o.session_date.is_empty() {
            "Not available"
        } else {
            &o.session_date
        };
        let time = if o.submitted_at.is_empty() {
            "Not available"
        } else {
            &o.submitted_at
        };
        format!("{date} {time} IST")
    }
}

/// Technical fields, hidden until the operator expands an order card.
fn order_details(o: &OrderRow) -> Vec<String> {
    let ack = o
        .timeline
        .iter()
        .find(|line| line.contains("ACKNOWLEDGED"))
        .map_or_else(|| "Not available".to_string(), Clone::clone);
    let strategy = if o.intent_id.is_empty() {
        o.strategy.clone()
    } else {
        format!("{} · {}", o.strategy, o.intent_id)
    };
    vec![
        format!("Backend status: {}", blank_fallback(&o.status)),
        format!("Broker order ID: {}", blank_fallback(&o.broker_order_id)),
        format!("Strategy identifier: {}", blank_fallback(&strategy)),
        format!("Order type: {}", blank_fallback(&o.order_type)),
        format!("Quantity requested: {}", blank_fallback(&o.quantity)),
        format!("Quantity filled: {}", blank_fallback(&o.filled_qty)),
        format!("Remaining quantity: {}", blank_fallback(&o.remaining_qty)),
        format!("Order submission time: {}", order_record_time(o)),
        format!("Exchange acknowledgement: {ack}"),
        format!("Trigger price: ₹{}", o.limit_price),
        format!("Average execution price: ₹{}", o.price),
        format!("Raw broker error: {}", blank_fallback(&o.reason)),
    ]
}

fn blank_fallback(value: &str) -> &str {
    if value.trim().is_empty() {
        "Not available"
    } else {
        value
    }
}

fn pnl_tone(pnl: &str) -> i32 {
    if pnl.starts_with('-') {
        3
    } else if pnl.starts_with('+') {
        1
    } else {
        0
    }
}

fn strategy_rows(state: &LiveState) -> Vec<KvRow> {
    let Some(facts) = &state.strategy_facts else {
        return [
            "ID",
            "VERSION",
            "STATUS",
            "MODE",
            "DIRECTION",
            "RUNTIME",
            "INSTRUMENT",
            "TIMEFRAME",
            "REFERENCE WINDOW",
            "UNIVERSE",
            "LIVE SUPPORTED",
            "WARMUP",
            "STATE",
        ]
        .iter()
        .map(|k| KvRow {
            key: (*k).to_string(),
            value: "N/A".into(),
            tone: 0,
        })
        .collect();
    };
    let mut rows = vec![
        KvRow {
            key: "ID".into(),
            value: text_or_na(&facts.id),
            tone: 0,
        },
        KvRow {
            key: "VERSION".into(),
            value: text_or_na(&facts.version),
            tone: 0,
        },
        KvRow {
            key: "STATUS".into(),
            value: text_or_na(&facts.status),
            tone: if facts.status == "RUNNING" { 1 } else { 0 },
        },
        KvRow {
            key: "MODE".into(),
            value: text_or_na(&facts.mode),
            tone: 0,
        },
        KvRow {
            key: "DIRECTION".into(),
            value: text_or_na(&facts.direction),
            tone: 0,
        },
        KvRow {
            key: "RUNTIME".into(),
            value: text_or_na(&facts.runtime_state),
            tone: 0,
        },
        KvRow {
            key: "INSTRUMENT".into(),
            value: text_or_na(&facts.instrument),
            tone: 0,
        },
        KvRow {
            key: "TIMEFRAME".into(),
            value: text_or_na(&facts.timeframe),
            tone: 0,
        },
        KvRow {
            key: "REFERENCE WINDOW".into(),
            value: text_or_na(&facts.reference_window),
            tone: 0,
        },
        KvRow {
            key: "UNIVERSE".into(),
            value: facts
                .universe
                .map(|n| format!("{} symbols", n))
                .unwrap_or_else(|| "N/A".into()),
            tone: 0,
        },
        KvRow {
            key: "LIVE SUPPORTED".into(),
            value: match facts.live_supported {
                Some(true) => "YES".into(),
                Some(false) => "NO".into(),
                None => "N/A".into(),
            },
            tone: facts.live_supported.unwrap_or(false) as i32,
        },
        KvRow {
            key: "WARMUP".into(),
            value: facts
                .warmup
                .map(|w| w.to_string())
                .unwrap_or_else(|| "N/A".into()),
            tone: 0,
        },
        KvRow {
            key: "STATE".into(),
            value: text_or_na(&facts.state),
            tone: 0,
        },
    ];
    if !facts.params.is_empty() {
        rows.push(KvRow {
            key: "PARAMS".into(),
            value: facts.params.join(", "),
            tone: 0,
        });
    }
    rows
}

/// Build KV rows showing the live runtime timer and session timing facts.
/// Called from `project()` and appended to `strategy_rows`.
fn runtime_rows(state: &LiveState) -> Vec<KvRow> {
    use std::time::{SystemTime, UNIX_EPOCH};

    let wall_now_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);

    let status_label = match state.session {
        SessionStatus::Starting => "STARTING",
        SessionStatus::Running => "RUNNING",
        SessionStatus::Stopping => "STOPPING",
        SessionStatus::Stopped => "STOPPED",
        SessionStatus::Halted => "HALTED",
        SessionStatus::Error => "ERROR",
    };
    let status_tone = state.session.badge();

    let mut rows = vec![KvRow {
        key: "RUNTIME STATUS".into(),
        value: status_label.into(),
        tone: status_tone,
    }];

    // Strategy Started At (IST display)
    let started_display = if !state.started_at.is_empty() && state.started_at != "—" {
        if state.started_at.contains('T') {
            format_ist_display(&state.started_at)
        } else {
            state.started_at.clone()
        }
    } else {
        "Start time unavailable".into()
    };
    rows.push(KvRow {
        key: "STRATEGY STARTED AT".into(),
        value: started_display,
        tone: 0,
    });

    // Running For: live elapsed counter when RUNNING, final duration when terminal
    let running_for = match state.session {
        SessionStatus::Running => {
            if let Some(elapsed) = state.elapsed_secs_since_start(wall_now_secs) {
                format_elapsed(elapsed)
            } else if !state.started_at.is_empty() && state.started_at != "—" {
                "Calculating…".into()
            } else {
                "Start time unavailable".into()
            }
        }
        SessionStatus::Stopped | SessionStatus::Error | SessionStatus::Halted => {
            if !state.session_duration.is_empty() && state.session_duration != "—" {
                state.session_duration.clone()
            } else {
                "—".into()
            }
        }
        _ => "—".into(),
    };
    rows.push(KvRow {
        key: "RUNNING FOR".into(),
        value: running_for,
        tone: if matches!(state.session, SessionStatus::Running) {
            1
        } else {
            0
        },
    });

    // Last Stopped At (only when we have a value)
    if !state.stopped_at.is_empty() && state.stopped_at != "—" {
        let stopped_display = if state.stopped_at.contains('T') {
            format_ist_display(&state.stopped_at)
        } else {
            state.stopped_at.clone()
        };
        rows.push(KvRow {
            key: "LAST STOPPED AT".into(),
            value: stopped_display,
            tone: 0,
        });
    }

    // Last Runtime Duration (when stopped and we have a backend-computed final duration)
    if matches!(
        state.session,
        SessionStatus::Stopped | SessionStatus::Error | SessionStatus::Halted
    ) && !state.session_duration.is_empty()
        && state.session_duration != "—"
    {
        rows.push(KvRow {
            key: "LAST RUNTIME DURATION".into(),
            value: state.session_duration.clone(),
            tone: 0,
        });
    }

    rows
}

/// Format a Unix elapsed-seconds count as `00h 12m 35s`.
fn format_elapsed(secs: u64) -> String {
    let h = secs / 3600;
    let m = (secs % 3600) / 60;
    let s = secs % 60;
    format!("{:02}h {:02}m {:02}s", h, m, s)
}

/// Format elapsed seconds as the engine uptime clock `HH:MM:SS`
/// (e.g. `00:12:35`). Hours grow past two digits on long sessions.
fn format_hms(secs: u64) -> String {
    let h = secs / 3600;
    let m = (secs % 3600) / 60;
    let s = secs % 60;
    format!("{h:02}:{m:02}:{s:02}")
}

/// Convert an ISO-8601 timestamp into Asia/Kolkata civil components.
/// Returns `(year, month, day, hour, minute, second)` in IST, or `None`
/// when the input cannot be parsed as a date (legacy `HH:MM:SS` strings).
fn ist_components(iso: &str) -> Option<(i64, u32, u32, u32, u32, u32)> {
    let trimmed = iso.trim();
    if trimmed.is_empty() {
        return None;
    }
    // Split off a trailing timezone offset.
    let (naive, offset_secs) = if trimmed.ends_with('Z') || trimmed.ends_with('z') {
        (&trimmed[..trimmed.len() - 1], 0i64)
    } else if trimmed.len() >= 6 {
        let sign_pos = trimmed.len() - 6;
        let bytes = trimmed.as_bytes();
        let c = bytes[sign_pos];
        if (c == b'+' || c == b'-')
            && bytes[sign_pos + 3] == b':'
            && bytes[sign_pos + 1].is_ascii_digit()
            && bytes[sign_pos + 2].is_ascii_digit()
            && bytes[sign_pos + 4].is_ascii_digit()
            && bytes[sign_pos + 5].is_ascii_digit()
            && trimmed.is_char_boundary(sign_pos)
        {
            let hh: i64 = trimmed[sign_pos + 1..sign_pos + 3].parse().ok()?;
            let mm: i64 = trimmed[sign_pos + 4..sign_pos + 6].parse().ok()?;
            let off = hh * 3600 + mm * 60;
            let off = if c == b'-' { -off } else { off };
            (&trimmed[..sign_pos], off)
        } else {
            (trimmed, 0i64)
        }
    } else {
        (trimmed, 0i64)
    };

    // Split date and time.
    let (date_str, time_str) = if let Some(pos) = naive.find('T') {
        (&naive[..pos], &naive[pos + 1..])
    } else if let Some(pos) = naive.find(' ') {
        (&naive[..pos], &naive[pos + 1..])
    } else {
        return None;
    };

    let date_parts: Vec<&str> = date_str.split('-').collect();
    if date_parts.len() != 3 {
        return None;
    }
    let y: i64 = date_parts[0].parse().ok()?;
    let mo: u32 = date_parts[1].parse().ok()?;
    let d: u32 = date_parts[2].parse().ok()?;
    if !(1..=12).contains(&mo) || !(1..=31).contains(&d) {
        return None;
    }

    // Time part: HH:MM:SS, ignore fractional seconds.
    let time_core = time_str.split('.').next().unwrap_or(time_str);
    let time_parts: Vec<&str> = time_core.split(':').collect();
    if time_parts.len() < 2 {
        return None;
    }
    let hh: u32 = time_parts[0].parse().ok()?;
    let mm: u32 = time_parts[1].parse().ok()?;
    let ss: u32 = if time_parts.len() >= 3 {
        time_parts[2].parse().ok()?
    } else {
        0
    };
    if hh > 23 || mm > 59 || ss > 59 {
        return None;
    }

    // Civil date -> days since Unix epoch.
    let days = days_from_civil(y, mo as i64, d as i64);
    let total_secs = days * 86400 + (hh as i64) * 3600 + (mm as i64) * 60 + (ss as i64);
    // Convert source offset -> UTC -> IST (+05:30).
    let utc = total_secs - offset_secs;
    let ist = utc + 5 * 3600 + 30 * 60;
    let (iy, im, id) = civil_from_days(ist.div_euclid(86400));
    let rem = ist.rem_euclid(86400);
    Some((
        iy,
        im as u32,
        id as u32,
        (rem / 3600) as u32,
        ((rem % 3600) / 60) as u32,
        (rem % 60) as u32,
    ))
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if m > 2 { m - 3 } else { m + 9 };
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    (y, m as u32, d as u32)
}

/// Current live workstation clock in Asia/Kolkata (IST), formatted as `HH:MM:SS IST`.
/// Pure standard library implementation with zero external dependencies.
pub fn current_ist_clock() -> String {
    format_ist_clock_from_system_time(std::time::SystemTime::now())
}

/// Format a `SystemTime` as `HH:MM:SS IST`.
/// Asia/Kolkata is UTC + 5:30 (+19,800 seconds).
pub fn format_ist_clock_from_system_time(now: std::time::SystemTime) -> String {
    match now.duration_since(std::time::UNIX_EPOCH) {
        Ok(d) => {
            let unix_secs = d.as_secs();
            let ist_secs = (unix_secs as i64) + 19_800;
            let day_secs = ist_secs.rem_euclid(86_400);
            let hh = day_secs / 3600;
            let mm = (day_secs % 3600) / 60;
            let ss = day_secs % 60;
            format!("{:02}:{:02}:{:02} IST", hh, mm, ss)
        }
        Err(_) => String::new(),
    }
}

/// Format a server snapshot timestamp (`as_of`) for UI display as `HH:MM:SS IST`.
/// Handles ISO-8601 strings (both IST and UTC 'Z') as well as unix epoch seconds.
/// Returns an empty string for missing or malformed timestamps without inventing values.
pub fn format_snapshot_time(iso: &str) -> String {
    let trimmed = iso.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    if let Some((_y, _mo, _d, hh, mm, ss)) = ist_components(trimmed) {
        format!("{:02}:{:02}:{:02} IST", hh, mm, ss)
    } else if let Ok(epoch_f) = trimmed.parse::<f64>() {
        if epoch_f > 0.0 && epoch_f.is_finite() {
            let unix_secs = epoch_f as u64;
            format_ist_clock_from_system_time(
                std::time::UNIX_EPOCH + std::time::Duration::from_secs(unix_secs),
            )
        } else {
            String::new()
        }
    } else {
        let parts: Vec<&str> = trimmed.split(':').collect();
        if parts.len() == 3
            && parts
                .iter()
                .all(|p| p.len() == 2 && p.chars().all(|c| c.is_ascii_digit()))
        {
            let hh: u32 = parts[0].parse().unwrap_or(99);
            let mm: u32 = parts[1].parse().unwrap_or(99);
            let ss: u32 = parts[2].parse().unwrap_or(99);
            if hh < 24 && mm < 60 && ss < 60 {
                return format!("{:02}:{:02}:{:02} IST", hh, mm, ss);
            }
        }
        String::new()
    }
}

/// Parse an IST/UTC ISO-8601 string and reformat for human display (best-effort, no chrono dep).
/// Input:  `"2026-10-13T10:25:33+05:30"` or `"2026-10-18T03:57:15Z"`
/// Output: `"13 Oct 2026, 10:25:33 IST"` (timestamp converted to Asia/Kolkata).
/// Falls back to returning the input string unchanged on parse failure.
pub fn format_ist_display(iso: &str) -> String {
    if let Some((y, mo, d, hh, mm, ss)) = ist_components(iso) {
        const MONTHS: [&str; 12] = [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        ];
        let month_name = if (1..=12).contains(&mo) {
            MONTHS[(mo - 1) as usize]
        } else {
            // Should not happen; keep raw month token.
            return iso.to_string();
        };
        format!(
            "{:02} {} {}, {:02}:{:02}:{:02} IST",
            d, month_name, y, hh, mm, ss
        )
    } else {
        iso.to_string()
    }
}

/// Format an event timestamp as readable local time `HH:MM:SS` (Asia/Kolkata).
/// Keeps the (full) original timestamp untouched in the caller; this only
/// changes UI presentation.
pub fn format_event_time(iso: &str) -> String {
    format_event_timestamp(iso)
}

/// Alias kept for callers/tests that use the longer name.
pub fn format_event_timestamp(iso: &str) -> String {
    if let Some((_y, _mo, _d, hh, mm, ss)) = ist_components(iso) {
        format!("{:02}:{:02}:{:02}", hh, mm, ss)
    } else {
        // Legacy HH:MM:SS (or any unparseable) string passes through unchanged.
        iso.trim().to_string()
    }
}

pub fn format_live_event_time(iso: &str) -> String {
    format_event_timestamp(iso)
}

fn position_rows(state: &LiveState) -> Vec<KvRow> {
    match &state.position_facts {
        Some(facts) => [
            ("INSTRUMENT", facts.instrument.clone(), 0),
            ("SIDE", facts.side.clone(), side_tone(&facts.side)),
            ("QUANTITY", facts.quantity.clone(), 0),
            ("AVG PRICE", facts.avg_price.clone(), 0),
            ("CURRENT", facts.current_price.clone(), 0),
            (
                "UNREALIZED",
                facts.unrealized.clone(),
                pnl_tone(&facts.unrealized),
            ),
            (
                "REALIZED",
                facts.realized.clone(),
                pnl_tone(&facts.realized),
            ),
            ("EXPOSURE", facts.exposure.clone(), 0),
            ("RISK UTIL", facts.risk_utilization.clone(), 0),
        ]
        .into_iter()
        .map(|(k, v, tone)| KvRow {
            key: k.into(),
            value: text_or_na(&v),
            tone,
        })
        .collect(),
        None => {
            if state.positions.is_empty() {
                vec![KvRow {
                    key: "SIDE".into(),
                    value: "FLAT".into(),
                    tone: 0,
                }]
            } else {
                // The provider sends single-position facts only; with 2+
                // open positions there is no single fact to show, but the
                // book is NOT flat — point at the table, never print FLAT.
                vec![KvRow {
                    key: "POSITION".into(),
                    value: "see POSITIONS".into(),
                    tone: 0,
                }]
            }
        }
    }
}

fn risk_rows(state: &LiveState) -> Vec<KvRow> {
    if state.risk_lines.is_empty() {
        return vec![KvRow {
            key: "LIMITS".into(),
            value: "no risk limits reported".into(),
            tone: 0,
        }];
    }
    state
        .risk_lines
        .iter()
        .map(|(k, v)| KvRow {
            key: k.clone(),
            value: v.clone(),
            tone: 0,
        })
        .collect()
}

fn broker_rows(state: &LiveState) -> Vec<KvRow> {
    let b = &state.broker;
    vec![
        KvRow {
            key: "NAME".into(),
            value: text_or_na(&b.name),
            tone: 0,
        },
        KvRow {
            key: "ENVIRONMENT".into(),
            value: text_or_na(&b.environment),
            tone: 0,
        },
        KvRow {
            key: "LATENCY".into(),
            value: b
                .latency_ms
                .map_or_else(|| "N/A".into(), |v| format!("{} ms", grouped(v))),
            tone: 0,
        },
        KvRow {
            key: "HEARTBEAT".into(),
            value: text_or_na(&b.last_heartbeat),
            tone: 0,
        },
        KvRow {
            key: "CAPABILITIES".into(),
            value: if b.capabilities.is_empty() {
                "N/A".into()
            } else {
                b.capabilities.join(", ")
            },
            tone: 0,
        },
        KvRow {
            key: "REASON".into(),
            value: text_or_na(&b.reason),
            tone: 0,
        },
    ]
}

fn recon_rows(state: &LiveState) -> Vec<KvRow> {
    let r = &state.reconciliation;
    vec![
        KvRow {
            key: "STATUS".into(),
            value: text_or_na(&r.status),
            tone: reconciliation_tone(&r.status, r.blocks_live),
        },
        KvRow {
            key: "REASON".into(),
            value: text_or_na(&r.reason),
            // The reason alarms only when the reconciliation itself blocks.
            tone: if r.blocks_live {
                reconciliation_tone(&r.status, r.blocks_live)
            } else {
                0
            },
        },
        KvRow {
            key: "POSITIONS".into(),
            value: text_or_na(&r.positions),
            tone: 0,
        },
        KvRow {
            key: "ORDERS".into(),
            value: text_or_na(&r.orders),
            tone: 0,
        },
        KvRow {
            key: "MISMATCHES".into(),
            value: text_or_na(&r.mismatches),
            // A clean reconciliation reports "0" — that is the GOOD state,
            // not an alarm. Only a real mismatch count alarms.
            tone: {
                let count = r.mismatches.trim();
                if count.is_empty() || count == "0" {
                    0
                } else {
                    3
                }
            },
        },
        KvRow {
            key: "LAST CHECK".into(),
            value: text_or_na(&r.last_check),
            tone: 0,
        },
        KvRow {
            key: "BLOCKS LIVE".into(),
            value: if r.blocks_live { "YES" } else { "NO" }.into(),
            tone: r.blocks_live as i32 * 3,
        },
    ]
}

/// Account & Risk card rows — venue capital when a session reports it,
/// otherwise the configured paper basis, always source-labelled. Leverage
/// and per-trade risk have no canonical source on this path: the rows say
/// NOT REPORTED instead of repeating unverified desk lore.
fn account_rows(state: &LiveState) -> Vec<KvRow> {
    let money_or_na =
        |v: Option<f64>| v.map_or_else(|| "NOT REPORTED".into(), |x| format!("₹{}", grouped(x)));
    vec![
        KvRow {
            key: "BROKER CAPITAL".into(),
            value: money_or_na(state.capital.broker_capital),
            tone: 0,
        },
        KvRow {
            key: "AVAILABLE MARGIN".into(),
            value: money_or_na(state.capital.available_margin),
            tone: 0,
        },
        KvRow {
            key: "USED MARGIN".into(),
            value: money_or_na(state.capital.used_margin),
            tone: 0,
        },
        KvRow {
            key: "CONFIGURED CAPITAL".into(),
            value: money_or_na(state.capital.configured_capital),
            tone: 0,
        },
        KvRow {
            key: "CAPITAL SOURCE".into(),
            value: match state.capital.source.as_str() {
                "broker" => "BROKER (VENUE)".into(),
                "configured" => "CONFIGURED (PAPER)".into(),
                _ => "NOT REPORTED".into(),
            },
            tone: 0,
        },
        KvRow {
            key: "LEVERAGE".into(),
            value: "NOT REPORTED".into(),
            tone: 0,
        },
        KvRow {
            key: "RISK PER TRADE".into(),
            value: "NOT REPORTED".into(),
            tone: 0,
        },
        KvRow {
            key: "MAX RISK / TRADE".into(),
            value: "NOT REPORTED".into(),
            tone: 0,
        },
        KvRow {
            key: "OPEN POSITIONS".into(),
            value: state.positions.len().to_string(),
            tone: 0,
        },
        KvRow {
            key: "OPEN ORDERS".into(),
            value: state
                .open_order_count
                .map(|n| n.to_string())
                .unwrap_or_else(|| state.orders.len().to_string()),
            tone: 0,
        },
    ]
}

/// Unified eligibility panel (Phase-6/7 backend section, verbatim).
/// Unreported backends project the "NOT REPORTED" fallbacks — never a
/// verdict the backend did not publish.
fn eligibility_view(state: &LiveState) -> EligibilityView {
    let facts = &state.eligibility;
    EligibilityView {
        reported: facts.reported,
        final_label: if facts.reported {
            facts.final_label.clone()
        } else {
            "NOT REPORTED".into()
        },
        final_tone: if facts.reported { facts.final_tone } else { 0 },
        reason: facts.reason.clone(),
        market: facts.market.clone(),
        execution: facts.execution.clone(),
        risk: facts.risk.clone(),
        strategy_counts: facts.strategy_line.clone(),
        enforcement: facts.enforcement,
        rows: facts
            .rows
            .iter()
            .map(|r| EligibilityRowView {
                symbol: r.symbol.clone(),
                level: r.level.clone(),
                level_tone: eligibility_tone(&r.level),
                allowed: r.allowed,
                reasons: if r.reasons.is_empty() {
                    "—".into()
                } else {
                    r.reasons.clone()
                },
            })
            .collect(),
    }
}

pub fn derive_exchange_label(symbol: &str, state: &LiveState) -> String {
    let sym_upper = symbol.to_ascii_uppercase();
    let (prefix, rest) = if let Some((p, r)) = sym_upper.split_once(':') {
        (p.trim(), r.trim())
    } else {
        ("", sym_upper.as_str())
    };

    let ex = if !prefix.is_empty() {
        prefix.to_string()
    } else if !state.market_data.exchange.is_empty() {
        let md_ex = state.market_data.exchange.to_ascii_uppercase();
        if md_ex.contains("BSE") {
            "BSE".to_string()
        } else if md_ex.contains("MCX") {
            "MCX".to_string()
        } else if md_ex.contains("NFO") {
            "NFO".to_string()
        } else if md_ex.contains("CDS") {
            "CDS".to_string()
        } else {
            "NSE".to_string()
        }
    } else {
        let u_ex = state.universe_exchange().to_ascii_uppercase();
        if !u_ex.is_empty() {
            u_ex
        } else {
            "NSE".to_string()
        }
    };

    let instrument = if ex == "MCX" || rest.contains("COMMODITY") {
        "COMMODITY"
    } else if ex == "NFO"
        || rest.ends_with("-FUT")
        || rest.ends_with("FUT")
        || rest.ends_with("-CE")
        || rest.ends_with("-PE")
        || rest.ends_with("CE")
        || rest.ends_with("PE")
    {
        "DERIVATIVE"
    } else if ex == "CDS" || rest.contains("CURRENCY") {
        "CURRENCY"
    } else {
        "EQUITY"
    };

    format!("{} {}", ex, instrument)
}

/// Lightweight clock-only projection for the 1s UI timer tick — avoids
/// rebuilding watchlist/order/event models when only wall time advanced.
pub fn project_clock_tick(state: &LiveState) -> (String, Option<(String, String)>) {
    let clock = state.test_clock.clone().unwrap_or_else(current_ist_clock);
    let running = if matches!(state.session, SessionStatus::Running) {
        let wall_now_secs = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        state
            .elapsed_secs_since_start(wall_now_secs)
            .map(|elapsed| (format_elapsed(elapsed), format_hms(elapsed)))
    } else {
        None
    };
    (clock, running)
}

pub fn project(state: &LiveState) -> LiveView {
    let gw_status_upper = state.gateway.status.trim().to_uppercase();
    let link_unverified = state.host_mode
        && (matches!(
            gw_status_upper.as_str(),
            "AUTHENTICATING" | "RECONNECTING" | "STALE" | "OFFLINE" | "ERROR"
        ) || (gw_status_upper == "CONNECTING"
            && state.snapshot_time.trim().is_empty()
            && state.start_epoch_secs.is_none()));
    let stale_or_unverified = state.snapshot_stale || link_unverified;
    let has_unreconciled = !state.unreconciled_commands.is_empty();

    // ── command bar ──
    // Card anatomy matches the terminal reference: small label (in Slint),
    // bold value, honest sub-line. The value never carries a prefix — the
    // Slint card owns the label — so "NOT CONFIGURED" reads exactly so.
    let broker_name = if state.broker.name.trim().is_empty() {
        "NOT CONFIGURED"
    } else {
        state.broker.name.as_str()
    };
    let is_really_connected = match state.broker.connected {
        Some(true) => {
            let s = state.broker.status.to_uppercase();
            let r = state.broker.reason.to_lowercase();
            let disconnected_status =
                s == "DISCONNECTED" || s == "ERROR" || s.contains("FAIL") || s == "DEGRADED";
            let failure_reason = r.contains("timeout")
                || r.contains("timed out")
                || r.contains("unreachable")
                || r.contains("rejected")
                || r.contains("expired");
            !disconnected_status && !failure_reason
        }
        _ => false,
    };
    let broker_tone = if is_really_connected {
        1
    } else if state.broker.status.trim().to_uppercase() == "DEGRADED" {
        2
    } else if broker_name == "NOT CONFIGURED" || broker_name == "N/A" {
        0
    } else {
        3
    };
    let account_suffix = if state.broker.account_id.trim().is_empty() {
        String::new()
    } else {
        format!(" · ACC: {}", state.broker.account_id.trim())
    };
    let (conn_label, conn_tone) = if is_really_connected {
        if state.host_mode && stale_or_unverified {
            (format!("○ Connected (STALE){}", account_suffix), 2)
        } else {
            (format!("● Connected{}", account_suffix), 1)
        }
    } else {
        let r = state.broker.reason.trim();
        let r_lower = r.to_lowercase();
        if r_lower.contains("timeout")
            || r_lower.contains("timed out")
            || r_lower.contains("unreachable")
        {
            ("○ Timeout (Venue Unreachable)".into(), 3)
        } else if state.broker.connected == Some(false)
            || state.broker.status.trim().to_uppercase() == "DISCONNECTED"
            || state.broker.status.trim().to_uppercase() == "ERROR"
            || state.broker.status.trim().to_uppercase() == "FAILED"
        {
            if !r.is_empty() {
                (format!("○ Disconnected ({})", r), 3)
            } else {
                ("○ Disconnected".into(), 3)
            }
        } else if state.broker.status.trim().to_uppercase() == "DEGRADED" {
            let r = state.broker.reason.trim();
            if !r.is_empty() {
                (format!("○ Degraded ({})", r), 2)
            } else {
                ("○ Degraded (Check SYSTEM → BROKERS)".into(), 2)
            }
        } else if !r.is_empty() && broker_name != "NOT CONFIGURED" && broker_name != "N/A" {
            (format!("○ Disconnected ({})", r), 3)
        } else {
            ("Connection: N/A".into(), 0)
        }
    };
    let strategy_id = state
        .strategy_facts
        .as_ref()
        .map(|f| f.id.clone())
        .filter(|id| !id.trim().is_empty())
        .or_else(|| state.selected_strategy().map(str::to_string));
    let strategy_label = strategy_id.clone().unwrap_or_else(|| "—".into());
    let strategy_tone = if strategy_id.is_some() { 4 } else { 0 };
    let strategy_sub = match &state.strategy_facts {
        // Registry runtime_state is the loaded/armed registry word ("ACTIVE"),
        // NOT the execution state. Printing it under the strategy name made a
        // stopped session look live, so only genuinely descriptive facts ride
        // this line — the lifecycle itself lives in its own STATUS field.
        Some(facts) => {
            let mut parts: Vec<String> = Vec::new();
            if !facts.timeframe.trim().is_empty() {
                parts.push(facts.timeframe.clone());
            }
            if !facts.direction.trim().is_empty() {
                parts.push(facts.direction.clone());
            }
            if parts.is_empty() {
                String::new()
            } else {
                parts.join(" · ")
            }
        }
        None => String::new(),
    };
    let blockers = state.start_blockers();

    let (note_text, note_tone) = match state.action_note.as_deref() {
        Some(n) if n.starts_with("start requested") || n.starts_with("stop requested") => {
            (n.to_string(), 4)
        }
        Some(n) if n.starts_with("EXECUTION HALTED") => (n.to_string(), 3),
        Some(n)
            if n.starts_with("START BLOCKED")
                || n.starts_with("live gates not satisfied")
                || n.contains("No execution backend")
                || n.contains("timed out") =>
        {
            (n.to_string(), 3)
        }
        Some(n) if n.is_empty() => (String::new(), 0),
        Some(n) => (n.to_string(), 2),
        None => {
            if has_unreconciled {
                (
                    format!(
                        "⚠ Command outcome UNKNOWN ({}) — awaiting authoritative snapshot reconciliation",
                        state.unreconciled_commands.join(", ")
                    ),
                    3,
                )
            } else if stale_or_unverified {
                let reason = if !state.snapshot_stale_reason.trim().is_empty() {
                    state.snapshot_stale_reason.trim()
                } else if !state.gateway.last_error.trim().is_empty() {
                    state.gateway.last_error.trim()
                } else if gw_status_upper.is_empty() {
                    "snapshot stale"
                } else {
                    gw_status_upper.as_str()
                };
                (
                    format!(
                        "⚠ STALE SNAPSHOT ({reason}) — last known data shown; controls fail-closed"
                    ),
                    2,
                )
            } else if state.session == SessionStatus::Running
                && (state.websocket.status == "MARKET CLOSED"
                    || state.market_data.status == "MARKET CLOSED"
                    || state.websocket.status == "HOLIDAY"
                    || state.websocket.status == "PRE-MARKET"
                    || state.websocket.status == "UNKNOWN")
            {
                (
                    "● ENGINE RUNNING · Awaiting market open (09:15 IST) — data pipeline & broker ready"
                        .to_string(),
                    1,
                )
            } else {
                (String::new(), 0)
            }
        }
    };
    let capital_valid = state.has_valid_capital();
    // STEP 6: "NOT READY" alone did not say WHY. The sub-line names the
    // missing fact (the capital source and its value), so the operator never
    // has to cross-reference the inspector to learn that sizing is blocked
    // because the broker reported no funds — not because the engine failed.
    let (risk_label, risk_tone, risk_sub) = if !capital_valid {
        (
            "● NOT READY".to_string(),
            3,
            match state.capital.source.as_str() {
                "broker" => "BROKER CAPITAL: NOT AVAILABLE".to_string(),
                "" => "CAPITAL: NOT AVAILABLE".to_string(),
                other => format!("CAPITAL: NOT AVAILABLE ({})", other.to_uppercase()),
            },
        )
    } else {
        let (raw_label, raw_tone) = (state.risk_status.label(), state.risk_status.badge());
        let sub = format!(
            "{:.0}x LEV · ₹{:.0} MAX RISK/STOCK",
            state.risk_engine.leverage,
            state.risk_engine.max_allowed_risk()
        );
        (raw_label.to_string(), raw_tone, sub)
    };

    // Broker Capital facts for the dedicated toolbar panel
    let cap_broker_name = if !state.capital.broker_name.is_empty() {
        state.capital.broker_name.clone()
    } else if !state.broker.name.is_empty()
        && state.broker.name != "NOT CONFIGURED"
        && state.broker.name != "N/A"
    {
        state.broker.name.to_uppercase()
    } else {
        String::new()
    };

    let (cap_value, cap_tone, cap_sub, cap_status) = match state.capital.status.as_str() {
        "CONNECTED" => {
            if let Some(avail) = state.capital.available_margin {
                (
                    format_inr(avail),
                    1,
                    if !state.capital.label.is_empty() {
                        state.capital.label.clone()
                    } else {
                        "Available margin".to_string()
                    },
                    "CONNECTED".to_string(),
                )
            } else {
                (
                    "Unavailable".to_string(),
                    0,
                    "Funds unavailable".to_string(),
                    "UNAVAILABLE".to_string(),
                )
            }
        }
        "LOGIN REQUIRED" => (
            "Unavailable".to_string(),
            3,
            "Session expired — login required".to_string(),
            "LOGIN REQUIRED".to_string(),
        ),
        "ERROR" => (
            "Unavailable".to_string(),
            3,
            "Broker API error".to_string(),
            "ERROR".to_string(),
        ),
        "UNAVAILABLE" => (
            "Unavailable".to_string(),
            0,
            "Funds not exposed by broker".to_string(),
            "UNAVAILABLE".to_string(),
        ),
        "NOT CONFIGURED" => (
            "Unavailable".to_string(),
            0,
            "Configure in SYSTEM → BROKERS".to_string(),
            "NOT CONFIGURED".to_string(),
        ),
        _ => {
            if state.broker.connected == Some(true) {
                if let Some(avail) = state.capital.available_margin {
                    (
                        format_inr(avail),
                        1,
                        if !state.capital.label.is_empty() {
                            state.capital.label.clone()
                        } else {
                            "Available margin".to_string()
                        },
                        "CONNECTED".to_string(),
                    )
                } else {
                    (
                        "Unavailable".to_string(),
                        0,
                        "Funds unavailable".to_string(),
                        "UNAVAILABLE".to_string(),
                    )
                }
            } else {
                (
                    "Unavailable".to_string(),
                    0,
                    "Broker disconnected".to_string(),
                    "DISCONNECTED".to_string(),
                )
            }
        }
    };

    let cap_last_updated = if !state.capital.last_updated.is_empty() {
        state.capital.last_updated.clone()
    } else {
        snapshot_clock(state)
    };

    let bar = BarView {
        mode: state.mode.kind(),
        broker_label: broker_name.into(),
        broker_tone,
        conn_label,
        conn_tone,
        strategy_label: strategy_label.clone(),
        strategy_tone,
        strategy_sub,
        risk_label: risk_label.clone(),
        risk_tone,
        risk_sub,
        recon_label: text_or_na(&state.reconciliation.status),
        recon_tone: reconciliation_tone(
            &state.reconciliation.status,
            state.reconciliation.blocks_live,
        ),
        recon_sub: format!(
            "Positions: {} | Orders: {}",
            text_or_na(&state.reconciliation.positions),
            text_or_na(&state.reconciliation.orders)
        ),
        exec_label: if state.kill_halted {
            "■ HALTED"
        } else {
            "● ENABLED"
        }
        .into(),
        exec_tone: if state.kill_halted { 3 } else { 1 },
        inspector_open: state.inspector_open,
        note: note_text,
        note_tone,
        capital_broker_name: cap_broker_name,
        capital_value: cap_value,
        capital_sub: cap_sub,
        capital_status: cap_status,
        capital_tone: cap_tone,
        capital_last_updated: cap_last_updated,
    };

    // ── market region ──
    let has_data = matches!(state.market_state, DataState::Ready) && !state.bars.is_empty();
    let shown_bars = if state.market_bar_count > 0 {
        state.market_bar_count
    } else {
        state.bars.len()
    };
    let symbol = if state.market_symbol.trim().is_empty() {
        "—"
    } else {
        state.market_symbol.as_str()
    };
    let timeframe = if state.market_timeframe.trim().is_empty() {
        "—"
    } else {
        state.market_timeframe.as_str()
    };
    let (title, detail) = match state.market_state {
        DataState::NoData => (
            "NO MARKET DATA".into(),
            format!("Symbol: {}  ·  Timeframe: {}  ·  Source: Market Store  ·  Next: select a symbol with available history", symbol, timeframe),
        ),
        DataState::Loading => (
            "LOADING MARKET DATA".into(),
            format!("Symbol: {}  ·  Timeframe: {}  ·  Source: Market Store", symbol, timeframe),
        ),
        DataState::Ready => (
            format!("{} · {}", symbol, timeframe),
            format!("{} bars · source: market store (SQLite)", shown_bars),
        ),
        DataState::Stale => (
            "STALE MARKET DATA".into(),
            format!("Symbol: {}  ·  Timeframe: {}  ·  last bars are delayed", symbol, timeframe),
        ),
        DataState::Error => (
            "MARKET DATA ERROR".into(),
            "data source failed — check the DATA workspace".into(),
        ),
    };
    let mut header = format!("{} {}", symbol, timeframe);
    if let Some(price) = state.market_last_price {
        header.push_str(&format!("  ·  {}", grouped(price)));
    }
    let market = MarketView {
        has_data,
        state_label: state.market_state.label().into(),
        tone: state.market_state.badge(),
        title,
        detail,
        header,
        feed_label: match state.feed_kind.as_str() {
            "live" => "FEED: BROKER LIVE".into(),
            "local" => "FEED: LOCAL TAIL".into(),
            "none" => "FEED: NONE".into(),
            _ => String::new(),
        },
        feed_tone: match state.feed_kind.as_str() {
            "live" => 1,
            "local" => 2,
            "none" => 0,
            _ => 0,
        },
        updated_label: snapshot_clock(state),
    };

    // ── session setup ──
    let (session_label, session_tone) = if state.host_mode && stale_or_unverified {
        if state.snapshot_time.trim().is_empty()
            && matches!(
                gw_status_upper.as_str(),
                "CONNECTING" | "AUTHENTICATING" | "OFFLINE" | "ERROR"
            )
        {
            ("○ UNKNOWN", 2)
        } else {
            match state.session {
                SessionStatus::Running => ("● STALE (LAST: RUNNING)", 2),
                SessionStatus::Starting | SessionStatus::Stopping => ("● STALE (TRANSITIONING)", 2),
                SessionStatus::Stopped => ("○ STALE (STOPPED)", 2),
                SessionStatus::Halted => ("■ STALE (HALTED)", 3),
                SessionStatus::Error => ("✕ STALE (ERROR)", 3),
            }
        }
    } else {
        (state.session.label(), state.session.badge())
    };
    let merged_blockers = {
        let mut merged = LiveState::deduplicate_blockers(&blockers, &state.status_reason);
        // In ERROR the service's own failure reason is the primary truth,
        // even when a venue blocker (e.g. broker auth) was listed first -
        // otherwise a missing-history recovery failure is hidden behind it.
        let reason = state.status_reason.trim();
        if state.session == SessionStatus::Error && !reason.is_empty() {
            if let Some(pos) = merged.iter().position(|b| b.trim() == reason) {
                let line = merged.remove(pos);
                merged.insert(0, line);
            }
        }
        merged
    };
    let setup = SetupView {
        quantity: grouped(state.quantity),
        session_label: session_label.into(),
        session_tone,
        can_start: state.can_start(),
        start_clickable: state.start_clickable(),
        can_stop: state.can_stop(),
        needs_live_confirm: state.mode == ExecMode::Live
            && !state.live_confirmed
            && state.venue_gates_ready(),
        confirmed_live: state.live_confirmed && !stale_or_unverified,
        confirm_dialog_open: state.confirm_dialog_open,
        blockers: merged_blockers.clone(),
        blockers_line: merged_blockers.join(" • "),
        venue_blockers: blockers
            .iter()
            .filter(|b| !LiveState::is_confirmation_blocker(b))
            .cloned()
            .collect(),
        symbol_total: {
            // Phase 1 strategy-first status: no selection names the required
            // next step instead of a misleading generic count; a selection
            // reports exactly how many symbols that strategy has configured.
            match state.selected_strategy() {
                None => "Select a strategy to configure symbols.".into(),
                Some(_) => format!(
                    "{} symbols configured",
                    state.store_total.unwrap_or(state.symbols.len()),
                ),
            }
        },
        strategy_names: state.strategies.clone(),
        strategy_selected: state.strategy_index.map_or(-1, |i| i as i32),
        stock_universe: state.symbols.iter().map(|s| s.symbol.clone()).collect(),
        universe_exchange: state.universe_exchange(),
        timeframe_names: state.timeframes.clone(),
        timeframe_selected: state.timeframe_index.map_or(-1, |i| i as i32),
        pending_start: state.session != SessionStatus::Running
            && (state.pending_action.as_deref() == Some("start")
                || state.session == SessionStatus::Starting),
        pending_stop: state.session != SessionStatus::Stopped
            && (state.pending_action.as_deref() == Some("stop")
                || state.session == SessionStatus::Stopping),
        daily_auto_status: state.daily_auto_status,
        daily_auto_enabled: state.daily_auto_status != 0,
        lifecycle_stage: state.lifecycle_stage.clone(),
        lifecycle_detail: state.lifecycle_detail.clone(),
        lifecycle_done: state.lifecycle_done as i32,
        lifecycle_total: state.lifecycle_total as i32,
    };

    // ── readiness (gate rows, exact backend reasons) ──
    let gates = state
        .gates
        .iter()
        .map(|g| GateRow {
            name: g.name.clone(),
            status: g.status.label().into(),
            tone: g.status.badge(),
            reason: g.reason.clone(),
        })
        .collect();

    // ── tables ──
    let positions: Vec<PositionRowView> = state
        .positions
        .iter()
        .take(BLOTTER_VIEW_CAP)
        .map(|p| PositionRowView {
            symbol: p.symbol.clone(),
            side: p.side.clone(),
            side_tone: side_tone(&p.side),
            qty: p.quantity.clone(),
            entry: p.entry.clone(),
            current: p.current.clone(),
            pnl: p.pnl.clone(),
            pnl_tone: pnl_tone(&p.pnl),
            pnl_pct: p
                .pnl_pct
                .map_or_else(|| "—".into(), |v| format!("{:+.2}%", v)),
            status: p.status.clone(),
        })
        .collect();
    let today = state.today_session_date.as_str();
    let orders: Vec<OrderRowView> = state
        .orders
        .iter()
        .rev()
        .take(BLOTTER_VIEW_CAP)
        .map(|o| {
            let bucket = if order_needs_attention(o) {
                1
            } else if !today.is_empty() && o.session_date == today {
                0
            } else {
                2
            };
            OrderRowView {
                order_id: o.order_id.clone(),
                strategy: o.strategy.clone(),
                symbol: o.symbol.clone(),
                side: o.side.clone(),
                side_tone: side_tone(&o.side),
                qty: o.quantity.clone(),
                order_type: o.order_type.clone(),
                price: o.price.clone(),
                status: o.status.clone(),
                time: o.time.clone(),
                broker: o.broker.clone(),
                status_tone: order_status_tone(&o.status),
                reason: o.reason.clone(),
                plain_status: plain_order_status(&o.status).into(),
                plain_detail: plain_order_detail(o),
                bucket,
                record_time: order_record_time(o),
                filled_qty: o.filled_qty.clone(),
                remaining_qty: o.remaining_qty.clone(),
                broker_order_id: o.broker_order_id.clone(),
                limit_price: o.limit_price.clone(),
                intent_id: o.intent_id.clone(),
                session_date: o.session_date.clone(),
                timeline: o.timeline.clone(),
                details: order_details(o),
            }
        })
        .collect();
    let orders_today_rows: Vec<OrderRowView> = orders
        .iter()
        .filter(|o| !today.is_empty() && o.session_date == today)
        .cloned()
        .collect();
    let orders_attention_rows: Vec<OrderRowView> =
        orders.iter().filter(|o| o.bucket == 1).cloned().collect();
    let orders_history_rows: Vec<OrderRowView> =
        orders.iter().filter(|o| o.bucket == 2).cloned().collect();
    let has_orders_today = !orders_today_rows.is_empty();
    let has_orders_attention = !orders_attention_rows.is_empty();
    let has_orders_history = !orders_history_rows.is_empty();
    let orders_today_count = orders_today_rows.len().to_string();
    let orders_attention_count = orders_attention_rows.len().to_string();
    let orders_history_count = orders_history_rows.len().to_string();
    let open_positions_count = state.positions.len().to_string();
    let count_plain = |rows: &[OrderRowView], prefix: &str| -> usize {
        rows.iter()
            .filter(|o| o.plain_status.starts_with(prefix))
            .count()
    };
    let orders_summary = format!(
        "{} completed · {} pending · {} rejected · {} cancelled",
        count_plain(&orders_today_rows, "Completed"),
        count_plain(&orders_today_rows, "Waiting"),
        count_plain(&orders_today_rows, "Rejected"),
        count_plain(&orders_today_rows, "Cancelled"),
    );
    let fills: Vec<FillRowView> = state
        .fills
        .iter()
        .rev()
        .take(BLOTTER_VIEW_CAP)
        .map(|f| FillRowView {
            time: f.time.clone(),
            symbol: f.symbol.clone(),
            side: f.side.clone(),
            qty: f.quantity.clone(),
            price: f.price.clone(),
            order_id: f.order_id.clone(),
            strategy: f.strategy.clone(),
            side_tone: side_tone(&f.side),
        })
        .collect();

    let total = match (state.pnl.realized, state.pnl.unrealized) {
        (Some(r), Some(u)) => Some(r + u),
        (Some(r), None) => Some(r),
        (None, Some(u)) => Some(u),
        _ => None,
    };
    let pnl_tone_val = |val: Option<f64>| match val {
        Some(v) if v > 0.0 => 1,
        Some(v) if v < 0.0 => 3,
        _ => 0,
    };
    let stats = vec![
        Stat {
            label: "REALIZED".into(),
            value: money_opt(state.pnl.realized),
            tone: pnl_tone_val(state.pnl.realized),
        },
        Stat {
            label: "UNREALIZED".into(),
            value: money_opt(state.pnl.unrealized),
            tone: pnl_tone_val(state.pnl.unrealized),
        },
        Stat {
            label: "TOTAL".into(),
            value: money_opt(total),
            tone: pnl_tone_val(total),
        },
        Stat {
            label: "EXPOSURE".into(),
            value: state.pnl.exposure.map_or_else(|| "N/A".into(), grouped),
            tone: 0,
        },
        Stat {
            label: "ORDERS".into(),
            value: state.pnl.orders.map_or("N/A".into(), |v| v.to_string()),
            tone: 0,
        },
        Stat {
            label: "FILLS".into(),
            value: state.pnl.fills.map_or("N/A".into(), |v| v.to_string()),
            tone: 0,
        },
        Stat {
            label: "W / L".into(),
            value: match (state.pnl.wins, state.pnl.losses) {
                (Some(w), Some(l)) => format!("{} / {}", w, l),
                _ => "N/A".into(),
            },
            tone: 0,
        },
    ];

    // ── watchlist (filter is a viewport policy; counts stay true) ──
    let visible_symbols: Vec<SymbolRow> = state
        .symbols
        .iter()
        .enumerate()
        .filter(|(_, s)| {
            state.symbol_filter.is_empty() || s.symbol.to_lowercase().contains(&state.symbol_filter)
        })
        .take(SYMBOL_VIEW_CAP)
        .map(|(i, s)| {
            let (status, status_tone) = if !s.in_store {
                ("NOT FOUND", 3)
            } else if s.ltp.is_none() {
                ("NO MARKET DATA", 2)
            } else {
                ("AVAILABLE", 1)
            };
            SymbolRow {
                real_index: i as i32,
                name: s.symbol.clone(),
                checked: s.checked,
                ltp: s.ltp.map_or_else(|| "—".into(), grouped),
                change: s
                    .change_pct
                    .map_or_else(|| "—".into(), |c| format!("{:+.2}%", c)),
                change_tone: match s.change_pct {
                    Some(c) if c > 0.0 => 1,
                    Some(c) if c < 0.0 => 3,
                    _ => 0,
                },
                status: status.into(),
                status_tone,
            }
        })
        .collect();

    // ── events (fixed category buckets only — never per-row inventions) ──
    let event_types: Vec<String> = std::iter::once("ALL".to_string())
        .chain(EVENT_CATEGORIES.iter().map(|c| c.to_string()))
        .collect();
    let events: Vec<EventRowView> = state
        .visible_events()
        .into_iter()
        .rev()
        .take(BLOTTER_VIEW_CAP)
        .map(|e| EventRowView {
            timestamp: e.timestamp.clone(),
            time: format_event_time(&e.timestamp),
            strategy: e.strategy.clone(),
            symbol: e.symbol.clone(),
            event: e.event.clone(),
            status: e.status.clone(),
            status_tone: match e.status.to_ascii_uppercase().as_str() {
                "OK" => 1,
                "ERROR" | "FAIL" | "UNKNOWN" | "REJECTED" => 3,
                _ => 0,
            },
            level: e.status.to_ascii_uppercase(),
            category: e.category.clone(),
        })
        .collect();

    // ── WebSocket facts view ──
    let ws_status_upper = state.websocket.status.trim().to_uppercase();
    let (ws_status, ws_tone) = match ws_status_upper.as_str() {
        "CONNECTED" | "LIVE" | "MARKET OPEN" => (ws_status_upper.clone(), 1),
        "MARKET CLOSED" => ("MARKET CLOSED".to_string(), 0),
        "HOLIDAY" => ("HOLIDAY".to_string(), 0),
        "PRE-MARKET" | "PRE_MARKET" | "PRE_OPEN" => ("PRE-MARKET".to_string(), 2),
        "UNKNOWN" => ("UNKNOWN".to_string(), 2),
        "CONNECTING" => ("CONNECTING".to_string(), 2),
        "RECONNECTING" => ("RECONNECTING".to_string(), 2),
        "DEGRADED" | "STALE" => (ws_status_upper.clone(), 2),
        "DISCONNECTED" => ("DISCONNECTED".to_string(), 3),
        "ERROR" | "OFFLINE" => (ws_status_upper.clone(), 3),
        "" => ("DISCONNECTED".to_string(), 3),
        other => (other.to_string(), 0),
    };
    let ws_sub = match ws_status.as_str() {
        "MARKET CLOSED" | "HOLIDAY" | "PRE-MARKET" | "UNKNOWN" => {
            if !state.websocket.session_desc.is_empty() {
                state.websocket.session_desc.clone()
            } else if state.websocket.subscribed_symbols > 0 {
                format!("{} symbols", state.websocket.subscribed_symbols)
            } else {
                "—".into()
            }
        }
        _ => {
            if state.websocket.subscribed_symbols > 0 {
                format!("{} symbols", state.websocket.subscribed_symbols)
            } else if !state.websocket.session_desc.is_empty() {
                state.websocket.session_desc.clone()
            } else {
                "—".into()
            }
        }
    };
    let ws = WebSocketView {
        status: ws_status,
        tone: ws_tone,
        latency: state
            .websocket
            .latency_ms
            .map_or("—".into(), |ms| format!("{:.0} ms", ms)),
        sub: ws_sub,
        last_tick: if state.websocket.last_tick_time.is_empty() {
            "—".into()
        } else {
            state.websocket.last_tick_time.clone()
        },
        last_error: state.websocket.last_error.clone(),
    };

    // ── Market Data facts view ──
    // Missing/unknown feed status is NEVER green: an execution workstation
    // painting "STREAMING" over an unreported or dead feed hides the one
    // event that can strand a naked position.
    let md_status = if state.market_data.status.is_empty() {
        "NOT REPORTED".to_string()
    } else {
        state.market_data.status.clone()
    };
    let md = MarketDataView {
        tone: match md_status.as_str() {
            "STREAMING" | "LIVE" | "MARKET OPEN" => 1,
            "MARKET CLOSED" | "HOLIDAY" => 0,
            "PRE-MARKET" | "PRE_MARKET" | "PRE_OPEN" | "UNKNOWN" | "WAITING" | "STALE"
            | "CONNECTING" | "DEGRADED" | "NOT REPORTED" => 2,
            "NO DATA" | "STOPPED" | "ERROR" | "FAILED" | "DISCONNECTED" => 3,
            _ => 2,
        },
        status: md_status,
        sub: format!("{} symbols", state.market_data.subscribed_symbols),
        last_tick: if state.market_data.last_tick_time.is_empty() {
            "—".into()
        } else {
            state.market_data.last_tick_time.clone()
        },
        freshness: state
            .market_data
            .freshness_age_s
            .map_or("—".into(), |s| format!("{:.1}s", s)),
    };

    // ── Active Strategy card view ──
    // STRATEGY STATUS is the SESSION's real lifecycle, never the registry's
    // own status word. The registry reports "ACTIVE" for a strategy that is
    // merely LOADED — printing that next to the strategy name made a
    // configured-but-stopped session read as if it were executing. The only
    // authority for "is it running" is the backend session fact, and a kill
    // switch outranks even that.
    let (active_strat_status, active_strat_status_tone) = if state.host_mode && stale_or_unverified
    {
        if state.snapshot_time.trim().is_empty() {
            ("○ UNKNOWN", 2)
        } else if matches!(state.session, SessionStatus::Running) {
            ("● STALE (LAST: RUNNING)", 2)
        } else if state.kill_halted {
            ("HALTED (STALE)", 3)
        } else {
            ("○ STALE", 2)
        }
    } else if state.kill_halted {
        ("HALTED", 3)
    } else if state.pending_action.as_deref() == Some("start") {
        ("STARTING", 2)
    } else if state.pending_action.as_deref() == Some("stop") {
        ("STOPPING", 2)
    } else if state.pending_action.as_deref() == Some("halt") {
        ("HALTED", 3)
    } else {
        (state.session.label(), state.session.badge())
    };
    let mode_str = state.mode.label();
    // Counts come from the real book. The registry reports a configured
    // universe size; the signal/order tallies are only printed when the
    // backend actually reported them, never a hardcoded example.
    let signals_today = state
        .watchlist_rows
        .iter()
        .filter(|r| !r.signal.is_empty() && r.signal != "—" && r.signal != "--")
        .count();
    let derived_submitted = state
        .orders
        .len()
        .max(state.pnl.orders.map(|n| n as usize).unwrap_or(0));
    let derived_filled = state
        .orders
        .iter()
        .filter(|o| {
            matches!(
                o.status.to_ascii_uppercase().as_str(),
                "FILLED" | "COMPLETE"
            )
        })
        .count()
        .max(state.fills.len());
    let derived_rejected = state
        .orders
        .iter()
        .filter(|o| {
            let s = o.status.to_ascii_uppercase();
            s.contains("REJECT") || s.contains("DENIED")
        })
        .count();
    let derived_cancelled = state
        .orders
        .iter()
        .filter(|o| {
            let s = o.status.to_ascii_uppercase();
            s.contains("CANCEL") || s.contains("EXPIRE")
        })
        .count();
    let derived_pending = if let Some(open) = state.open_order_count {
        open
    } else {
        state
            .orders
            .iter()
            .filter(|o| {
                let s = o.status.to_ascii_uppercase();
                s.contains("WORKING")
                    || s.contains("OPEN")
                    || s.contains("SUBMIT")
                    || s.contains("PENDING")
                    || s.contains("ACCEPT")
            })
            .count()
    };

    let orders_submitted = if state.orders_submitted > 0 {
        state.orders_submitted
    } else {
        derived_submitted
    };
    let orders_filled = if state.orders_filled > 0 {
        state.orders_filled
    } else {
        derived_filled
    };
    let orders_rejected = if state.orders_rejected > 0 {
        state.orders_rejected
    } else {
        derived_rejected
    };
    let orders_cancelled = if state.orders_cancelled > 0 {
        state.orders_cancelled
    } else {
        derived_cancelled
    };
    let orders_pending = if state.orders_pending > 0 {
        state.orders_pending
    } else {
        derived_pending
    };

    let orders_sent = orders_submitted;
    let fills_count = orders_filled;
    let mut orders_detail = format!(
        "{} submitted · {} filled · {} rejected · {} pending",
        orders_submitted, orders_filled, orders_rejected, orders_pending,
    );
    if orders_cancelled > 0 {
        orders_detail.push_str(&format!(" · {} cancelled", orders_cancelled));
    }
    let orders_today_label = if let Some(today_orders) = state.orders_today_count {
        if orders_sent > today_orders {
            let today_fills = state.fills_today_count.unwrap_or(0);
            format!(
                "{} today ({} fills) · {} all-session ({} filled)",
                today_orders, today_fills, orders_sent, fills_count
            )
        } else {
            format!("{} sent ({} filled)", orders_sent, fills_count)
        }
    } else {
        format!("{} sent ({} filled)", orders_sent, fills_count)
    };
    // One wall-clock reading per projection: the engine uptime clock and the
    // running duration must agree and reset together — and both derive from
    // the backend's authoritative start epoch, never from render time.
    let wall_now_secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let engine_running = matches!(state.session, SessionStatus::Running) && !stale_or_unverified;
    let active_strat = ActiveStrategyView {
        name: strategy_label.clone(),
        status: active_strat_status.into(),
        status_tone: active_strat_status_tone,
        mode: mode_str.into(),
        mode_tone: match mode_str {
            "LIVE" => 3,
            _ => 1,
        },
        started_at: if !state.started_at.is_empty() && state.started_at != "—" {
            format_ist_display(&state.started_at)
        } else {
            "Start time unavailable".into()
        },
        stopped_at: if !state.stopped_at.is_empty() && state.stopped_at != "—" {
            format_ist_display(&state.stopped_at)
        } else {
            "—".into()
        },
        duration: match state.session {
            SessionStatus::Running => {
                if let Some(elapsed) = state.elapsed_secs_since_start(wall_now_secs) {
                    format_elapsed(elapsed)
                } else if !state.session_duration.is_empty() && state.session_duration != "—" {
                    state.session_duration.clone()
                } else {
                    "—".into()
                }
            }
            SessionStatus::Stopped | SessionStatus::Error | SessionStatus::Halted => {
                if !state.session_duration.is_empty() && state.session_duration != "—" {
                    state.session_duration.clone()
                } else {
                    "—".into()
                }
            }
            _ => "—".into(),
        },
        engine_running,
        engine_clock: if engine_running {
            state
                .elapsed_secs_since_start(wall_now_secs)
                .map(format_hms)
                .unwrap_or_default()
        } else {
            String::new()
        },
        symbols_count: state
            .strategy_facts
            .as_ref()
            .and_then(|f| f.universe)
            .map(|n| format!("{n}"))
            .unwrap_or_else(|| format!("{}", state.watchlist_rows.len().max(state.symbols.len()))),
        today_signals: if state.signals_generated > 0 {
            state.signals_generated.to_string()
        } else {
            signals_today.to_string()
        },
        current_position: state.positions.len().to_string(),
        orders_today: orders_today_label,
        orders_detail,
        strategy_logic: state
            .strategy_facts
            .as_ref()
            .filter(|f| !f.reference_window.trim().is_empty())
            .map(|f| {
                format!(
                    "Direction {} · Reference window {} · Timeframe {}",
                    text_or_na(&f.direction),
                    f.reference_window,
                    text_or_na(&f.timeframe)
                )
            })
            .unwrap_or_default(),
    };

    // ── Watchlist filter chips and search ──
    // STEP 26: the chip set is the EXECUTION vocabulary the operator filters
    // by. Counts are computed from the rows every projection, so a chip can
    // never claim a total the table does not hold. "ORDER" additionally counts
    // any live working order, which is what an operator means by it.
    let total_count = state.watchlist_rows.len();
    let has_signal =
        |r: &WatchlistStockRow| !r.signal.is_empty() && r.signal != "—" && r.signal != "--";
    let has_order = |r: &WatchlistStockRow| {
        r.order
            .as_deref()
            .map(|o| {
                let o = o.to_ascii_uppercase();
                o.contains("WORKING")
                    || o.contains("SUBMIT")
                    || o.contains("SENT")
                    || o.contains("ACKNOWLEDG")
                    || o.contains("PENDING")
            })
            .unwrap_or(false)
    };
    let in_position = |r: &WatchlistStockRow| !r.position.is_empty() && r.position != "FLAT";
    let risk_ok = |r: &WatchlistStockRow| state.risk_engine_agrees(r);
    let rejected = |r: &WatchlistStockRow| {
        r.order
            .as_deref()
            .map(|o| {
                let o = o.to_ascii_uppercase();
                o.contains("REJECT")
                    || o.contains("FAIL")
                    || o.contains("DENIED")
                    || o.contains("CANCEL")
            })
            .unwrap_or(false)
            || r.status.to_ascii_uppercase().contains("REJECT")
    };
    // READY means "the engine would size this and nothing blocks it". It is
    // deliberately DISJOINT from WAITING, which owns the rows that are simply
    // watching with nothing to act on — otherwise one row would appear under
    // two chips and the counts would read like a contradiction.
    let ready_count = state
        .watchlist_rows
        .iter()
        .filter(|r| risk_ok(r) && !has_signal(r) && !in_position(r) && !has_order(r))
        .count();
    let signal_count = state
        .watchlist_rows
        .iter()
        .filter(|r| has_signal(r))
        .count();
    let order_count = state.watchlist_rows.iter().filter(|r| has_order(r)).count();
    let in_pos_count = state
        .watchlist_rows
        .iter()
        .filter(|r| in_position(r))
        .count();
    // WAITING owns only the rows that have NOTHING actionable: no signal, no
    // position, no order, and no real entry/stop for the engine to judge. A
    // row WITH levels that the engine refused belongs to RISK BLOCKED alone —
    // counting it here too would let one row appear under two chips and the
    // counts would read like a contradiction.
    let waiting_count = state
        .watchlist_rows
        .iter()
        .filter(|r| {
            !has_signal(r)
                && !in_position(r)
                && !has_order(r)
                && !rejected(r)
                && !(r.entry_price.is_some() && r.stop_price.is_some())
                && !matches!(r.status.as_str(), "NO DATA" | "NOT FOUND")
        })
        .count();
    let no_data_count = state
        .watchlist_rows
        .iter()
        .filter(|r| matches!(r.status.as_str(), "NO DATA" | "NOT FOUND"))
        .count();
    // RISK BLOCKED is reserved for rows the ENGINE refused: it needs real
    // entry/stop to judge. A row with no levels yet has nothing to block, so
    // it stays in WAITING rather than being reported as a risk failure.
    let risk_blocked_count = state
        .watchlist_rows
        .iter()
        .filter(|r| r.entry_price.is_some() && r.stop_price.is_some() && !risk_ok(r))
        .count();
    let rejected_count = state.watchlist_rows.iter().filter(|r| rejected(r)).count();

    let filter_chip_counts = format!(
        "ALL ({}) | READY ({}) | SIGNAL ({}) | ORDER ({}) | IN POSITION ({}) | WAITING ({}) | NO DATA ({}) | RISK BLOCKED ({}) | REJECTED ({})",
        total_count,
        ready_count,
        signal_count,
        order_count,
        in_pos_count,
        waiting_count,
        no_data_count,
        risk_blocked_count,
        rejected_count
    );
    // STEP 26 asks for nine runtime-driven filters; the list is built (not
    // hardcoded to nine entries) so adding one later needs no layout change.
    let filter_chips = vec![
        format!("ALL ({})", total_count),
        format!("READY ({})", ready_count),
        format!("SIGNAL ({})", signal_count),
        format!("ORDER ({})", order_count),
        format!("IN POSITION ({})", in_pos_count),
        format!("WAITING ({})", waiting_count),
        format!("NO DATA ({})", no_data_count),
        format!("RISK BLOCKED ({})", risk_blocked_count),
        format!("REJECTED ({})", rejected_count),
    ];
    let filter_chip_selected = state.filter_chip_index as i32;

    let search_lower = state.search_query.trim().to_lowercase();
    let mut filtered_rows: Vec<&WatchlistStockRow> = Vec::new();

    for row in &state.watchlist_rows {
        // STEP 26: the chip index selects ONE bucket, and each predicate below
        // is literally the same closure the chip's count used, so a chip can
        // never show N and then reveal a different number of rows.
        let matches_filter = match state.filter_chip_index {
            1 => risk_ok(row) && !has_signal(row) && !in_position(row) && !has_order(row),
            2 => has_signal(row),
            3 => has_order(row),
            4 => in_position(row),
            5 => {
                !has_signal(row)
                    && !in_position(row)
                    && !has_order(row)
                    && !rejected(row)
                    && !(row.entry_price.is_some() && row.stop_price.is_some())
                    && !matches!(row.status.as_str(), "NO DATA" | "NOT FOUND")
            }
            6 => matches!(row.status.as_str(), "NO DATA" | "NOT FOUND"),
            7 => row.entry_price.is_some() && row.stop_price.is_some() && !risk_ok(row),
            8 => rejected(row),
            _ => true,
        };
        if !matches_filter {
            continue;
        }

        if !search_lower.is_empty() {
            let sym_match = row.symbol.to_lowercase().contains(&search_lower);
            let clean_match = row.clean_symbol.to_lowercase().contains(&search_lower);
            if !sym_match && !clean_match {
                continue;
            }
        }

        filtered_rows.push(row);
    }

    // ── Selected Stock Details view ──
    // Derive highlighted row and inspector from the same filtered watchlist selection.
    // Do not silently select the first stock when selection is invalid or filtered out.
    let chosen_row: Option<&WatchlistStockRow> = if !state.selected_symbol.is_empty() {
        filtered_rows
            .iter()
            .copied()
            .find(|r| r.symbol == state.selected_symbol || r.clean_symbol == state.selected_symbol)
    } else {
        None
    };

    let mut watchlist_views = Vec::new();
    let mut row_idx = 1;

    for row in &filtered_rows {
        let is_selected = chosen_row.map(|c| c.symbol == row.symbol).unwrap_or(false);

        let sym_disp = if !row.clean_symbol.is_empty() {
            row.clean_symbol.clone()
        } else {
            row.symbol.replace("NSE:", "").replace("-EQ", "")
        };

        let ltp_str = row.ltp.map_or("—".into(), |v| format!("{:.2}", v));
        let chg_str = row.change_pct.map_or("—".into(), |v| format!("{:+.2}%", v));
        let chg_tone = match row.change_pct {
            Some(v) if v > 0.0 => 1,
            Some(v) if v < 0.0 => 3,
            _ => 0,
        };

        let status_tone = match row.status.as_str() {
            "READY" | "IN POSITION" | "LIVE" => 1,
            "WAITING" | "WAIT" => 2,
            "NO DATA" | "NOT FOUND" | "STALE" | "NO TICKS" => 3,
            _ => 0,
        };

        let sig_tone = match row.signal.as_str() {
            "BUY" | "LONG" => 1,
            "SELL" | "SHORT" => 3,
            _ => 0,
        };

        let order_str = if let Some(ref o) = row.order {
            o.clone()
        } else if row.status == "WORKING" || row.status == "ORDER WORKING" {
            "WORKING".into()
        } else if row.status == "IN POSITION" {
            "FILLED".into()
        } else if row.status == "REJECTED" {
            "REJECTED".into()
        } else {
            "—".into()
        };
        // ── eligibility join (backend verdict by display symbol) ──
        // The backend keys verdicts by display symbol (`NSE:RELIANCE`);
        // a row with no verdict renders "—", never an invented level.
        let (elig_label, elig_tone) = state
            .eligibility
            .rows
            .iter()
            .find(|e| e.symbol == row.symbol || e.symbol == sym_disp)
            .map(|e| (e.level.clone(), eligibility_tone(&e.level)))
            .unwrap_or_else(|| ("—".into(), 0));
        let order_tone = match order_str.as_str() {
            "WORKING" | "SUBMITTING" => 2,
            "FILLED" => 1,
            "REJECTED" | "FAILED" => 3,
            _ => 0,
        };

        let pnl_str = if let Some(p) = row.pnl {
            format!("{:+.2}", p)
        } else {
            "—".into()
        };
        let pnl_tone = match row.pnl {
            Some(v) if v > 0.0 => 1,
            Some(v) if v < 0.0 => 3,
            _ => 0,
        };

        let rps = row
            .risk_per_share
            .or_else(|| match (row.entry_price, row.stop_price) {
                (Some(ep), Some(sp)) => Some((sp - ep).abs()),
                _ => None,
            });
        watchlist_views.push(WatchlistRowView {
            index: row_idx,
            symbol: sym_disp,
            full_symbol: row.symbol.clone(),
            ltp: ltp_str,
            change: chg_str,
            change_tone: chg_tone,
            ref_high: row.ref_high.map_or("—".into(), |v| format!("{:.2}", v)),
            ref_low: row.ref_low.map_or("—".into(), |v| format!("{:.2}", v)),
            break_low: row.break_low.map_or("—".into(), |v| format!("{:.2}", v)),
            entry: row.entry_price.map_or("—".into(), |v| format!("{:.2}", v)),
            risk_share: rps.map_or("—".into(), |v| format!("{:.2}", v)),
            qty: if capital_valid {
                row.qty.map_or("—".into(), |v| v.to_string())
            } else {
                "—".into()
            },
            max_allowed_risk: if capital_valid {
                format!("₹{:.2}", state.risk_engine.max_allowed_risk())
            } else {
                "—".into()
            },
            planned_risk: if capital_valid {
                row.planned_risk
                    .map_or("—".into(), |v| format!("₹{:.2}", v))
            } else {
                "—".into()
            },
            risk_util: if capital_valid {
                row.risk_util.map_or("—".into(), |v| format!("{:.1}%", v))
            } else {
                "—".into()
            },
            risk_util_tone: if capital_valid {
                match row.risk_util {
                    Some(v) if v >= 95.0 => 3,
                    Some(v) if v >= 80.0 => 2,
                    _ => 0,
                }
            } else {
                0
            },
            position: if row.position.is_empty() {
                "FLAT".into()
            } else {
                row.position.clone()
            },
            status: row.status.clone(),
            status_tone,
            signal: if row.signal.is_empty() {
                "—".into()
            } else {
                row.signal.clone()
            },
            signal_tone: sig_tone,
            order: order_str,
            order_tone,
            pnl: pnl_str,
            pnl_tone,
            last_update: if row.last_update.is_empty() {
                "—".into()
            } else {
                row.last_update.clone()
            },
            selected: is_selected,
            eligibility: elig_label,
            eligibility_tone: elig_tone,
            tick_trigger: row.tick_trigger,
        });

        row_idx += 1;
    }

    let (broker_cap_str, eff_cap_str, max_risk_str) = if capital_valid {
        let bc = state
            .capital
            .broker_capital
            .unwrap_or(state.risk_engine.raw_capital);
        (
            format!("₹{:.2}", bc),
            format!("₹{:.2}", state.risk_engine.effective_capital()),
            format!("₹{:.2}", state.risk_engine.max_allowed_risk()),
        )
    } else {
        ("NOT AVAILABLE".into(), "—".into(), "—".into())
    };
    let capital_source_label = if !state.capital.source.is_empty() {
        format!("CAPITAL SOURCE: {}", state.capital.source.to_uppercase())
    } else {
        "CAPITAL SOURCE: BROKER".into()
    };

    let (risk_valid, risk_banner) = if !capital_valid {
        (
            false,
            "[✕] RISK STATUS: NOT READY · Capital not available".to_string(),
        )
    } else {
        match chosen_row {
            Some(r) => match (r.qty, r.entry_price, r.stop_price) {
                (Some(q), Some(ep), Some(sp)) if q > 0 && ep > 0.0 && sp > 0.0 => {
                    let (ok, msg) = state.risk_engine.validate_planned_risk(q, ep, sp);
                    let banner = if ok {
                        format!(
                            "[✓] RISK VALIDATED · Planned ₹{:.2} <= Max ₹{:.2} · Safe to execute",
                            r.planned_risk.unwrap_or(0.0),
                            state.risk_engine.max_allowed_risk()
                        )
                    } else {
                        format!("[✕] RISK BLOCKED · {}", msg)
                    };
                    (ok, banner)
                }
                _ => (
                    false,
                    "[✕] RISK NOT VALIDATED · Missing entry, stop, or quantity".to_string(),
                ),
            },
            None => (
                false,
                "[—] RISK NOT VALIDATED · Select an instrument to inspect risk".to_string(),
            ),
        }
    };

    let selected_stock = match chosen_row {
        Some(r) => {
            let sym_disp = if !r.clean_symbol.is_empty() {
                r.clean_symbol.clone()
            } else {
                r.symbol.replace("NSE:", "").replace("-EQ", "")
            };

            fn norm_sym(s: &str) -> &str {
                s.trim()
                    .trim_start_matches("NSE:")
                    .trim_start_matches("BSE:")
                    .trim_end_matches("-EQ")
            }
            let sym_eq = |candidate: &str| {
                !sym_disp.trim().is_empty()
                    && norm_sym(candidate).eq_ignore_ascii_case(norm_sym(&sym_disp))
            };
            let pos_match = state.positions.iter().find(|p| sym_eq(&p.symbol));
            // The MOST RECENT order for this symbol, not the first match: the
            // pipeline must describe the order the operator is watching, and a
            // stale earlier order would render a lifecycle that already ended.
            let ord_match = state.orders.iter().rev().find(|o| sym_eq(&o.symbol));

            // STEP 12/13: the pipeline and the failure reason both come from the
            // engine's own record. `history` is empty for an order the backend
            // has not created, so the pipeline stays empty and the screen shows
            // no lifecycle at all rather than a decorative one.
            let pipeline = order_pipeline(
                ord_match,
                !r.signal.is_empty() && r.signal != "—" && r.signal != "--",
                pos_match.is_some() || (!r.position.is_empty() && r.position != "FLAT"),
                r.stop_price.map(|s| s > 0.0).unwrap_or(false),
            );
            let order_reason = match ord_match {
                // A real broker/engine rejection text wins, verbatim.
                Some(o) if !o.reason.trim().is_empty() => o.reason.clone(),
                // Risk refused to let the order exist: say so, with the engine's
                // own limit numbers, instead of leaving ORDER blank.
                _ if !risk_valid && ord_match.is_none() && !capital_valid => {
                    format!(
                        "RISK NOT READY · broker capital unavailable, so no order was created (max risk would be {})",
                        money(state.risk_engine.max_allowed_risk())
                    )
                }
                _ => String::new(),
            };
            let pipe_stage = match pipeline.iter().find(|s| s.current) {
                Some(step) => step.label.to_string(),
                None if pipeline.is_empty() => "NO ORDER".into(),
                None => String::new(),
            };

            // STEP 29: current open risk = live distance to the REAL stop,
            // times the live quantity. Every input must exist; if the backend
            // has no stop for this position the answer is None (renders —),
            // never a number derived from LTP.
            let current_open_risk = match (pos_match, r.stop_price, r.entry_price) {
                (Some(p), Some(stop), Some(entry)) if stop > 0.0 && entry > 0.0 => {
                    let qty = p.quantity.replace(',', "").parse::<f64>().unwrap_or(0.0);
                    if qty > 0.0 {
                        Some(qty * (stop - entry).abs())
                    } else {
                        None
                    }
                }
                _ => None,
            };

            let rps = r
                .risk_per_share
                .or_else(|| match (r.entry_price, r.stop_price) {
                    (Some(ep), Some(sp)) => Some((sp - ep).abs()),
                    _ => None,
                });

            StockDetailView {
                symbol: format!("{} · {}", sym_disp, derive_exchange_label(&r.symbol, state)),
                ltp: r.ltp.map_or("—".into(), |v| format!("{:.2}", v)),
                change: r.change_pct.map_or("—".into(), |v| format!("{:+.2}%", v)),
                change_tone: match r.change_pct {
                    Some(v) if v > 0.0 => 1,
                    Some(v) if v < 0.0 => 3,
                    _ => 0,
                },
                ref_high: r.ref_high.map_or("—".into(), |v| format!("{:.2}", v)),
                ref_low: r.ref_low.map_or("—".into(), |v| format!("{:.2}", v)),
                break_low: r.break_low.map_or("—".into(), |v| format!("{:.2}", v)),
                entry_price: r.entry_price.map_or("—".into(), |v| format!("{:.2}", v)),
                stop_price: r.stop_price.map_or("—".into(), |v| format!("{:.2}", v)),
                risk_share: rps.map_or("—".into(), |v| format!("{:.2}", v)),
                calculated_qty: if capital_valid {
                    r.qty.map_or("—".into(), |v| v.to_string())
                } else {
                    "—".into()
                },
                planned_risk: if capital_valid {
                    r.planned_risk.map_or("—".into(), |v| format!("₹{:.2}", v))
                } else {
                    "—".into()
                },
                risk_util: if capital_valid {
                    r.risk_util.map_or("—".into(), |v| format!("{:.1}%", v))
                } else {
                    "—".into()
                },
                // The three independent facts, each from its own source.
                signal: if r.signal.is_empty() || r.signal == "--" {
                    "NONE".into()
                } else {
                    r.signal.clone()
                },
                order: ord_match
                    .map(|o| {
                        let state = o.status.trim();
                        if state.is_empty() {
                            "NONE".to_string()
                        } else {
                            state.to_string()
                        }
                    })
                    .unwrap_or_else(|| "NONE".into()),
                current_position: if let Some(p) = pos_match {
                    format!("{} {} @ {}", p.side, p.quantity, p.entry)
                } else if !r.position.is_empty() {
                    r.position.clone()
                } else {
                    "FLAT (0 shares)".into()
                },
                avg_price: pos_match
                    .map(|p| p.entry.clone())
                    .unwrap_or_else(|| "—".into()),
                qty: pos_match
                    .map(|p| p.quantity.clone())
                    .unwrap_or_else(|| "0".into()),
                unrealized_pnl: pos_match
                    .map(|p| p.pnl.clone())
                    .unwrap_or_else(|| "₹0.00".into()),
                realized_pnl: "₹0.00".into(),
                recent_orders: if let Some(o) = ord_match {
                    format!(
                        "{} {} {} @ {} ({})",
                        o.side, o.quantity, o.order_type, o.price, o.status
                    )
                } else {
                    "—".into()
                },
                risk_validated: risk_valid,
                risk_banner_text: risk_banner,
                pipeline,
                order_reason,
                current_open_risk,
                pipeline_stage: pipe_stage,
                broker_capital: broker_cap_str,
                effective_capital: eff_cap_str,
                max_allowed_risk: max_risk_str,
                capital_source: capital_source_label,
            }
        }
        None => StockDetailView {
            symbol: "NO STOCK SELECTED".into(),
            ltp: "—".into(),
            change: "—".into(),
            change_tone: 0,
            ref_high: "—".into(),
            ref_low: "—".into(),
            break_low: "—".into(),
            entry_price: "—".into(),
            stop_price: "—".into(),
            risk_share: "—".into(),
            calculated_qty: "—".into(),
            planned_risk: "—".into(),
            risk_util: "—".into(),
            signal: "NONE".into(),
            order: "NONE".into(),
            current_position: "FLAT".into(),
            avg_price: "—".into(),
            qty: "0".into(),
            unrealized_pnl: "₹0.00".into(),
            realized_pnl: "₹0.00".into(),
            recent_orders: "—".into(),
            risk_validated: false,
            risk_banner_text: risk_banner,
            pipeline: Vec::new(),
            order_reason: String::new(),
            current_open_risk: None,
            pipeline_stage: "NO ORDER".into(),
            broker_capital: broker_cap_str,
            effective_capital: eff_cap_str,
            max_allowed_risk: max_risk_str,
            capital_source: capital_source_label,
        },
    };

    // ── FooterView ──
    let clock = if let Some(ref c) = state.test_clock {
        c.clone()
    } else {
        current_ist_clock()
    };
    let snap_time = format_snapshot_time(&state.snapshot_time);

    let footer = FooterView {
        broker: if broker_name.is_empty() || state.broker.status.is_empty() {
            "NOT CONFIGURED".into()
        } else {
            format!("{} ({})", broker_name, state.broker.status)
        },
        websocket: if ws.status.is_empty() {
            "DISCONNECTED".into()
        } else if ws.latency.is_empty() || ws.latency == "—" {
            ws.status.clone()
        } else {
            format!("{} ({})", ws.status, ws.latency)
        },
        market_data: if md.status.is_empty() {
            "NO DATA".into()
        } else if md.freshness.is_empty() || md.freshness == "—" {
            md.status.clone()
        } else {
            format!("{} ({})", md.status, md.freshness)
        },
        strategy: if strategy_label.is_empty()
            || strategy_label == "None Selected"
            || strategy_label == "None"
        {
            "NONE".into()
        } else {
            format!("{} ({})", strategy_label, active_strat.status)
        },
        risk: if risk_label.is_empty() {
            "INERT".into()
        } else {
            risk_label
        },
        reconciliation: if state.reconciliation.status.is_empty() {
            "NOT CONFIGURED".into()
        } else {
            state.reconciliation.status.clone()
        },
        clock,
        snapshot_time: if state.host_mode
            && stale_or_unverified
            && !snap_time.is_empty()
            && snap_time != "NOT AVAILABLE"
        {
            format!("{snap_time} (STALE)")
        } else {
            snap_time
        },
        server_code_status: state.server_code_status.clone(),
    };

    // ── GatewayView ──
    let (gw_status, gw_tone) = match gw_status_upper.as_str() {
        "CONNECTED" if state.snapshot_stale => ("STALE".to_string(), 2),
        "CONNECTED" => ("CONNECTED".to_string(), 1),
        "CONNECTING" | "AUTHENTICATING" | "RECONNECTING" => (
            if gw_status_upper.is_empty() {
                "CONNECTING".to_string()
            } else {
                gw_status_upper.clone()
            },
            2,
        ),
        "STALE" => ("STALE".to_string(), 2),
        "OFFLINE" => ("OFFLINE".to_string(), 3),
        "ERROR" => ("ERROR".to_string(), 3),
        _ => {
            if state.snapshot_stale {
                ("STALE".to_string(), 2)
            } else if state.gateway.connected {
                ("CONNECTED".to_string(), 1)
            } else {
                ("DISCONNECTED".to_string(), 3)
            }
        }
    };
    let gw_rtt = match state.gateway.latency_ms {
        Some(ms) if ms.is_finite() && ms >= 0.0 => format!("{:.0}ms", ms),
        _ => "NOT AVAILABLE".to_string(),
    };
    let gw_heartbeat = if !state.gateway.last_heartbeat.trim().is_empty() {
        state.gateway.last_heartbeat.trim().to_string()
    } else {
        "NOT AVAILABLE".to_string()
    };
    let gw_conn_state = if !state.gateway.last_error.trim().is_empty() {
        state.gateway.last_error.trim().to_string()
    } else if state.snapshot_stale && !state.snapshot_stale_reason.trim().is_empty() {
        format!("STALE — {}", state.snapshot_stale_reason.trim())
    } else if state.snapshot_stale {
        "STALE".to_string()
    } else if state.gateway.connected {
        "CONNECTED".to_string()
    } else if !gw_status_upper.is_empty() {
        gw_status_upper
    } else {
        "DISCONNECTED".to_string()
    };
    let gw_detail = if !state.gateway.url.trim().is_empty() {
        if state.gateway.url.starts_with("wss://") || state.gateway.url.starts_with("ws://") {
            "EC2 WSS".to_string()
        } else {
            state.gateway.url.clone()
        }
    } else if state.gateway.connected {
        "EC2 WSS".to_string()
    } else {
        "LOCAL MODE".to_string()
    };
    let gateway = GatewayView {
        status: gw_status,
        tone: gw_tone,
        conn_state: gw_conn_state,
        rtt: gw_rtt,
        last_heartbeat: gw_heartbeat,
        detail: gw_detail,
    };

    LiveView {
        bar,
        setup,
        market,
        symbols: visible_symbols,
        symbol_filter: state.symbol_filter.clone(),
        gates,
        strategy_rows: {
            let mut sr = strategy_rows(state);
            sr.extend(runtime_rows(state));
            sr
        },
        position_rows: position_rows(state),
        risk_rows: risk_rows(state),
        broker_rows: broker_rows(state),
        recon_rows: recon_rows(state),
        account_rows: account_rows(state),
        has_positions: !positions.is_empty(),
        positions,
        has_orders: !orders.is_empty(),
        orders,
        orders_today_rows,
        orders_attention_rows,
        orders_history_rows,
        has_orders_today,
        has_orders_attention,
        has_orders_history,
        orders_today_count,
        orders_attention_count,
        orders_history_count,
        open_positions_count,
        orders_summary,
        has_fills: !fills.is_empty(),
        fills,
        stats,
        has_events: !events.is_empty(),
        events,
        event_types: event_types.clone(),
        event_type_index: event_types
            .iter()
            .position(|t| *t == state.event_category)
            .map_or(0, |i| i as i32),
        event_filter: state.event_filter.clone(),
        ws,
        md,
        gateway,
        active_strat,
        watchlist: watchlist_views,
        selected_stock,
        eligibility: eligibility_view(state),
        footer,
        filter_chip_selected,
        filter_chip_counts,
        filter_chips,
    }
}

// ── tests ───────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    fn failed_gates() -> Vec<Gate> {
        VENUE_GATES
            .iter()
            .enumerate()
            .map(|(i, name)| Gate {
                name: (*name).to_string(),
                status: if i >= 3 {
                    GateStatus::Ready
                } else {
                    GateStatus::NotReady
                },
                reason: if i >= 3 { "" } else { "not configured" }.to_string(),
            })
            .collect()
    }

    fn all_ready_gates() -> Vec<Gate> {
        VENUE_GATES
            .iter()
            .map(|name| Gate {
                name: (*name).to_string(),
                status: GateStatus::Ready,
                reason: String::new(),
            })
            .collect()
    }

    fn configured(mut st: LiveState) -> LiveState {
        st.strategies = vec!["OBR".into()];
        st.strategy_index = Some(0);
        st.symbols = vec![
            SymbolPick {
                symbol: "RELIANCE".into(),
                checked: true,
                ltp: None,
                change_pct: None,
                in_store: true,
            },
            SymbolPick {
                symbol: "TCS".into(),
                checked: false,
                ltp: None,
                change_pct: None,
                in_store: true,
            },
        ];
        st.timeframes = vec!["1m".into(), "5m".into(), "15m".into()];
        st.timeframe_index = Some(2);
        st.quantity = 10.0;
        st
    }

    #[test]
    fn defaults_are_fail_closed_and_honest() {
        let st = LiveState::default();
        assert_eq!(st.mode, ExecMode::Backtest);
        assert_eq!(st.session, SessionStatus::Stopped);
        assert!(!st.venue_gates_ready());
        assert!(!st.can_start());
        assert!(!st.can_stop());
        let view = project(&st);
        // Never fabricates: no strategy, no data, no numbers.
        assert_eq!(view.bar.broker_label, "NOT CONFIGURED");
        assert_eq!(view.bar.conn_label, "Connection: N/A");
        assert_eq!(view.bar.strategy_label, "—");
        assert_eq!(view.market.state_label, "NO DATA");
        assert!(!view.market.has_data);
        assert!(view
            .stats
            .iter()
            .all(|s| s.value == "N/A" || s.value.contains("N/A")));
        assert!(!view.setup.can_start);
        assert!(view
            .setup
            .blockers
            .contains(&"execution backend not connected".to_string()));
    }

    #[test]
    fn start_blockers_mirror_the_service_validation_order() {
        let st = configured(LiveState::default());
        let blockers = st.start_blockers();
        assert_eq!(
            blockers,
            vec!["execution backend not connected".to_string()]
        );
        let mut no_setup = LiveState::default();
        no_setup.bridge_wired = true;
        assert_eq!(
            no_setup.start_blockers(),
            vec![
                "no strategy selected".to_string(),
                "no symbols selected (pick from Market Watchlist)".to_string(),
                "no timeframe selected".to_string(),
                "quantity must be positive".to_string(),
            ]
        );
    }

    #[test]
    fn error_status_reason_leads_the_banner_over_venue_blockers() {
        let mut st = configured(LiveState::default());
        st.host_mode = true;
        st.bridge_wired = true;
        st.session = SessionStatus::Error;
        st.backend_start_blockers = Some(vec![
            "iso-fake is not authenticated (broker session: UNKNOWN)".to_string(),
        ]);
        st.status_reason =
            "Missing required session candle(s) for NSE:KAYNES: expected 3, recovered 2. Missing stamps: ['2026-12-04 10:15:00']"
                .to_string();

        let view = project(&st);

        // The single-line banner must explain the ERROR, not only the venue.
        assert!(view.setup.blockers[0].contains("Missing required session candle"));
        assert!(view.setup.blockers[0].contains("10:15:00"));
        // The venue blocker is not discarded, only demoted.
        assert!(view
            .setup
            .blockers
            .iter()
            .any(|b| b.contains("not authenticated")));
    }

    #[test]
    fn actions_are_inert_without_the_engine_bridge() {
        // No fake state transitions: START/STOP/ARM/HALT cannot move state.
        let mut st = configured(LiveState::default());
        st.start();
        assert_eq!(st.session, SessionStatus::Stopped);
        assert_eq!(
            st.action_note.as_deref(),
            Some("No execution backend attached.")
        );
    }

    #[test]
    fn start_with_bridge_and_clean_setup_requests_starting() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.gates = all_ready_gates();
        assert!(st.can_start());
        st.start();
        assert_eq!(st.session, SessionStatus::Starting);
        // RUNNING is never reached by UI intent alone — only bridge facts.
        assert_ne!(st.session, SessionStatus::Running);
    }

    #[test]
    fn live_mode_refused_until_every_venue_gate_is_ready() {
        let mut st = configured(LiveState::default());
        st.gates = failed_gates();
        st.set_mode(ExecMode::Live);
        assert_eq!(st.mode, ExecMode::Backtest); // fail-closed, never silent
        assert!(st.action_note.as_deref().unwrap().contains("LIVE refused"));
        st.gates = all_ready_gates();
        st.set_mode(ExecMode::Live);
        assert_eq!(st.mode, ExecMode::Live);
    }

    #[test]
    fn live_start_requires_explicit_consent_and_gates() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.gates = all_ready_gates();
        st.set_mode(ExecMode::Live);
        // Consent is never inferred.
        assert!(st
            .start_blockers()
            .contains(&"live confirmation required (explicit operator consent)".to_string()));
        assert!(!st.can_start());
        st.confirm_live();
        assert!(st.live_confirmed);
        assert!(st.can_start());
        // Leaving LIVE mode clears consent.
        st.set_mode(ExecMode::Backtest);
        assert!(!st.live_confirmed);
    }

    #[test]
    fn mode_change_blocked_while_running() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.session = SessionStatus::Running;
        st.gates = all_ready_gates();
        st.set_mode(ExecMode::Live);
        assert_eq!(st.mode, ExecMode::Backtest);
        assert_eq!(
            st.action_note.as_deref(),
            Some("stop the running session before changing mode")
        );
    }

    #[test]
    fn quantity_rejects_garbage_and_keeps_the_old_value() {
        let mut st = configured(LiveState::default());
        st.set_quantity("25.5");
        assert_eq!(st.quantity, 25.5);
        st.set_quantity("-4");
        assert_eq!(st.quantity, 25.5);
        st.set_quantity("abc");
        assert_eq!(st.quantity, 25.5);
        assert!(st
            .action_note
            .as_deref()
            .unwrap()
            .contains("invalid quantity"));
    }

    #[test]
    fn quantity_rejects_zero_and_reparses_grouped_display() {
        let mut st = configured(LiveState::default());
        st.set_quantity("25.5");
        // Zero is rejected locally: the service raises on it, which used
        // to degrade the whole page into _live_unavailable over a typo.
        st.set_quantity("0");
        assert_eq!(st.quantity, 25.5);
        assert!(st
            .action_note
            .as_deref()
            .unwrap()
            .contains("invalid quantity"));
        // The projection renders grouped thousands ("1,250.00");
        // re-committing the displayed text parses back to the same value.
        st.set_quantity("1,250.00");
        assert_eq!(st.quantity, 1250.0);
    }

    #[test]
    fn multi_position_book_never_prints_flat() {
        let row = |symbol: &str| PositionRow {
            symbol: symbol.into(),
            side: "LONG".into(),
            quantity: "10".into(),
            entry: "100".into(),
            current: "101".into(),
            pnl: "+10".into(),
            status: "OPEN".into(),
            pnl_pct: Some(1.0),
        };
        // The provider sends single-position facts only: with 2+ open
        // positions the card must point at the table, never print FLAT.
        let mut st = LiveState::default();
        st.positions = vec![row("AAA"), row("BBB")];
        st.position_facts = None;
        let view = project(&st);
        assert_eq!(view.position_rows[0].value, "see POSITIONS");
    }

    #[test]
    fn a_blocking_reconciliation_is_always_a_visible_blocker() {
        // The gateway's blocker list can be EMPTY while the venue's own
        // reconciliation blocks live. The screen must not then read
        // "READY TO START": the venue's verdict is the truth.
        let mut st = configured(LiveState::default());
        st.host_mode = true;
        st.bridge_wired = true;
        st.backend_start_blockers = Some(Vec::new());
        st.reconciliation = ReconciliationFacts {
            status: "REQUIRED".into(),
            reason: "reconcile transport error: rate limited by venue (HTTP 429)".into(),
            positions: "0".into(),
            orders: "0".into(),
            last_check: "t".into(),
            mismatches: "0".into(),
            blocks_live: true,
        };

        let blockers = st.start_blockers();
        let line = blockers
            .iter()
            .find(|b| b.contains("reconciliation"))
            .expect("a blocking reconciliation must be a blocker");
        assert!(line.contains("reconcile transport error: rate limited"));
        assert!(!st.can_start(), "a blocked reconciliation must block START");

        let view = project(&st);
        assert!(!view.setup.can_start);
        assert!(
            view.setup
                .blockers
                .iter()
                .any(|b| b.contains("reconciliation blocks live")),
            "the LIVE screen must show the reason, not a bare word"
        );
    }

    #[test]
    fn a_healthy_reconciliation_never_blocks_start() {
        let mut st = configured(LiveState::default());
        st.host_mode = true;
        st.bridge_wired = true;
        st.backend_start_blockers = Some(Vec::new());
        st.reconciliation = ReconciliationFacts {
            status: "SYNCED".into(),
            reason: "SAFE".into(),
            positions: "0".into(),
            orders: "0".into(),
            last_check: "t".into(),
            mismatches: "0".into(),
            blocks_live: false,
        };
        assert!(
            !st.start_blockers()
                .iter()
                .any(|b| b.contains("reconciliation")),
            "a healthy reconciliation must not invent a blocker"
        );
    }

    #[test]
    fn remote_reconciliation_shows_the_venue_reason_and_colours_by_health() {
        // The gateway reports SAFE / SYNCED / REQUIRED, not CLEAN / MISMATCH.
        // A blocking reconciliation must read as blocking, and the venue's
        // own reason must be visible instead of a bare status word.
        let mut st = LiveState::default();
        st.apply_snapshot(
            &serde_json::json!({
                "strategy": {"status": "BLOCKED", "mode": "LIVE", "reason": "reconciliation blocks live"},
                "reconciliation": {
                    "status": "REQUIRED",
                    "detail": "reconcile transport error: rate limited by venue (HTTP 429)",
                    "blocks_live": true
                }
            }),
        );
        let view = project(&st);
        let status = view.recon_rows.iter().find(|r| r.key == "STATUS").unwrap();
        let reason = view.recon_rows.iter().find(|r| r.key == "REASON").unwrap();
        assert_eq!(status.value, "REQUIRED");
        assert_eq!(status.tone, 3, "a blocking reconciliation must alarm");
        assert_eq!(
            reason.value,
            "reconcile transport error: rate limited by venue (HTTP 429)"
        );
        assert_eq!(reason.tone, 3);
        assert_eq!(view.bar.recon_label, "REQUIRED");
        assert_eq!(view.bar.recon_tone, 3);
    }

    #[test]
    fn healthy_remote_reconciliation_is_green_and_never_alarms() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"status": "RUNNING", "mode": "LIVE", "reason": ""},
            "reconciliation": {"status": "SYNCED", "detail": "SAFE", "blocks_live": false}
        }));
        let view = project(&st);
        let status = view.recon_rows.iter().find(|r| r.key == "STATUS").unwrap();
        let reason = view.recon_rows.iter().find(|r| r.key == "REASON").unwrap();
        assert_eq!(status.tone, 1, "a synced reconciliation is healthy");
        assert_eq!(reason.tone, 0, "a healthy state's note must not alarm");
        assert_eq!(view.bar.recon_tone, 1);
    }

    #[test]
    fn clean_reconciliation_does_not_alarm() {
        // A clean book reports mismatches "0" — the GOOD state, not red.
        let mut st = LiveState::default();
        st.reconciliation = ReconciliationFacts {
            status: "CLEAN".into(),
            reason: String::new(),
            positions: "2".into(),
            orders: "3".into(),
            last_check: "t".into(),
            mismatches: "0".into(),
            blocks_live: false,
        };
        let view = project(&st);
        let row = view
            .recon_rows
            .iter()
            .find(|r| r.key == "MISMATCHES")
            .unwrap();
        assert_eq!(row.value, "0");
        assert_eq!(row.tone, 0);
    }

    #[test]
    fn open_orders_uses_the_backend_count_not_the_capped_table() {
        // The orders table is capped at the last 50 rows; the card must
        // show the backend's true open count when the snapshot carries it.
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({"open_orders": 3}));
        let view = project(&st);
        let row = view
            .account_rows
            .iter()
            .find(|r| r.key == "OPEN ORDERS")
            .unwrap();
        assert_eq!(row.value, "3");
        // Without the key the visible table length is the honest fallback.
        let fallback = project(&LiveState::default());
        let row = fallback
            .account_rows
            .iter()
            .find(|r| r.key == "OPEN ORDERS")
            .unwrap();
        assert_eq!(row.value, "0");
    }

    #[test]
    fn symbol_filter_and_toggle_use_real_indices() {
        let mut st = LiveState::default();
        st.strategies = vec!["OBR".into()];
        st.strategy_index = Some(0);
        st.symbols = "AAA,ABA,BB,REL,REL-JR"
            .split(',')
            .map(|s| SymbolPick {
                symbol: s.into(),
                checked: false,
                ltp: None,
                change_pct: None,
                in_store: true,
            })
            .collect();
        st.set_symbol_filter("rel");
        let view = project(&st);
        assert_eq!(view.symbols.len(), 2);
        assert_eq!(view.symbols[0].real_index, 3); // RELIANCE row identity kept
        let mut st2 = st.clone();
        st2.toggle_symbol(3);
        assert_eq!(st2.checked_symbols(), vec!["REL"]);
    }

    #[test]
    fn gate_rows_render_actual_backend_reasons() {
        let mut st = LiveState::default();
        st.gates = failed_gates();
        let view = project(&st);
        let broker = view
            .gates
            .iter()
            .find(|g| g.name == "BROKER_ADAPTER_READY")
            .unwrap();
        assert_eq!(broker.status, "NOT READY");
        assert_eq!(broker.reason, "not configured");
        assert!(!st.venue_gates_ready());
    }

    #[test]
    fn order_pipeline_is_built_from_the_engines_recorded_states() {
        // A resting order: the engine recorded up to ACKNOWLEDGED and no more.
        let working = OrderRow {
            order_id: "c1".into(),
            strategy: "OBR".into(),
            symbol: "KAYNES".into(),
            side: "SELL".into(),
            quantity: "22".into(),
            order_type: "SLM".into(),
            price: "1218.50".into(),
            status: "ACKNOWLEDGED".into(),
            time: "12:14:25".into(),
            broker: "fyers".into(),
            reason: String::new(),
            filled_qty: "0".into(),
            history: vec![
                "CREATED".into(),
                "VALIDATED".into(),
                "SUBMITTED".into(),
                "ACKNOWLEDGED".into(),
            ],
            ..Default::default()
        };
        let steps = order_pipeline(Some(&working), true, false, false);
        let reached: Vec<&str> = steps
            .iter()
            .filter(|s| s.reached)
            .map(|s| s.label)
            .collect();
        assert_eq!(
            reached,
            vec![
                "SIGNAL",
                "RISK VALIDATED",
                "CREATED",
                "SUBMITTED",
                "ACKNOWLEDGED"
            ]
        );
        // The stage is VISIBLE (the operator sees what has not happened yet)
        // but never claimed as done while the order is still working.
        assert!(!steps.iter().any(|s| s.label == "FILLED" && s.reached));
        assert!(!steps
            .iter()
            .any(|s| s.label == "POSITION OPEN" && s.reached));
        // The live step is the last one the engine actually reached.
        assert_eq!(
            steps.iter().find(|s| s.current).map(|s| s.label),
            Some("ACKNOWLEDGED")
        );
    }

    #[test]
    fn a_rejection_shows_the_real_engine_reason_and_no_pipeline_tail() {
        let rejected = OrderRow {
            order_id: "c2".into(),
            strategy: "OBR".into(),
            symbol: "KAYNES".into(),
            side: "SELL".into(),
            quantity: "22".into(),
            order_type: "SLM".into(),
            price: "1218.50".into(),
            status: "REJECTED".into(),
            time: "12:14:26".into(),
            broker: "fyers".into(),
            reason: "insufficient margin".into(),
            filled_qty: "0".into(),
            history: vec![
                "CREATED".into(),
                "VALIDATED".into(),
                "SUBMITTED".into(),
                "REJECTED".into(),
            ],
            ..Default::default()
        };
        let steps = order_pipeline(Some(&rejected), true, false, false);
        // REJECTED is reached and marked failed; FILLED is never invented.
        let rejected_step = steps.iter().find(|s| s.label == "REJECTED").unwrap();
        assert!(rejected_step.reached);
        assert!(rejected_step.failed);
        assert!(!steps.iter().any(|s| s.label == "FILLED"));
        // The reason is the ENGINE's text, passed through untouched.
        assert_eq!(rejected.reason, "insufficient margin");
    }

    #[test]
    fn no_backend_order_means_no_pipeline_at_all() {
        // STEP 12's rule: never paint a lifecycle the backend does not have.
        let steps = order_pipeline(None, false, false, false);
        assert!(steps.iter().all(|s| !s.reached));
        assert!(steps.iter().all(|s| !s.current));
    }

    #[test]
    fn filled_order_reaches_position_and_sl_stages() {
        let filled = OrderRow {
            order_id: "c3".into(),
            strategy: "OBR".into(),
            symbol: "KAYNES".into(),
            side: "SELL".into(),
            quantity: "22".into(),
            order_type: "SLM".into(),
            price: "1218.50".into(),
            status: "FILLED".into(),
            time: "12:15:00".into(),
            broker: "fyers".into(),
            reason: String::new(),
            filled_qty: "22".into(),
            history: vec![
                "CREATED".into(),
                "VALIDATED".into(),
                "SUBMITTED".into(),
                "ACKNOWLEDGED".into(),
                "FILLED".into(),
            ],
            ..Default::default()
        };
        let steps = order_pipeline(Some(&filled), true, true, true);
        let labels: Vec<&str> = steps.iter().map(|s| s.label).collect();
        assert!(labels.contains(&"FILLED"));
        assert!(labels.contains(&"POSITION OPEN"));
        // SL PROTECTED only exists once a position is actually open.
        assert!(steps.iter().any(|s| s.label == "SL PROTECTED" && s.reached));
    }

    #[test]
    fn partial_fill_is_not_reported_as_a_full_fill() {
        let partial = OrderRow {
            order_id: "c4".into(),
            strategy: "OBR".into(),
            symbol: "KAYNES".into(),
            side: "SELL".into(),
            quantity: "22".into(),
            order_type: "SLM".into(),
            price: "1218.50".into(),
            status: "PARTIALLY_FILLED".into(),
            time: "12:14:40".into(),
            broker: "fyers".into(),
            reason: String::new(),
            filled_qty: "9".into(),
            history: vec![
                "CREATED".into(),
                "VALIDATED".into(),
                "SUBMITTED".into(),
                "ACKNOWLEDGED".into(),
                "PARTIALLY_FILLED".into(),
            ],
            ..Default::default()
        };
        // A partial counts as reached-fill, but the position/sl stages must NOT
        // claim the whole size landed while the venue reports 9 of 22.
        let steps = order_pipeline(Some(&partial), true, false, false);
        assert!(steps.iter().any(|s| s.label == "FILLED" && s.reached));
        assert!(!steps
            .iter()
            .any(|s| s.label == "POSITION OPEN" && s.reached));
        assert_eq!(partial.filled_qty, "9");
    }

    #[test]
    fn order_snapshot_ingests_reason_and_history_from_the_backend() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "orders": [{
                "order_id": "c9", "symbol": "NSE:KAYNES", "side": "SELL",
                "quantity": 22, "type": "SLM", "price": 1218.5,
                "status": "REJECTED", "time": "12:14:26", "broker": "fyers",
                "reason": "insufficient margin",
                "filled_qty": 0,
                "history": ["CREATED", "VALIDATED", "SUBMITTED", "REJECTED"],
            }],
        }));
        let order = &st.orders[0];
        assert_eq!(order.reason, "insufficient margin");
        assert_eq!(order.history.len(), 4);
        assert_eq!(order.history[3], "REJECTED");
        assert_eq!(order.filled_qty, "0.00");
    }

    #[test]
    fn order_rows_without_the_new_keys_degrade_to_honest_absence() {
        // An older backend snapshot must still ingest; the new facts are simply
        // absent (no invented reason, no invented lifecycle).
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "orders": [{
                "order_id": "c1", "symbol": "NSE:KAYNES", "side": "BUY",
                "quantity": 10, "type": "LIMIT", "price": 100.0,
                "status": "WORKING", "time": "12:00:00", "broker": "paper",
            }],
        }));
        assert_eq!(st.orders[0].reason, "");
        assert!(st.orders[0].history.is_empty());
        assert_eq!(st.orders[0].filled_qty, "—");
    }

    fn eligibility_snapshot_fixture() -> serde_json::Value {
        serde_json::json!({
            "eligibility": {
                "system": {
                    "final": "TRADING_BLOCKED",
                    "reason": "RISK_NOT_READY",
                    "market_data": "READY",
                    "execution": "DEGRADED",
                    "risk": "NOT READY",
                },
                "strategy": {"TOTAL": 3, "READY": 1, "BLOCKED": 1, "RISK_BLOCKED": 1},
                "instruments": {
                    "NSE:RELIANCE": {"level": "READY", "allowed": true, "blocking_reasons": []},
                    "NSE:TCS": {"level": "STALE", "allowed": false, "blocking_reasons": ["MARKET_DATA_STALE"]},
                },
                "enforcement": true,
            },
        })
    }

    #[test]
    fn eligibility_snapshot_ingests_backend_verdict_verbatim() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&eligibility_snapshot_fixture());
        let facts = &st.eligibility;
        assert!(facts.reported);
        assert_eq!(facts.final_label, "TRADING_BLOCKED");
        assert_eq!(facts.final_tone, 3);
        assert_eq!(facts.reason, "RISK_NOT_READY");
        assert_eq!(facts.market, "READY");
        assert_eq!(facts.execution, "DEGRADED");
        assert_eq!(facts.risk, "NOT READY");
        assert_eq!(facts.strategy_line, "1 ready · 2 blocked · 3 total");
        assert!(facts.enforcement);
        assert_eq!(facts.rows.len(), 2);
        // Rows sort by symbol for a stable panel order.
        assert_eq!(facts.rows[0].symbol, "NSE:RELIANCE");
        assert_eq!(facts.rows[0].level, "READY");
        assert!(facts.rows[0].allowed);
        assert_eq!(facts.rows[1].symbol, "NSE:TCS");
        assert!(!facts.rows[1].allowed);
        assert_eq!(facts.rows[1].reasons, "MARKET_DATA_STALE");
    }

    #[test]
    fn eligibility_missing_section_never_fakes_ready() {
        // No section at all: unreported, neutral tone, dash fallbacks.
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({"mode": "PAPER"}));
        assert!(!st.eligibility.reported);
        let view = project(&st);
        assert!(!view.eligibility.reported);
        assert_eq!(view.eligibility.final_label, "NOT REPORTED");
        assert_eq!(view.eligibility.final_tone, 0);
        // A section without the system block still reports (partial truth),
        // with missing fields as dashes — never invented verdicts.
        st.apply_snapshot(&serde_json::json!({"eligibility": {"enforcement": false}}));
        assert!(st.eligibility.reported);
        assert_eq!(st.eligibility.final_label, "NOT REPORTED");
        assert_eq!(st.eligibility.market, "—");
        assert_eq!(st.eligibility.rows.len(), 0);
    }

    #[test]
    fn eligibility_unknown_levels_stay_neutral() {
        assert_eq!(eligibility_tone("READY"), 1);
        assert_eq!(eligibility_tone("WAITING"), 2);
        assert_eq!(eligibility_tone("STALE"), 2);
        assert_eq!(eligibility_tone("BLOCKED"), 3);
        assert_eq!(eligibility_tone("UNAVAILABLE"), 3);
        assert_eq!(eligibility_tone("RISK_BLOCKED"), 3);
        assert_eq!(eligibility_tone("EXECUTION_BLOCKED"), 3);
        assert_eq!(eligibility_tone("SOMETHING_NEW"), 0);
        assert_eq!(eligibility_tone(""), 0);
    }

    #[test]
    fn eligibility_allowed_verdict_projects_trading_allowed() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "eligibility": {
                "system": {"final": "TRADING_ALLOWED", "reason": "all subsystems ready",
                           "market_data": "READY", "execution": "READY", "risk": "READY"},
                "strategy": {"TOTAL": 1, "READY": 1},
                "instruments": {
                    "NSE:RELIANCE": {"level": "READY", "allowed": true, "blocking_reasons": []},
                },
                "enforcement": false,
            },
        }));
        let view = project(&st);
        assert_eq!(view.eligibility.final_label, "TRADING_ALLOWED");
        assert_eq!(view.eligibility.final_tone, 1);
        assert_eq!(view.eligibility.rows.len(), 1);
        assert_eq!(view.eligibility.rows[0].level_tone, 1);
        assert!(view.eligibility.rows[0].allowed);
        assert_eq!(view.eligibility.rows[0].reasons, "—");
    }

    fn watchlist_row_fixture(symbol: &str) -> WatchlistStockRow {
        WatchlistStockRow {
            symbol: symbol.into(),
            clean_symbol: symbol.replace("NSE:", ""),
            ltp: Some(2500.0),
            change_pct: Some(1.0),
            ref_high: None,
            ref_low: None,
            break_low: None,
            entry_price: None,
            stop_price: None,
            risk_per_share: None,
            qty: None,
            planned_risk: None,
            risk_util: None,
            position: String::new(),
            status: "AVAILABLE".into(),
            signal: String::new(),
            order: None,
            pnl: None,
            last_update: String::new(),
            tick_trigger: 0,
        }
    }

    #[test]
    fn eligibility_joins_watchlist_rows_by_symbol() {
        let mut st = configured(LiveState::default());
        st.watchlist_rows = vec![
            watchlist_row_fixture("NSE:RELIANCE"),
            watchlist_row_fixture("NSE:INFY"),
        ];
        st.apply_snapshot(&eligibility_snapshot_fixture());
        let view = project(&st);
        let reliance = view
            .watchlist
            .iter()
            .find(|r| r.symbol == "RELIANCE")
            .unwrap();
        assert_eq!(reliance.eligibility, "READY");
        assert_eq!(reliance.eligibility_tone, 1);
        let tcs = view.watchlist.iter().find(|r| r.symbol == "TCS");
        // TCS has a verdict but no quote row; INFY has a quote row but no
        // verdict — the join covers exactly what the backend reported.
        assert!(tcs.is_none());
        let infy = view.watchlist.iter().find(|r| r.symbol == "INFY").unwrap();
        assert_eq!(infy.eligibility, "—");
        assert_eq!(infy.eligibility_tone, 0);
    }

    #[test]
    fn eligibility_scales_past_fifty_instruments() {
        let mut instruments = serde_json::Map::new();
        for i in 0..60 {
            instruments.insert(
                format!("NSE:SYM{i:03}"),
                serde_json::json!({
                    "level": if i % 2 == 0 { "READY" } else { "BLOCKED" },
                    "allowed": i % 2 == 0,
                    "blocking_reasons": if i % 2 == 0 {
                        Vec::<&str>::new()
                    } else {
                        vec!["BROKER_NOT_READY"]
                    },
                }),
            );
        }
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "eligibility": {
                "system": {"final": "TRADING_BLOCKED", "reason": "BROKER_NOT_READY",
                           "market_data": "READY", "execution": "DEGRADED", "risk": "READY"},
                "strategy": {"TOTAL": 60, "READY": 30, "BLOCKED": 30},
                "instruments": instruments,
                "enforcement": true,
            },
        }));
        assert_eq!(st.eligibility.rows.len(), 60);
        let view = project(&st);
        assert_eq!(view.eligibility.rows.len(), 60);
        assert_eq!(view.eligibility.rows[0].symbol, "NSE:SYM000");
        assert_eq!(
            view.eligibility.strategy_counts,
            "30 ready · 30 blocked · 60 total"
        );
    }

    #[test]
    fn money_and_text_renderings_match_the_terminal_conventions() {
        assert_eq!(money(123.456), "+123.46");
        assert_eq!(money(-7.5), "-7.50");
        assert_eq!(grouped(1234567.5), "1,234,567.50");
        assert_eq!(grouped(-99.0), "-99.00");
        assert_eq!(text_or_na(""), "N/A");
        assert_eq!(text_or_na("  "), "N/A");
        assert_eq!(text_or_na("RELIANCE"), "RELIANCE");
    }

    #[test]
    fn blotter_projections_are_empty_state_honest() {
        let view = project(&LiveState::default());
        assert!(!view.has_orders);
        assert!(!view.has_fills);
        assert!(!view.has_positions);
        assert!(!view.has_events);
    }

    #[test]
    fn running_facts_project_with_semantic_tones() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.session = SessionStatus::Running;
        st.positions = vec![PositionRow {
            symbol: "RELIANCE".into(),
            side: "LONG".into(),
            quantity: "10".into(),
            entry: "2801.10".into(),
            current: "2812.40".into(),
            pnl: "+113.00".into(),
            status: "OPEN".into(),
            pnl_pct: None,
        }];
        st.orders = vec![OrderRow {
            order_id: "cid-1".into(),
            strategy: "OBR".into(),
            symbol: "RELIANCE".into(),
            side: "BUY".into(),
            quantity: "10".into(),
            order_type: "LIMIT".into(),
            price: "2801.10".into(),
            status: "FILLED".into(),
            time: "13:00:02".into(),
            broker: "paper".into(),
            reason: String::new(),
            filled_qty: "10".into(),
            // The engine's own recorded transitions: this is what the pipeline
            // renders, so the test pins real lifecycle data, not a guess.
            history: vec![
                "CREATED".into(),
                "VALIDATED".into(),
                "SUBMITTED".into(),
                "ACKNOWLEDGED".into(),
                "FILLED".into(),
            ],
            ..Default::default()
        }];
        st.pnl = Pnl {
            realized: Some(50.0),
            unrealized: Some(63.0),
            exposure: Some(28124.0),
            orders: Some(1),
            fills: Some(1),
            wins: Some(1),
            losses: Some(0),
        };
        let view = project(&st);
        assert!(view.has_positions);
        assert_eq!(view.positions[0].pnl_tone, 1);
        assert_eq!(view.orders[0].status_tone, 1);
        let total = view.stats.iter().find(|s| s.label == "TOTAL").unwrap();
        assert_eq!(total.value, "+113.00");
        assert_eq!(view.bar.exec_label, "● ENABLED");
        assert_eq!(view.setup.session_label, "● RUNNING");
        assert!(view.setup.can_stop);
        assert!(!view.setup.can_start);
    }

    #[test]
    fn host_mode_forwards_runtime_actions_without_faking_state() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "mode": "PAPER",
            "session_status": "STOPPED",
            "start_blockers": [],
        }));
        assert!(st.host_mode && st.bridge_wired);
        assert!(st.can_start());
        st.start();
        assert_eq!(st.session, SessionStatus::Starting); // never optimistically Running before backend confirmation
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "start");
        assert_eq!(action["confirmed"], true);
        assert!(st.take_action().is_none());
        // Stop the session so setup and mode edits are permitted
        st.stop();
        assert_eq!(st.session, SessionStatus::Stopping);
        st.apply_snapshot(&serde_json::json!({"session_status": "STOPPED"}));
        assert_eq!(st.session, SessionStatus::Stopped);
        let _ = st.take_action();
        // Setup edits forward the full legacy-shaped setup payload.
        st.toggle_symbol(1);
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "setup");
        assert_eq!(action["strategy_name"], "OBR");
        assert_eq!(action["timeframe"], "15m");
        assert_eq!(action["symbols"], serde_json::json!(["RELIANCE", "TCS"]));
        // Mode changes are requests; the backend snapshot decides.
        st.set_mode(ExecMode::Live);
        assert_eq!(st.mode, ExecMode::Backtest); // not applied locally
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["mode"], "LIVE");
        assert_eq!(action["action"], "mode");
    }

    #[test]
    fn host_setup_never_submits_an_unsupported_timeframe() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "mode": "LIVE",
            "session_status": "STOPPED",
            "selected_timeframe": "3m",
            "available_timeframes": ["30m", "1h"],
        }));
        assert!(st.host_mode);
        assert_eq!(st.selected_timeframe(), None);
        st.toggle_symbol(1);
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "setup");
        assert_ne!(
            action["timeframe"], "3m",
            "the drift value must never be submitted"
        );
        assert_eq!(
            action["timeframe"], "",
            "no selection submits the no-op marker"
        );
    }

    #[test]
    fn host_mode_live_start_self_arms_and_dispatches() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "mode": "LIVE",
            "session_status": "STOPPED",
            "start_blockers": ["live confirmation required (explicit operator consent)"],
        }));
        assert!(st.host_mode && st.bridge_wired);
        assert_eq!(st.mode, ExecMode::Live);
        assert!(st.venue_gates_ready());
        assert!(!st.live_confirmed);

        let view = project(&st);
        assert!(view.setup.needs_live_confirm);
        assert!(!view.setup.confirmed_live);

        // Unarmed START opens the confirmation modal requiring operator consent.
        st.start();
        assert!(st.confirm_dialog_open);
        assert!(!st.live_confirmed);
        st.confirm_live();
        assert!(st.live_confirmed);
        assert!(!st.confirm_dialog_open);
        assert_eq!(st.session, SessionStatus::Starting);
        let arm: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(arm["action"], "confirm_live");
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "start");
        assert_eq!(action["confirmed"], true);
        let armed_view = project(&st);
        assert!(!armed_view.setup.needs_live_confirm);
        assert!(armed_view.setup.confirmed_live);
    }

    // ── START control: the button must be usable, must reach the backend, and
    // ── must never strand the operator in a pending state.

    /// A configured, host-mode, bridge-wired state whose backend reports no
    /// blockers — the exact situation the operator described (STOPPED + ready).
    fn start_ready_state() -> LiveState {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "mode": "PAPER",
            "session_status": "STOPPED",
            "start_blockers": [],
        }));
        st
    }

    #[test]
    fn stopped_session_start_is_clickable() {
        let st = start_ready_state();
        assert_eq!(st.session, SessionStatus::Stopped);
        assert!(
            st.start_clickable(),
            "STOPPED + wired must accept the click"
        );
        assert!(
            st.can_start(),
            "no blockers reported, so readiness is true too"
        );
    }

    #[test]
    fn start_clickable_while_blocked_so_the_reason_can_be_asked_for() {
        let mut st = start_ready_state();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "start_blockers": ["live confirmation required (explicit operator consent)"],
        }));
        // Readiness stays fail-closed...
        assert!(!st.can_start());
        assert_eq!(st.start_blockers().len(), 1);
        // ...but the operator can still press, and the press explains itself.
        assert!(
            st.start_clickable(),
            "a blocked-but-askable START is the whole point: no silent dead button"
        );
    }

    #[test]
    fn blockers_line_joins_every_active_blocker() {
        let mut st = start_ready_state();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "start_blockers": ["first blocker", "second blocker"],
        }));
        let view = project(&st);
        assert_eq!(view.setup.blockers_line, "first blocker • second blocker");
    }

    #[test]
    fn start_click_forwards_exactly_one_request_and_duplicates_are_ignored() {
        let mut st = start_ready_state();
        st.start();
        assert_eq!(st.pending_action.as_deref(), Some("start"));
        let first: serde_json::Value = serde_json::from_str(&st.drain_actions().remove(0)).unwrap();
        assert_eq!(first["action"], "start");
        // A second click while pending must not reach the backend: two starts
        // would race the service.
        st.start();
        assert!(
            st.drain_actions().is_empty(),
            "duplicate click must not emit a second request"
        );
    }

    #[test]
    fn pending_start_blocks_the_button_until_the_backend_answers() {
        let mut st = start_ready_state();
        st.start();
        assert!(
            !st.start_clickable(),
            "pending action must not allow another press"
        );
        assert!(!st.can_start());
        // Backend confirms RUNNING: the pending state clears and STOP becomes live.
        st.apply_snapshot(&serde_json::json!({"session_status": "RUNNING"}));
        assert_eq!(st.session, SessionStatus::Running);
        assert!(st.pending_action.is_none());
        assert!(!st.start_clickable(), "running means START is not offered");
        assert!(st.can_stop(), "a running session must offer STOP");
    }

    #[test]
    fn daily_auto_status_maps_backend_snapshot_states() {
        let mut st = LiveState::default();
        assert_eq!(st.daily_auto_status, 0, "unreported stays disabled");
        for (word, enabled, want) in [
            ("disabled", false, 0),
            ("enabled", true, 1),
            ("started", true, 2),
            ("blocked", true, 3),
            ("", true, 1),
            ("", false, 0),
            ("unknown-word", false, 0),
        ] {
            st.apply_snapshot(&serde_json::json!({
                "daily_auto_start": {"state": word, "preference_enabled": enabled},
            }));
            assert_eq!(st.daily_auto_status, want, "state={word} enabled={enabled}");
            let view = project(&st);
            assert_eq!(view.setup.daily_auto_status, want);
            assert_eq!(view.setup.daily_auto_enabled, want != 0);
        }
    }

    #[test]
    fn daily_auto_toggle_queues_set_daily_auto_start_action() {
        let mut st = start_ready_state();
        assert_eq!(st.daily_auto_status, 0);
        st.toggle_daily_auto_start();
        let first: serde_json::Value = serde_json::from_str(&st.drain_actions().remove(0)).unwrap();
        assert_eq!(first["action"], "set_daily_auto_start");
        assert_eq!(first["enabled"], serde_json::Value::Bool(true));
        // Backend confirms enabled; the next tap disables (explicit revoke).
        st.apply_snapshot(&serde_json::json!({
            "daily_auto_start": {"state": "enabled", "preference_enabled": true},
        }));
        st.toggle_daily_auto_start();
        let second: serde_json::Value =
            serde_json::from_str(&st.drain_actions().remove(0)).unwrap();
        assert_eq!(second["action"], "set_daily_auto_start");
        assert_eq!(second["enabled"], serde_json::Value::Bool(false));
    }

    #[test]
    fn rejected_start_clears_pending_and_shows_the_backend_reason() {
        let mut st = start_ready_state();
        st.start();
        assert_eq!(st.pending_action.as_deref(), Some("start"));
        // The backend refuses: session stays STOPPED and carries the reason.
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "status_reason": "START blocked: broker not connected",
            "start_blockers": ["broker not connected"],
        }));
        assert_eq!(st.session, SessionStatus::Stopped);
        assert!(
            st.pending_action.is_none(),
            "a refusal must not leave the button stuck on STARTING…"
        );
        assert!(
            st.start_clickable(),
            "the operator may retry after fixing it"
        );
        let view = project(&st);
        assert_eq!(view.setup.blockers[0], "broker not connected");
        assert!(!view.setup.can_start, "readiness is still honestly false");
    }

    #[test]
    fn unanswered_pending_action_expires_instead_of_stranding_the_button() {
        let mut st = start_ready_state();
        st.start();
        assert_eq!(st.pending_action.as_deref(), Some("start"));
        // Nothing has answered yet, so the timeout has not elapsed.
        assert!(!st.expire_pending_action());
        assert_eq!(st.pending_action.as_deref(), Some("start"));
        // Simulate the elapsed window directly (no sleeping in tests).
        st.pending_since = Some(std::time::Instant::now() - PENDING_ACTION_TIMEOUT);
        assert!(st.expire_pending_action());
        assert!(
            st.pending_action.is_none(),
            "an unanswered request must not pin STARTING… forever"
        );
        assert!(st.start_clickable());
        assert!(
            st.action_note.is_some(),
            "the cleared request must say what happened"
        );
    }

    #[test]
    fn progress_frames_reset_the_pending_timeout() {
        let mut st = start_ready_state();
        st.start();
        assert_eq!(st.pending_action.as_deref(), Some("start"));
        // Simulate a START that is slow (broker auth + socket setup): the
        // window elapses once, but a progress frame keeps it alive.
        st.pending_since = Some(std::time::Instant::now() - PENDING_ACTION_TIMEOUT);
        st.touch_pending(); // a command_progress frame arrives
        assert!(
            !st.expire_pending_action(),
            "a progress frame must reset the window"
        );
        assert_eq!(st.pending_action.as_deref(), Some("start"));
        assert_eq!(st.session, SessionStatus::Starting);
        // Once the gateway goes genuinely silent, the timeout still fires.
        st.pending_since = Some(std::time::Instant::now() - PENDING_ACTION_TIMEOUT);
        assert!(st.expire_pending_action());
    }

    #[test]
    fn stop_forwards_while_running_and_reports_the_confirmed_result() {
        let mut st = start_ready_state();
        st.start();
        st.apply_snapshot(&serde_json::json!({"session_status": "RUNNING"}));
        st.drain_actions(); // consume the start request; STOP is what we assert
        st.stop();
        let action: serde_json::Value =
            serde_json::from_str(&st.drain_actions().remove(0)).unwrap();
        assert_eq!(action["action"], "stop");
        assert_eq!(st.pending_action.as_deref(), Some("stop"));
        // Backend confirms the shutdown; the model never assumed it.
        st.apply_snapshot(&serde_json::json!({"session_status": "STOPPED"}));
        assert_eq!(st.session, SessionStatus::Stopped);
        assert!(st.pending_action.is_none());
        assert!(st.start_clickable(), "STOPPED after a stop may start again");
    }

    #[test]
    fn start_without_a_backend_stays_inert_and_says_so() {
        let mut st = LiveState::default();
        st.host_mode = true;
        st.bridge_wired = false;
        st.start();
        assert!(st.drain_actions().is_empty(), "nothing may be forwarded");
        assert_eq!(st.action_note.as_deref(), Some(NO_BACKEND_NOTE));
        assert!(!st.start_clickable());
    }

    #[test]
    fn toggle_without_strategy_is_disabled() {
        // Phase 1: no selection means no universe configuration — the
        // toggle is refused locally (no flipped check, no host action) and
        // the explicit save is a matching no-op.
        let mut st = LiveState::default();
        st.host_mode = true;
        st.symbols = vec![SymbolPick {
            symbol: "NSE:RELIANCE".into(),
            checked: false,
            ltp: None,
            change_pct: None,
            in_store: true,
        }];
        st.toggle_symbol(0);
        assert!(!st.symbols[0].checked);
        assert!(st.take_action().is_none());
        st.save_universe();
        assert!(st.take_action().is_none());
    }

    #[test]
    fn select_strategy_clears_stale_checks_and_forwards() {
        // Switching strategies must never display — or forward — the
        // previous strategy's checks as the new strategy's universe.
        let mut st = LiveState::default();
        st.host_mode = true;
        st.strategies = vec!["Strategy A".into(), "Strategy B".into()];
        st.strategy_index = Some(0);
        st.symbols = vec![
            SymbolPick {
                symbol: "NSE:RELIANCE".into(),
                checked: true,
                ltp: None,
                change_pct: None,
                in_store: true,
            },
            SymbolPick {
                symbol: "NSE:TCS".into(),
                checked: false,
                ltp: None,
                change_pct: None,
                in_store: true,
            },
        ];
        st.select_strategy(1);
        assert_eq!(st.selected_strategy(), Some("Strategy B"));
        assert!(st.symbols.iter().all(|s| !s.checked));
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "setup");
        assert_eq!(action["strategy_name"], "Strategy B");
        assert_eq!(action["symbols"], serde_json::json!([]));
        assert!(st.watchlist_rows.is_empty());
        assert!(st.selected_symbol.is_empty());
    }

    #[test]
    fn stock_strip_projects_saved_universe_symbols() {
        // The LIVE stock strip is a read-only projection of the snapshot's
        // saved universe (available_symbols for the active strategy) — the
        // same source the symbol checklist uses, never a second copy.
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "OBR"},
            "available_strategies": ["OBR"],
            "available_symbols": ["NSE:INFY", "NSE:TCS"],
            "selected_symbols": ["NSE:INFY"],
        }));
        let view = project(&st);
        assert_eq!(view.setup.stock_universe, vec!["NSE:INFY", "NSE:TCS"]);
        assert_eq!(view.setup.universe_exchange, "NSE");
        // A strategy switch clears the strip until the next snapshot
        // delivers the new strategy's universe (never the old symbols).
        st.select_strategy(0);
        assert!(project(&st).setup.stock_universe.is_empty());
    }

    #[test]
    fn live_strategy_switch_isolates_universes_and_refresh_action_queues() {
        let mut st = LiveState::default();
        st.host_mode = true;
        // 1. Initial snapshot with Strategy A (2 stocks)
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "Alpha"},
            "available_strategies": ["Alpha", "Beta", "Gamma"],
            "available_symbols": ["NSE:RELIANCE", "NSE:TCS"],
            "selected_symbols": ["NSE:RELIANCE", "NSE:TCS"],
        }));
        let view_a = project(&st);
        assert_eq!(view_a.setup.stock_universe, vec!["NSE:RELIANCE", "NSE:TCS"]);
        assert_eq!(view_a.setup.universe_exchange, "NSE");
        assert_eq!(view_a.setup.strategy_selected, 0);

        // 2. Switch to Strategy B (index 1)
        st.select_strategy(1);
        assert_eq!(st.selected_strategy(), Some("Beta"));
        assert!(project(&st).setup.stock_universe.is_empty());
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "setup");
        assert_eq!(action["strategy_name"], "Beta");

        // Strategy B snapshot arrives with 1 stock
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "Beta"},
            "available_strategies": ["Alpha", "Beta", "Gamma"],
            "available_symbols": ["NSE:INFY"],
            "selected_symbols": ["NSE:INFY"],
        }));
        let view_b = project(&st);
        assert_eq!(view_b.setup.stock_universe, vec!["NSE:INFY"]);
        assert_eq!(view_b.setup.universe_exchange, "NSE");
        assert_eq!(view_b.setup.strategy_selected, 1);

        // 3. Switch to Strategy C (index 2, empty universe)
        st.select_strategy(2);
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "Gamma"},
            "available_strategies": ["Alpha", "Beta", "Gamma"],
            "available_symbols": [],
            "selected_symbols": [],
        }));
        let view_c = project(&st);
        assert!(view_c.setup.stock_universe.is_empty());
        assert_eq!(view_c.setup.universe_exchange, "NSE");
        assert_eq!(view_c.setup.strategy_selected, 2);

        // 4. Switch back to Strategy A
        st.select_strategy(0);
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "Alpha"},
            "available_strategies": ["Alpha", "Beta", "Gamma"],
            "available_symbols": ["NSE:RELIANCE", "NSE:TCS"],
            "selected_symbols": ["NSE:RELIANCE", "NSE:TCS"],
        }));
        let view_a_restored = project(&st);
        assert_eq!(
            view_a_restored.setup.stock_universe,
            vec!["NSE:RELIANCE", "NSE:TCS"]
        );

        // 5. Calling refresh_universe queues "refresh" host action
        while st.take_action().is_some() {}
        st.refresh_universe();
        let ref_action: serde_json::Value =
            serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(ref_action["action"], "refresh");
    }

    #[test]
    fn empty_quotes_in_snapshot_clears_watchlist_rows() {
        let mut st = configured(LiveState::default());
        st.watchlist_rows = vec![watchlist_row_fixture("NSE:RELIANCE")];
        assert!(!st.watchlist_rows.is_empty());
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "EmptyStrat"},
            "available_strategies": ["OBR", "EmptyStrat"],
            "available_symbols": [],
            "selected_symbols": [],
            "quotes": [],
        }));
        assert!(st.watchlist_rows.is_empty());
    }

    #[test]
    fn save_universe_reconfirms_current_selection() {
        let mut st = configured(LiveState::default());
        st.host_mode = true;
        st.save_universe();
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "setup");
        assert_eq!(action["strategy_name"], "OBR");
        assert_eq!(action["symbols"], serde_json::json!(["RELIANCE"]));
    }

    #[test]
    fn empty_strategy_id_clears_stale_selection() {
        // The backend's "" is an explicit "none selected": a stale local
        // selection is cleared and the status names the required next step.
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": ""},
            "available_strategies": ["OBR"],
            "available_symbols": [],
            "selected_symbols": [],
        }));
        assert!(st.selected_strategy().is_none());
        let view = project(&st);
        assert_eq!(
            view.setup.symbol_total,
            "Select a strategy to configure symbols."
        );
    }

    #[test]
    fn host_backend_verdicts_are_authoritative() {
        let mut st = configured(LiveState::default());
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "start_blockers": ["session already running"],
            "status_reason": "tick failed: venue timeout",
            "kill": {"halted": false},
        }));
        assert!(!st.can_start());
        let view = project(&st);
        assert_eq!(view.bar.exec_label, "● ENABLED");
        // status_reason surfaces as its own visible line (legacy parity).
        assert!(view
            .setup
            .blockers
            .iter()
            .any(|b| b.contains("venue timeout")));
    }

    #[test]
    fn apply_snapshot_maps_the_provider_schema_honestly() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "mode": "PAPER",
            "session_status": "RUNNING",
            "broker": {"name": "paper", "environment": "paper", "connected": true,
                       "reason": "selected: user", "capabilities": ["orders.market"],
                       "latency_ms": 12.5, "last_heartbeat": "13:00:02"},
            "gates": [{"name": "ACCOUNT", "status": "READY", "reason": ""},
                      {"name": "ARMING", "status": "NOT READY", "reason": "DISARMED"}],
            "positions": [{"symbol": "RELIANCE", "side": "LONG", "quantity": 10,
                           "entry_price": 2801.1, "current_price": 2812.4,
                           "pnl": 113.0, "status": "OPEN"}],
            "position": {"symbol": "RELIANCE", "side": "LONG", "quantity": 10,
                         "avg_price": 2801.1, "current_price": 2812.4,
                         "unrealized": 113.0, "realized": 0.0,
                         "exposure": 28124.0, "risk_utilization": null},
            "pnl": {"realized": 0.0, "unrealized": 113.0, "exposure": 28124.0,
                    "orders": 1, "fills": 1, "wins": 1, "losses": 0},
            "risk": {"status": "READY", "limits": [["max_order_qty", 10.0, "ok"]],
                     "decisions": []},
            "reconciliation": {"status": "CLEAN", "positions": 1, "orders": 0,
                               "last_check": "13:00:05", "mismatches": [],
                               "blocks_live": false},
            "kill": {"halted": false},
            "events": [{"timestamp": "13:00:02", "strategy": "OBR",
                        "symbol": "RELIANCE", "event": "ORDER_FILL", "status": "ok"}],
            "available_strategies": ["OBR"],
            "available_symbols": ["RELIANCE", "TCS"],
            "selected_symbols": ["RELIANCE"],
            "available_timeframes": ["5m", "15m"],
            "selected_timeframe": "15m",
            "quantity": 10.0,
            "market_symbol": "RELIANCE",
            "market_timeframe": "15m",
            "market_bars": [{"o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5},
                            {"open": 1.5, "high": 2.5, "low": 1.2, "close": 2.2}],
            "quotes": [{"symbol": "RELIANCE", "ltp": 2812.4, "change_pct": 1.12,
                        "status": "AVAILABLE"},
                       {"symbol": "TCS", "ltp": null, "change_pct": null,
                        "status": "NO MARKET DATA"}],
            "capital": {"source": "broker", "broker_capital": 500000.0,
                        "available_margin": 482350.0, "used_margin": 17650.0,
                        "configured_capital": 1000000.0},
            "feed": "local",
        }));
        let view = project(&st);
        assert_eq!(view.bar.broker_label, "paper");
        assert_eq!(view.bar.conn_label, "● Connected");
        assert_eq!(view.setup.session_label, "● RUNNING");
        assert_eq!(view.positions[0].pnl, "+113.00");
        assert_eq!(view.positions[0].qty, "10.00");
        assert_eq!(view.positions[0].entry, "2,801.10");
        assert_eq!(view.stats[0].value, "+0.00");
        // The panel rows are looked up BY KEY: adding a row (e.g. the
        // reconciliation REASON) must not silently move another row's index.
        let blocks = view
            .recon_rows
            .iter()
            .find(|r| r.key == "BLOCKS LIVE")
            .expect("BLOCKS LIVE row");
        assert_eq!(blocks.value, "NO"); // blocks_live false
        assert_eq!(view.market.state_label, "READY");
        assert!(view.market.has_data);
        assert_eq!(view.market.feed_label, "FEED: LOCAL TAIL");
        assert_eq!(view.gates.len(), 2);
        assert_eq!(view.gates[1].status, "NOT READY");
        assert_eq!(view.symbols.len(), 2);
        assert!(view.symbols[0].checked);
        assert!(!view.symbols[1].checked);
        // Quote facts project honestly: LTP + signed change + backend status.
        assert_eq!(view.symbols[0].ltp, "2,812.40");
        assert_eq!(view.symbols[0].change, "+1.12%");
        assert_eq!(view.symbols[0].status, "AVAILABLE");
        assert_eq!(view.symbols[0].status_tone, 1);
        assert_eq!(view.symbols[1].ltp, "—");
        assert_eq!(view.symbols[1].status, "NO MARKET DATA");
        assert_eq!(view.symbols[1].status_tone, 2);
        // Venue capital reaches the Account & Risk rows verbatim.
        let capital = view
            .account_rows
            .iter()
            .find(|r| r.key == "BROKER CAPITAL")
            .unwrap();
        assert_eq!(capital.value, "₹500,000.00");
        let source = view
            .account_rows
            .iter()
            .find(|r| r.key == "CAPITAL SOURCE")
            .unwrap();
        assert_eq!(source.value, "BROKER (VENUE)");
        assert_eq!(
            view.setup.symbol_total,
            "Select a strategy to configure symbols."
        );
        assert_eq!(view.events.len(), 1);
    }

    #[test]
    fn snapshot_ladder_is_server_authoritative_and_never_synthesized() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "selected_timeframe": "30m",
            "available_timeframes": [],
        }));
        assert!(
            st.timeframes.is_empty(),
            "an explicit empty ladder is honored"
        );
        assert_eq!(
            st.selected_timeframe(),
            None,
            "no ladder value may be invented"
        );

        st.apply_snapshot(&serde_json::json!({
            "selected_timeframe": "30m",
            "available_timeframes": ["30m", "1h"],
        }));
        assert_eq!(st.timeframes, vec!["30m".to_string(), "1h".to_string()]);
        assert_eq!(st.selected_timeframe(), Some("30m"));

        // A payload without the key keeps the last server-stated ladder.
        st.apply_snapshot(&serde_json::json!({"selected_timeframe": "1h"}));
        assert_eq!(st.timeframes, vec!["30m".to_string(), "1h".to_string()]);
        assert_eq!(st.selected_timeframe(), Some("1h"));
    }

    #[test]
    fn snapshot_never_appends_an_unsupported_selected_timeframe() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "selected_timeframe": "3m",
            "available_timeframes": ["30m", "1h"],
        }));
        assert_eq!(
            st.timeframes,
            vec!["30m".to_string(), "1h".to_string()],
            "a server-unknown value must never be appended to the ladder"
        );
        assert_eq!(
            st.selected_timeframe(),
            None,
            "an unservable value cannot be selected"
        );
    }

    #[test]
    fn snapshot_ladder_replacement_reselects_by_value_not_position() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "selected_timeframe": "1m",
            "available_timeframes": ["1m", "5m"],
        }));
        assert_eq!(st.selected_timeframe(), Some("1m"));

        st.apply_snapshot(&serde_json::json!({
            "available_timeframes": ["15m", "5m", "1m"],
        }));
        assert_eq!(st.selected_timeframe(), Some("1m"));
    }

    #[test]
    fn snapshot_strategy_list_is_server_authoritative_and_never_synthesized() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({"available_strategies": ["OBR C1C4"]}));
        assert_eq!(st.strategies, vec!["OBR C1C4".to_string()]);

        // A payload without the key keeps the last server-stated list.
        st.apply_snapshot(&serde_json::json!({"session_status": "STOPPED"}));
        assert_eq!(st.strategies, vec!["OBR C1C4".to_string()]);

        // An explicit empty list means the registry holds none.
        st.apply_snapshot(&serde_json::json!({"available_strategies": []}));
        assert!(
            st.strategies.is_empty(),
            "an explicit empty list must clear the picker"
        );
        assert_eq!(st.selected_strategy(), None);
    }

    #[test]
    fn snapshot_halt_fact_and_flat_position_are_truthful() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "kill": {"halted": true},
            "session_status": "HALTED",
            "position": {"flat": true},
        }));
        let view = project(&st);
        assert_eq!(view.bar.exec_label, "■ HALTED");
        assert_eq!(view.position_rows[0].value, "FLAT");
        // Mistyped/missing sections degrade to honest absence — no crash.
        st.apply_snapshot(&serde_json::json!({"gates": "not-a-list", "pnl": {}}));
        let view = project(&st);
        assert!(view.gates.is_empty());
        assert_eq!(view.stats[0].value, "N/A");
    }

    #[test]
    fn event_filters_shape_the_stream_without_inventing_types() {
        let mut st = LiveState::default();
        st.events = vec![
            LiveEvent {
                timestamp: "13:00".into(),
                strategy: "OBR".into(),
                symbol: "RELIANCE".into(),
                event: "order submitted cid-1".into(),
                status: "ok".into(),
                category: "ORDERS".into(),
            },
            LiveEvent {
                timestamp: "13:01".into(),
                strategy: "OBR".into(),
                symbol: "RELIANCE".into(),
                event: "risk denied: over limit".into(),
                status: "error".into(),
                category: "RISK".into(),
            },
        ];
        let view = project(&st);
        // Fixed buckets only — never one chip per row text.
        assert_eq!(
            view.event_types,
            vec![
                "ALL",
                "BROKER",
                "MARKET DATA",
                "STRATEGY",
                "ORDERS",
                "RISK",
                "SYSTEM"
            ]
        );
        assert_eq!(view.events[0].level, "ERROR"); // newest first, uppercased
        assert_eq!(view.events[0].category, "RISK");
        st.set_event_category("RISK");
        let view = project(&st);
        assert_eq!(view.events.len(), 1);
        assert_eq!(view.events[0].status_tone, 3);
        // Unknown buckets are honest no-ops, never silent re-filters.
        st.apply_event_category("NOPE");
        assert_eq!(project(&st).events.len(), 1);
        st.set_event_category("ALL");
        st.set_event_filter("reliance 13:00");
        // text filter is a whole-line substring match
        assert!(project(&st).events.is_empty());
        st.set_event_filter("13:01");
        assert_eq!(project(&st).events.len(), 1);
        // Clear drops UI history only — counts, not backend facts.
        st.clear_events();
        assert!(st.events.is_empty());
        assert_eq!(project(&st).events.len(), 0);
    }

    #[test]
    fn watchlist_statuses_come_from_quote_facts_not_colors() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "available_symbols": ["NSE:A", "NSE:B", "NSE:C"],
            "selected_symbols": [],
            "quotes": [
                {"symbol": "NSE:A", "ltp": 100.0, "change_pct": -0.5,
                 "status": "AVAILABLE"},
                {"symbol": "NSE:B", "ltp": null, "change_pct": null,
                 "status": "NO MARKET DATA"},
                {"symbol": "NSE:C", "ltp": null, "change_pct": null,
                 "status": "NOT FOUND"},
            ],
        }));
        let view = project(&st);
        assert_eq!(view.symbols[0].status, "AVAILABLE");
        assert_eq!(view.symbols[0].status_tone, 1);
        assert_eq!(view.symbols[0].change, "-0.50%");
        assert_eq!(view.symbols[1].status, "NO MARKET DATA");
        assert_eq!(view.symbols[1].status_tone, 2);
        assert_eq!(view.symbols[2].status, "NOT FOUND");
        assert_eq!(view.symbols[2].status_tone, 3);
    }

    #[test]
    fn idle_capital_is_configured_basis_never_broker_money() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "capital": {"source": "configured", "broker_capital": null,
                        "available_margin": null, "used_margin": null,
                        "configured_capital": 1000000.0},
        }));
        let view = project(&st);
        let by_key = |k: &str| {
            view.account_rows
                .iter()
                .find(|r| r.key == k)
                .unwrap()
                .value
                .clone()
        };
        assert_eq!(by_key("BROKER CAPITAL"), "NOT REPORTED");
        assert_eq!(by_key("AVAILABLE MARGIN"), "NOT REPORTED");
        assert_eq!(by_key("CONFIGURED CAPITAL"), "₹1,000,000.00");
        assert_eq!(by_key("CAPITAL SOURCE"), "CONFIGURED (PAPER)");
        assert_eq!(by_key("LEVERAGE"), "NOT REPORTED");
        assert_eq!(by_key("OPEN POSITIONS"), "0");
    }

    #[test]
    fn backend_action_note_is_a_fact_and_running_clears_stale_requests() {
        let mut st = configured(LiveState::default());
        st.host_mode = true;
        st.bridge_wired = true;
        st.gates = all_ready_gates();
        st.start();
        assert!(st
            .action_note
            .as_deref()
            .unwrap()
            .starts_with("start requested"));
        // Backend confirms RUNNING: the stale local request note must go.
        st.apply_snapshot(&serde_json::json!({"session_status": "RUNNING"}));
        assert!(st.action_note.is_none());
        // And a backend note of its own is adopted verbatim.
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "action_note": "armed — confirm LIVE consent on START",
        }));
        assert_eq!(
            st.action_note.as_deref(),
            Some("armed — confirm LIVE consent on START")
        );
        assert_eq!(
            project(&st).bar.note,
            "armed — confirm LIVE consent on START"
        );
    }

    #[test]
    fn card_anatomy_matches_the_terminal_reference() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "as_of": "2026-10-02T10:28:42+00:00",
            "broker": {"name": "FYERS", "environment": "LIVE",
                       "connected": true, "reason": "session active",
                       "account_id": "VA1234", "status": "CONNECTED"},
            "strategy": {"id": "OBR C1C4", "status": "ACTIVE",
                         "timeframe": "30m"},
            "reconciliation": {"status": "CLEAN", "positions": 0, "orders": 0,
                               "blocks_live": false},
            "positions": [{"symbol": "NSE:KAYNES", "side": "LONG",
                           "quantity": 10, "entry_price": 2800.0,
                           "current_price": 2812.4, "pnl": 124.0,
                           "pnl_pct": 0.44, "status": "OPEN"}],
            "available_strategies": ["OBR C1C4"],
            "available_symbols": ["NSE:KAYNES"],
            "selected_symbols": ["NSE:KAYNES"],
        }));
        let view = project(&st);
        // Broker card: bare name + connection/account sub-line.
        assert_eq!(view.bar.broker_label, "FYERS");
        assert_eq!(view.bar.broker_tone, 1);
        assert_eq!(view.bar.conn_label, "● Connected · ACC: VA1234");
        assert_eq!(view.bar.conn_tone, 1);
        // Strategy card: bare id + descriptive sub-line. The registry's own
        // "ACTIVE" is deliberately NOT here — it names a loaded strategy, not
        // a running one; the lifecycle is the card's STATUS field.
        assert_eq!(view.bar.strategy_label, "OBR C1C4");
        assert_eq!(view.bar.strategy_sub, "30m");
        // A configured-but-stopped session reads STOPPED, never ACTIVE.
        assert_eq!(view.active_strat.status, "● STOPPED");
        assert_eq!(view.active_strat.mode, "BACKTEST");
        // Recon card: bare status + counts sub-line.
        assert_eq!(view.bar.recon_label, "CLEAN");
        assert_eq!(view.bar.recon_sub, "Positions: 0 | Orders: 0");
        // Positions carry the ledger P&L percent.
        assert_eq!(view.positions[0].pnl_pct, "+0.44%");
        // Market card carries the backend poll clock.
        assert_eq!(view.market.updated_label, "10:28:42");
        // Watchlist header names the configured count for the strategy.
        assert_eq!(view.setup.symbol_total, "1 symbols configured");
    }

    #[test]
    fn strategy_enrichment_projects_registry_facts() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "strategy": {"id": "OBR C1C4", "version": "1.0.0", "status": "ACTIVE",
                         "mode": "PAPER", "instrument": "NSE:KAYNES",
                         "timeframe": "30m", "direction": "SHORT",
                         "runtime_state": "ACTIVE",
                         "reference_window": "10:15–10:45", "universe": 22,
                         "live_supported": true, "warmup": 120,
                         "state": "IDLE"},
        }));
        let view = project(&st);
        let by_key = |k: &str| {
            view.strategy_rows
                .iter()
                .find(|r| r.key == k)
                .unwrap()
                .value
                .clone()
        };
        assert_eq!(by_key("DIRECTION"), "SHORT");
        assert_eq!(by_key("RUNTIME"), "ACTIVE");
        assert_eq!(by_key("REFERENCE WINDOW"), "10:15–10:45");
        assert_eq!(by_key("UNIVERSE"), "22 symbols");
    }

    #[test]
    fn test_live_terminal_views() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "mode": "LIVE",
            "websocket": {
                "status": "CONNECTED",
                "latency_ms": 42.0,
                "subscribed_symbols": 52,
                "last_tick_time": "12:14:25"
            },
            "market_data": {
                "status": "STREAMING",
                "exchange": "NSE",
                "subscribed_symbols": 52,
                "last_tick_time": "12:14:25",
                "freshness_age_s": 0.4
            },
            "capital": {
                "source": "broker",
                "broker_capital": 100000.0
            },
            "risk_engine": {
                "raw_capital": 100000.0,
                "leverage": 4.0,
                "per_trade_risk_pct": 0.0015
            },
            "selected_symbol": "NSE:KAYNES-EQ",
            "quotes": [
                {
                    "symbol": "NSE:KAYNES-EQ",
                    "clean_symbol": "KAYNES",
                    "ltp": 1224.50,
                    "change_pct": 1.25,
                    "ref_high": 1245.00,
                    "ref_low": 1215.00,
                    "break_low": 1218.50,
                    "entry_price": 1218.50,
                    "stop_price": 1245.00,
                    "risk_per_share": 26.50,
                    "qty": 22,
                    "planned_risk": 583.00,
                    "risk_util": 97.2,
                    "position": "SHORT",
                    "status": "READY",
                    "signal": "SELL",
                    "last_update": "12:14:25"
                }
            ]
        }));

        let view = project(&st);
        assert_eq!(view.ws.status, "CONNECTED");
        assert_eq!(view.ws.tone, 1);
        assert_eq!(view.ws.latency, "42 ms");
        assert_eq!(view.ws.sub, "52 symbols");

        assert_eq!(view.md.status, "STREAMING");
        assert_eq!(view.md.tone, 1);
        assert_eq!(view.md.freshness, "0.4s");

        assert_eq!(view.active_strat.mode, "LIVE");
        // LIVE is the risk posture, not a green light: tone 3 (neg) is what
        // makes the mode impossible to skim past as "all good".
        assert_eq!(view.active_strat.mode_tone, 3);
        // Mode and status are independent: this snapshot selects LIVE while
        // the session is stopped, and the card must say exactly that.
        assert_eq!(view.active_strat.status, "● STOPPED");
        assert_eq!(view.bar.exec_label, "● ENABLED");

        assert_eq!(view.bar.risk_label, "READY");
        assert_eq!(view.bar.risk_sub, "4x LEV · ₹600 MAX RISK/STOCK");

        assert_eq!(view.watchlist.len(), 1);
        let row = &view.watchlist[0];
        assert_eq!(row.symbol, "KAYNES");
        assert_eq!(row.ltp, "1224.50");
        assert_eq!(row.entry, "1218.50");
        assert_eq!(row.risk_share, "26.50");
        assert_eq!(row.qty, "22");
        assert_eq!(row.planned_risk, "₹583.00");
        assert_eq!(row.signal, "SELL");
        assert_eq!(row.selected, true);

        assert_eq!(view.selected_stock.symbol, "KAYNES · NSE EQUITY");
        assert_eq!(view.selected_stock.entry_price, "1218.50");
        assert_eq!(view.selected_stock.stop_price, "1245.00");
        assert_eq!(view.selected_stock.risk_share, "26.50");
        assert_eq!(view.selected_stock.broker_capital, "₹100000.00");
        assert_eq!(view.selected_stock.effective_capital, "₹400000.00");
        assert_eq!(view.selected_stock.max_allowed_risk, "₹600.00");
        assert_eq!(view.selected_stock.capital_source, "CAPITAL SOURCE: BROKER");
        assert_eq!(view.selected_stock.calculated_qty, "22");
        assert_eq!(view.selected_stock.planned_risk, "₹583.00");
        assert_eq!(view.selected_stock.risk_validated, true);
        assert!(view
            .selected_stock
            .risk_banner_text
            .contains("[✓] RISK VALIDATED"));
    }

    #[test]
    fn test_capital_unavailable_fails_closed_in_live() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "mode": "LIVE",
            "capital": {
                "source": "broker",
                "broker_capital": null
            },
            "selected_symbol": "NSE:KAYNES-EQ",
            "quotes": [
                {
                    "symbol": "NSE:KAYNES-EQ",
                    "clean_symbol": "KAYNES",
                    "ltp": 1224.50,
                    "entry_price": 1218.50,
                    "stop_price": 1245.00,
                    "status": "READY"
                }
            ]
        }));

        let view = project(&st);
        // The verdict carries its own marker and NAMES the missing fact, so
        // "why is sizing blocked" needs no cross-reference to the inspector.
        assert_eq!(view.bar.risk_label, "● NOT READY");
        assert_eq!(view.bar.risk_tone, 3);
        assert_eq!(view.bar.risk_sub, "BROKER CAPITAL: NOT AVAILABLE");

        let row = &view.watchlist[0];
        assert_eq!(row.risk_share, "26.50"); // Price risk preserved!
        assert_eq!(row.qty, "—"); // Zero/no capital blocks sizing
        assert_eq!(row.planned_risk, "—");

        assert_eq!(view.selected_stock.broker_capital, "NOT AVAILABLE");
        assert_eq!(view.selected_stock.effective_capital, "—");
        assert_eq!(view.selected_stock.max_allowed_risk, "—");
        assert_eq!(view.selected_stock.calculated_qty, "—");
        assert_eq!(view.selected_stock.planned_risk, "—");
        assert_eq!(view.selected_stock.risk_share, "26.50");
        assert_eq!(view.selected_stock.risk_validated, false);
        assert!(view
            .selected_stock
            .risk_banner_text
            .contains("[✕] RISK STATUS: NOT READY"));
    }

    #[test]
    fn test_seven_filter_chips_and_order_pnl_projection() {
        let mut st = LiveState::default();
        st.watchlist_rows = vec![
            WatchlistStockRow {
                symbol: "NSE:KAYNES".into(),
                clean_symbol: "KAYNES".into(),
                ltp: Some(5410.0),
                change_pct: Some(1.25),
                ref_high: Some(5420.0),
                ref_low: Some(5310.0),
                break_low: Some(5309.50),
                entry_price: Some(5309.50),
                stop_price: Some(5420.0),
                risk_per_share: Some(110.50),
                qty: Some(18),
                planned_risk: Some(1989.0),
                risk_util: Some(99.45),
                position: "SHORT 18".into(),
                status: "IN POSITION".into(),
                signal: "SELL".into(),
                order: Some("FILLED".into()),
                pnl: Some(450.0),
                last_update: "09:42:15".into(),
                tick_trigger: 0,
            },
            WatchlistStockRow {
                symbol: "NSE:TATASTEEL".into(),
                clean_symbol: "TATASTEEL".into(),
                ltp: Some(150.0),
                change_pct: Some(-0.5),
                ref_high: Some(152.0),
                ref_low: Some(148.0),
                break_low: Some(147.9),
                entry_price: Some(147.9),
                stop_price: Some(152.0),
                risk_per_share: Some(4.1),
                qty: Some(200),
                planned_risk: Some(820.0),
                risk_util: Some(82.0),
                position: "FLAT".into(),
                status: "READY".into(),
                signal: "--".into(),
                order: None,
                pnl: None,
                last_update: "09:42:10".into(),
                tick_trigger: 0,
            },
            WatchlistStockRow {
                symbol: "NSE:INFY".into(),
                clean_symbol: "INFY".into(),
                ltp: Some(1800.0),
                change_pct: Some(2.1),
                ref_high: Some(1810.0),
                ref_low: Some(1790.0),
                break_low: None,
                entry_price: None,
                stop_price: None,
                risk_per_share: None,
                qty: None,
                planned_risk: None,
                risk_util: None,
                position: "FLAT".into(),
                status: "SIGNAL ACTIVE".into(),
                signal: "BUY".into(),
                order: Some("SUBMITTING".into()),
                pnl: Some(-50.0),
                last_update: "09:42:12".into(),
                tick_trigger: 0,
            },
        ];

        let view = project(&st);

        // Filter chips: the nine-bucket EXECUTION vocabulary (STEP 26). Every
        // count is computed from the same predicate that filters the rows, so a
        // chip's number and the rows it reveals can never disagree.
        assert_eq!(view.filter_chips.len(), 9);
        assert_eq!(view.filter_chips[0], "ALL (3)");
        assert_eq!(view.filter_chips[1], "READY (1)");
        assert_eq!(view.filter_chips[2], "SIGNAL (2)"); // KAYNES (SELL) + INFY (BUY)
        assert_eq!(view.filter_chips[3], "ORDER (1)"); // INFY (order=SUBMITTING)
        assert_eq!(view.filter_chips[4], "IN POSITION (1)"); // KAYNES (SHORT 18)
        assert_eq!(view.filter_chips[5], "WAITING (0)");
        assert_eq!(view.filter_chips[6], "NO DATA (0)");
        // RISK BLOCKED counts only rows the ENGINE refused: with no capital in
        // PAPER mode's sizing basis they are the two rows that HAVE real
        // entry/stop. INFY has no levels, so it is not a risk failure.
        assert_eq!(view.filter_chips[7], "RISK BLOCKED (0)");
        assert_eq!(view.filter_chips[8], "REJECTED (0)");
        // The nine buckets are a DISJOINT partition: READY(1) + SIGNAL(2)
        // already account for all three rows, so no row is double-counted and
        // the chip totals cannot contradict each other.
        assert_eq!(view.filter_chips[1], "READY (1)");

        // Row projection verification
        assert_eq!(view.watchlist.len(), 3);

        // KAYNES
        let kaynes = &view.watchlist[0];
        assert_eq!(kaynes.symbol, "KAYNES");
        assert_eq!(kaynes.order, "FILLED");
        assert_eq!(kaynes.order_tone, 1); // Tone 1 = green
        assert_eq!(kaynes.pnl, "+450.00");
        assert_eq!(kaynes.pnl_tone, 1); // Tone 1 = positive/green

        // TATASTEEL
        let tatasteel = &view.watchlist[1];
        assert_eq!(tatasteel.symbol, "TATASTEEL");
        assert_eq!(tatasteel.order, "—");
        assert_eq!(tatasteel.order_tone, 0);
        assert_eq!(tatasteel.pnl, "—");
        assert_eq!(tatasteel.pnl_tone, 0);

        // INFY
        let infy = &view.watchlist[2];
        assert_eq!(infy.symbol, "INFY");
        assert_eq!(infy.order, "SUBMITTING");
        assert_eq!(infy.order_tone, 2); // Tone 2 = amber/submitting
        assert_eq!(infy.pnl, "-50.00");
        assert_eq!(infy.pnl_tone, 3); // Tone 3 = negative/red

        // Test filter chip 3 selection (ORDER)
        st.set_filter_chip(3);
        let filtered_order = project(&st);
        assert_eq!(filtered_order.watchlist.len(), 1);
        assert_eq!(filtered_order.watchlist[0].symbol, "INFY");

        // Test filter chip 4 selection (IN POSITION)
        st.set_filter_chip(4);
        let filtered_pos = project(&st);
        assert_eq!(filtered_pos.watchlist.len(), 1);
        assert_eq!(filtered_pos.watchlist[0].symbol, "KAYNES");
    }

    #[test]
    fn gateway_projection_renders_honest_facts_and_tones() {
        // 1. Default / local workstation mode: disconnected, not available
        let local_st = LiveState::default();
        let local_view = project(&local_st);
        assert_eq!(local_view.gateway.status, "DISCONNECTED");
        assert_eq!(local_view.gateway.tone, 3);
        assert_eq!(local_view.gateway.rtt, "NOT AVAILABLE");
        assert_eq!(local_view.gateway.last_heartbeat, "NOT AVAILABLE");
        assert_eq!(local_view.gateway.conn_state, "DISCONNECTED");
        assert_eq!(local_view.gateway.detail, "LOCAL MODE");

        // 2. Connecting / Handshake mode
        let mut connecting_st = LiveState::default();
        connecting_st.gateway.status = "CONNECTING".to_string();
        connecting_st.gateway.url = "wss://gateway.vayren.internal/v1".to_string();
        let conn_view = project(&connecting_st);
        assert_eq!(conn_view.gateway.status, "CONNECTING");
        assert_eq!(conn_view.gateway.tone, 2);
        assert_eq!(conn_view.gateway.detail, "EC2 WSS");
        assert_eq!(conn_view.gateway.rtt, "NOT AVAILABLE");

        // 3. Authenticating mode
        let mut auth_st = LiveState::default();
        auth_st.gateway.status = "AUTHENTICATING".to_string();
        let auth_view = project(&auth_st);
        assert_eq!(auth_view.gateway.status, "AUTHENTICATING");
        assert_eq!(auth_view.gateway.tone, 2);

        // 4. Fully connected remote gateway with heartbeat and measured RTT
        let mut live_st = LiveState::default();
        live_st.gateway.connected = true;
        live_st.gateway.status = "CONNECTED".to_string();
        live_st.gateway.url = "wss://ec2-gateway.aws.internal/vayren/v1".to_string();
        live_st.gateway.latency_ms = Some(42.0);
        live_st.gateway.last_heartbeat = "12:14:25".to_string();
        let live_view = project(&live_st);
        assert_eq!(live_view.gateway.status, "CONNECTED");
        assert_eq!(live_view.gateway.tone, 1);
        assert_eq!(live_view.gateway.rtt, "42ms");
        assert_eq!(live_view.gateway.last_heartbeat, "12:14:25");
        assert_eq!(live_view.gateway.conn_state, "CONNECTED");
        assert_eq!(live_view.gateway.detail, "EC2 WSS");

        // 5. Link drop / Reconnecting with backoff detail
        let mut drop_st = LiveState::default();
        drop_st.gateway.status = "RECONNECTING".to_string();
        drop_st.gateway.last_error = "link lost — retrying in 2s".to_string();
        drop_st.gateway.last_heartbeat = "12:14:25".to_string();
        let drop_view = project(&drop_st);
        assert_eq!(drop_view.gateway.status, "RECONNECTING");
        assert_eq!(drop_view.gateway.tone, 2);
        assert_eq!(drop_view.gateway.conn_state, "link lost — retrying in 2s");
        assert_eq!(drop_view.gateway.last_heartbeat, "12:14:25");
    }

    #[test]
    fn format_inr_formats_indian_numbering_correctly() {
        assert_eq!(format_inr(0.0), "₹0.00");
        assert_eq!(format_inr(0.5), "₹0.50");
        assert_eq!(format_inr(500.0), "₹500.00");
        assert_eq!(format_inr(1500.0), "₹1,500.00");
        assert_eq!(format_inr(5000.0), "₹5,000.00");
        assert_eq!(format_inr(10000.0), "₹10,000.00");
        assert_eq!(format_inr(100000.0), "₹1,00,000.00");
        assert_eq!(format_inr(540250.75), "₹5,40,250.75");
        assert_eq!(format_inr(10000000.0), "₹1,00,00,000.00");
        assert_eq!(format_inr(-250.0), "-₹250.00");
    }

    #[test]
    fn broker_capital_projection_truthful_states() {
        // 1. Connected broker with positive margin
        let mut st1 = LiveState::default();
        st1.capital.broker_name = "FYERS".to_string();
        st1.capital.status = "CONNECTED".to_string();
        st1.capital.available_margin = Some(540250.0);
        st1.capital.label = "Available margin".to_string();
        st1.capital.last_updated = "10:15:30".to_string();
        let view1 = project(&st1);
        assert_eq!(view1.bar.capital_broker_name, "FYERS");
        assert_eq!(view1.bar.capital_value, "₹5,40,250.00");
        assert_eq!(view1.bar.capital_sub, "Available margin");
        assert_eq!(view1.bar.capital_status, "CONNECTED");
        assert_eq!(view1.bar.capital_tone, 1);
        assert_eq!(view1.bar.capital_last_updated, "10:15:30");

        // 2. Connected broker with truthful ₹0.00 margin
        let mut st2 = LiveState::default();
        st2.capital.broker_name = "ZERODHA".to_string();
        st2.capital.status = "CONNECTED".to_string();
        st2.capital.available_margin = Some(0.0);
        st2.capital.label = "Available cash".to_string();
        let view2 = project(&st2);
        assert_eq!(view2.bar.capital_broker_name, "ZERODHA");
        assert_eq!(view2.bar.capital_value, "₹0.00");
        assert_eq!(view2.bar.capital_sub, "Available cash");
        assert_eq!(view2.bar.capital_status, "CONNECTED");
        assert_eq!(view2.bar.capital_tone, 1);

        // 3. Login required state
        let mut st3 = LiveState::default();
        st3.capital.broker_name = "FYERS".to_string();
        st3.capital.status = "LOGIN REQUIRED".to_string();
        let view3 = project(&st3);
        assert_eq!(view3.bar.capital_broker_name, "FYERS");
        assert_eq!(view3.bar.capital_value, "Unavailable");
        assert_eq!(view3.bar.capital_status, "LOGIN REQUIRED");
        assert_eq!(view3.bar.capital_tone, 3);

        // 4. Broker disconnected
        let mut st4 = LiveState::default();
        st4.capital.broker_name = "ZERODHA".to_string();
        st4.capital.status = "DISCONNECTED".to_string();
        let view4 = project(&st4);
        assert_eq!(view4.bar.capital_broker_name, "ZERODHA");
        assert_eq!(view4.bar.capital_value, "Unavailable");
        assert_eq!(view4.bar.capital_status, "DISCONNECTED");
        assert_eq!(view4.bar.capital_tone, 0);

        // 5. Action queue for refresh
        let mut st5 = LiveState::default();
        st5.refresh_broker_capital();
        let action = st5.take_action();
        assert!(action.is_some());
        assert!(action.unwrap().contains("refresh_capital"));
    }

    #[test]
    fn live_arm_persists_and_disarm_blocks_new_dispatch() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.host_mode = true;
        st.gates = all_ready_gates();
        st.mode = ExecMode::Live;
        assert_eq!(st.mode, ExecMode::Live);
        assert!(!st.live_confirmed);

        // Unarmed START opens confirmation modal; operator consent confirms and dispatches.
        st.start();
        assert!(st.confirm_dialog_open);
        assert!(!st.live_confirmed);
        st.confirm_live();
        assert!(st.live_confirmed);
        assert!(!st.confirm_dialog_open);
        assert_eq!(st.session, SessionStatus::Starting);
        let arm = st.take_action();
        assert!(arm.is_some());
        assert!(arm.unwrap().contains("confirm_live"));
        let action = st.take_action();
        assert!(action.is_some());
        let val: serde_json::Value = serde_json::from_str(&action.unwrap()).unwrap();
        assert_eq!(val["action"], "start");
        assert_eq!(val["confirmed"], true);

        // DISARM blocks new dispatch but never stops the running session
        // (working orders stay tracked; STOP is the only halt control).
        st.disarm_live();
        assert!(!st.live_confirmed);
        assert_eq!(st.session, SessionStatus::Starting);
        let disarm = st.take_action();
        assert!(disarm.is_some());
        assert!(disarm.unwrap().contains("disarm_live"));
    }

    #[test]
    fn test_live_confirmation_modal_blockers_deduplication_and_venue_readiness() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.host_mode = true;
        st.mode = ExecMode::Live;
        st.live_confirmed = false;

        // Backend reports consent required blocker
        st.backend_start_blockers = Some(vec![
            "live confirmation required (explicit operator consent)".to_string(),
        ]);
        st.status_reason =
            "START blocked: live confirmation required (explicit operator consent)".to_string();

        // 1. Venue gates must be ready because only confirmation remains
        assert!(st.venue_gates_ready());

        // 2. Project view
        let view = project(&st);
        assert!(view.setup.needs_live_confirm);
        // venue_blockers should exclude confirmation blockers so modal can arm
        assert!(view.setup.venue_blockers.is_empty());
        // Deduplication removes redundant status_reason and normalizes
        assert_eq!(view.setup.blockers.len(), 1);
        assert!(!view
            .setup
            .blockers
            .iter()
            .any(|b| b.starts_with("START blocked:")));

        // 3. Confirming live satisfies operator consent and dispatches confirmed command
        st.confirm_live();
        assert!(st.live_confirmed);
        assert!(st.start_blockers().is_empty());
    }

    #[test]
    fn test_operator_confirmed_retains_consent_but_account_unconfirmed_blocks() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.host_mode = true;
        st.mode = ExecMode::Live;
        st.live_confirmed = true;

        // Backend reports ACCOUNT_CONFIRMED gate off after operator gave consent
        st.backend_start_blockers = Some(vec!["live gate off: ACCOUNT_CONFIRMED".to_string()]);
        st.status_reason = "START blocked: live gate off: ACCOUNT_CONFIRMED".to_string();

        // Operator confirmation is retained (banner is green)
        let view = project(&st);
        assert!(view.setup.confirmed_live);
        assert!(!view.setup.needs_live_confirm);

        // But START remains legitimately blocked by ACCOUNT_CONFIRMED
        assert!(!st.can_start());
        let blockers = st.start_blockers();
        assert_eq!(blockers.len(), 1);
        assert_eq!(blockers[0], "live gate off: ACCOUNT_CONFIRMED");
        assert!(!blockers
            .iter()
            .any(|b| b.contains("consent") || b.contains("confirmation required")));
    }

    #[test]
    fn test_broker_timeout_honest_projection() {
        let mut st = configured(LiveState::default());
        st.broker.connected = Some(true); // Stale snapshot might have had true
        st.broker.name = "FYERS".to_string();
        st.broker.status = "CONNECTED".to_string();
        st.broker.reason = "venue unreachable: The read operation timed out. Check your credentials and try again.".to_string();

        let view = project(&st);
        assert_eq!(view.bar.broker_tone, 3);
        assert_eq!(view.bar.conn_label, "○ Timeout (Venue Unreachable)");
        assert_eq!(view.bar.conn_tone, 3);
    }

    #[test]
    fn test_unarmed_live_start_refuses_with_gate_reasons() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.host_mode = true;
        st.mode = ExecMode::Live;
        st.live_confirmed = false;
        st.gates = failed_gates();

        // 1. When venue gates fail, START is blocked and does not dispatch
        assert!(!st.live_confirmed);
        assert!(st.take_action().is_none());

        st.start();
        assert!(!st.live_confirmed);
        assert!(st.take_action().is_none());
        assert_eq!(
            st.action_note.as_deref(),
            Some("START BLOCKED: [1] BROKER_ADAPTER_READY: not configured · [2] CREDENTIALS_READY: not configured")
        );

        // 2. ARM is refused while the venue gates are not satisfied.
        st.confirm_live();
        assert!(!st.live_confirmed);
        assert_eq!(
            st.action_note.as_deref(),
            Some("LIVE ARMED refused — venue safety gates are not satisfied")
        );
    }

    #[test]
    fn test_armed_start_authorizes_and_dispatches_with_readiness_checks() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.host_mode = true;
        st.mode = ExecMode::Live;
        st.live_confirmed = false;
        st.gates = all_ready_gates();

        // Unarmed START opens confirmation modal; operator consent confirms and dispatches.
        st.start();
        assert!(st.confirm_dialog_open);
        assert!(!st.live_confirmed);
        st.confirm_live();
        assert!(st.live_confirmed);
        assert!(!st.confirm_dialog_open);
        assert_eq!(st.session, SessionStatus::Starting);
        let arm = st.take_action();
        assert!(arm.is_some());
        let arm_val: serde_json::Value = serde_json::from_str(&arm.unwrap()).unwrap();
        assert_eq!(arm_val["action"], "confirm_live");

        let action = st.take_action();
        assert!(action.is_some());
        let val: serde_json::Value = serde_json::from_str(&action.unwrap()).unwrap();
        assert_eq!(val["action"], "start");
        assert_eq!(val["confirmed"], true);

        // Receiving a non-LIVE snapshot from backend clears live authorization
        st.apply_snapshot(&serde_json::json!({"mode": "BACKTEST"}));
        assert_eq!(st.mode, ExecMode::Backtest);
        assert!(!st.live_confirmed);
    }

    #[test]
    fn test_live_confirmed_synchronizes_with_running_backend_snapshot_and_resets_on_stop() {
        let mut st = configured(LiveState::default());
        st.bridge_wired = true;
        st.host_mode = true;
        st.mode = ExecMode::Live;
        st.live_confirmed = false;
        st.gates = all_ready_gates();

        // 1. Initial stopped state in host mode with backend confirmation blocker
        st.backend_start_blockers = Some(vec![
            "live confirmation required (explicit operator consent)".to_string(),
        ]);
        assert_eq!(st.start_blockers().len(), 1);
        let proj_initial = project(&st);
        assert_eq!(proj_initial.setup.blockers.len(), 1);
        assert_eq!(
            proj_initial.setup.blockers[0],
            "live confirmation required (explicit operator consent)"
        );

        // 2. Authoritative backend snapshot reports session RUNNING in LIVE mode
        st.apply_snapshot(&serde_json::json!({
            "mode": "LIVE",
            "session_status": "RUNNING",
            "start_blockers": []
        }));
        assert_eq!(st.session, SessionStatus::Running);
        assert!(
            st.live_confirmed,
            "RUNNING snapshot in LIVE mode must synchronize live_confirmed = true"
        );
        assert!(
            st.start_blockers().is_empty(),
            "RUNNING session must not report consent blocker"
        );
        let proj_running = project(&st);
        assert!(
            proj_running.setup.blockers.is_empty(),
            "Projected blockers must be empty while RUNNING"
        );
        assert!(proj_running.setup.can_stop);
        assert!(!proj_running.setup.needs_live_confirm);

        // 3. Even if backend start_blockers momentarily retains stale consent during RUNNING,
        // start_blockers() and projection must filter it out
        st.backend_start_blockers = Some(vec![
            "live confirmation required (explicit operator consent)".to_string(),
        ]);
        assert!(st.start_blockers().is_empty());
        let proj_running_filtered = project(&st);
        assert!(proj_running_filtered.setup.blockers.is_empty());

        // 4. Session STOPPED resets authorization to prevent silent re-arming
        st.apply_snapshot(&serde_json::json!({
            "mode": "LIVE",
            "session_status": "STOPPED",
            "start_blockers": ["live confirmation required (explicit operator consent)"]
        }));
        assert_eq!(st.session, SessionStatus::Stopped);
        assert!(
            !st.live_confirmed,
            "STOPPED snapshot must reset live_confirmed = false"
        );
        assert_eq!(st.start_blockers().len(), 1);
        let proj_stopped = project(&st);
        assert_eq!(proj_stopped.setup.blockers.len(), 1);
        assert_eq!(
            proj_stopped.setup.blockers[0],
            "live confirmation required (explicit operator consent)"
        );
        assert!(proj_stopped.setup.needs_live_confirm);
    }

    // ── runtime timer tests ──────────────────────────────────────────────

    #[test]
    fn test_apply_snapshot_sets_start_epoch_from_session_timing() {
        let mut st = LiveState::default();
        assert!(st.start_epoch_secs.is_none());
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "stopped_at": "",
                "duration": "",
                "start_epoch": 1760415933.0_f64
            }
        }));
        assert_eq!(st.start_epoch_secs, Some(1760415933.0));
    }

    #[test]
    fn test_apply_snapshot_ignores_zero_or_negative_epoch() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "start_epoch": 0.0_f64
            }
        }));
        assert!(
            st.start_epoch_secs.is_none(),
            "zero epoch must not be accepted"
        );

        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "start_epoch": -1.0_f64
            }
        }));
        assert!(
            st.start_epoch_secs.is_none(),
            "negative epoch must not be accepted"
        );
    }

    #[test]
    fn test_apply_snapshot_missing_start_epoch_does_not_invent_one() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30"
                // no start_epoch key
            }
        }));
        assert!(st.start_epoch_secs.is_none());
    }

    #[test]
    fn test_apply_snapshot_clears_epoch_on_terminal_status() {
        let mut st = LiveState::default();
        // First, simulate RUNNING with a valid epoch
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "start_epoch": 1760415933.0_f64
            }
        }));
        assert!(st.start_epoch_secs.is_some());

        // Now simulate STOPPED — status changes to Stopped first via session_status parsing
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "stopped_at": "2026-10-13T11:00:00+05:30",
                "duration": "Running for: 00:34:27",
                "start_epoch": 1760415933.0_f64
            }
        }));
        // After STOPPED is applied, start_epoch_secs should be cleared
        assert!(
            st.start_epoch_secs.is_none(),
            "start_epoch_secs must be None after STOPPED confirmation"
        );
    }

    #[test]
    fn test_elapsed_secs_since_start_computes_correctly() {
        let mut st = LiveState::default();
        st.start_epoch_secs = Some(1000.0);

        assert_eq!(st.elapsed_secs_since_start(1000.0), Some(0));
        assert_eq!(st.elapsed_secs_since_start(1045.7), Some(45));
        assert_eq!(st.elapsed_secs_since_start(4600.0), Some(3600));
    }

    #[test]
    fn test_elapsed_secs_none_when_no_epoch() {
        let st = LiveState::default();
        assert!(st.start_epoch_secs.is_none());
        assert_eq!(st.elapsed_secs_since_start(9999999.0), None);
    }

    #[test]
    fn test_elapsed_secs_none_when_clock_goes_backwards() {
        let mut st = LiveState::default();
        st.start_epoch_secs = Some(5000.0);
        // wall_now_secs < epoch → None (clock skew / stale epoch guard)
        assert_eq!(st.elapsed_secs_since_start(4999.0), None);
    }

    #[test]
    fn test_format_elapsed_formats_correctly() {
        assert_eq!(format_elapsed(0), "00h 00m 00s");
        assert_eq!(format_elapsed(45), "00h 00m 45s");
        assert_eq!(format_elapsed(755), "00h 12m 35s");
        assert_eq!(format_elapsed(3661), "01h 01m 01s");
        assert_eq!(format_elapsed(36000), "10h 00m 00s");
    }

    #[test]
    fn test_format_hms_formats_the_engine_clock() {
        assert_eq!(format_hms(0), "00:00:00");
        assert_eq!(format_hms(755), "00:12:35");
        assert_eq!(format_hms(3661), "01:01:01");
        assert_eq!(format_hms(36000), "10:00:00");
    }

    // ── engine uptime clock tests ───────────────────────────────────────

    #[test]
    fn test_active_strategy_engine_clock_ticks_from_the_backend_epoch() {
        use std::time::{SystemTime, UNIX_EPOCH};
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "start_epoch": now - 755.0
            }
        }));
        let view = project(&st);
        assert!(view.active_strat.engine_running);
        let clock = &view.active_strat.engine_clock;
        assert!(
            clock == "00:12:35" || clock == "00:12:36",
            "clock must be HH:MM:SS elapsed from the backend epoch, got {clock}"
        );
    }

    #[test]
    fn test_active_strategy_engine_clock_never_invents_a_start_time() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {"started_at": "2026-10-13T10:25:33+05:30"}
        }));
        let view = project(&st);
        assert!(view.active_strat.engine_running);
        assert_eq!(
            view.active_strat.engine_clock, "",
            "no backend epoch → no clock (the UI shows its placeholder)"
        );
    }

    #[test]
    fn test_active_strategy_engine_clock_stops_and_resets_on_restart() {
        use std::time::{SystemTime, UNIX_EPOCH};
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "start_epoch": now - 500.0
            }
        }));
        let running = project(&st).active_strat;
        assert!(running.engine_running);
        assert!(
            running.engine_clock.starts_with("00:08:"),
            "got {}",
            running.engine_clock
        );

        // Backend confirms the stop: the timer halts and the stale epoch is
        // dropped (terminal status), never carried into the stopped state.
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "stopped_at": "2026-10-13T10:33:53+05:30",
                "duration": "Total runtime: 00:08:20",
                "start_epoch": null
            }
        }));
        let stopped = project(&st).active_strat;
        assert!(
            !stopped.engine_running,
            "stopped engine drops the RUNNING lamp"
        );
        assert_eq!(
            stopped.engine_clock, "",
            "timer must stop when the engine stops"
        );

        // A restart ships a NEW epoch: the clock re-derives from it, never
        // resumes the previous run's value.
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:40:00+05:30",
                "start_epoch": now - 12.0
            }
        }));
        let restarted = project(&st).active_strat;
        assert!(restarted.engine_running);
        assert!(
            restarted.engine_clock == "00:00:12" || restarted.engine_clock == "00:00:13",
            "restart must re-derive from the new epoch, got {}",
            restarted.engine_clock
        );
    }

    #[test]
    fn test_format_ist_display_parses_iso() {
        assert_eq!(
            format_ist_display("2026-10-13T10:25:33+05:30"),
            "13 Oct 2026, 10:25:33 IST"
        );
        assert_eq!(
            format_ist_display("2026-01-05T00:00:00+05:30"),
            "05 Jan 2026, 00:00:00 IST"
        );
    }

    #[test]
    fn test_format_ist_display_falls_back_for_legacy_time_string() {
        // Pre-feature HH:MM:SS strings should pass through unchanged
        let legacy = "10:25:33";
        assert_eq!(format_ist_display(legacy), legacy);
    }

    #[test]
    fn test_format_event_time_converts_utc_to_ist() {
        assert_eq!(format_event_time("2026-10-18T03:57:15Z"), "09:27:15");
        assert_eq!(format_event_time("2026-10-18T03:57:15+00:00"), "09:27:15");
        assert_eq!(format_event_time("2026-10-18T09:27:15+05:30"), "09:27:15");
    }

    #[test]
    fn test_format_event_time_keeps_legacy_time_string() {
        assert_eq!(format_event_time("13:00:02"), "13:00:02");
        assert_eq!(format_event_time("10:25:33"), "10:25:33");
    }

    #[test]
    fn test_format_event_time_handles_date_rollover() {
        // 20:00 UTC -> 01:30 IST next day
        assert_eq!(format_event_time("2026-10-18T20:00:00Z"), "01:30:00");
    }

    #[test]
    fn test_runtime_rows_running_state_shows_calculated_elapsed() {
        use std::time::{SystemTime, UNIX_EPOCH};
        let mut st = LiveState::default();
        st.session = SessionStatus::Running;
        let now_secs = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        // Set epoch 755 seconds in the past → "00h 12m 35s" (approximately)
        st.start_epoch_secs = Some(now_secs - 755.0);
        st.started_at = "2026-10-13T10:25:33+05:30".into();

        let rows = runtime_rows(&st);
        let running_for = rows.iter().find(|r| r.key == "RUNNING FOR").unwrap();
        // Value should be approximately 00h 12m 35s (within a few seconds of test execution)
        assert!(
            running_for.value.ends_with('s'),
            "expected a formatted elapsed time, got: {}",
            running_for.value
        );
        assert_eq!(running_for.tone, 1, "Running state should have tone=1");
    }

    #[test]
    fn test_runtime_rows_stopped_state_shows_last_duration() {
        let mut st = LiveState::default();
        st.session = SessionStatus::Stopped;
        st.session_duration = "Running for: 00:34:27".into();
        st.started_at = "2026-10-13T10:25:33+05:30".into();
        st.stopped_at = "2026-10-13T11:00:00+05:30".into();

        let rows = runtime_rows(&st);
        let running_for = rows.iter().find(|r| r.key == "RUNNING FOR").unwrap();
        assert_eq!(running_for.value, "Running for: 00:34:27");
        assert_eq!(running_for.tone, 0, "Stopped state should have tone=0");

        let last_dur = rows
            .iter()
            .find(|r| r.key == "LAST RUNTIME DURATION")
            .unwrap();
        assert_eq!(last_dur.value, "Running for: 00:34:27");

        let stopped_at = rows.iter().find(|r| r.key == "LAST STOPPED AT").unwrap();
        assert_eq!(stopped_at.value, "13 Oct 2026, 11:00:00 IST");
    }

    #[test]
    fn test_backend_restart_new_epoch_overrides_old() {
        let mut st = LiveState::default();
        // First run
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T09:00:00+05:30",
                "start_epoch": 1760410200.0_f64
            }
        }));
        assert_eq!(st.start_epoch_secs, Some(1760410200.0));

        // Session stops
        st.apply_snapshot(&serde_json::json!({
            "session_status": "STOPPED",
            "session_timing": {
                "started_at": "2026-10-13T09:00:00+05:30",
                "stopped_at": "2026-10-13T09:30:00+05:30",
                "duration": "Running for: 00:30:00",
                "start_epoch": 1760410200.0_f64
            }
        }));
        assert!(st.start_epoch_secs.is_none());

        // Backend restarts with new epoch — new epoch takes effect
        st.apply_snapshot(&serde_json::json!({
            "session_status": "RUNNING",
            "session_timing": {
                "started_at": "2026-10-13T10:25:33+05:30",
                "start_epoch": 1760415933.0_f64
            }
        }));
        assert_eq!(st.start_epoch_secs, Some(1760415933.0));
    }

    #[test]
    fn test_broker_label_configured_fyers() {
        let mut st = LiveState::default();
        st.broker.name = "FYERS".into();
        st.broker.status = "CONNECTED".into();
        st.broker.connected = Some(true);
        st.broker.account_id = "VA1234".into();
        let view = project(&st);
        assert_eq!(view.bar.broker_label, "FYERS");
        assert_eq!(view.bar.broker_tone, 1);
        assert_eq!(view.bar.conn_label, "● Connected · ACC: VA1234");
        assert_eq!(view.bar.conn_tone, 1);
    }

    #[test]
    fn test_broker_label_empty_never_fakes_fyers() {
        let mut st = LiveState::default();
        st.broker.name = "".into();
        let view = project(&st);
        assert_eq!(view.bar.broker_label, "NOT CONFIGURED");
        assert_eq!(view.bar.broker_tone, 0);
        assert_ne!(view.bar.broker_label, "FYERS");
    }

    #[test]
    fn test_broker_label_disconnected_states() {
        // 1. Configured broker that is disconnected
        let mut st = LiveState::default();
        st.broker.name = "FYERS".into();
        st.broker.connected = Some(false);
        st.broker.status = "DISCONNECTED".into();
        let view = project(&st);
        assert_eq!(view.bar.broker_label, "FYERS");
        assert_eq!(view.bar.broker_tone, 3);
        assert_eq!(view.bar.conn_label, "○ Disconnected");
        assert_eq!(view.bar.conn_tone, 3);

        // 2. Unconfigured broker marked disconnected
        let mut st2 = LiveState::default();
        st2.broker.name = "".into();
        st2.broker.status = "DISCONNECTED".into();
        let view2 = project(&st2);
        assert_eq!(view2.bar.broker_label, "NOT CONFIGURED");
        assert_eq!(view2.bar.broker_tone, 0);
        assert_eq!(view2.bar.conn_label, "○ Disconnected");
        assert_eq!(view2.bar.conn_tone, 3);
        assert_ne!(view2.bar.broker_label, "FYERS");
    }

    #[test]
    fn test_broker_label_unknown_state_honest() {
        let st = LiveState::default();
        let view = project(&st);
        assert_eq!(view.bar.broker_label, "NOT CONFIGURED");
        assert_eq!(view.bar.broker_tone, 0);
        assert_eq!(view.bar.conn_label, "Connection: N/A");
        assert_eq!(view.bar.conn_tone, 0);
        assert_ne!(view.bar.broker_label, "FYERS");
    }

    #[test]
    fn test_clock_is_not_hardcoded_and_updates() {
        let mut st = LiveState::default();
        // 1. Without test_clock override, returns dynamic current IST time
        let view1 = project(&st);
        assert_ne!(view1.footer.clock, "09:47:12 IST");
        assert!(view1.footer.clock.ends_with(" IST"));
        assert_eq!(view1.footer.clock.len(), 12); // "HH:MM:SS IST"

        // 2. With explicit clock override, returns exact value
        st.test_clock = Some("14:30:00 IST".into());
        let view2 = project(&st);
        assert_eq!(view2.footer.clock, "14:30:00 IST");
    }

    #[test]
    fn test_current_ist_clock_formatting() {
        // Unix epoch 0 = 1970-01-01 00:00:00 UTC = 05:30:00 IST
        let time0 = std::time::UNIX_EPOCH;
        assert_eq!(format_ist_clock_from_system_time(time0), "05:30:00 IST");

        // 10:00:00 UTC = 15:30:00 IST
        let time_10utc = std::time::UNIX_EPOCH + std::time::Duration::from_secs(36000);
        assert_eq!(
            format_ist_clock_from_system_time(time_10utc),
            "15:30:00 IST"
        );

        // Real clock format
        let clk = current_ist_clock();
        assert!(clk.ends_with(" IST"));
        assert_eq!(clk.len(), 12);
    }

    #[test]
    fn test_snapshot_timestamp_formatting_and_lifecycle() {
        // 1. Missing timestamp: empty, never invented
        assert_eq!(format_snapshot_time(""), "");
        assert_eq!(format_snapshot_time("   "), "");

        // 2. Malformed timestamp: empty, never invented
        assert_eq!(format_snapshot_time("not-a-timestamp"), "");
        assert_eq!(format_snapshot_time("2026/99/99"), "");

        // 3. Valid ISO timestamp with IST offset
        assert_eq!(
            format_snapshot_time("2026-10-13T10:25:33+05:30"),
            "10:25:33 IST"
        );

        // 4. Valid ISO timestamp with UTC Z offset (+5:30)
        assert_eq!(format_snapshot_time("2026-10-18T03:57:15Z"), "09:27:15 IST");

        // 5. Bare HH:MM:SS format
        assert_eq!(format_snapshot_time("12:14:25"), "12:14:25 IST");

        // 6. State snapshot time projection in FooterView
        let mut st = LiveState::default();
        let view_initial = project(&st);
        assert_eq!(view_initial.footer.snapshot_time, ""); // Empty initially

        // Apply snapshot with valid as_of
        st.apply_snapshot(&serde_json::json!({
            "as_of": "2026-10-23T15:30:00Z"
        }));
        let view_updated = project(&st);
        assert_eq!(view_updated.footer.snapshot_time, "21:00:00 IST");

        // Apply new snapshot with new as_of
        st.apply_snapshot(&serde_json::json!({
            "as_of": "2026-10-23T15:45:00Z"
        }));
        let view_updated2 = project(&st);
        assert_eq!(view_updated2.footer.snapshot_time, "21:15:00 IST");
    }

    #[test]
    fn test_server_code_status_projection() {
        let mut st = LiveState::default();
        assert_eq!(st.server_code_status, "SERVER CODE: UNKNOWN");
        let view_default = project(&st);
        assert_eq!(
            view_default.footer.server_code_status,
            "SERVER CODE: UNKNOWN"
        );

        // 0. Snapshot with server_code section stating CHECKING
        st.apply_snapshot(&serde_json::json!({
            "server_code": {
                "status": "SERVER CODE: CHECKING",
                "state": "CHECKING",
            }
        }));
        assert_eq!(st.server_code_status, "SERVER CODE: CHECKING");
        let view_checking = project(&st);
        assert_eq!(
            view_checking.footer.server_code_status,
            "SERVER CODE: CHECKING"
        );

        // 1. Snapshot with server_code section stating UPDATED
        st.apply_snapshot(&serde_json::json!({
            "server_code": {
                "status": "SERVER CODE: UPDATED",
                "updated": true,
            }
        }));
        assert_eq!(st.server_code_status, "SERVER CODE: UPDATED");
        let view_updated = project(&st);
        assert_eq!(
            view_updated.footer.server_code_status,
            "SERVER CODE: UPDATED"
        );

        // 2. Snapshot with server_code section stating NOT UPDATED
        st.apply_snapshot(&serde_json::json!({
            "server_code": {
                "status": "SERVER CODE: NOT UPDATED",
                "updated": false,
            }
        }));
        assert_eq!(st.server_code_status, "SERVER CODE: NOT UPDATED");
        let view_not_updated = project(&st);
        assert_eq!(
            view_not_updated.footer.server_code_status,
            "SERVER CODE: NOT UPDATED"
        );
    }

    #[test]
    fn test_market_closed_websocket_and_market_data_projection() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "websocket": {
                "status": "MARKET CLOSED",
                "latency_ms": 32.5,
                "subscribed_symbols": 22
            },
            "market_data": {
                "status": "MARKET CLOSED",
                "exchange": "NSE",
                "timeframe": "1m"
            }
        }));
        let view = project(&st);
        assert_eq!(view.ws.status, "MARKET CLOSED");
        assert_eq!(view.ws.tone, 0);
        assert_eq!(view.md.status, "MARKET CLOSED");
        assert_eq!(view.md.tone, 0);
    }

    #[test]
    fn test_finding_1_false_risk_validated_eliminated_when_data_missing_or_invalid() {
        let mut st = LiveState::default();
        st.capital.broker_capital = Some(100_000.0);
        st.capital.source = "broker".into();
        st.selected_symbol = "NSE:INFY-EQ".into();

        // 1. Missing entry and stop price -> risk must not validate
        st.watchlist_rows = vec![WatchlistStockRow {
            symbol: "NSE:INFY-EQ".into(),
            clean_symbol: "INFY".into(),
            ltp: Some(1500.0),
            change_pct: Some(0.5),
            ref_high: None,
            ref_low: None,
            break_low: None,
            entry_price: None,
            stop_price: None,
            risk_per_share: None,
            qty: None,
            planned_risk: None,
            risk_util: None,
            position: "FLAT".into(),
            status: "WAITING".into(),
            signal: "--".into(),
            order: None,
            pnl: None,
            last_update: "10:00:00".into(),
            tick_trigger: 0,
        }];

        let view = project(&st);
        assert!(
            !view.selected_stock.risk_validated,
            "Missing levels must not validate risk"
        );
        assert!(
            view.selected_stock
                .risk_banner_text
                .contains("[✕] RISK NOT VALIDATED"),
            "Banner must show RISK NOT VALIDATED: {}",
            view.selected_stock.risk_banner_text
        );

        // 2. Non-positive / zero qty or prices -> must not validate
        st.watchlist_rows[0].entry_price = Some(0.0);
        st.watchlist_rows[0].stop_price = Some(1400.0);
        st.watchlist_rows[0].qty = Some(0);
        let view_zero = project(&st);
        assert!(!view_zero.selected_stock.risk_validated);
        assert!(view_zero
            .selected_stock
            .risk_banner_text
            .contains("[✕] RISK NOT VALIDATED"));

        // 3. Valid levels and qty within limit -> risk validated
        st.watchlist_rows[0].entry_price = Some(1500.0);
        st.watchlist_rows[0].stop_price = Some(1490.0);
        st.watchlist_rows[0].qty = Some(10);
        st.watchlist_rows[0].planned_risk = Some(100.0);
        let view_valid = project(&st);
        assert!(view_valid.selected_stock.risk_validated);
        assert!(view_valid
            .selected_stock
            .risk_banner_text
            .contains("[✓] RISK VALIDATED"));
    }

    #[test]
    fn test_finding_2_start_safety_consults_blockers_and_never_optimistically_runs() {
        let mut st = LiveState::default();
        st.bridge_wired = true;
        st.host_mode = true;
        // Unconfigured state has blockers
        assert!(!st.can_start());
        st.start();
        assert_eq!(st.session, SessionStatus::Stopped);
        assert!(st.action_note.is_some());
        assert!(st.take_action().is_none());

        // When properly configured in PAPER mode, start sets Starting (never Running)
        let mut st_ready = start_ready_state();
        assert!(st_ready.can_start());
        st_ready.start();
        assert_eq!(
            st_ready.session,
            SessionStatus::Starting,
            "Must never optimistically set Running before backend confirmation"
        );
        let action: serde_json::Value =
            serde_json::from_str(&st_ready.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "start");
    }

    #[test]
    fn test_finding_3_strategy_deselection_clears_stale_data_and_dispatches_empty_setup() {
        let mut st = configured(LiveState::default());
        st.host_mode = true;
        st.selected_symbol = "NSE:RELIANCE-EQ".into();
        st.watchlist_rows = vec![WatchlistStockRow {
            symbol: "NSE:RELIANCE-EQ".into(),
            clean_symbol: "RELIANCE".into(),
            ltp: Some(2500.0),
            change_pct: None,
            ref_high: None,
            ref_low: None,
            break_low: None,
            entry_price: None,
            stop_price: None,
            risk_per_share: None,
            qty: None,
            planned_risk: None,
            risk_util: None,
            position: "".into(),
            status: "READY".into(),
            signal: "--".into(),
            order: None,
            pnl: None,
            last_update: "".into(),
            tick_trigger: 0,
        }];
        st.drain_actions();

        // Deselect strategy via combo text
        st.select_strategy_value("— Select Strategy —");
        assert!(st.strategy_index.is_none());
        assert!(st.selected_strategy().is_none());
        assert!(st.symbols.is_empty(), "Symbols must be cleared");
        assert!(
            st.watchlist_rows.is_empty(),
            "Watchlist rows must be cleared"
        );
        assert!(
            st.selected_symbol.is_empty(),
            "Selected symbol must be cleared"
        );

        // Verifies setup action with empty strategy was pushed
        let action: serde_json::Value = serde_json::from_str(&st.take_action().unwrap()).unwrap();
        assert_eq!(action["action"], "setup");
        assert_eq!(action["strategy_name"], "");
        assert_eq!(action["symbols"].as_array().unwrap().len(), 0);
    }

    #[test]
    fn test_finding_4_rejected_order_count_and_filter_consistency() {
        let mut st = LiveState::default();
        st.watchlist_rows = vec![
            WatchlistStockRow {
                symbol: "NSE:RELIANCE-EQ".into(),
                clean_symbol: "RELIANCE".into(),
                ltp: Some(2500.0),
                change_pct: None,
                ref_high: None,
                ref_low: None,
                break_low: None,
                entry_price: None,
                stop_price: None,
                risk_per_share: None,
                qty: None,
                planned_risk: None,
                risk_util: None,
                position: "".into(),
                status: "REJECTED".into(),
                signal: "--".into(),
                order: Some("REJECTED".into()),
                pnl: None,
                last_update: "".into(),
                tick_trigger: 0,
            },
            WatchlistStockRow {
                symbol: "NSE:TCS-EQ".into(),
                clean_symbol: "TCS".into(),
                ltp: Some(3500.0),
                change_pct: None,
                ref_high: None,
                ref_low: None,
                break_low: None,
                entry_price: None,
                stop_price: None,
                risk_per_share: None,
                qty: None,
                planned_risk: None,
                risk_util: None,
                position: "".into(),
                status: "WAITING".into(),
                signal: "--".into(),
                order: None,
                pnl: None,
                last_update: "".into(),
                tick_trigger: 0,
            },
        ];

        let view = project(&st);
        assert_eq!(view.filter_chips[8], "REJECTED (1)");

        // Selecting chip 8 (REJECTED) filters strictly to the rejected row
        st.set_filter_chip(8);
        let filtered_view = project(&st);
        assert_eq!(filtered_view.watchlist.len(), 1);
        assert_eq!(filtered_view.watchlist[0].symbol, "RELIANCE");
        assert_eq!(filtered_view.watchlist[0].order, "REJECTED");
    }

    #[test]
    fn test_finding_5_empty_watchlist_displays_empty_guidance_and_not_validated_banner() {
        let mut st = LiveState::default();
        st.capital.broker_capital = Some(50_000.0);
        st.watchlist_rows.clear();
        st.selected_symbol.clear();

        let view = project(&st);
        assert_eq!(view.watchlist.len(), 0);
        assert_eq!(view.selected_stock.symbol, "NO STOCK SELECTED");
        assert!(!view.selected_stock.risk_validated);
        assert!(view
            .selected_stock
            .risk_banner_text
            .contains("[—] RISK NOT VALIDATED"));
    }

    #[test]
    fn test_finding_6_selected_row_and_inspector_consistency_across_filters() {
        let mut st = LiveState::default();
        st.selected_symbol = "NSE:TCS-EQ".into();
        st.watchlist_rows = vec![
            WatchlistStockRow {
                symbol: "NSE:INFY-EQ".into(),
                clean_symbol: "INFY".into(),
                ltp: Some(1500.0),
                change_pct: None,
                ref_high: None,
                ref_low: None,
                break_low: None,
                entry_price: None,
                stop_price: None,
                risk_per_share: None,
                qty: None,
                planned_risk: None,
                risk_util: None,
                position: "".into(),
                status: "WAITING".into(),
                signal: "--".into(),
                order: None,
                pnl: None,
                last_update: "".into(),
                tick_trigger: 0,
            },
            WatchlistStockRow {
                symbol: "NSE:TCS-EQ".into(),
                clean_symbol: "TCS".into(),
                ltp: Some(3500.0),
                change_pct: None,
                ref_high: None,
                ref_low: None,
                break_low: None,
                entry_price: None,
                stop_price: None,
                risk_per_share: None,
                qty: None,
                planned_risk: None,
                risk_util: None,
                position: "".into(),
                status: "WAITING".into(),
                signal: "--".into(),
                order: None,
                pnl: None,
                last_update: "".into(),
                tick_trigger: 0,
            },
        ];

        // 1. Initial: TCS is selected in table and inspector
        let view = project(&st);
        assert_eq!(view.selected_stock.symbol, "TCS · NSE EQUITY");
        assert!(!view.watchlist[0].selected);
        assert!(view.watchlist[1].selected);

        // 2. Search filters out TCS: inspector clears to empty state and table has no selection
        st.set_watchlist_search("INFY");
        let search_view = project(&st);
        assert_eq!(search_view.watchlist.len(), 1);
        assert_eq!(search_view.watchlist[0].symbol, "INFY");
        assert!(!search_view.watchlist[0].selected);
        assert_eq!(search_view.selected_stock.symbol, "NO STOCK SELECTED");

        // 3. Invalid selected_symbol does NOT silently select the first stock
        st.set_watchlist_search("");
        st.selected_symbol = "NSE:NONEXISTENT-EQ".into();
        let invalid_view = project(&st);
        assert_eq!(invalid_view.selected_stock.symbol, "NO STOCK SELECTED");
        assert!(!invalid_view.watchlist[0].selected);
        assert!(!invalid_view.watchlist[1].selected);
    }

    #[test]
    fn test_finding_7_exchange_and_instrument_type_label_derivation() {
        let st = LiveState::default();
        assert_eq!(derive_exchange_label("NSE:SBIN-EQ", &st), "NSE EQUITY");
        assert_eq!(derive_exchange_label("BSE:TCS", &st), "BSE EQUITY");
        assert_eq!(derive_exchange_label("MCX:CRUDEOIL", &st), "MCX COMMODITY");
        assert_eq!(
            derive_exchange_label("NFO:NIFTY24OCTFUT", &st),
            "NFO DERIVATIVE"
        );
        assert_eq!(derive_exchange_label("CDS:USDINR", &st), "CDS CURRENCY");
    }

    #[test]
    fn test_finding_10_authoritative_order_counts_and_partial_snapshot_fallback() {
        let mut st = LiveState::default();
        st.orders = vec![
            OrderRow {
                order_id: "ORD-1".into(),
                strategy: "OBR".into(),
                symbol: "RELIANCE".into(),
                side: "BUY".into(),
                quantity: "10".into(),
                order_type: "MARKET".into(),
                price: "2500".into(),
                status: "FILLED".into(),
                time: "09:30:00".into(),
                broker: "FYERS".into(),
                reason: "".into(),
                filled_qty: "10".into(),
                history: vec!["CREATED".into(), "FILLED".into()],
                ..Default::default()
            },
            OrderRow {
                order_id: "ORD-2".into(),
                strategy: "OBR".into(),
                symbol: "TCS".into(),
                side: "SELL".into(),
                quantity: "5".into(),
                order_type: "LIMIT".into(),
                price: "3500".into(),
                status: "REJECTED".into(),
                time: "09:35:00".into(),
                broker: "FYERS".into(),
                reason: "Insufficient funds".into(),
                filled_qty: "0".into(),
                history: vec!["CREATED".into(), "REJECTED".into()],
                ..Default::default()
            },
            OrderRow {
                order_id: "ORD-3".into(),
                strategy: "OBR".into(),
                symbol: "INFY".into(),
                side: "BUY".into(),
                quantity: "15".into(),
                order_type: "LIMIT".into(),
                price: "1500".into(),
                status: "WORKING".into(),
                time: "09:40:00".into(),
                broker: "FYERS".into(),
                reason: "".into(),
                filled_qty: "0".into(),
                history: vec!["CREATED".into(), "SUBMITTED".into()],
                ..Default::default()
            },
        ];

        let view = project(&st);
        assert_eq!(view.active_strat.orders_today, "3 sent (1 filled)");
        assert_eq!(
            view.active_strat.orders_detail,
            "3 submitted · 1 filled · 1 rejected · 1 pending"
        );
    }

    #[test]
    fn test_human_first_orders_are_bucketed_and_explained() {
        let mut st = LiveState::default();
        let snapshot = serde_json::json!({
            "today_session_date": "2026-11-24",
            "orders": [
                {
                    "order_id": "cid-1", "broker_order_id": "26112000204443",
                    "symbol": "NSE:NOCIL", "side": "SELL", "quantity": 1,
                    "type": "LIMIT", "price": 136.35, "limit_price": 136.35,
                    "intent_id": "intent-1", "status": "FILLED",
                    "session_date": "2026-11-24", "time": "09:48:01",
                    "updated_at": "09:48:05", "broker": "fyers", "reason": "",
                    "filled_qty": 1, "remaining_qty": 0,
                    "history": ["CREATED", "SUBMITTED", "ACKNOWLEDGED", "FILLED"],
                    "timeline": [
                        {"state": "CREATED", "time": "09:48:01"},
                        {"state": "SUBMITTED", "time": "09:48:02"},
                        {"state": "ACKNOWLEDGED", "time": "09:48:03"},
                        {"state": "FILLED", "time": "09:48:05"}
                    ]
                },
                {
                    "order_id": "cid-2", "broker_order_id": "",
                    "symbol": "NSE:IFCI", "side": "SELL", "quantity": 1,
                    "type": "MARKET", "price": 0, "status": "REJECTED",
                    "session_date": "2026-11-24", "time": "09:50:00",
                    "reason": "order submission failed: orderTag: Only alphanumeric characters allowed (HTTP 400)",
                    "filled_qty": 0, "remaining_qty": 1,
                    "history": ["CREATED", "REJECTED"]
                },
                {
                    "order_id": "cid-3", "broker_order_id": "26111900238038",
                    "symbol": "NSE:SAGILITY", "side": "SELL", "quantity": 1,
                    "type": "LIMIT", "price": 0, "status": "CANCELLED",
                    "session_date": "2026-11-20", "time": "10:15:00",
                    "reason": "venue cancel", "filled_qty": 0,
                    "remaining_qty": 1, "history": ["CREATED", "CANCELLED"]
                }
            ]
        });
        st.apply_snapshot(&snapshot);
        assert_eq!(st.today_session_date, "2026-11-24");

        let view = project(&st);
        assert_eq!(view.orders_today_count, "2");
        assert_eq!(view.orders_attention_count, "1");
        assert_eq!(view.orders_history_count, "1");
        assert_eq!(view.open_positions_count, "0");
        assert_eq!(
            view.orders_summary,
            "1 completed · 0 pending · 1 rejected · 0 cancelled"
        );

        let completed = view
            .orders_today_rows
            .iter()
            .find(|o| o.symbol == "NSE:NOCIL")
            .expect("completed order");
        assert_eq!(completed.symbol, "NSE:NOCIL");
        assert_eq!(completed.plain_status, "Completed");
        assert_eq!(completed.plain_detail, "Executed at ₹136.35");
        assert_eq!(completed.record_time, "2026-11-24 09:48:01 IST");
        assert_eq!(completed.status_tone, 1);
        assert_eq!(completed.timeline.len(), 4);
        assert!(completed
            .details
            .iter()
            .any(|d| d == "Backend status: FILLED"));
        assert!(completed
            .details
            .iter()
            .any(|d| d == "Exchange acknowledgement: 09:48:03 — ACKNOWLEDGED"));

        let rejected = view
            .orders_attention_rows
            .iter()
            .find(|o| o.symbol == "NSE:IFCI")
            .expect("rejected order");
        assert_eq!(rejected.symbol, "NSE:IFCI");
        assert_eq!(rejected.plain_status, "Rejected — Not executed");
        assert_eq!(
            rejected.plain_detail,
            "FYERS did not accept the order because the order tag contained invalid characters."
        );
        assert_eq!(rejected.status_tone, 3);
        assert_eq!(rejected.record_time, "2026-11-24 09:50:00 IST");

        let historical = view
            .orders_history_rows
            .iter()
            .find(|o| o.symbol == "NSE:SAGILITY")
            .expect("historical order");
        assert_eq!(historical.symbol, "NSE:SAGILITY");
        assert_eq!(historical.plain_status, "Cancelled");
        assert_eq!(historical.status_tone, 3);
        assert!(historical
            .plain_detail
            .contains("Not confirmed from available data"));
    }

    #[test]
    fn test_missing_timestamps_are_not_invented() {
        let mut st = LiveState::default();
        st.apply_snapshot(&serde_json::json!({
            "orders": [{
                "order_id": "cid-legacy", "symbol": "NSE:OLD", "side": "SELL",
                "status": "UNKNOWN", "time": "", "session_date": ""
            }]
        }));
        let view = project(&st);
        assert_eq!(view.orders[0].record_time, "Not available");
        assert_eq!(
            view.orders[0].plain_status,
            "Needs review — outcome unknown"
        );
        assert!(view.orders[0].timeline.is_empty());
        assert_eq!(view.orders_attention_count, "1");
    }

    #[test]
    fn test_order_status_tones_cover_the_real_vocabulary() {
        assert_eq!(order_status_tone("PARTIALLY_FILLED"), 2);
        assert_eq!(order_status_tone("CANCELLED"), 3);
        assert_eq!(order_status_tone("SUBMITTED"), 2);
        assert_eq!(order_status_tone("UNKNOWN"), 3);
        assert_eq!(order_status_tone("FILLED"), 1);
    }
    #[test]
    fn test_tick_flash_triggers_and_change_pct_coloring() {
        let mut st = LiveState::default();

        // 1. Initial snapshot with RELIANCE at 2500.0, change +1.50%
        let snap1 = serde_json::json!({
            "quotes": [
                {
                    "symbol": "NSE:RELIANCE-EQ",
                    "clean_symbol": "RELIANCE",
                    "ltp": 2500.0,
                    "change_pct": 1.5,
                    "status": "READY"
                }
            ]
        });
        st.apply_snapshot(&snap1);
        assert_eq!(st.watchlist_rows.len(), 1);
        assert_eq!(
            st.watchlist_rows[0].tick_trigger, 0,
            "First tick has no baseline, so trigger is 0"
        );
        let v1 = project(&st);
        assert_eq!(v1.watchlist[0].ltp, "2500.00");
        assert_eq!(v1.watchlist[0].change, "+1.50%");
        assert_eq!(
            v1.watchlist[0].change_tone, 1,
            "Positive change must tone green (1)"
        );
        assert_eq!(v1.watchlist[0].tick_trigger, 0);

        // 2. Up tick: price rises to 2505.0 (+1.70%)
        let snap2 = serde_json::json!({
            "quotes": [
                {
                    "symbol": "NSE:RELIANCE-EQ",
                    "clean_symbol": "RELIANCE",
                    "ltp": 2505.0,
                    "change_pct": 1.7,
                    "status": "READY"
                }
            ]
        });
        st.apply_snapshot(&snap2);
        assert!(
            st.watchlist_rows[0].tick_trigger > 0,
            "Up tick must have positive tick_trigger for green flash"
        );
        let trig2 = st.watchlist_rows[0].tick_trigger;
        let v2 = project(&st);
        assert_eq!(v2.watchlist[0].ltp, "2505.00");
        assert_eq!(v2.watchlist[0].change, "+1.70%");
        assert_eq!(
            v2.watchlist[0].change_tone, 1,
            "Positive change must tone green (1)"
        );
        assert_eq!(v2.watchlist[0].tick_trigger, trig2);

        // 3. Consecutive up tick: price rises to 2510.0
        let snap3 = serde_json::json!({
            "quotes": [
                {
                    "symbol": "NSE:RELIANCE-EQ",
                    "clean_symbol": "RELIANCE",
                    "ltp": 2510.0,
                    "change_pct": 1.9,
                    "status": "READY"
                }
            ]
        });
        st.apply_snapshot(&snap3);
        assert!(st.watchlist_rows[0].tick_trigger > 0);
        assert_ne!(
            st.watchlist_rows[0].tick_trigger, trig2,
            "Consecutive up tick must change value so Slint changed callback fires"
        );
        let _trig3 = st.watchlist_rows[0].tick_trigger;

        // 4. Down tick: price drops to 2490.0 (-0.20%)
        let snap4 = serde_json::json!({
            "quotes": [
                {
                    "symbol": "NSE:RELIANCE-EQ",
                    "clean_symbol": "RELIANCE",
                    "ltp": 2490.0,
                    "change_pct": -0.2,
                    "status": "READY"
                }
            ]
        });
        st.apply_snapshot(&snap4);
        assert!(
            st.watchlist_rows[0].tick_trigger < 0,
            "Down tick must have negative tick_trigger for red flash"
        );
        let trig4 = st.watchlist_rows[0].tick_trigger;
        let v4 = project(&st);
        assert_eq!(v4.watchlist[0].ltp, "2490.00");
        assert_eq!(v4.watchlist[0].change, "-0.20%");
        assert_eq!(
            v4.watchlist[0].change_tone, 3,
            "Negative change must tone red (3)"
        );
        assert_eq!(v4.watchlist[0].tick_trigger, trig4);

        // 5. Consecutive down tick: price drops to 2485.0
        let snap5 = serde_json::json!({
            "quotes": [
                {
                    "symbol": "NSE:RELIANCE-EQ",
                    "clean_symbol": "RELIANCE",
                    "ltp": 2485.0,
                    "change_pct": -0.4,
                    "status": "READY"
                }
            ]
        });
        st.apply_snapshot(&snap5);
        assert!(st.watchlist_rows[0].tick_trigger < 0);
        assert_ne!(
            st.watchlist_rows[0].tick_trigger, trig4,
            "Consecutive down tick must change value so Slint changed callback fires"
        );

        // 6. Flat tick: price unchanged at 2485.0
        let snap6 = serde_json::json!({
            "quotes": [
                {
                    "symbol": "NSE:RELIANCE-EQ",
                    "clean_symbol": "RELIANCE",
                    "ltp": 2485.0,
                    "change_pct": -0.4,
                    "status": "READY"
                }
            ]
        });
        st.apply_snapshot(&snap6);
        assert_eq!(
            st.watchlist_rows[0].tick_trigger, 0,
            "Unchanged price must produce 0 tick_trigger"
        );
    }

    #[test]
    fn stale_snapshot_marks_status_stale_fails_controls_closed_and_preserves_data() {
        let mut st = LiveState::default();
        st.host_mode = true;
        st.bridge_wired = true;
        st.remote_commands_allowed = true;
        st.mode = ExecMode::Live;
        st.live_confirmed = true;
        st.session = SessionStatus::Running;
        st.gateway.connected = true;
        st.gateway.status = "CONNECTED".to_string();
        st.broker.connected = Some(true);
        st.broker.name = "FYERS".to_string();
        st.broker.status = "CONNECTED".to_string();
        st.snapshot_time = "2026-11-25T10:00:00Z".to_string();
        st.positions.push(PositionRow {
            symbol: "NSE:KAYNES".into(),
            side: "SELL".into(),
            quantity: "5".into(),
            entry: "4500.0".into(),
            current: "4480.0".into(),
            pnl: "+100.00".into(),
            status: "OPEN".into(),
            pnl_pct: Some(0.44),
        });
        let fresh = project(&st);
        assert!(fresh.active_strat.engine_running);
        assert_eq!(fresh.setup.session_label, "● RUNNING");
        assert!(fresh.setup.confirmed_live);
        assert_eq!(fresh.gateway.status, "CONNECTED");

        st.snapshot_stale = true;
        st.snapshot_stale_reason = "heartbeat aged 25s".to_string();
        let stale_view = project(&st);
        assert_eq!(stale_view.positions.len(), 1, "last-known data preserved");
        assert!(!stale_view.active_strat.engine_running);
        assert!(stale_view.active_strat.status.contains("STALE"));
        assert!(stale_view.setup.session_label.contains("STALE"));
        assert!(!stale_view.setup.confirmed_live);
        assert!(!stale_view.setup.can_start);
        assert_eq!(stale_view.gateway.status, "STALE");
        assert_eq!(stale_view.gateway.tone, 2);
        assert!(stale_view.footer.snapshot_time.ends_with("(STALE)"));
        assert!(stale_view.bar.conn_label.contains("STALE"));
        assert!(stale_view.bar.note.contains("STALE SNAPSHOT"));
    }

    #[test]
    fn unreconciled_commands_block_new_starts_until_cleared() {
        let mut st = LiveState::default();
        st.host_mode = true;
        st.bridge_wired = true;
        st.remote_commands_allowed = true;
        st.session = SessionStatus::Stopped;
        st.gateway.connected = true;
        st.gateway.status = "CONNECTED".to_string();
        st.unreconciled_commands = vec!["start".to_string()];

        assert!(!st.can_start());
        assert!(!st.start_clickable());
        let view = project(&st);
        assert!(view.bar.note.contains("UNKNOWN"));

        st.unreconciled_commands.clear();
        assert!(st.start_clickable());
    }

    #[test]
    fn daily_auto_start_debounce_and_cancelled_vs_rejected_orders_p5_p10() {
        let mut st = LiveState::default();
        st.host_mode = true;
        st.toggle_daily_auto_start();
        st.toggle_daily_auto_start();
        st.toggle_daily_auto_start();
        assert_eq!(
            st.host_actions.len(),
            1,
            "Rapid auto-toggle presses while inflight must emit at most one command"
        );

        let snap = serde_json::json!({
            "today_session_date": "2026-12-16",
            "daily_auto_start": {"preference_enabled": true, "state": "blocked"},
            "orders_submitted": 41,
            "orders_filled": 31,
            "orders_rejected": 3,
            "orders_cancelled": 7,
            "orders_pending": 0,
            "orders_today_count": 0,
            "fills_today_count": 0,
            "orders_session_scope": "All sessions (cumulative)"
        });
        st.apply_snapshot(&snap);
        assert_eq!(st.daily_auto_status, 3);
        let view = project(&st);
        assert_eq!(
            view.active_strat.orders_today,
            "0 today (0 fills) · 41 all-session (31 filled)"
        );
        assert_eq!(
            view.active_strat.orders_detail,
            "41 submitted · 31 filled · 3 rejected · 0 pending · 7 cancelled"
        );

        // Snapshot confirmed -> debounce cleared, next toggle sends cleanly.
        st.toggle_daily_auto_start();
        assert_eq!(st.host_actions.len(), 2);
    }
}
