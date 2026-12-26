//! Strategy Lab native view-model — pure, headless-testable UI state
//! (AI_ENTRY.md §1: Rust owns view-model + interaction state; Slint renders
//! bound properties only).
//!
//! This is the presentation-side model of the Strategy Lab workstation. It
//! never computes financial results: every value arrives via
//! [`LabState::apply_result`] from the engine (Python strategy/backtest
//! engines remain the sole authorities). With no result the model renders an
//! honest READY state — it never fabricates numbers.
//!
//! State-consistency invariants (the bugs this surface must never regress):
//! - selecting a library row updates the workspace header in the same
//!   projection pass — "No strategy" is shown only when truly none selected;
//! - config changes are fingerprint-compared to the last run and surfaced as
//!   a compact OUTDATED notice — stale results never appear as current.

use std::collections::HashMap;

use crate::trade_forensic::{
    self, ForensicBar, ForensicLruCache, ForensicOverlayPayload, ForensicSliceKey, PriceLevel,
    StaleRequestGuard, TradeForensicInput, TradeForensicView, DEFAULT_POST_BARS, DEFAULT_PRE_BARS,
};
use vayren_core::backtest_validation as validation;
use vayren_core::lab_coverage::{self, CoverageFacts, CoverageInput};
use vayren_core::market::timeframe_seconds;

/// Live execution facts for an in-flight run.
///
/// Every field is a MEASURED value pushed by the backend after real work
/// finished. There is no local ticker and no interpolation: if the backend
/// stops sending, the numbers freeze exactly where they were, which is what
/// lets the UI tell "slow" apart from "stuck".
#[derive(Debug, Clone, PartialEq, Default)]
pub struct RunProgress {
    pub active: bool,
    /// `starting | data | calculate | trades | aggregate | done | failed | cancelled`
    pub stage: String,
    pub stage_pct: f32,
    pub total: i32,
    pub completed: i32,
    pub failed: Vec<String>,
    pub skipped: Vec<String>,
    pub remaining: i32,
    pub pct: f32,
    /// `(done, total)` for the stage actually on screen — the load stage
    /// counts symbols READ, the run stage counts symbols RUN. The bar shows
    /// this pair, so it can never claim "0 / 527" while work is landing.
    pub done: i32,
    pub headline_total: i32,
    pub current: String,
    pub current_secs: f32,
    pub elapsed_secs: f32,
    /// `None` until enough samples exist — the UI shows a dash, never a guess.
    pub eta_secs: Option<f64>,
    pub mean_secs: Option<f64>,
    pub throughput: f32,
    pub trades: i32,
    pub bars: i64,
    pub net_pnl: f32,
    pub long_running: bool,
    pub quiet: bool,
    pub cancelled: bool,
}

impl RunProgress {
    /// Adopt a `lab_progress` payload. An unmeasurable field becomes `None`
    /// rather than a zero, so "we don't know yet" never reads as "0 seconds".
    ///
    /// COUNTS are read as integers (`as_i64`/`as_u64`), never via `as_f64`:
    /// a count of 16,777,217 or more loses precision through an f64, and a
    /// `null`/string field would arrive as `NaN` and then silently become `0`
    /// — "0 of 527 completed" for a run that had done work. Percentages and
    /// seconds stay f64 but a non-finite value is rejected to `0.0` rather
    /// than flowing into Slint as `NaN`.
    pub fn from_json(value: &serde_json::Value) -> Self {
        let num = |key: &str| value.get(key).and_then(|v| v.as_f64());
        let finite = |key: &str| num(key).filter(|v| v.is_finite()).unwrap_or(0.0);
        let count = |key: &str| -> i32 {
            // Accept a JSON integer directly; a float that is exactly integral
            // (some Python emitters stringify counts) is honoured too, but only
            // when it survives the range check without precision loss.
            match value.get(key) {
                Some(v) => v
                    .as_i64()
                    .or_else(|| v.as_u64().and_then(|u| i64::try_from(u).ok()))
                    .or_else(|| {
                        v.as_f64().and_then(|f| {
                            (f.is_finite()
                                && f.fract() == 0.0
                                && f >= i32::MIN as f64
                                && f <= i32::MAX as f64)
                                .then_some(f as i64)
                        })
                    })
                    .unwrap_or(0)
                    .clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                None => 0,
            }
        };
        let big_count = |key: &str| -> i64 {
            match value.get(key) {
                Some(v) => v
                    .as_i64()
                    .or_else(|| v.as_u64().and_then(|u| i64::try_from(u).ok()))
                    .or_else(|| {
                        v.as_f64().and_then(|f| {
                            (f.is_finite() && f.fract() == 0.0 && f.abs() <= i64::MAX as f64)
                                .then_some(f as i64)
                        })
                    })
                    .unwrap_or(0),
                None => 0,
            }
        };
        let optional_secs = |key: &str| -> Option<f64> { num(key).filter(|v| v.is_finite()) };
        let strings = |key: &str| -> Vec<String> {
            value
                .get(key)
                .and_then(|v| v.as_array())
                .map(|a| {
                    a.iter()
                        .filter_map(|s| s.as_str().map(str::to_string))
                        .collect()
                })
                .unwrap_or_default()
        };
        Self {
            active: true,
            stage: opt_str(value, "stage"),
            stage_pct: finite("stage_pct") as f32,
            total: count("total"),
            completed: count("completed"),
            failed: strings("failed"),
            skipped: strings("skipped"),
            remaining: count("remaining"),
            pct: finite("pct") as f32,
            done: count("done"),
            headline_total: {
                let direct = count("headline_total");
                if value.get("headline_total").is_some() {
                    direct
                } else {
                    count("total")
                }
            },
            current: opt_str(value, "current"),
            current_secs: finite("current_secs") as f32,
            elapsed_secs: finite("elapsed_secs") as f32,
            eta_secs: optional_secs("eta_secs"),
            mean_secs: optional_secs("mean_secs"),
            throughput: finite("throughput") as f32,
            trades: count("trades"),
            bars: big_count("bars"),
            net_pnl: finite("net_pnl") as f32,
            long_running: value
                .get("long_running")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
            quiet: value
                .get("quiet")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
            cancelled: value
                .get("cancelled")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
        }
    }
}

/// Direction mode — lives in the header ONLY (no floating indicators).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum LabMode {
    #[default]
    Long,
    Short,
    Compare,
}

impl LabMode {
    pub fn kind(self) -> i32 {
        match self {
            LabMode::Long => 0,
            LabMode::Short => 1,
            LabMode::Compare => 2,
        }
    }
    pub fn label(self) -> &'static str {
        match self {
            LabMode::Long => "BUY / LONG",
            LabMode::Short => "SELL / SHORT",
            LabMode::Compare => "COMPARE",
        }
    }
    pub fn from_kind(kind: i32) -> Self {
        match kind {
            1 => LabMode::Short,
            2 => LabMode::Compare,
            _ => LabMode::Long,
        }
    }
}

/// Authoritative backtest run lifecycle state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum RunState {
    #[default]
    Ready,
    Starting,
    Running,
    Finalizing,
    Cancelling,
    Complete,
    Cancelled,
    Failed,
}

impl RunState {
    /// True while a backtest owns the active job slot and may display live progress.
    pub fn is_active(self) -> bool {
        matches!(
            self,
            Self::Starting | Self::Running | Self::Finalizing | Self::Cancelling
        )
    }

    /// True once the backend has produced an authoritative terminal outcome.
    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Complete | Self::Cancelled | Self::Failed)
    }
}

/// Library filter chips.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum LibFilter {
    #[default]
    All,
    Favorites,
    Recent,
}

pub fn filter_kind(filter: LibFilter) -> i32 {
    match filter {
        LibFilter::All => 0,
        LibFilter::Favorites => 1,
        LibFilter::Recent => 2,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Tone {
    #[default]
    Muted,
    Neutral,
    Positive,
    Negative,
    Warning,
}

impl Tone {
    pub fn kind(self) -> i32 {
        match self {
            Tone::Muted => 0,
            Tone::Neutral => 1,
            Tone::Positive => 2,
            Tone::Negative => 3,
            Tone::Warning => 4,
        }
    }
    /// Map to the shared VCell tone convention (0 text, 1 pos, 2 warn, 3 neg).
    pub fn cell(self) -> i32 {
        match self {
            Tone::Positive => 1,
            Tone::Warning => 2,
            Tone::Negative => 3,
            _ => 0,
        }
    }
    /// Map to the shared VBadge tone vocabulary (0 muted, 1 ok, 2 warn,
    /// 3 bad, 4 accent).
    pub fn badge(self) -> i32 {
        match self {
            Tone::Muted | Tone::Neutral => 0,
            Tone::Positive => 1,
            Tone::Warning => 2,
            Tone::Negative => 3,
        }
    }
}

/// Strategy identity facts (from the library record — never invented).
#[derive(Debug, Clone, PartialEq)]
pub struct LabStrategy {
    pub name: String,
    pub description: String,
    pub tags: Vec<String>,
    pub version: String,
    pub modified: String,
    pub favorite: bool,
    /// Compact scope of the last completed backtest, e.g. "RELIANCE · 15m".
    pub last_backtest: String,
    /// Associated stock list for backtest selection (registered
    /// configured symbols, else a read-only snapshot of the saved
    /// per-strategy list). Empty = none configured — never invented.
    pub stocks: Vec<String>,
    /// Where `stocks` came from: "registered" | "live-snapshot" | "none".
    pub stock_source: String,
}

/// Backtest configuration as displayed in the terminal toolbar.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LabConfig {
    pub universe: String,
    pub timeframe: String,
    pub dates: String,
    pub capital: String,
}

impl LabConfig {
    pub fn fingerprint(&self) -> String {
        format!(
            "{}|{}|{}|{}",
            self.universe, self.timeframe, self.dates, self.capital
        )
    }
}

/// One KPI cell (label/value pre-formatted by the engine bridge).
#[derive(Debug, Clone, PartialEq)]
pub struct Kpi {
    pub label: String,
    pub value: String,
    pub tone: Tone,
    /// Net P&L carries the strongest visual weight in the band.
    pub emphasized: bool,
}

/// Normalized metrics for one unit mode (`% Normalized`, `Points (Pts)`, `R-Multiples`).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct UnitMetrics {
    pub net: Option<f64>,
    pub gross_profit: f64,
    pub gross_loss: f64,
    pub profit_factor: Option<f64>,
    pub exp_per_trade: Option<f64>,
    /// Positive magnitude (`0.0..=100.0` for `%`; `>= 0.0` for `pts` / `R`).
    pub max_dd: Option<f64>,
    /// Downsampled cumulative curve starting at `0.0` (max ~80 points).
    pub equity: Vec<f64>,
}

/// Complete normalized per-stock performance bundle (kept off `RankRow` so
/// legacy struct literals and virtual-scroll rows stay lean and intact).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StockMetrics {
    pub direction: String,
    pub wins: i32,
    pub losses: i32,
    pub total_trades: i32,
    pub win_rate: Option<f64>,
    pub curr_ls: i32,
    pub max_ls: i32,
    pub active_days: i32,
    pub no_trade_days: i32,
    pub total_tested_days: i32,
    pub sharpe_ratio: Option<f64>,
    pub has_r: bool,
    pub pct: UnitMetrics,
    pub pts: UnitMetrics,
    pub r: UnitMetrics,
}

impl StockMetrics {
    pub fn for_unit(&self, unit: i32) -> &UnitMetrics {
        match unit {
            1 => &self.pts,
            2 => &self.r,
            _ => &self.pct,
        }
    }
}

/// Projected Stock Inspector card view (`STOCK INSPECTOR — <SYMBOL>`).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StockInspectorView {
    pub open: bool,
    pub symbol: String,
    pub strategy_name: String,
    pub direction: String,
    pub direction_is_long: bool,
    pub profit: String,
    pub loss: String,
    pub wl: String,
    pub win_pct: String,
    pub pf: String,
    pub pf_tone: i32,
    pub exp: String,
    pub exp_tone: i32,
    pub curr_ls: String,
    pub max_ls: String,
    pub max_ls_tone: i32,
    pub meta_line: String,
    pub total_tested_days: String,
    pub equity_title: String,
    pub equity_path: String,
    pub equity_fill_path: String,
    pub equity_positive: bool,
    pub has_equity: bool,
}

/// Extra institutional columns carried on projected `LabRankRow` items.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct RankRowExt {
    pub wl: String,
    pub exp: String,
    pub exp_tone: i32,
    pub max_ls: String,
    pub tested_days: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct RankRow {
    pub rank: String,
    pub symbol: String,
    pub pnl: String,
    pub ret: String,
    pub trades: String,
    pub win: String,
    pub pf: String,
    pub dd: String,
    pub sharpe: String,
    pub pnl_tone: Tone,
    pub pf_tone: Tone,
    /// legacy dims rows with no valid result ("— = no valid result").
    pub unranked: bool,
    /// Raw sort keys in `RANK_HEADERS` metric order (net P&L, return %,
    /// trades, win %, profit factor, max DD, Sharpe) — the display strings
    /// cannot be compared honestly ("—" vs "+4.2%"), so the numbers are kept.
    pub sort: [f64; 7],
}

#[derive(Debug, Clone, PartialEq)]
pub struct TradeRow {
    pub no: String,
    /// Absolute index into the engine trade list (legacy blotter UserRole id —
    /// survives side filtering, unlike the visible row number).
    pub abs_index: i32,
    pub symbol: String,
    pub side: String,
    pub entry: String,
    pub entry_px: String,
    pub exit: String,
    pub exit_px: String,
    pub pnl: String,
    pub r: String,
    pub bars: String,
    pub reason: String,
    pub pnl_tone: Tone,
    pub selected: bool,
    /// Cached sort keys, in the blotter's sort order: entry time (minutes since
    /// epoch), P&L, R multiple, bars held. Stored so sorting and filtering are
    /// numeric and never touch the display strings (`spec §6/§7/§10`).
    pub sort: [f64; 4],
}

/// Which column the blotter sorts by (`spec §10`). Order is the UI dropdown
/// order and maps 1:1 onto `TradeRow::sort`.
pub const TRADE_SORT_FIELDS: [(&str, usize); 4] = [
    ("Entry time", 0),
    ("Net P&L", 1),
    ("R multiple", 2),
    ("Bars held", 3),
];
/// Sort by symbol is a string column, handled separately from the numeric keys.
pub const TRADE_SORT_SYMBOL: i32 = 4;
/// Sort by exit reason is a string column with chronological tie-breaking.
pub const TRADE_SORT_REASON: i32 = 5;
/// Blotter filters (`spec §26`): side and result, over the COMPLETE dataset.
pub const TRADE_SIDE_ALL: i32 = 0;
pub const TRADE_SIDE_LONG: i32 = 1;
pub const TRADE_SIDE_SHORT: i32 = 2;
pub const TRADE_RESULT_ALL: i32 = 0;
pub const TRADE_RESULT_WIN: i32 = 1;
pub const TRADE_RESULT_LOSS: i32 = 2;

/// One strategy parameter (spec label + bounds + current value).
/// `minimum`/`maximum` are display strings ("" = unbounded in the spec
/// payload); the backend remains the validation authority.
#[derive(Debug, Clone, PartialEq)]
pub struct ParamItem {
    pub key: String,
    pub label: String,
    pub value: String,
    pub minimum: String,
    pub maximum: String,
    pub decimals: i32,
}

/// Per-strategy socket cache entry: switching strategies preserves each
/// strategy's own results/params/code instead of showing the previous
/// strategy's numbers under the new name. Keyed by strategy name in
/// `LabState::strategy_cache`; `fingerprint` is the run_key the results
/// belong to (config + strategy + mode + params).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct CachedStrategyState {
    pub results: Option<LabResults>,
    pub results_buy: Option<LabResults>,
    pub results_sell: Option<LabResults>,
    pub fingerprint: String,
    pub params: Vec<ParamItem>,
    pub code: String,
    /// Starting capital frozen when these results landed — restored
    /// results keep their OWN run's capital, never the current draft's.
    pub run_capital: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct DetailMetric {
    pub label: String,
    pub value: String,
}

/// Selected-stock drill-down (the legacy detail panel's own rendered facts).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct DetailView {
    pub symbol: String,
    pub title: String,
    pub stats: String,
    pub caption: String,
    pub metrics: Vec<DetailMetric>,
    pub equity: Vec<(f32, f32)>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct BoardCell {
    pub symbol: String,
    pub value: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct BoardRow {
    pub label: String,
    pub kind: String,
    pub higher: Option<bool>,
    pub cells: Vec<BoardCell>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MatrixRow {
    pub key: String,
    pub buy: String,
    pub sell: String,
    /// 0 none, 1 BUY wins, 2 SELL wins (the backend's own highlight, read
    /// off its labels — never re-derived here).
    pub winner: i32,
}

/// COMPARE page (the hidden legacy compare view's fed facts, echoed verbatim
/// except the per-stock board, whose best-cell bold follows the board's own
/// unique-best rule on backend numbers).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct CompareView {
    pub banner_verdict: String,
    pub banner_reason: String,
    /// VBadge tone: BUY/LONG → accent, SELL/SHORT → bad, else muted.
    pub banner_tone: i32,
    pub trade_summary: String,
    pub stale_notice: String,
    pub board_scope: String,
    pub board_leader: String,
    pub matrix: Vec<MatrixRow>,
    pub board: Vec<BoardRow>,
    pub board_symbols: Vec<String>,
    pub board_trades: Vec<String>,
    pub ranking: Vec<RankRow>,
    /// Jointly normalized dual curves (shared scale, like the legacy view).
    pub equity_buy: Vec<(f32, f32)>,
    pub equity_sell: Vec<(f32, f32)>,
    pub drawdown_buy: Vec<(f32, f32)>,
    pub drawdown_sell: Vec<(f32, f32)>,
}

/// Engine-fed results for ONE configuration fingerprint.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LabResults {
    pub kpis: Vec<Kpi>,
    /// Signed net P&L exactly as the engine reported it (charges already
    /// applied exactly once by the engine). Numeric twin of the NET P&L KPI
    /// so ending capital is computed from a number, never parsed back out
    /// of a formatted label. `None` = engine did not report it.
    pub net_pnl: Option<f64>,
    /// Max drawdown magnitude in percent (e.g. 76.10 means −76.10%), the
    /// numeric twin behind the MAX DRAWDOWN KPI. `None` = unreported.
    pub max_drawdown_pct: Option<f64>,
    pub ranking: Vec<RankRow>,
    pub trades: Vec<TradeRow>,
    /// Chart points already in view coordinates (x: 0..1, y: 0..1) — the
    /// projection maps them; the model never invents curves.
    pub equity: Vec<(f32, f32)>,
    pub drawdown: Vec<(f32, f32)>,
    /// Raw equity value range (min, max) in ₹ before normalization — the
    /// chart's Y-axis tick labels. `None` = unreported (labels stay hidden).
    pub equity_y: Option<(f64, f64)>,
    /// Raw drawdown range (min, max) in signed percent before normalization.
    pub drawdown_y: Option<(f64, f64)>,
    /// Raw account-equity values in trade order (first = starting
    /// capital) for the chart's Equity / Cumulative P&L / Return % modes.
    /// Empty = legacy results without a raw series (normalized points
    /// are used as-is).
    pub equity_raw: Vec<f64>,
    pub risk_notes: Vec<String>,
    /// Strategy-agnostic raw trade metadata (full ISO timestamps, qty, optional
    /// SL/TARGET/REF overlay levels) keyed by `TradeRow::abs_index`. Kept off
    /// `TradeRow` so 50k-row blotter scrolling stays zero-bloat.
    pub forensic_meta: HashMap<i32, TradeForensicMeta>,
    /// Normalized multi-unit per-stock metrics keyed by uppercase symbol.
    pub stock_metrics: HashMap<String, StockMetrics>,
}

/// Optional raw execution metadata for one trade (populated from any strategy).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct TradeForensicMeta {
    pub entry_ts: String,
    pub exit_ts: String,
    pub entry_px: Option<f64>,
    pub exit_px: Option<f64>,
    pub pnl: Option<f64>,
    pub r_multiple: Option<f64>,
    pub bars_held: Option<i32>,
    pub qty: Option<f64>,
    pub overlay_levels: Vec<PriceLevel>,
}

/// Async read-only bar-slice request queued by `interaction_trade_pick`.
#[derive(Debug, Clone, PartialEq)]
pub struct TradeBarsRequest {
    pub request_id: u64,
    pub key: ForensicSliceKey,
    pub symbol: String,
    pub timeframe: String,
    pub entry_ts: String,
    pub exit_ts: String,
    pub strategy: String,
    pub mode: String,
    pub parameters: Vec<(String, f64)>,
    pub pre_bars: usize,
    pub post_bars: usize,
}

/// The single source of Strategy Lab presentation state.
/// Per-strategy stock-universe save status. Kept apart from code dirtiness:
/// saving code can never move a universe out of `Saved`, and vice versa.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum UniverseSaveState {
    /// Nothing saved or changed since the strategy was selected.
    #[default]
    Clean,
    /// Selection applied locally; backend has not confirmed yet.
    Pending,
    Saved,
    /// Backend refused or failed; the previously saved universe still stands.
    Error(String),
}

/// Load state of the selected strategy's persisted stock universe.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum SavedUniverseStatus {
    /// Never saved for this strategy (or no strategy selected).
    #[default]
    Missing,
    /// Saved with symbols.
    Ok,
    /// Saved as cleared: a valid, explicitly empty universe.
    Empty,
    /// The store could not be read; the row says so instead of guessing.
    Error,
}

/// Normalize symbol token for flexible matching (e.g. "NSE:RELIANCE" <-> "RELIANCE").
pub fn normalize_symbol_token(s: &str) -> String {
    let s = s.trim().to_uppercase();
    if let Some(rest) = s.strip_prefix("NSE:") {
        rest.to_string()
    } else {
        s
    }
}

/// Ensure symbol has canonical "NSE:" prefix when persisted.
pub fn normalize_to_canonical_nse(s: &str) -> String {
    let clean = s.trim().to_uppercase();
    if clean.is_empty() {
        clean
    } else if clean.starts_with("NSE:") {
        clean
    } else {
        format!("NSE:{clean}")
    }
}

/// Check if two symbol slices differ (order-insensitive, case-insensitive, prefix-normalized).
pub fn universes_differ(a: &[String], b: &[String]) -> bool {
    let mut norm_a: Vec<String> = a
        .iter()
        .map(|s| normalize_symbol_token(s))
        .filter(|s| !s.is_empty())
        .collect();
    let mut norm_b: Vec<String> = b
        .iter()
        .map(|s| normalize_symbol_token(s))
        .filter(|s| !s.is_empty())
        .collect();
    norm_a.sort();
    norm_a.dedup();
    norm_b.sort();
    norm_b.dedup();
    norm_a != norm_b
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct LabState {
    pub strategies: Vec<LabStrategy>,
    pub selected: Option<usize>,
    pub search: String,
    pub filter: LibFilter,
    pub mode: LabMode,
    pub config: LabConfig,
    pub run: RunState,
    /// Authoritative sequence id of the currently active (or most recently started) run.
    pub active_run_id: u64,
    /// Highest run id that has reached a terminal state (prevents late progress reopening UI).
    pub terminal_run_id: u64,
    /// Configuration key (`symbols|timeframe|start|end`) that `coverage` actually measured.
    pub coverage_fingerprint: String,
    /// Queued `(code_rev, code)` compile check awaiting backend `ValidateStrategy` dispatch.
    pub pending_compile_dispatch: Option<(u64, String)>,
    /// Fingerprint of the configuration the current results belong to.
    pub results_fingerprint: Option<String>,
    pub results: Option<LabResults>,
    /// True when a completed run exists whose config no longer matches.
    pub outdated: bool,
    pub tab: usize,
    /// Engine bridge present (false until the native bridge is wired — the
    /// RUN control stays honestly disabled).
    pub engine_wired: bool,
    /// User interactions recorded by the embedded view, awaiting the Python
    /// backend to apply them (selection, mode, tab, filter, run). The view
    /// applies them optimistically too, so the UI reacts instantly while the
    /// backend remains the single owner of business behavior.
    pub pending_actions: Vec<String>,
    /// How many backend intents were dropped because the queue was full.
    pub dropped_pending_actions: u64,
    /// Verdict pill facts from the backend interpretation layer (legacy parity:
    /// verdict + note + colour). Empty when nothing has been interpreted.
    pub verdict_label: String,
    pub verdict_note: String,
    /// VBadge tone for the verdict (0 muted, 1 ok, 2 warn, 3 bad).
    pub verdict_tone: i32,
    /// Batch progress line (e.g. "✓ 123 / 527 · 23%"); empty when idle.
    pub progress_label: String,
    /// Editor working copy + last backend echo (dirty = they differ, same as
    /// legacy's `_dirty` flag; snapshots adopt the echo, never local edits).
    pub code: String,
    pub synced_code: String,
    /// Starting capital recorded when the displayed run landed
    /// (`apply_result`), so ending capital for an old result can never be
    /// recomputed from the mutable draft capital. `None` until a run lands
    /// with a parseable capital.
    pub run_capital: Option<f64>,
    /// Monotonic editor-buffer revision, bumped on every accepted edit and
    /// reset. Async compile outcomes carry the revision they were issued
    /// for; a late outcome for an older revision is stale and dropped.
    pub code_rev: u64,
    /// Compile operation state for the editor status presenter. Pending is
    /// only visible while `compile_pending_rev == code_rev`.
    pub compile_pending: bool,
    pub compile_pending_rev: u64,
    pub compile_error: String,
    pub compile_error_rev: u64,
    /// Backend-owned parameter specs + current values.
    pub params: Vec<ParamItem>,
    /// Per-strategy socket cache (see `CachedStrategyState`).
    pub strategy_cache: std::collections::HashMap<String, CachedStrategyState>,
    /// Strategy that owns the current editor buffer; cleared on switch so
    /// one strategy's code can never be saved under another's name.
    pub code_owner: Option<String>,
    /// Raw editable config echoes (LineEdit bindings commit on Enter).
    pub cfg_universe_csv: String,
    pub timeframes: Vec<String>,
    pub timeframe_index: i32,
    pub cfg_dates_start: String,
    pub cfg_dates_end: String,
    /// Last manual-entry rejection ("Enter real dates as DD/MM/YYYY" /
    /// end-before-start), shown inline until the next valid date commit.
    pub dates_manual_error: String,
    pub cfg_capital: String,
    pub config_error: String,
    /// Active entry of the §02 date-range preset row (-1 = a custom range
    /// picked by hand). Derived in `project`, never stored: a stale index
    /// would light up a cell the committed range does not match.
    pub range_preset_idx: i32,
    /// Real store history bounds reported by the backend across ALL selected
    /// symbols with valid local bars (`union_start_date` / `union_end_date`).
    /// Calendar navigation and `MAX` use these union bounds so newer IPO
    /// stocks never discard older stocks' history. -1/0 = not reported yet.
    pub data_bounds_start_days: i32,
    pub data_bounds_end_days: i32,
    /// Strict common overlap bounds (`max(earliest)` ..= `min(latest)`) across
    /// selected symbols with valid local bars.
    pub common_bounds_start_days: i32,
    pub common_bounds_end_days: i32,
    /// Symbol(s) responsible for `common_bounds_start_days` (e.g. "KAYNES").
    pub limiting_start_symbol: String,
    pub has_common_overlap: bool,
    pub has_staggered_starts: bool,
    /// The symbol whose bar count the coverage probe actually read. The strip
    /// names it, because a bar count for one symbol must never be printed as a
    /// total for the whole selection.
    pub coverage_anchor: String,
    /// Measured data completeness (`lab_coverage` kernel facts). `None` until a
    /// probe actually measured something — the strip stays hidden then.
    pub coverage: Option<CoverageFacts>,
    /// Live execution facts for an in-flight run. Inactive outside a run.
    pub progress: RunProgress,
    /// Local wall-clock anchor so `Elapsed` ticks every second independently
    /// of backend progress event arrival.
    pub run_started_at: Option<std::time::Instant>,
    pub local_elapsed_secs: f32,
    /// Ranking criterion dropdown (legacy box order echoed verbatim).
    pub rankby_labels: Vec<String>,
    pub rankby_current: i32,
    pub rank_search: String,
    pub rank_desc: bool,
    /// Stocks performance unit mode: `0 = % Normalized`, `1 = Points (Pts)`, `2 = R-Multiples`.
    pub stock_unit: i32,
    /// Virtual window over the ranking rows (index layer + scroll state).
    /// Rebuilt on data/filter/sort changes; the frame path only reads it.
    pub rank: RankWindow,
    /// Symbol count of `cfg_universe_csv`, counted where the CSV is adopted.
    /// Re-splitting a 50k-symbol CSV on every frame was the second O(N) cost in
    /// the projection (`spec §7`: derive once, invalidate on change).
    pub cfg_universe_count: usize,
    /// Drill-down + compare echoes.
    pub detail: Option<DetailView>,
    pub compare: Option<CompareView>,
    /// Single-side results for the COMPARE matrix/board/curves.
    pub results_buy: Option<LabResults>,
    pub results_sell: Option<LabResults>,
    /// COMPARE trade side filter (view-local, like library search).
    pub compare_side: i32,
    /// Absolute trade index highlighted by the backend (-1 = none).
    pub selected_trade: i32,
    pub trade_filters_active: bool,
    pub trade_needle: String,
    pub trade_symbol: String,
    /// Trade blotter (`spec §2`): its own window over the FULL trade list, plus
    /// the sort/filter state its index layer is keyed on. Same engine as the
    /// ranking grid — no second windowing implementation.
    pub trade_win: VirtualWindow,
    pub trade_sort: i32,
    pub trade_sort_desc: bool,
    pub trade_side_filter: i32,
    pub trade_result_filter: i32,
    /// The ONE selected trade's facts, built on click (`spec §27`).
    pub trade_detail: Option<TradeDetailState>,
    /// Docked Trade Forensic Chart state: 32-entry LRU bar-slice cache,
    /// monotonic stale-request guard, active bars & pending async fetch.
    pub forensic_cache: ForensicLruCache,
    pub forensic_req_guard: StaleRequestGuard,
    pub forensic_active_bars: Option<(ForensicSliceKey, Vec<ForensicBar>, ForensicOverlayPayload)>,
    pub forensic_loading: bool,
    pub forensic_error: String,
    pub forensic_pending_req: Option<TradeBarsRequest>,
    /// The real topbar RUN button text, echoed verbatim.
    pub run_label: String,
    pub equity_summary: String,
    pub drawdown_summary: String,
    /// Market Watchlist universe (single source of truth, backend-owned).
    pub universe_symbols: Vec<String>,
    /// Applied selection echo (backend-owned).
    pub universe_selected: Vec<String>,
    /// Save status of the selected strategy's stock universe (independent of code).
    pub universe_state: UniverseSaveState,
    /// The selected strategy's PERSISTED stock universe, from the backend's
    /// `saved_universe` block. Authority for the stock row (never the run echo).
    pub saved_universe_symbols: Vec<String>,
    pub saved_universe_status: SavedUniverseStatus,
    pub saved_universe_error: String,
    /// Revision used as the compare-and-swap base for shared-universe writes.
    pub universe_revision: u64,
    /// A stale/corrupt shared snapshot blocks run and write actions.
    pub universe_read_only: bool,
    /// An Apply is in flight: the draft is NOT applied until the backend
    /// acknowledges it. RUN cannot use a selection that was never accepted.
    pub universe_apply_pending: bool,
    /// Set when the backend's acknowledged selection differs from the local
    /// applied echo; the operator must review and apply again.
    pub universe_stale_notice: String,
    /// True once a backend selection has been adopted (first snapshot echo)
    /// or acknowledged (Apply-save). Before that, an echoed selection is
    /// the FIRST adoption, not an external change: it must never raise the
    /// stale notice against the initial empty local selection.
    pub universe_adopted: bool,
    /// A coverage probe failure that is NOT a zero-bar measurement: an
    /// unresolved identity or a real store read error.
    pub coverage_issue: String,
    /// Selector panel open + working draft (draft mirrors the echo while
    /// closed; edits stay local until Apply — same precedent as search).
    pub sym_open: bool,
    pub sym_search: String,
    pub sym_draft: Vec<String>,
    /// Strategy whose associated stocks were last imported into the
    /// draft (None = manual/custom selection). Independent of the
    /// backtested strategy (`selected`) by design.
    pub sym_source_name: Option<String>,
    /// Search text for the selector's strategy dropdown (all registered
    /// strategies, independent of the sidebar filter/search).
    pub sym_strategy_search: String,
    /// Reference-layout echoes (view-local until the backend supplies them).
    pub lens: i32,
    pub equity_select: i32,
}

pub const LAB_TABS: [&str; 5] = ["EDITOR", "PERFORMANCE", "TRADES", "EQUITY", "DRAWDOWN"];
/// legacy result-stack page per native tab (EDITOR has no page — the legacy center
/// column is always live).
pub const TAB_RESULT_PAGE: [i32; 5] = [-1, 0, 1, 2, 3];
/// Native ranking header per legacy criterion-box index (box order == spec
/// order, verified against `_SORT_OPTIONS`).
pub const RANKBY_HEADER: [usize; 7] = [2, 3, 4, 5, 6, 7, 8];
pub const RANK_HEADERS: [&str; 9] = [
    "#", "SYMBOL", "NET P&L", "RETURN %", "TRADES", "WIN%", "PF", "MAX DD", "SHARPE",
];

impl LabState {
    pub fn is_dirty(&self) -> bool {
        (self.code != self.synced_code) || self.is_universe_dirty()
    }

    pub fn is_universe_dirty(&self) -> bool {
        universes_differ(&self.universe_selected, &self.saved_universe_symbols)
    }

    pub fn selected_strategy(&self) -> Option<&LabStrategy> {
        self.selected.and_then(|i| self.strategies.get(i))
    }

    /// Snapshot the outgoing strategy's results/params/code into the
    /// per-strategy cache (no-op without a selection). Code is only cached
    /// when the buffer is owned by that strategy — never another's.
    pub fn stash_into_cache(&mut self) {
        let Some(name) = self.selected_strategy().map(|s| s.name.clone()) else {
            return;
        };
        let code = if self.code_owner.as_deref() == Some(name.as_str()) {
            self.code.clone()
        } else {
            String::new()
        };
        self.strategy_cache.insert(
            name,
            CachedStrategyState {
                results: self.results.clone(),
                results_buy: self.results_buy.clone(),
                results_sell: self.results_sell.clone(),
                fingerprint: self.results_fingerprint.clone().unwrap_or_default(),
                params: self.params.clone(),
                code,
                run_capital: self.run_capital,
            },
        );
    }

    /// Select a library row — the workspace header updates in the same
    /// projection; "No strategy" can no longer coexist with a selection.
    /// Switching stashes the outgoing strategy's socket state and restores
    /// the incoming one's own cached results/params/code (or clean slots) —
    /// the previous strategy's numbers are never shown under the new name.
    /// The shared shell config (universe/timeframe/dates/capital/mode) is
    /// NEVER touched here: it is locked across switches.
    pub fn select(&mut self, index: usize) -> bool {
        if index >= self.strategies.len() {
            return false;
        }
        let prev_name = self
            .selected
            .and_then(|i| self.strategies.get(i))
            .map(|s| s.name.clone());
        let new_name = self.strategies[index].name.clone();
        if prev_name.as_deref() != Some(new_name.as_str()) {
            self.stash_into_cache();
            // The available list and applied selection are shared across
            // strategies. Keep an open selector draft isolated from snapshots.
            if !self.sym_open {
                self.sym_draft = self.universe_selected.clone();
            }
            self.selected = Some(index);
            match self.strategy_cache.get(&new_name).cloned() {
                Some(cached) => {
                    self.results = cached.results;
                    self.results_buy = cached.results_buy;
                    self.results_sell = cached.results_sell;
                    self.run_capital = cached.run_capital;
                    self.results_fingerprint = if cached.fingerprint.is_empty() {
                        None
                    } else {
                        Some(cached.fingerprint)
                    };
                    self.params = cached.params;
                    self.code = cached.code.clone();
                    self.synced_code = cached.code;
                    self.code_owner = if self.code.is_empty() {
                        None
                    } else {
                        Some(new_name.clone())
                    };
                }
                None => {
                    self.results = None;
                    self.results_buy = None;
                    self.results_sell = None;
                    self.results_fingerprint = None;
                    self.params.clear();
                    self.code.clear();
                    self.synced_code.clear();
                    self.code_owner = None;
                }
            }
            self.detail = None;
            self.compare = None;
            self.trade_detail = None;
            self.selected_trade = -1;
            if self.results.is_some() {
                self.run = RunState::Complete;
                self.refresh_staleness();
                self.rebuild_rank_view();
                self.rebuild_trade_view();
            } else {
                self.run = RunState::Ready;
                self.outdated = false;
            }
        }
        self.selected = Some(index);
        self.tab = 0;
        true
    }

    /// User-driven selection (embedded view path): optimistic local change
    /// plus one queued action for the backend. Returns false when invalid.
    pub fn interaction_select(&mut self, index: usize) -> bool {
        if !self.select(index) {
            return false;
        }
        self.queue_action(format!("select:{index}"));
        true
    }

    pub fn interaction_mode(&mut self, mode: LabMode) {
        if mode != self.mode {
            self.set_mode(mode);
            self.refresh_staleness();
            self.queue_action(format!("mode:{}", mode.kind()));
        }
    }

    pub fn interaction_tab(&mut self, tab: usize) {
        if tab != self.tab && tab < LAB_TABS.len() {
            self.set_tab(tab);
            // EDITOR is view-local (the legacy center column is always live);
            // result tabs drive the legacy result stack page.
            let page = TAB_RESULT_PAGE[tab];
            if page >= 0 {
                self.queue_action(format!("tab:{page}"));
            }
        }
    }

    pub fn interaction_filter(&mut self, filter: LibFilter) {
        if filter != self.filter {
            self.set_filter(filter);
            self.queue_action(format!("filter:{}", filter_kind(filter)));
        }
    }

    /// Search is view-local (pure list filtering; the backend has no search
    /// concept), so it is deliberately NOT queued.
    pub fn interaction_search(&mut self, text: &str) {
        self.set_search(text);
    }

    pub fn interaction_run(&mut self) {
        if self.engine_wired && self.selected.is_some() {
            self.queue_action("run".to_string());
        }
    }

    /// Backend-supported command pass-through (new/save/compile/menu/
    /// ranksel/tradefocus/exporttrades): the backend owns the behavior, the
    /// view only queues the request.
    pub fn interaction_simple(&mut self, action: &str) {
        if !action.is_empty() {
            self.queue_action(action.to_string());
        }
    }

    /// Editor typing is view-local (legacy only recompiles on open/save, never
    /// per keystroke); Save/Compile carry the buffer to the backend.
    pub fn interaction_codeedit(&mut self, text: &str) {
        if self.code != text {
            self.code = text.to_string();
            self.code_rev += 1;
        }
    }

    pub fn interaction_save(&mut self) {
        // Code and stock selection are separate writes: saving the editor must
        // never imply a universe change (and vice versa).
        if self.code != self.synced_code {
            self.queue_action(format!("save:{}", self.code));
        }
        let strategy_id = self
            .selected_strategy()
            .map(|s| s.name.clone())
            .unwrap_or_default();
        if strategy_id.is_empty() {
            if self.is_universe_dirty() {
                self.universe_state = UniverseSaveState::Error(
                    "no strategy selected; universe not saved".to_string(),
                );
            }
            return;
        }
        if self.is_universe_dirty() {
            if self.universe_read_only {
                self.universe_state = UniverseSaveState::Error(
                    "Shared Universe is read-only; save refused".to_string(),
                );
                return;
            }
            self.universe_state = UniverseSaveState::Pending;
            let action = serde_json::json!({
                "strategy_id": strategy_id,
                "symbols": self.universe_selected,
                "expected_revision": self.universe_revision,
            });
            self.queue_action(format!("universe:{action}"));
        }
    }

    pub fn interaction_compile(&mut self) {
        self.compile_pending = true;
        self.compile_pending_rev = self.code_rev;
        self.compile_error.clear();
        self.compile_error_rev = 0;
        self.pending_compile_dispatch = Some((self.code_rev, self.code.clone()));
        self.queue_action(format!("compile:{}", self.code));
    }

    /// Drain the pending compile dispatch request `(code_rev, code)` for the host worker.
    pub fn take_compile_request(&mut self) -> Option<(u64, String)> {
        self.pending_compile_dispatch.take()
    }

    /// Resolve the in-flight compile for revision `rev`. Stale outcomes
    /// (the buffer moved on, or a different strategy's compile landed) are
    /// dropped so they can never overwrite newer edits or mark a newer
    /// buffer clean/error. A successful compile deliberately does NOT mark
    /// the buffer saved — only a persisted-revision echo does that.
    pub fn apply_compile_result(&mut self, rev: u64, error: Option<String>) {
        if !self.compile_pending || rev != self.compile_pending_rev || rev != self.code_rev {
            return;
        }
        self.compile_pending = false;
        if let Some(message) = error.filter(|m| !m.is_empty()) {
            self.compile_error = message;
            self.compile_error_rev = rev;
        }
    }

    /// Host entry point when the backend answers the queued compile action
    /// without carrying a revision: resolves against the pending revision.
    pub fn resolve_compile(&mut self, error: Option<String>) {
        let rev = self.compile_pending_rev;
        self.apply_compile_result(rev, error);
    }

    pub fn interaction_param(&mut self, key: &str, value: &str) {
        // Param Socket draft edit: local only (sent inside the next RUN /
        // SELECT gather). Changing a value invalidates completed results
        // through the run_key fingerprint like any config edit.
        if key.is_empty() {
            return;
        }
        for p in &mut self.params {
            if p.key == key {
                p.value = value.trim().to_string();
            }
        }
        self.refresh_staleness();
    }

    pub fn interaction_timeframe(&mut self, timeframe: &str) {
        if !timeframe.is_empty() {
            // Optimistic echo: the run request resolves the timeframe by
            // index, the field label, run summary and staleness fingerprint
            // read config.timeframe — so the pick must land in BOTH now (the
            // queued backend action is future sync, not the run path).
            if let Some(index) = self.timeframes.iter().position(|t| t == timeframe) {
                let prev_key = self.coverage_key();
                self.timeframe_index = index as i32;
                self.edit_config(|c| c.timeframe = timeframe.to_string());
                if self.coverage_key() != prev_key {
                    self.clear_coverage();
                }
                self.queue_action(format!("settimeframe:{timeframe}"));
            }
        }
    }

    pub fn interaction_capital(&mut self, value: &str) {
        let value = value.trim();
        if !value.is_empty() {
            // Optimistic echo (documented LabState pattern): the backend owns
            // business behavior, but the RUN request is gathered locally — so
            // the committed value must be visible locally immediately, or the
            // next run silently uses the previous capital. The receipt line
            // and the staleness fingerprint read config.capital, so the
            // formatted echo follows here too. An invalid value never commits:
            // cfg_capital keeps the last good echo.
            let valid = value
                .parse::<f64>()
                .ok()
                .filter(|n| n.is_finite() && *n > 0.0);
            if let Some(n) = valid {
                self.cfg_capital = value.to_string();
                self.edit_config(|c| c.capital = format!("₹{}", grouped_whole(n)));
            } else {
                self.refresh_staleness();
            }
            self.queue_action(format!("capital:{value}"));
        }
    }

    /// Manual date entry from the date picker's text fields.
    /// Accepts DD/MM/YYYY (canonical UI format) and ISO YYYY-MM-DD with strict
    /// real-calendar validation (leap years, month lengths via round-trip);
    /// invalid input NEVER touches the committed range.
    pub fn interaction_dates_manual(&mut self, from: &str, to: &str) {
        let valid_ymd = |y: i64, m: i64, d: i64| -> Option<i64> {
            if !(1970..=2099).contains(&y)
                || !(1..=12).contains(&m)
                || d < 1
                || d > days_in_month(y, m)
            {
                return None;
            }
            Some(iso_days_from_civil(y, m, d))
        };
        let parse = |s: &str| -> Option<i64> {
            let trimmed = s.trim();
            if trimmed.contains('/') {
                let parts: Vec<&str> = trimmed.split('/').collect();
                if parts.len() != 3 {
                    return None;
                }
                let d: i64 = parts[0].trim().parse().ok()?;
                let m: i64 = parts[1].trim().parse().ok()?;
                let y: i64 = parts[2].trim().parse().ok()?;
                return valid_ymd(y, m, d);
            }
            let parts: Vec<&str> = trimmed.split('-').collect();
            if parts.len() != 3 {
                return None;
            }
            let y: i64 = parts[0].trim().parse().ok()?;
            let m: i64 = parts[1].trim().parse().ok()?;
            let d: i64 = parts[2].trim().parse().ok()?;
            valid_ymd(y, m, d)
        };
        match (parse(from), parse(to)) {
            (Some(s), Some(e)) if s <= e => {
                self.interaction_dates(&iso_from_days(s), &iso_from_days(e));
            }
            (Some(_), Some(_)) => {
                self.dates_manual_error = "End date is before start date".to_string();
            }
            _ => {
                self.dates_manual_error = "Enter real dates as DD/MM/YYYY".to_string();
            }
        }
    }

    pub fn interaction_dates(&mut self, start: &str, end: &str) {
        self.dates_manual_error.clear();
        let (start, end) = (start.trim(), end.trim());
        // Same optimistic-echo contract as capital: gather() reads these, so
        // committing them here is what makes Apply actually change the run.
        // Order validation stays backend-owned (run_backtest fails closed on
        // start > end); the picker already prevents inverted picks by swap.
        let prev_key = self.coverage_key();
        self.cfg_dates_start = start.to_string();
        self.cfg_dates_end = end.to_string();
        if self.coverage_key() != prev_key {
            self.clear_coverage();
        }
        self.refresh_staleness();
        self.queue_action(format!("dates:{start}:{end}"));
    }

    /// §02 preset row: rewrite the committed ISO bounds from the real store
    /// bounds and hand them to the EXISTING date commit path. There is no
    /// second date pipeline — a preset is a preset of `interaction_dates`.
    pub fn interaction_range_preset(&mut self, index: i32) {
        let presets = range_presets_for(
            self.data_bounds_start_days as i64,
            self.data_bounds_end_days as i64,
        );
        let Some(preset) = usize::try_from(index).ok().and_then(|i| presets.get(i)) else {
            return;
        };
        let (start, end) = (preset.start_days as i64, preset.end_days as i64);
        if end < start {
            return;
        }
        self.interaction_dates(&iso_from_days(start), &iso_from_days(end));
    }

    /// Adopt a `lab_progress` payload for `run_id`, enforced against the
    /// authoritative run lifecycle so delayed or stale events can never reopen
    /// a completed, cancelled, or failed popup.
    pub fn apply_progress_for_run(&mut self, run_id: u64, value: &serde_json::Value) -> bool {
        if !self.run.is_active() {
            return false;
        }
        if run_id != 0 {
            if self.active_run_id != 0 && run_id != self.active_run_id {
                return false;
            }
            if run_id <= self.terminal_run_id {
                return false;
            }
        }
        let mut next = RunProgress::from_json(value);
        if self.run == RunState::Cancelling {
            // Never allow a late running/done event to erase an active cancel request.
            next.cancelled = true;
        } else if next.cancelled || next.stage == "cancelled" {
            self.run = RunState::Cancelling;
            next.cancelled = true;
        } else if next.stage == "aggregate" || next.stage == "done" {
            // 100% progress alone never proves completion — stay visibly FINALIZING
            // until the authoritative terminal snapshot arrives.
            self.run = RunState::Finalizing;
        } else if self.run == RunState::Starting && next.stage != "failed" {
            self.run = RunState::Running;
        }
        self.progress = next;
        true
    }

    /// Adopt a `lab_progress` payload for the currently active run.
    pub fn apply_progress(&mut self, value: &serde_json::Value) {
        let _ = self.apply_progress_for_run(self.active_run_id, value);
    }

    /// Retire live progress once a run reaches a terminal outcome (or before a new run).
    pub fn clear_progress(&mut self) {
        self.progress = RunProgress::default();
        self.run_started_at = None;
        self.local_elapsed_secs = 0.0;
    }

    /// Update local wall-clock elapsed time while a run is active.
    pub fn tick_run_elapsed(&mut self) -> bool {
        if !self.run.is_active() {
            return false;
        }
        let Some(started) = self.run_started_at else {
            return false;
        };
        let next = started.elapsed().as_secs_f32();
        if (next - self.local_elapsed_secs).abs() >= 0.25 {
            self.local_elapsed_secs = next;
            return true;
        }
        false
    }

    /// User asked to stop the in-flight run. Returns `true` iff the host should
    /// send `cancel_backtest` to the backend (exact-once per active run).
    pub fn interaction_run_cancel(&mut self) -> bool {
        if !self.run.is_active() {
            self.clear_progress();
            return false;
        }
        if self.run == RunState::Cancelling {
            return false;
        }
        self.run = RunState::Cancelling;
        self.progress.cancelled = true;
        self.queue_action("cancelrun".to_string());
        true
    }

    /// Canonical key binding measured coverage to `(symbols, timeframe, start, end)`.
    pub fn coverage_key(&self) -> String {
        let tf = if self.timeframe_index < 0 {
            ""
        } else {
            self.timeframes
                .get(self.timeframe_index as usize)
                .map(String::as_str)
                .unwrap_or("")
        };
        coverage_key_for(
            &self.universe_selected,
            tf,
            self.cfg_dates_start.trim(),
            self.cfg_dates_end.trim(),
        )
    }

    /// Clear stale coverage measurement whenever the associated selection, timeframe, or dates change.
    pub fn clear_coverage(&mut self) {
        self.coverage = None;
        self.coverage_anchor.clear();
        self.coverage_issue.clear();
        self.coverage_fingerprint.clear();
    }

    /// Adopt a measured coverage probe (the `lab_coverage` backend command).
    /// The counts come from the store; the expectation and the percentage are
    /// derived HERE, in the kernel, from the same window the probe measured.
    pub fn apply_coverage(&mut self, measured: CoverageMeasurement) {
        let start = measured.start_days;
        let end = measured.end_days;
        let tf_secs = measured.tf_secs;
        if start < 0 || end < 0 || tf_secs <= 0 {
            self.coverage = None;
            self.coverage_fingerprint.clear();
            return;
        }
        let holidays = std::collections::HashSet::new();
        let expected = lab_coverage::expected_bars(start as i64, end as i64, tf_secs, &holidays);
        self.coverage = Some(lab_coverage::coverage_facts(&CoverageInput {
            symbols_total: measured.symbols_total,
            symbols_covering: measured.symbols_covering,
            bars_present: measured.bars_present,
            bars_expected: expected,
            gaps: measured.gaps,
            sampled: measured.sampled,
            symbols_probed: measured.symbols_probed,
            resolution_errors: measured.resolution_errors,
            read_errors: measured.read_errors,
        }));
        self.coverage_anchor = measured.anchor;
        self.coverage_fingerprint = self.coverage_key();
    }

    pub fn interaction_ranksearch(&mut self, text: &str) {
        self.rank_search = text.to_string();
        self.rebuild_rank_view();
        self.queue_action(format!("ranksearch:{text}"));
    }

    pub fn interaction_stock_unit(&mut self, unit: i32) {
        let clamped = unit.clamp(0, 2);
        if self.stock_unit == clamped {
            return;
        }
        self.stock_unit = clamped;
        self.rebuild_rank_view();
    }

    /// Step Stock Inspector selection up (`-1`) or down (`+1`) through the
    /// currently filtered & sorted ranking list.
    pub fn interaction_rank_step(&mut self, delta: i32) {
        if delta == 0 || self.rank.view.is_empty() {
            return;
        }
        let rows: &[RankRow] = match self.compare.as_ref() {
            Some(cmp) if !cmp.ranking.is_empty() => &cmp.ranking,
            _ => match self.results.as_ref() {
                Some(results) => &results.ranking,
                None => return,
            },
        };
        let cur_sym = self
            .detail
            .as_ref()
            .map(|d| d.symbol.as_str())
            .unwrap_or("");
        let cur_pos = self
            .rank
            .view
            .iter()
            .position(|&idx| rows.get(idx as usize).is_some_and(|r| r.symbol == cur_sym));
        let next_pos = match cur_pos {
            Some(p) => (p as i32 + delta).clamp(0, self.rank.view.len() as i32 - 1) as usize,
            None => 0,
        };
        if let Some(sym) = self
            .rank
            .view
            .get(next_pos)
            .and_then(|&idx| rows.get(idx as usize))
            .map(|r| r.symbol.clone())
        {
            self.interaction_rank_picked(&sym);
        }
    }

    /// Rebuild the ranking index layer from the current data + filter + sort
    /// (`spec §5`). The only place the index is built — scroll/frame never is.
    pub fn rebuild_rank_view(&mut self) {
        let criterion = rankby_sort_field(self);
        let rows: &[RankRow] = match self.compare.as_ref() {
            Some(cmp) if !cmp.ranking.is_empty() => &cmp.ranking,
            _ => match self.results.as_ref() {
                Some(results) => &results.ranking,
                None => &[],
            },
        };
        let metrics = self
            .results
            .as_ref()
            .map(|r| &r.stock_metrics)
            .filter(|m| !m.is_empty());
        if let Some(map) = metrics {
            let unit = self.stock_unit;
            let adapted: Vec<RankRow> = rows
                .iter()
                .map(|r| {
                    let mut copy = r.clone();
                    if let Some(sm) = map.get(&r.symbol.to_ascii_uppercase()) {
                        let um = sm.for_unit(unit);
                        copy.sort = [
                            um.net.unwrap_or(f64::NAN),
                            sm.total_trades as f64,
                            sm.win_rate.unwrap_or(f64::NAN),
                            um.profit_factor.unwrap_or(f64::NAN),
                            um.exp_per_trade.unwrap_or(f64::NAN),
                            um.max_dd.unwrap_or(f64::NAN),
                            sm.max_ls as f64,
                        ];
                    }
                    copy
                })
                .collect();
            self.rank
                .rebuild(&adapted, &self.rank_search, criterion, self.rank_desc);
        } else {
            self.rank
                .rebuild(rows, &self.rank_search, criterion, self.rank_desc);
        }
    }

    pub fn interaction_rankby(&mut self, label: &str) {
        // The Slint ComboBox reports the selected label; match the active
        // institutional unit labels when normalized stock metrics exist,
        // falling back to legacy backend labels.
        let has_metrics = self
            .results
            .as_ref()
            .is_some_and(|r| !r.stock_metrics.is_empty())
            && self.mode != LabMode::Compare;
        let index = if has_metrics {
            institutional_rankby_labels(self.stock_unit)
                .iter()
                .position(|l| l == label)
                .or_else(|| self.rankby_labels.iter().position(|l| l == label))
        } else {
            self.rankby_labels.iter().position(|l| l == label)
        };
        if let Some(index) = index {
            // Optimistic echo (documented LabState pattern): the sort control
            // drives the index layer locally, so the label must land now —
            // the queued backend action is future sync, not the render path.
            self.rankby_current = index as i32;
            self.rebuild_rank_view();
            self.queue_action(format!("rankby:{index}"));
        }
    }

    pub fn interaction_ranktoggle(&mut self) {
        self.rank_desc = !self.rank_desc;
        self.rebuild_rank_view();
        self.queue_action("ranktoggle".to_string());
    }

    /// Wheel / drag scrolling in px (`spec §1/§11`): O(1), clamped, adaptive
    /// overscan from the measured velocity.
    pub fn interaction_rank_scroll(&mut self, delta_px: f32) {
        self.rank.scroll_by(delta_px);
    }

    /// Absolute scroll — scrollbar drag, Home/End, focus restore.
    pub fn interaction_rank_scroll_to(&mut self, px: f32) {
        self.rank.scroll_to(px);
    }

    /// Viewport height in px, pushed by the UI whenever the window resizes.
    pub fn interaction_rank_viewport(&mut self, height: f32) {
        self.rank.set_viewport(height);
    }

    /// Frame-time decay for the adaptive overscan: an idle table shrinks its
    /// pre-rendered band back to the minimum (`spec §2`).
    pub fn interaction_rank_idle(&mut self) {
        self.rank.velocity = 0.0;
        self.rank.layout();
    }

    pub fn interaction_trade_pick(&mut self, index: i32) {
        // Optimistic echo (same precedent as every other Lab commit): the
        // highlight and the detail panel are pure presentation over a row we
        // already hold, and the backend has no trade-selection command — so
        // waiting for an echo would leave the click with no visible effect.
        self.selected_trade = index;
        self.trade_filters_active = false;
        self.trade_detail = self.trade_detail_for(index);
        self.ensure_selected_trade_visible(index);
        self.prepare_forensic_slice(index);
        self.queue_action(format!("tradesel:{index}"));
        self.queue_action(format!("tradefocus:{index}"));
    }

    /// Auto-scroll the virtualized blotter when arrow stepping or prev/next
    /// moves selection outside the current viewport.
    fn ensure_selected_trade_visible(&mut self, abs_index: i32) {
        let Some(results) = self.results.as_ref() else {
            return;
        };
        let Some(pos) = self.trade_win.view.iter().position(|&ri| {
            results.trades.get(ri as usize).map(|r| r.abs_index) == Some(abs_index)
        }) else {
            return;
        };
        let row_h = self.trade_win.row_h.max(1.0);
        let top = (pos as f32) * row_h;
        let bot = top + row_h;
        let vp = self.trade_win.viewport_h.max(row_h);
        if top < self.trade_win.scroll_px {
            self.trade_win.scroll_to(top);
        } else if bot > self.trade_win.scroll_px + vp {
            self.trade_win.scroll_to(bot - vp);
        }
    }

    fn build_forensic_input(&self, abs_index: i32) -> Option<TradeForensicInput> {
        if abs_index < 0 {
            return None;
        }
        let results = self.results.as_ref()?;
        let row = results.trades.iter().find(|r| r.abs_index == abs_index)?;
        let filtered_total = self.trade_win.view.len();
        let pos_opt = self.trade_win.view.iter().position(|&ri| {
            results.trades.get(ri as usize).map(|r| r.abs_index) == Some(abs_index)
        });
        let (display_index, prev_abs_index, next_abs_index) = match pos_opt {
            Some(pos) => (
                (pos + 1) as i32,
                if pos > 0 {
                    results
                        .trades
                        .get(self.trade_win.view[pos - 1] as usize)
                        .map(|r| r.abs_index)
                        .unwrap_or(-1)
                } else {
                    -1
                },
                if pos + 1 < filtered_total {
                    results
                        .trades
                        .get(self.trade_win.view[pos + 1] as usize)
                        .map(|r| r.abs_index)
                        .unwrap_or(-1)
                } else {
                    -1
                },
            ),
            None => (1, -1, -1),
        };
        let meta = results.forensic_meta.get(&abs_index);
        let parse_num = |s: &str| -> Option<f64> {
            let cleaned: String = s
                .chars()
                .filter(|c| c.is_ascii_digit() || matches!(c, '.' | '-' | '+'))
                .collect();
            cleaned.parse::<f64>().ok().filter(|v| v.is_finite())
        };
        let entry_ts = meta
            .map(|m| m.entry_ts.clone())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| row.entry.clone());
        let exit_ts = meta
            .map(|m| m.exit_ts.clone())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| row.exit.clone());
        let entry_px = meta
            .and_then(|m| m.entry_px)
            .or_else(|| parse_num(&row.entry_px))
            .unwrap_or(0.0);
        let exit_px = meta
            .and_then(|m| m.exit_px)
            .or_else(|| parse_num(&row.exit_px))
            .unwrap_or(entry_px);
        let pnl = meta
            .and_then(|m| m.pnl)
            .or_else(|| row.sort[1].is_finite().then_some(row.sort[1]))
            .or_else(|| parse_num(&row.pnl));
        let r_multiple = meta
            .and_then(|m| m.r_multiple)
            .or_else(|| row.sort[2].is_finite().then_some(row.sort[2]))
            .or_else(|| parse_num(&row.r));
        let bars_held = meta
            .and_then(|m| m.bars_held)
            .or_else(|| {
                row.sort[3]
                    .is_finite()
                    .then_some(row.sort[3].round() as i32)
            })
            .or_else(|| row.bars.trim().parse::<i32>().ok());
        let strategy_name = self
            .selected
            .and_then(|i| self.strategies.get(i))
            .map(|s| s.name.clone())
            .unwrap_or_default();
        Some(TradeForensicInput {
            trade_id: row.no.clone(),
            abs_index: row.abs_index,
            display_index,
            filtered_total: filtered_total.max(1) as i32,
            prev_abs_index,
            next_abs_index,
            symbol: row.symbol.clone(),
            strategy_name,
            timeframe: self.config.timeframe.clone(),
            side: row.side.clone(),
            entry_ts,
            entry_px,
            exit_ts,
            exit_px,
            pnl,
            r_multiple,
            bars_held,
            exit_reason: row.reason.clone(),
            qty: meta.and_then(|m| m.qty),
            overlay_levels: meta.map(|m| m.overlay_levels.clone()).unwrap_or_default(),
        })
    }

    fn forensic_params_for_request(&self) -> (Vec<(String, f64)>, String) {
        let mut pairs: Vec<(String, f64)> = self
            .params
            .iter()
            .filter_map(|p| {
                let k = p.key.trim();
                let v = p.value.trim().parse::<f64>().ok()?;
                if k.is_empty() || !v.is_finite() {
                    return None;
                }
                Some((k.to_string(), v))
            })
            .collect();
        pairs.sort_by(|a, b| a.0.cmp(&b.0));
        let sig = pairs
            .iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("|");
        (pairs, sig)
    }

    fn prepare_forensic_slice(&mut self, abs_index: i32) {
        let Some(input) = self.build_forensic_input(abs_index) else {
            self.forensic_active_bars = None;
            self.forensic_loading = false;
            self.forensic_error.clear();
            self.forensic_pending_req = None;
            return;
        };
        let (parameters, params_sig) = self.forensic_params_for_request();
        let mode = match self.mode {
            LabMode::Long => "Long",
            LabMode::Short => "Short",
            LabMode::Compare => "Compare",
        }
        .to_string();
        let key = ForensicSliceKey::new_with_strategy(
            &input.symbol,
            &input.timeframe,
            &input.entry_ts,
            &input.exit_ts,
            &input.strategy_name,
            &params_sig,
        );
        if let Some((cached_bars, cached_ov)) = self.forensic_cache.get_with_overlays(&key) {
            // Advance request_id so any earlier in-flight fetch cannot overwrite this cache hit.
            let _ = self.forensic_req_guard.next_id();
            self.forensic_active_bars = Some((key, cached_bars.to_vec(), cached_ov.clone()));
            self.forensic_loading = false;
            self.forensic_error.clear();
            self.forensic_pending_req = None;
            return;
        }
        let req_id = self.forensic_req_guard.next_id();
        self.forensic_loading = true;
        self.forensic_error.clear();
        self.forensic_active_bars = None;
        self.forensic_pending_req = Some(TradeBarsRequest {
            request_id: req_id,
            key,
            symbol: input.symbol,
            timeframe: input.timeframe,
            entry_ts: input.entry_ts,
            exit_ts: input.exit_ts,
            strategy: input.strategy_name,
            mode,
            parameters,
            pre_bars: DEFAULT_PRE_BARS,
            post_bars: DEFAULT_POST_BARS,
        });
    }

    /// Take the queued async bar-slice request (if the last pick missed LRU).
    pub fn take_forensic_request(&mut self) -> Option<TradeBarsRequest> {
        self.forensic_pending_req.take()
    }

    /// Apply an off-thread bar-slice fetch result if its `request_id` is still current.
    /// Returns `true` when the active forensic view changed.
    pub fn apply_trade_bars_response(
        &mut self,
        request_id: u64,
        key: ForensicSliceKey,
        bars: Vec<ForensicBar>,
        error: Option<String>,
    ) -> bool {
        self.apply_trade_bars_response_with_overlays(
            request_id,
            key,
            bars,
            ForensicOverlayPayload::default(),
            error,
        )
    }

    /// Apply an off-thread bar-slice + MARKET-overlay fetch result if still current.
    pub fn apply_trade_bars_response_with_overlays(
        &mut self,
        request_id: u64,
        key: ForensicSliceKey,
        bars: Vec<ForensicBar>,
        overlays: ForensicOverlayPayload,
        error: Option<String>,
    ) -> bool {
        if !self.forensic_req_guard.is_current(request_id) {
            return false;
        }
        self.forensic_loading = false;
        if let Some(err) = error.filter(|s| !s.is_empty()) {
            self.forensic_error = err;
            self.forensic_active_bars = None;
            return true;
        }
        self.forensic_error.clear();
        if !bars.is_empty() {
            self.forensic_cache
                .insert_with_overlays(key.clone(), bars.clone(), overlays.clone());
        }
        self.forensic_active_bars = Some((key, bars, overlays));
        true
    }

    /// Build the detail panel for ONE trade, straight from the record
    /// (`spec §27`): nothing is precomputed for rows the user never clicks.
    /// `index` is the trade's `abs_index` (the blotter's stable identity),
    /// never the positional row — filtering/sorting must not retarget clicks.
    fn trade_detail_for(&self, index: i32) -> Option<TradeDetailState> {
        if index < 0 {
            return None;
        }
        let row = self
            .results
            .as_ref()?
            .trades
            .iter()
            .find(|r| r.abs_index == index)?;
        let metric = |label: &str, value: String, tone: Tone| DetailMetricView {
            label: label.to_string(),
            value,
            tone: match tone {
                Tone::Positive => 2,
                Tone::Negative => 3,
                _ => 0,
            },
        };
        Some(TradeDetailState {
            symbol: row.symbol.clone(),
            side: row.side.clone(),
            metrics: vec![
                metric("TRADE", format!("#{}", row.no), Tone::Neutral),
                metric("ENTRY", row.entry.clone(), Tone::Neutral),
                metric("ENTRY PX", row.entry_px.clone(), Tone::Neutral),
                metric("EXIT", row.exit.clone(), Tone::Neutral),
                metric("EXIT PX", row.exit_px.clone(), Tone::Neutral),
                metric("P&L", row.pnl.clone(), row.pnl_tone),
                metric("R", row.r.clone(), row.pnl_tone),
                metric("BARS HELD", row.bars.clone(), Tone::Neutral),
                metric(
                    "REASON",
                    row.reason.clone(),
                    match row.reason.to_ascii_uppercase().as_str() {
                        "SL" | "STOP" | "STOP_LOSS" => Tone::Negative,
                        "SIGNAL" | "TARGET" | "TP" => Tone::Positive,
                        _ => Tone::Neutral,
                    },
                ),
            ],
        })
    }

    /// Close the trade detail panel and cancel any in-flight forensic fetch.
    pub fn interaction_trade_detail_close(&mut self) {
        self.trade_detail = None;
        self.selected_trade = -1;
        let _ = self.forensic_req_guard.next_id();
        self.forensic_loading = false;
        self.forensic_error.clear();
        self.forensic_active_bars = None;
        self.forensic_pending_req = None;
    }

    pub fn interaction_tradefilter(&mut self, text: &str) {
        self.trade_needle = text.to_string();
        self.rebuild_trade_view();
        self.queue_action(format!("tradefilter:{text}"));
    }

    /// Trade blotter sort (`spec §16`): reorders the complete dataset through
    /// the index layer, preserving the scroll position logically.
    pub fn interaction_tradesort(&mut self, field: i32) {
        if !(0..=TRADE_SORT_REASON).contains(&field) {
            return;
        }
        if self.trade_sort == field {
            self.trade_sort_desc = !self.trade_sort_desc;
        } else {
            self.trade_sort = field;
            // Time, Stock, and Reason read best ascending (oldest-first / A→Z);
            // numeric metrics (P&L, R, Bars) read best descending (best-first).
            self.trade_sort_desc = matches!(field, 1..=3);
        }
        self.rebuild_trade_view();
    }

    /// Flip the current blotter sort direction (Asc ↔ Desc) without changing column.
    pub fn interaction_trade_sort_toggle(&mut self) {
        self.trade_sort_desc = !self.trade_sort_desc;
        self.rebuild_trade_view();
    }

    /// Exact stock filter (`""` = All stocks), composing with search/side/result.
    pub fn interaction_trade_symbol(&mut self, symbol: &str) {
        self.trade_symbol = symbol.trim().to_string();
        self.rebuild_trade_view();
    }

    /// Side filter: all / long / short, over the complete dataset.
    pub fn interaction_trade_side(&mut self, side: i32) {
        if (0..=2).contains(&side) {
            self.trade_side_filter = side;
            self.rebuild_trade_view();
        }
    }

    /// Result filter: all / winners / losers, over the complete dataset.
    pub fn interaction_trade_result(&mut self, result: i32) {
        if (0..=2).contains(&result) {
            self.trade_result_filter = result;
            self.rebuild_trade_view();
        }
    }

    /// Blotter scroll surface (`spec §19`): O(1) window arithmetic, clamped.
    pub fn interaction_trade_scroll(&mut self, delta_px: f32) {
        self.trade_win.scroll_by(delta_px);
    }

    /// Absolute blotter scroll (scrollbar drag, Home/End).
    pub fn interaction_trade_scroll_to(&mut self, px: f32) {
        self.trade_win.scroll_to(px);
    }

    /// Blotter viewport height, pushed by the UI on mount/resize.
    pub fn interaction_trade_viewport(&mut self, height: f32) {
        self.trade_win.set_viewport(height);
    }

    /// Rebuild the blotter index layer (`spec §9/§10`): filter and sort over
    /// INDICES with cached numeric keys, never row clones. The only O(N) work
    /// in the blotter, and it happens on a data/filter/sort edit — never per
    /// frame and never per scroll notch.
    pub fn rebuild_trade_view(&mut self) {
        // The blotter is a denser table than the ranking grid: give the shared
        // engine the blotter's own geometry once, so `LabState::default()` (which
        // derives) can stay a plain derive.
        if (self.trade_win.row_h - TRADE_ROW_H).abs() > f32::EPSILON {
            self.trade_win.row_h = TRADE_ROW_H;
            self.trade_win.viewport_h = TRADE_VIEWPORT_H;
        }
        let rows: &[TradeRow] = match self.results.as_ref() {
            Some(results) => &results.trades,
            None => &[],
        };
        let needle = self.trade_needle.trim().to_lowercase();
        let sym_filter = self.trade_symbol.trim().to_uppercase();
        let side = self.trade_side_filter;
        let result = self.trade_result_filter;
        let sort = self.trade_sort;
        let desc = self.trade_sort_desc;
        // COMPARE keeps its own side filter (view-local, existing contract).
        let compare_side = self.compare_side;

        let search_key = if sym_filter.is_empty() {
            needle.clone()
        } else {
            format!("{needle}\0{sym_filter}")
        };
        let key = ViewKey {
            rows: rows.len(),
            search: search_key,
            criterion: sort,
            desc,
            filter_a: side,
            filter_b: result,
            filter_c: compare_side,
            fingerprint: trade_order_fingerprint(rows, sort),
        };
        let previous = self.trade_win.key();
        let order_changed = self.trade_win.order.len() != rows.len()
            || previous.rows != key.rows
            || previous.criterion != key.criterion
            || previous.desc != key.desc
            || previous.fingerprint != key.fingerprint;

        if order_changed {
            let all_indices: Vec<u32> = (0..rows.len() as u32).collect();
            self.trade_win.order = sort_trade_indices(all_indices, rows, sort, desc);
        }

        let view: Vec<u32> = self
            .trade_win
            .order
            .iter()
            .copied()
            .filter(|&index| {
                trade_matches(
                    &rows[index as usize],
                    &needle,
                    &sym_filter,
                    side,
                    result,
                    compare_side,
                )
            })
            .collect();

        self.trade_win.set_view(view, key);
        // Keep open forensic panel synchronized with filtered/sorted list:
        // close cleanly if the active trade was filtered out.
        if self.selected_trade >= 0 {
            let still_visible =
                self.trade_win.view.iter().any(|&ri| {
                    rows.get(ri as usize).map(|r| r.abs_index) == Some(self.selected_trade)
                });
            if !still_visible {
                self.interaction_trade_detail_close();
            }
        }
    }

    /// COMPARE side filter is view-local (pure filtering of engine trades,
    /// same precedent as library search — deliberately NOT queued).
    pub fn interaction_cmpside(&mut self, side: i32) {
        if (0..=2).contains(&side) {
            self.compare_side = side;
            // The blotter index is keyed on the compare side too, so the
            // view-local filter has to rebuild it (still O(N) over indices,
            // still never in the frame path).
            self.rebuild_trade_view();
        }
    }

    /// Reference-layout interactions. Perspectives lens + equity view are
    /// view-local presentation filters (never queued); the inspector close
    /// goes through the existing pending-actions bridge.
    /// Lens range 0..6: 0 Performance, 1 Trades, 2 Equity, 3 Drawdown,
    /// 4 Analytics, 5 Strategy (the MODIFY section below the lens pages).
    pub fn interaction_lens(&mut self, lens: i32) {
        if (0..6).contains(&lens) {
            self.lens = lens;
        }
    }

    pub fn interaction_equity_view(&mut self, view: i32) {
        if (0..3).contains(&view) {
            self.equity_select = view;
        }
    }

    pub fn interaction_detail_close(&mut self) {
        self.detail = None;
    }

    /// Ranking row click opens the inspector. Every fact the drawer shows is
    /// already in the table row, so the detail is derived here — the bridge
    /// has no per-stock detail command, and a stale-echo round-trip would
    /// open an empty drawer.
    pub fn interaction_rank_picked(&mut self, symbol: &str) {
        let row = self
            .results
            .as_ref()
            .and_then(|results| results.ranking.iter().find(|row| row.symbol == symbol))
            .or_else(|| {
                self.compare
                    .as_ref()
                    .and_then(|cmp| cmp.ranking.iter().find(|row| row.symbol == symbol))
            })
            .cloned();
        self.detail = row.map(|row| {
            let metric = |label: &str, value: String| DetailMetric {
                label: label.to_string(),
                value,
            };
            DetailView {
                symbol: row.symbol.clone(),
                title: row.symbol.clone(),
                stats: row.pnl.clone(),
                caption: format!(
                    "{} · {} · {}",
                    self.mode.label(),
                    self.config.timeframe,
                    row.ret
                ),
                metrics: vec![
                    metric("RETURN", row.ret.clone()),
                    metric(
                        "TRADES",
                        if row.unranked {
                            "—".to_string()
                        } else {
                            row.trades.clone()
                        },
                    ),
                    metric("WIN RATE", row.win.clone()),
                    metric("PROFIT FACTOR", row.pf.clone()),
                    metric("MAX DRAWDOWN", row.dd.clone()),
                    metric("SHARPE", row.sharpe.clone()),
                ],
                equity: Vec::new(),
            }
        });
    }

    /// Reset = discard the editor working copy back to the last backend echo
    /// (legacy `_dirty` revert semantics; no backend round-trip needed).
    pub fn interaction_reset(&mut self) {
        if self.code != self.synced_code {
            self.code = self.synced_code.clone();
            self.code_rev += 1;
        }
        self.compile_pending = false;
        self.compile_error.clear();
        self.compile_error_rev = 0;
    }

    /// Symbol selector: open seeds the draft from the applied echo (or saved universe);
    /// toggles and search stay local; Apply updates the draft selection and marks
    /// the strategy dirty for review before saving.
    pub fn interaction_symopen(&mut self) {
        self.sym_draft = self.universe_selected.clone();
        self.sym_search.clear();
        self.sym_source_name = None;
        self.sym_strategy_search.clear();
        self.sym_open = true;
    }

    pub fn interaction_symclose(&mut self) {
        self.sym_open = false;
        self.sym_search.clear();
        self.sym_source_name = None;
        self.sym_strategy_search.clear();
        self.sym_draft = self.universe_selected.clone();
    }

    pub fn interaction_sym_strategy_search(&mut self, text: &str) {
        self.sym_strategy_search = text.to_string();
    }

    pub fn interaction_symsearch(&mut self, text: &str) {
        self.sym_search = text.to_string();
    }

    /// One-click strategy-stock import: replace the draft with EXACTLY
    /// the named strategy's associated stocks (deduplicated by canonical
    /// token, order preserved). Never touches the backtested strategy
    /// (`selected`), any LIVE configuration, or any store — the draft is
    /// research-local until Apply persists it through the existing
    /// shared-selection contract. Unknown/empty lists land empty with
    /// the strategy recorded, so the UI can say "No stocks configured".
    pub fn interaction_symsource_strategy(&mut self, strategy: &str) {
        let wanted = strategy.trim();
        if wanted.is_empty() {
            // Back to the full universe view (draft untouched).
            self.sym_source_name = None;
            self.sym_strategy_search.clear();
            return;
        }
        let found = self
            .strategies
            .iter()
            .find(|s| s.name.eq_ignore_ascii_case(wanted))
            .cloned();
        let Some(strategy) = found else {
            return;
        };
        let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
        let mut draft: Vec<String> = Vec::new();
        for symbol in &strategy.stocks {
            let text = symbol.trim();
            if text.is_empty() {
                continue;
            }
            if seen.insert(normalize_symbol_token(text)) {
                draft.push(text.to_string());
            }
        }
        self.sym_draft = draft;
        self.sym_search.clear();
        self.sym_strategy_search.clear();
        self.sym_source_name = Some(strategy.name.clone());
    }

    pub fn interaction_symtoggle(&mut self, symbol: &str) {
        let ns = normalize_symbol_token(symbol);
        let scope = self.sym_scope();
        if !scope.is_empty() && !scope.iter().any(|s| normalize_symbol_token(s) == ns) {
            return;
        }
        if scope.is_empty() && self.sym_source_name.is_some() {
            // Zero-stock strategy: nothing to toggle, never invent a row.
            return;
        }
        if let Some(pos) = self
            .sym_draft
            .iter()
            .position(|s| normalize_symbol_token(s) == ns)
        {
            self.sym_draft.remove(pos);
        } else {
            self.sym_draft.push(symbol.to_string());
        }
    }

    pub fn interaction_symall(&mut self) {
        for symbol in self.sym_visible() {
            let ns = normalize_symbol_token(&symbol);
            if !self
                .sym_draft
                .iter()
                .any(|s| normalize_symbol_token(s) == ns)
            {
                self.sym_draft.push(symbol);
            }
        }
    }

    pub fn interaction_symclear(&mut self) {
        self.sym_draft.clear();
    }

    pub fn interaction_symapply(&mut self) {
        let selected: Vec<String> = if self.sym_source_name.is_some() {
            // Imported list is the exact draft: never silently drop symbols
            // here. The backend resolves/refuses each instrument explicitly.
            let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
            self.sym_draft
                .iter()
                .filter_map(|s| {
                    let text = s.trim();
                    if text.is_empty() || !seen.insert(normalize_symbol_token(text)) {
                        None
                    } else {
                        Some(text.to_string())
                    }
                })
                .collect()
        } else if self.universe_symbols.is_empty() {
            self.sym_draft.clone()
        } else {
            self.sym_draft
                .iter()
                .filter(|s| {
                    let ns = normalize_symbol_token(s);
                    self.universe_symbols
                        .iter()
                        .any(|u| normalize_symbol_token(u) == ns)
                })
                .cloned()
                .collect()
        };
        self.sym_draft = selected.clone();
        if self.universe_read_only {
            self.universe_state = UniverseSaveState::Error(
                "Shared Universe is read-only; restore a valid revision first".to_string(),
            );
            return;
        }
        let strategy_id = self
            .selected_strategy()
            .map(|s| s.name.clone())
            .unwrap_or_default();
        if strategy_id.is_empty() {
            self.universe_state =
                UniverseSaveState::Error("no strategy selected; selection not applied".to_string());
            return;
        }
        // Apply is a REAL backend write. Until the acknowledgement arrives the
        // applied selection stays the old one, so RUN can never use a draft.
        let action = serde_json::json!({
            "strategy_id": strategy_id,
            "symbols": selected,
            "expected_revision": self.universe_revision,
        });
        self.queue_action(format!("universe:{action}"));
        self.universe_apply_pending = true;
        self.universe_state = UniverseSaveState::Pending;
        self.universe_stale_notice.clear();
        self.sym_open = false;
    }

    /// Chip ×: drop one symbol from the draft selection. The removal is committed
    /// to draft state, marking the strategy dirty until saved.
    pub fn interaction_symremove(&mut self, symbol: &str) {
        let ns = normalize_symbol_token(symbol);
        let before_len = self.universe_selected.len();
        self.universe_selected
            .retain(|s| normalize_symbol_token(s) != ns);
        if self.universe_selected.len() != before_len {
            let prev_key = self.coverage_key();
            self.cfg_universe_csv = self.universe_selected.join(",");
            self.cfg_universe_count = self.universe_selected.len();
            self.config.universe = if self.universe_selected.is_empty() {
                "NO UNIVERSE".to_string()
            } else {
                self.universe_selected.join(", ")
            };
            self.sym_draft = self.universe_selected.clone();
            if self.coverage_key() != prev_key {
                self.clear_coverage();
            }
            self.refresh_staleness();
            if self.is_universe_dirty() {
                self.universe_state = UniverseSaveState::Clean;
            }
        }
    }

    /// Stock-universe save status for the selected strategy (never code).
    pub fn universe_save_state(&self) -> &UniverseSaveState {
        &self.universe_state
    }

    /// Record the backend's answer for one strategy's universe save. A reply
    /// for a strategy that is no longer selected is ignored (no cross-talk).
    pub fn apply_universe_result(&mut self, strategy_id: &str, saved: bool, error: &str) {
        self.apply_universe_result_with_revision(strategy_id, saved, error, None);
    }

    pub fn apply_universe_result_with_revision(
        &mut self,
        strategy_id: &str,
        saved: bool,
        error: &str,
        revision: Option<u64>,
    ) {
        let local = self.universe_selected.clone();
        self.apply_universe_ack(&local, strategy_id, saved, error, revision);
    }

    /// Record the backend's acknowledgement of a shared-selection write.
    ///
    /// `symbols` is the selection the backend ACTUALLY persisted (not the
    /// editor's draft). A reply carrying an older revision is out-of-order and
    /// is ignored, so a late answer can never overwrite a newer selection.
    pub fn apply_universe_ack(
        &mut self,
        symbols: &[String],
        strategy_id: &str,
        saved: bool,
        error: &str,
        revision: Option<u64>,
    ) {
        // Replies describe the single shared selection and are independent of
        // whichever strategy happens to be selected when the write completes.
        let _ = strategy_id;
        if revision.is_some_and(|r| r < self.universe_revision) {
            return;
        }
        self.universe_apply_pending = false;
        self.universe_state = if saved {
            UniverseSaveState::Saved
        } else {
            UniverseSaveState::Error(error.to_string())
        };
        if saved {
            // Mirror the ACK, never the pre-write draft: this is the point at
            // which a selection becomes applied and therefore runnable.
            // The backend persists canonical NSE display identities; mirror
            // those exactly so chips and the next snapshot echo agree.
            let acknowledged: Vec<String> = symbols
                .iter()
                .filter(|s| !s.trim().is_empty())
                .map(|s| normalize_to_canonical_nse(s))
                .collect();
            let prev_key = self.coverage_key();
            // Any newly acknowledged data-backed member joins the local list
            // immediately so All Stocks stays consistent without restart.
            for sym in &acknowledged {
                let tok = normalize_symbol_token(sym);
                if !self
                    .universe_symbols
                    .iter()
                    .any(|u| normalize_symbol_token(u) == tok)
                {
                    self.universe_symbols.push(sym.clone());
                }
            }
            self.saved_universe_symbols = acknowledged.clone();
            self.universe_selected = acknowledged;
            self.cfg_universe_csv = self.universe_selected.join(",");
            self.cfg_universe_count = count_symbols(&self.cfg_universe_csv);
            self.config.universe = if self.universe_selected.is_empty() {
                "NO UNIVERSE".to_string()
            } else {
                self.universe_selected.join(", ")
            };
            if self.coverage_key() != prev_key {
                self.clear_coverage();
            }
            self.universe_revision =
                revision.unwrap_or_else(|| self.universe_revision.saturating_add(1));
            self.saved_universe_status = if self.saved_universe_symbols.is_empty() {
                SavedUniverseStatus::Empty
            } else {
                SavedUniverseStatus::Ok
            };
            self.saved_universe_error.clear();
            self.universe_stale_notice.clear();
            self.universe_adopted = true;
            if !self.sym_open {
                self.sym_draft = self.universe_selected.clone();
            }
            self.refresh_staleness();
        }
    }

    /// Current selectable rows: the imported strategy's deduplicated stock
    /// list while a strategy source is loaded, else the shared universe.
    fn sym_scope(&self) -> Vec<String> {
        if let Some(name) = &self.sym_source_name {
            let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
            let mut out: Vec<String> = Vec::new();
            if let Some(strategy) = self
                .strategies
                .iter()
                .find(|s| s.name.eq_ignore_ascii_case(name))
            {
                for symbol in &strategy.stocks {
                    let text = symbol.trim();
                    if text.is_empty() {
                        continue;
                    }
                    if seen.insert(normalize_symbol_token(text)) {
                        out.push(text.to_string());
                    }
                }
            }
            return out;
        }
        self.universe_symbols.clone()
    }

    /// Visible scope rows under the current search (legacy popup rule:
    /// case-insensitive substring; filtering never loses draft state).
    pub fn sym_visible(&self) -> Vec<String> {
        // Allocation-free per symbol (tickers are ASCII by contract): the old
        // pass lowercased every one of the 500+ universe symbols per keystroke.
        // Pasted multi-symbol text (commas/spaces/newlines) tokenizes into
        // several needles; a row matches when ANY token is a substring.
        let tokens: Vec<&str> = self
            .sym_search
            .split(|c: char| c == ',' || c.is_whitespace())
            .map(|t| t.trim())
            .filter(|t| !t.is_empty())
            .collect();
        self.sym_scope()
            .into_iter()
            .filter(|s| {
                tokens.is_empty() || tokens.iter().any(|n| contains_ignore_ascii_case(s, n))
            })
            .collect()
    }

    /// Search tokens that match no row in the current scope (paste-mistake surfacing).
    pub fn sym_unresolved_count(&self) -> usize {
        let tokens: Vec<&str> = self
            .sym_search
            .split(|c: char| c == ',' || c.is_whitespace())
            .map(|t| t.trim())
            .filter(|t| !t.is_empty())
            .collect();
        let scope = self.sym_scope();
        tokens
            .iter()
            .filter(|n| !scope.iter().any(|s| contains_ignore_ascii_case(s, n)))
            .count()
    }

    fn queue_action(&mut self, action: String) {
        if self.pending_actions.len() < 64 {
            self.pending_actions.push(action);
        } else {
            self.dropped_pending_actions += 1;
            eprintln!(
                "lab: pending-action queue full (64 entries) — dropped '{action}' ({} dropped total)",
                self.dropped_pending_actions
            );
        }
    }

    /// Drain pending user actions (host forwards them to the backend).
    pub fn drain_actions(&mut self) -> Vec<String> {
        std::mem::take(&mut self.pending_actions)
    }

    /// Drain only the stock-universe saves; every other queued action stays
    /// in order for its own consumer.
    pub fn drain_universe_actions(&mut self) -> Vec<String> {
        let (universe, rest): (Vec<String>, Vec<String>) =
            std::mem::take(&mut self.pending_actions)
                .into_iter()
                .partition(|a| a.starts_with("universe:"));
        self.pending_actions = rest;
        universe
    }

    pub fn set_mode(&mut self, mode: LabMode) {
        self.mode = mode;
    }

    pub fn set_filter(&mut self, filter: LibFilter) {
        self.filter = filter;
    }

    pub fn set_search(&mut self, search: &str) {
        self.search = search.to_lowercase();
    }

    pub fn set_tab(&mut self, tab: usize) {
        if tab < LAB_TABS.len() {
            self.tab = tab;
        }
    }

    /// A configuration change makes existing results outdated — never silent.
    pub fn edit_config<F: FnOnce(&mut LabConfig)>(&mut self, f: F) {
        f(&mut self.config);
        self.refresh_staleness();
    }

    pub fn refresh_staleness(&mut self) {
        if self.run != RunState::Complete {
            self.outdated = false;
            return;
        }
        let Some(fp) = &self.results_fingerprint else {
            self.outdated = false;
            return;
        };
        self.outdated = fp != &self.run_key();
    }

    /// Identity of the exact run inputs: display fingerprint plus strategy,
    /// direction mode and param socket values. All of them change results,
    /// so any of them must mark a completed run outdated — the display
    /// `fingerprint()` alone cannot see strategy/params.
    pub fn run_key(&self) -> String {
        let strategy = self
            .selected_strategy()
            .map(|s| s.name.as_str())
            .unwrap_or_default();
        let mut params = String::new();
        for p in &self.params {
            params.push_str(&p.key);
            params.push('=');
            params.push_str(&p.value);
            params.push(';');
        }
        format!(
            "{}|strategy={}|mode={}|params={}",
            self.config.fingerprint(),
            strategy,
            self.mode.kind(),
            params
        )
    }

    /// Engine bridge entry point: attach completed results for the CURRENT
    /// configuration fingerprint.
    pub fn apply_result(&mut self, results: LabResults) {
        // Snapshot the starting capital this run was executed with. Later
        // draft-capital edits must never rewrite an old result's ending
        // capital, so the number is frozen here, at landing time.
        self.run_capital =
            capital_number(&self.cfg_capital).or_else(|| capital_number(&self.config.capital));
        self.results_fingerprint = Some(self.run_key());
        if !self.trade_symbol.is_empty()
            && !results
                .trades
                .iter()
                .any(|r| r.symbol.eq_ignore_ascii_case(&self.trade_symbol))
        {
            self.trade_symbol.clear();
        }
        self.results = Some(results);
        self.run = RunState::Complete;
        self.terminal_run_id = self.terminal_run_id.max(self.active_run_id);
        self.clear_progress();
        self.outdated = false;
        // New data invalidates the index layer (same contract as a snapshot).
        self.rebuild_rank_view();
        self.rebuild_trade_view();
        // Auto-select row #1 in the Stock Inspector when normalized stock
        // metrics are available and no valid symbol is currently inspected.
        if self
            .results
            .as_ref()
            .is_some_and(|r| !r.stock_metrics.is_empty())
        {
            let keep = self.detail.as_ref().is_some_and(|d| {
                self.results
                    .as_ref()
                    .is_some_and(|r| r.ranking.iter().any(|row| row.symbol == d.symbol))
            });
            if !keep {
                if let Some(first_sym) = self
                    .rank
                    .view
                    .first()
                    .and_then(|&idx| self.results.as_ref()?.ranking.get(idx as usize))
                    .map(|row| row.symbol.clone())
                {
                    self.interaction_rank_picked(&first_sym);
                }
            }
        }
        self.stash_into_cache();
    }

    pub fn start_run(&mut self) -> bool {
        if !self.engine_wired || self.selected.is_none() {
            return false;
        }
        // A run already owns the job slot: a rapid second click must never
        // queue a duplicate backtest.
        if self.run.is_active() {
            return false;
        }
        // No valid shared snapshot (missing, stale, read-only, Apply in
        // flight) means no run. The acknowledged selection is the only one
        // a job may use.
        if self.universe_read_only
            || self.universe_apply_pending
            || !self.universe_stale_notice.is_empty()
            || self.universe_selected.is_empty()
        {
            return false;
        }
        self.clear_progress();
        self.run = RunState::Running;
        self.run_started_at = Some(std::time::Instant::now());
        self.local_elapsed_secs = 0.0;
        self.outdated = false;
        true
    }

    /// Begin a run with an explicit monotonically assigned identity in `Starting`.
    pub fn start_run_with_id(&mut self, run_id: u64) -> bool {
        if !self.start_run() {
            return false;
        }
        self.active_run_id = run_id;
        self.run = RunState::Starting;
        true
    }

    /// Bind the host-allocated sequence id to the currently active run.
    pub fn bind_active_run_id(&mut self, run_id: u64) {
        if run_id != 0 && self.run.is_active() {
            self.active_run_id = run_id;
        }
    }

    /// Confirm backend termination after cancellation (never shows false completion).
    pub fn cancel_run_confirmed(&mut self) {
        self.run = RunState::Cancelled;
        self.terminal_run_id = self.terminal_run_id.max(self.active_run_id);
        self.clear_progress();
    }

    /// Put an actionable reason in front of the operator when RUN was refused
    /// before any backend request could be sent.
    pub fn note_run_blocked(&mut self) {
        let reason = run_block_reason(self);
        if !reason.is_empty() {
            self.config_error = reason;
        }
    }

    pub fn fail_run(&mut self) {
        self.run = RunState::Failed;
        self.terminal_run_id = self.terminal_run_id.max(self.active_run_id);
        self.clear_progress();
    }

    /// Library rows after search + filter, paired with their true indices.
    pub fn visible_strategies(&self) -> Vec<(usize, &LabStrategy)> {
        let mut rows: Vec<(usize, &LabStrategy)> = self
            .strategies
            .iter()
            .enumerate()
            .filter(|(_, s)| match self.filter {
                LibFilter::All => true,
                LibFilter::Favorites => s.favorite,
                LibFilter::Recent => s.last_backtest != "—",
            })
            .filter(|(_, s)| {
                self.search.is_empty()
                    || contains_ignore_ascii_case(&s.name, &self.search)
                    || contains_ignore_ascii_case(&s.description, &self.search)
            })
            .collect();
        // Lowercase each name ONCE (cached key), not once per comparison:
        // sort comparators run O(n log n) times over the same strings.
        rows.sort_by_cached_key(|r| r.1.name.to_lowercase());
        rows
    }

    pub fn state_label(&self) -> (&'static str, Tone) {
        match self.run {
            RunState::Ready => ("● READY", Tone::Muted),
            RunState::Starting => ("● STARTING…", Tone::Warning),
            RunState::Running => ("● RUNNING…", Tone::Warning),
            RunState::Finalizing => ("● FINALIZING…", Tone::Warning),
            RunState::Cancelling => ("● CANCELLING…", Tone::Warning),
            RunState::Complete => ("✓ COMPLETE", Tone::Positive),
            RunState::Cancelled => ("■ CANCELLED", Tone::Warning),
            RunState::Failed => ("✕ FAILED", Tone::Negative),
        }
    }

    /// Borrow the results block for projection. Returning a reference (not a
    /// clone) is what keeps a frame O(viewport): a 50k-row ranking clone per
    /// frame cost more than the entire render (`spec §1/§13`).
    pub fn results_or_default(&self) -> &LabResults {
        static EMPTY: std::sync::OnceLock<LabResults> = std::sync::OnceLock::new();
        self.results
            .as_ref()
            .unwrap_or_else(|| EMPTY.get_or_init(LabResults::default))
    }
}

// ── projection: LabState -> flat render properties (testable) ──────────────

#[derive(Debug, Clone, PartialEq)]
pub struct LibRow {
    /// True library index (the Slint callback reports it back for selection).
    pub real_index: i32,
    pub name: String,
    pub description: String,
    pub state_label: String,
    pub state_tone: i32,
    pub favorite: bool,
    pub selected: bool,
    /// Associated-stock count for the selector's strategy dropdown.
    pub stock_count: i32,
    /// "registered" | "live-snapshot" | "none" (see LabStrategy::stocks).
    pub stock_source: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct KpiView {
    pub label: String,
    pub value: String,
    pub tone: i32,
    pub emphasized: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ParamView {
    pub key: String,
    pub label: String,
    pub value: String,
    pub minimum: String,
    pub maximum: String,
    pub decimals: i32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct DetailMetricView {
    pub label: String,
    pub value: String,
    /// Tone for the panel colour (0 neutral, 2 positive, 3 negative).
    pub tone: i32,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct DetailViewState {
    pub symbol: String,
    pub title: String,
    pub stats: String,
    pub caption: String,
    pub metrics: Vec<DetailMetricView>,
    pub equity: Vec<(f32, f32)>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct BoardCellView {
    pub symbol: String,
    pub text: String,
    pub best: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct BoardRowView {
    pub label: String,
    pub cells: Vec<BoardCellView>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MatrixRowView {
    pub key: String,
    pub buy: String,
    pub sell: String,
    pub winner: i32,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct CompareViewState {
    pub banner_verdict: String,
    pub banner_reason: String,
    pub banner_tone: i32,
    pub trade_summary: String,
    pub stale_notice: String,
    pub board_scope: String,
    pub board_leader: String,
    pub matrix: Vec<MatrixRowView>,
    pub board: Vec<BoardRowView>,
    pub board_symbols: Vec<String>,
    pub board_trades: Vec<String>,
    pub ranking: Vec<RankRow>,
    pub equity_buy: Vec<(f32, f32)>,
    pub equity_sell: Vec<(f32, f32)>,
    pub drawdown_buy: Vec<(f32, f32)>,
    pub drawdown_sell: Vec<(f32, f32)>,
    pub has_sides: bool,
}

/// Flat projection of a virtual window for the UI (`spec §12/§17`): the row
/// band, the scrollbar geometry and the observability counters. Every value is
/// derived in Rust so the UI never re-derives layout maths. Shared by the
/// ranking grid and the trade blotter — one projection shape, one engine.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct VirtualWindowView {
    /// Rows in the filtered+sorted dataset (the TRUE count — nothing hidden).
    pub total: i32,
    /// First rendered row (0-based into the dataset order).
    pub first: i32,
    /// Rendered rows (visible + overscan).
    pub count: i32,
    pub row_h: f32,
    pub viewport_h: f32,
    pub scroll_px: f32,
    pub max_scroll_px: f32,
    /// Scrollbar thumb size/offset in px (0 offset = hidden track).
    pub thumb_h: f32,
    pub thumb_y: f32,
    /// True when the dataset is taller than the viewport (draw the scrollbar).
    pub scrollable: bool,
    /// Cheap identity of the rendered band — the shell skips the model push
    /// when it is unchanged (`spec §3`: zero full-table re-render). Split in
    /// two 32-bit halves because Slint's `int` is i32.
    pub signature: (i32, i32),
    /// Rows rendered beyond the visible band — the overscan counter
    /// (`spec §18`).
    pub overscan: i32,
}

/// Backwards-compatible name for the ranking grid's projection.
pub type RankWindowView = VirtualWindowView;

/// Project any window into the flat UI shape, for ANY row type. The caller
/// supplies the signature function for its own row type (the ranking grid signs
/// symbols/P&L, the blotter signs the trade identity) — that is what makes the
/// engine shared without inventing a trait for two callers.
fn window_view<R>(
    window: &VirtualWindow,
    rendered: &[R],
    sign: impl Fn(&[R]) -> (i32, i32),
) -> VirtualWindowView {
    let (thumb_h, thumb_y) = window.thumb();
    let visible_rows = (window.viewport_h / window.row_h).ceil().max(1.0) as i32;
    VirtualWindowView {
        total: window.total as i32,
        first: window.first as i32,
        count: rendered.len() as i32,
        row_h: window.row_h,
        viewport_h: window.viewport_h,
        scroll_px: window.scroll_px,
        max_scroll_px: window.max_scroll(),
        thumb_h,
        thumb_y,
        scrollable: window.max_scroll() > 0.0,
        signature: sign(rendered),
        overscan: (rendered.len() as i32 - visible_rows).max(0),
    }
}

/// The selected trade, flattened for the detail panel. Every field comes from
/// the real record (`spec §2`: no invented facts).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct TradeDetailState {
    pub symbol: String,
    pub side: String,
    pub metrics: Vec<DetailMetricView>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct LabView {
    pub has_strategy: bool,
    pub name: String,
    pub description: String,
    pub tags: String,
    pub version: String,
    pub modified: String,
    pub last_backtest: String,
    pub state_label: String,
    pub state_tone: i32,
    pub mode: i32,
    pub outdated: bool,
    pub run_enabled: bool,
    /// Why RUN is disabled, shown next to the button (never only in a tooltip).
    pub run_hint: String,
    pub config_summary: String,
    pub universe: String,
    pub timeframe: String,
    pub dates: String,
    pub capital: String,
    pub show_results: bool,
    pub tabs_enabled: bool,
    pub tab: usize,
    pub kpis: Vec<KpiView>,
    /// The virtual window — the ONLY ranking rows the UI receives.
    pub ranking: Vec<RankRow>,
    pub ranking_ext: Vec<RankRowExt>,
    pub stock_unit: i32,
    pub stock_inspector: StockInspectorView,
    pub rank_window: RankWindowView,
    /// Trade blotter window: geometry, scrollbar and the band signature.
    pub trade_window: VirtualWindowView,
    /// Dataset position of the first rendered trade — the blotter numbers rows
    /// from the dataset, not from the window, so scrolling never renumbers.
    pub trade_number_offset: i32,
    /// True trade count in the current filter view (the blotter's honest total;
    /// never the rendered band).
    pub trade_total: i32,
    /// Blotter counter line ("412 trades · showing 401-427").
    pub trade_summary: String,
    pub trade_needle: String,
    pub trade_side_filter: i32,
    pub trade_result_filter: i32,
    pub trade_sort: i32,
    pub trade_sort_desc: bool,
    pub trade_sort_labels: Vec<String>,
    pub trade_symbols: Vec<String>,
    /// The ONE selected trade's facts, built on click (`spec §27`) — flattened
    /// for the panel, empty when nothing is selected.
    pub trade_detail: TradeDetailState,
    /// Complete projected state for the docked Trade Forensic Chart.
    pub forensic: TradeForensicView,
    pub trades: Vec<TradeRow>,
    pub equity: Vec<(f32, f32)>,
    pub equity_path: String,
    pub drawdown: Vec<(f32, f32)>,
    pub risk_notes: Vec<String>,
    pub library: Vec<LibRow>,
    pub empty_reason: String,
    pub summary_line: String,
    pub equity_caption: String,
    pub drawdown_caption: String,
    pub ranking_count: String,
    pub run_stop: bool,
    pub verdict_label: String,
    pub verdict_note: String,
    pub verdict_tone: i32,
    pub progress_label: String,
    pub code: String,
    pub dirty: bool,
    pub params: Vec<ParamView>,
    pub cfg_universe_csv: String,
    pub timeframes: Vec<String>,
    pub timeframe_index: i32,
    pub cfg_dates_start: String,
    pub cfg_dates_end: String,
    pub cfg_capital: String,
    pub config_error: String,
    pub rankby_labels: Vec<String>,
    pub rankby_current: i32,
    pub rank_search: String,
    pub rank_desc: bool,
    pub rank_heads: Vec<String>,
    pub trade_heads: Vec<String>,
    pub detail: Option<DetailViewState>,
    pub compare: CompareViewState,
    pub compare_side: i32,
    pub selected_trade: i32,
    pub trade_filters_active: bool,
    pub trade_symbol: String,
    pub run_label: String,
    pub is_compare: bool,
    pub sym_open: bool,
    pub sym_search: String,
    pub sym_button_line: String,
    pub sym_count_line: String,
    /// Compact draft count for the dialog header ("3 selected").
    pub sym_selected_line: String,
    /// Compact stock row under Reset/Save (saved universe of the selected strategy).
    pub universe_chips: Vec<String>,
    /// The selected strategy's PERSISTED universe (the saved stock row's chips).
    pub saved_universe_chips: Vec<String>,
    pub universe_exchange: String,
    pub universe_count_line: String,
    /// "clean" | "pending" | "saved" | "error" (drives the row's status text).
    pub universe_state: String,
    pub universe_error: String,
    pub sym_visible: Vec<String>,
    pub sym_visible_on: Vec<bool>,
    /// Exchange prefix per visible row (parallel to sym_visible).
    pub sym_visible_exchange: Vec<String>,
    /// Stock-source mode for the selector header: 0 = All Stocks
    /// (draft == whole universe), 1 = Strategy Stocks (named below),
    /// 2 = Custom Selection (anything else).
    pub sym_source_mode: i32,
    pub sym_source_strategy: String,
    /// Number of stocks configured for the loaded source strategy
    /// (0 = truly no stocks configured; drives the explicit empty message).
    pub sym_source_configured_count: i32,
    /// ALL registered strategies for the selector's searchable dropdown.
    pub sym_strategy_options: Vec<LibRow>,
    pub sym_strategy_search: String,
    /// Footer apply button label with the live draft count.
    pub sym_apply_label: String,
    // Reference-layout projection (see project() derivations).
    pub run_id: String,
    pub run_ts: String,
    pub cfg_hash: String,
    pub result_pnl: String,
    pub result_return: String,
    pub result_pnl_tone: i32,
    /// Canonical ending capital for the displayed run: immutable run
    /// capital + signed engine net P&L, existing money formatting.
    /// Empty = inputs genuinely unavailable (UI shows the missing state).
    pub ending_capital: String,
    /// The displayed run's starting capital label (frozen at landing).
    pub run_capital_label: String,
    /// Canonical max drawdown for the displayed run (same formatter as the
    /// KPI). Empty = unreported.
    pub max_drawdown: String,
    pub max_drawdown_tone: i32,
    /// Chart Y-axis tick labels (raw ranges before normalization).
    /// Empty = no series to label; the UI hides the tick.
    pub equity_y_max_label: String,
    pub equity_y_min_label: String,
    pub drawdown_y_max_label: String,
    pub drawdown_y_min_label: String,
    /// Editor-buffer dirtiness ONLY (universe dirtiness excluded).
    pub code_dirty: bool,
    /// Derived editor status presenter: 0 clean, 1 dirty, 2 compiling,
    /// 3 error. Exactly one group is ever presented.
    pub editor_status: i32,
    pub editor_status_label: String,
    pub result_exec_line: String,
    pub stale_exec_line: String,
    pub stale_cur_line: String,
    pub range_line: String,
    pub diag_show: bool,
    pub diag_title: String,
    pub diag_detail: String,
    pub diag_stale: bool,
    pub risk_gate_show: bool,
    pub risk_gate_text: String,
    pub lens: i32,
    pub strategy_count_line: String,
    pub editing_hint: String,
    pub studio_ref_pf: String,
    pub studio_source: String,
    pub equity_select: i32,
    /// Date-range projection of the ISO config fields: humans see
    /// "22 Sep 2026 — 22 Sep 2026" while the commit contract stays ISO
    /// (`dates-committed` → "dates:a:b" is untouched). `dates_error` is
    /// subtle inline validation — a bad range is flagged immediately, the
    /// user's selection is never destroyed.
    pub dates_human: String,
    pub dates_error: String,
    pub today_days: i32,
    /// Committed selection as calendar anchors (days since epoch, -1 unset)
    /// — Slint never parses ISO, it consumes these ints directly.
    pub dates_start_days: i32,
    pub dates_end_days: i32,
    pub date_bounds_hint: String,
    pub date_presets: Vec<LabPresetData>,
    // ── §02 CONFIGURE (three-row structured config) ──
    /// First ≤5 real timeframe labels for the segmented control; the rest stay
    /// reachable through the existing dropdown menu. Never hardcoded.
    pub tf_short: Vec<String>,
    /// Index of the selected timeframe inside `tf_short` (-1 = not in the
    /// short list, i.e. it lives behind the `▾ MORE` menu).
    pub tf_short_idx: i32,
    /// Range presets anchored on the real store bounds.
    pub range_presets: Vec<LabRangePresetData>,
    pub range_preset_idx: i32,
    /// "19 Sep 2019" / "18 Aug 2026" — formatted HERE so Slint never parses a
    /// date (`ai_memory.md` §22 single authority for date logic).
    pub range_from_human: String,
    pub range_to_human: String,
    /// True when the range ends at the last available bar (the live edge).
    pub range_to_live: bool,
    /// "1,684 DAYS" — the real span of the committed range.
    pub range_span_line: String,
    /// The timeframe the control shows. Resolved from the ladder + index, so
    /// the dropdown, the segmented cells and the control can never disagree
    /// about which granularity is selected.
    pub timeframe_label: String,
    /// The capital the run will use, formatted from the committed input — the
    /// same number the CAPITAL field shows, never a stale config echo.
    pub capital_label: String,
    /// `validate_form` bit 4 (capital > 0), surfaced next to the sub-row so
    /// the capital cell states the rule the kernel actually enforces.
    pub capital_ok: bool,
    /// "+522" when chips are capped, empty when every symbol is shown.
    pub chips_more_line: String,
    /// Validation rows for the run bar (pass / warn / fail), all from state.
    pub cfg_checks: Vec<LabCheckData>,
    pub coverage: CoverageView,
    /// What the completeness probe actually read. "VERIFIED" would overstate a
    /// bounded sample, so a sampled probe says so in the caption itself.
    pub cov_caption: String,
    // ── live run progress (every field derived from a measured event) ──
    pub prog_active: bool,
    pub prog_headline: String,
    pub prog_counts: String,
    pub prog_current: String,
    pub prog_stage: String,
    pub prog_stage_pct: f32,
    pub prog_elapsed: String,
    pub prog_eta: String,
    pub prog_speed: String,
    pub prog_throughput: String,
    pub prog_failed_line: String,
    pub prog_pct: f32,
    pub prog_cancelled: bool,
    pub prog_long: bool,
    /// "LONG-RUNNING" / "TAKING LONGER THAN USUAL" / "" — a state, not a verdict.
    pub prog_watchdog: String,
}

/// One quick-select preset for the date-range picker. Ranges are day anchors
/// (days since epoch) so the picker highlights/applies without string parsing.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LabPresetData {
    pub label: String,
    pub start_days: i32,
    pub end_days: i32,
    /// False when the preset's span starts before the store's first
    /// available bar — shown disabled with the coverage reason, never
    /// silently dropped or redirected to MAX.
    pub enabled: bool,
}

/// §02 date-range preset (`1Y 3Y 5Y 10Y MAX`), anchored on the real store
/// bounds. Same shape as the picker's [`LabPresetData`] — one struct, two
/// surfaces, so the two rows can never disagree about what a range means.
pub type LabRangePresetData = LabPresetData;

/// One §02 validation row. `kind` is the tone the screen paints:
/// 0 pass, 1 warning, 2 failure.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LabCheckData {
    pub label: String,
    pub kind: i32,
}

/// A measured coverage probe, before the kernel derives the percentage. The
/// window travels with the counts so `expected_bars` is computed against the
/// same window the backend counted.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CoverageMeasurement {
    pub symbols_total: u32,
    pub symbols_covering: u32,
    pub symbols_probed: u32,
    pub bars_present: u64,
    pub gaps: u32,
    pub start_days: i32,
    pub end_days: i32,
    pub tf_secs: i64,
    pub sampled: bool,
    /// The symbol the bar count belongs to.
    pub anchor: String,
    /// Identity-resolution failures across the whole selection.
    pub resolution_errors: u32,
    /// Store read failures among probed symbols.
    pub read_errors: u32,
}

/// §02 completeness strip, flattened for the screen. `on == false` means
/// "not measured" — the strip is hidden, never painted at 0%.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CoverageView {
    pub pct: i32,
    pub note: String,
    pub kind: i32,
    pub on: bool,
}

// Civil-date arithmetic (Howard Hinnant's algorithm, std-only). Date math is
// view-model bookkeeping, not financial logic — it stays here so Slint keeps
// only presentation state (§22: one authority per value).
fn leap_year(y: i64) -> bool {
    (y % 4 == 0 && y % 100 != 0) || y % 400 == 0
}

fn days_in_month(y: i64, m: i64) -> i64 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        _ => {
            if leap_year(y) {
                29
            } else {
                28
            }
        }
    }
}

/// Days since 1970-01-01 for a civil date (validates calendar ranges).
fn parse_iso_days(s: &str) -> Option<i64> {
    let b: Vec<char> = s.chars().collect();
    if b.len() != 10
        || b[4] != '-'
        || b[7] != '-'
        || !b
            .iter()
            .enumerate()
            .all(|(i, c)| i == 4 || i == 7 || c.is_ascii_digit())
    {
        return None;
    }
    let y: i64 = s[0..4].parse().ok()?;
    let m: i64 = s[5..7].parse().ok()?;
    let d: i64 = s[8..10].parse().ok()?;
    if !(1970..=2099).contains(&y) || !(1..=12).contains(&m) || d < 1 || d > days_in_month(y, m) {
        return None;
    }
    let yy = if m <= 2 { y - 1 } else { y };
    let era = (if yy >= 0 { yy } else { yy - 399 }) / 400;
    let yoe = yy - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Some(era * 146097 + doe - 719468)
}

/// Inverse of [`parse_iso_days`]: days since epoch → civil (y, m, d).
fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719468;
    let era = (if z >= 0 { z } else { z - 146096 }) / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn human_from_days(z: i64) -> String {
    const MONTHS: [&str; 12] = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    let (y, m, d) = civil_from_days(z);
    format!("{d} {} {y}", MONTHS[(m - 1) as usize])
}

/// Today at UTC midnight, in days since epoch (stable within a session; the
/// picker only needs it to anchor the calendar view).
fn today_days_raw() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64 / 86400)
        .unwrap_or(0)
}

/// `months` back from `z`, clamped to the shorter month (Jan 31 − 1M = Dec 31).
fn sub_months(z: i64, months: i64) -> i64 {
    let (y, m, d) = civil_from_days(z);
    let total = y * 12 + (m - 1) - months;
    let ny = total.div_euclid(12);
    let nm = total.rem_euclid(12) + 1;
    let nd = d.min(days_in_month(ny, nm));
    iso_days_from_civil(ny, nm, nd)
}

fn iso_days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let yy = if m <= 2 { y - 1 } else { y };
    let era = (if yy >= 0 { yy } else { yy - 399 }) / 400;
    let yoe = yy - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn year_start_days(z: i64) -> i64 {
    let (y, _, _) = civil_from_days(z);
    iso_days_from_civil(y, 1, 1)
}

/// Quick-select presets ending today (brief §8: kept subtle — five entries,
/// no exhaustive list).
fn date_presets_for(today: i64) -> Vec<LabPresetData> {
    picker_presets(today, -1, -1)
}

/// Date-picker presets anchored on the store's UNION bounds, plus a `Common`
/// overlap preset for heterogeneous IPO universes. Every duration span ends at
/// `union_last`; a preset reaching before `union_first` stays visible but
/// disabled. `Common` is enabled only when there is both a valid overlap and
/// staggered start dates (`union_first < common_first`).
#[allow(clippy::too_many_arguments)]
fn picker_presets_with_common(
    today: i64,
    union_first: i64,
    union_last: i64,
    common_first: i64,
    common_last: i64,
    has_common_overlap: bool,
    has_staggered_starts: bool,
) -> Vec<LabPresetData> {
    let end = if union_last >= union_first && union_last > 0 {
        union_last
    } else {
        today
    };
    let known = union_first > 0 && union_last >= union_first;
    let mk = |label: &str, months: i64| {
        let start = sub_months(end, months);
        LabPresetData {
            label: label.to_string(),
            start_days: start.max(if known { union_first } else { start }) as i32,
            end_days: end as i32,
            enabled: !known || start >= union_first,
        }
    };
    let mut out = vec![
        mk("1M", 1),
        mk("3M", 3),
        mk("6M", 6),
        mk("1Y", 12),
        mk("3Y", 36),
        mk("5Y", 60),
        mk("10Y", 120),
    ];
    out.push(LabPresetData {
        label: "MAX".to_string(),
        start_days: if known {
            union_first as i32
        } else {
            end as i32
        },
        end_days: end as i32,
        enabled: known,
    });
    let common_valid = known
        && has_common_overlap
        && has_staggered_starts
        && common_first > 0
        && common_last >= common_first;
    out.push(LabPresetData {
        label: "Common".to_string(),
        start_days: if common_valid {
            common_first as i32
        } else {
            end as i32
        },
        end_days: if common_valid {
            common_last as i32
        } else {
            end as i32
        },
        enabled: common_valid,
    });
    out
}

/// Date-picker presets anchored on the store's real bounds: every span
/// ends at the last available bar; a preset reaching before the first
/// available bar stays visible but disabled (never dropped, never
/// silently clamped onto MAX). Unknown bounds fall back to today-
/// anchored spans (legacy behaviour) with MAX/Common disabled.
fn picker_presets(today: i64, first: i64, last: i64) -> Vec<LabPresetData> {
    picker_presets_with_common(today, first, last, first, last, false, false)
}

/// §02 date-range presets, anchored on the REAL store bounds.
///
/// Every entry ends at the last available bar, so switching presets never
/// moves the END of the experiment behind the user's back: `1Y 3Y 5Y 10Y MAX`.
/// A year preset whose span reaches before the first available bar is
/// dropped, so it never duplicates `MAX` under a different label.
///
/// `first_avail`/`last_avail` are day anchors from the backend's real
/// `date_range()`; unknown bounds (`<= 0`) yield no presets at all, because a
/// preset that cannot be placed against real data is an invented control.
pub fn range_presets_for(first_avail: i64, last_avail: i64) -> Vec<LabRangePresetData> {
    if first_avail <= 0 || last_avail < first_avail {
        return Vec::new();
    }
    let end = last_avail;
    let mut presets: Vec<LabRangePresetData> = [(1i64, "1Y"), (3, "3Y"), (5, "5Y"), (10, "10Y")]
        .iter()
        .filter_map(|(years, label)| {
            let want = sub_months(end, years * 12);
            if want < first_avail {
                return None;
            }
            Some(LabRangePresetData {
                label: (*label).to_string(),
                start_days: want as i32,
                end_days: end as i32,
                enabled: true,
            })
        })
        .collect();
    presets.push(LabRangePresetData {
        label: "MAX".to_string(),
        start_days: first_avail as i32,
        end_days: end as i32,
        enabled: true,
    });
    presets
}

/// `seconds` → `MM:SS` (or `HH:MM:SS`). A dash for an unknown duration —
/// "we have no measurement" must never render as `00:00`.
pub fn clock_label(seconds: f64) -> String {
    if !seconds.is_finite() || seconds < 0.0 {
        return "—".to_string();
    }
    let total = seconds.round() as u64;
    let (h, m, s) = (total / 3600, (total % 3600) / 60, total % 60);
    if h > 0 {
        format!("{h}:{m:02}:{s:02}")
    } else {
        format!("{m:02}:{s:02}")
    }
}

/// Day anchor → `YYYY-MM-DD` (the inverse of [`parse_iso_days`]).
fn iso_from_days(z: i64) -> String {
    let (y, m, d) = civil_from_days(z);
    format!("{y:04}-{m:02}-{d:02}")
}

/// Days in an inclusive range, for the honest `N DAYS` span caption.
pub fn span_days(start: i64, end: i64) -> i64 {
    if start < 0 || end < start {
        0
    } else {
        end - start + 1
    }
}

/// Fixed ranking-row height in logical pixels. The stable-layout contract
/// (`spec §12`): with a constant height the virtual scroll height is exact and
/// the window arithmetic is integer, so no row can ever be half-drawn.
pub const RANK_ROW_H: f32 = 40.0;
/// Viewport height in logical pixels — the ~10-row initial window the spec
/// asks for. Rows beyond it are reachable by scrolling, never hidden.
pub const RANK_VIEWPORT_H: f32 = RANK_ROW_H * 10.0;
/// Trade-row height: one line, so the blotter is denser than the ranking grid.
pub const TRADE_ROW_H: f32 = 28.0;
/// Trade viewport — ~14 rows, the window the spec asks for.
pub const TRADE_VIEWPORT_H: f32 = TRADE_ROW_H * 14.0;
/// Overscan bounds (`spec §2`): idle keeps 2 rows of slack, a fast flick
/// pre-renders up to 8 so the frame never waits for a row.
const RANK_OVERSCAN_MIN: usize = 2;
const RANK_OVERSCAN_MAX: usize = 8;

/// ONE windowing engine for every large table in the Lab (`spec §36/§40`:
/// reuse the existing data layer instead of a second bespoke implementation).
///
/// Pipeline:
/// ```text
/// FULL DATA (owned by the snapshot: results.ranking / results.trades)
///   -> view: Vec<u32>       (filter + sort as INDICES, never row clones)
///   -> first/count          (VISIBLE RANGE + ADAPTIVE OVERSCAN)
///   -> LabView rows         (the only rows the UI ever receives)
/// ```
/// The index layer is rebuilt on data/filter/sort changes only — never per
/// frame, never per scroll notch — so scrolling is pure arithmetic. One engine
/// now serves the ranking grid AND the trade blotter, so both share the same
/// window arithmetic, overscan policy and scrollbar maths.
#[derive(Debug, Clone, PartialEq)]
pub struct VirtualWindow {
    /// Sorted order over all rows in the dataset (row indices).
    pub order: Vec<u32>,
    /// Sorted+filtered order over the dataset (row indices).
    pub view: Vec<u32>,
    /// Rows in `view` (the true count, never a truncated one).
    pub total: usize,
    /// First rendered row (into `view`).
    pub first: usize,
    /// Rendered rows (visible + overscan).
    pub count: usize,
    /// Scroll offset in px, always inside `[0, max_scroll]`.
    pub scroll_px: f32,
    /// Viewport height in px (updated by the UI on resize).
    pub viewport_h: f32,
    /// Row height in px — fixed per table, the stable-layout contract.
    pub row_h: f32,
    /// Smoothed last-frame delta (px) — drives the adaptive overscan.
    velocity: f32,
    /// Identity of the data the index layer was built from; a mismatch forces a
    /// rebuild (`spec §7` invalidation instead of eager recompute).
    key: ViewKey,
}

/// What the index layer was built from. Cheap to compare, complete enough that
/// a stale view is impossible. `criterion`/`desc` are the sort; `filter_a` and
/// `filter_b` carry the two extra dimensions a table may filter on (the trade
/// blotter's side and result filters leave them at -1). `fingerprint` is the
/// content identity of the sort keys themselves: a re-run that returns the
/// SAME row count with different values must still re-sort, while a poll
/// echoing identical data keeps the fast no-re-sort path (same precedent as
/// `trade_signature`).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct ViewKey {
    pub rows: usize,
    pub search: String,
    pub criterion: i32,
    pub desc: bool,
    pub filter_a: i32,
    pub filter_b: i32,
    /// Third filter dimension (the blotter's COMPARE side segment); -1 when the
    /// table has no such dimension.
    pub filter_c: i32,
    pub fingerprint: u64,
}

/// Backwards-compatible name: the ranking grid was the first table to need it.
pub type RankWindow = VirtualWindow;

impl Default for VirtualWindow {
    fn default() -> Self {
        Self {
            order: Vec::new(),
            view: Vec::new(),
            total: 0,
            first: 0,
            count: 0,
            scroll_px: 0.0,
            viewport_h: RANK_VIEWPORT_H,
            row_h: RANK_ROW_H,
            velocity: 0.0,
            key: ViewKey::default(),
        }
    }
}

/// Does this trade belong in the current filter view? One allocation-free pass
/// per row, over the COMPLETE dataset (`spec §9`). The needle matches the stock
/// and the exit reason — the two fields a user actually searches a blotter by.
/// `compare_side` is the COMPARE segment filter (view-local, existing contract).
fn trade_matches(
    row: &TradeRow,
    needle: &str,
    selected_symbol: &str,
    side: i32,
    result: i32,
    compare_side: i32,
) -> bool {
    if !selected_symbol.is_empty() && !row.symbol.eq_ignore_ascii_case(selected_symbol) {
        return false;
    }
    if side == TRADE_SIDE_LONG && !row.side.eq_ignore_ascii_case("LONG") {
        return false;
    }
    if side == TRADE_SIDE_SHORT && !row.side.eq_ignore_ascii_case("SHORT") {
        return false;
    }
    if compare_side == 1 && !row.side.eq_ignore_ascii_case("LONG") {
        return false;
    }
    if compare_side == 2 && !row.side.eq_ignore_ascii_case("SHORT") {
        return false;
    }
    if result == TRADE_RESULT_WIN && row.pnl_tone != Tone::Positive {
        return false;
    }
    if result == TRADE_RESULT_LOSS && row.pnl_tone != Tone::Negative {
        return false;
    }
    needle.is_empty()
        || contains_ignore_ascii_case(&row.symbol, needle)
        || contains_ignore_ascii_case(&row.reason, needle)
}

/// Build a single continuous SVG polyline path (`M ... L ...`) in
/// `0..width × 0..height` so Slint renders an unbroken curve in 1 draw call.
fn build_curve_path(points: &[(f32, f32)], width: f32, height: f32) -> String {
    if points.len() < 2 {
        return String::new();
    }
    use std::fmt::Write;
    let mut out = String::with_capacity(points.len() * 18);
    for (i, &(x, y)) in points.iter().enumerate() {
        let sx = x.clamp(0.0, 1.0) * width;
        let sy = (1.0 - y.clamp(0.0, 1.0)) * height;
        if i == 0 {
            let _ = write!(out, "M {sx:.1} {sy:.1}");
        } else {
            let _ = write!(out, " L {sx:.1} {sy:.1}");
        }
    }
    out
}

/// Sort trade INDICES by the chosen column. The numeric path builds a
/// `(key, index)` array so the compare never chases a pointer into the dataset
/// and the index acts as a deterministic tiebreaker (`spec §6/§10`). String
/// columns (`Stock`, `Reason`) keep in-group trades chronologically ordered
/// by Entry time ascending in BOTH directions (NaN sinks).
fn sort_trade_indices(view: Vec<u32>, rows: &[TradeRow], sort: i32, desc: bool) -> Vec<u32> {
    if sort == TRADE_SORT_SYMBOL || sort == TRADE_SORT_REASON {
        let mut sorted = view;
        sorted.sort_by(|a, b| {
            let ra = &rows[*a as usize];
            let rb = &rows[*b as usize];
            let primary = if sort == TRADE_SORT_SYMBOL {
                ra.symbol.cmp(&rb.symbol)
            } else {
                ra.reason.cmp(&rb.reason)
            };
            let primary = if desc { primary.reverse() } else { primary };
            let ta = if ra.sort[0].is_nan() {
                f64::INFINITY
            } else {
                ra.sort[0]
            };
            let tb = if rb.sort[0].is_nan() {
                f64::INFINITY
            } else {
                rb.sort[0]
            };
            primary.then(ta.total_cmp(&tb)).then(a.cmp(b))
        });
        return sorted;
    }
    let field = sort.max(0) as usize;
    let mut keyed: Vec<(f64, u32)> = view
        .into_iter()
        .filter_map(|index| {
            let row = rows.get(index as usize)?;
            // NaN (a missing value) sinks in BOTH directions, so a row with no
            // recorded value never outranks a real one.
            let raw = row.sort.get(field).copied().unwrap_or(f64::NAN);
            let key = if raw.is_nan() {
                if desc {
                    f64::NEG_INFINITY
                } else {
                    f64::INFINITY
                }
            } else {
                raw
            };
            Some((key, index))
        })
        .collect();
    keyed.sort_unstable_by(|a, b| {
        let order = a.0.total_cmp(&b.0).then(a.1.cmp(&b.1));
        if desc {
            order.reverse()
        } else {
            order
        }
    });
    keyed.into_iter().map(|(_, index)| index).collect()
}

/// Identity of a rendered trade band, so the shell can skip the model push when
/// the blotter did not change (`spec §3`).
fn trade_signature(rows: &[TradeRow], total: usize, scroll_px: f32) -> (i32, i32) {
    let mut hash = 0x9e37_79b9_7f4a_7c15u64 ^ total as u64;
    hash ^= (scroll_px * 64.0) as u64;
    for row in rows {
        for part in [
            row.symbol.as_str(),
            row.side.as_str(),
            row.entry.as_str(),
            row.exit.as_str(),
            row.entry_px.as_str(),
            row.exit_px.as_str(),
            row.pnl.as_str(),
            row.r.as_str(),
            row.bars.as_str(),
            row.reason.as_str(),
        ] {
            for byte in part.as_bytes() {
                hash ^= *byte as u64;
                hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
            }
        }
    }
    ((hash >> 32) as i32, hash as i32)
}

/// Chips shown next to the universe control. A presentation cap only — every
/// symbol stays in the data layer, the selector and the run request; the count
/// next to the chips states the true total.
pub const UNIVERSE_CHIP_CAP: usize = 6;

/// Cells in the §02 timeframe segmented control. The rest of the REAL ladder
/// stays reachable through the existing dropdown — a cap on the row, never on
/// the data. Four (not five) because the TIMEFRAME column physically cannot
/// fit six cells without eliding every label, which is the layout bug this
/// cap exists to prevent.
pub const TF_SHORT_CAP: usize = 4;

/// Symbols a coverage probe reads by default. A full 527-symbol bar count is a
/// full store scan, so the default is bounded and the screen says so.
pub const COVERAGE_SAMPLE_SYMBOLS: usize = 24;

/// Count the symbols in a comma CSV ("", "A", "A,B" -> 0, 1, 2). Done where
/// the CSV is adopted, never in the frame path.
fn count_symbols(csv: &str) -> usize {
    csv.split(',')
        .filter(|symbol| !symbol.trim().is_empty())
        .count()
}

/// ASCII case-insensitive substring test without allocating. Tickers are ASCII
/// by contract (the whole market vocabulary is), and this keeps a keystroke's
/// filter pass allocation-free over 100k rows.
fn contains_ignore_ascii_case(haystack: &str, needle: &str) -> bool {
    if needle.is_empty() {
        return true;
    }
    let hay = haystack.as_bytes();
    let pat = needle.as_bytes();
    if pat.len() > hay.len() {
        return false;
    }
    hay.windows(pat.len()).any(|window| {
        window
            .iter()
            .zip(pat)
            .all(|(a, b)| a.eq_ignore_ascii_case(b))
    })
}

fn mix_sort_hash(hash: u64, value: u64) -> u64 {
    (hash ^ value).wrapping_mul(0x0000_0100_0000_01b3)
}

/// Content identity of the ranking sort keys. Row COUNT alone cannot prove
/// the cached order is still valid: a re-run over the same universe returns
/// the same count with new values, and the old index order would then rank
/// the new rows by the previous run's values. `None` criterion = identity
/// order, where values cannot stale anything (0).
fn rank_order_fingerprint(rows: &[RankRow], criterion: Option<usize>) -> u64 {
    let Some(field) = criterion else { return 0 };
    let mut hash = 0xcbf2_9ce4_8422_2325u64 ^ rows.len() as u64;
    for row in rows {
        let raw = row.sort.get(field).copied().unwrap_or(f64::NAN);
        let flagged = if row.unranked {
            0x9e37_79b9_7f4a_7c15
        } else {
            0
        };
        hash = mix_sort_hash(hash, raw.to_bits() ^ flagged);
    }
    hash
}

/// Same content identity for the trade blotter, over whichever column the
/// sort reads (numeric keys, or the symbol strings for the symbol column).
fn trade_order_fingerprint(rows: &[TradeRow], sort: i32) -> u64 {
    let mut hash = 0xcbf2_9ce4_8422_2325u64 ^ rows.len() as u64;
    if sort == TRADE_SORT_SYMBOL || sort == TRADE_SORT_REASON {
        for row in rows {
            let text = if sort == TRADE_SORT_SYMBOL {
                row.symbol.as_bytes()
            } else {
                row.reason.as_bytes()
            };
            for byte in text {
                hash = mix_sort_hash(hash, u64::from(*byte));
            }
            hash = mix_sort_hash(hash, 0xff);
            hash = mix_sort_hash(hash, row.sort[0].to_bits());
        }
        return hash;
    }
    let field = sort.max(0) as usize;
    for row in rows {
        let raw = row.sort.get(field).copied().unwrap_or(f64::NAN);
        hash = mix_sort_hash(hash, raw.to_bits());
    }
    hash
}

impl VirtualWindow {
    /// Rebuild the index layer for the current data/filter/sort. O(N) over
    /// INDICES with cached keys — no row clone, no display-string compare
    /// (`spec §6/§7`). Called on data arrival and on filter/sort edits, never
    /// from the frame path.
    pub fn rebuild(
        &mut self,
        rows: &[RankRow],
        search: &str,
        criterion: Option<usize>,
        desc: bool,
    ) {
        let previous = self.key.clone();
        let key = ViewKey {
            rows: rows.len(),
            search: search.trim().to_string(),
            criterion: criterion.map_or(-1, |c| c as i32),
            desc,
            filter_a: -1,
            filter_b: -1,
            filter_c: -1,
            fingerprint: rank_order_fingerprint(rows, criterion),
        };
        // The order only changes when the DATA or the SORT changes. A keystroke
        // filters the existing order instead of re-sorting it (`spec §15/§16`),
        // so typing never reorders what the user is reading. DATA identity is
        // the sort-key fingerprint, not the row count: a same-count re-run
        // with new values must re-sort, an identical poll echo must not.
        let order_changed = self.order.len() != rows.len()
            || previous.rows != key.rows
            || previous.criterion != key.criterion
            || previous.desc != key.desc
            || previous.fingerprint != key.fingerprint;

        if order_changed {
            let all_indices: Vec<u32> = (0..rows.len() as u32).collect();
            if let Some(field) = criterion {
                let descending = desc;
                let mut keyed: Vec<(f64, u32)> = all_indices
                    .into_iter()
                    .filter_map(|index| {
                        let row = rows.get(index as usize)?;
                        let raw = row.sort[field];
                        let key = if row.unranked {
                            if descending {
                                f64::NEG_INFINITY
                            } else {
                                f64::INFINITY
                            }
                        } else {
                            raw
                        };
                        Some((key, index))
                    })
                    .collect();
                keyed.sort_unstable_by(|a, b| {
                    let order = a.0.total_cmp(&b.0).then(a.1.cmp(&b.1));
                    if descending {
                        order.reverse()
                    } else {
                        order
                    }
                });
                self.order = keyed.into_iter().map(|(_, index)| index).collect();
            } else {
                self.order = all_indices;
            }
        }

        let needle = key.search.as_str();
        let view: Vec<u32> = if needle.is_empty() {
            self.order.clone()
        } else {
            self.order
                .iter()
                .copied()
                .filter(|&index| contains_ignore_ascii_case(&rows[index as usize].symbol, needle))
                .collect()
        };
        self.set_view(view, key);
    }

    /// What the current index layer was built from — the caller compares this
    /// to decide whether a filter/sort edit needs a re-sort or only a re-filter.
    pub fn key(&self) -> ViewKey {
        self.key.clone()
    }

    /// Adopt a freshly built index layer (shared by every table's rebuild).
    pub fn set_view(&mut self, view: Vec<u32>, key: ViewKey) {
        self.view = view;
        self.total = self.view.len();
        self.key = key;
        self.clamp_scroll();
        // Lay out immediately: a fresh dataset or a filter edit must be VISIBLE
        // without waiting for a scroll notch.
        self.layout();
    }

    /// Largest legal scroll offset for the current window.
    pub fn max_scroll(&self) -> f32 {
        let content = self.total as f32 * self.row_h;
        (content - self.viewport_h).max(0.0)
    }

    fn clamp_scroll(&mut self) {
        self.scroll_px = self.scroll_px.clamp(0.0, self.max_scroll());
    }

    /// Recompute `first`/`count` for the current scroll offset and velocity.
    /// O(1) — this is the only per-frame work the table does.
    pub fn layout(&mut self) {
        let visible_rows = (self.viewport_h / self.row_h).ceil().max(1.0) as usize;
        // Adaptive overscan from scroll speed: a flick pre-renders more rows so
        // a fast scroll never waits, and an idle table shrinks back (`spec §2`).
        // The speed term is clamped BEFORE the add: a huge velocity (an
        // End-key jump) must not overflow the band arithmetic.
        let speed_rows =
            ((self.velocity.abs() / self.row_h).ceil().max(0.0) as usize).min(RANK_OVERSCAN_MAX);
        let overscan = (RANK_OVERSCAN_MIN + speed_rows).min(RANK_OVERSCAN_MAX);
        let anchor = (self.scroll_px / self.row_h).floor().max(0.0) as usize;
        let first = anchor.saturating_sub(overscan);
        let last = (anchor + visible_rows + overscan).min(self.total);
        self.first = first.min(self.total);
        self.count = last.saturating_sub(self.first);
    }

    /// Scroll by a delta in px (wheel notch or drag). Clamped, so rapid
    /// TOP -> BOTTOM -> TOP can never leave the window outside the data
    /// (`spec §11`).
    pub fn scroll_by(&mut self, delta_px: f32) {
        if !delta_px.is_finite() {
            return;
        }
        self.velocity = delta_px;
        self.scroll_px += delta_px;
        self.clamp_scroll();
        self.layout();
    }

    /// Absolute scroll (scrollbar drag, keyboard Home/End).
    pub fn scroll_to(&mut self, px: f32) {
        if !px.is_finite() {
            return;
        }
        self.velocity = 0.0;
        self.scroll_px = px;
        self.clamp_scroll();
        self.layout();
    }

    /// Viewport height changed (window resize): re-clamp so the content can
    /// never leave a gap under the header.
    pub fn set_viewport(&mut self, height: f32) {
        if !height.is_finite() || height <= 0.0 {
            return;
        }
        self.viewport_h = height;
        self.clamp_scroll();
        self.layout();
    }

    /// Scrollbar thumb geometry in px (`spec §12`: stable, derived, never
    /// guessed by the UI).
    pub fn thumb(&self) -> (f32, f32) {
        let content = self.total as f32 * self.row_h;
        if content <= self.viewport_h || self.total == 0 {
            return (self.viewport_h, 0.0);
        }
        let size = (self.viewport_h * self.viewport_h / content).max(24.0);
        let travel = self.viewport_h - size;
        let offset = if self.max_scroll() > 0.0 {
            travel * (self.scroll_px / self.max_scroll())
        } else {
            0.0
        };
        (size, offset)
    }
}

fn placeholder_kpis() -> Vec<KpiView> {
    // legacy MetricsTiles keys (no SORTINO — the tile grid never had one) and
    // the tile missing glyph ("--").
    [
        "NET P&L",
        "TRADES",
        "WIN RATE",
        "PF",
        "EXPECTANCY",
        "MAX DD",
        "SHARPE",
        "AVG TRADE",
    ]
    .iter()
    .map(|label| KpiView {
        label: (*label).to_string(),
        value: "--".to_string(),
        tone: Tone::Muted.kind(),
        emphasized: *label == "NET P&L",
    })
    .collect()
}

/// Whole rupees with thousands separators, e.g. 10000.0 → "10,000" (mirrors
/// the backend's `f"₹{capital:,.0f}"` echo — Rust format strings have no
/// numeric grouping).
/// Numeric value of a capital echo ("₹10,00,000", "10000", "25000.50").
/// Display grouping/currency is presentation; the run snapshot needs the
/// number itself. Non-finite or unparseable text yields `None`.
fn capital_number(raw: &str) -> Option<f64> {
    let digits: String = raw
        .chars()
        .filter(|c| c.is_ascii_digit() || *c == '.' || *c == '-')
        .collect();
    digits.parse::<f64>().ok().filter(|v| v.is_finite())
}

/// The one max-drawdown formatter (KPI + Overview + Analytics share it):
/// magnitude percent, 2 decimals, minus sign only when the rounded value
/// is actually negative — a true 0.00% never renders as "-0.00%".
fn fmt_max_dd(pct: f64) -> String {
    let magnitude = pct.abs();
    if magnitude < 0.005 {
        "0.00%".to_string()
    } else {
        format!("-{magnitude:.2}%")
    }
}

/// Signed percent with explicit sign for return-% axis ticks.
fn fmt_signed_pct(pct: f64) -> String {
    if pct.abs() < 0.005 {
        "0.00%".to_string()
    } else {
        format!("{pct:+.2}%")
    }
}

/// The chart series for the selected equity mode, normalized 0..1 from
/// the mode's raw values, plus the mode's raw (min, max) for axis labels.
/// Modes: 0 account Equity (₹), 1 Cumulative P&L (₹, equity − start),
/// 2 Return % ((equity/start − 1) × 100). Legacy results without a raw
/// series keep their stored normalized points and account range.
fn equity_mode_series(
    results: &LabResults,
    mode: i32,
    run_capital: Option<f64>,
) -> (Vec<(f32, f32)>, Option<(f64, f64)>) {
    if results.equity_raw.len() < 2 {
        return (results.equity.clone(), results.equity_y);
    }
    let start = results
        .equity_raw
        .first()
        .copied()
        .filter(|v| v.is_finite())
        .or(run_capital.filter(|v| v.is_finite()))
        .unwrap_or(0.0);
    let values: Vec<f64> = match mode {
        1 => results.equity_raw.iter().map(|v| v - start).collect(),
        2 => {
            if start == 0.0 {
                return (results.equity.clone(), results.equity_y);
            }
            results
                .equity_raw
                .iter()
                .map(|v| (v / start - 1.0) * 100.0)
                .collect()
        }
        _ => results.equity_raw.clone(),
    };
    let finite: Vec<f64> = values.into_iter().filter(|v| v.is_finite()).collect();
    if finite.len() < 2 {
        return (Vec::new(), None);
    }
    let lo = finite.iter().cloned().fold(f64::INFINITY, f64::min);
    let hi = finite.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
    let span = (hi - lo).max(1e-9);
    let n = finite.len() - 1;
    let pts = finite
        .iter()
        .enumerate()
        .map(|(i, v)| (i as f32 / n as f32, ((v - lo) / span) as f32))
        .collect();
    (pts, Some((lo, hi)))
}

/// Signed-percent axis tick (drawdown series values are already signed,
/// e.g. -76.10). A true zero never renders as "-0.00%".
fn fmt_dd_signed(pct: f64) -> String {
    if pct.abs() < 0.005 {
        "0.00%".to_string()
    } else {
        format!("{pct:.2}%")
    }
}

fn grouped_whole(value: f64) -> String {
    let whole = value.round();
    let digits = whole.abs().to_string();
    let mut grouped = String::new();
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            grouped.push(',');
        }
        grouped.push(ch);
    }
    if whole < 0.0 {
        format!("-{grouped}")
    } else {
        grouped
    }
}

/// legacy `t.semantic`: positive → Positive, negative → Negative, zero →
/// Neutral, missing → Muted.
fn semantic_tone(value: Option<f64>) -> Tone {
    match value {
        None => Tone::Muted,
        Some(v) if v > 0.0 => Tone::Positive,
        Some(v) if v < 0.0 => Tone::Negative,
        _ => Tone::Neutral,
    }
}

/// legacy `_compare_cell` (board cells): kind-formatted backend numbers.
fn compare_cell(kind: &str, value: Option<f64>) -> String {
    match value {
        None => "--".to_string(),
        Some(v) => match kind {
            "money" => inr_signed(Some(v)),
            "pct" => format!("{v:+.2}%"),
            "rate" => format!("{:.1}%", v * 100.0),
            "dd" => format!("-{v:.2}%"),
            "count" => format!("{}", v as i64),
            _ => format!("{v:.2}"),
        },
    }
}

/// Identity of a rendered band. The shell compares it with the value the UI
/// currently holds and skips the whole model push when nothing changed
/// (`spec §3`: an unrelated state change must not re-render the table). Returned
/// as two 32-bit halves because Slint's `int` is i32 and a 64-bit signature must
/// survive the trip exactly.
fn ranking_signature(rows: &[RankRow], total: usize, scroll_px: f32) -> (i32, i32) {
    let mut hash = 0xcbf2_9ce4_8422_2325u64 ^ total as u64;
    hash ^= (scroll_px * 64.0) as u64;
    for row in rows {
        for part in [
            row.symbol.as_str(),
            row.pnl.as_str(),
            row.ret.as_str(),
            row.trades.as_str(),
            row.win.as_str(),
            row.pf.as_str(),
            row.dd.as_str(),
            row.sharpe.as_str(),
        ] {
            for byte in part.as_bytes() {
                hash ^= *byte as u64;
                hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
            }
        }
    }
    ((hash >> 32) as i32, hash as i32)
}

/// Criterion index -> `RankRow::sort` field. `RANKBY_HEADER` already maps the
/// criterion box to its `RANK_HEADERS` column, and the two leading columns
/// ("#", "SYMBOL") are not sortable metrics, so the mapping is derived instead
/// of duplicated. `None` = an out-of-range box (honest no-sort, never a panic).
fn institutional_rankby_labels(unit: i32) -> Vec<String> {
    let (net_l, exp_l, dd_l) = match unit {
        1 => ("Net Pts", "Exp / Trade (pts)", "Max DD (pts)"),
        2 => ("Net R", "Exp / Trade (R)", "Max DD (R)"),
        _ => ("Net Return %", "Exp / Trade (%)", "Max DD %"),
    };
    vec![
        net_l.to_string(),
        "Trades".to_string(),
        "Win %".to_string(),
        "Profit Factor".to_string(),
        exp_l.to_string(),
        dd_l.to_string(),
        "Max LS".to_string(),
    ]
}

fn rankby_sort_field(state: &LabState) -> Option<usize> {
    if state.rankby_current < 0 {
        return None;
    }
    RANKBY_HEADER
        .get(state.rankby_current as usize)
        .map(|column| column.saturating_sub(2))
        .filter(|field| *field < 7)
}

/// Local gather-validity for the RUN control: the same fail-closed rules the
/// host's `LabRunRequest::gather` enforces (a real selection, a real
/// timeframe, a finite positive capital). RUN stays disabled until the values
/// are real — never invents a request.
/// One short, actionable line explaining why RUN is not available.
/// This is a pure projection of state — it never starts or changes a job.
pub fn run_block_reason(state: &LabState) -> String {
    if state.selected.is_none() {
        return "Select a strategy.".to_string();
    }
    if state.universe_apply_pending {
        return "Applying selection…".to_string();
    }
    if !state.universe_stale_notice.is_empty() {
        return "Selection changed. Review and apply it again.".to_string();
    }
    if state.universe_selected.is_empty() {
        return "Select at least one stock.".to_string();
    }
    if state.universe_read_only {
        return "Shared Universe is read-only. Restore a valid revision first.".to_string();
    }
    if state
        .cfg_capital
        .trim()
        .parse::<f64>()
        .ok()
        .filter(|n| n.is_finite() && *n > 0.0)
        .is_none()
    {
        return "Enter a positive starting capital.".to_string();
    }
    let timeframe = if state.timeframe_index < 0 {
        String::new()
    } else {
        state
            .timeframes
            .get(state.timeframe_index as usize)
            .cloned()
            .unwrap_or_default()
    };
    if timeframe.is_empty() {
        return "Select a timeframe.".to_string();
    }
    String::new()
}

fn gather_valid(state: &LabState) -> bool {
    if state.universe_apply_pending || !state.universe_stale_notice.is_empty() {
        return false;
    }
    let has_symbols = !state.universe_selected.is_empty();
    let timeframe = if state.timeframe_index < 0 {
        String::new()
    } else {
        state
            .timeframes
            .get(state.timeframe_index as usize)
            .cloned()
            .unwrap_or_default()
    };
    let capital_ok = state
        .cfg_capital
        .trim()
        .parse::<f64>()
        .ok()
        .filter(|n| n.is_finite() && *n > 0.0)
        .is_some();
    has_symbols && !timeframe.is_empty() && capital_ok
}

pub fn project(state: &LabState) -> LabView {
    let strategy = state.selected_strategy();
    let has_strategy = strategy.is_some();
    let is_compare = state.mode == LabMode::Compare;

    let results = state.results_or_default();
    let show_single =
        !is_compare && state.run == RunState::Complete && state.results.is_some() && has_strategy;
    let cmp = state.compare.clone().unwrap_or_default();
    let has_compare = has_strategy
        && (state.results_buy.is_some()
            || state.results_sell.is_some()
            || !cmp.matrix.is_empty()
            || !cmp.banner_verdict.is_empty());
    let show_results = show_single || (is_compare && has_compare);

    let kpis = if show_single {
        results
            .kpis
            .iter()
            .map(|k| KpiView {
                label: k.label.clone(),
                value: k.value.clone(),
                tone: k.tone.kind(),
                emphasized: k.emphasized,
            })
            .collect()
    } else {
        placeholder_kpis()
    };

    let empty_reason = if !has_strategy {
        "Select a strategy from the library".to_string()
    } else if state.run == RunState::Cancelling {
        "Cancelling backtest…".to_string()
    } else if state.run == RunState::Finalizing {
        "Finalizing results…".to_string()
    } else if state.run.is_active() {
        "Backtest running…".to_string()
    } else if state.run == RunState::Cancelled {
        "Backtest cancelled — run again when ready".to_string()
    } else if is_compare && !has_compare {
        "Run BUY and SELL backtests to compare performance.".to_string()
    } else if state.outdated {
        "Results are outdated — run again".to_string()
    } else {
        "No backtest results yet — run the backtest".to_string()
    };

    let (state_label, _state_tone) = if !has_strategy {
        ("● NO STRATEGY", Tone::Muted)
    } else {
        state.state_label()
    };
    let state_badge = if !has_strategy {
        Tone::Muted.badge()
    } else {
        state.state_label().1.badge()
    };

    let summary_line = format!(
        "{} · {} · {} · {}",
        state.mode.label(),
        state.config.universe,
        state.config.timeframe,
        state.config.dates
    );

    let library = state
        .visible_strategies()
        .into_iter()
        .map(|(idx, s)| LibRow {
            real_index: idx as i32,
            name: s.name.clone(),
            description: s.description.clone(),
            state_label: if s.last_backtest != "—" {
                "RAN"
            } else {
                "IDLE"
            }
            .to_string(),
            state_tone: Tone::Muted.kind(),
            favorite: s.favorite,
            selected: state.selected == Some(idx),
            stock_count: s.stocks.len() as i32,
            stock_source: s.stock_source.clone(),
        })
        .collect();

    // Ranking rows: the data layer owns every row; the index layer owns the
    // order; the UI only ever receives the VIRTUAL WINDOW (`spec §1/§5/§22` —
    // nothing is truncated, every row is reachable by scrolling).
    let rank_source: &[RankRow] = if is_compare {
        &cmp.ranking
    } else {
        &results.ranking
    };
    let window = &state.rank;
    let total_rows = if show_results { window.total } else { 0 };
    let (visible_first, visible_count) = if show_results {
        (window.first, window.count)
    } else {
        (0, 0)
    };
    // Re-number inside the window so the "#" column is continuous from the top
    // of the current view, exactly like the reference table.
    let stock_metrics_map = (!is_compare)
        .then_some(&results.stock_metrics)
        .filter(|m| !m.is_empty());
    let has_stock_metrics = stock_metrics_map.is_some();
    let unit = state.stock_unit.clamp(0, 2);
    let mut shown_ranking: Vec<RankRow> = Vec::with_capacity(visible_count);
    let mut shown_ranking_ext: Vec<RankRowExt> = Vec::with_capacity(visible_count);
    for (offset, index) in window
        .view
        .iter()
        .skip(visible_first)
        .take(visible_count)
        .enumerate()
    {
        let Some(base_row) = rank_source.get(*index as usize) else {
            continue;
        };
        let mut row = base_row.clone();
        row.rank = (visible_first + offset + 1).to_string();
        let ext = if let Some(sm) =
            stock_metrics_map.and_then(|m| m.get(&row.symbol.to_ascii_uppercase()))
        {
            let um = sm.for_unit(unit);
            let fmt_unit_val = |v: f64, signed: bool| -> String {
                match unit {
                    0 => {
                        if signed {
                            format!("{v:+.2}%")
                        } else {
                            format!("{v:.2}%")
                        }
                    }
                    2 => {
                        if signed {
                            format!("{v:+.2} R")
                        } else {
                            format!("{v:.2} R")
                        }
                    }
                    _ => {
                        if signed {
                            format!("{v:+.2}")
                        } else {
                            format!("{v:.2}")
                        }
                    }
                }
            };
            row.ret = match um.net {
                Some(v) => fmt_unit_val(v, true),
                None => "—".to_string(),
            };
            row.pnl = row.ret.clone();
            row.pnl_tone = semantic_tone(um.net);
            row.trades = sm.total_trades.to_string();
            row.win = match sm.win_rate {
                Some(v) => format!("{v:.1}%"),
                None => "—".to_string(),
            };
            row.pf = match um.profit_factor {
                Some(v) => format!("{v:.2}"),
                None => "—".to_string(),
            };
            row.pf_tone = match um.profit_factor {
                None => Tone::Muted,
                Some(v) if v > 1.0 => Tone::Positive,
                Some(v) if v < 1.0 => Tone::Negative,
                Some(_) => Tone::Neutral,
            };
            row.dd = match um.max_dd {
                Some(v) if v > 0.0 => match unit {
                    0 => format!("-{v:.2}%"),
                    2 => format!("-{v:.2} R"),
                    _ => format!("-{v:.2}"),
                },
                Some(_) => match unit {
                    0 => "0.00%".to_string(),
                    2 => "0.00 R".to_string(),
                    _ => "0.00".to_string(),
                },
                None => "—".to_string(),
            };
            row.sharpe = match sm.sharpe_ratio {
                Some(v) => format!("{v:.2}"),
                None => "—".to_string(),
            };
            RankRowExt {
                wl: format!("{} / {}", sm.wins, sm.losses),
                exp: match um.exp_per_trade {
                    Some(v) => fmt_unit_val(v, true),
                    None => "—".to_string(),
                },
                exp_tone: semantic_tone(um.exp_per_trade).cell(),
                max_ls: sm.max_ls.to_string(),
                tested_days: fmt_commas_i32(sm.total_tested_days),
            }
        } else {
            RankRowExt {
                wl: "—".to_string(),
                exp: "—".to_string(),
                exp_tone: 0,
                max_ls: "—".to_string(),
                tested_days: "—".to_string(),
            }
        };
        shown_ranking.push(row);
        shown_ranking_ext.push(ext);
    }
    // Scope line counts ACTUAL result rows, never the configured
    // selection: "523 stocks analyzed" over 53 genuine rows was the
    // screenshot defect. When rows < selected, both numbers show.
    let universe_count = state.cfg_universe_count;
    let ranking_count = if show_results && total_rows > 0 {
        if total_rows == universe_count {
            format!(
                "{} {} analyzed",
                total_rows,
                if total_rows == 1 { "stock" } else { "stocks" }
            )
        } else {
            format!(
                "{} result row{} · {} selected",
                total_rows,
                if total_rows == 1 { "" } else { "s" },
                universe_count
            )
        }
    } else {
        String::new()
    };
    // Reference footer: "6 stocks · inspecting MESOLAR" while the drawer is up.
    let ranking_count = match state.detail.as_ref() {
        Some(detail) if !ranking_count.is_empty() => {
            format!("{} · inspecting {}", ranking_count, detail.symbol)
        }
        _ => ranking_count,
    };
    // Flat window projection: geometry, scrollbar and the observability
    // counters the perf benches assert on (`spec §12/§17`).
    let rank_window = window_view(window, &shown_ranking, |rows| {
        ranking_signature(rows, total_rows, window.scroll_px)
    });
    // column; box order == RANKBY_HEADER order).
    let mut rank_heads: Vec<String> = if has_stock_metrics {
        let (net_h, exp_h, dd_h) = match unit {
            1 => ("NET PTS", "EXP / TRADE (pts)", "MAX DD (pts)"),
            2 => ("NET R", "EXP / TRADE (R)", "MAX DD (R)"),
            _ => ("NET RETURN %", "EXP / TRADE (%)", "MAX DD %"),
        };
        vec![
            "#".to_string(),
            "SYMBOL".to_string(),
            net_h.to_string(),
            "W / L".to_string(),
            "WIN %".to_string(),
            "PROFIT FACTOR".to_string(),
            exp_h.to_string(),
            dd_h.to_string(),
            "MAX LS".to_string(),
            "TESTED DAYS".to_string(),
        ]
    } else {
        RANK_HEADERS.iter().map(|s| s.to_string()).collect()
    };
    if show_results
        && state.rankby_current >= 0
        && (state.rankby_current as usize) < RANKBY_HEADER.len()
    {
        let head = RANKBY_HEADER[state.rankby_current as usize];
        if head < rank_heads.len() {
            rank_heads[head] += if state.rank_desc { " ▼" } else { " ▲" };
        }
    }
    let stock_inspector = build_stock_inspector(state, stock_metrics_map, unit, show_results);

    // Trade blotter (`spec §1/§3/§4`): the UI receives ONLY the virtual window —
    // the full trade list stays in the data layer, and this line no longer
    // clones it per frame (that was O(trades) on every single state change).
    let trade_total = if show_results {
        state.trade_win.total
    } else {
        0
    };
    let (trade_first, trade_count) = if show_results {
        (state.trade_win.first, state.trade_win.count)
    } else {
        (0, 0)
    };
    let shown_trades: Vec<TradeRow> = state
        .trade_win
        .view
        .iter()
        .skip(trade_first)
        .take(trade_count)
        .enumerate()
        .filter_map(|(offset, index)| {
            let mut row = results.trades.get(*index as usize)?.clone();
            // Sequential 1-based SR. matching the active filtered & sorted view;
            // `results.trades[i].no` retains the immutable trade ID for the
            // forensic panel header and CSV export.
            row.no = (trade_first + offset + 1).to_string();
            row.selected = row.abs_index == state.selected_trade && !state.trade_filters_active;
            Some(row)
        })
        .collect();
    // The blotter's own counters: true total, filtered count, and the window
    // (`spec §30`, dev/test only — never rendered as production telemetry).
    let trade_window = window_view(&state.trade_win, &shown_trades, |rows| {
        trade_signature(rows, trade_total, state.trade_win.scroll_px)
    });
    // Visible row numbers are continuous with the dataset position, not the
    // window position, so scrolling never renumbers the blotter.
    let trade_number_offset = trade_first;
    // Honest blotter counters: the true trade count in the current filter view,
    // and how many of them the window is showing (`spec §30`).
    let trade_summary = if show_results {
        let total = state.trade_win.total;
        let sym_prefix = if state.trade_symbol.trim().is_empty() {
            String::new()
        } else {
            format!("{} · ", state.trade_symbol.trim())
        };
        if total == 0 {
            format!(
                "{sym_prefix}no trades match the filter · {} recorded",
                results.trades.len()
            )
        } else {
            format!(
                "{sym_prefix}{} trade{} · showing {}-{}",
                total,
                if total == 1 { "" } else { "s" },
                trade_first + 1,
                (trade_first + shown_trades.len()).min(total)
            )
        }
    } else {
        String::new()
    };
    let trade_sort_labels: Vec<String> = TRADE_SORT_FIELDS
        .iter()
        .map(|(label, _)| label.to_string())
        .chain(["Stock".to_string(), "Reason".to_string()])
        .collect();
    let trade_symbols: Vec<String> = if show_results {
        let mut syms: Vec<String> = results
            .trades
            .iter()
            .map(|r| r.symbol.clone())
            .filter(|s| !s.is_empty())
            .collect();
        syms.sort();
        syms.dedup();
        syms
    } else {
        Vec::new()
    };
    let mut trade_heads: Vec<String> = [
        "SR.", "STOCK", "SIDE", "ENTRY", "ENTRY PX", "EXIT", "EXIT PX", "P&L", "R", "BARS",
        "REASON",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    if show_results {
        let active_head = match state.trade_sort {
            0 => Some(3),
            1 => Some(7),
            2 => Some(8),
            3 => Some(9),
            TRADE_SORT_SYMBOL => Some(1),
            TRADE_SORT_REASON => Some(10),
            _ => None,
        };
        if let Some(idx) = active_head {
            trade_heads[idx] += if state.trade_sort_desc {
                " ▼"
            } else {
                " ▲"
            };
        }
    }
    let trade_detail = state
        .trade_detail
        .clone()
        .filter(|detail| !detail.symbol.is_empty());
    let forensic = if state.selected_trade >= 0 {
        state
            .build_forensic_input(state.selected_trade)
            .map(|input| {
                let (_, params_sig) = state.forensic_params_for_request();
                let key = ForensicSliceKey::new_with_strategy(
                    &input.symbol,
                    &input.timeframe,
                    &input.entry_ts,
                    &input.exit_ts,
                    &input.strategy_name,
                    &params_sig,
                );
                let active_match = state
                    .forensic_active_bars
                    .as_ref()
                    .filter(|(k, _, _)| k == &key);
                let bars = active_match
                    .map(|(_, b, _)| b.as_slice())
                    .or_else(|| state.forensic_cache.peek(&key))
                    .unwrap_or(&[]);
                let overlays = active_match
                    .map(|(_, _, ov)| ov)
                    .or_else(|| state.forensic_cache.peek_overlays(&key));
                trade_forensic::project_forensic_view_with_overlays(
                    &input,
                    bars,
                    overlays,
                    state.forensic_loading,
                    &state.forensic_error,
                )
            })
            .unwrap_or_default()
    } else {
        TradeForensicView::default()
    };

    // Chart series per selected mode (0 Equity ₹ · 1 Cumulative P&L ₹ ·
    // 2 Return %): transformed from the RAW account-equity series so the
    // title, selector and axis always describe the same series. Legacy
    // results without a raw series keep their normalized points.
    let (shown_equity, shown_equity_range) = if show_results {
        equity_mode_series(results, state.equity_select, state.run_capital)
    } else {
        (Vec::new(), None)
    };
    let equity_path = build_curve_path(&shown_equity, 1000.0, 400.0);
    let shown_drawdown: Vec<(f32, f32)> = if show_results {
        results.drawdown.clone()
    } else {
        Vec::new()
    };

    // Compare board: format raw backend numbers per kind; best-cell bold
    // follows the board's own unique-best rule (no epsilon there).
    let board: Vec<BoardRowView> = cmp
        .board
        .iter()
        .map(|row| {
            let present: Vec<f64> = row.cells.iter().filter_map(|c| c.value).collect();
            let best: Option<f64> = match row.higher {
                Some(higher) if present.len() >= 2 => {
                    let candidate = if higher {
                        present.iter().cloned().fold(f64::NEG_INFINITY, f64::max)
                    } else {
                        present.iter().cloned().fold(f64::INFINITY, f64::min)
                    };
                    if present.iter().filter(|v| **v == candidate).count() == 1 {
                        Some(candidate)
                    } else {
                        None
                    }
                }
                _ => None,
            };
            BoardRowView {
                label: row.label.clone(),
                cells: row
                    .cells
                    .iter()
                    .map(|c| BoardCellView {
                        symbol: c.symbol.clone(),
                        text: compare_cell(&row.kind, c.value),
                        best: best.is_some_and(|b| c.value.is_some_and(|v| v == b)),
                    })
                    .collect(),
            }
        })
        .collect();
    // Board column trades sub-line, looked up from the compare ranking.
    let board_trades: Vec<String> = cmp
        .board_symbols
        .iter()
        .map(|symbol| {
            cmp.ranking
                .iter()
                .find(|r| &r.symbol == symbol)
                .map(|r| {
                    if r.trades == "—" || r.trades.is_empty() {
                        "no trades".to_string()
                    } else {
                        format!("{} trades", r.trades)
                    }
                })
                .unwrap_or_default()
        })
        .collect();
    let compare_state = CompareViewState {
        banner_verdict: cmp.banner_verdict.clone(),
        banner_reason: cmp.banner_reason.clone(),
        banner_tone: cmp.banner_tone,
        trade_summary: cmp.trade_summary.clone(),
        stale_notice: cmp.stale_notice.clone(),
        board_scope: cmp.board_scope.clone(),
        board_leader: cmp.board_leader.clone(),
        matrix: cmp
            .matrix
            .iter()
            .map(|m| MatrixRowView {
                key: m.key.clone(),
                buy: m.buy.clone(),
                sell: m.sell.clone(),
                winner: m.winner,
            })
            .collect(),
        board,
        board_symbols: cmp.board_symbols.clone(),
        board_trades,
        ranking: if is_compare && show_results {
            shown_ranking.clone()
        } else {
            Vec::new()
        },
        equity_buy: cmp.equity_buy.clone(),
        equity_sell: cmp.equity_sell.clone(),
        drawdown_buy: cmp.drawdown_buy.clone(),
        drawdown_sell: cmp.drawdown_sell.clone(),
        has_sides: state.results_buy.is_some() || state.results_sell.is_some(),
    };

    let detail_state = state.detail.clone().map(|d| DetailViewState {
        symbol: d.symbol.clone(),
        title: d.title.clone(),
        stats: d.stats.clone(),
        caption: d.caption.clone(),
        metrics: d
            .metrics
            .into_iter()
            .map(|m| DetailMetricView {
                label: m.label,
                value: m.value,
                tone: 0,
            })
            .collect(),
        equity: d.equity,
    });

    // Symbol selector projection (legacy popup vocabulary verbatim).
    let sym_scope = state.sym_scope();
    let sym_total = sym_scope.len();
    let sym_applied = state.universe_selected.len();
    let sym_button_line = if sym_applied == 0 {
        "NO UNIVERSE".to_string()
    } else if sym_applied <= 3 {
        state.universe_selected.join(", ")
    } else {
        format!("{sym_applied} STOCKS")
    };
    let sym_visible = state.sym_visible();
    let sym_selected_line = {
        let n = state.sym_draft.len();
        if n == 0 {
            "None selected".to_string()
        } else if n == 1 {
            "1 selected".to_string()
        } else {
            format!("{n} selected")
        }
    };
    let sym_count_line = {
        let noun = if sym_total == 1 { "stock" } else { "stocks" };
        let mut line = format!("{} of {sym_total} {noun} selected", state.sym_draft.len());
        if sym_visible.len() != sym_total {
            line += &format!("  ·  {} shown", sym_visible.len());
        }
        let unresolved = state.sym_unresolved_count();
        if unresolved > 0 {
            line += &format!("  ·  {unresolved} unresolved");
        }
        line
    };
    // Draft membership via one normalized set (was O(visible × draft)
    // with a fresh normalization allocation per comparison).
    let draft_set: std::collections::HashSet<String> = state
        .sym_draft
        .iter()
        .map(|d| normalize_symbol_token(d))
        .collect();
    let (sym_source_mode, sym_source_strategy, sym_source_configured_count): (i32, String, i32) =
        if let Some(name) = &state.sym_source_name {
            (1, name.clone(), sym_scope.len() as i32)
        } else if !state.universe_symbols.is_empty()
            && state.sym_draft.len() == state.universe_symbols.len()
            && state
                .universe_symbols
                .iter()
                .all(|u| draft_set.contains(&normalize_symbol_token(u)))
        {
            (0, String::new(), 0)
        } else {
            (2, String::new(), 0)
        };
    // Strategy dropdown: ALL registered strategies (independent of the
    // sidebar filter/search), each with its real deduplicated stock count.
    let sym_strategy_options: Vec<LibRow> = {
        let needle = state.sym_strategy_search.trim().to_lowercase();
        let mut rows: Vec<(usize, &LabStrategy)> = state.strategies.iter().enumerate().collect();
        rows.sort_by_cached_key(|(_, s)| s.name.to_lowercase());
        rows.into_iter()
            .filter(|(_, s)| {
                needle.is_empty()
                    || s.name.to_lowercase().contains(&needle)
                    || s.description.to_lowercase().contains(&needle)
            })
            .map(|(idx, s)| {
                let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
                let count = s
                    .stocks
                    .iter()
                    .filter(|sym| {
                        let t = sym.trim();
                        !t.is_empty() && seen.insert(normalize_symbol_token(t))
                    })
                    .count() as i32;
                LibRow {
                    real_index: idx as i32,
                    name: s.name.clone(),
                    description: s.description.clone(),
                    state_label: String::new(),
                    state_tone: Tone::Muted.kind(),
                    favorite: s.favorite,
                    selected: state.selected == Some(idx),
                    stock_count: count,
                    stock_source: s.stock_source.clone(),
                }
            })
            .collect()
    };
    let sym_apply_label = {
        let n = state.sym_draft.len();
        if n == 0 {
            "Apply".to_string()
        } else if n == 1 {
            "Apply 1 Stock".to_string()
        } else {
            format!("Apply {n} Stocks")
        }
    };
    // Exchange per visible row (prefix before ':'), for the selector's
    // aligned columns. Bare tickers report the canonical NSE default the
    // store resolver applies.
    let sym_visible_exchange: Vec<String> = sym_visible
        .iter()
        .map(|s| {
            s.split(':')
                .next()
                .filter(|p| !p.is_empty() && s.contains(':'))
                .unwrap_or("NSE")
                .to_string()
        })
        .collect();
    let sym_visible_on: Vec<bool> = sym_visible
        .iter()
        .map(|s| draft_set.contains(&normalize_symbol_token(s)))
        .collect();

    // Reference-layout derivations — presentation mapping of engine facts
    // only; nothing here computes a financial result.
    let find_kpi = |label: &str| -> Option<(String, i32)> {
        kpis.iter()
            .find(|k| k.label == label)
            .map(|k| (k.value.clone(), k.tone))
    };
    let (result_pnl, result_pnl_tone) = find_kpi("NET P&L").unwrap_or_default();
    // Canonical money for the displayed run: the capital frozen when the
    // run landed plus the engine's signed net (charges already applied
    // exactly once engine-side). Never the mutable draft capital, never a
    // re-parse of a formatted label. Missing inputs stay missing.
    let run_capital_label = match state.run_capital {
        Some(v) if v.is_finite() => format!("₹{}", inr_body(v.abs())),
        _ => String::new(),
    };
    let ending_capital = if show_results {
        match (state.run_capital, results.net_pnl) {
            (Some(capital), Some(net)) if capital.is_finite() && net.is_finite() => {
                inr_signed(Some(capital + net))
            }
            _ => String::new(),
        }
    } else {
        String::new()
    };
    let (max_drawdown, max_drawdown_tone) = if show_results {
        match results.max_drawdown_pct {
            Some(v) if v.is_finite() => (fmt_max_dd(v), if v.abs() >= 0.005 { 3 } else { 0 }),
            _ => (String::new(), 0),
        }
    } else {
        (String::new(), 0)
    };
    // Chart-axis tick labels from the TRANSFORMED series range for the
    // selected mode (₹ for Equity/Cumulative, % for Return). Missing
    // series/ranges stay empty — never invented.
    let (equity_y_max_label, equity_y_min_label) = if show_results {
        match shown_equity_range {
            Some((lo, hi)) if lo.is_finite() && hi.is_finite() => {
                if state.equity_select == 2 {
                    (fmt_signed_pct(hi), fmt_signed_pct(lo))
                } else {
                    (inr_signed(Some(hi)), inr_signed(Some(lo)))
                }
            }
            _ => (String::new(), String::new()),
        }
    } else {
        (String::new(), String::new())
    };
    let (drawdown_y_max_label, drawdown_y_min_label) = if show_results {
        match results.drawdown_y {
            Some((lo, hi)) if lo.is_finite() && hi.is_finite() => {
                (fmt_dd_signed(hi), fmt_dd_signed(lo))
            }
            _ => (String::new(), String::new()),
        }
    } else {
        (String::new(), String::new())
    };
    // Single editor-status presenter (see LabView): operation outcomes are
    // scoped to the buffer revision they were issued for.
    let code_dirty = state.code != state.synced_code;
    let (editor_status, editor_status_label) =
        if state.compile_pending && state.compile_pending_rev == state.code_rev {
            (2, "Compiling…".to_string())
        } else if !state.compile_error.is_empty() && state.compile_error_rev == state.code_rev {
            (3, state.compile_error.clone())
        } else if code_dirty {
            (1, "Unsaved changes".to_string())
        } else {
            (0, "Saved".to_string())
        };
    let result_return = find_kpi("RETURN").map_or(String::new(), |k| k.0);
    let studio_ref_pf = find_kpi("PF").map_or(String::new(), |k| k.0);
    let result_exec_line = if has_strategy {
        format!(
            "{} · {}",
            strategy
                .map_or_else(String::new, |s| s.name.clone())
                .to_uppercase(),
            summary_line
        )
    } else {
        String::new()
    };
    let (stale_exec_line, stale_cur_line) = if state.outdated {
        (
            state.results_fingerprint.clone().unwrap_or_default(),
            state.run_key(),
        )
    } else {
        (String::new(), String::new())
    };
    let range_line = if state.config.dates.is_empty() {
        String::new()
    } else {
        // Reference 1:1 — the receipt range names the starting capital
        // ("01 Jan 2023 — 18 Sep 2026 · starting capital ₹10,00,000").
        format!(
            "{} · starting capital ₹{}",
            state.config.dates, state.config.capital
        )
    };
    let diag_show = show_single && !state.verdict_label.is_empty() && state.verdict_tone != 3;
    let risk_gate_show = show_single && !state.verdict_label.is_empty() && state.verdict_tone == 3;
    let strategy_count_line = if state.strategies.len() == 1 {
        "1 STRATEGY".to_string()
    } else {
        format!("{} STRATEGIES", state.strategies.len())
    };
    let dirty_now = state.is_dirty();
    let editing_hint = if !has_strategy {
        String::new()
    } else if dirty_now {
        format!(
            "{} has unsaved changes in the studio.",
            strategy.map_or_else(String::new, |s| s.name.clone())
        )
    } else {
        String::new()
    };
    // Date-range display + validation (ISO in, human out; the commit path is
    // unchanged). A half-picked or unparseable range is flagged inline but
    // whatever the user selected stays visible — never silently reset.
    let today = today_days_raw();
    let start_days = parse_iso_days(state.cfg_dates_start.trim());
    let end_days = parse_iso_days(state.cfg_dates_end.trim());
    let start_raw = !state.cfg_dates_start.trim().is_empty();
    let end_raw = !state.cfg_dates_end.trim().is_empty();
    let (dates_human, dates_error) = match (start_days, end_days) {
        (Some(a), Some(b)) => (
            format!("{} \u{2014} {}", human_from_days(a), human_from_days(b)),
            if b < a {
                "End date must be on or after the start date.".to_string()
            } else {
                String::new()
            },
        ),
        (Some(a), None) if end_raw => (
            human_from_days(a),
            "Use a valid calendar date (YYYY-MM-DD).".to_string(),
        ),
        (None, Some(b)) if start_raw => (
            human_from_days(b),
            "Use a valid calendar date (YYYY-MM-DD).".to_string(),
        ),
        (Some(a), None) => (format!("{} \u{2014} …", human_from_days(a)), String::new()),
        (None, Some(b)) => (format!("… \u{2014} {}", human_from_days(b)), String::new()),
        (None, None) if start_raw || end_raw => (
            String::new(),
            "Use a valid calendar date (YYYY-MM-DD).".to_string(),
        ),
        _ => (String::new(), String::new()),
    };
    let dates_error = if state.dates_manual_error.is_empty() {
        dates_error
    } else {
        state.dates_manual_error.clone()
    };
    let dates_human = dates_human.to_string();

    // ── §02 CONFIGURE: everything below is a DERIVATION of state already in
    // hand (selection, timeframe, committed dates, store bounds, coverage).
    // Nothing here invents a number, and Slint never does date math.
    let tf_short: Vec<String> = state
        .timeframes
        .iter()
        .take(TF_SHORT_CAP)
        .cloned()
        .collect();
    let tf_short_idx = if state.timeframe_index < 0 {
        -1
    } else {
        state
            .timeframes
            .get(state.timeframe_index as usize)
            .and_then(|current| tf_short.iter().position(|t| t == current))
            .map_or(-1, |i| i as i32)
    };
    // One authority for "which timeframe": the resolved ladder entry. The
    // config echo is only the fallback for a store that reported no ladder.
    // A -1 index stays -1 (disabled) — it never auto-selects timeframes[0].
    let timeframe_label = if state.timeframe_index < 0 {
        state.config.timeframe.clone()
    } else {
        state
            .timeframes
            .get(state.timeframe_index as usize)
            .cloned()
            .unwrap_or_else(|| state.config.timeframe.clone())
    };
    let range_presets = range_presets_for(
        state.data_bounds_start_days as i64,
        state.data_bounds_end_days as i64,
    );
    // A clamped preset can land on the same bounds as MAX, so the LAST match
    // wins: the cell that lights up is always the widest range the user can
    // select, never a narrower one that happens to share its window.
    let range_preset_idx = range_presets
        .iter()
        .rposition(|p| {
            p.start_days == start_days.map(|v| v as i32).unwrap_or(-1)
                && p.end_days == end_days.map(|v| v as i32).unwrap_or(-1)
        })
        .map_or(-1, |i| i as i32);
    let range_from_human = start_days.map_or_else(String::new, human_from_days);
    let range_to_human = end_days.map_or_else(String::new, human_from_days);
    let range_to_live = state.data_bounds_end_days > 0
        && end_days.map(|v| v as i32) == Some(state.data_bounds_end_days);
    let range_span_line = match (start_days, end_days) {
        (Some(a), Some(b)) if b >= a => format!("{} DAYS", grouped_whole(span_days(a, b) as f64)),
        _ => String::new(),
    };
    let chips_more_line = sym_applied
        .checked_sub(UNIVERSE_CHIP_CAP)
        .filter(|rest| *rest > 0)
        .map_or_else(String::new, |rest| format!("+{rest}"));

    // Validation rows. Every one of them reuses an existing signal: the
    // `validate_form` bitmask, the real selection against the real symbol
    // list, and the existing config/date error strings verbatim.
    let capital_value = state
        .cfg_capital
        .parse::<f64>()
        .ok()
        .filter(|n| n.is_finite())
        .unwrap_or(0.0);
    let timeframe_ok = if state.timeframe_index < 0 {
        false
    } else {
        state
            .timeframes
            .get(state.timeframe_index as usize)
            .map(|t| !t.is_empty())
            .unwrap_or(false)
    };
    let bits = validation::validate_form(
        sym_applied > 0,
        has_strategy,
        timeframe_ok,
        dates_error.is_empty() && start_days.is_some() && end_days.is_some(),
        capital_value,
        None,
    );
    // The CAPITAL cell states the one rule the kernel enforces — the mock's
    // "MIN ₹5,000" had no minimum anywhere in the product.
    let capital_ok = bits & (1 << 4) == 0;
    let capital_label = match state.cfg_capital.trim().parse::<f64>() {
        Ok(amount) if amount.is_finite() => format!("₹{}", grouped_whole(amount)),
        _ => state.cfg_capital.trim().to_string(),
    };
    // A backend failure reason is the one row the user MUST see. The card
    // border and the red RUN button say "something is wrong" without saying
    // what — the reason itself is the message the backend produced, verbatim.
    let config_reason = state.config_error.trim().to_string();
    let mut cfg_checks = Vec::new();
    if !config_reason.is_empty() {
        cfg_checks.push(LabCheckData {
            label: config_reason,
            kind: 2,
        });
    }
    // The passing "Capital positive" chip was removed by request; a failing
    // capital still surfaces the kernel message verbatim.
    if bits & (1 << 4) != 0 {
        cfg_checks.push(LabCheckData {
            label: validation::MESSAGES[4].to_string(),
            kind: 2,
        });
    }
    if !dates_error.is_empty() {
        cfg_checks.push(LabCheckData {
            label: dates_error.clone(),
            kind: 2,
        });
    }
    if let Some(facts) = state.coverage {
        if facts.measured && facts.short_history > 0 {
            // Only symbols with NO bars at all in the requested window land
            // here. A stock listed in 2021 is not a defect when the window
            // starts in 2019, so "reached the window start" is NOT this count.
            cfg_checks.push(LabCheckData {
                label: format!(
                    "{} symbols have no data in this window",
                    facts.short_history
                ),
                kind: 1,
            });
        }
    }
    if state.outdated {
        cfg_checks.push(LabCheckData {
            label: "edited — rerun to refresh".to_string(),
            kind: 1,
        });
    }

    // Completeness strip: hidden unless the kernel actually measured.
    // The bar shows VERIFICATION progress (checked / total) — never the
    // anchor symbol's bar density dressed up as universe completeness.
    // The note always reconciles to the selection: checked with data,
    // confirmed missing, errors, and still-unchecked pending counts.
    // The anchor bar count rides along LABELLED with its symbol.
    let coverage = match state.coverage {
        Some(facts) if facts.measured => {
            let mut parts: Vec<String> = vec![format!(
                "{} / {} checked · {} with data",
                facts.symbols_probed, facts.symbols_total, facts.with_data
            )];
            if facts.missing_confirmed > 0 {
                parts.push(format!("{} confirmed missing", facts.missing_confirmed));
            }
            if facts.unchecked > 0 {
                parts.push(format!("{} pending", facts.unchecked));
            }
            if facts.unresolved > 0 {
                parts.push(format!("{} unresolved", facts.unresolved));
            }
            if facts.read_errors > 0 {
                parts.push(format!("{} read errors", facts.read_errors));
            }
            let anchor = state.coverage_anchor.trim();
            if !anchor.is_empty() {
                parts.push(format!(
                    "{} BARS IN {anchor}",
                    grouped_whole(facts.present as f64)
                ));
            }
            let note = parts.join(" · ");
            let issue = state.coverage_issue.clone();
            CoverageView {
                pct: i32::from(facts.checked_pct()),
                note: if issue.is_empty() {
                    note
                } else {
                    format!("{note}  ·  {issue}")
                },
                kind: if !issue.is_empty() && facts.with_data == 0 {
                    2
                } else if facts.unchecked == 0
                    && facts.missing_confirmed == 0
                    && facts.read_errors == 0
                    && facts.unresolved == 0
                {
                    0
                } else {
                    1
                },
                on: true,
            }
        }
        _ if !state.coverage_issue.is_empty() => CoverageView {
            pct: 0,
            note: state.coverage_issue.clone(),
            kind: 2,
            on: true,
        },
        _ => CoverageView::default(),
    };
    // Caption comes from the same `state.coverage` facts the bar above used.
    let cov_caption = match state.coverage {
        Some(facts) if facts.measured && facts.sampled => "SAMPLED".to_string(),
        Some(facts) if facts.measured => "VERIFIED".to_string(),
        _ => String::new(),
    };

    // ── live run progress ──
    // Every string here is FORMATTED from a measured event. The UI never
    // computes, smooths or guesses: if the backend stopped sending, these
    // simply stop changing, which is what "stuck" must look like.
    let progress = &state.progress;
    let prog_active = state.run.is_active() && progress.active;
    let prog_cancelled = progress.cancelled || state.run == RunState::Cancelling;
    let prog_headline = format!("{} / {} stocks", progress.done, progress.headline_total);
    let prog_counts = format!(
        "Completed {}   Failed {}   Skipped {}   Remaining {}",
        progress.completed,
        progress.failed.len(),
        progress.skipped.len(),
        progress.remaining
    );
    let prog_current = if progress.current.is_empty() {
        "—".to_string()
    } else {
        progress.current.clone()
    };
    let prog_stage = match progress.stage.as_str() {
        "starting" => "Starting",
        "data" => "Loading bars",
        "calculate" => "Strategy calculation",
        "trades" => "Trade generation",
        "aggregate" => "Aggregating results",
        "done" => "Finalizing results",
        "cancelling" => "Cancelling",
        "cancelled" => "Cancelled",
        "failed" => "Stopped",
        other => other,
    }
    .to_string();
    // Outside a run nothing is measured, so every duration is a dash — a bare
    // "00:00" would be a fabricated elapsed time. While an active run started
    // locally, tick elapsed time from the local monotonic clock so the modal
    // never stays frozen at 00:00 waiting for the first backend event.
    let prog_elapsed = if prog_active {
        let elapsed = if state.run_started_at.is_some() {
            f64::from(progress.elapsed_secs.max(state.local_elapsed_secs))
        } else {
            f64::from(progress.elapsed_secs)
        };
        clock_label(elapsed)
    } else {
        "—".to_string()
    };
    // No samples yet → a dash, never a fabricated ETA.
    let prog_eta = match progress.eta_secs {
        Some(eta) if progress.remaining > 0 => format!("~{}", clock_label(eta)),
        _ => "—".to_string(),
    };
    let prog_speed = match progress.mean_secs {
        Some(mean) if mean > 0.0 => format!("{:.2} s/stock", mean),
        _ => "—".to_string(),
    };
    let prog_throughput = if progress.throughput > 0.0 {
        format!("{:.2} stocks/s", progress.throughput)
    } else {
        "—".to_string()
    };
    let prog_failed_line = if progress.failed.is_empty() {
        String::new()
    } else {
        format!("Failed: {}", progress.failed.join(", "))
    };
    let prog_pct = progress.pct;
    let prog_watchdog = if state.run == RunState::Cancelling {
        if progress.cancelled {
            "CANCELLED".to_string()
        } else {
            "CANCELLING".to_string()
        }
    } else if progress.cancelled {
        "CANCELLED".to_string()
    } else if progress.long_running {
        format!(
            "LONG-RUNNING — {}",
            clock_label(f64::from(progress.current_secs))
        )
    } else if progress.quiet {
        "Processing is taking longer than usual…".to_string()
    } else {
        String::new()
    };

    LabView {
        has_strategy,
        name: strategy.map_or_else(|| "No strategy".to_string(), |s| s.name.clone()),
        description: strategy.map_or_else(String::new, |s| s.description.clone()),
        tags: strategy.map_or_else(String::new, |s| s.tags.join(" · ")),
        version: strategy.map_or_else(String::new, |s| s.version.clone()),
        modified: strategy.map_or_else(String::new, |s| s.modified.clone()),
        last_backtest: strategy.map_or(String::new(), |s| s.last_backtest.clone()),
        state_label: state_label.to_string(),
        state_tone: state_badge,
        mode: state.mode.kind(),
        outdated: state.outdated,
        run_enabled: state.engine_wired
            && has_strategy
            && !state.run.is_active()
            && gather_valid(state),
        run_hint: run_block_reason(state),
        config_summary: summary_line.clone(),
        universe: state.config.universe.clone(),
        timeframe: state.config.timeframe.clone(),
        dates: state.config.dates.clone(),
        capital: state.config.capital.clone(),
        show_results,
        tabs_enabled: show_results,
        tab: state.tab,
        kpis,
        ranking: shown_ranking,
        ranking_ext: shown_ranking_ext,
        stock_unit: unit,
        stock_inspector,
        rank_window,
        trades: shown_trades,
        trade_window,
        trade_number_offset: trade_number_offset as i32,
        trade_total: trade_total as i32,
        trade_summary,
        trade_needle: state.trade_needle.clone(),
        trade_side_filter: state.trade_side_filter,
        trade_result_filter: state.trade_result_filter,
        trade_sort: state.trade_sort,
        trade_sort_desc: state.trade_sort_desc,
        trade_sort_labels,
        trade_symbols,
        trade_detail: trade_detail.unwrap_or_default(),
        forensic,
        equity: shown_equity,
        equity_path,
        drawdown: shown_drawdown,
        risk_notes: if show_results {
            results.risk_notes.clone()
        } else {
            Vec::new()
        },
        library,
        empty_reason,
        summary_line,
        equity_caption: if show_results {
            // A legacy/restored run whose snapshot never carried its
            // starting capital explains itself here instead of leaving
            // bare "--" stats with no reason on screen.
            let note = "starting capital not recorded for this run";
            if state.run_capital.is_none() && results.net_pnl.is_some() {
                if state.equity_summary.trim().is_empty() {
                    note.to_string()
                } else {
                    format!("{} · {note}", state.equity_summary)
                }
            } else {
                state.equity_summary.clone()
            }
        } else {
            String::new()
        },
        drawdown_caption: if show_results {
            state.drawdown_summary.clone()
        } else {
            String::new()
        },
        ranking_count,
        run_stop: state.run.is_active(),
        verdict_label: if has_strategy {
            state.verdict_label.clone()
        } else {
            String::new()
        },
        verdict_note: if has_strategy {
            state.verdict_note.clone()
        } else {
            String::new()
        },
        verdict_tone: state.verdict_tone,
        progress_label: if state.run.is_active() {
            state.progress_label.clone()
        } else {
            String::new()
        },
        code: state.code.clone(),
        dirty: state.is_dirty(),
        params: state
            .params
            .iter()
            .map(|p| ParamView {
                key: p.key.clone(),
                label: p.label.clone(),
                value: p.value.clone(),
                minimum: p.minimum.clone(),
                maximum: p.maximum.clone(),
                decimals: p.decimals,
            })
            .collect(),
        cfg_universe_csv: state.cfg_universe_csv.clone(),
        // Chips are a PRESENTATION cap, not a data cap: the row band shows the
        // first few symbols and the count carries the rest. Splitting a 50k
        // CSV per frame was the projection's last O(N) cost (`spec §7/§13`).
        universe_chips: state
            .universe_selected
            .iter()
            .take(UNIVERSE_CHIP_CAP)
            .cloned()
            .collect(),
        saved_universe_chips: state.saved_universe_symbols.clone(),
        universe_exchange: if state.saved_universe_symbols.is_empty() {
            String::new()
        } else {
            state
                .saved_universe_symbols
                .iter()
                .find_map(|s| s.split_once(':').map(|(ex, _)| ex.to_string()))
                .unwrap_or_else(|| "NSE".to_string())
        },
        timeframes: state.timeframes.clone(),
        timeframe_index: state.timeframe_index,
        cfg_dates_start: state.cfg_dates_start.clone(),
        cfg_dates_end: state.cfg_dates_end.clone(),
        cfg_capital: state.cfg_capital.clone(),
        config_error: state.config_error.clone(),
        rankby_labels: if has_stock_metrics {
            institutional_rankby_labels(unit)
        } else {
            state.rankby_labels.clone()
        },
        rankby_current: state.rankby_current,
        rank_search: state.rank_search.clone(),
        rank_desc: state.rank_desc,
        rank_heads,
        trade_heads,
        detail: detail_state,
        compare: compare_state,
        compare_side: state.compare_side,
        selected_trade: state.selected_trade,
        trade_filters_active: state.trade_filters_active,
        trade_symbol: state.trade_symbol.clone(),
        run_label: if state.run_label.is_empty() {
            "▶  RUN BACKTEST".to_string()
        } else {
            state.run_label.clone()
        },
        is_compare,
        sym_open: state.sym_open,
        sym_search: state.sym_search.clone(),
        sym_button_line,
        sym_count_line,
        sym_selected_line,
        universe_count_line: match (
            state.saved_universe_status,
            state.saved_universe_symbols.len(),
        ) {
            (SavedUniverseStatus::Error, _) => "Saved stocks unavailable".to_string(),
            (SavedUniverseStatus::Missing, _) => "No stocks saved".to_string(),
            (_, 0) => "No stocks saved".to_string(),
            (_, 1) => "1 stock saved".to_string(),
            (_, n) => format!("{n} stocks saved"),
        },
        // A save in flight or refused overrides the loaded state; otherwise
        // the row reports how the strategy's saved universe loaded.
        universe_state: match (&state.universe_state, state.saved_universe_status) {
            (UniverseSaveState::Pending, _) => "pending",
            (UniverseSaveState::Error(_), _) => "error",
            (_, SavedUniverseStatus::Error) => "error",
            (UniverseSaveState::Saved, _) => "saved",
            _ => "clean",
        }
        .to_string(),
        universe_error: match (&state.universe_state, state.saved_universe_status) {
            (UniverseSaveState::Error(message), _) => message.clone(),
            (_, SavedUniverseStatus::Error) => state.saved_universe_error.clone(),
            _ => String::new(),
        },
        sym_visible,
        sym_visible_on,
        sym_visible_exchange,
        sym_apply_label,
        sym_source_mode,
        sym_source_strategy: sym_source_strategy.clone(),
        sym_source_configured_count,
        sym_strategy_options,
        sym_strategy_search: state.sym_strategy_search.clone(),
        run_id: String::new(),
        run_ts: if show_single {
            strategy.map_or(String::new(), |s| s.last_backtest.clone())
        } else {
            String::new()
        },
        cfg_hash: String::new(),
        result_pnl,
        result_return,
        result_pnl_tone,
        ending_capital,
        run_capital_label,
        max_drawdown,
        max_drawdown_tone,
        equity_y_max_label,
        equity_y_min_label,
        drawdown_y_max_label,
        drawdown_y_min_label,
        code_dirty,
        editor_status,
        editor_status_label,
        result_exec_line,
        stale_exec_line,
        stale_cur_line,
        range_line,
        diag_show,
        diag_title: state.verdict_label.clone(),
        diag_detail: state.verdict_note.clone(),
        diag_stale: state.outdated,
        risk_gate_show,
        risk_gate_text: state.verdict_note.clone(),
        lens: state.lens,
        strategy_count_line,
        editing_hint,
        studio_ref_pf,
        studio_source: "LOCAL".to_string(),
        equity_select: state.equity_select,
        dates_human,
        dates_error,
        today_days: today as i32,
        dates_start_days: start_days.map_or(-1, |v| v as i32),
        dates_end_days: end_days.map_or(-1, |v| v as i32),
        date_bounds_hint: {
            let u_start = state.data_bounds_start_days as i64;
            let u_end = state.data_bounds_end_days as i64;
            if u_start > 0 && u_end >= u_start {
                if state.has_staggered_starts
                    && state.has_common_overlap
                    && state.common_bounds_start_days > 0
                {
                    let c_start = state.common_bounds_start_days as i64;
                    if state.limiting_start_symbol.is_empty() {
                        format!(
                            "Full: {} · Common: {}",
                            human_from_days(u_start),
                            human_from_days(c_start)
                        )
                    } else {
                        format!(
                            "Full: {} · Common: {} (limited by {})",
                            human_from_days(u_start),
                            human_from_days(c_start),
                            state.limiting_start_symbol
                        )
                    }
                } else {
                    format!(
                        "Available: {} — {}",
                        human_from_days(u_start),
                        human_from_days(u_end)
                    )
                }
            } else {
                String::new()
            }
        },
        date_presets: picker_presets_with_common(
            today,
            state.data_bounds_start_days as i64,
            state.data_bounds_end_days as i64,
            state.common_bounds_start_days as i64,
            state.common_bounds_end_days as i64,
            state.has_common_overlap,
            state.has_staggered_starts,
        ),
        tf_short,
        tf_short_idx,
        range_presets,
        range_preset_idx,
        range_from_human,
        range_to_human,
        range_to_live,
        range_span_line,
        timeframe_label,
        capital_label,
        capital_ok,
        chips_more_line,
        cfg_checks,
        coverage,
        cov_caption,
        prog_active,
        prog_headline,
        prog_counts,
        prog_current,
        prog_stage,
        prog_stage_pct: progress.stage_pct,
        prog_elapsed,
        prog_eta,
        prog_speed,
        prog_throughput,
        prog_failed_line,
        prog_pct,
        prog_cancelled,
        prog_long: progress.long_running,
        prog_watchdog,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn two_strategy_state() -> LabState {
        let mut st = LabState::default();
        for name in ["OBR", "ORB"] {
            st.strategies.push(LabStrategy {
                name: name.into(),
                description: String::new(),
                tags: Vec::new(),
                version: String::new(),
                modified: String::new(),
                favorite: false,
                last_backtest: String::new(),
                stocks: Vec::new(),
                stock_source: "none".into(),
            });
        }
        st.selected = Some(0);
        st.universe_symbols = vec!["RELIANCE".into(), "TCS".into(), "INFY".into()];
        st
    }

    #[test]
    fn apply_queues_universe_action_with_strategy_id() {
        let mut st = two_strategy_state();
        st.sym_draft = vec!["RELIANCE".into(), "TCS".into()];
        st.interaction_symapply();
        // Apply is a real write: pending until the backend acknowledges it,
        // and the draft must not look applied in the meantime.
        assert!(st.universe_apply_pending);
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Pending);
        assert!(st.universe_selected.is_empty());
        let actions = st.drain_universe_actions();
        assert_eq!(actions.len(), 1);
        assert!(actions[0].starts_with("universe:"));
        assert!(actions[0].contains(r#""strategy_id":"OBR""#));
        assert!(actions[0].contains(r#""symbols":["RELIANCE","TCS"]"#));

        st.apply_universe_ack(&["RELIANCE".into(), "TCS".into()], "OBR", true, "", Some(1));
        assert!(!st.universe_apply_pending);
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Saved);
        assert_eq!(st.saved_universe_symbols, vec!["NSE:RELIANCE", "NSE:TCS"]);
        assert_eq!(st.universe_selected, vec!["NSE:RELIANCE", "NSE:TCS"]);
        assert!(!st.is_universe_dirty());
    }

    #[test]
    fn universe_save_success_and_refusal_are_recorded() {
        let mut st = two_strategy_state();
        st.apply_universe_result("OBR", true, "");
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Saved);
        st.apply_universe_result("OBR", false, "Instrument not found");
        assert_eq!(
            st.universe_save_state(),
            &UniverseSaveState::Error("Instrument not found".into())
        );
    }

    #[test]
    fn reply_for_a_different_strategy_still_describes_the_shared_selection() {
        let mut st = two_strategy_state();
        st.apply_universe_result("OBR", true, "");
        st.selected = Some(1);
        // The reply describes ONE shared selection, so a strategy switch while
        // the write is in flight must not lose its outcome.
        st.apply_universe_result("OBR", false, "late reply");
        assert_eq!(
            st.universe_save_state(),
            &UniverseSaveState::Error("late reply".into())
        );
    }

    #[test]
    fn drain_universe_actions_leaves_other_actions_queued() {
        let mut st = two_strategy_state();
        st.queue_action("tab:1".into());
        st.queue_action(r#"universe:{"strategy_id":"OBR","symbols":[]}"#.into());
        st.queue_action("save:OBR".into());
        let drained = st.drain_universe_actions();
        assert_eq!(drained.len(), 1);
        assert_eq!(
            st.pending_actions,
            vec!["tab:1".to_string(), "save:OBR".to_string()]
        );
    }

    #[test]
    fn every_strategy_sees_the_same_shared_universe_after_switch() {
        let mut st = two_strategy_state();
        let shared =
            r#"{"saved_universe":{"state":"ok","symbols":["NSE:RELIANCE","NSE:TCS"],"error":""}}"#;
        apply_snapshot_json(&mut st, &serde_json::from_str(shared).unwrap());
        assert_eq!(
            st.saved_universe_symbols,
            vec!["NSE:RELIANCE".to_string(), "NSE:TCS".to_string()]
        );
        assert_eq!(st.saved_universe_status, SavedUniverseStatus::Ok);

        // A strategy switch must not swap or clear the shared selection.
        st.select(1);
        assert_eq!(
            st.saved_universe_symbols,
            vec!["NSE:RELIANCE".to_string(), "NSE:TCS".to_string()]
        );
        assert_eq!(st.universe_selected, vec!["NSE:RELIANCE", "NSE:TCS"]);
        let view = project(&st);
        assert_eq!(view.saved_universe_chips, vec!["NSE:RELIANCE", "NSE:TCS"]);
        assert_eq!(view.universe_count_line, "2 stocks saved");
    }

    #[test]
    fn empty_missing_and_error_universes_are_distinct_truthful_states() {
        let mut st = two_strategy_state();
        apply_snapshot_json(
            &mut st,
            &serde_json::from_str(r#"{"saved_universe":{"state":"empty","symbols":[]}}"#).unwrap(),
        );
        assert_eq!(st.saved_universe_status, SavedUniverseStatus::Empty);
        assert_eq!(project(&st).universe_count_line, "No stocks saved");

        apply_snapshot_json(
            &mut st,
            &serde_json::from_str(r#"{"strategies":[]}"#).unwrap(),
        );
        assert_eq!(st.saved_universe_status, SavedUniverseStatus::Missing);

        apply_snapshot_json(
            &mut st,
            &serde_json::from_str(
                r#"{"saved_universe":{"state":"error","symbols":[],"error":"store offline"}}"#,
            )
            .unwrap(),
        );
        let view = project(&st);
        assert_eq!(view.universe_state, "error");
        assert_eq!(view.universe_error, "store offline");
        assert!(view.saved_universe_chips.is_empty());
    }

    #[test]
    fn apply_without_a_selected_strategy_is_an_error_not_a_guess() {
        let mut st = two_strategy_state();
        st.selected = None;
        st.sym_draft = vec!["TCS".into()];
        st.interaction_symapply();
        st.interaction_save();
        assert!(matches!(
            st.universe_save_state(),
            UniverseSaveState::Error(_)
        ));
        assert!(st.drain_universe_actions().is_empty());
    }

    #[test]
    fn universe_lifecycle_select_apply_save_success_and_independent_strategies() {
        let mut st = two_strategy_state();
        let initial_view = project(&st);
        assert_eq!(initial_view.universe_count_line, "No stocks saved");
        assert_eq!(initial_view.universe_state, "clean");
        assert!(!initial_view.dirty);
        assert_eq!(initial_view.universe_exchange, "");

        // 1. Open modal and select symbols
        st.interaction_symopen();
        assert!(st.sym_open);
        st.interaction_symtoggle("RELIANCE");
        st.interaction_symtoggle("TCS");
        assert_eq!(
            st.sym_draft,
            vec!["RELIANCE".to_string(), "TCS".to_string()]
        );

        // 2. Apply queues the write, is Pending, and never makes the draft
        //    look applied before the backend acknowledges it.
        st.interaction_symapply();
        assert!(!st.sym_open);
        assert!(st.universe_apply_pending);
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Pending);
        assert!(st.universe_selected.is_empty());
        let pending_view = project(&st);
        assert_eq!(pending_view.universe_state, "pending");
        assert_eq!(pending_view.run_hint, "Applying selection…");
        assert!(!pending_view.run_enabled);
        let actions = st.drain_universe_actions();
        assert_eq!(actions.len(), 1);
        assert!(actions[0].contains(r#""strategy_id":"OBR""#));
        assert!(actions[0].contains(r#""symbols":["RELIANCE","TCS"]"#));

        // 3. Persistence success updates saved stocks from the ACK and clears
        //    dirty — the selection becomes applied at this point, not before.
        st.apply_universe_ack(&["RELIANCE".into(), "TCS".into()], "OBR", true, "", Some(1));
        assert!(!st.universe_apply_pending);
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Saved);
        assert!(!st.is_universe_dirty());
        assert!(!st.is_dirty());
        let saved_view = project(&st);
        assert_eq!(saved_view.universe_state, "saved");
        assert_eq!(saved_view.universe_count_line, "2 stocks saved");
        assert_eq!(
            saved_view.saved_universe_chips,
            vec!["NSE:RELIANCE", "NSE:TCS"]
        );
        assert_eq!(saved_view.universe_exchange, "NSE");

        // 5. Switching strategy keeps the ONE shared selection visible.
        st.select(1);
        assert_eq!(st.saved_universe_symbols, vec!["NSE:RELIANCE", "NSE:TCS"]);
        assert_eq!(st.universe_selected, vec!["NSE:RELIANCE", "NSE:TCS"]);
        assert!(!st.is_dirty());
        let strat1_view = project(&st);
        assert_eq!(strat1_view.universe_count_line, "2 stocks saved");
        assert_eq!(
            strat1_view.saved_universe_chips,
            vec!["NSE:RELIANCE", "NSE:TCS"]
        );

        // 6. The next snapshot carries the same shared list, never a
        //    strategy-local copy.
        let echoed_shared =
            r#"{"saved_universe":{"state":"ok","symbols":["NSE:RELIANCE","NSE:TCS"],"error":""}}"#;
        apply_snapshot_json(&mut st, &serde_json::from_str(echoed_shared).unwrap());
        assert_eq!(
            st.saved_universe_symbols,
            vec!["NSE:RELIANCE".to_string(), "NSE:TCS".to_string()]
        );
        assert_eq!(st.universe_selected, vec!["NSE:RELIANCE", "NSE:TCS"]);
        let strat1_saved_view = project(&st);
        assert_eq!(strat1_saved_view.universe_count_line, "2 stocks saved");
        assert_eq!(
            strat1_saved_view.saved_universe_chips,
            vec!["NSE:RELIANCE", "NSE:TCS"]
        );
    }

    #[test]
    fn universe_save_failure_preserves_selection_for_retry() {
        let mut st = two_strategy_state();
        st.interaction_symopen();
        st.interaction_symtoggle("TCS");
        st.interaction_symapply();
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Pending);
        assert_eq!(st.drain_universe_actions().len(), 1);

        // Failed ACK: nothing is applied, and the draft survives for retry.
        st.apply_universe_ack(&[], "OBR", false, "Disk full", None);
        assert_eq!(
            st.universe_save_state(),
            &UniverseSaveState::Error("Disk full".to_string())
        );
        assert!(!st.universe_apply_pending);
        assert!(st.universe_selected.is_empty());
        assert_eq!(st.sym_draft, vec!["TCS".to_string()]);
        let error_view = project(&st);
        assert_eq!(error_view.universe_state, "error");
        assert_eq!(error_view.universe_error, "Disk full");

        // Retry Apply creates exactly one fresh job.
        st.interaction_symapply();
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Pending);
        assert_eq!(st.drain_universe_actions().len(), 1);

        // Success on retry: apply from the ACK, not from the draft.
        st.apply_universe_ack(&["TCS".into()], "OBR", true, "", Some(1));
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Saved);
        assert_eq!(st.saved_universe_symbols, vec!["NSE:TCS".to_string()]);
        assert_eq!(st.universe_selected, vec!["NSE:TCS".to_string()]);
        assert!(!st.is_dirty());
    }

    #[test]
    fn save_sends_the_base_revision_and_adopts_the_reply_revision() {
        let mut st = two_strategy_state();
        let snap = r#"{"universe":{"symbols":["RELIANCE","TCS","INFY"],"selected":["RELIANCE"],"revision":4}}"#;
        apply_snapshot_json(&mut st, &serde_json::from_str(snap).unwrap());
        assert_eq!(st.universe_revision, 4);

        st.interaction_symopen();
        st.interaction_symtoggle("TCS");
        st.interaction_symapply();
        st.interaction_save();
        let actions = st.drain_universe_actions();
        assert!(actions[0].contains(r#""expected_revision":4"#));

        st.apply_universe_result_with_revision("OBR", true, "", Some(5));
        assert_eq!(st.universe_revision, 5);
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Saved);
    }

    #[test]
    fn stale_shared_snapshot_blocks_run_and_save_until_recovered() {
        let mut st = two_strategy_state();
        st.engine_wired = true;
        let snap = r#"{"universe":{"symbols":["RELIANCE"],"selected":["RELIANCE"],"revision":2,"read_only":true,"error":"current.json is corrupt"}}"#;
        apply_snapshot_json(&mut st, &serde_json::from_str(snap).unwrap());
        assert!(st.universe_read_only);
        assert!(!st.start_run());
        assert_eq!(st.run, RunState::Ready);

        st.interaction_symopen();
        st.interaction_symtoggle("RELIANCE");
        st.interaction_symapply();
        st.interaction_save();
        assert!(st.drain_universe_actions().is_empty());
        assert!(matches!(
            st.universe_save_state(),
            UniverseSaveState::Error(_)
        ));

        // A healthy snapshot clears the block.
        let recovered =
            r#"{"universe":{"symbols":["RELIANCE"],"selected":["RELIANCE"],"revision":3}}"#;
        apply_snapshot_json(&mut st, &serde_json::from_str(recovered).unwrap());
        assert!(!st.universe_read_only);
        assert!(st.start_run());
    }

    #[test]
    fn universe_symremove_chip_updates_draft_and_marks_dirty() {
        let mut st = two_strategy_state();
        let snap =
            r#"{"saved_universe":{"state":"ok","symbols":["NSE:RELIANCE","NSE:TCS"],"error":""}}"#;
        apply_snapshot_json(&mut st, &serde_json::from_str(snap).unwrap());
        assert_eq!(st.saved_universe_symbols.len(), 2);
        assert!(!st.is_dirty());

        // Remove RELIANCE by token
        st.interaction_symremove("RELIANCE");
        assert_eq!(st.universe_selected, vec!["NSE:TCS".to_string()]);
        assert!(st.is_universe_dirty());
        assert!(st.is_dirty());

        // Save new single-stock universe
        st.interaction_save();
        assert_eq!(st.universe_save_state(), &UniverseSaveState::Pending);
        st.apply_universe_result("OBR", true, "");
        assert_eq!(st.saved_universe_symbols, vec!["NSE:TCS".to_string()]);
        assert!(!st.is_dirty());
        let view = project(&st);
        assert_eq!(view.saved_universe_chips, vec!["NSE:TCS"]);
        assert_eq!(view.universe_count_line, "1 stock saved");
    }

    #[test]
    fn money_split_carries_a_hundredth_that_rounds_to_one_hundred() {
        // 1234.999 → 123499.9 hundredths → rounds to 123500 → whole 1235,
        // frac 0. The old `trunc()` + separate `round()` pair produced the
        // impossible ".100" whenever the fraction rounded up past 99.
        assert_eq!(split_rupees(1234.999), Some((1235, 0)));
        assert_eq!(split_rupees(0.999), Some((1, 0)));
        // 0.005 is exactly 0.5 hundredths and `f64::round` is half-away-from-
        // zero, so it rounds UP to 0.01.
        assert_eq!(split_rupees(0.005), Some((0, 1)));
        assert_eq!(split_rupees(0.006), Some((0, 1)));
        assert_eq!(split_rupees(0.004), Some((0, 0)));
        assert_eq!(split_rupees(1234.564), Some((1234, 56)));
        assert_eq!(split_rupees(0.0), Some((0, 0)));
        // Non-finite / negative / out-of-i64 → honest absence, never a
        // saturating 19-digit "amount".
        assert_eq!(split_rupees(f64::NAN), None);
        assert_eq!(split_rupees(f64::INFINITY), None);
        assert_eq!(split_rupees(-1.0), None);
        assert_eq!(split_rupees(1e30), None);
        // Rendered money keeps Indian grouping and never shows a 3-digit frac.
        assert_eq!(inr_body(1234.999), "1,235.00");
        assert_eq!(inr_body(1234567.8), "12,34,567.80");
        assert_eq!(inr_body(1e30), "N/A");
        assert!(!inr_body(9.999).contains(".100"));
        assert_eq!(western_signed2(9.999), "+10.00");
        assert_eq!(western_signed2(-9.999), "-10.00");
        assert_eq!(western_signed2(f64::NAN), "+N/A");
    }

    #[test]
    fn iso_minutes_validates_the_calendar_and_the_clock() {
        // Real timestamp maps to real minutes.
        let jan2 = iso_minutes("2026-01-02T09:15:00".to_string());
        assert!(jan2.is_finite());
        assert_eq!(jan2, iso_minutes("2026-01-02T09:15:00".to_string()));
        // Ordering still follows the calendar.
        assert!(iso_minutes("2026-01-02T10:00:00".to_string()) > jan2);
        assert!(iso_minutes("2026-01-03T09:15:00".to_string()) > jan2);
        // Impossible civil dates sink (NaN sorts to the bottom) instead of
        // producing a plausible-but-wrong timestamp among real trades.
        for bad in [
            "2026-13-01T09:15:00", // month 13
            "2026-00-01T09:15:00", // month 0
            "2026-01-32T09:15:00", // day 32
            "2026-01-00T09:15:00", // day 0
            "2026-02-30T09:15:00", // February 30
            "2023-02-29T09:15:00", // not a leap year
            "2026-01-02T25:15:00", // hour 25
            "2026-01-02T09:61:00", // minute 61
            "not-a-timestamp",
        ] {
            assert!(
                iso_minutes(bad.to_string()).is_nan(),
                "{bad} must not produce a time"
            );
        }
        // Legal leap day and end-of-day still parse.
        assert!(iso_minutes("2024-02-29T09:15:00".to_string()).is_finite());
        assert!(iso_minutes("2026-01-02T24:00:00".to_string()).is_finite());
        // A non-ASCII boundary must not panic.
        assert!(iso_minutes("2026-é1-02T09:15:00".to_string()).is_nan());
    }

    #[test]
    fn run_progress_counts_are_read_as_integers_and_reject_non_finite() {
        // Integer counts survive exactly, including past 2^24 where an
        // `as_f64` round-trip loses precision.
        let big = 16_777_217i64;
        let value = serde_json::json!({
            "stage": "data",
            "stage_pct": 42,
            "total": big,
            "completed": big - 1,
            "remaining": 1,
            "done": 12345,
            "bars": 22_196_447,
            "pct": 55.5,
            "elapsed_secs": 12.25,
            "eta_secs": 30.0,
        });
        let progress = RunProgress::from_json(&value);
        assert_eq!(progress.total, big as i32);
        assert_eq!(progress.completed, big as i32 - 1);
        assert_eq!(progress.remaining, 1);
        assert_eq!(progress.done, 12345);
        assert_eq!(progress.bars, 22_196_447);
        assert!((progress.pct - 55.5).abs() < 1e-3);
        assert!((progress.stage_pct - 42.0).abs() < 1e-3);
        assert_eq!(progress.eta_secs, Some(30.0));

        // Non-finite / missing floats never reach Slint as NaN.
        let dirty = serde_json::json!({
            "stage_pct": "NaN",
            "pct": null,
            "elapsed_secs": null,
            "net_pnl": null,
            "eta_secs": null,
            "throughput": null,
        });
        let progress = RunProgress::from_json(&dirty);
        assert_eq!(progress.stage_pct, 0.0);
        assert_eq!(progress.pct, 0.0);
        assert_eq!(progress.elapsed_secs, 0.0);
        assert_eq!(progress.net_pnl, 0.0);
        assert_eq!(progress.throughput, 0.0);
        assert_eq!(progress.eta_secs, None);

        // A non-integer count is not silently truncated into a real total.
        let fractional = serde_json::json!({"total": 12.5, "completed": 3.9});
        let progress = RunProgress::from_json(&fractional);
        assert_eq!(progress.total, 0);
        assert_eq!(progress.completed, 0);

        // headline_total falls back to total only when genuinely absent.
        let no_headline = RunProgress::from_json(&serde_json::json!({"total": 527}));
        assert_eq!(no_headline.headline_total, 527);
        let explicit_zero =
            RunProgress::from_json(&serde_json::json!({"total": 527, "headline_total": 0}));
        assert_eq!(explicit_zero.headline_total, 0);
    }

    fn obr() -> LabStrategy {
        LabStrategy {
            name: "OBR".into(),
            description: "Opening Breakout Strategy".into(),
            tags: vec!["BREAKOUT".into(), "INTRADAY".into(), "SYSTEMATIC".into()],
            version: "1.0".into(),
            modified: "11 Sep 26".into(),
            favorite: true,
            last_backtest: "—".into(),
            stocks: Vec::new(),
            stock_source: "none".into(),
        }
    }

    fn results() -> LabResults {
        LabResults {
            kpis: vec![Kpi {
                label: "NET P&L".into(),
                value: "+₹1,85,236".into(),
                tone: Tone::Positive,
                emphasized: true,
            }],
            net_pnl: Some(185236.0),
            max_drawdown_pct: Some(8.30),
            ranking: vec![RankRow {
                rank: "1".into(),
                symbol: "RELIANCE".into(),
                pnl: "₹1,85,236.00".into(),
                ret: "+18.50%".into(),
                trades: "71".into(),
                win: "52.1%".into(),
                pf: "1.42".into(),
                dd: "-8.30%".into(),
                sharpe: "1.15".into(),
                pnl_tone: Tone::Positive,
                pf_tone: Tone::Positive,
                unranked: false,
                sort: [185236.0, 18.5, 71.0, 52.1, 1.42, 8.3, 1.15],
            }],
            trades: vec![TradeRow {
                no: "1".into(),
                abs_index: 0,
                symbol: "RELIANCE".into(),
                side: "LONG".into(),
                entry: "2801.10".into(),
                entry_px: "2801.10".into(),
                exit: "2812.40".into(),
                exit_px: "2812.40".into(),
                pnl: "+11.30".into(),
                r: "0.42".into(),
                bars: "5".into(),
                reason: "TARGET".into(),
                pnl_tone: Tone::Positive,
                selected: false,
                sort: [29_000.0, 11_230.4, 0.42, 5.0],
            }],
            equity: vec![(0.0, 0.5), (1.0, 0.9)],
            drawdown: vec![],
            equity_y: Some((10_000.0, 12_34_567.0)),
            drawdown_y: Some((-8.30, 0.0)),
            equity_raw: Vec::new(),
            risk_notes: vec!["Max DD -8.3% over 1000 rolling days".into()],
            forensic_meta: HashMap::new(),
            stock_metrics: HashMap::new(),
        }
    }

    fn state_with_obr() -> LabState {
        let mut st = LabState {
            strategies: vec![obr(), {
                let mut s = obr();
                s.name = "SMA".into();
                s.description = "SMA crossover".into();
                s.favorite = false;
                s
            }],
            ..LabState::default()
        };
        st.config = LabConfig {
            universe: "RELIANCE".into(),
            timeframe: "15m".into(),
            dates: "02 Jan → 12 Sep '26".into(),
            capital: "₹10,00,000".into(),
        };
        st
    }

    #[test]
    fn selection_updates_workspace_immediately() {
        // The #1 bug class: library selection must never coexist with a
        // "No strategy" workspace.
        let mut st = state_with_obr();
        let empty = project(&st);
        assert!(!empty.has_strategy);
        assert_eq!(empty.name, "No strategy");
        assert_eq!(empty.state_label, "● NO STRATEGY");

        assert!(st.select(0));
        let view = project(&st);
        assert!(view.has_strategy);
        assert_eq!(view.name, "OBR");
        assert_eq!(view.description, "Opening Breakout Strategy");
        assert_eq!(view.tags, "BREAKOUT · INTRADAY · SYSTEMATIC");
        assert_eq!(view.state_label, "● READY");
        // Selection is unmistakable in the library list too.
        assert!(view.library[0].selected);
        assert!(!view.library[1].selected);
    }

    #[test]
    fn switch_preserves_per_strategy_results_params_and_code() {
        // Socket cache: A results/params/code must survive a B detour and
        // never render under B's name in between.
        let mut st = state_with_obr();
        assert!(st.select(0));
        st.code = "code-A".into();
        st.code_owner = Some("OBR".into());
        st.params = vec![ParamItem {
            key: "refIndex".into(),
            label: "REF".into(),
            value: "3".into(),
            minimum: "1".into(),
            maximum: "10".into(),
            decimals: 0,
        }];
        st.apply_result(results());
        assert!(st.results.is_some());

        assert!(st.select(1));
        assert_eq!(st.selected_strategy().unwrap().name, "SMA");
        assert!(st.results.is_none(), "B must not show A's results");
        assert!(st.params.is_empty());
        assert!(st.code.is_empty(), "B must not inherit A's editor buffer");
        assert_eq!(st.code_owner, None);
        // Locked shell config untouched by the switch.
        assert_eq!(st.config.timeframe, "15m");
        assert_eq!(st.config.capital, "₹10,00,000");

        assert!(st.select(0));
        assert!(st.results.is_some(), "A results restored from cache");
        assert_eq!(st.params.len(), 1);
        assert_eq!(st.params[0].value, "3");
        assert_eq!(st.code, "code-A");
        assert_eq!(st.code_owner.as_deref(), Some("OBR"));
        assert!(!st.outdated);
    }

    #[test]
    fn param_edit_invalidates_results_via_run_key() {
        let mut st = state_with_obr();
        assert!(st.select(0));
        st.params = vec![ParamItem {
            key: "refIndex".into(),
            label: "REF".into(),
            value: "3".into(),
            minimum: "1".into(),
            maximum: "10".into(),
            decimals: 0,
        }];
        st.apply_result(results());
        assert!(!st.outdated);
        st.interaction_param("refIndex", "5");
        assert_eq!(st.params[0].value, "5");
        assert!(st.outdated, "params are part of run identity");
        assert!(
            st.pending_actions.is_empty(),
            "param edits are local drafts"
        );
    }

    #[test]
    fn snapshot_empty_config_never_overwrites_locked_controls() {
        let mut st = state_with_obr();
        assert!(st.select(0));
        let before = st.config.clone();
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "selected_name": "OBR",
                "config": {"universe": "", "timeframe": "", "dates": "", "capital": ""},
                "cfg_edit": {"dates_start": "", "dates_end": ""},
            }),
        );
        assert_eq!(st.config, before);
        assert_eq!(st.cfg_dates_start, "");
    }

    #[test]
    fn search_and_filter_shape_the_library() {
        let mut st = state_with_obr();
        st.set_search("sm");
        let view = project(&st);
        assert_eq!(view.library.len(), 1);
        assert_eq!(view.library[0].name, "SMA");

        st.set_search("");
        st.set_filter(LibFilter::Favorites);
        let view = project(&st);
        assert_eq!(view.library.len(), 1);
        assert!(view.library[0].favorite);
    }

    #[test]
    fn results_are_never_fabricated_without_apply_result() {
        let mut st = state_with_obr();
        st.select(0);
        let view = project(&st);
        assert!(!view.show_results);
        assert!(view.ranking.is_empty());
        assert!(view.equity.is_empty());
        // Placeholder KPI band ("--", tile vocabulary), never zero-filled.
        assert!(view.kpis.iter().all(|k| k.value == "--"));
        assert!(view
            .kpis
            .iter()
            .any(|k| k.emphasized && k.label == "NET P&L"));
    }

    #[test]
    fn completed_results_project_with_tones_and_ranking() {
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.universe_selected = vec!["RELIANCE".into()];
        assert!(st.start_run());
        assert_eq!(project(&st).state_label, "● RUNNING…");
        st.apply_result(results());
        let view = project(&st);
        assert!(view.show_results);
        assert_eq!(view.state_label, "✓ COMPLETE");
        assert_eq!(view.kpis[0].value, "+₹1,85,236");
        assert_eq!(view.kpis[0].tone, Tone::Positive.kind());
        assert_eq!(view.ranking.len(), 1);
        assert_eq!(view.ranking[0].symbol, "RELIANCE");
        assert!(!view.equity.is_empty());
        assert_eq!(
            view.empty_reason,
            "No backtest results yet — run the backtest"
        );
    }

    #[test]
    fn config_change_marks_results_outdated_compactly() {
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.start_run();
        st.apply_result(results());
        assert!(!st.outdated);
        st.edit_config(|c| c.timeframe = "5m".into());
        assert!(st.outdated);
        let view = project(&st);
        assert!(view.outdated);
        // Outdated run keeps prior results attached but the summary flags them.
        assert_eq!(view.empty_reason, "Results are outdated — run again");
        // Changing back makes them current again (fingerprint match).
        st.edit_config(|c| c.timeframe = "15m".into());
        assert!(!st.outdated);
    }

    #[test]
    fn run_requires_engine_and_selection_never_fakes() {
        let mut st = state_with_obr();
        st.select(0);
        // A runnable workspace needs a real selection, timeframe and capital.
        st.universe_selected = vec!["RELIANCE".into()];
        st.timeframes = vec!["15m".into()];
        st.timeframe_index = 0;
        st.cfg_capital = "100000".into();
        // No engine bridge -> RUN disabled, start_run refused.
        assert!(!st.engine_wired);
        assert!(!st.start_run());
        assert!(!project(&st).run_enabled);
        st.engine_wired = true;
        assert!(project(&st).run_enabled);
        assert!(st.start_run());
        // While running, RUN stays disabled until the run settles.
        assert!(!project(&st).run_enabled);
    }

    #[test]
    fn mode_lives_in_state_not_a_floating_indicator() {
        let mut st = state_with_obr();
        st.select(0);
        st.set_mode(LabMode::Compare);
        let view = project(&st);
        assert_eq!(view.mode, LabMode::Compare.kind());
        assert!(view.config_summary.starts_with("COMPARE"));
    }

    #[test]
    fn invalid_select_and_tab_are_noops() {
        let mut st = state_with_obr();
        assert!(!st.select(99));
        assert!(st.selected.is_none());
        st.set_tab(99);
        assert_eq!(st.tab, 0);
    }

    #[test]
    fn editor_tab_is_local_but_result_tabs_reach_result_pages() {
        let mut st = state_with_obr();
        st.interaction_tab(0);
        assert_eq!(st.tab, 0);
        assert!(st.pending_actions.is_empty());
        st.interaction_tab(2);
        assert_eq!(st.tab, 2);
        // Native TRADES (2) → legacy result-stack page 1.
        assert_eq!(st.pending_actions, vec!["tab:1".to_string()]);
    }

    #[test]
    fn save_and_compile_carry_the_working_buffer() {
        let mut st = state_with_obr();
        st.interaction_codeedit("strategy code v2");
        assert_eq!(project(&st).dirty, true);
        st.interaction_save();
        st.interaction_compile();
        assert_eq!(
            st.pending_actions,
            vec![
                "save:strategy code v2".to_string(),
                "compile:strategy code v2".to_string()
            ]
        );
    }

    fn money_state(capital: &str, net: Option<f64>, dd: Option<f64>) -> LabState {
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.cfg_capital = capital.into();
        let mut r = results();
        r.net_pnl = net;
        r.max_drawdown_pct = dd;
        st.apply_result(r);
        st
    }

    #[test]
    fn ending_capital_is_run_capital_plus_signed_net() {
        // Independently computed expectations (capital + net, charges
        // already inside the engine's net figure — applied exactly once).
        let cases: [(f64, &str); 4] = [
            (-925.76, "₹9,074.24"),
            (925.76, "₹10,925.76"),
            (0.0, "₹10,000.00"),
            (-10_000.0, "₹0.00"),
        ];
        for (net, expected) in cases {
            let st = money_state("10000", Some(net), Some(76.10));
            let view = project(&st);
            assert_eq!(view.run_capital_label, "₹10,000.00", "net={net}");
            assert_eq!(view.ending_capital, expected, "net={net}");
            assert_eq!(view.max_drawdown, "-76.10%", "net={net}");
            assert_eq!(view.max_drawdown_tone, 3, "net={net}");
        }
    }

    #[test]
    fn ending_capital_uses_no_fees_twice_and_survives_draft_edits() {
        // Fees fixture through the real snapshot parser: the engine's
        // net_profit is already net of charges, so ending capital is
        // capital + net_profit exactly once — never minus fees again.
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.cfg_capital = "10000".into();
        let block = serde_json::json!({
            "metrics": {
                "net_profit": -925.76, "fees": 74.24, "total_trades": 12,
                "win_rate": 41.7, "profit_factor": 0.82,
                "expectancy": -77.15, "max_drawdown_pct": 76.10
            },
            "ranking": [], "trades": []
        });
        st.apply_result(block_to_results(&block));
        assert_eq!(project(&st).ending_capital, "₹9,074.24");
        // Draft capital move AFTER the run must not rewrite the old result.
        st.interaction_capital("25000");
        let view = project(&st);
        assert_eq!(view.ending_capital, "₹9,074.24");
        assert_eq!(view.run_capital_label, "₹10,000.00");
    }

    #[test]
    fn snapshot_params_string_values_and_zero_survive() {
        // Production producer ships string values (describe_strategy:
        // str(spec.default)); a numeric-only parse blanked every field.
        let mut st = state_with_obr();
        st.selected = Some(0);
        let snap = serde_json::json!({
            "params": [
                {"key": "commission_pct", "label": "Commission %", "value": "0.10",
                 "minimum": "0", "maximum": "2.5", "decimals": 2},
                {"key": "line_ext_bars", "label": "Line Extension (Bars)", "value": "3",
                 "minimum": 0, "maximum": 20, "decimals": 0},
                {"key": "threshold", "label": "C1 threshold", "value": 0.35,
                 "minimum": 0.0, "maximum": 5.0, "decimals": 2},
                {"key": "zero_param", "label": "Zero sample", "value": "0",
                 "minimum": "0", "maximum": "1", "decimals": 0},
            ]
        });
        apply_snapshot_json(&mut st, &snap);
        let params = project(&st).params;
        assert_eq!(params.len(), 4);
        assert_eq!(params[0].value, "0.10");
        assert_eq!(params[0].minimum, "0");
        assert_eq!(params[0].maximum, "2.5");
        assert_eq!(params[1].value, "3");
        assert_eq!(params[2].value, "0.35");
        assert_eq!(params[3].value, "0", "zero is a value, never missing");
    }

    #[test]
    fn snapshot_restored_run_freezes_capital_and_signs_rank_pnl() {
        // Production-format restored run (the screenshot case): snapshot
        // results landing without apply_result must still freeze the
        // run's own capital; ranking P&L carries explicit signs.
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.cfg_capital = "25000".into(); // draft moved AFTER the run
        let curve: Vec<serde_json::Value> = (0..=383)
            .map(|i| {
                let equity = 10_000.0 - 1382.34 * (i as f64 / 383.0);
                serde_json::json!({"equity": equity, "drawdown_pct": -26.76 * (i as f64 / 383.0)})
            })
            .collect();
        let snap = serde_json::json!({
            "run": "complete",
            "cfg_edit": {"capital": 10000.0, "timeframe": "30m", "timeframes": ["30m"],
                         "dates_start": "2025-06-23", "dates_end": "2026-12-23",
                         "universe_csv": "ABLBL,ACMESOLAR,ACE,ACUTAAS"},
            "config": {"capital": "₹10,000", "timeframe": "30m", "dates": "2025-06-23 → 2026-12-23",
                       "universe": "ABLBL, ACMESOLAR, ACE, ACUTAAS"},
            "results": {
                "metrics": {"net_profit": -1382.34, "total_trades": 383,
                            "max_drawdown_pct": 26.76, "win_rate": 47.5,
                            "profit_factor": 0.91, "expectancy": -3.61, "avg_trade": -3.61},
                "ranking": [
                    {"rank": 1, "symbol": "ABLBL", "net_profit": 932.45, "return_pct": 9.32,
                     "total_trades": 91, "win_rate": 50.0, "profit_factor": 1.2,
                     "max_drawdown_pct": 10.0, "sharpe_ratio": 0.8, "status": "ranked"},
                    {"rank": 2, "symbol": "ACMESOLAR", "net_profit": -160.28, "return_pct": -1.60,
                     "total_trades": 106, "win_rate": 45.0, "profit_factor": 0.9,
                     "max_drawdown_pct": 12.0, "sharpe_ratio": -0.2, "status": "ranked"},
                    {"rank": 3, "symbol": "ACE", "net_profit": -391.15, "return_pct": -3.91,
                     "total_trades": 97, "win_rate": 44.0, "profit_factor": 0.85,
                     "max_drawdown_pct": 18.0, "sharpe_ratio": -0.4, "status": "ranked"},
                    {"rank": 4, "symbol": "ACUTAAS", "net_profit": -1763.36, "return_pct": -17.63,
                     "total_trades": 89, "win_rate": 40.0, "profit_factor": 0.6,
                     "max_drawdown_pct": 26.76, "sharpe_ratio": -0.9, "status": "ranked"},
                ],
                "trades": [],
                "equity_curve": curve,
                "risk_notes": [],
            }
        });
        apply_snapshot_json(&mut st, &snap);
        let view = project(&st);
        assert_eq!(view.run_capital_label, "₹10,000.00");
        assert_eq!(view.ending_capital, "₹8,617.66");
        assert_eq!(view.max_drawdown, "-26.76%");
        let by_symbol: std::collections::HashMap<&str, &str> = view
            .ranking
            .iter()
            .map(|r| (r.symbol.as_str(), r.pnl.as_str()))
            .collect();
        assert_eq!(by_symbol["ABLBL"], "+₹932.45");
        assert_eq!(by_symbol["ACMESOLAR"], "-₹160.28");
        assert_eq!(by_symbol["ACE"], "-₹391.15");
        assert_eq!(by_symbol["ACUTAAS"], "-₹1,763.36");
        // Chart series spans the plot: first point top, last at bottom.
        assert_eq!(view.equity.len(), 384);
        assert!(
            (view.equity[0].1 - 1.0).abs() < 0.001,
            "first equity y={}",
            view.equity[0].1
        );
        assert!(
            view.equity[383].1.abs() < 0.001,
            "last equity y={}",
            view.equity[383].1
        );
        assert_eq!(view.equity_y_max_label, "₹10,000.00");
        assert_eq!(view.equity_y_min_label, "₹8,617.66");
    }

    #[test]
    fn picker_presets_disable_spans_before_coverage() {
        let first = parse_iso_days("2025-06-23").unwrap();
        let last = parse_iso_days("2026-12-23").unwrap();
        let presets = picker_presets(last, first, last);
        assert_eq!(presets.len(), 9);
        let enabled: Vec<(&str, bool)> = presets
            .iter()
            .map(|p| (p.label.as_str(), p.enabled))
            .collect();
        assert!(enabled.contains(&("1M", true)));
        assert!(enabled.contains(&("1Y", true)));
        assert!(
            enabled.contains(&("3Y", false)),
            "3Y starts before coverage"
        );
        assert!(enabled.contains(&("5Y", false)));
        assert!(enabled.contains(&("10Y", false)));
        assert!(enabled.contains(&("MAX", true)));
        assert!(enabled.contains(&("Common", false)));
        assert_eq!(presets[7].start_days as i64, first);
        assert_eq!(presets[7].end_days as i64, last);
    }

    #[test]
    fn manual_dates_validate_real_calendar_dates() {
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.cfg_dates_start = "2026-01-05".into();
        st.cfg_dates_end = "2026-01-09".into();
        // Valid cross-year range commits through the ISO path.
        st.interaction_dates_manual("23/06/2025", "23/12/2026");
        assert_eq!(st.cfg_dates_start, "2025-06-23");
        assert_eq!(st.cfg_dates_end, "2026-12-23");
        assert!(project(&st).dates_error.is_empty());
        // Impossible date rejected; committed range untouched.
        st.interaction_dates_manual("31/02/2026", "23/12/2026");
        assert_eq!(st.cfg_dates_start, "2025-06-23");
        assert!(
            project(&st).dates_error.contains("DD/MM/YYYY"),
            "{}",
            project(&st).dates_error
        );
        // Leap day: valid in 2024, invalid in 2026.
        st.interaction_dates_manual("29/02/2024", "01/03/2024");
        assert_eq!(st.cfg_dates_start, "2024-02-29");
        st.interaction_dates_manual("29/02/2026", "01/03/2026");
        assert_eq!(st.cfg_dates_start, "2024-02-29");
        // Reversed range rejected with its own message.
        st.interaction_dates_manual("23/12/2026", "23/06/2025");
        assert_eq!(st.cfg_dates_start, "2024-02-29");
        assert!(
            project(&st).dates_error.contains("before start"),
            "{}",
            project(&st).dates_error
        );
    }

    #[test]
    fn equity_modes_transform_the_same_raw_series() {
        let mut st = state_with_obr();
        st.selected = Some(0);
        let curve: Vec<serde_json::Value> = (0..=10)
            .map(|i| {
                serde_json::json!({
                    "equity": 10_000.0 - 1382.34 * (i as f64 / 10.0),
                    "drawdown_pct": 0.0,
                })
            })
            .collect();
        let snap = serde_json::json!({
            "run": "complete",
            "cfg_edit": {"capital": 10000.0, "timeframe": "30m", "timeframes": ["30m"],
                         "dates_start": "2025-06-23", "dates_end": "2026-12-23",
                         "universe_csv": "AAA"},
            "results": {
                "metrics": {"net_profit": -1382.34, "total_trades": 10, "max_drawdown_pct": 13.82},
                "ranking": [], "trades": [], "equity_curve": curve, "risk_notes": [],
            }
        });
        apply_snapshot_json(&mut st, &snap);
        // Equity mode: account values.
        let v = project(&st);
        assert_eq!(v.equity_y_max_label, "₹10,000.00");
        assert_eq!(v.equity_y_min_label, "₹8,617.66");
        assert!((v.equity[0].1 - 1.0).abs() < 0.001);
        assert!(v.equity[10].1.abs() < 0.001);
        // Cumulative mode: signed P&L from the same raw series.
        st.interaction_equity_view(1);
        let v = project(&st);
        assert_eq!(v.equity_y_max_label, "₹0.00");
        assert_eq!(v.equity_y_min_label, "-₹1,382.34");
        assert!((v.equity[0].1 - 1.0).abs() < 0.001);
        assert!(v.equity[10].1.abs() < 0.001);
        // Return % mode: percent units.
        st.interaction_equity_view(2);
        let v = project(&st);
        assert_eq!(v.equity_y_max_label, "0.00%");
        assert_eq!(v.equity_y_min_label, "-13.82%");
    }

    #[test]
    fn strategy_stock_import_replaces_draft_exactly_and_independently() {
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.universe_symbols = vec![
            "RELIANCE".into(),
            "TCS".into(),
            "INFY".into(),
            "SBIN".into(),
        ];
        st.strategies.push(LabStrategy {
            name: "SRC21".into(),
            description: String::new(),
            tags: Vec::new(),
            version: String::new(),
            modified: String::new(),
            favorite: false,
            last_backtest: String::new(),
            stocks: vec!["TCS".into(), "SBIN".into(), "TCS".into()],
            stock_source: "registered".into(),
        });
        st.strategies.push(LabStrategy {
            name: "ZERO".into(),
            description: String::new(),
            tags: Vec::new(),
            version: String::new(),
            modified: String::new(),
            favorite: false,
            last_backtest: String::new(),
            stocks: Vec::new(),
            stock_source: "none".into(),
        });
        // Start from "everything selected".
        st.sym_draft = st.universe_symbols.clone();
        assert_eq!(
            project(&st).sym_source_mode,
            0,
            "draft == universe is All mode"
        );

        // One-click import: draft becomes EXACTLY the strategy's stocks
        // (deduplicated), backtested strategy untouched.
        st.interaction_symsource_strategy("SRC21");
        assert_eq!(st.sym_draft, vec!["TCS".to_string(), "SBIN".to_string()]);
        assert_eq!(st.selected, Some(0), "backtest strategy never changes");
        let v = project(&st);
        assert_eq!(v.sym_source_mode, 1);
        assert_eq!(v.sym_source_strategy, "SRC21");
        assert_eq!(v.sym_apply_label, "Apply 2 Stocks");

        // Manual toggle stays scoped to the imported list: rows remain
        // searchable/togglable, never silently collapsing to the old universe.
        st.interaction_symtoggle("TCS");
        assert_eq!(st.sym_draft, vec!["SBIN".to_string()]);
        let v = project(&st);
        assert_eq!(v.sym_source_mode, 1);
        assert_eq!(v.sym_visible, vec!["TCS".to_string(), "SBIN".to_string()]);
        assert_eq!(v.sym_visible_on, vec![false, true]);
        st.interaction_symsearch("tc");
        assert_eq!(st.sym_visible(), vec!["TCS".to_string()]);
        st.interaction_symall();
        assert_eq!(st.sym_draft, vec!["SBIN".to_string(), "TCS".to_string()]);
        st.interaction_symsearch("");

        // Imported symbols outside the shared universe stay in the EXACT
        // submitted list (backend resolves/refuses explicitly, no silent drop).
        st.universe_symbols = vec!["RELIANCE".into()];
        st.interaction_symsource_strategy("SRC21");
        st.interaction_symapply();
        assert!(!st.sym_open);
        assert!(st.universe_apply_pending);
        assert!(st
            .pending_actions
            .last()
            .unwrap()
            .contains(r#""symbols":["TCS","SBIN"]"#));
        st.pending_actions.clear();
        st.universe_apply_pending = false;

        // Zero-stock strategy: empty draft, explicit mode (never all), and
        // the configured count says 0 (drives the explicit empty message).
        st.interaction_symsource_strategy("ZERO");
        assert!(st.sym_draft.is_empty());
        let v = project(&st);
        assert_eq!(v.sym_source_mode, 1);
        assert_eq!(v.sym_source_strategy, "ZERO");
        assert_eq!(v.sym_source_configured_count, 0);
        assert_eq!(v.sym_apply_label, "Apply");
        assert!(v.sym_visible.is_empty());
        // No row invents membership on an empty strategy.
        st.interaction_symtoggle("RELIANCE");
        assert!(st.sym_draft.is_empty());

        // Clearing source scope returns the table to the shared universe.
        st.interaction_symsource_strategy("");
        let v = project(&st);
        assert_eq!(v.sym_visible, vec!["RELIANCE".to_string()]);
        assert_ne!(v.sym_source_mode, 1);

        // Unknown strategy: draft untouched.
        st.sym_draft = vec!["RELIANCE".into()];
        st.interaction_symsource_strategy("NOPE");
        assert_eq!(st.sym_draft, vec!["RELIANCE".to_string()]);

        // Strategy dropdown lists ALL registered strategies even when the
        // sidebar search/filter hides them, with real deduplicated counts.
        st.set_search("zzzz-no-sidebar-match");
        assert!(st.visible_strategies().is_empty());
        st.interaction_sym_strategy_search("src");
        let v = project(&st);
        assert_eq!(v.sym_strategy_options.len(), 1);
        assert_eq!(v.sym_strategy_options[0].name, "SRC21");
        assert_eq!(v.sym_strategy_options[0].stock_count, 2);
        st.interaction_sym_strategy_search("");
        assert_eq!(project(&st).sym_strategy_options.len(), 4);
    }

    #[test]
    fn sym_source_strategy_apply_replaces_523_with_22_and_admits_new_local_member() {
        // Exact repro: All Stocks (523) -> Apply -> Strategy Stocks -> 22 stocks
        // (including one newly data-backed symbol absent from initial 523) ->
        // Select Filtered -> sym-apply -> backend ACK commits exact 22.
        let mut st = LabState::default();
        st.engine_wired = true;
        let master_523: Vec<String> = (1..=523).map(|i| format!("NSE:STK{i:03}")).collect();
        let mut strat_22: Vec<String> = (1..=21).map(|i| format!("NSE:STK{i:03}")).collect();
        strat_22.push("NSE:VIKRAN".to_string()); // newly downloaded local DB
        let mut strat = strategy_fixture();
        strat.name = "OBR C1C4".into();
        strat.stocks = strat_22.clone();
        st.strategies = vec![strat];
        st.selected = Some(0);
        st.universe_symbols = master_523.clone();
        st.universe_selected = master_523.clone();
        st.cfg_universe_csv = master_523.join(",");
        st.cfg_universe_count = 523;
        st.universe_revision = 10;

        // 1. Apply 523 from All Stocks.
        st.interaction_symopen();
        st.interaction_symall();
        st.interaction_symapply();
        st.apply_universe_ack(&master_523, "OBR C1C4", true, "", Some(11));
        assert_eq!(st.universe_selected.len(), 523);
        assert_eq!(project(&st).sym_button_line, "523 STOCKS");

        // 2. Re-open -> Strategy Stocks -> Clear -> pick OBR C1C4 (22) -> Select Filtered -> Apply.
        st.interaction_symopen();
        st.interaction_symclear();
        st.interaction_symsource_strategy("OBR C1C4");
        st.interaction_symall();
        let before = project(&st);
        assert_eq!(before.sym_source_mode, 1);
        assert_eq!(before.sym_apply_label, "Apply 22 Stocks");
        st.interaction_symapply();
        assert!(st.universe_apply_pending);
        let raw_action = st.pending_actions.pop().expect("universe action queued");
        assert!(raw_action.contains(r#""NSE:VIKRAN""#));
        assert!(raw_action.contains(r#""expected_revision":11"#));

        // 3. Backend admits VIKRAN.db and ACKs exact 22.
        st.apply_universe_ack(&strat_22, "OBR C1C4", true, "", Some(12));
        let after = project(&st);
        assert!(!st.universe_apply_pending);
        assert_eq!(st.universe_selected.len(), 22);
        assert_eq!(st.universe_selected, strat_22);
        assert_eq!(after.sym_button_line, "22 STOCKS");
        assert_eq!(st.cfg_universe_count, 22);
        assert!(st.universe_symbols.iter().any(|s| s == "NSE:VIKRAN"));
        assert_eq!(st.universe_symbols.len(), 524);

        // 4. Backend refusal never silently drops selection and surfaces exact error.
        st.interaction_symopen();
        st.interaction_symapply();
        st.apply_universe_ack(
            &[],
            "OBR C1C4",
            false,
            "NSE:BAD is outside the shared Universe.",
            Some(12),
        );
        let err_view = project(&st);
        assert_eq!(err_view.universe_state, "error");
        assert!(err_view.universe_error.contains("NSE:BAD"));
        assert_eq!(st.universe_selected.len(), 22);
    }

    #[test]
    fn ending_and_drawdown_missing_states_are_honest() {
        // No numeric net / drawdown reported → empty (UI missing state),
        // never a fabricated zero. True zero drawdown is "0.00%".
        let st = money_state("10000", None, None);
        let view = project(&st);
        assert_eq!(view.ending_capital, "");
        assert_eq!(view.max_drawdown, "");
        let st = money_state("10000", Some(0.0), Some(0.0));
        let view = project(&st);
        assert_eq!(view.ending_capital, "₹10,000.00");
        assert_eq!(view.max_drawdown, "0.00%");
        assert_eq!(view.max_drawdown_tone, 0);
    }

    #[test]
    fn editor_presenter_is_exclusive_and_compile_never_saves() {
        let mut st = state_with_obr();
        let view = project(&st);
        assert_eq!((view.editor_status, view.code_dirty), (0, false));
        assert_eq!(view.editor_status_label, "Saved");

        // Universe-only dirtiness must not dirty the editor presenter.
        st.selected = Some(0);
        st.universe_selected = vec!["RELIANCE".into()];
        st.saved_universe_symbols = vec!["RELIANCE".into(), "TCS".into()];
        let view = project(&st);
        assert!(view.dirty, "combined dirty still tracks the universe");
        assert!(
            !view.code_dirty,
            "editor presenter ignores universe dirtiness"
        );
        assert_eq!(view.editor_status, 0);

        // Code edit → DIRTY. Compile → OPERATION. Successful compile →
        // back to DIRTY (compile never marks the buffer saved).
        st.interaction_codeedit("strategy code v2");
        assert_eq!(project(&st).editor_status, 1);
        st.interaction_compile();
        let view = project(&st);
        assert_eq!(
            (view.editor_status, view.editor_status_label.as_str()),
            (2, "Compiling…")
        );
        st.resolve_compile(None);
        let view = project(&st);
        assert_eq!(view.editor_status, 1);
        assert!(view.code_dirty);

        // Edit during compile: the stale success must be dropped.
        st.interaction_compile();
        let pending_rev = st.compile_pending_rev;
        st.interaction_codeedit("strategy code v3");
        st.apply_compile_result(pending_rev, None);
        assert_eq!(project(&st).editor_status, 1);

        // Error at the current revision → OPERATION error; next edit clears it.
        st.interaction_compile();
        st.resolve_compile(Some("syntax error at line 3".into()));
        let view = project(&st);
        assert_eq!(view.editor_status, 3);
        assert_eq!(view.editor_status_label, "syntax error at line 3");
        assert!(
            view.code_dirty,
            "dirty data preserved independently of status"
        );
        st.interaction_codeedit("strategy code v4");
        assert_eq!(project(&st).editor_status, 1);

        // Reset restores the synced buffer → CLEAN.
        st.interaction_reset();
        let view = project(&st);
        assert_eq!((view.editor_status, view.code_dirty), (0, false));
    }

    #[test]
    fn lens_and_equity_view_are_view_local_and_bounded() {
        let mut st = state_with_obr();
        st.interaction_lens(4);
        assert_eq!(st.lens, 4);
        st.interaction_lens(9);
        assert_eq!(st.lens, 4); // out-of-range ignored
        st.interaction_equity_view(2);
        assert_eq!(st.equity_select, 2);
        st.interaction_equity_view(7);
        assert_eq!(st.equity_select, 2);
        assert!(st.pending_actions.is_empty());
    }

    #[test]
    fn inspector_close_and_reset_stay_local() {
        let mut st = state_with_obr();
        st.interaction_detail_close();
        assert!(project(&st).detail.is_none());
        st.interaction_codeedit("edited buffer");
        assert!(project(&st).dirty);
        st.interaction_reset();
        assert!(!project(&st).dirty);
        assert_eq!(project(&st).code, st.synced_code.clone());
        assert!(st.pending_actions.is_empty());
    }

    #[test]
    fn snapshot_adopts_backend_echo_and_formats_like_legacy() {
        let mut st = state_with_obr();
        st.select(0);
        st.interaction_codeedit("local unsaved edit");
        assert!(project(&st).dirty);
        let value: serde_json::Value = serde_json::from_str(
            r#"{"selected_name":"OBR","mode":"buy","run":"complete",
                "code":"backend code","cfg_edit":{"universe_csv":"RELIANCE,TCS"},
                "rankby":{"labels":["Net P&L","Return %"],"current":1,"search":"","desc":false},
                "results":{"metrics":{"net_profit":185236.4,"total_trades":71,
                "win_rate":52.14,"profit_factor":1.42,"expectancy":2609.2,
                "max_drawdown_pct":8.3,"sharpe_ratio":1.15,"avg_trade":260.5},
                "ranking":[{"rank":1,"symbol":"RELIANCE","status":"ranked",
                "net_profit":185236.4,"return_pct":18.5,"total_trades":71,
                "win_rate":52.14,"profit_factor":1.42,"max_drawdown_pct":8.3,
                "sharpe_ratio":1.15}],
                "trades":[{"symbol":"RELIANCE","side":"LONG",
                "entry_time":"2026-01-02T09:15:00","exit_time":"2026-01-02T15:30:00",
                "entry_px":2801.1,"exit_px":2812.4,"pnl":11230.4,"r_multiple":0.42,
                "bars":5,"reason":"TARGET","winning":true}],
                "equity_curve":[{"equity":1000000.0,"drawdown_pct":0.0},
                {"equity":1185236.4,"drawdown_pct":0.0}],
                "risk_notes":[]}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &value);
        // Backend echo wins; dirty clears (same as legacy open_buffer).
        assert_eq!(st.code, "backend code");
        assert!(!project(&st).dirty);
        let view = project(&st);
        assert!(view.show_results);
        // legacy MetricsTiles formats: grouped ₹, 1-decimal win rate, "--" none.
        assert_eq!(view.kpis[0].value, "₹1,85,236.40");
        assert_eq!(view.kpis[2].value, "52.1%");
        assert_eq!(view.kpis.len(), 8);
        // legacy _fill_row formats.
        assert_eq!(view.ranking[0].pnl, "+₹1,85,236.40");
        assert_eq!(view.ranking[0].ret, "+18.50%");
        // Criterion arrow follows the echoed box index (Return % → head 3).
        assert!(view.rank_heads[3].ends_with(" ▲"));
        assert!(!view.rank_heads[2].contains('▼'));
        // legacy _format_row formats: western P&L, plain R, bars, reason.
        assert_eq!(view.trades[0].pnl, "+11,230.40");
        assert_eq!(view.trades[0].entry_px, "2801.10");
        assert_eq!(view.trades[0].r, "0.42");
        assert_eq!(view.trades[0].bars, "5");
        assert_eq!(view.trades[0].reason, "TARGET");
        assert_eq!(view.trades[0].abs_index, 0);
        // Scope line counts ACTUAL result rows (this fixture has one row
        // for two selected symbols) — never the configured count alone.
        assert_eq!(view.ranking_count, "1 result row · 2 selected");
    }

    #[test]
    fn trade_blotter_renders_individual_trades_and_stays_virtual() {
        // The bug this fixes: the Trades lens showed STOCK-level summary rows
        // because nothing ever rendered `results.trades`. The blotter must show
        // real trade records — and only a viewport of them.
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: synthetic_trades(500),
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.rebuild_trade_view();
        let view = project(&st);
        // Individual records, not per-stock rows.
        assert!(!view.trades.is_empty());
        assert_eq!(view.trade_total, 500, "the honest total is the full list");
        assert!(
            view.trades.len() <= 40,
            "a 14-row viewport rendered {} rows",
            view.trades.len()
        );
        // Every rendered row is a distinct trade with its own identity.
        let symbols: Vec<&str> = view.trades.iter().map(|t| t.symbol.as_str()).collect();
        assert!(symbols.iter().all(|s| s.starts_with("SYM")));
        let numbers: Vec<&str> = view.trades.iter().map(|t| t.no.as_str()).collect();
        assert_eq!(numbers[0], "1", "rows are numbered from the dataset");
        // The lens is what routes the page; the projection is lens-agnostic, so
        // assert the routing decision instead (lens 1 == trades).
        st.interaction_lens(1);
        assert_eq!(project(&st).lens, 1);
    }

    #[test]
    fn trade_blotter_never_changes_a_trade_under_virtualization() {
        // Spec §34: virtualization must not alter order, identity or values.
        // Walk a 1000-trade list to the end, collecting what the window showed,
        // and compare against the engine order itself.
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: synthetic_trades(1_000),
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.rebuild_trade_view();
        let truth: Vec<(String, String, String)> = st
            .results
            .as_ref()
            .expect("results")
            .trades
            .iter()
            .map(|t| (t.no.clone(), t.symbol.clone(), t.pnl.clone()))
            .collect();
        let mut seen: Vec<(String, String, String)> = Vec::new();
        loop {
            let view = project(&st);
            assert!(view.trades.len() <= 40, "window stayed bounded");
            for row in &view.trades {
                seen.push((row.no.clone(), row.symbol.clone(), row.pnl.clone()));
            }
            if st.trade_win.scroll_px >= st.trade_win.max_scroll() {
                break;
            }
            st.interaction_trade_scroll(28.0);
        }
        // Overlapping bands repeat rows; the UNION must equal the engine list.
        let mut unique: Vec<(String, String, String)> = Vec::new();
        for row in seen {
            if !unique.contains(&row) {
                unique.push(row);
            }
        }
        assert_eq!(unique, truth, "every trade, in engine order, exactly once");
        // Top, middle and bottom are all reachable and non-empty.
        st.interaction_trade_scroll_to(0.0);
        assert!(!project(&st).trades.is_empty());
        st.interaction_trade_scroll_to(f32::MAX);
        assert!(!project(&st).trades.is_empty());
        assert_eq!(
            project(&st).trades.last().map(|t| t.no.clone()),
            Some("1000".into())
        );
    }

    #[test]
    fn trade_blotter_filters_and_sorts_over_the_complete_dataset() {
        // Spec §9/§10/§16: search and filters narrow the COMPLETE list, sorting
        // reorders it, and a keystroke never re-sorts what the user is reading.
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: synthetic_trades(300),
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.rebuild_trade_view();
        // Symbol search: a real subset, and the count is honest about it.
        st.interaction_tradefilter("SYM0001");
        let view = project(&st);
        let expected = st
            .results
            .as_ref()
            .expect("results")
            .trades
            .iter()
            .filter(|t| t.symbol.contains("SYM0001"))
            .count();
        assert_eq!(
            view.trade_total as usize, expected,
            "filter ran over every trade"
        );
        assert!(view.trades.iter().all(|t| t.symbol.contains("SYM0001")));
        // Side filter: LONG only.
        st.interaction_tradefilter("");
        st.interaction_trade_side(1);
        let view = project(&st);
        assert!(view.trades.iter().all(|t| t.side == "LONG"));
        assert!(view.trade_total > 0);
        // Result filter: losers only.
        st.interaction_trade_side(0);
        st.interaction_trade_result(2);
        let view = project(&st);
        assert!(view.trades.iter().all(|t| t.pnl_tone == Tone::Negative));
        st.interaction_trade_result(0);
        // Sort by P&L descending: the best trade leads the window.
        st.interaction_tradesort(1);
        let view = project(&st);
        let best = st
            .results
            .as_ref()
            .expect("results")
            .trades
            .iter()
            .map(|t| t.sort[1])
            .fold(f64::NEG_INFINITY, f64::max);
        assert_eq!(view.trades.first().map(|t| t.sort[1]), Some(best));
        // Sorting by a different column then flips the direction on re-pick.
        st.interaction_tradesort(3);
        assert!(st.trade_sort_desc);
    }

    #[test]
    fn trade_blotter_sr_numbering_stock_filter_stock_sort_and_asc_desc() {
        let make_row =
            |id: usize, sym: &str, entry_min: f64, pnl: f64, r: f64, reason: &str| TradeRow {
                no: (1000 + id).to_string(),
                abs_index: id as i32,
                symbol: sym.to_string(),
                side: if id % 2 == 0 { "LONG" } else { "SHORT" }.to_string(),
                entry: format!("2026-06-14 {:02}:15", 9 + (entry_min as i32 % 5)),
                entry_px: "100.00".into(),
                exit: "2026-06-14 15:15".into(),
                exit_px: "101.00".into(),
                pnl: format!("{pnl:+.2}"),
                r: format!("{r:+.2}"),
                bars: "4".into(),
                reason: reason.to_string(),
                pnl_tone: if pnl >= 0.0 {
                    Tone::Positive
                } else {
                    Tone::Negative
                },
                selected: false,
                sort: [entry_min, pnl, r, 4.0],
            };
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: vec![
                make_row(0, "ZOMATO", 300.0, 50.0, 1.0, "SIGNAL"),
                make_row(1, "AARTIIND", 200.0, -20.0, -0.5, "SL"),
                make_row(2, "ADANIENT", 400.0, 80.0, 2.0, "TARGET"),
                make_row(3, "AARTIIND", 100.0, 10.0, 0.25, "SIGNAL"),
                make_row(4, "ZOMATO", 150.0, -10.0, -0.2, "SL"),
            ],
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.rebuild_trade_view();

        let v0 = project(&st);
        assert_eq!(v0.trade_heads[0], "SR.");
        assert_eq!(v0.trade_symbols, vec!["AARTIIND", "ADANIENT", "ZOMATO"]);
        assert_eq!(
            v0.trade_sort_labels,
            vec![
                "Entry time",
                "Net P&L",
                "R multiple",
                "Bars held",
                "Stock",
                "Reason"
            ]
        );
        assert_eq!(
            v0.trades.iter().map(|t| t.no.as_str()).collect::<Vec<_>>(),
            vec!["1", "2", "3", "4", "5"]
        );

        // Sort by Stock (Asc A→Z): trades inside each stock stay chronologically ascending.
        st.interaction_tradesort(TRADE_SORT_SYMBOL);
        assert!(!st.trade_sort_desc);
        let vs_asc = project(&st);
        assert_eq!(vs_asc.trade_heads[1], "STOCK ▲");
        assert_eq!(
            vs_asc
                .trades
                .iter()
                .map(|t| (t.no.as_str(), t.symbol.as_str(), t.sort[0] as i32))
                .collect::<Vec<_>>(),
            vec![
                ("1", "AARTIIND", 100),
                ("2", "AARTIIND", 200),
                ("3", "ADANIENT", 400),
                ("4", "ZOMATO", 150),
                ("5", "ZOMATO", 300),
            ]
        );
        // Original immutable trade_id stays intact in forensic panel header.
        st.interaction_trade_pick(3); // AARTIIND entry_min=100, original id "1003"
        let vf = project(&st);
        assert_eq!(vf.forensic.trade_id, "#1003");
        assert_eq!(vf.forensic.display_index, 1);
        assert_eq!(vf.forensic.filtered_total, 5);

        // Toggle Desc (Z→A): stock order reverses, BUT in-stock trades STAY chronological ascending!
        st.interaction_trade_sort_toggle();
        assert!(st.trade_sort_desc);
        let vs_desc = project(&st);
        assert_eq!(vs_desc.trade_heads[1], "STOCK ▼");
        assert_eq!(
            vs_desc
                .trades
                .iter()
                .map(|t| (t.no.as_str(), t.symbol.as_str(), t.sort[0] as i32))
                .collect::<Vec<_>>(),
            vec![
                ("1", "ZOMATO", 150),
                ("2", "ZOMATO", 300),
                ("3", "ADANIENT", 400),
                ("4", "AARTIIND", 100),
                ("5", "AARTIIND", 200),
            ]
        );

        // Stock filter keeps only AARTIIND, renumbers SR. to 1..2, syncs forensic prev/next!
        st.interaction_trade_symbol("AARTIIND");
        let v_sym = project(&st);
        assert_eq!(v_sym.trade_total, 2);
        assert!(v_sym.trade_summary.starts_with("AARTIIND · 2 trades"));
        assert_eq!(
            v_sym
                .trades
                .iter()
                .map(|t| (t.no.as_str(), t.abs_index))
                .collect::<Vec<_>>(),
            vec![("1", 3), ("2", 1)]
        );
        assert_eq!(v_sym.forensic.display_index, 1);
        assert_eq!(v_sym.forensic.filtered_total, 2);
        assert_eq!(v_sym.forensic.next_abs_index, 1);
        assert_eq!(v_sym.forensic.prev_abs_index, -1);

        // Filtering to another stock closes the panel cleanly because #1003 is no longer visible.
        st.interaction_trade_symbol("ZOMATO");
        assert_eq!(st.selected_trade, -1);

        // Asc/Desc toggle works cleanly for Entry time, P&L, and R.
        st.interaction_trade_symbol("");
        for (col, key_idx) in [(0, 0), (1, 1), (2, 2)] {
            st.interaction_tradesort(col);
            let a = project(&st).trades[0].sort[key_idx];
            st.interaction_trade_sort_toggle();
            let b = project(&st).trades[0].sort[key_idx];
            assert_ne!(a, b, "toggle must reverse leading row for sort col {col}");
        }
        // Reset direction check for Stock: picking Stock again flips from previous state.
        st.interaction_tradesort(TRADE_SORT_SYMBOL);
        assert!(!st.trade_sort_desc);
        st.interaction_tradesort(TRADE_SORT_SYMBOL);
        assert!(st.trade_sort_desc);
    }

    #[test]
    fn trade_blotter_same_count_rerun_resorts_instead_of_keeping_stale_order() {
        // Regression: the order cache keyed on row COUNT (+ sort), so a re-run
        // returning the same number of trades with different P&L values kept
        // the previous run's ordering — the blotter silently ranked new trades
        // by stale values. Identical data must still skip the re-sort.
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: synthetic_trades(3),
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.interaction_tradesort(1); // Net P&L, descending
                                     // P&L ascending by index (100, 100.5, 101): best trade is the last row.
        assert_eq!(project(&st).trades[0].symbol, "SYM0002");

        // Same count, values reversed (a re-run): the best trade is now first.
        let mut rerun = synthetic_trades(3);
        for (i, trade) in rerun.iter_mut().enumerate() {
            trade.sort[1] = 200.0 - i as f64 * 50.0;
        }
        st.results = Some(LabResults {
            trades: rerun,
            ..LabResults::default()
        });
        st.rebuild_trade_view();
        assert_eq!(
            project(&st).trades[0].symbol,
            "SYM0000",
            "same-count re-run must re-sort by the new values"
        );

        // Identical echo (the poll path): order is kept, not re-sorted.
        let kept: Vec<u32> = st.trade_win.view.clone();
        st.rebuild_trade_view();
        assert_eq!(st.trade_win.view, kept);
    }

    #[test]
    fn trade_pick_opens_only_the_selected_trade() {
        // Spec §27: the detail is built for the ONE clicked trade.
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: synthetic_trades(50),
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.rebuild_trade_view();
        assert!(project(&st).trade_detail.symbol.is_empty());
        st.interaction_trade_pick(7);
        let view = project(&st);
        assert_eq!(view.trade_detail.symbol, "SYM0007");
        assert_eq!(view.trade_detail.side, "SHORT");
        // Real fields only — no invented ones.
        let labels: Vec<&str> = view
            .trade_detail
            .metrics
            .iter()
            .map(|m| m.label.as_str())
            .collect();
        assert_eq!(
            labels,
            vec![
                "TRADE",
                "ENTRY",
                "ENTRY PX",
                "EXIT",
                "EXIT PX",
                "P&L",
                "R",
                "BARS HELD",
                "REASON"
            ]
        );
        assert!(view.trades.iter().any(|t| t.selected));
        st.interaction_trade_detail_close();
        let view = project(&st);
        assert!(view.trade_detail.symbol.is_empty());
        assert!(view.trades.iter().all(|t| !t.selected));
    }

    #[test]
    fn trade_blotter_window_geometry_is_exact() {
        // Same clamp/no-overshoot contract as the ranking grid (`spec §11/§12`).
        let mut st = LabState::default();
        st.engine_wired = true;
        st.strategies = vec![strategy_fixture()];
        st.selected = Some(0);
        st.rankby_labels = vec!["Net P&L".into()];
        st.results = Some(LabResults {
            trades: synthetic_trades(400),
            ..LabResults::default()
        });
        st.run = RunState::Complete;
        st.rebuild_trade_view();
        st.interaction_trade_scroll(-100_000.0);
        let view = project(&st);
        assert_eq!(view.trade_window.scroll_px, 0.0);
        assert_eq!(view.trade_window.first, 0);
        st.interaction_trade_scroll(f32::MAX);
        let view = project(&st);
        assert_eq!(view.trade_window.scroll_px, view.trade_window.max_scroll_px);
        assert!(!view.trades.is_empty());
        assert!(view.trade_window.thumb_h > 0.0);
        // A viewport taller than the data: no scrollbar, everything renders.
        st.interaction_trade_viewport(28.0 * 1_000.0);
        let view = project(&st);
        assert_eq!(view.trade_window.max_scroll_px, 0.0);
        assert!(!view.trade_window.scrollable);
        assert_eq!(view.trades.len(), 400);
    }

    fn strategy_fixture() -> LabStrategy {
        LabStrategy {
            name: "FIX".into(),
            description: "fixture".into(),
            tags: vec![],
            version: "v1".into(),
            modified: "2026-09-28".into(),
            favorite: false,
            last_backtest: "—".into(),
            stocks: Vec::new(),
            stock_source: "none".into(),
        }
    }

    /// Real-shaped synthetic trades for the state-level tests (the perf module
    /// builds its own, larger, sets).
    fn synthetic_trades(n: usize) -> Vec<TradeRow> {
        (0..n)
            .map(|i| {
                let net = 100.0 + i as f64 * 0.5;
                TradeRow {
                    no: (i + 1).to_string(),
                    abs_index: i as i32,
                    symbol: format!("SYM{:04}", i),
                    side: if i % 2 == 0 {
                        "LONG".into()
                    } else {
                        "SHORT".into()
                    },
                    entry: format!("2026-01-{:02} 09:{:02}", (i % 28) + 1, i % 60),
                    entry_px: format!("{:.2}", 100.0 + i as f64 * 0.01),
                    exit: format!("2026-01-{:02} 15:{:02}", (i % 28) + 1, i % 60),
                    exit_px: format!("{:.2}", 100.0 + i as f64 * 0.02),
                    pnl: format!("{net:+.2}"),
                    r: format!("{:.2}", net / 100.0),
                    bars: (1 + i % 20).to_string(),
                    reason: if i % 3 == 0 {
                        "TARGET".into()
                    } else {
                        "STOP".into()
                    },
                    pnl_tone: if i % 3 == 0 {
                        Tone::Positive
                    } else {
                        Tone::Negative
                    },
                    selected: false,
                    sort: [29_000.0 + i as f64, net, net / 100.0, 1.0 + (i % 20) as f64],
                }
            })
            .collect()
    }

    #[test]
    fn explicit_empty_universe_echo_is_a_clear_but_absence_is_not() {
        // The shared snapshot always carries `selected`, including an
        // intentional empty selection. An ABSENT field is the only case that
        // must preserve the local echo (older/partial payloads).
        let mut st = state_with_obr();
        st.selected = Some(0); // Apply needs a strategy to write the shared selection.
        st.universe_symbols = vec!["RELIANCE".into(), "TCS".into()];
        st.interaction_symopen();
        st.interaction_symtoggle("RELIANCE");
        st.interaction_symapply();
        // The draft only becomes applied when the backend acknowledges it.
        st.apply_universe_ack(&["RELIANCE".into()], "OBR", true, "", Some(1));
        assert_eq!(st.universe_selected, vec!["NSE:RELIANCE".to_string()]);
        assert_eq!(st.cfg_universe_csv, "NSE:RELIANCE");
        let empty_echo: serde_json::Value = serde_json::from_str(
            r#"{"cfg_edit":{"universe_csv":"","capital":10000.0},
                "universe":{"symbols":["RELIANCE","TCS"],"selected":[]}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &empty_echo);
        assert!(st.universe_selected.is_empty());
        assert!(st.cfg_universe_csv.is_empty());
        assert!(st.sym_draft.is_empty());
        // A non-empty echo is the backend truth and wins.
        let real_echo: serde_json::Value = serde_json::from_str(
            r#"{"cfg_edit":{"universe_csv":"TCS"},
                "universe":{"symbols":["RELIANCE","TCS"],"selected":["TCS"]}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &real_echo);
        assert_eq!(st.universe_selected, vec!["TCS".to_string()]);
        assert_eq!(st.cfg_universe_csv, "TCS");
        // No `selected` key at all: keep what is already applied.
        let absent_echo: serde_json::Value =
            serde_json::from_str(r#"{"universe":{"symbols":["RELIANCE","TCS"]}}"#).unwrap();
        apply_snapshot_json(&mut st, &absent_echo);
        assert_eq!(st.universe_selected, vec!["TCS".to_string()]);
        assert_eq!(st.cfg_universe_csv, "TCS");
        // An explicit local clear is a real write: applied only after ACK.
        st.interaction_symopen();
        st.interaction_symclear();
        st.interaction_symapply();
        assert!(st.universe_apply_pending);
        assert_eq!(st.universe_selected, vec!["TCS".to_string()]);
        st.apply_universe_ack(&[], "OBR", true, "", Some(2));
        assert!(st.universe_selected.is_empty());
        assert!(st.cfg_universe_csv.is_empty());
    }

    #[test]
    fn ranking_search_filters_and_criterion_sorts_then_renumbers() {
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.start_run();
        let mut ranked = results();
        ranked.ranking = vec![
            RankRow {
                rank: "1".into(),
                symbol: "MESOLAR".into(),
                pnl: "+4,930".into(),
                ret: "+0.49%".into(),
                trades: "102".into(),
                win: "46.1%".into(),
                pf: "1.01".into(),
                dd: "-5.70%".into(),
                sharpe: "0.20".into(),
                pnl_tone: Tone::Positive,
                pf_tone: Tone::Neutral,
                unranked: false,
                sort: [4_930.0, 0.49, 102.0, 46.1, 1.01, 5.7, 0.20],
            },
            RankRow {
                rank: "2".into(),
                symbol: "ACUTAAS".into(),
                pnl: "-2,95,316".into(),
                ret: "-29.53%".into(),
                trades: "239".into(),
                win: "36.4%".into(),
                pf: "0.75".into(),
                dd: "-37.39%".into(),
                sharpe: "-1.93".into(),
                pnl_tone: Tone::Negative,
                pf_tone: Tone::Negative,
                unranked: false,
                sort: [-295_316.0, -29.53, 239.0, 36.4, 0.75, 37.39, -1.93],
            },
            RankRow {
                rank: "3".into(),
                symbol: "ACE".into(),
                pnl: "-2,00,461".into(),
                ret: "-20.05%".into(),
                trades: "213".into(),
                win: "35.7%".into(),
                pf: "0.84".into(),
                dd: "-23.74%".into(),
                sharpe: "-1.32".into(),
                pnl_tone: Tone::Negative,
                pf_tone: Tone::Negative,
                unranked: false,
                sort: [-200_461.0, -20.05, 213.0, 35.7, 0.84, 23.74, -1.32],
            },
        ];
        st.apply_result(ranked);
        st.cfg_universe_csv = "MESOLAR,ACUTAAS,ACE".into();
        st.cfg_universe_count = 3;
        st.rankby_labels = vec![
            "Net P&L".into(),
            "Return %".into(),
            "Trades".into(),
            "Win %".into(),
            "Profit Factor".into(),
            "Max DD".into(),
        ];
        st.rank_desc = true; // backend default: best first
                             // Backend order (net P&L desc) is the default.
        st.rebuild_rank_view();
        let view = project(&st);
        assert_eq!(
            view.ranking
                .iter()
                .map(|r| r.symbol.as_str())
                .collect::<Vec<_>>(),
            vec!["MESOLAR", "ACE", "ACUTAAS"]
        );
        // Trades criterion (box 2 → TRADES column): ACUTAAS leads on count.
        st.interaction_rankby("Trades");
        let view = project(&st);
        assert_eq!(
            view.ranking
                .iter()
                .map(|r| r.symbol.as_str())
                .collect::<Vec<_>>(),
            vec!["ACUTAAS", "ACE", "MESOLAR"]
        );
        // Re-numbered after the reorder (reference renumbers on sort).
        assert_eq!(
            view.ranking
                .iter()
                .map(|r| r.rank.as_str())
                .collect::<Vec<_>>(),
            vec!["1", "2", "3"]
        );
        // Ascending flips the leader.
        st.interaction_ranktoggle();
        assert!(!st.rank_desc);
        let view = project(&st);
        assert_eq!(view.ranking[0].symbol, "MESOLAR");
        // Search filters, case-insensitively, and never renumbers away.
        // The Trades criterion still decides the order inside the filter.
        st.interaction_ranktoggle();
        st.interaction_ranksearch("ac");
        let view = project(&st);
        assert_eq!(
            view.ranking
                .iter()
                .map(|r| r.symbol.as_str())
                .collect::<Vec<_>>(),
            vec!["ACUTAAS", "ACE"]
        );
        assert_eq!(view.ranking[0].rank, "1");
        st.interaction_ranksearch("zzz");
        assert!(project(&st).ranking.is_empty());
    }

    #[test]
    fn virtual_window_shows_every_row_without_rendering_them_all() {
        // `spec §18/§22`: virtualization may never become truncation. Walk a
        // 500-row dataset one viewport at a time and prove the union of the
        // windows is EXACTLY the dataset, in order, with no gap and no repeat.
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.rankby_labels = vec![
            "Net P&L".into(),
            "Return %".into(),
            "Trades".into(),
            "Win %".into(),
            "Profit Factor".into(),
            "Max DD".into(),
        ];
        let rows: Vec<RankRow> = (0..500)
            .map(|i| RankRow {
                rank: (i + 1).to_string(),
                symbol: format!("SYM{i:04}"),
                pnl: format!("₹{}", 1000 - i),
                ret: format!("-{}.00%", i),
                trades: (i + 1).to_string(),
                win: "50.0%".into(),
                pf: "1.00".into(),
                dd: "-1.00%".into(),
                sharpe: "0.00".into(),
                pnl_tone: Tone::Negative,
                pf_tone: Tone::Neutral,
                unranked: false,
                sort: [-(i as f64), -(i as f64), i as f64, 50.0, 1.0, 1.0, 0.0],
            })
            .collect();
        let total = rows.len();
        st.apply_result(LabResults {
            ranking: rows,
            ..LabResults::default()
        });
        st.cfg_universe_count = total;
        let mut seen: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
        let mut first_seen: Option<String> = None;
        let mut last_seen: Option<String> = None;
        loop {
            let view = project(&st);
            assert!(
                view.ranking.len() <= 40,
                "a 10-row viewport must never render {} rows",
                view.ranking.len()
            );
            assert_eq!(view.rank_window.total as usize, total, "true count");
            for row in &view.ranking {
                if first_seen.is_none() {
                    first_seen = Some(row.symbol.clone());
                }
                last_seen = Some(row.symbol.clone());
                seen.insert(row.symbol.clone());
            }
            if st.rank.scroll_px >= st.rank.max_scroll() {
                break;
            }
            st.interaction_rank_scroll(RANK_ROW_H);
            assert!(!seen.is_empty());
        }
        assert_eq!(
            seen.len(),
            total,
            "every row must be reachable by scrolling"
        );
        // Sorted by net P&L desc, so the order runs 0499 -> 0000.
        assert_eq!(first_seen.as_deref(), Some("SYM0499"));
        assert_eq!(last_seen.as_deref(), Some("SYM0000"));
    }

    #[test]
    fn virtual_window_geometry_is_exact_and_never_negative() {
        // `spec §11/§12`: scroll offsets clamp, the thumb stays inside the
        // track, and the window never reads before the dataset.
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.rankby_labels = vec!["Net P&L".into()];
        st.apply_result(LabResults {
            ranking: (0..100)
                .map(|i| RankRow {
                    rank: (i + 1).to_string(),
                    symbol: format!("SYM{i:03}"),
                    pnl: format!("₹{}", i),
                    ret: "+1.00%".into(),
                    trades: "1".into(),
                    win: "50.0%".into(),
                    pf: "1.00".into(),
                    dd: "-1.00%".into(),
                    sharpe: "0.00".into(),
                    pnl_tone: Tone::Positive,
                    pf_tone: Tone::Neutral,
                    unranked: false,
                    sort: [i as f64, 1.0, 1.0, 50.0, 1.0, 1.0, 0.0],
                })
                .collect(),
            ..LabResults::default()
        });
        // A dataset shorter than the viewport is not scrollable and renders whole.
        let view = project(&st);
        assert_eq!(view.rank_window.total, 100);
        assert!(view.rank_window.max_scroll_px > 0.0);
        // Overscrolling backwards clamps at the top.
        st.interaction_rank_scroll(-10_000.0);
        let view = project(&st);
        assert_eq!(view.rank_window.scroll_px, 0.0);
        assert_eq!(view.rank_window.first, 0);
        // A huge forward notch clamps at the end, no overshoot, no empty band.
        st.interaction_rank_scroll(f32::MAX);
        let view = project(&st);
        assert_eq!(view.rank_window.scroll_px, view.rank_window.max_scroll_px);
        assert!(!view.ranking.is_empty(), "the last page must have rows");
        assert!(view.rank_window.thumb_h > 0.0);
        assert!(
            view.rank_window.thumb_y + view.rank_window.thumb_h
                <= view.rank_window.viewport_h + 1.0
        );
        // A viewport taller than the content: everything renders, nothing scrolls.
        st.interaction_rank_viewport(RANK_ROW_H * 500.0);
        let view = project(&st);
        assert_eq!(view.rank_window.max_scroll_px, 0.0);
        assert_eq!(view.ranking.len(), 100);
        assert!(!view.rank_window.scrollable);
    }

    #[test]
    fn rank_window_first_anchors_every_visible_row() {
        // The Slint row band positions each row at
        // `header + (first + rindex) * row_h - scroll_px`: `rindex` is
        // band-relative while `scroll_px` is dataset-absolute, so the band's
        // `first` dataset index MUST anchor the row — without it every
        // scrolled row sits `first * row_h` too high and a deep scroll
        // renders a blank table. This test pins the data side of that
        // contract at EVERY scroll offset: rendered row `rindex` always
        // carries dataset index `first + rindex`, and the first rendered
        // row always sits at or just above the header.
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.rank_desc = true;
        st.rankby_labels = vec!["Net P&L".into()];
        st.apply_result(LabResults {
            ranking: (0..200)
                .map(|i| RankRow {
                    rank: (i + 1).to_string(),
                    symbol: format!("SYM{i:03}"),
                    pnl: format!("₹{}", i),
                    ret: "+1.00%".into(),
                    trades: "1".into(),
                    win: "50.0%".into(),
                    pf: "1.00".into(),
                    dd: "-1.00%".into(),
                    sharpe: "0.00".into(),
                    pnl_tone: Tone::Positive,
                    pf_tone: Tone::Neutral,
                    unranked: false,
                    sort: [i as f64, 1.0, 1.0, 50.0, 1.0, 1.0, 0.0],
                })
                .collect(),
            ..LabResults::default()
        });
        // Descending net P&L over ascending keys: SYM199 first, SYM000 last.
        let header = 50.0;
        let max = st.rank.max_scroll();
        assert!(max > 0.0, "fixture must be scrollable");
        let mut px = 0.0;
        while px <= max {
            st.interaction_rank_scroll_to(px);
            let view = project(&st);
            let w = &view.rank_window;
            assert_eq!(
                view.ranking.len(),
                w.count as usize,
                "scroll {px}: model length must equal the window count"
            );
            assert!(!view.ranking.is_empty(), "scroll {px}: band must have rows");
            for (rindex, row) in view.ranking.iter().enumerate() {
                let dataset = (w.first as usize) + rindex;
                assert_eq!(
                    row.symbol,
                    format!("SYM{:03}", 199 - dataset),
                    "scroll {px}: rendered row {rindex} must carry dataset index {dataset}"
                );
            }
            let first_y = header + (w.first as f32) * w.row_h - w.scroll_px;
            assert!(
                first_y <= header + 0.001,
                "scroll {px}: first rendered row at {first_y} floats below the {header} header"
            );
            px += 7.0;
        }
    }

    #[test]
    fn rank_pick_opens_the_inspector_from_the_row_itself() {
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.start_run();
        st.apply_result(results());
        st.cfg_universe_csv = "RELIANCE,TCS".into();
        st.cfg_universe_count = 2;
        assert!(project(&st).detail.is_none());
        st.interaction_rank_picked("RELIANCE");
        let view = project(&st);
        let detail = view.detail.expect("inspector");
        assert_eq!(detail.symbol, "RELIANCE");
        assert_eq!(detail.stats, "₹1,85,236.00");
        // The six reference facts, in drawer order.
        let labels: Vec<&str> = detail.metrics.iter().map(|m| m.label.as_str()).collect();
        assert_eq!(
            labels,
            vec![
                "RETURN",
                "TRADES",
                "WIN RATE",
                "PROFIT FACTOR",
                "MAX DRAWDOWN",
                "SHARPE"
            ]
        );
        assert_eq!(detail.metrics[0].value, "+18.50%");
        assert_eq!(detail.metrics[1].value, "71");
        // Footer names the inspected stock (reference drawer affordance).
        assert!(view.ranking_count.ends_with("· inspecting RELIANCE"));
        // Unknown symbol opens nothing — never an empty drawer.
        st.interaction_rank_picked("NOPE");
        assert!(project(&st).detail.is_none());
        st.interaction_rank_picked("RELIANCE");
        st.interaction_detail_close();
        assert!(project(&st).detail.is_none());
    }

    #[test]
    fn compare_side_filters_trades_locally_and_board_picks_unique_best() {
        let mut st = state_with_obr();
        st.select(0);
        st.set_mode(LabMode::Compare);
        st.compare = Some(CompareView {
            banner_verdict: "BUY / LONG".into(),
            banner_reason: "reason".into(),
            banner_tone: 4,
            board_scope: "2 STOCKS COMPARED".into(),
            board: vec![BoardRow {
                label: "NET P&L".into(),
                kind: "money".into(),
                higher: Some(true),
                cells: vec![
                    BoardCell {
                        symbol: "A".into(),
                        value: Some(100.0),
                    },
                    BoardCell {
                        symbol: "B".into(),
                        value: Some(50.0),
                    },
                ],
            }],
            board_symbols: vec!["A".into(), "B".into()],
            ..CompareView::default()
        });
        st.results_buy = Some(results());
        st.results_sell = Some(results());
        // In COMPARE the backend keeps _full_result at one side (workspace
        // lines 3995-3997) — the trades tab filters it by the side segment.
        // `apply_result` is the real arrival path (it also builds the blotter
        // index), so the fixture must go through it.
        st.apply_result(results());
        let view = project(&st);
        assert!(view.show_results);
        assert_eq!(view.compare.banner_tone, 4);
        assert_eq!(view.compare.board[0].cells[0].text, "₹100.00");
        assert!(view.compare.board[0].cells[0].best);
        assert!(!view.compare.board[0].cells[1].best);
        // Full trades are LONG only here; SHORT filter hides them locally.
        assert_eq!(view.trades.len(), 1);
        st.interaction_cmpside(2);
        assert!(st.pending_actions.is_empty());
        assert!(project(&st).trades.is_empty());
    }

    #[test]
    fn symbol_selector_uses_backend_universe_only() {
        let mut st = state_with_obr();
        st.selected = Some(0);
        // Backend echo adopts while closed; draft tracks it.
        st.universe_symbols = vec!["RELIANCE".into(), "TCS".into(), "INFY".into()];
        st.universe_selected = vec!["RELIANCE".into()];
        st.cfg_universe_csv = "RELIANCE".into();
        st.sym_draft = st.universe_selected.clone();
        // Unknown symbols can never enter the draft or the queued action.
        st.interaction_symopen();
        st.interaction_symtoggle("FAKE");
        assert_eq!(st.sym_draft, vec!["RELIANCE".to_string()]);
        st.interaction_symtoggle("TCS");
        st.interaction_symtoggle("RELIANCE");
        assert_eq!(st.sym_draft, vec!["TCS".to_string()]);
        // Search filters (legacy substring rule), selection survives filtering.
        st.interaction_symsearch("inf");
        let view = project(&st);
        assert_eq!(view.sym_visible, vec!["INFY".to_string()]);
        assert_eq!(view.sym_visible_on, vec![false]);
        assert!(view.sym_count_line.contains("1 of 3 stocks selected"));
        assert!(view.sym_count_line.contains("1 shown"));
        // Select-all-visible adds only the visible rows.
        st.interaction_symall();
        assert_eq!(st.sym_draft, vec!["TCS".to_string(), "INFY".to_string()]);
        // Apply queues the backend write in draft order and closes the panel,
        // but does NOT make the draft applied before the ACK. The run path
        // reads only the acknowledged echo.
        st.interaction_symsearch("");
        st.interaction_symapply();
        assert!(!st.sym_open);
        assert!(st.universe_apply_pending);
        // Still the OLD applied selection, never the new draft.
        assert_eq!(st.universe_selected, vec!["RELIANCE".to_string()]);
        assert_eq!(st.cfg_universe_csv, "RELIANCE");
        assert_eq!(st.pending_actions.len(), 1);
        assert!(st.pending_actions[0].contains(r#""symbols":["TCS","INFY"]"#));
        st.apply_universe_ack(&["TCS".into(), "INFY".into()], "OBR", true, "", Some(1));
        assert_eq!(
            st.universe_selected,
            vec!["NSE:TCS".to_string(), "NSE:INFY".to_string()]
        );
        assert_eq!(st.cfg_universe_csv, "NSE:TCS,NSE:INFY");
        assert!(!st.is_universe_dirty());
        st.pending_actions.clear();
        // Close discards local edits back to the (now applied) echo.
        st.interaction_symopen();
        st.interaction_symclear();
        assert!(st.sym_draft.is_empty());
        st.interaction_symclose();
        assert_eq!(
            st.sym_draft,
            vec!["NSE:TCS".to_string(), "NSE:INFY".to_string()]
        );
        // Button line vocabulary.
        st.universe_selected = vec![];
        st.sym_draft = vec![];
        assert_eq!(project(&st).sym_button_line, "NO UNIVERSE");
        st.universe_selected = vec!["A".into(), "B".into()];
        st.sym_draft = st.universe_selected.clone();
        assert_eq!(project(&st).sym_button_line, "A, B");
    }

    #[test]
    fn config_commits_land_in_echoes_not_just_the_queue() {
        // The run request is gathered locally: committed dates/capital/
        // timeframe must be readable from the echoes immediately, because
        // the queued backend actions are future sync, not the run path.
        let mut st = state_with_obr();
        st.timeframes = vec!["5m".into(), "15m".into(), "1h".into()];
        st.interaction_dates("2024-01-01", "2024-03-31");
        assert_eq!(st.cfg_dates_start, "2024-01-01");
        assert_eq!(st.cfg_dates_end, "2024-03-31");
        st.interaction_capital("500000");
        assert_eq!(st.cfg_capital, "500000");
        st.interaction_timeframe("1h");
        assert_eq!(st.timeframe_index, 2);
        // The displayed label/summary read config.timeframe, not the index —
        // a pick that leaves the echo stale shows the old timeframe forever.
        assert_eq!(st.config.timeframe, "1h");
        // Unknown timeframe labels never corrupt the index.
        st.interaction_timeframe("9m");
        assert_eq!(st.timeframe_index, 2);
        assert_eq!(st.config.timeframe, "1h");
        // Empty commits are ignored, never blank the echo.
        st.interaction_capital("   ");
        assert_eq!(st.cfg_capital, "500000");
    }

    #[test]
    fn capital_and_mode_change_mark_completed_run_outdated() {
        let mut st = state_with_obr();
        st.select(0);
        st.engine_wired = true;
        st.start_run();
        st.apply_result(results());
        let base = st.config.capital.clone();
        assert!(!st.outdated);
        // Capital edit -> outdated (the run request really reads cfg_capital).
        st.interaction_capital("250000");
        assert!(st.outdated);
        st.edit_config(|c| c.capital = base);
        assert!(!st.outdated);
        // Direction change -> outdated.
        st.interaction_mode(LabMode::Short);
        assert!(st.outdated);
        st.interaction_mode(LabMode::Long);
        assert!(!st.outdated);
    }

    #[test]
    fn civil_date_math_matches_known_epoch_days() {
        // Anchor facts: 1970-01-01 = 0, epoch day 0 round-trips; leap rules.
        assert_eq!(parse_iso_days("1970-01-01"), Some(0));
        assert_eq!(parse_iso_days("2000-02-29"), Some(11016)); // 2000 is leap
        assert_eq!(parse_iso_days("1900-02-29"), None); // pre-epoch rejected
        assert_eq!(parse_iso_days("2100-02-29"), None); // out of range
        assert_eq!(parse_iso_days("2026-02-29"), None); // 2026 is not leap
        assert_eq!(parse_iso_days("2024-02-29"), Some(19782));
        assert_eq!(civil_from_days(19782), (2024, 2, 29));
        assert_eq!(parse_iso_days("2026-9-22"), None); // canonical shape only
        assert_eq!(parse_iso_days(""), None);
        assert_eq!(human_from_days(20454), "1 Jan 2026");
        // month subtraction clamps to the shorter month (brief: never pick a
        // non-existent day).
        let jan31 = parse_iso_days("2026-01-31").unwrap();
        assert_eq!(civil_from_days(sub_months(jan31, 1)), (2025, 12, 31));
        assert_eq!(civil_from_days(sub_months(jan31, 12)), (2025, 1, 31));
        let mar31 = parse_iso_days("2026-03-31").unwrap();
        assert_eq!(civil_from_days(sub_months(mar31, 1)), (2026, 2, 28));
        assert_eq!(
            year_start_days(mar31),
            parse_iso_days("2026-01-01").unwrap()
        );
    }

    #[test]
    fn date_range_projection_formats_validates_and_never_destroys() {
        let mut st = state_with_obr();
        // Untouched → empty display, no error (placeholder owns the cell).
        let v = project(&st);
        assert_eq!(v.dates_human, "");
        assert_eq!(v.dates_error, "");
        assert_eq!(v.dates_start_days, -1);
        // Valid committed range → human display, ISO contract intact.
        st.cfg_dates_start = "2026-01-05".into();
        st.cfg_dates_end = "2026-09-22".into();
        let v = project(&st);
        assert_eq!(v.dates_human, "5 Jan 2026 — 22 Sep 2026");
        assert_eq!(v.dates_error, "");
        assert!(v.dates_start_days < v.dates_end_days);
        // Reversed range is flagged but still shown (selection preserved).
        st.cfg_dates_start = "2026-09-22".into();
        st.cfg_dates_end = "2026-01-05".into();
        let v = project(&st);
        assert_eq!(v.dates_human, "22 Sep 2026 — 5 Jan 2026");
        assert!(v.dates_error.contains("on or after"));
        // Garbage on one side: bad input flagged, good side kept visible.
        st.cfg_dates_start = "2026-02-30".into();
        let v = project(&st);
        assert!(v.dates_error.contains("valid calendar date"));
        assert_eq!(v.dates_human, "5 Jan 2026");
        // Presets: nine quick ranges ending today (unknown bounds), all
        // starts at or before ends; MAX and Common stay disabled without bounds.
        assert_eq!(v.date_presets.len(), 9);
        for p in &v.date_presets {
            assert_eq!(p.end_days, v.today_days);
            assert!(p.start_days <= p.end_days);
        }
        assert_eq!(v.date_presets[0].label, "1M");
        assert_eq!(v.date_presets[7].label, "MAX");
        assert!(!v.date_presets[7].enabled, "MAX needs real bounds");
        assert_eq!(v.date_presets[8].label, "Common");
        assert!(!v.date_presets[8].enabled, "Common needs staggered bounds");
    }

    #[test]
    fn union_vs_common_bounds_unlock_max_5y_10y_and_common_preset() {
        let mut st = state_with_obr();
        let bounds = serde_json::json!({
            "first": "2016-06-10",
            "last": "2026-12-24",
            "union_start_date": "2016-06-10",
            "union_end_date": "2026-12-24",
            "common_start_date": "2022-11-22",
            "common_end_date": "2026-12-24",
            "limiting_start_symbol": "KAYNES",
            "has_common_overlap": true,
            "has_staggered_starts": true,
        });
        apply_date_bounds(&mut st, &bounds);
        let v = project(&st);
        let by_lbl = |lbl: &str| v.date_presets.iter().find(|p| p.label == lbl).unwrap();
        assert!(
            by_lbl("5Y").enabled,
            "5Y must be enabled on 2016–2026 union"
        );
        assert!(
            by_lbl("10Y").enabled,
            "10Y must be enabled on 2016–2026 union"
        );
        let max_p = by_lbl("MAX");
        let common_p = by_lbl("Common");
        assert!(max_p.enabled);
        assert!(common_p.enabled);
        assert_eq!(iso_from_days(max_p.start_days as i64), "2016-06-10");
        assert_eq!(iso_from_days(max_p.end_days as i64), "2026-12-24");
        assert_eq!(iso_from_days(common_p.start_days as i64), "2022-11-22");
        assert_eq!(iso_from_days(common_p.end_days as i64), "2026-12-24");
        assert_eq!(
            v.date_bounds_hint,
            "Full: 10 Jun 2016 · Common: 22 Nov 2022 (limited by KAYNES)"
        );

        // User starts on MAX, then switches to a tighter universe: MAX follows.
        st.cfg_dates_start = "2016-06-10".into();
        st.cfg_dates_end = "2026-12-24".into();
        let tighter = serde_json::json!({
            "union_start_date": "2020-01-02",
            "union_end_date": "2026-12-24",
            "common_start_date": "2020-01-02",
            "common_end_date": "2026-12-24",
            "limiting_start_symbol": "TCS",
            "has_common_overlap": true,
            "has_staggered_starts": false,
        });
        apply_date_bounds(&mut st, &tighter);
        assert_eq!(st.cfg_dates_start, "2020-01-02");
        assert_eq!(st.cfg_dates_end, "2026-12-24");
        let v2 = project(&st);
        let common_u = v2
            .date_presets
            .iter()
            .find(|p| p.label == "Common")
            .unwrap();
        assert!(
            !common_u.enabled,
            "redundant Common disabled on uniform start"
        );
        assert_eq!(v2.date_bounds_hint, "Available: 2 Jan 2020 — 24 Dec 2026");

        // User on custom sub-range inside new union keeps it unchanged;
        // manual entry accepts both DD/MM/YYYY and YYYY-MM-DD.
        st.interaction_dates_manual("2023-03-01", "2025-06-15");
        assert_eq!(st.cfg_dates_start, "2023-03-01");
        assert_eq!(st.cfg_dates_end, "2025-06-15");
        apply_date_bounds(&mut st, &bounds);
        assert_eq!(st.cfg_dates_start, "2023-03-01");
        assert_eq!(st.cfg_dates_end, "2025-06-15");
    }

    #[test]
    fn local_elapsed_ticks_and_backend_error_exits_running_cleanly() {
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.engine_wired = true;
        st.universe_symbols = vec!["RELIANCE".into()];
        st.universe_selected = vec!["RELIANCE".into()];
        st.universe_adopted = true;
        assert!(st.start_run_with_id(42));
        assert!(st.apply_progress_for_run(
            42,
            &serde_json::json!({
                "stage": "data",
                "done": 0,
                "headline_total": 22,
                "pct": 0.0,
                "elapsed_secs": 0.0
            })
        ));
        st.run_started_at = Some(std::time::Instant::now() - std::time::Duration::from_secs(5));
        assert!(st.tick_run_elapsed());
        let running = project(&st);
        assert!(running.prog_active);
        assert!(
            running.prog_elapsed != "—" && running.prog_elapsed != "00:00",
            "local elapsed must tick independently of backend events, got {}",
            running.prog_elapsed
        );
        // Simulate worker crash / IPC disconnect mid-run.
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "run": "failed",
                "cfg_edit": {"config_error": "Run failed: backend closed the stream"}
            }),
        );
        if st.run.is_active() {
            st.fail_run();
        }
        st.clear_progress();
        let after = project(&st);
        assert_eq!(st.run, RunState::Failed);
        assert!(!after.prog_active);
        assert!(after.config_error.contains("backend closed the stream"));
    }

    // ── §02 range presets: real bounds, honest labels, one commit path ──

    /// 2019-09-19 … 2026-08-18 as day anchors (the bounds the mock shows).
    const LONG_FIRST: i64 = 18_158;
    const LONG_LAST: i64 = 20_683;

    fn state_with_bounds(first: i64, last: i64) -> LabState {
        let mut st = state_with_obr();
        st.data_bounds_start_days = first as i32;
        st.data_bounds_end_days = last as i32;
        st
    }

    #[test]
    fn range_presets_are_all_year_presets_plus_max_ending_at_the_last_bar() {
        let presets = range_presets_for(LONG_FIRST, LONG_LAST);
        for p in &presets {
            assert_eq!(p.end_days as i64, LONG_LAST);
            assert!(p.start_days <= p.end_days);
        }
        // A 6.9-year store cannot offer a 10Y range, so it is dropped rather
        // than shown under a clamped label that duplicates MAX.
        assert_eq!(
            presets.iter().map(|p| p.label.as_str()).collect::<Vec<_>>(),
            vec!["1Y", "3Y", "5Y", "MAX"]
        );
        // A store long enough for the label keeps it.
        let deep = range_presets_for(14_000, LONG_LAST);
        assert_eq!(deep[3].label, "10Y");
        for pair in presets.windows(2) {
            assert!(pair[1].start_days <= pair[0].start_days, "{pair:?}");
        }
    }

    #[test]
    fn max_preset_is_exactly_the_reported_store_bounds() {
        let presets = range_presets_for(LONG_FIRST, LONG_LAST);
        let max = presets.last().expect("max preset");
        assert_eq!(max.label, "MAX");
        assert_eq!(max.start_days as i64, LONG_FIRST);
        assert_eq!(max.end_days as i64, LONG_LAST);
    }

    #[test]
    fn a_short_history_store_drops_the_year_presets_it_cannot_back() {
        // Only 3.2 years of history: 5Y and 10Y cannot exist, so they are
        // dropped instead of being shown as a clamped duplicate of MAX.
        let first = LONG_LAST - 1_168; // ≈3.2 years
        let presets = range_presets_for(first, LONG_LAST);
        assert_eq!(
            presets.iter().map(|p| p.label.as_str()).collect::<Vec<_>>(),
            vec!["1Y", "3Y", "MAX"]
        );
        assert_eq!(presets[2].start_days as i64, first);
        assert_eq!(presets[2].end_days as i64, LONG_LAST);
    }

    #[test]
    fn unknown_bounds_produce_no_presets_at_all() {
        assert!(range_presets_for(-1, LONG_LAST).is_empty());
        assert!(range_presets_for(0, 0).is_empty());
        // Inverted bounds are not a range.
        assert!(range_presets_for(LONG_LAST, LONG_FIRST).is_empty());
    }

    #[test]
    fn a_preset_rewrites_the_committed_iso_bounds_through_the_date_path() {
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.interaction_range_preset(3); // MAX
        assert_eq!(st.cfg_dates_start, "2019-09-19");
        assert_eq!(st.cfg_dates_end, "2026-08-18");
        // It is the SAME commit as the picker: one queued `dates:` action.
        assert_eq!(st.pending_actions, vec!["dates:2019-09-19:2026-08-18"]);
    }

    #[test]
    fn an_out_of_range_preset_click_commits_nothing() {
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.cfg_dates_start = "2020-01-01".into();
        st.interaction_range_preset(9);
        assert_eq!(st.cfg_dates_start, "2020-01-01");
        assert!(st.pending_actions.is_empty());
    }

    #[test]
    fn the_active_preset_cell_is_derived_from_the_committed_range() {
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.cfg_dates_start = "2019-09-19".into();
        st.cfg_dates_end = "2026-08-18".into();
        assert_eq!(project(&st).range_preset_idx, 3);
        // A hand-picked range matches no cell — the row shows nothing selected.
        st.cfg_dates_start = "2024-06-03".into();
        assert_eq!(project(&st).range_preset_idx, -1);
    }

    // ── §02 config checks: kernel facts only ──

    #[test]
    fn checks_stay_safe_when_nothing_is_configured_yet() {
        let st = LabState::default();
        let v = project(&st);
        // No universe, no strategy: the failing rows must SAY SO, not panic and
        // not invent a passing row.
        assert!(v.cfg_checks.iter().any(|c| c.kind == 2));
        assert!(
            v.cfg_checks
                .iter()
                .all(|c| !c.label.is_empty() && !c.label.contains("MIN ")),
            "{:?}",
            v.cfg_checks
        );
    }

    #[test]
    fn a_complete_config_produces_only_passing_rows() {
        let mut st = state_with_obr();
        st.universe_symbols = vec!["A".into(), "B".into(), "C".into()];
        st.universe_selected = vec!["A".into(), "B".into(), "C".into()];
        st.timeframes = vec!["15m".into()];
        st.timeframe_index = 0;
        st.cfg_capital = "10000".into();
        st.cfg_dates_start = "2026-01-05".into();
        st.cfg_dates_end = "2026-09-22".into();
        let v = project(&st);
        assert!(
            v.cfg_checks.iter().all(|c| c.kind == 0),
            "{:?}",
            v.cfg_checks
        );
        // The "Data available x/y" and "Timeframe selected" rows were removed
        // by request; the remaining passing rows must still be all-green.
        assert!(
            !v.cfg_checks
                .iter()
                .any(|c| c.label.contains("Data available") || c.label.contains("Timeframe")),
            "removed rows must stay gone: {:?}",
            v.cfg_checks
        );
        assert!(
            !v.cfg_checks.iter().any(|c| c.label == "Capital positive"),
            "the passing capital row was removed by request: {:?}",
            v.cfg_checks
        );
    }

    #[test]
    fn the_capital_row_reuses_the_kernel_message_verbatim() {
        let mut st = state_with_obr();
        st.selected = Some(0);
        st.engine_wired = true;
        st.cfg_capital = "0".into();
        let v = project(&st);
        let capital = v
            .cfg_checks
            .iter()
            .find(|c| c.label.contains("capital") || c.label.contains("Capital"))
            .expect("a capital row");
        assert_eq!(capital.label, "Initial capital must be positive.");
        assert_eq!(capital.kind, 2);
    }

    #[test]
    fn an_outdated_run_surfaces_as_a_warning_row() {
        let mut st = state_with_obr();
        st.outdated = true;
        let v = project(&st);
        assert!(
            v.cfg_checks
                .iter()
                .any(|c| c.kind == 1 && c.label.contains("rerun")),
            "{:?}",
            v.cfg_checks
        );
    }

    // ── §02 coverage strip: hidden unless measured ──

    #[test]
    fn no_probe_means_no_strip_and_no_zero_percent() {
        let st = LabState::default();
        let v = project(&st);
        assert!(!v.coverage.on);
        assert_eq!(v.coverage.pct, 0);
        assert_eq!(v.coverage.note, "");
        // And nothing anywhere claims a measured percentage.
        assert!(!v.cfg_checks.iter().any(|c| c.label.contains('%')));
    }

    #[test]
    fn a_measured_probe_reaches_the_strip_with_an_integer_percent() {
        // Production-shaped sampled probe: 527 selected, 24 probed, all
        // probed hold data. The other 503 are PENDING — never "no data".
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.apply_coverage(CoverageMeasurement {
            symbols_total: 527,
            symbols_covering: 24,
            bars_present: 94_000,
            gaps: 0,
            start_days: LONG_FIRST as i32,
            end_days: LONG_LAST as i32,
            tf_secs: 1800,
            sampled: true,
            symbols_probed: 24,
            anchor: "AAA".into(),
            resolution_errors: 0,
            read_errors: 0,
        });
        let v = project(&st);
        assert!(v.coverage.on);
        // Strip bar = verification progress (24/527), not anchor density.
        assert_eq!(v.coverage.pct, 4);
        assert_eq!(v.cov_caption, "SAMPLED");
        assert!(
            v.coverage.note.contains("24 / 527 checked"),
            "{}",
            v.coverage.note
        );
        assert!(
            v.coverage.note.contains("24 with data"),
            "{}",
            v.coverage.note
        );
        assert!(
            v.coverage.note.contains("503 pending"),
            "{}",
            v.coverage.note
        );
        assert!(
            v.coverage.note.contains("IN AAA"),
            "anchor bars stay labelled with their symbol: {}",
            v.coverage.note
        );
        // Unchecked symbols are NEVER reported as having no data.
        assert!(
            !v.cfg_checks
                .iter()
                .any(|c| c.label.contains("have no data")),
            "{:?}",
            v.cfg_checks
        );
    }

    #[test]
    fn an_unmeasurable_window_clears_the_strip_rather_than_showing_zero() {
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.apply_coverage(CoverageMeasurement {
            symbols_total: 3,
            symbols_covering: 3,
            bars_present: 500,
            gaps: 0,
            start_days: -1,
            end_days: LONG_LAST as i32,
            tf_secs: 1800,
            sampled: false,
            symbols_probed: 3,
            anchor: "AAA".into(),
            resolution_errors: 0,
            read_errors: 0,
        });
        let v = project(&st);
        assert!(!v.coverage.on, "an unmeasurable window must hide the strip");
        assert_eq!(v.coverage.note, "");
    }

    #[test]
    fn coverage_json_derives_the_percentage_in_rust_not_in_python() {
        let mut st = LabState::default();
        let payload = serde_json::json!({
            "symbols_total": 4,
            "symbols_covering": 4,
            "symbols_probed": 4,
            "bars_present": 1000,
            "start": "2019-09-19",
            "end": "2026-08-18",
            "timeframe": "30m",
            "sampled": false
        });
        apply_coverage_json(&mut st, &payload);
        let v = project(&st);
        assert!(v.coverage.on);
        // The kernel's own session grid decides the expectation, so the number
        // is reproducible from the window alone.
        let expected = vayren_core::lab_coverage::expected_bars(
            LONG_FIRST,
            LONG_LAST,
            vayren_core::market::timeframe_seconds("30m").expect("ladder"),
            &std::collections::HashSet::new(),
        );
        assert!(expected > 1000);
    }

    // ── §02 chips / timeframe cells: presentation caps, not data caps ──

    #[test]
    fn the_chip_overflow_count_comes_from_rust_not_from_slint() {
        let mut st = state_with_obr();
        for i in 0..9 {
            st.universe_selected.push(format!("SYM{i}"));
        }
        let v = project(&st);
        assert_eq!(v.universe_chips.len(), UNIVERSE_CHIP_CAP);
        assert_eq!(v.chips_more_line, "+3");
        st.universe_selected = vec!["A".into()];
        assert_eq!(project(&st).chips_more_line, "");
    }

    #[test]
    fn the_timeframe_cells_are_the_real_ladder_prefix_never_a_hardcoded_one() {
        let mut st = state_with_obr();
        st.timeframes = vec![
            "5m".into(),
            "15m".into(),
            "30m".into(),
            "1h".into(),
            "1D".into(),
            "1W".into(),
        ];
        st.timeframe_index = 2;
        let v = project(&st);
        assert_eq!(v.tf_short.len(), TF_SHORT_CAP);
        assert_eq!(v.tf_short[2], "30m");
        assert_eq!(v.tf_short_idx, 2);
        // A timeframe behind the cap is reachable but not shown as a cell.
        st.timeframe_index = 5;
        assert_eq!(project(&st).tf_short_idx, -1);
    }

    #[test]
    fn the_universe_button_line_counts_the_real_selection() {
        let mut st = state_with_obr();
        assert_eq!(project(&st).sym_button_line, "NO UNIVERSE");
        st.universe_selected = vec!["A".into()];
        assert_eq!(project(&st).sym_button_line, "A");
        st.universe_selected = vec!["A".into(), "B".into()];
        assert_eq!(project(&st).sym_button_line, "A, B");
        st.universe_selected = (0..527).map(|i| format!("S{i}")).collect();
        assert_eq!(project(&st).sym_button_line, "527 STOCKS");
    }

    #[test]
    fn the_live_edge_flag_follows_the_real_last_available_bar() {
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.cfg_dates_start = "2019-09-19".into();
        st.cfg_dates_end = "2026-08-18".into();
        assert!(project(&st).range_to_live);
        st.cfg_dates_end = "2024-01-02".into();
        assert!(!project(&st).range_to_live);
    }

    #[test]
    fn the_span_line_is_the_real_number_of_days() {
        let mut st = state_with_bounds(LONG_FIRST, LONG_LAST);
        st.cfg_dates_start = "2019-09-19".into();
        st.cfg_dates_end = "2026-08-18".into();
        let v = project(&st);
        assert_eq!(v.range_span_line, "2,526 DAYS");
        assert_eq!(v.range_from_human, "19 Sep 2019");
        assert_eq!(v.range_to_human, "18 Aug 2026");
    }

    // ── live run progress: measured facts, never an estimate ──

    fn progress_event(over: serde_json::Value) -> serde_json::Value {
        let mut base = serde_json::json!({
            "stage": "calculate",
            "stage_pct": 0.0,
            "total": 527,
            "done": 127,
            "headline_total": 527,
            "completed": 127,
            "failed": ["BAD1", "BAD2"],
            "skipped": [],
            "remaining": 398,
            "pct": 24.1,
            "current": "AARTIIND",
            "current_secs": 4.2,
            "elapsed_secs": 134.0,
            "eta_secs": 392.0,
            "mean_secs": 1.054,
            "throughput": 0.948,
            "trades": 124520,
            "bars": 2800000,
            "net_pnl": 4211.5,
            "long_running": false,
            "quiet": false,
            "cancelled": false
        });
        if let (Some(base_map), Some(extra)) = (base.as_object_mut(), over.as_object()) {
            for (key, value) in extra {
                base_map.insert(key.clone(), value.clone());
            }
        }
        base
    }

    #[test]
    fn progress_reports_the_measured_run_state() {
        let mut st = LabState::default();
        st.run = RunState::Running;
        st.apply_progress(&progress_event(serde_json::json!({})));
        let v = project(&st);
        assert!(v.prog_active);
        assert_eq!(v.prog_headline, "127 / 527 stocks");
        assert_eq!(v.prog_current, "AARTIIND");
        assert_eq!(v.prog_stage, "Strategy calculation");
        assert_eq!(v.prog_elapsed, "02:14");
        assert_eq!(v.prog_eta, "~06:32");
        assert_eq!(v.prog_throughput, "0.95 stocks/s");
        assert_eq!(v.prog_speed, "1.05 s/stock");
        assert!(v.prog_counts.contains("Failed 2"));
        assert!(v.prog_counts.contains("Remaining 398"));
        assert!(v.prog_failed_line.contains("BAD1"));
        assert!(!v.prog_cancelled);
        assert_eq!(v.prog_watchdog, "", "a healthy run shows no warning");
    }

    #[test]
    fn an_unmeasured_eta_renders_a_dash_never_a_zero() {
        let mut st = LabState::default();
        st.run = RunState::Running;
        st.apply_progress(&progress_event(
            serde_json::json!({"eta_secs": serde_json::Value::Null, "mean_secs": serde_json::Value::Null}),
        ));
        let v = project(&st);
        assert_eq!(v.prog_eta, "—");
        assert_eq!(v.prog_speed, "—");
    }

    #[test]
    fn the_load_stage_shows_symbols_read_not_symbols_run() {
        let mut st = LabState::default();
        st.run = RunState::Running;
        st.apply_progress(&progress_event(serde_json::json!({
            "stage": "data", "loaded": 120, "done": 120, "headline_total": 527,
            "completed": 0, "pct": 22.8, "eta_secs": 640.0, "elapsed_secs": 300.0
        })));
        let v = project(&st);
        // The bar must not read 0 / 527 while a fifth of the load is done.
        assert_eq!(v.prog_headline, "120 / 527 stocks");
        assert_eq!(v.prog_stage, "Loading bars");
    }

    #[test]
    fn a_long_symbol_is_flagged_without_claiming_progress() {
        let mut st = LabState::default();
        st.run = RunState::Running;
        st.apply_progress(&progress_event(serde_json::json!({
            "current_secs": 47.0, "long_running": true, "completed": 12, "done": 12
        })));
        let v = project(&st);
        assert!(v.prog_long);
        assert!(v.prog_watchdog.starts_with("LONG-RUNNING"));
        assert!(v.prog_watchdog.contains("00:47"));
        assert_eq!(
            v.prog_headline, "12 / 527 stocks",
            "progress must not advance"
        );
    }

    #[test]
    fn a_cancelled_run_says_cancelled_and_retires() {
        let mut st = LabState::default();
        st.run = RunState::Running;
        st.apply_progress(&progress_event(
            serde_json::json!({"cancelled": true, "stage": "cancelled"}),
        ));
        let v = project(&st);
        assert!(v.prog_cancelled);
        assert_eq!(v.prog_watchdog, "CANCELLED");
        st.clear_progress();
        let done = project(&st);
        assert!(!done.prog_active, "a finished run must retire the panel");
    }

    #[test]
    fn no_run_means_no_progress_panel() {
        let v = project(&LabState::default());
        assert!(!v.prog_active);
        assert_eq!(v.prog_eta, "—");
        assert_eq!(v.prog_elapsed, "—");
    }

    #[test]
    fn clock_label_never_renders_a_bogus_zero_duration() {
        assert_eq!(clock_label(-1.0), "—");
        assert_eq!(clock_label(f64::NAN), "—");
        assert_eq!(clock_label(0.0), "00:00");
        assert_eq!(clock_label(134.0), "02:14");
        assert_eq!(clock_label(392.0), "06:32");
        assert_eq!(clock_label(3_671.0), "1:01:11");
    }

    fn ready_run_state(symbols: &[&str]) -> LabState {
        let mut st = two_strategy_state();
        st.engine_wired = true;
        st.selected = Some(0);
        st.timeframes = vec!["15m".into(), "30m".into()];
        st.timeframe_index = 1;
        st.cfg_capital = "10000".into();
        st.cfg_dates_start = "2026-01-01".into();
        st.cfg_dates_end = "2026-12-24".into();
        st.universe_symbols = symbols.iter().map(|s| (*s).to_string()).collect();
        st.universe_selected = st.universe_symbols.clone();
        st.saved_universe_symbols = st.universe_symbols.clone();
        st.cfg_universe_csv = st.universe_selected.join(",");
        st.cfg_universe_count = st.universe_selected.len();
        st.universe_adopted = true;
        st
    }

    fn sample_complete_snapshot(net: f64, trades: i64) -> serde_json::Value {
        serde_json::json!({
            "run": "complete",
            "config": {"capital": "₹10,000"},
            "results": {
                "metrics": {
                    "net_profit": net,
                    "total_trades": trades,
                    "win_rate": 50.0,
                    "profit_factor": 1.4,
                    "max_drawdown_pct": 12.0,
                    "sharpe": 0.9,
                    "expectancy": 4.0,
                    "avg_trade": 4.0
                },
                "ranking": [],
                "trades": [],
                "equity_curve": [],
                "risk_notes": []
            }
        })
    }

    #[test]
    fn lifecycle_two_and_523_stock_runs_finalize_then_close_and_reject_late_progress() {
        // Tests 1, 2, 3, and 9: 100% `done` stays FINALIZING until snapshot;
        // terminal snapshot closes popup; late/delayed progress is rejected;
        // duplicate terminal snapshots stay idempotent.
        for (run_id, total) in [(1_u64, 2_i32), (2_u64, 523_i32)] {
            let mut st = ready_run_state(&["RELIANCE", "TCS"]);
            assert!(st.start_run_with_id(run_id));
            assert_eq!(st.run, RunState::Starting);
            assert!(st.apply_progress_for_run(
                run_id,
                &serde_json::json!({"stage": "calculate", "done": total - 1, "headline_total": total, "pct": 99.0, "completed": total - 1})
            ));
            assert_eq!(st.run, RunState::Running);
            // 100% progress alone does NOT prove completion -> FINALIZING, popup remains open.
            assert!(st.apply_progress_for_run(
                run_id,
                &serde_json::json!({"stage": "done", "done": total, "headline_total": total, "pct": 100.0, "completed": total})
            ));
            assert_eq!(st.run, RunState::Finalizing);
            let fin = project(&st);
            assert!(fin.prog_active);
            assert_eq!(fin.prog_stage, "Finalizing results");
            assert_eq!(fin.state_label, "● FINALIZING…");

            // Authoritative completion closes popup, preserves results, restores Run.
            let snap = sample_complete_snapshot(2808.05, 630);
            apply_snapshot_json(&mut st, &snap);
            assert_eq!(st.run, RunState::Complete);
            let done = project(&st);
            assert!(
                !done.prog_active,
                "popup must close after terminal completion"
            );
            assert!(!done.run_stop, "CommandBar must remove Cancel run");
            assert!(done.run_enabled, "Run Backtest must be restored");
            assert_eq!(done.state_label, "✓ COMPLETE");
            assert_eq!(done.prog_elapsed, "—");
            assert!(done.progress_label.is_empty());

            // Test 3: delayed `done` progress after completion MUST NOT reopen popup.
            assert!(!st.apply_progress_for_run(
                run_id,
                &serde_json::json!({"stage": "done", "done": total, "headline_total": total, "pct": 100.0, "completed": total})
            ));
            assert!(!project(&st).prog_active);
            assert_eq!(st.run, RunState::Complete);

            // Test 9: duplicate terminal snapshot is safe and idempotent.
            apply_snapshot_json(&mut st, &snap);
            assert_eq!(st.run, RunState::Complete);
            assert!(!project(&st).prog_active);
        }
    }

    #[test]
    fn lifecycle_cancel_paths_exact_once_and_completion_race() {
        // Test 4 (cancel during data load), Test 5 (during calculate), Test 6 (99% & 100% finalizing)
        for (stage, pct) in [
            ("data", 20.0),
            ("calculate", 50.0),
            ("calculate", 99.0),
            ("done", 100.0),
        ] {
            let mut st = ready_run_state(&["RELIANCE", "TCS"]);
            assert!(st.start_run_with_id(1));
            assert!(st.apply_progress_for_run(
                1,
                &serde_json::json!({"stage": stage, "done": 1, "headline_total": 2, "pct": pct})
            ));
            assert!(
                st.interaction_run_cancel(),
                "first cancel must dispatch once"
            );
            assert_eq!(st.run, RunState::Cancelling);
            assert!(project(&st).prog_cancelled);
            assert!(project(&st).prog_active);
            assert!(
                !st.interaction_run_cancel(),
                "second cancel click while Cancelling must not resend"
            );
            // Late running/done progress must never erase Cancelling intent.
            assert!(st.apply_progress_for_run(
                1,
                &serde_json::json!({"stage": "done", "done": 2, "headline_total": 2, "pct": 100.0})
            ));
            assert_eq!(st.run, RunState::Cancelling);
            assert!(project(&st).prog_cancelled);

            apply_snapshot_json(
                &mut st,
                &serde_json::json!({"run": "cancelled", "cfg_edit": {"config_error": "Run cancelled"}}),
            );
            assert_eq!(st.run, RunState::Cancelled);
            let cancelled = project(&st);
            assert!(!cancelled.prog_active);
            assert!(!cancelled.run_stop);
            assert!(cancelled.run_enabled);
            assert_eq!(cancelled.state_label, "■ CANCELLED");
            assert!(
                !st.interaction_run_cancel(),
                "terminal cancel must never resend"
            );
        }

        // Test 7: completion wins race over pending cancel — valid results never lost.
        let mut st = ready_run_state(&["RELIANCE", "TCS"]);
        assert!(st.start_run_with_id(5));
        assert!(st.interaction_run_cancel());
        assert_eq!(st.run, RunState::Cancelling);
        apply_snapshot_json(&mut st, &sample_complete_snapshot(1250.0, 40));
        assert_eq!(st.run, RunState::Complete);
        assert!(st.results.is_some());
        assert!(!project(&st).prog_active);
    }

    #[test]
    fn lifecycle_failure_retry_tab_switch_and_20_consecutive_runs() {
        // Test 8: backend failure clears popup, preserves error, enables retry.
        let mut st = ready_run_state(&["RELIANCE", "TCS"]);
        assert!(st.start_run_with_id(1));
        assert!(
            st.apply_progress_for_run(1, &serde_json::json!({"stage": "calculate", "pct": 50.0}))
        );
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({"run": "failed", "cfg_edit": {"config_error": "boom"}}),
        );
        assert_eq!(st.run, RunState::Failed);
        assert_eq!(st.config_error, "boom");
        let failed = project(&st);
        assert!(!failed.prog_active);
        assert!(failed.run_enabled);

        // Test 10, 13, 14: 20 consecutive runs with tab switching and stale old-run progress.
        for run_id in 2_u64..=21 {
            assert!(st.start_run_with_id(run_id));
            assert!(st.apply_progress_for_run(
                run_id,
                &serde_json::json!({"stage": "data", "done": 1, "headline_total": 2, "pct": 50.0})
            ));
            // Switch tabs mid-run.
            st.interaction_tab(2);
            st.interaction_lens(1);
            // Reject stale progress from previous run.
            assert!(!st.apply_progress_for_run(
                run_id - 1,
                &serde_json::json!({"stage": "done", "done": 523, "headline_total": 523, "pct": 100.0})
            ));
            assert_eq!(project(&st).prog_headline, "1 / 2 stocks");
            apply_snapshot_json(&mut st, &sample_complete_snapshot(run_id as f64 * 10.0, 10));
            st.interaction_tab(0);
            st.interaction_lens(0);
            let v = project(&st);
            assert_eq!(st.run, RunState::Complete);
            assert!(!v.prog_active, "run {run_id} left popup open");
            assert!(!v.run_stop, "run {run_id} left Cancel run active");
            assert!(v.run_enabled, "run {run_id} blocked next run");
            // Post-completion delayed event rejected.
            assert!(!st.apply_progress_for_run(
                run_id,
                &serde_json::json!({"stage": "done", "done": 2, "headline_total": 2, "pct": 100.0})
            ));
            assert!(!project(&st).prog_active);
        }
    }

    #[test]
    fn coverage_key_guards_523_to_2_switch_and_compile_is_independent() {
        // Test 11: 523-stock coverage invalidated on universe ACK to 2 stocks;
        // stale 523 reply rejected; timeframe/date changes also invalidate.
        let syms_523: Vec<String> = (0..523).map(|i| format!("S{i:03}")).collect();
        let refs_523: Vec<&str> = syms_523.iter().map(String::as_str).collect();
        let mut st = ready_run_state(&refs_523);
        let key_523 = st.coverage_key();
        let cov_523 = serde_json::json!({
            "symbols_total": 523,
            "symbols_covering": 523,
            "symbols_probed": 523,
            "bars_present": 1000,
            "start": "2026-01-01",
            "end": "2026-12-24",
            "timeframe": "30m",
            "sampled": false,
            "anchor": "S000"
        });
        assert!(apply_coverage_json_for_key(&mut st, &key_523, &cov_523));
        assert!(st.coverage.is_some());
        assert_eq!(st.coverage.unwrap().symbols_total, 523);

        st.apply_universe_ack(
            &["RELIANCE".to_string(), "TCS".to_string()],
            "OBR",
            true,
            "",
            Some(2),
        );
        assert!(
            st.coverage.is_none(),
            "stale 523 coverage must clear on ACK to 2 stocks"
        );
        // Late 523 coverage reply must be rejected.
        assert!(!apply_coverage_json_for_key(&mut st, &key_523, &cov_523));
        assert!(st.coverage.is_none());

        let key_2 = st.coverage_key();
        let cov_2 = serde_json::json!({
            "symbols_total": 2,
            "symbols_covering": 2,
            "symbols_probed": 2,
            "bars_present": 1000,
            "start": "2026-01-01",
            "end": "2026-12-24",
            "timeframe": "30m",
            "sampled": false,
            "anchor": "RELIANCE"
        });
        assert!(apply_coverage_json_for_key(&mut st, &key_2, &cov_2));
        assert_eq!(st.coverage.unwrap().symbols_total, 2);

        st.interaction_timeframe("15m");
        assert!(
            st.coverage.is_none(),
            "timeframe change must invalidate coverage"
        );

        // Test 12: active compile survives backtest completion and clears cleanly on its own result.
        st.interaction_compile();
        let (rev, code) = st.take_compile_request().expect("compile dispatch queued");
        assert_eq!(code, st.code);
        assert_eq!(project(&st).editor_status, 2);
        assert!(st.start_run_with_id(10));
        apply_snapshot_json(&mut st, &sample_complete_snapshot(100.0, 5));
        assert_eq!(st.run, RunState::Complete);
        assert_eq!(
            project(&st).editor_status,
            2,
            "legitimate compile must not be cleared by backtest completion"
        );
        st.apply_compile_result(rev, None);
        assert_eq!(project(&st).editor_status, 0);
        // Compile error case also clears Compiling… cleanly.
        st.interaction_compile();
        let (rev2, _) = st.take_compile_request().unwrap();
        st.apply_compile_result(rev2, Some("SyntaxError line 4".into()));
        assert_eq!(project(&st).editor_status, 3);
        assert_eq!(project(&st).editor_status_label, "SyntaxError line 4");
    }

    #[test]
    fn search_filter_transitions_preserve_sort_and_find_results() {
        let mock = |symbol: &str, sort_val: f64| RankRow {
            rank: "1".to_string(),
            symbol: symbol.to_string(),
            pnl: "+100".to_string(),
            ret: "+10%".to_string(),
            trades: "5".to_string(),
            win: "60%".to_string(),
            pf: "1.5".to_string(),
            dd: "-5%".to_string(),
            sharpe: "2.1".to_string(),
            pnl_tone: Tone::Positive,
            pf_tone: Tone::Neutral,
            unranked: false,
            sort: [sort_val, 10.0, 1.0, 1.0, 1.0, 1.0, 1.0],
        };
        let mut window = VirtualWindow::default();
        let rows = vec![
            mock("INFY", 100.0),
            mock("TCS", 200.0),
            mock("RELIANCE", 50.0),
        ];

        // 1. Initial sort by criterion 0 descending -> TCS (200), INFY (100), RELIANCE (50)
        window.rebuild(&rows, "", Some(0), true);
        assert_eq!(window.view, vec![1, 0, 2]);

        // 2. Search for "INF" -> only INFY
        window.rebuild(&rows, "INF", Some(0), true);
        assert_eq!(window.view, vec![0]);

        // 3. Search switched to "TCS" (must NOT be empty from previous INFY filter)
        window.rebuild(&rows, "TCS", Some(0), true);
        assert_eq!(window.view, vec![1]);

        // 4. Search cleared -> all 3 rows restored in descending sort order
        window.rebuild(&rows, "", Some(0), true);
        assert_eq!(window.view, vec![1, 0, 2]);

        // 5. Same-count re-run (new values, same length): the cached order
        // must NOT survive — 300/10/200 descending is [0, 2, 1], not [1, 0, 2].
        let rerun = vec![
            mock("INFY", 300.0),
            mock("TCS", 10.0),
            mock("RELIANCE", 200.0),
        ];
        window.rebuild(&rerun, "", Some(0), true);
        assert_eq!(window.view, vec![0, 2, 1]);

        // 6. Identical echo keeps the fast path: no re-sort, same order.
        window.rebuild(&rerun, "", Some(0), true);
        assert_eq!(window.view, vec![0, 2, 1]);
    }

    #[test]
    fn run_hint_names_empty_selection_pending_apply_and_stale_selection() {
        let mut st = two_strategy_state();
        st.engine_wired = true;
        st.cfg_capital = "10000".into();
        st.timeframes = vec!["30m".into()];
        st.timeframe_index = 0;
        // No applied selection: actionable reason, no job.
        assert_eq!(run_block_reason(&st), "Select at least one stock.");
        assert!(!st.start_run());

        // 523 available, only 2 acknowledged: the applied two are the run set.
        st.universe_symbols = (0..523).map(|i| format!("NSE:S{i:03}")).collect();
        st.apply_universe_ack(
            &["NSE:S000".into(), "NSE:S001".into()],
            "OBR",
            true,
            "",
            Some(1),
        );
        assert_eq!(st.universe_selected.len(), 2);
        assert!(run_block_reason(&st).is_empty());

        // A new Apply is pending: no run until the backend answers.
        st.interaction_symopen();
        st.interaction_symtoggle("NSE:S002");
        st.interaction_symapply();
        assert_eq!(run_block_reason(&st), "Applying selection…");
        assert!(!st.start_run());
        st.drain_universe_actions();
    }

    #[test]
    fn stale_backend_echo_refreshes_the_selection_and_blocks_the_run() {
        let mut st = two_strategy_state();
        st.engine_wired = true;
        st.universe_symbols = vec!["RELIANCE".into(), "TCS".into()];
        st.apply_universe_ack(&["RELIANCE".into()], "OBR", true, "", Some(1));
        assert!(st.start_run());
        st.run = RunState::Ready;
        // A newer backend revision with a different selection must be adopted,
        // never silently ignored — and RUN must stop until it is re-applied.
        let snap: serde_json::Value = serde_json::from_str(
            r#"{"universe":{"symbols":["RELIANCE","TCS"],"selected":[],"revision":2}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &snap);
        assert!(st.universe_selected.is_empty());
        assert_eq!(st.universe_revision, 2);
        assert_eq!(
            run_block_reason(&st),
            "Selection changed. Review and apply it again."
        );
        assert!(!st.start_run());
        assert!(!gather_valid(&st));
    }

    #[test]
    fn first_snapshot_adopts_saved_selection_without_stale_notice() {
        let mut st = two_strategy_state();
        st.engine_wired = true;
        st.cfg_capital = "10000".into();
        st.timeframes = vec!["30m".into()];
        st.timeframe_index = 0;
        // Cold start: the local selection is still the initial empty vec
        // while the backend returns its persisted selection. That is
        // adoption, not an external change — RUN must be available at
        // once, with no false "review and apply again" notice.
        let snap: serde_json::Value = serde_json::from_str(
            r#"{"universe":{"symbols":["RELIANCE","TCS"],"selected":["RELIANCE","TCS"],"revision":12}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &snap);
        assert_eq!(st.universe_selected, vec!["RELIANCE", "TCS"]);
        assert!(st.universe_adopted);
        assert!(st.universe_stale_notice.is_empty());
        assert_eq!(run_block_reason(&st), "");
        assert!(gather_valid(&st));
        assert!(st.start_run());
        st.run = RunState::Ready;

        // A LATER differing echo is a real external change after adoption:
        // the stale notice must raise and RUN must block again.
        let snap2: serde_json::Value = serde_json::from_str(
            r#"{"universe":{"symbols":["RELIANCE","TCS"],"selected":["TCS"],"revision":13}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &snap2);
        assert_eq!(
            run_block_reason(&st),
            "Selection changed. Review and apply it again."
        );
        assert!(!st.start_run());
    }

    #[test]
    fn coverage_probe_errors_are_visible_not_a_silent_zero_percent() {
        let mut st = two_strategy_state();
        apply_coverage_json(
            &mut st,
            &serde_json::json!({
                "symbols_total": 1,
                "symbols_probed": 0,
                "bars_present": 0,
                "start": "2026-08-03",
                "end": "2026-08-17",
                "timeframe": "30m",
                "resolution_errors": ["NSE:NOTREALXYZ: not found"],
                "read_errors": []
            }),
        );
        let view = project(&st);
        assert!(
            view.coverage.on,
            "the issue must be shown, not hidden as unmeasured"
        );
        assert!(view.coverage.note.contains("Unresolved symbol"));
        assert_eq!(view.coverage.kind, 2);
    }

    #[test]
    fn out_of_order_universe_ack_is_ignored_and_second_click_is_no_second_job() {
        let mut st = two_strategy_state();
        st.engine_wired = true;
        st.apply_universe_ack(&["TCS".into()], "OBR", true, "", Some(5));
        assert_eq!(st.universe_selected, vec!["NSE:TCS".to_string()]);
        // A delayed reply from revision 3 cannot overwrite revision 5.
        st.apply_universe_ack(&["RELIANCE".into()], "OBR", true, "", Some(3));
        assert_eq!(st.universe_selected, vec!["NSE:TCS".to_string()]);
        assert_eq!(st.universe_revision, 5);

        // One run owns the slot; a second click never queues another job.
        assert!(st.start_run());
        assert!(!st.start_run());
    }

    #[test]
    fn institutional_stock_metrics_unit_switch_sort_step_and_inspector() {
        let mut st = LabState::default();
        st.strategies.push(LabStrategy {
            name: "StratAlpha".into(),
            description: String::new(),
            tags: vec![],
            version: "1.0".into(),
            modified: String::new(),
            favorite: false,
            last_backtest: String::new(),
            stocks: vec![],
            stock_source: "none".into(),
        });
        st.selected = Some(0);
        st.mode = LabMode::Short;
        st.cfg_universe_csv = "AAA,BBB".into();
        st.cfg_universe_count = 2;

        let mk_row = |sym: &str, rank: &str, ret: f64| RankRow {
            rank: rank.into(),
            symbol: sym.into(),
            pnl: format!("{ret:+.2}%"),
            ret: format!("{ret:+.2}%"),
            trades: "10".into(),
            win: "60.0%".into(),
            pf: "1.50".into(),
            dd: "-8.00%".into(),
            sharpe: "1.20".into(),
            pnl_tone: Tone::Positive,
            pf_tone: Tone::Positive,
            unranked: false,
            sort: [ret, 10.0, 60.0, 1.5, 0.2, 8.0, 3.0],
        };
        let mut metrics = HashMap::new();
        metrics.insert(
            "AAA".into(),
            StockMetrics {
                direction: "SELL".into(),
                wins: 6,
                losses: 4,
                total_trades: 10,
                win_rate: Some(60.0),
                curr_ls: 1,
                max_ls: 3,
                active_days: 9,
                no_trade_days: 11,
                total_tested_days: 20,
                sharpe_ratio: Some(1.4),
                has_r: true,
                pct: UnitMetrics {
                    net: Some(12.5),
                    gross_profit: 20.0,
                    gross_loss: 7.5,
                    profit_factor: Some(2.67),
                    exp_per_trade: Some(1.25),
                    max_dd: Some(4.2),
                    equity: vec![0.0, 5.0, 3.0, 12.5],
                },
                pts: UnitMetrics {
                    net: Some(40.0),
                    gross_profit: 70.0,
                    gross_loss: 30.0,
                    profit_factor: Some(2.33),
                    exp_per_trade: Some(4.0),
                    max_dd: Some(15.0),
                    equity: vec![0.0, 20.0, 10.0, 40.0],
                },
                r: UnitMetrics {
                    net: Some(1.5),
                    gross_profit: 4.5,
                    gross_loss: 3.0,
                    profit_factor: Some(1.5),
                    exp_per_trade: Some(0.15),
                    max_dd: Some(1.0),
                    equity: vec![0.0, 1.0, 0.5, 1.5],
                },
            },
        );
        metrics.insert(
            "BBB".into(),
            StockMetrics {
                direction: "SELL".into(),
                wins: 7,
                losses: 3,
                total_trades: 10,
                win_rate: Some(70.0),
                curr_ls: 0,
                max_ls: 2,
                active_days: 8,
                no_trade_days: 12,
                total_tested_days: 20,
                sharpe_ratio: Some(2.1),
                has_r: true,
                pct: UnitMetrics {
                    net: Some(6.0),
                    gross_profit: 10.0,
                    gross_loss: 4.0,
                    profit_factor: Some(2.5),
                    exp_per_trade: Some(0.6),
                    max_dd: Some(2.0),
                    equity: vec![0.0, 2.0, 6.0],
                },
                pts: UnitMetrics {
                    net: Some(120.0),
                    gross_profit: 150.0,
                    gross_loss: 30.0,
                    profit_factor: Some(5.0),
                    exp_per_trade: Some(12.0),
                    max_dd: Some(10.0),
                    equity: vec![0.0, 50.0, 120.0],
                },
                r: UnitMetrics {
                    net: Some(5.2),
                    gross_profit: 7.2,
                    gross_loss: 2.0,
                    profit_factor: Some(3.6),
                    exp_per_trade: Some(0.52),
                    max_dd: Some(0.8),
                    equity: vec![0.0, 2.0, 5.2],
                },
            },
        );
        st.rankby_current = 0;
        st.rank_desc = true;
        st.apply_result(LabResults {
            ranking: vec![mk_row("AAA", "1", 12.5), mk_row("BBB", "2", 6.0)],
            stock_metrics: metrics,
            net_pnl: Some(1250.0),
            max_drawdown_pct: Some(4.2),
            ..LabResults::default()
        });
        st.rebuild_rank_view();

        // Auto-select row #1 and show % Normalized by default.
        let v0 = project(&st);
        assert_eq!(v0.stock_unit, 0);
        assert_eq!(v0.rank_heads.len(), 10);
        assert!(v0.rank_heads[2].starts_with("NET RETURN %"));
        assert_eq!(v0.ranking[0].symbol, "AAA");
        assert_eq!(v0.ranking_ext[0].wl, "6 / 4");
        assert_eq!(v0.ranking_ext[0].tested_days, "20");
        assert!(v0.stock_inspector.open);
        assert_eq!(v0.stock_inspector.symbol, "AAA");
        assert!(v0.stock_inspector.has_equity);

        // Switch to Points (Pts): BBB overtakes AAA under unit-aware sorting!
        st.interaction_stock_unit(1);
        let v1 = project(&st);
        assert_eq!(v1.stock_unit, 1);
        assert!(v1.rank_heads[2].starts_with("NET PTS"));
        assert_eq!(v1.ranking[0].symbol, "BBB");
        assert_eq!(v1.ranking[0].ret, "+120.00");

        // Switch to R-Multiples and step up (ArrowUp) from AAA (row 1) to BBB (row 0).
        st.interaction_stock_unit(2);
        st.interaction_rank_step(-1);
        let v2 = project(&st);
        assert_eq!(v2.stock_unit, 2);
        assert!(v2.rank_heads[2].starts_with("NET R"));
        assert_eq!(v2.ranking[0].symbol, "BBB");
        assert_eq!(v2.ranking[0].ret, "+5.20 R");
        assert_eq!(v2.stock_inspector.symbol, "BBB");

        // Step down (ArrowDown) back to AAA.
        st.interaction_rank_step(1);
        assert_eq!(project(&st).stock_inspector.symbol, "AAA");

        // Close inspector.
        st.interaction_detail_close();
        let v3 = project(&st);
        assert!(!v3.stock_inspector.open);
    }

    #[test]
    fn parse_kpis_assigns_semantic_tones() {
        let pos = parse_kpis(&serde_json::json!({
            "total_trades": 10,
            "net_profit": 2500.0,
            "win_rate": 60.0,
            "profit_factor": 1.45,
            "expectancy": 250.0,
            "max_drawdown_pct": 8.5,
            "sharpe_ratio": 1.2,
            "avg_trade": 250.0,
        }));
        let tone_of =
            |kpis: &[Kpi], label: &str| kpis.iter().find(|k| k.label == label).unwrap().tone;
        assert_eq!(tone_of(&pos, "NET P&L"), Tone::Positive);
        assert_eq!(tone_of(&pos, "PROFIT FACTOR"), Tone::Positive);
        assert_eq!(tone_of(&pos, "EXPECTANCY"), Tone::Positive);
        assert_eq!(tone_of(&pos, "MAX DRAWDOWN"), Tone::Negative);
        assert_eq!(tone_of(&pos, "SHARPE"), Tone::Positive);
        assert_eq!(tone_of(&pos, "AVG TRADE"), Tone::Positive);

        let neg = parse_kpis(&serde_json::json!({
            "total_trades": 10,
            "net_profit": -500.0,
            "profit_factor": 0.80,
            "expectancy": -50.0,
            "max_drawdown_pct": 0.0,
            "sharpe_ratio": -0.4,
            "avg_trade": -50.0,
        }));
        assert_eq!(tone_of(&neg, "NET P&L"), Tone::Negative);
        assert_eq!(tone_of(&neg, "PROFIT FACTOR"), Tone::Negative);
        assert_eq!(tone_of(&neg, "EXPECTANCY"), Tone::Negative);
        assert_eq!(tone_of(&neg, "MAX DRAWDOWN"), Tone::Muted);
        assert_eq!(tone_of(&neg, "SHARPE"), Tone::Negative);
        assert_eq!(tone_of(&neg, "AVG TRADE"), Tone::Negative);

        let flat = parse_kpis(&serde_json::json!({
            "total_trades": 2,
            "net_profit": 0.0,
            "profit_factor": 1.0,
            "expectancy": 0.0,
            "sharpe_ratio": 0.0,
            "avg_trade": 0.0,
        }));
        assert_eq!(tone_of(&flat, "NET P&L"), Tone::Neutral);
        assert_eq!(tone_of(&flat, "PROFIT FACTOR"), Tone::Neutral);
        assert_eq!(tone_of(&flat, "EXPECTANCY"), Tone::Neutral);
        assert_eq!(tone_of(&flat, "SHARPE"), Tone::Neutral);
        assert_eq!(tone_of(&flat, "AVG TRADE"), Tone::Neutral);
    }
}

// ── bridge: Python backend snapshot -> canonical state (embedded view) ────

fn opt_str(value: &serde_json::Value, key: &str) -> String {
    value
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

fn opt_f64(value: &serde_json::Value, key: &str) -> Option<f64> {
    value.get(key).and_then(|v| v.as_f64())
}

fn opt_i64(value: &serde_json::Value, key: &str) -> Option<i64> {
    value.get(key).and_then(|v| v.as_i64())
}

fn plain(value: Option<f64>) -> (String, Tone) {
    // legacy tile vocabulary: missing is "--".
    match value {
        None => ("--".to_string(), Tone::Muted),
        Some(v) => (format!("{v:.2}"), Tone::Neutral),
    }
}

/// Split a non-negative amount into its whole part and a 2-decimal fraction.
///
/// Returns `None` when the amount does not fit `i64` — a saturating
/// `as i64` would render a plausible-but-wrong 19-digit number, so callers
/// show honest absence instead.
///
/// The fraction is CARRIED: an amount whose fractional part rounds up to 100
/// (e.g. `1234.999` → `123499.9` → 123500 hundredths) increments the whole
/// part and returns 0, never the impossible ".100" the naive
/// `trunc()` + `round()` pair produces.
fn split_rupees(abs_value: f64) -> Option<(i64, u32)> {
    if !abs_value.is_finite() || abs_value < 0.0 {
        return None;
    }
    // Round to hundredths FIRST, then split by integer division — a single
    // rounding step makes the carry exact instead of a two-step guess.
    let hundredths = abs_value * 100.0;
    if !hundredths.is_finite() || hundredths > i64::MAX as f64 {
        return None;
    }
    let hundredths = hundredths.round() as i64;
    Some((hundredths / 100, (hundredths % 100) as u32))
}

/// Indian-grouping money body, e.g. 1234567.8 → "12,34,567.80" (mirrors the
/// legacy `_inr` helper exactly: last group of 3, then groups of 2).
fn inr_body(abs_value: f64) -> String {
    let Some((whole, frac)) = split_rupees(abs_value) else {
        return "N/A".to_string();
    };
    let mut digits = whole.to_string();
    if digits.len() > 3 {
        let tail = digits.split_off(digits.len() - 3);
        let mut head = digits;
        let mut groups: Vec<String> = Vec::new();
        while head.len() > 2 {
            groups.insert(0, head.split_off(head.len() - 2));
        }
        if !head.is_empty() {
            groups.insert(0, head);
        }
        groups.push(tail);
        digits = groups.join(",");
    }
    format!("{digits}.{frac:02}")
}

/// Explicit-sign Indian money for signed metrics (ranking P&L):
/// `+₹932.45` / `-₹160.28` / `₹0.00` — color alone never carries the sign,
/// and a value that rounds to zero never renders a negative zero.
fn fmt_signed_inr(value: f64) -> String {
    let body = inr_body(value.abs());
    if body == "0.00" {
        format!("₹{body}")
    } else if value < 0.0 {
        format!("-₹{body}")
    } else {
        format!("+₹{body}")
    }
}

/// legacy `_signed_inr`: sign before ₹, Indian grouping, no plus for positives.
fn inr_signed(value: Option<f64>) -> String {
    match value {
        None => "--".to_string(),
        Some(v) => format!("{}₹{}", if v < 0.0 { "-" } else { "" }, inr_body(v.abs())),
    }
}

/// Western-grouped signed 2-decimals (legacy blotter P&L: `f"{pnl:+,.2f}"`).
fn western_signed2(value: f64) -> String {
    let sign = if value < 0.0 { "-" } else { "+" };
    let Some((whole, frac)) = split_rupees(value.abs()) else {
        return format!("{sign}N/A");
    };
    let mut digits = whole.to_string();
    if digits.len() > 3 {
        let mut out = String::new();
        let mut count = 0;
        for ch in digits.chars().rev() {
            if count == 3 {
                out.push(',');
                count = 0;
            }
            out.push(ch);
            count += 1;
        }
        digits = out.chars().rev().collect();
    }
    format!("{sign}{digits}.{frac:02}")
}

/// Timestamp display: ISO-ish strings shortened to "DD Mon/ HH:MM" style
/// (first 16 chars, 'T' flattened). Presentation lives here, not in Python.
fn short_ts(value: &serde_json::Value, key: &str) -> String {
    let raw = opt_str(value, key).replace('T', " ");
    raw.chars().take(16).collect()
}

fn normalized_series(
    points: &[(f64, f64)],
    take_abs: bool,
) -> (Vec<(f32, f32)>, Option<(f64, f64)>) {
    if points.len() < 2 {
        return (Vec::new(), None);
    }
    let ys: Vec<f64> = points
        .iter()
        .map(|(_, y)| if take_abs { -y.abs() } else { *y })
        .collect();
    let min = ys.iter().cloned().fold(f64::INFINITY, f64::min);
    let max = ys.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
    let span = (max - min).max(1e-9);
    let n = points.len() - 1;
    let mapped = points
        .iter()
        .enumerate()
        .map(|(i, _)| (i as f32 / n as f32, ((ys[i] - min) / span) as f32))
        .collect();
    (mapped, Some((min, max)))
}

/// Replace backend-owned fields of the canonical state from the bridge JSON
/// (schema documented on `strategy_lab_snapshot_dict` Python side). Local UI
/// fields (search/filter/tab/pending actions) are preserved. Missing or
/// mistyped sections degrade to honest absence, never invented values.
/// Adopt a `lab_coverage` probe payload from the Python backend.
///
/// The payload carries COUNTS plus the window that produced them; the
/// expectation and the percentage are derived here in the Rust kernel, so the
/// number on screen has exactly one owner. An empty payload means "not
/// measurable" and clears the facts — the strip then stays hidden instead of
/// showing a fabricated `0%`.
/// Canonical configuration fingerprint binding coverage measurements to the
/// exact `(symbols, timeframe, start, end)` configuration that was probed.
pub fn coverage_key_for(symbols: &[String], timeframe: &str, start: &str, end: &str) -> String {
    let mut normalized: Vec<String> = symbols
        .iter()
        .map(|s| normalize_symbol_token(s))
        .filter(|s| !s.is_empty())
        .collect();
    normalized.sort();
    normalized.dedup();
    format!(
        "{}|{}|{}|{}",
        normalized.join(","),
        timeframe.trim().to_ascii_lowercase(),
        start.trim(),
        end.trim()
    )
}

/// Apply a coverage reply only when it still matches the current selection,
/// timeframe, and date range; stale probes from an earlier universe are dropped.
pub fn apply_coverage_json_for_key(
    state: &mut LabState,
    expected_key: &str,
    value: &serde_json::Value,
) -> bool {
    let current = state.coverage_key();
    if expected_key.is_empty() || expected_key != current {
        return false;
    }
    apply_coverage_json(state, value);
    state.coverage_fingerprint = current;
    true
}

pub fn apply_coverage_json(state: &mut LabState, value: &serde_json::Value) {
    let measured = CoverageMeasurement {
        symbols_total: value
            .get("symbols_total")
            .and_then(|v| v.as_u64())
            .unwrap_or(0) as u32,
        symbols_covering: value
            .get("symbols_covering")
            .and_then(|v| v.as_u64())
            .unwrap_or(0) as u32,
        bars_present: value
            .get("bars_present")
            .and_then(|v| v.as_u64())
            .unwrap_or(0),
        gaps: value.get("gaps").and_then(|v| v.as_u64()).unwrap_or(0) as u32,
        start_days: parse_iso_days(opt_str(value, "start").trim())
            .map(|v| v as i32)
            .unwrap_or(-1),
        end_days: parse_iso_days(opt_str(value, "end").trim())
            .map(|v| v as i32)
            .unwrap_or(-1),
        tf_secs: timeframe_seconds(opt_str(value, "timeframe").trim()).unwrap_or(0),
        sampled: value
            .get("sampled")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        symbols_probed: value
            .get("symbols_probed")
            .and_then(|v| v.as_u64())
            .unwrap_or(0) as u32,
        anchor: opt_str(value, "anchor"),
        resolution_errors: value
            .get("resolution_errors")
            .and_then(|v| v.as_array())
            .map(|a| a.len() as u32)
            .unwrap_or(0),
        read_errors: value
            .get("read_errors")
            .and_then(|v| v.as_array())
            .map(|a| a.len() as u32)
            .unwrap_or(0),
    };
    // A resolution failure and a store read error are different from a real
    // zero-bar result. They travel as their own fields and are surfaced next
    // to the completeness strip, never flattened into "0%".
    let first_error = |key: &str| {
        value
            .get(key)
            .and_then(|v| v.as_array())
            .and_then(|arr| arr.first())
            .and_then(|s| s.as_str())
            .unwrap_or("")
            .to_string()
    };
    state.coverage_issue = match (first_error("resolution_errors"), first_error("read_errors")) {
        (resolution, read) if !resolution.is_empty() && !read.is_empty() => {
            format!("Unresolved symbol: {resolution} · store read error: {read}")
        }
        (resolution, _) if !resolution.is_empty() => format!("Unresolved symbol: {resolution}"),
        (_, read) if !read.is_empty() => format!("Store read error: {read}"),
        _ => String::new(),
    };
    if let Some(bounds) = value.get("date_bounds") {
        if bounds.is_object() && !bounds.as_object().is_some_and(|m| m.is_empty()) {
            apply_date_bounds(state, bounds);
        }
    }
    state.apply_coverage(measured);
}

/// Apply union + common overlap bounds from a snapshot or coverage payload.
/// Keeps backward compatibility with legacy `{first, last}` payloads and
/// smoothly updates a user on `MAX` (or clamps out-of-range selections) to the
/// new union bounds when the universe changes.
pub fn apply_date_bounds(state: &mut LabState, bounds: &serde_json::Value) {
    let prev_u_start = state.data_bounds_start_days as i64;
    let prev_u_end = state.data_bounds_end_days as i64;
    let pick_days = |primary: &str, fallback: &str| -> i32 {
        let p = opt_str(bounds, primary);
        let raw = if !p.trim().is_empty() {
            p
        } else {
            opt_str(bounds, fallback)
        };
        parse_iso_days(raw.trim()).map(|v| v as i32).unwrap_or(-1)
    };
    let u_start = pick_days("union_start_date", "first");
    let u_end = pick_days("union_end_date", "last");
    let c_start = pick_days("common_start_date", "union_start_date");
    let c_end = pick_days("common_end_date", "union_end_date");
    let (c_start, c_end) = if c_start > 0 && c_end > 0 {
        (c_start, c_end)
    } else {
        (u_start, u_end)
    };
    state.data_bounds_start_days = u_start;
    state.data_bounds_end_days = u_end;
    state.common_bounds_start_days = c_start;
    state.common_bounds_end_days = c_end;
    state.limiting_start_symbol = opt_str(bounds, "limiting_start_symbol");
    state.has_common_overlap = bounds
        .get("has_common_overlap")
        .and_then(|v| v.as_bool())
        .unwrap_or(c_start > 0 && c_end >= c_start);
    state.has_staggered_starts = bounds
        .get("has_staggered_starts")
        .and_then(|v| v.as_bool())
        .unwrap_or(u_start > 0 && c_start > 0 && u_start < c_start);

    if u_start > 0 && u_end >= u_start {
        let new_s = u_start as i64;
        let new_e = u_end as i64;
        if let (Some(cur_s), Some(cur_e)) = (
            parse_iso_days(state.cfg_dates_start.trim()),
            parse_iso_days(state.cfg_dates_end.trim()),
        ) {
            let was_on_max = prev_u_start > 0
                && prev_u_end >= prev_u_start
                && cur_s == prev_u_start
                && cur_e == prev_u_end;
            if was_on_max {
                state.cfg_dates_start = iso_from_days(new_s);
                state.cfg_dates_end = iso_from_days(new_e);
            } else if cur_s < new_s || cur_e > new_e || cur_e < new_s || cur_s > new_e {
                let cs = cur_s.clamp(new_s, new_e);
                let ce = cur_e.clamp(cs, new_e);
                state.cfg_dates_start = iso_from_days(cs);
                state.cfg_dates_end = iso_from_days(ce);
            }
        }
    }
}

pub fn apply_snapshot_json(state: &mut LabState, value: &serde_json::Value) {
    if let Some(rows) = value.get("strategies").and_then(|v| v.as_array()) {
        let previous_selected = state
            .selected
            .and_then(|i| state.strategies.get(i))
            .map(|s| s.name.clone());
        state.strategies = rows
            .iter()
            .map(|row| LabStrategy {
                name: opt_str(row, "name"),
                description: opt_str(row, "description"),
                tags: row
                    .get("tags")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|t| t.as_str().map(str::to_string))
                            .collect()
                    })
                    .unwrap_or_default(),
                version: opt_str(row, "version"),
                modified: opt_str(row, "modified"),
                favorite: row
                    .get("favorite")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false),
                last_backtest: opt_str(row, "last_backtest"),
                stocks: row
                    .get("stocks")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|t| t.as_str().map(str::to_string))
                            .collect()
                    })
                    .unwrap_or_default(),
                stock_source: {
                    let s = opt_str(row, "stock_source");
                    if s.is_empty() {
                        "none".to_string()
                    } else {
                        s
                    }
                },
            })
            .filter(|s| !s.name.is_empty())
            .collect();
        let wanted = value
            .get("selected_name")
            .and_then(|v| v.as_str())
            .map(str::to_string)
            .or(previous_selected);
        state.selected = wanted
            .as_ref()
            .and_then(|name| state.strategies.iter().position(|s| &s.name == name));
        if let Some(index) = state.selected {
            let _ = index;
        }
    }
    if let Some(config) = value.get("config") {
        // Socket lock: an empty/missing echo field NEVER overwrites the
        // user's locked shell control — only a real value lands.
        let lock_field = |slot: &mut String, key: &str| {
            let v = opt_str(config, key);
            if !v.trim().is_empty() {
                *slot = v;
            }
        };
        lock_field(&mut state.config.universe, "universe");
        lock_field(&mut state.config.timeframe, "timeframe");
        lock_field(&mut state.config.dates, "dates");
        lock_field(&mut state.config.capital, "capital");
    }
    match value.get("mode").and_then(|v| v.as_str()) {
        Some("sell") => state.mode = LabMode::Short,
        Some("compare") => state.mode = LabMode::Compare,
        Some("buy") => state.mode = LabMode::Long,
        _ => {}
    }
    match value.get("run").and_then(|v| v.as_str()) {
        Some("starting") => state.run = RunState::Starting,
        Some("running") => state.run = RunState::Running,
        Some("finalizing") => state.run = RunState::Finalizing,
        Some("cancelling") => state.run = RunState::Cancelling,
        Some("complete") => {
            state.run = RunState::Complete;
            state.terminal_run_id = state.terminal_run_id.max(state.active_run_id);
            state.clear_progress();
        }
        Some("cancelled") => {
            state.run = RunState::Cancelled;
            state.terminal_run_id = state.terminal_run_id.max(state.active_run_id);
            state.clear_progress();
        }
        Some("failed") => {
            state.run = RunState::Failed;
            state.terminal_run_id = state.terminal_run_id.max(state.active_run_id);
            state.clear_progress();
        }
        Some("ready") => {
            state.run = RunState::Ready;
            state.clear_progress();
        }
        _ => {}
    }
    if let Some(wired) = value.get("engine_wired").and_then(|v| v.as_bool()) {
        state.engine_wired = wired;
    }
    if let Some(outdated) = value.get("outdated").and_then(|v| v.as_bool()) {
        state.outdated = outdated;
    } else {
        state.refresh_staleness();
    }
    // Staleness hints the backend may send instead of a full fingerprint echo:
    // consume them so a stale indicator/bar set never renders as current.
    let stale_hint = value
        .get("bars_stale")
        .and_then(|v| v.as_bool())
        .unwrap_or(false)
        || value
            .get("data_stale")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
        || value
            .get("indicators")
            .and_then(|v| {
                v.as_bool().or_else(|| {
                    v.get("stale")
                        .and_then(|s| s.as_bool())
                        .or_else(|| v.get("bars_stale").and_then(|s| s.as_bool()))
                })
            })
            .unwrap_or(false);
    if stale_hint {
        state.outdated = true;
    }
    state.verdict_label = opt_str(value, "verdict");
    state.verdict_note = opt_str(value, "verdict_note");
    state.verdict_tone = opt_i64(value, "verdict_tone").unwrap_or(0).clamp(0, 4) as i32;
    state.progress_label = opt_str(value, "progress");
    apply_parity_keys(state, value);
}
/// legacy MetricsTiles formats (8 tiles, tile missing glyph "--").
fn parse_kpis(metrics: &serde_json::Value) -> Vec<Kpi> {
    let mut kpis: Vec<Kpi> = Vec::new();
    let mut push = |label: &str, value: String, tone: Tone, emphasized: bool| {
        kpis.push(Kpi {
            label: label.to_string(),
            value,
            tone,
            emphasized,
        });
    };
    let total_trades = opt_i64(metrics, "total_trades");
    let net_raw = opt_f64(metrics, "net_profit");
    // legacy: "--" when nothing traded; colour follows `net_profit >= 0`.
    push(
        "NET P&L",
        if total_trades.unwrap_or(0) == 0 {
            "--".to_string()
        } else {
            inr_signed(net_raw)
        },
        if total_trades.unwrap_or(0) == 0 {
            Tone::Muted
        } else {
            semantic_tone(net_raw)
        },
        true,
    );
    push(
        "TRADES",
        match total_trades {
            Some(v) => v.to_string(),
            None => "--".to_string(),
        },
        Tone::Neutral,
        false,
    );
    // Snapshot win_rate is already ×100 (bridge contract).
    push(
        "WIN RATE",
        match opt_f64(metrics, "win_rate") {
            Some(v) => format!("{v:.1}%"),
            None => "--".to_string(),
        },
        Tone::Neutral,
        false,
    );
    let pf_raw = opt_f64(metrics, "profit_factor");
    let (pf, _) = plain(pf_raw);
    push(
        "PROFIT FACTOR",
        pf,
        match pf_raw {
            None => Tone::Muted,
            Some(v) if v > 1.0 => Tone::Positive,
            Some(v) if v < 1.0 => Tone::Negative,
            Some(_) => Tone::Neutral,
        },
        false,
    );
    let exp_raw = opt_f64(metrics, "expectancy");
    push(
        "EXPECTANCY",
        inr_signed(exp_raw),
        semantic_tone(exp_raw),
        false,
    );
    push(
        "MAX DRAWDOWN",
        match opt_f64(metrics, "max_drawdown_pct") {
            Some(v) => fmt_max_dd(v),
            None => "--".to_string(),
        },
        if opt_f64(metrics, "max_drawdown_pct")
            .map(|v| v.abs())
            .unwrap_or(0.0)
            >= 0.005
        {
            Tone::Negative
        } else {
            Tone::Muted
        },
        false,
    );
    let sh_raw = opt_f64(metrics, "sharpe_ratio");
    let (sh, _) = plain(sh_raw);
    push("SHARPE", sh, semantic_tone(sh_raw), false);
    let avg_raw = opt_f64(metrics, "avg_trade");
    push(
        "AVG TRADE",
        inr_signed(avg_raw),
        semantic_tone(avg_raw),
        false,
    );
    kpis
}

fn fmt_commas_i32(v: i32) -> String {
    let s = v.abs().to_string();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, ch) in s.chars().rev().enumerate() {
        if i > 0 && i % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    if v < 0 {
        out.push('-');
    }
    out.chars().rev().collect()
}

fn build_mini_equity_paths(values: &[f64]) -> (String, String, bool, bool) {
    if values.len() < 2 {
        return (String::new(), String::new(), true, false);
    }
    let mut lo = f64::INFINITY;
    let mut hi = f64::NEG_INFINITY;
    for &v in values {
        if v.is_finite() {
            lo = lo.min(v);
            hi = hi.max(v);
        }
    }
    if !lo.is_finite() || !hi.is_finite() {
        return (String::new(), String::new(), true, false);
    }
    let span = (hi - lo).max(1e-6);
    let pad = span * 0.08;
    let y_lo = lo - pad;
    let y_span = (hi + pad - y_lo).max(1e-6);
    let denom = (values.len() - 1) as f64;
    use std::fmt::Write;
    let mut line = String::with_capacity(values.len() * 18);
    let mut fill = String::with_capacity(values.len() * 18 + 32);
    for (i, &v) in values.iter().enumerate() {
        let sx = (i as f64 / denom) * 1000.0;
        let clamped = if v.is_finite() { v } else { y_lo };
        let sy = (1.0 - ((clamped - y_lo) / y_span).clamp(0.0, 1.0)) * 96.0 + 2.0;
        if i == 0 {
            let _ = write!(line, "M {sx:.1} {sy:.1}");
            let _ = write!(fill, "M {sx:.1} 100.0 L {sx:.1} {sy:.1}");
        } else {
            let _ = write!(line, " L {sx:.1} {sy:.1}");
            let _ = write!(fill, " L {sx:.1} {sy:.1}");
        }
    }
    let _ = write!(fill, " L 1000.0 100.0 Z");
    let positive = values.last().copied().unwrap_or(0.0) >= values.first().copied().unwrap_or(0.0);
    (line, fill, positive, true)
}

fn build_stock_inspector(
    state: &LabState,
    metrics_map: Option<&HashMap<String, StockMetrics>>,
    unit: i32,
    show_results: bool,
) -> StockInspectorView {
    if !show_results {
        return StockInspectorView::default();
    }
    let Some(detail) = state.detail.as_ref() else {
        return StockInspectorView::default();
    };
    if detail.symbol.is_empty() {
        return StockInspectorView::default();
    }
    let strategy_name = state
        .selected_strategy()
        .map(|s| s.name.clone())
        .unwrap_or_else(|| "Strategy".to_string());
    let (unit_short, unit_fmt_suffix) = match unit {
        1 => ("pts", ""),
        2 => ("R", " R"),
        _ => ("%", "%"),
    };
    if let Some(sm) = metrics_map.and_then(|m| m.get(&detail.symbol.to_ascii_uppercase())) {
        let um = sm.for_unit(unit);
        let fmt_s = |v: f64| format!("{v:+.2}{unit_fmt_suffix}");
        let (equity_path, equity_fill_path, equity_positive, has_equity) =
            build_mini_equity_paths(&um.equity);
        let dir = if !sm.direction.is_empty() {
            sm.direction.clone()
        } else if matches!(state.mode, LabMode::Short) {
            "SELL".to_string()
        } else {
            "BUY".to_string()
        };
        let direction_is_long = dir != "SELL";
        return StockInspectorView {
            open: true,
            symbol: detail.symbol.clone(),
            strategy_name,
            direction: dir,
            direction_is_long,
            profit: format!("+{:.2}{unit_fmt_suffix}", um.gross_profit),
            loss: if um.gross_loss < 0.0 {
                format!("-{:.2}{unit_fmt_suffix}", um.gross_loss.abs())
            } else {
                format!("0.00{unit_fmt_suffix}")
            },
            wl: format!("{} / {}", sm.wins, sm.losses),
            win_pct: match sm.win_rate {
                Some(v) => format!("{v:.0}%"),
                None => "—".to_string(),
            },
            pf: match um.profit_factor {
                Some(v) => format!("{v:.2}"),
                None => "—".to_string(),
            },
            pf_tone: match um.profit_factor {
                None => 0,
                Some(v) if v > 1.0 => 2,
                Some(v) if v < 1.0 => 3,
                Some(_) => 1,
            },
            exp: match um.exp_per_trade {
                Some(v) => fmt_s(v),
                None => "—".to_string(),
            },
            exp_tone: semantic_tone(um.exp_per_trade).cell(),
            curr_ls: sm.curr_ls.to_string(),
            max_ls: sm.max_ls.to_string(),
            max_ls_tone: if sm.max_ls > 0 { 3 } else { 0 },
            meta_line: format!(
                "{} Days · {} NT · {unit_short}",
                sm.active_days, sm.no_trade_days
            ),
            total_tested_days: fmt_commas_i32(sm.total_tested_days),
            equity_title: format!("{} Cumulative Equity ({unit_short})", detail.symbol),
            equity_path,
            equity_fill_path,
            equity_positive,
            has_equity,
        };
    }
    StockInspectorView {
        open: true,
        symbol: detail.symbol.clone(),
        strategy_name,
        direction: if matches!(state.mode, LabMode::Short) {
            "SELL".to_string()
        } else {
            "BUY".to_string()
        },
        direction_is_long: !matches!(state.mode, LabMode::Short),
        profit: detail.stats.clone(),
        loss: "—".to_string(),
        wl: "—".to_string(),
        win_pct: "—".to_string(),
        pf: "—".to_string(),
        exp: "—".to_string(),
        curr_ls: "—".to_string(),
        max_ls: "—".to_string(),
        meta_line: detail.caption.clone(),
        total_tested_days: "—".to_string(),
        equity_title: format!("{} Cumulative Equity ({unit_short})", detail.symbol),
        equity_positive: true,
        has_equity: false,
        ..StockInspectorView::default()
    }
}

fn parse_f64_vec(r: &serde_json::Value, key: &str) -> Vec<f64> {
    r.get(key)
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_f64().filter(|f| f.is_finite()))
                .collect()
        })
        .unwrap_or_default()
}

fn parse_stock_metrics(r: &serde_json::Value) -> Option<(String, StockMetrics)> {
    let symbol = opt_str(r, "symbol").trim().to_ascii_uppercase();
    if symbol.is_empty() {
        return None;
    }
    if r.get("net_pct").is_none() && r.get("net_pts").is_none() {
        return None;
    }
    let pf_pct = opt_f64(r, "pf_pct").or_else(|| opt_f64(r, "profit_factor"));
    let pf_pts = opt_f64(r, "pf_pts");
    let pf_r = opt_f64(r, "pf_r");
    let has_r = r.get("has_r").and_then(|v| v.as_bool()).unwrap_or(false);
    let sm = StockMetrics {
        direction: opt_str(r, "direction").to_ascii_uppercase(),
        wins: opt_i64(r, "winning_trades").unwrap_or(0) as i32,
        losses: opt_i64(r, "losing_trades").unwrap_or(0) as i32,
        total_trades: opt_i64(r, "total_trades").unwrap_or(0) as i32,
        win_rate: opt_f64(r, "win_rate"),
        curr_ls: opt_i64(r, "curr_ls").unwrap_or(0) as i32,
        max_ls: opt_i64(r, "max_ls").unwrap_or(0) as i32,
        active_days: opt_i64(r, "active_days").unwrap_or(0) as i32,
        no_trade_days: opt_i64(r, "no_trade_days").unwrap_or(0) as i32,
        total_tested_days: opt_i64(r, "total_tested_days").unwrap_or(0) as i32,
        sharpe_ratio: opt_f64(r, "sharpe_ratio"),
        has_r,
        pct: UnitMetrics {
            net: opt_f64(r, "net_pct").or_else(|| opt_f64(r, "return_pct")),
            gross_profit: opt_f64(r, "gross_profit_pct").unwrap_or(0.0),
            gross_loss: opt_f64(r, "gross_loss_pct").unwrap_or(0.0),
            profit_factor: pf_pct,
            exp_per_trade: opt_f64(r, "exp_pct"),
            max_dd: opt_f64(r, "max_dd_pct_norm")
                .or_else(|| opt_f64(r, "max_drawdown_pct"))
                .map(|v| v.clamp(0.0, 100.0)),
            equity: parse_f64_vec(r, "equity_pct"),
        },
        pts: UnitMetrics {
            net: opt_f64(r, "net_pts"),
            gross_profit: opt_f64(r, "gross_profit_pts").unwrap_or(0.0),
            gross_loss: opt_f64(r, "gross_loss_pts").unwrap_or(0.0),
            profit_factor: pf_pts,
            exp_per_trade: opt_f64(r, "exp_pts"),
            max_dd: opt_f64(r, "max_dd_pts").map(|v| v.max(0.0)),
            equity: parse_f64_vec(r, "equity_pts"),
        },
        r: UnitMetrics {
            net: has_r.then(|| opt_f64(r, "net_r")).flatten(),
            gross_profit: if has_r {
                opt_f64(r, "gross_profit_r").unwrap_or(0.0)
            } else {
                0.0
            },
            gross_loss: if has_r {
                opt_f64(r, "gross_loss_r").unwrap_or(0.0)
            } else {
                0.0
            },
            profit_factor: if has_r { pf_r } else { None },
            exp_per_trade: has_r.then(|| opt_f64(r, "exp_r")).flatten(),
            max_dd: has_r
                .then(|| opt_f64(r, "max_dd_r"))
                .flatten()
                .map(|v| v.max(0.0)),
            equity: if has_r {
                parse_f64_vec(r, "equity_r")
            } else {
                Vec::new()
            },
        },
    };
    Some((symbol, sm))
}

/// legacy `_fill_row` formats (table missing glyph is the em-dash here).
fn parse_rank_row(r: &serde_json::Value) -> RankRow {
    let net = opt_f64(r, "net_profit");
    let ret = opt_f64(r, "return_pct");
    let pf = opt_f64(r, "profit_factor");
    let dd = opt_f64(r, "max_drawdown_pct");
    let sharpe = opt_f64(r, "sharpe_ratio");
    let win = opt_f64(r, "win_rate");
    RankRow {
        rank: opt_i64(r, "rank")
            .map(|v| v.to_string())
            .unwrap_or_else(|| "—".to_string()),
        symbol: opt_str(r, "symbol"),
        pnl: match net {
            None => "—".to_string(),
            Some(v) => fmt_signed_inr(v),
        },
        ret: match ret {
            None => "—".to_string(),
            Some(v) => format!("{v:+.2}%"),
        },
        trades: opt_i64(r, "total_trades")
            .map(|v| v.to_string())
            .unwrap_or_else(|| "—".to_string()),
        win: match win {
            None => "—".to_string(),
            Some(v) => format!("{v:.1}%"),
        },
        pf: match pf {
            None => "—".to_string(),
            Some(v) => format!("{v:.2}"),
        },
        dd: match dd {
            None => "—".to_string(),
            Some(v) => format!("-{v:.2}%"),
        },
        sharpe: match sharpe {
            None => "—".to_string(),
            Some(v) => format!("{v:.2}"),
        },
        pnl_tone: semantic_tone(net),
        pf_tone: match pf {
            None => Tone::Muted,
            Some(v) if v > 1.0 => Tone::Positive,
            Some(_) => Tone::Negative,
        },
        unranked: r.get("status").and_then(|v| v.as_str()) != Some("ranked"),
        sort: [
            net.unwrap_or(f64::NAN),
            ret.unwrap_or(f64::NAN),
            opt_f64(r, "total_trades").unwrap_or(f64::NAN),
            win.unwrap_or(f64::NAN),
            pf.unwrap_or(f64::NAN),
            dd.unwrap_or(f64::NAN),
            sharpe.unwrap_or(f64::NAN),
        ],
    }
}

/// legacy `_format_row` formats (11 blotter columns, verbatim order).
fn parse_trade_row(i: usize, t: &serde_json::Value) -> TradeRow {
    let pnl = opt_f64(t, "pnl");
    TradeRow {
        no: (i + 1).to_string(),
        abs_index: i as i32,
        symbol: opt_str(t, "symbol"),
        side: opt_str(t, "side"),
        entry: short_ts(t, "entry_time"),
        entry_px: match opt_f64(t, "entry_px") {
            Some(v) => format!("{v:.2}"),
            None => "--".to_string(),
        },
        exit: short_ts(t, "exit_time"),
        exit_px: match opt_f64(t, "exit_px") {
            Some(v) => format!("{v:.2}"),
            None => "--".to_string(),
        },
        pnl: match pnl {
            Some(v) => western_signed2(v),
            None => "--".to_string(),
        },
        r: match opt_f64(t, "r_multiple") {
            Some(v) => format!("{v:.2}"),
            None => "--".to_string(),
        },
        bars: opt_i64(t, "bars")
            .map(|v| v.to_string())
            .unwrap_or_else(|| "--".to_string()),
        reason: opt_str(t, "reason"),
        // legacy colours by the engine's own `winning` flag (pnl > 0).
        pnl_tone: if t.get("winning").and_then(|v| v.as_bool()).unwrap_or(false) {
            Tone::Positive
        } else {
            Tone::Negative
        },
        selected: false,
        sort: [
            iso_minutes(opt_str(t, "entry_time")),
            pnl.unwrap_or(f64::NAN),
            opt_f64(t, "r_multiple").unwrap_or(f64::NAN),
            opt_i64(t, "bars").map(|v| v as f64).unwrap_or(f64::NAN),
        ],
    }
}

/// Minutes since the epoch for an ISO timestamp ("2026-01-02T09:15:00"), or
/// NaN when absent/unparseable. The blotter sorts by time numerically (NaN
/// sinks), never by comparing formatted strings.
///
/// The calendar is VALIDATED by reusing [`parse_iso_days`] and bounding the
/// clock fields. The previous version ran the day-of-era arithmetic on
/// whatever numbers it parsed, so "2026-13-45T99:99" silently produced a
/// plausible-looking (wrong) timestamp that sorted among real trades instead
/// of sinking to the bottom.
fn iso_minutes(iso: String) -> f64 {
    if iso.len() < 16 {
        return f64::NAN;
    }
    let bytes = iso.as_bytes();
    let num = |range: std::ops::Range<usize>| -> Option<i64> {
        std::str::from_utf8(&bytes[range.clone()])
            .ok()
            .and_then(|text| text.parse::<i64>().ok())
    };
    let (Some(hour), Some(minute)) = (num(11..13), num(14..16)) else {
        return f64::NAN;
    };
    // 24:00 is the legal ISO end-of-day; 24:01+ is not a time.
    if !(0..=24).contains(&hour) || !(0..=60).contains(&minute) {
        return f64::NAN;
    }
    // Same validator the calendar picker uses: rejects month > 12, day 0/32+,
    // day 30 of February and any other impossible civil date. `iso.get(..10)`
    // (not `&iso[..10]`) so a multi-byte boundary can never panic.
    let Some(days) = iso.get(..10).and_then(parse_iso_days) else {
        return f64::NAN;
    };
    (days * 24 * 60 + hour * 60 + minute) as f64
}

fn parse_curve(value: &serde_json::Value) -> Vec<(f64, f64)> {
    value
        .get("equity_curve")
        .and_then(|v| v.as_array())
        .map(|pts| {
            pts.iter()
                .filter_map(|p| {
                    let e = p.get("equity")?.as_f64()?;
                    let d = p.get("drawdown_pct")?.as_f64().unwrap_or(0.0);
                    Some((e, d))
                })
                .collect()
        })
        .unwrap_or_default()
}

fn block_to_results(block: &serde_json::Value) -> LabResults {
    let metrics = block
        .get("metrics")
        .cloned()
        .unwrap_or(serde_json::json!({}));
    let mut stock_metrics: HashMap<String, StockMetrics> = HashMap::new();
    let ranking = block
        .get("ranking")
        .and_then(|v| v.as_array())
        .map(|rows| {
            rows.iter()
                .map(|row| {
                    if let Some((sym, sm)) = parse_stock_metrics(row) {
                        stock_metrics.insert(sym, sm);
                    }
                    parse_rank_row(row)
                })
                .collect()
        })
        .unwrap_or_default();
    let mut forensic_meta: HashMap<i32, TradeForensicMeta> = HashMap::new();
    let trades: Vec<TradeRow> = block
        .get("trades")
        .and_then(|v| v.as_array())
        .map(|rows| {
            rows.iter()
                .enumerate()
                .map(|(i, t)| {
                    let row = parse_trade_row(i, t);
                    let mut levels: Vec<PriceLevel> = Vec::new();
                    if let Some(arr) = t.get("overlay_levels").and_then(|v| v.as_array()) {
                        for lv in arr {
                            if let Some(px) = opt_f64(lv, "price") {
                                if px.is_finite() && px > 0.0 {
                                    let label = opt_str(lv, "label");
                                    let role = opt_str(lv, "role");
                                    levels.push(PriceLevel {
                                        label: if label.is_empty() {
                                            "LEVEL".into()
                                        } else {
                                            label
                                        },
                                        price: px,
                                        role: if role.is_empty() {
                                            "level".into()
                                        } else {
                                            role
                                        },
                                    });
                                }
                            }
                        }
                    } else {
                        for (field, label, role) in [
                            ("stop_loss", "SL", "sl"),
                            ("stop_price", "SL", "sl"),
                            ("sl", "SL", "sl"),
                            ("target", "TARGET", "target"),
                            ("target_price", "TARGET", "target"),
                            ("ref_high", "REF HIGH", "ref"),
                            ("ref_low", "REF LOW", "ref"),
                        ] {
                            if let Some(px) = opt_f64(t, field) {
                                if px.is_finite()
                                    && px > 0.0
                                    && !levels.iter().any(|l| l.label == label)
                                {
                                    levels.push(PriceLevel {
                                        label: label.into(),
                                        price: px,
                                        role: role.into(),
                                    });
                                }
                            }
                        }
                    }
                    forensic_meta.insert(
                        row.abs_index,
                        TradeForensicMeta {
                            entry_ts: opt_str(t, "entry_time"),
                            exit_ts: opt_str(t, "exit_time"),
                            entry_px: opt_f64(t, "entry_px"),
                            exit_px: opt_f64(t, "exit_px"),
                            pnl: opt_f64(t, "pnl"),
                            r_multiple: opt_f64(t, "r_multiple"),
                            bars_held: opt_i64(t, "bars").map(|v| v as i32),
                            qty: opt_f64(t, "qty").or_else(|| opt_f64(t, "quantity")),
                            overlay_levels: levels,
                        },
                    );
                    row
                })
                .collect()
        })
        .unwrap_or_default();
    let equity = parse_curve(block);
    let dd_points: Vec<(f64, f64)> = equity.iter().map(|(_, d)| (0.0, *d)).collect();
    let risk_notes: Vec<String> = block
        .get("risk_notes")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|n| n.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    // parse_curve yields (equity, drawdown) pairs; normalized_series reads
    // the SECOND component as the plotted value, so the equity call must
    // pass (index, equity) pairs — passing the raw pairs plotted the
    // drawdown shape as "equity" (and labelled it in ₹).
    let eq_points: Vec<(f64, f64)> = equity.iter().map(|(e, _)| (0.0, *e)).collect();
    let (equity_pts, equity_y) = normalized_series(&eq_points, false);
    let equity_raw: Vec<f64> = equity
        .iter()
        .map(|(e, _)| *e)
        .filter(|v| v.is_finite())
        .collect();
    let (dd_pts, drawdown_y) = normalized_series(&dd_points, true);
    LabResults {
        kpis: parse_kpis(&metrics),
        net_pnl: opt_f64(&metrics, "net_profit"),
        max_drawdown_pct: opt_f64(&metrics, "max_drawdown_pct"),
        ranking,
        trades,
        equity: equity_pts,
        drawdown: dd_pts,
        equity_y,
        drawdown_y,
        equity_raw,
        risk_notes,
        forensic_meta,
        stock_metrics,
    }
}

/// Joint min/max normalization for the dual BUY/SELL overlay (shared scale,
/// like the legacy dual view) — returns (buy, sell) view points.
fn joint_normalized(buy: &[(f64, f64)], sell: &[(f64, f64)]) -> (Vec<(f32, f32)>, Vec<(f32, f32)>) {
    let all: Vec<f64> = buy
        .iter()
        .map(|(e, _)| *e)
        .chain(sell.iter().map(|(e, _)| *e))
        .collect();
    if all.len() < 2 {
        return (Vec::new(), Vec::new());
    }
    let min = all.iter().cloned().fold(f64::INFINITY, f64::min);
    let max = all.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
    let span = (max - min).max(1e-9);
    let one = |pts: &[(f64, f64)]| {
        if pts.len() < 2 {
            return Vec::new();
        }
        let n = pts.len() - 1;
        pts.iter()
            .enumerate()
            .map(|(i, (e, _))| (i as f32 / n as f32, ((e - min) / span) as f32))
            .collect()
    };
    (one(buy), one(sell))
}

/// The submitted run's starting capital as echoed by a workspace
/// snapshot: `cfg_edit.capital` (numeric) first, then `config.capital`
/// (formatted "₹10,000"). `None` when the snapshot carries neither —
/// callers keep whatever capital they already froze.
fn snapshot_run_capital(value: &serde_json::Value) -> Option<f64> {
    if let Some(v) = value
        .get("cfg_edit")
        .and_then(|c| c.get("capital"))
        .and_then(|v| v.as_f64())
        .filter(|v| v.is_finite())
    {
        return Some(v);
    }
    value
        .get("config")
        .map(|c| capital_number(&opt_str(c, "capital")))
        .and_then(|v| v)
        .filter(|v| v.is_finite())
}

fn parse_capital(value: &serde_json::Value) -> String {
    match value.get("capital") {
        Some(v) if v.is_i64() || v.is_u64() => v.to_string(),
        Some(v) => v.as_f64().map_or_else(String::new, |amount| {
            if amount.fract() == 0.0 && amount.abs() < 1e15 {
                format!("{}", amount as i64)
            } else {
                format!("{amount}")
            }
        }),
        None => String::new(),
    }
}

/// Finish the bridge pass: main results plus every parity echo (editor,
/// editable config, ranking controls, drill-down, compare sides, selection,
/// run label, chart captions). All defensive — absence stays absence.
fn apply_parity_keys(state: &mut LabState, value: &serde_json::Value) {
    if let Some(results) = value.get("results") {
        if results.is_null() {
            // Select snapshots carry results:null by design. Restore the
            // SELECTED strategy's own cached results when their fingerprint
            // still matches the locked config — never wipe them, and never
            // keep another strategy's (cache is name-keyed, fingerprint-
            // checked). A mismatch clears honestly to READY slots.
            let current_key = state.run_key();
            let selected_name = state
                .selected_strategy()
                .map(|s| s.name.clone())
                .unwrap_or_default();
            let restored = state
                .strategy_cache
                .get(&selected_name)
                .filter(|c| !c.fingerprint.is_empty() && c.fingerprint == current_key)
                .map(|c| (c.results.clone(), c.run_capital));
            match restored {
                Some((cached_results, cached_capital)) => {
                    state.results = cached_results;
                    state.run_capital = cached_capital;
                    state.results_fingerprint = Some(current_key);
                    state.run = RunState::Complete;
                    state.outdated = false;
                    state.rebuild_rank_view();
                    state.rebuild_trade_view();
                }
                None => {
                    state.results = None;
                    state.results_fingerprint = None;
                }
            }
        } else if results.is_object() {
            // Freeze THIS run's starting capital from the snapshot's own
            // config echo (the submitted run's capital), never the draft:
            // restored/completed runs landing through the snapshot path
            // previously left run_capital unset, blanking Starting/Ending.
            if let Some(capital) = snapshot_run_capital(value) {
                state.run_capital = Some(capital);
            }
            state.results = Some(block_to_results(results));
            state.results_fingerprint = Some(state.run_key());
            // A results block present in a snapshot IS a completed run's
            // data (fresh or restored): Ready/active states (including a race
            // where Cancel landed after backend completion) must promote to
            // Complete and retire live progress so valid results are never lost.
            if matches!(
                state.run,
                RunState::Starting
                    | RunState::Running
                    | RunState::Finalizing
                    | RunState::Cancelling
                    | RunState::Ready
            ) {
                state.run = RunState::Complete;
                state.terminal_run_id = state.terminal_run_id.max(state.active_run_id);
                state.clear_progress();
            }
            // New data invalidates the index layer: rebuild it here (once per
            // snapshot), never in the frame path.
            state.rebuild_rank_view();
            // Same for the trade blotter: the new trade list invalidates its
            // index layer once, here.
            state.rebuild_trade_view();
        }
    }
    // Editor buffer: the backend ALWAYS ships the selected strategy's code
    // now, so a present `code` key is authoritative (adopt + record owner);
    // an ABSENT key (legacy poll shapes) keeps the local buffer. This kills
    // the cross-contamination where an omitted code left the PREVIOUS
    // strategy's source in the editor under the new name.
    if value.get("code").is_some() {
        let code = opt_str(value, "code");
        state.code = code.clone();
        state.synced_code = code;
        state.code_owner = state.selected_strategy().map(|s| s.name.clone());
    }
    if let Some(params) = value.get("params").and_then(|v| v.as_array()) {
        // The producer ships values as STRINGS (describe_strategy:
        // `"value": str(spec.default)`, carried echoes `str(float(..))`),
        // so a number-only formatter silently blanks every parameter.
        // Strings pass through verbatim (trimmed); numbers keep the
        // legacy formatting. Zero is a value, never "missing".
        let fmt_num = |v: Option<&serde_json::Value>| -> String {
            match v {
                Some(v) if v.is_i64() || v.is_u64() => v.to_string(),
                Some(v) if v.is_string() => v.as_str().unwrap_or_default().trim().to_string(),
                Some(v) => v.as_f64().map_or_else(String::new, |n| format!("{n}")),
                None => String::new(),
            }
        };
        state.params = params
            .iter()
            .map(|p| ParamItem {
                key: opt_str(p, "key"),
                label: opt_str(p, "label"),
                value: fmt_num(p.get("value")),
                minimum: fmt_num(p.get("minimum")),
                maximum: fmt_num(p.get("maximum")),
                decimals: p.get("decimals").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
            })
            .filter(|p| !p.key.is_empty())
            .collect();
    }
    if let Some(cfg) = value.get("cfg_edit") {
        // A workspace echo only carries the symbols the backend was told
        // about, and the bridge only re-sends them on a strategy SELECT.
        // Adopting an EMPTY universe echo would wipe a selection the user
        // just made (queued `symbols:` is not applied backend-side yet), and
        // the next RUN would then gather no symbols at all — a failed run
        // with an empty ranking table. Explicit clears already land locally,
        // so an empty echo is absence, not truth.
        let echoed_csv = opt_str(cfg, "universe_csv");
        if !echoed_csv.trim().is_empty() {
            state.cfg_universe_csv = echoed_csv;
            state.cfg_universe_count = count_symbols(&state.cfg_universe_csv);
        }
        // Partial `cfg_edit` error/cancel payloads carry only `config_error`:
        // absent `timeframes`/`timeframe` must NOT wipe the user's selected
        // timeframe and disable Retry (`run_enabled = false`).
        if let Some(tfs) = cfg.get("timeframes").and_then(|v| v.as_array()) {
            state.timeframes = tfs
                .iter()
                .filter_map(|t| t.as_str().map(str::to_string))
                .collect();
        }
        if cfg.get("timeframes").is_some() || cfg.get("timeframe").is_some() {
            let current = opt_str(cfg, "timeframe");
            // A missing entry inside an echoed ladder disables the control (-1) —
            // it never auto-selects timeframes[0].
            state.timeframe_index = state
                .timeframes
                .iter()
                .position(|t| *t == current)
                .map(|i| i as i32)
                .unwrap_or(-1);
        }
        // Socket lock for editable echoes too: empty never overwrites.
        let dates_start = opt_str(cfg, "dates_start");
        if !dates_start.trim().is_empty() {
            state.cfg_dates_start = dates_start;
        }
        let dates_end = opt_str(cfg, "dates_end");
        if !dates_end.trim().is_empty() {
            state.cfg_dates_end = dates_end;
        }
        if cfg.get("capital").is_some() {
            state.cfg_capital = parse_capital(cfg);
        }
        state.config_error = {
            let scoped = opt_str(cfg, "config_error");
            if !scoped.trim().is_empty() {
                scoped
            } else {
                let top = opt_str(value, "config_error");
                if !top.trim().is_empty() {
                    top
                } else {
                    opt_str(value, "error")
                }
            }
        };
    }
    // Real store history bounds (union + strict common overlap across all
    // selected symbols with valid bars). Calendar navigation and `MAX` use
    // union bounds so newer IPO stocks never discard older stocks' history.
    if let Some(bounds) = value.get("data_bounds") {
        apply_date_bounds(state, bounds);
    }
    if let Some(rankby) = value.get("rankby") {
        state.rankby_labels = rankby
            .get("labels")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|t| t.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        state.rankby_current = rankby.get("current").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
        state.rank_search = opt_str(rankby, "search");
        state.rank_desc = rankby.get("desc").and_then(|v| v.as_bool()).unwrap_or(true);
    }
    state.detail = value.get("detail").and_then(|d| {
        if d.is_null() {
            return None;
        }
        let raw: Vec<f64> = d
            .get("equity")
            .and_then(|v| v.as_array())
            .map(|arr| arr.iter().filter_map(|n| n.as_f64()).collect())
            .unwrap_or_default();
        let pairs: Vec<(f64, f64)> = raw
            .iter()
            .enumerate()
            .map(|(i, v)| (i as f64, *v))
            .collect();
        Some(DetailView {
            symbol: opt_str(d, "symbol"),
            title: opt_str(d, "title"),
            stats: opt_str(d, "stats"),
            caption: opt_str(d, "caption"),
            metrics: d
                .get("metrics")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .map(|m| DetailMetric {
                            label: opt_str(m, "label"),
                            value: opt_str(m, "value"),
                        })
                        .collect()
                })
                .unwrap_or_default(),
            equity: normalized_series(&pairs, false).0,
        })
    });
    // Single-side results for the COMPARE matrix/board/curves.
    let buy_raw = value.get("buy").filter(|v| !v.is_null());
    let sell_raw = value.get("sell").filter(|v| !v.is_null());
    state.results_buy = buy_raw.map(block_to_results);
    state.results_sell = sell_raw.map(block_to_results);
    state.compare = value.get("compare").and_then(|c| {
        if c.is_null() {
            return None;
        }
        let verdict = opt_str(c, "banner_verdict");
        let tone = if verdict == "BUY / LONG" {
            4
        } else if verdict == "SELL / SHORT" {
            3
        } else {
            0
        };
        let buy_curve = buy_raw.map(parse_curve).unwrap_or_default();
        let sell_curve = sell_raw.map(parse_curve).unwrap_or_default();
        let (equity_buy, equity_sell) = joint_normalized(&buy_curve, &sell_curve);
        // Drawdown dual on the same inverted-absolute shape as the single
        // drawdown chart, joint-scaled for comparison.
        let dd_shape = |curve: &[(f64, f64)]| {
            curve
                .iter()
                .map(|(_, d)| (0.0, -d.abs()))
                .collect::<Vec<(f64, f64)>>()
        };
        let (drawdown_buy, drawdown_sell) =
            joint_normalized(&dd_shape(&buy_curve), &dd_shape(&sell_curve));
        Some(CompareView {
            banner_verdict: verdict,
            banner_reason: opt_str(c, "banner_reason"),
            banner_tone: tone,
            trade_summary: opt_str(c, "trade_summary"),
            stale_notice: opt_str(c, "stale_notice"),
            board_scope: opt_str(c, "board_scope"),
            board_leader: opt_str(c, "board_leader"),
            matrix: c
                .get("matrix")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .map(|m| MatrixRow {
                            key: opt_str(m, "key"),
                            buy: opt_str(m, "buy"),
                            sell: opt_str(m, "sell"),
                            winner: match m.get("winner").and_then(|v| v.as_str()) {
                                Some("buy") => 1,
                                Some("sell") => 2,
                                _ => 0,
                            },
                        })
                        .collect()
                })
                .unwrap_or_default(),
            board: c
                .get("board_rows")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .map(|row| BoardRow {
                            label: opt_str(row, "label"),
                            kind: opt_str(row, "kind"),
                            higher: row.get("higher").and_then(|v| v.as_bool()),
                            cells: row
                                .get("values")
                                .and_then(|v| v.as_array())
                                .map(|cells| {
                                    cells
                                        .iter()
                                        .map(|cell| BoardCell {
                                            symbol: opt_str(cell, "symbol"),
                                            value: cell.get("value").and_then(|v| v.as_f64()),
                                        })
                                        .collect()
                                })
                                .unwrap_or_default(),
                        })
                        .collect()
                })
                .unwrap_or_default(),
            board_symbols: c
                .get("board_rows")
                .and_then(|v| v.as_array())
                .and_then(|arr| arr.first())
                .and_then(|row| row.get("values"))
                .and_then(|v| v.as_array())
                .map(|cells| cells.iter().map(|cell| opt_str(cell, "symbol")).collect())
                .unwrap_or_default(),
            board_trades: Vec::new(),
            ranking: c
                .get("ranking")
                .and_then(|v| v.as_array())
                .map(|rows| rows.iter().map(parse_rank_row).collect())
                .unwrap_or_default(),
            equity_buy,
            equity_sell,
            drawdown_buy,
            drawdown_sell,
        })
    });
    state.selected_trade = opt_i64(value, "selected_trade").unwrap_or(-1) as i32;
    if let Some(filter) = value.get("trade_filter") {
        state.trade_needle = opt_str(filter, "needle");
        state.trade_symbol = opt_str(filter, "symbol");
        state.trade_filters_active = filter
            .get("active")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
    }
    state.run_label = opt_str(value, "run_label");
    state.equity_summary = opt_str(value, "equity_summary");
    state.drawdown_summary = opt_str(value, "drawdown_summary");
    // Backend compile answer for the queued `compile:` action, when the
    // bridge carries one: {"compile": {"ok": true}} or
    // {"compile": {"error": "message"}}. Resolved against the pending
    // revision only — a late answer for an edited buffer is dropped.
    if let Some(outcome) = value.get("compile") {
        if let Some(message) = outcome.get("error").and_then(|v| v.as_str()) {
            state.resolve_compile(Some(message.to_string()));
        } else if outcome.get("ok").and_then(|v| v.as_bool()) == Some(true) {
            state.resolve_compile(None);
        }
    }
    if let Some(universe) = value.get("universe") {
        state.universe_symbols = universe
            .get("symbols")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|s| s.as_str().map(str::to_string))
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        // Shared snapshots always contain selected, including an intentional
        // empty selection. Preserve compatibility only when the field is absent.
        let echoed_selected: Vec<String> = universe
            .get("selected")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|s| s.as_str().map(str::to_string))
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        let has_echo = universe
            .get("selected")
            .and_then(|v| v.as_array())
            .is_some();
        // While an Apply is in flight a polled snapshot may still describe the
        // OLD selection. Keep the acknowledged state until the ACK arrives;
        // overwriting here is what made an unacknowledged draft look applied.
        if has_echo && !state.universe_apply_pending {
            // The FIRST echo is adoption, not an external change: the local
            // selection starts empty, so any persisted backend selection
            // would otherwise raise a false stale notice on every cold
            // start and freeze RUN until a manual re-Apply. Only an echo
            // that differs from an already adopted/acknowledged selection
            // is a real change the operator must review.
            if !state.universe_adopted
                || !universes_differ(&echoed_selected, &state.universe_selected)
            {
                state.universe_stale_notice.clear();
            } else {
                state.universe_stale_notice =
                    "Selection changed. Review and apply it again.".into();
            }
            state.universe_adopted = true;
            state.universe_selected = echoed_selected;
            state.cfg_universe_csv = state.universe_selected.join(",");
            state.cfg_universe_count = count_symbols(&state.cfg_universe_csv);
        }
        state.universe_revision = universe
            .get("revision")
            .and_then(|v| v.as_u64())
            .unwrap_or(state.universe_revision);
        state.universe_read_only = universe
            .get("read_only")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
            || universe
                .get("stale")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
        // Draft tracks the applied echo while the panel is closed, so the
        // selector always opens on the truth (never stale).
        if !state.sym_open && !state.universe_apply_pending {
            state.sym_draft = state.universe_selected.clone();
        }
    }
    apply_saved_universe_json(state, value);
    // Socket cache stays fresh for the selected strategy after every
    // snapshot (results/params/code echoes all landed above).
    state.stash_into_cache();
}

/// Adopt the selected strategy's PERSISTED stock universe from the snapshot.
///
/// Authority: the backend's `saved_universe` block (per strategy, from the
/// universe store). A missing or unreadable block clears the row to a truthful
/// state rather than keeping the previous strategy's chips; an explicit empty
/// universe is a real state, never treated as "absence" like the run echo.
fn apply_saved_universe_json(state: &mut LabState, value: &serde_json::Value) {
    let Some(saved) = value.get("saved_universe") else {
        state.saved_universe_symbols.clear();
        state.saved_universe_status = SavedUniverseStatus::Missing;
        state.saved_universe_error.clear();
        return;
    };
    let symbols: Vec<String> = saved
        .get("symbols")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|s| s.as_str().map(str::to_string))
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    state.saved_universe_status = match saved.get("state").and_then(|v| v.as_str()) {
        Some("ok") => SavedUniverseStatus::Ok,
        Some("empty") => SavedUniverseStatus::Empty,
        Some("error") => SavedUniverseStatus::Error,
        _ => SavedUniverseStatus::Missing,
    };
    state.saved_universe_error = saved
        .get("error")
        .and_then(|v| v.as_str())
        .unwrap_or_default()
        .to_string();
    let was_dirty = state.is_universe_dirty();
    state.saved_universe_symbols = symbols;
    if state.universe_state != UniverseSaveState::Pending && !was_dirty {
        if value.get("universe").is_none() {
            state.universe_adopted = true;
            state.universe_selected = state.saved_universe_symbols.clone();
            state.cfg_universe_csv = state.universe_selected.join(",");
            state.cfg_universe_count = state.universe_selected.len();
        }
        if !state.sym_open
            && !state.universe_apply_pending
            && state.universe_stale_notice.is_empty()
        {
            state.sym_draft = state.universe_selected.clone();
        }
    }
}
