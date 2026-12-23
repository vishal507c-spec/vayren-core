//! Market native view-model — pure, headless-testable UI state
//! (AI_ENTRY.md §1: Rust owns view-model + interaction state; Slint renders
//! bound properties only).
//!
//! This module mirrors the ORIGINAL legacy Market surface exactly: the watchlist
//! panel (switch/add/remove/reset/filter/sort), the timeframe row with the
//! canonical visible order + overflow dropdown, the INDICATORS popup
//! (search · categories · strategies), the floating indicator visibility bar,
//! the candle chart viewport (wheel zoom at cursor, horizontal-wheel pan,
//! drag pan, price-strip scale + double-click reset, follow-latest, the same
//! density/anchor constants as `CandleChartWidget`), the snapped crosshair
//! with price/time/volume tags, the permanent OHLC header, strategy plot
//! series and trade markers from the real overlay state, and the trade
//! context strip. It never computes financial truth and never invents
//! market data: bars, quotes, series and trades arrive from the backend
//! bridge; everything else is display formatting or presentation transforms
//! of real bars (viewport normalization — the LiveCandle precedent).

use crate::lab::Tone;
use crate::market_download::{self as mdownload, DownloadAction, DownloadState, DownloadView};

/// One backend OHLCV bar (mirrors `market.models.bar.Bar` fields used here).
#[derive(Debug, Clone, PartialEq)]
pub struct MarketBar {
    pub time: String,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
}

/// One stage in the 5-stage live candle failure/recovery map (Tick -> Buffer -> Sync -> DB -> Chart).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct RecoveryStageRow {
    pub name: String,
    pub owner: String,
    pub status: String,
    pub tone: i32,
    pub detail: String,
}

/// Consolidated recovery, capacity, and gap health telemetry for MARKET.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct RecoveryHealthState {
    pub panel_open: bool,
    pub loading: bool,
    pub overall_state: String,
    pub overall_tone: i32,
    pub complete: bool,
    pub storage_blocked: bool,
    pub symbol: String,
    pub last_received_tick: String,
    pub last_buffered_candle: String,
    pub last_locally_verified_candle: String,
    pub last_successful_sync_at: String,
    pub oldest_unacked_candle: String,
    pub ec2_buffer_usage: String,
    pub ec2_disk_reserve: String,
    pub fyers_lookback_label: String,
    pub pending_gaps_summary: String,
    pub recoverable_period: String,
    pub unrecoverable_period: String,
    pub alert_message: String,
    pub action_note: String,
    pub collector_selection_active: bool,
    pub api_day_used: i32,
    pub api_day_limit: i32,
    pub api_remaining: i32,
    pub ec2_collector_state: String,
    pub collection_stocks: i32,
    pub next_retry_seconds: i32,
    pub stages: Vec<RecoveryStageRow>,
}

pub const ALL_SYMBOLS_WATCHLIST: &str = "All Symbols";

pub fn normalize_watchlist_name(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.eq_ignore_ascii_case("All Stocks")
        || trimmed.eq_ignore_ascii_case(ALL_SYMBOLS_WATCHLIST)
    {
        ALL_SYMBOLS_WATCHLIST.to_string()
    } else {
        trimmed.to_string()
    }
}

pub fn normalize_watch_symbol(raw: &str) -> String {
    let mut text = raw.trim().to_ascii_uppercase();
    if let Some((_, rhs)) = text.rsplit_once(':') {
        text = rhs.trim().to_string();
    }
    if let Some(stripped) = text.strip_suffix("-EQ") {
        text = stripped.to_string();
    }
    text
}

/// One watchlist row: identity, optional quote (absent = `N/A`), and local trend closes.
#[derive(Debug, Clone, PartialEq)]
pub struct WatchEntry {
    pub symbol: String,
    pub price: Option<f64>,
    pub change_pct: Option<f64>,
    pub trend: Vec<f64>,
}

/// Read-only configured stock universe for a strategy (for "From strategy" popup).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StrategyWatchlist {
    pub name: String,
    pub symbols: Vec<String>,
}

/// A dynamically ADDED indicator (floating visibility bar row). Mirrors the
/// legacy `indicator_visibility` dict: only added names appear; each has a
/// visible flag (crossed eye hides rendering, name stays).
#[derive(Debug, Clone, PartialEq)]
pub struct IndicatorEntry {
    /// Canonical backend strategy/indicator id (empty until the first
    /// authoritative snapshot confirms an optimistic add).
    pub id: String,
    pub name: String,
    pub visible: bool,
    /// Deterministic display order from the backend's authoritative rows.
    pub order: i32,
    /// False = saved id could not be resolved; the row stays visible so the
    /// user can inspect/remove it without losing the rest of the chart.
    pub available: bool,
    pub error: String,
}

/// One editable indicator parameter as the native settings panel renders it.
/// Values come from the backend's parameter specs (merged with the indicator's
/// stored overrides); the panel edits a local buffer and commits on SAVE.
#[derive(Debug, Clone, PartialEq)]
pub struct SettingsRow {
    pub key: String,
    pub label: String,
    pub value: f64,
    pub min: f64,
    pub max: f64,
    pub step: f64,
    pub decimals: i32,
}

/// One plotted strategy series (owner-aware, mirrors `PlotOverlay._series`:
/// `(owner, title) -> {bar_index: value}`). Gaps break the line.
#[derive(Debug, Clone, PartialEq)]
pub struct PlotSeries {
    pub owner: String,
    pub title: String,
    pub points: Vec<(usize, f64)>,
    /// Ray extension (legacy `_parse_extend` vocabulary): "" none, "session"
    /// (also "right"/"extend"/"horizontal") = horizontal rays.
    pub extend: String,
    /// Ray cap in bars (-1 = unbounded session ray).
    pub cap: i32,
}

/// One trade marker from the real overlay result (`TradeOverlay._trades`).
/// Positions are tail-relative chart slots resolved backend-side through
/// chart timestamps (replay indices are window-relative and must never
/// index chart bars); -1 = not placeable and never renders. Covered flags
/// evaluate backend-side in replay basis — the exact legacy rule.
#[derive(Debug, Clone, PartialEq)]
pub struct TradeMarker {
    pub side: String,
    pub entry_price: f64,
    pub exit_price: f64,
    pub winning: bool,
    pub entry_pos: i32,
    pub exit_pos: i32,
    pub entry_covered: bool,
    pub exit_covered: bool,
    pub exit_reason: String,
}

/// Focused single-trade detail (`TradeOverlay.focused_trade`).
#[derive(Debug, Clone, PartialEq)]
pub struct FocusedTrade {
    pub side: String,
    pub entry_pos: i32,
    pub exit_pos: i32,
    pub entry_price: f64,
    pub exit_price: f64,
    pub winning: bool,
}

/// One strategy-owned marker visual (PlotOverlay store MARKER/LABEL).
#[derive(Debug, Clone, PartialEq)]
pub struct StrategyMarker {
    /// Tail-relative bar (-1 never renders).
    pub bar: i32,
    pub price: f64,
    /// UP_ARROW/DOWN_ARROW/CIRCLE/CIRCLE_X/SQUARE/DIAMOND/TRIANGLE_UP/
    /// TRIANGLE_DOWN/TRIANGLE_BLUE/DOT (LABEL arrives as DOT).
    pub kind: String,
    pub text: String,
    /// Render layer for the painter's deterministic color rotation.
    pub layer: i32,
    /// Position in the bridge query order (same rotation input).
    pub order: i32,
    /// Structured plot semantics from the strategy plot API
    /// (`semantic_style`, e.g. "entry_buy"/"exit_eod"/"invalidation");
    /// "" for legacy producers without semantics. Presentation resolves
    /// through this first — never through strategy/symbol/text identity.
    pub semantic: String,
}

/// One OPEN LIVE position row (read-only chart visualization).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LivePositionRow {
    pub symbol: String,
    /// Signed broker quantity (negative = short).
    pub quantity: f64,
    pub avg_price: f64,
}

/// One broker-confirmed (or unconfirmed) protective stop row.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LiveProtectiveRow {
    pub symbol: String,
    pub quantity: f64,
    pub trigger_price: f64,
    /// Execution state ("WORKING" = confirmed at the venue).
    pub state: String,
    /// True only when the venue confirmed the working order.
    pub confirmed: bool,
}

/// One remaining pending entry order row (never the protective SL).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LiveOrderRow {
    pub order_id: String,
    pub symbol: String,
    pub side: String,
    pub order_type: String,
    /// Remaining (unfilled) pending quantity.
    pub quantity: f64,
    /// Limit price, or trigger price for SL-M/stop orders.
    pub price: f64,
    pub state: String,
}

/// Authoritative historical backtest performance of the selected strategy
/// (the strategy's own trade records over the loaded chart history).
/// This is NEVER live P&L, live positions or broker order history.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StrategyPerformance {
    pub name: String,
    /// BUY / SELL / BOTH ("" unknown).
    pub direction: String,
    /// Sum of winning trade points (>= 0).
    pub profit: f64,
    /// Sum of losing trade points (<= 0).
    pub loss: f64,
    pub wins: i32,
    pub losses: i32,
    /// 0..100.
    pub win_pct: f64,
    /// Gross profit / |gross loss|; None (NaN) = undefined (no losses).
    pub profit_factor: Option<f64>,
    /// Average point P&L per closed trade.
    pub expectancy: f64,
    pub current_losing_streak: i32,
    pub max_losing_streak: i32,
    /// Distinct days covered by the strategy's retained results.
    pub days: i32,
    pub no_trade_days: i32,
    /// Distinct trading dates actually evaluated by the backtest run
    /// (traded, no-trade and invalidated days across the full history).
    pub total_tested_days: i32,
    pub closed_trades: i32,
    pub status: String,
}

/// One strategy-owned ray (REF HIGH/LOW style horizontals).
#[derive(Debug, Clone, PartialEq)]
pub struct StrategyRay {
    /// Tail-relative origin bar.
    pub start: i32,
    pub price: f64,
    /// Cap in bars (-1 = unbounded session ray).
    pub cap: i32,
    pub layer: i32,
    pub order: i32,
    /// Structured semantics ("reference_high"/"reference_low"/...);
    /// "" when the producer sent none (legacy rotation styling applies).
    pub semantic: String,
}

/// One strategy-owned finite line segment or zone edge (`LINE` / `ZONE`).
#[derive(Debug, Clone, PartialEq)]
pub struct StrategyLine {
    pub start_bar: i32,
    pub end_bar: i32,
    pub start_price: f64,
    pub end_price: f64,
    pub layer: i32,
    pub order: i32,
    pub color: i32,
    pub wide: bool,
    pub owner: String,
}

/// One strategy-owned text annotation (`TEXT` event kind).
#[derive(Debug, Clone, PartialEq)]
pub struct StrategyText {
    pub bar: i32,
    pub price: f64,
    pub text: String,
    pub layer: i32,
    pub order: i32,
    pub color: i32,
    pub owner: String,
}

/// Compact runtime status summary for active MARKET chart strategies.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StrategyStatus {
    pub visible: bool,
    pub strategy: String,
    pub strategy_id: String,
    pub symbol: String,
    pub timeframe: String,
    pub runtime_status: String,
    pub events_generated: i32,
    pub events_rendered: i32,
    pub last_event_time: String,
    pub last_error: String,
    pub data_status: String,
    pub message: String,
    pub tone: String,
    /// Restore lifecycle facts (RESTORING/READY/UNAVAILABLE/RESTORE_ERROR).
    pub restore_status: String,
    pub restored_count: i32,
    pub unavailable_count: i32,
    pub restore_message: String,
    pub last_restore_error: String,
    /// Plot revision/diff contract: unchanged output must not replace arrays.
    pub plot_revision: i64,
    pub plots_unchanged: bool,
}

/// legacy `_PLOT_COLORS` rotation as Slint color codes
/// (0 accent, 1 warn/amber, 2 pos, 3 neg, 4 blue, 5 purple, 6 orange).
fn plot_color_code(position: usize) -> i32 {
    [2, 3, 1, 4, 5, 2, 6][position % 7]
}

/// Store-record color: `_PLOT_COLORS[(layer // 10 + order) % 7]`.
fn store_color_code(layer: i32, order: i32) -> i32 {
    let position = (layer.div_euclid(10) + order) as usize;
    plot_color_code(position)
}

/// Trade context strip facts (labels the retained legacy panel already renders;
/// the native strip shows the same strings, never re-derived).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct TradeContext {
    pub visible: bool,
    pub trade: String,
    pub symbol_side: String,
    pub time: String,
    pub pnl: String,
    pub r: String,
}

/// Price-scale mode (TradingView-observable vocabulary, own implementation).
/// Regular = price; Percent = % move vs the first visible close; Logarithmic
/// = log-spaced geometry with price labels. Percent/Log fall back to Regular
/// for any frame whose data cannot represent them (never invents a scale).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ChartScaleMode {
    #[default]
    Regular,
    Percent,
    Logarithmic,
}

impl ChartScaleMode {
    pub fn kind(self) -> i32 {
        match self {
            ChartScaleMode::Regular => 0,
            ChartScaleMode::Percent => 1,
            ChartScaleMode::Logarithmic => 2,
        }
    }
    pub fn label(self) -> &'static str {
        match self {
            ChartScaleMode::Regular => "₹",
            ChartScaleMode::Percent => "%",
            ChartScaleMode::Logarithmic => "log",
        }
    }
    pub fn from_kind(kind: i32) -> Self {
        match kind {
            1 => ChartScaleMode::Percent,
            2 => ChartScaleMode::Logarithmic,
            _ => ChartScaleMode::Regular,
        }
    }
    pub fn cycle(self) -> Self {
        match self {
            ChartScaleMode::Regular => ChartScaleMode::Percent,
            ChartScaleMode::Percent => ChartScaleMode::Logarithmic,
            ChartScaleMode::Logarithmic => ChartScaleMode::Regular,
        }
    }
}

/// Data-availability state of the chart region — exactly the three honest
/// messages the legacy widget paints (`paintEvent`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum MarketStatus {
    /// Model not present yet ("Loading chart…").
    #[default]
    Loading,
    /// Bars present and rendered.
    Ready,
    /// Model present with zero bars / empty viewport ("No … data" states).
    Empty,
}

/// Explicit UI actions (Slint reports; Rust mutates centrally).
#[derive(Debug, Clone, PartialEq)]
pub enum MarketAction {
    PanelToggle,
    SelectSymbol(String),
    /// Keyboard navigation: previous symbol in the visible
    /// (filtered + sorted) watchlist, clamped at the first row.
    SelectPrevSymbol,
    /// Keyboard navigation: next symbol in the visible
    /// (filtered + sorted) watchlist, clamped at the last row.
    SelectNextSymbol,
    SelectTimeframe(String),
    SetFilter(String),
    SortAsc,
    SortDesc,
    AddWatchlist,
    RemoveWatchlist,
    SelectWatchlist(String),
    OpenNewWatchlist,
    CancelNewWatchlist,
    SetNewWatchlistName(String),
    CreateWatchlist(String),
    TogglePinSymbol(String),
    RemoveSymbolFromWatchlist(String),
    ClearWatchlistFeedback,
    OpenAddStocks,
    CloseAddStocks,
    SetAddStocksMode(String),
    SetAddStocksTarget(String),
    SetAddStocksCreatingList(bool),
    SetAddStocksNewListName(String),
    CreateAddStocksTarget(String),
    SetAddStocksSearch(String),
    SelectAddStocksStrategy(String),
    ToggleAddStocksSymbol(String),
    ToggleAddStocksSelectAll,
    CommitAddStocks,
    ResetView,
    /// Hover over the price plot (normalized 0..1).
    HoverMoved(f32, f32),
    /// Hover over the dedicated Volume sub-pane (normalized 0..1 within sub-pane).
    HoverVolumeMoved(f32, f32),
    HoverLeft,
    /// Drag-resize the dedicated Volume sub-pane height in logical pixels.
    ResizeVolumePane(f32),
    /// End of drag-resize on the Volume splitter (persists & syncs parameter).
    ResizeVolumePaneEnd,
    /// Wheel over the canvas: zoom anchored at x fraction (legacy ZOOM_STEP).
    WheelZoom(f32, f32),
    /// Horizontal wheel: pan by a plot-width fraction.
    WheelPanX(f32),
    /// Left-drag started (plot fractions).
    DragStart(f32, f32),
    /// Left-drag moved (plot fractions) — pans time + price like legacy.
    DragMove(f32, f32),
    /// Left-drag released — re-engages follow when at the right edge.
    DragEnd,
    /// Wheel over the price strip: vertical price zoom at y fraction.
    PriceZoom(f32, f32),
    /// Price-strip drag: vertical scaling anchored at the press point.
    /// `notches` is the pointer delta since press in wheel-notches
    /// (legacy `_drag_price_from`: `PRICE_ZOOM_STEP ** (delta_y / 120)` applied
    /// to the live range around the anchor pixel); `anchor_frac` is the
    /// press y fraction (constant for the gesture).
    PriceDrag(f32, f32),
    PriceDragEnd,
    /// Double-click on the price strip: auto-fit again.
    PriceReset,
    /// Indicator popup open/close (INDICATORS button).
    IndicatorPopup(bool),
    /// Indicator popup search text.
    IndicatorQuery(String),
    /// Indicator popup category chip.
    IndicatorCategory(String),
    /// Indicator popup row picked (non-strategy) — backend adds it.
    AddIndicator(String),
    /// Floating-bar eye: per-indicator visibility.
    ToggleIndicatorVisible(String),
    /// Floating-bar ⚙: open the indicator's settings panel (name), or close
    /// it when the flag is false (name empty). The panel is a native surface;
    /// its rows come from the backend's parameter specs.
    SettingsPopup(bool, String),
    /// Settings panel: one SpinBox edit (key, new value) — kept in the local
    /// buffer until SAVE or RESET.
    SettingsEdit(String, f64),
    /// Settings panel: manual decimal text edit (strictly parsed, never turns invalid text into 0).
    SettingsEditText(String, String),
    /// Settings panel: increment (+1) or decrement (-1) by the parameter's exact step.
    SettingsStep(String, i32),
    /// Settings panel SAVE (name, json payload) — committed to the backend,
    /// which stores the parameters and re-runs the indicator's plots with
    /// them merged over the strategy's own defaults.
    ApplyIndicatorSettings(String, String),
    /// Settings panel RESET — the backend drops stored overrides for the
    /// indicator (strategy defaults take over again).
    ResetIndicatorSettings(String),
    /// Floating-bar delete: remove the indicator completely (row, plots,
    /// renderer objects). The panel ROWS drive the bar, so a removed name
    /// cannot reappear on refresh / timeframe / symbol change.
    RemoveIndicator(String),
    /// Explicitly show one indicator/strategy row (creating it if absent).
    ShowIndicator(String),
    /// Explicitly hide one indicator/strategy row while keeping it attached.
    HideIndicator(String),
    /// Clear all indicator/strategy rows and compiled strategy overlays.
    ClearIndicators,
    /// Trade context strip prev/next/open (backend controller owns them).
    TradePrev,
    TradeNext,
    TradeOpen,
    /// Cycle the price-scale mode Regular → Percent → Logarithmic.
    CycleScaleMode,
    /// Toggle crosshair visibility (display only, no geometry rebuild).
    ToggleCrosshair,
    /// Open/close the Phase 5 live-candle recovery & capacity health modal.
    ToggleRecoveryHealth(bool),
}

// Viewport numbers ported 1:1 from `CandleChartWidget` (behavior parity).
pub const MIN_VISIBLE_BARS: usize = 10;
/// HARD VIEWPORT CAP: never more than 1600 candle slots on screen at once.
/// This bounds rendering only — the full historical dataset always stays in
/// memory and is reachable by horizontal panning; nothing is deleted,
/// truncated, downsampled or aggregated to enforce it.
pub const MAX_VISIBLE_BARS: usize = 1600;
/// Opening window: a professional chart shows a readable slice of recent
/// price action, not the symbol's entire multi-month history. 1,400 bars on a
/// 1,600px plot is ~1px per candle — every daily range collapses into a thin
/// band and the autoscaled price axis spans months instead of the visible
/// levels. 260 slots stay readable at every desktop width and still leave the
/// full history reachable by horizontal zoom-out/pan (nothing is deleted).
pub const INITIAL_BARS: usize = 260;
/// One candle's full horizontal budget in px (legacy `MIN_CANDLE_SLOT`).
pub const MIN_CANDLE_SLOT_PX: f32 = 1.0;
pub const RIGHT_MARGIN_FRACTION: f64 = 0.15;
pub const PRICE_EDGE_MARGIN: f64 = 0.05;
/// Target minimum vertical gap between adjacent price labels (~64px at
/// ~11px font — a TradingView-grade readable pitch). The shell reports the
/// plot's live height on resize and the domain derives how many levels the
/// axis may show from it (see [`MarketState::set_plot_metrics`]).
pub const PRICE_LABEL_SPACING_PX: f32 = 64.0;
/// Compact TradingView-grade price-scale width bounds (logical px).
pub const PRICE_AXIS_MIN_W: f32 = 60.0;
pub const PRICE_AXIS_MAX_W: f32 = 84.0;
pub const PRICE_AXIS_DEFAULT_W: f32 = 64.0;
pub const VOLUME_PANE_MIN_H: f32 = 56.0;
pub const VOLUME_PANE_DEFAULT_H: f32 = 92.0;
pub const VOLUME_PANE_MAX_H: f32 = 240.0;
/// Floor/ceiling on the height-aware price label count. Below 4 levels a
/// tall chart keeps sparser, readable labels; above 16 the levels run out
/// of space before they outrun readability.
pub const PRICE_TICKS_MIN: usize = 4;
pub const PRICE_TICKS_MAX: usize = 16;
/// Price-axis pill geometry (logical px, mirrors the Slint `PriceAxisFlag`
/// height): every live tag on the right axis — solid LTP badge, countdown
/// pill, crosshair tag, hollow REF-level pills — is one pill tall, and
/// resolved positions keep at least this gap between neighbouring pills.
pub const AXIS_PILL_H_PX: f32 = 19.0;
pub const AXIS_PILL_GAP_PX: f32 = 2.0;
/// Plot height assumed for pill spacing until the shell reports a real one
/// (`price_axis_h == 0`, e.g. headless callers): keeps fractions stable and
/// deterministic instead of collapsing every pill onto one slot.
pub const AXIS_PILL_FALLBACK_H_PX: f32 = 600.0;
/// A background tick label is suppressed when its slot sits within this many
/// px (centre-to-centre) of any resolved pill — the pill carries that price
/// already, so the tick text must never collide behind it.
pub const AXIS_TICK_SUPPRESS_PX: f32 = 25.0;
pub const ZOOM_STEP: f64 = 1.25;
pub const PRICE_ZOOM_STEP: f64 = 1.25;
/// Backlog cap for queued backend wire strings. Overflow is counted and
/// logged (never silently discarded) — see `MarketState::queue_pending`.
pub const PENDING_ACTIONS_CAP: usize = 64;

/// Canonical visible timeframe order (legacy `TimeframeToolbar._VISIBLE_ORDER`);
/// timeframes outside it fall into the overflow dropdown.
pub const TIMEFRAME_VISIBLE_ORDER: [&str; 7] = ["5m", "15m", "30m", "45m", "1h", "2h", "4h"];

/// Indicator catalogue exactly as `IndicatorsToolbar.INDICATORS` ships it.
pub const INDICATOR_CATEGORIES: [(&str, &[&str]); 4] = [
    ("TREND", &["SMA", "EMA", "VWAP", "Supertrend"]),
    ("MOMENTUM", &["RSI", "MACD", "Stochastic"]),
    ("VOLUME", &["Volume", "OBV"]),
    ("VOLATILITY", &["Bollinger Bands", "ATR", "ADX"]),
];

pub fn indicator_categories() -> &'static [(&'static str, &'static [&'static str])] {
    &INDICATOR_CATEGORIES
}

/// Responsive tiers. Mirrors the `VayrenDesign.market-wide/market-medium`
/// tokens (logical px): the host/bridge feeds the resulting flags so the
/// layout recomposes from inputs instead of measuring itself.
pub const MARKET_WIDE_PX: f32 = 1180.0;
pub const MARKET_MEDIUM_PX: f32 = 820.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MarketLayoutMode {
    Wide,
    Medium,
    Narrow,
}

pub fn layout_mode(content_width: f32) -> MarketLayoutMode {
    if content_width >= MARKET_WIDE_PX {
        MarketLayoutMode::Wide
    } else if content_width >= MARKET_MEDIUM_PX {
        MarketLayoutMode::Medium
    } else {
        MarketLayoutMode::Narrow
    }
}

/// Crosshair state: the bar under the pointer, the raw pointer fractions and
/// the price at the pointer height.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct MarketHover {
    pub index: usize,
    /// Raw pointer fraction across the PLOT VIEWPORT (0 = left edge,
    /// 1 = right edge), kept alongside the bar index on purpose: the index is
    /// clamped into real data, this fraction is not. The crosshair line and
    /// the time badge position from this, so they keep following the pointer
    /// across the empty area to the right of the last candle.
    pub x_frac: f32,
    pub y_frac: f32,
    pub price: f64,
    pub in_volume: bool,
}

/// Maximum cached stock/timeframe views retained for instant A→B→A switching.
pub const SERIES_CACHE_CAP: usize = 16;

/// Verified snapshot of one symbol+timeframe series kept for instant back-switching.
#[derive(Debug, Clone, PartialEq)]
pub struct CachedSeriesEntry {
    pub series_key: String,
    pub bars_series: String,
    pub strategy_key: String,
    pub bars: Vec<MarketBar>,
    pub bars_has_older: bool,
    pub history_start_verified: bool,
    pub history_start_time: String,
    pub exchange: String,
    pub first: f64,
    pub count: usize,
    /// High-precision fractional zoom count accumulator so tiny touchpad deltas
    /// never vanish into integer rounding before accumulating a full bar step.
    pub zoom_count_f64: f64,
    pub follow_latest: bool,
    pub price_manual: Option<(f64, f64)>,
    pub plot_series: Vec<PlotSeries>,
    pub strategy_rays: Vec<StrategyRay>,
    pub strategy_markers: Vec<StrategyMarker>,
    pub strategy_lines: Vec<StrategyLine>,
    pub strategy_text: Vec<StrategyText>,
    pub trade_markers: Vec<TradeMarker>,
    pub performance: Option<StrategyPerformance>,
    pub performance_series: String,
    pub strategy_status: StrategyStatus,
}

/// Single source of Market presentation state.
#[derive(Debug, Clone, PartialEq)]
pub struct MarketState {
    pub symbols: Vec<WatchEntry>,
    pub selected_symbol: String,
    pub watchlists: Vec<String>,
    pub active_watchlist: String,
    pub watchlist_symbols: std::collections::HashMap<String, Vec<String>>,
    pub pinned_symbols: Vec<String>,
    pub strategy_stocks: Vec<StrategyWatchlist>,
    pub new_list_open: bool,
    pub new_list_name: String,
    pub watchlist_feedback: String,
    pub add_popup_open: bool,
    pub add_popup_mode: String,
    pub add_popup_target: String,
    pub add_popup_creating_list: bool,
    pub add_popup_new_list_name: String,
    pub add_popup_search: String,
    pub add_popup_strategy: String,
    pub add_popup_checked: Vec<String>,
    pub filter: String,
    pub sort_ascending: bool,
    pub panel_visible: bool,
    pub timeframes: Vec<String>,
    pub timeframe: String,
    pub bars: Vec<MarketBar>,
    pub status: MarketStatus,
    /// Actionable backend notice for the empty chart (e.g. which symbol /
    /// timeframe has no candles). Empty when there is nothing to report —
    /// the generic message is the fallback, never the primary.
    pub notice: String,
    /// The header names a DIFFERENT series than the bars on screen.
    ///
    /// Set when a snapshot changed `selected_symbol` / `timeframe` but
    /// carried no `bars` key (the backend is still loading them). Without
    /// this, the header would claim RELIANCE while the candles were still
    /// TCS — a chart that lies about what it is showing. The stale bars stay
    /// on screen (blanking the chart on every symbol click is worse), and the
    /// projection reports the mismatch instead of presenting old data as
    /// new.
    pub bars_stale: bool,
    pub exchange: String,
    /// Visible window origin in bar-space + slot count (legacy `_first`/
    /// `_last`). `first` is FLOATING-POINT: it is the exact data coordinate
    /// at the plot's left edge, so panning moves continuously with the
    /// pointer instead of snapping bar-to-bar. Single source of truth —
    /// every screen x goes through `x_of`, every screen→data lookup through
    /// `index_at`.
    pub first: f64,
    pub count: usize,
    /// High-precision fractional zoom count accumulator so tiny touchpad deltas
    /// never vanish into integer rounding before accumulating a full bar step.
    pub zoom_count_f64: f64,
    pub follow_latest: bool,
    pub price_manual: Option<(f64, f64)>,
    /// Drag origin (plot fractions + fractional viewport origin + whether an
    /// explicit manual price range already existed) while a left-drag pans
    /// the viewport. The last flag lets a horizontal-only drag leave the
    /// Y auto-range alone instead of freezing it into a manual range.
    pub drag_origin: Option<(f32, f32, f64, (f64, f64), bool)>,
    pub price_drag_active: bool,
    /// Last cumulative price-drag notches seen during the active drag. The UI
    /// re-sends the TOTAL offset from the press point on every move, so only
    /// the step since the previous event may be applied.
    pub price_drag_notches: f32,
    /// Series (`symbol\u{1}timeframe`) the loaded `bars` belong to. Written
    /// ONLY when bars are ingested, so a stale header cannot "adopt" the bars
    /// it is mismatched with.
    pub bars_series: String,
    pub hover: Option<MarketHover>,
    pub indicators: Vec<IndicatorEntry>,
    /// Normalized names/ids the user removed locally this session. A backend
    /// snapshot that was built BEFORE the remove wire landed must never
    /// resurrect such a row (wholesale row replacement would otherwise bring
    /// a just-removed Volume pane back, and the next persist would save the
    /// resurrection to disk). Cleared per-name by Add/Show.
    pub pending_indicator_adds: Vec<String>,
    pub locally_removed_indicators: Vec<String>,
    /// Editable parameter specs per indicator, as the backend reports them
    /// (name -> rows). The settings panel renders exactly these rows.
    pub indicator_params: std::collections::HashMap<String, Vec<SettingsRow>>,
    /// Settings panel state: open flag, edited indicator, local edit buffer.
    pub settings_open: bool,
    pub settings_name: String,
    pub settings_rows: Vec<SettingsRow>,
    pub popup_open: bool,
    pub popup_query: String,
    pub popup_category: String,
    pub strategies: Vec<String>,
    pub plot_series: Vec<PlotSeries>,
    pub trade_markers: Vec<TradeMarker>,
    pub focused_trade: Option<usize>,
    /// Focused single-trade detail (explicit inspection overlay).
    pub focused: Option<FocusedTrade>,
    /// Strategy-owned marker visuals (entries, exits, EOD pills).
    pub strategy_markers: Vec<StrategyMarker>,
    /// Strategy-owned rays (REF HIGH/LOW horizontals).
    pub strategy_rays: Vec<StrategyRay>,
    /// Strategy-owned bounded line segments / zone outlines.
    pub strategy_lines: Vec<StrategyLine>,
    /// Strategy-owned text annotations.
    pub strategy_text: Vec<StrategyText>,
    /// LIVE broker position rows (read-only chart lines; empty when flat).
    pub live_positions: Vec<LivePositionRow>,
    /// Protective stop rows (confirmed and unconfirmed; never invented).
    pub live_protectives: Vec<LiveProtectiveRow>,
    /// Remaining pending entry orders (protective stops excluded).
    pub live_orders: Vec<LiveOrderRow>,
    /// Historical backtest performance table of the selected strategy.
    pub performance: Option<StrategyPerformance>,
    /// Normalized `symbol\u{1}timeframe` series that owns `performance`.
    pub performance_series: String,
    /// Bounded LRU cache of verified series for instant A→B→A switching.
    pub series_cache: std::collections::VecDeque<CachedSeriesEntry>,
    /// Compact strategy runtime status strip facts.
    pub strategy_status: StrategyStatus,
    pub trade_context: TradeContext,
    /// Density cap in candles for the current plot width (screen reports it;
    /// legacy computes it from its live geometry — same information source).
    pub width_cap: usize,
    /// Historical-Download console (native port of the retained legacy panel).
    pub download: DownloadState,
    /// Queued backend intents for the embedded host to drain (mirrors
    /// `LabState::pending_actions`).
    pub pending_actions: Vec<String>,
    /// How many backend intents were dropped because the queue was full.
    /// Non-zero means the UI and the backend have diverged and the host is
    /// not draining fast enough — never a silent loss.
    pub dropped_pending_actions: u64,
    /// Navigation intents dispatched directly by the native shell and
    /// acknowledged out of `pending_actions` (never dropped).
    pub consumed_nav_actions: u64,
    /// Superseded `symbol:select:*` / `timeframe:select:*` intents coalesced
    /// in-place before dispatch (latest-selection-wins; never touches arrows
    /// or trading/risk/safety/indicator/download commands).
    pub coalesced_nav_actions: u64,
    /// Live plot width in logical px (0 = unset, nominal 1000 px fallback).
    /// Drives collision-free clamped time-axis label layout.
    pub plot_width_px: f32,
    /// Chart display settings (engine-owned, Slint renders them verbatim):
    /// price-scale mode plus crosshair visibility. Toggles never touch
    /// data, viewport or caches — geometry rebuilds only for scale changes.
    pub scale_mode: ChartScaleMode,
    pub cross_visible: bool,
    /// Live plot height in px (0 = not reported yet, e.g. headless tests).
    /// The shell reports it when the chart's layout settles and on every
    /// resize; it feeds the height-aware price-label count.
    pub price_axis_h: f32,
    pub cached_price_range: std::cell::Cell<Option<(f64, usize, usize, (f64, f64))>>,
    /// Derived from `price_axis_h`: how many price levels the axis may show
    /// at the current height. See [`MarketState::set_plot_metrics`].
    pub price_tick_max: usize,
    /// Monotonic backend generation guarding live candle deltas against stale series replies.
    pub live_series_gen: u64,
    pub live_badge_label: String,
    pub live_badge_tone: i32,
    pub live_detail_message: String,
    pub live_is_active: bool,
    /// Exact timestamp of the currently forming provisional candle (`None` when closed/confirmed).
    pub provisional_bar_time: Option<String>,
    /// True when backend storage holds older bars prior to `bars[0]`.
    pub bars_has_older: bool,
    /// True ONLY when backend SQLite explicitly verified zero valid rows exist
    /// strictly before `history_start_time` (never set on errors/locks/empty DB).
    pub history_start_verified: bool,
    /// Earliest verified valid candle timestamp for `(selected_symbol, timeframe)`.
    pub history_start_time: String,
    /// True while a keyset older-history page fetch is in flight.
    pub older_loading: bool,
    /// Last recoverable historical pagination error (cleared on retry/success/switch).
    pub older_error: String,
    /// Monotonic tick sequence within `live_series_gen`.
    pub live_tick_seq: u64,
    /// Latest exchange timestamp carried by the active tick/candle.
    pub live_exchange_timestamp: String,
    /// Server clock minus local wall clock offset in milliseconds.
    pub live_clock_offset_ms: i64,
    /// UTC epoch ms at which the active candle bucket closes (`0` if unavailable).
    pub live_bucket_end_ms: i64,
    /// UTC epoch ms at which today's session closes (`0` if unavailable).
    pub live_session_close_ms: i64,
    /// Active candle duration in seconds (`0` if unavailable).
    pub live_timeframe_sec: i64,
    pub live_market_open: bool,
    pub live_session_label: String,
    pub live_conn_state: String,
    pub live_volume_unverified: bool,
    /// Phase 5 recovery, capacity, and gap health state (modal drawer + header pill).
    pub recovery_health: RecoveryHealthState,
}

/// Optional diagnostic trace for live desktop reproduction. Set
/// `VAYREN_CHART_TRACE=1` and redirect stderr to a file; normal runs never
/// write anything and pay only one `OnceLock` check.
static CHART_TRACE: std::sync::OnceLock<bool> = std::sync::OnceLock::new();

pub fn chart_trace_enabled() -> bool {
    *CHART_TRACE.get_or_init(|| std::env::var_os("VAYREN_CHART_TRACE").is_some())
}

pub fn chart_trace(message: impl std::fmt::Display) {
    if chart_trace_enabled() {
        eprintln!("CHART_TRACE {message}");
    }
}

impl Default for MarketState {
    fn default() -> Self {
        Self {
            symbols: Vec::new(),
            selected_symbol: String::new(),
            watchlists: vec![ALL_SYMBOLS_WATCHLIST.to_string()],
            active_watchlist: ALL_SYMBOLS_WATCHLIST.to_string(),
            watchlist_symbols: std::collections::HashMap::new(),
            pinned_symbols: Vec::new(),
            strategy_stocks: Vec::new(),
            new_list_open: false,
            new_list_name: String::new(),
            watchlist_feedback: String::new(),
            add_popup_open: false,
            add_popup_mode: "search".to_string(),
            add_popup_target: String::new(),
            add_popup_creating_list: false,
            add_popup_new_list_name: String::new(),
            add_popup_search: String::new(),
            add_popup_strategy: String::new(),
            add_popup_checked: Vec::new(),
            filter: String::new(),
            sort_ascending: true,
            panel_visible: true,
            timeframes: Vec::new(),
            timeframe: String::new(),
            bars: Vec::new(),
            status: MarketStatus::Loading,
            notice: String::new(),
            bars_stale: false,
            exchange: String::new(),
            first: 0.0,
            count: INITIAL_BARS,
            zoom_count_f64: INITIAL_BARS as f64,
            follow_latest: true,
            price_manual: None,
            drag_origin: None,
            price_drag_active: false,
            price_drag_notches: 0.0,
            bars_series: String::new(),
            hover: None,
            indicators: Vec::new(),
            pending_indicator_adds: Vec::new(),
            locally_removed_indicators: Vec::new(),
            indicator_params: std::collections::HashMap::new(),
            settings_open: false,
            settings_name: String::new(),
            settings_rows: Vec::new(),
            popup_open: false,
            popup_query: String::new(),
            popup_category: "ALL".to_string(),
            strategies: Vec::new(),
            plot_series: Vec::new(),
            trade_markers: Vec::new(),
            focused_trade: None,
            focused: None,
            strategy_markers: Vec::new(),
            strategy_rays: Vec::new(),
            strategy_lines: Vec::new(),
            strategy_text: Vec::new(),
            live_positions: Vec::new(),
            live_protectives: Vec::new(),
            live_orders: Vec::new(),
            performance: None,
            performance_series: String::new(),
            series_cache: std::collections::VecDeque::new(),
            strategy_status: StrategyStatus::default(),
            trade_context: TradeContext::default(),
            width_cap: MAX_VISIBLE_BARS,
            download: DownloadState::default(),
            pending_actions: Vec::new(),
            dropped_pending_actions: 0,
            consumed_nav_actions: 0,
            coalesced_nav_actions: 0,
            plot_width_px: 0.0,
            scale_mode: ChartScaleMode::Regular,
            cross_visible: true,
            price_axis_h: 0.0,
            cached_price_range: std::cell::Cell::new(None),
            price_tick_max: 6,
            live_series_gen: 0,
            live_badge_label: String::new(),
            live_badge_tone: 0,
            live_detail_message: String::new(),
            live_is_active: false,
            provisional_bar_time: None,
            bars_has_older: false,
            history_start_verified: false,
            history_start_time: String::new(),
            older_loading: false,
            older_error: String::new(),
            live_tick_seq: 0,
            live_exchange_timestamp: String::new(),
            live_clock_offset_ms: 0,
            live_bucket_end_ms: 0,
            live_session_close_ms: 0,
            live_timeframe_sec: 0,
            live_market_open: false,
            live_session_label: String::new(),
            live_conn_state: String::new(),
            live_volume_unverified: false,
            recovery_health: RecoveryHealthState::default(),
        }
    }
}

impl MarketState {
    /// Current wall clock in UTC epoch milliseconds.
    pub fn local_now_epoch_ms() -> i64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0)
    }

    /// True when left-panning has approached the loaded history boundary and older bars exist.
    pub fn needs_older_bars(&self) -> Option<(String, String, usize)> {
        if !self.bars_has_older
            || self.bars.is_empty()
            || self.bars_stale
            || self.first > 80.0
            || self.selected_symbol.is_empty()
            || self.timeframe.is_empty()
        {
            return None;
        }
        Some((
            self.selected_symbol.clone(),
            self.timeframe.clone(),
            self.bars.len(),
        ))
    }

    /// Adaptive keyset-pagination request `(symbol, timeframe, oldest_bar_time)`.
    /// Prefetches ahead of the left boundary without waiting until bar 0.
    pub fn older_bars_request(&self) -> Option<(String, String, String)> {
        let prefetch_bars = (self.count as f64 * 0.6).clamp(80.0, 600.0);
        if !self.bars_has_older
            || self.bars.is_empty()
            || self.bars_stale
            || self.follow_latest
            || self.first > prefetch_bars
            || self.selected_symbol.is_empty()
            || self.timeframe.is_empty()
        {
            return None;
        }
        Some((
            self.selected_symbol.clone(),
            self.timeframe.clone(),
            self.bars[0].time.clone(),
        ))
    }

    /// Merge an older keyset page ahead of `self.bars` with zero viewport jump.
    ///
    /// Anchors `self.first` by exact timestamp + sub-bar fraction (never by raw
    /// length delta), shifts index-based overlays by the exact prepended count,
    /// deduplicates overlaps safely, and updates verified history-start metadata.
    pub fn prepend_older_bars(
        &mut self,
        symbol: &str,
        timeframe: &str,
        older: Vec<MarketBar>,
        has_older: bool,
        start_verified: bool,
        start_time: String,
    ) -> bool {
        self.prepend_older_bars_with_shift(
            symbol,
            timeframe,
            older,
            has_older,
            start_verified,
            start_time,
        )
        .is_some()
    }

    /// Same as [`Self::prepend_older_bars`], returning the exact prepended bar
    /// shift (`0` when `older` was empty or overlapped entirely) so callers can
    /// merge page-scoped historical overlays strictly into `[0..shift)`.
    pub fn prepend_older_bars_with_shift(
        &mut self,
        symbol: &str,
        timeframe: &str,
        older: Vec<MarketBar>,
        has_older: bool,
        start_verified: bool,
        start_time: String,
    ) -> Option<i32> {
        if self.bars_stale
            || !symbol.eq_ignore_ascii_case(&self.selected_symbol)
            || !timeframe.eq_ignore_ascii_case(&self.timeframe)
        {
            return None;
        }
        self.older_loading = false;
        self.older_error.clear();
        let mut clean_older: Vec<MarketBar> = older
            .into_iter()
            .filter(|b| {
                !b.time.is_empty()
                    && b.open.is_finite()
                    && b.high.is_finite()
                    && b.low.is_finite()
                    && b.close.is_finite()
                    && b.volume.is_finite()
            })
            .collect();
        if !clean_older.windows(2).all(|w| w[0].time <= w[1].time) {
            clean_older.sort_by(|a, b| a.time.cmp(&b.time));
        }
        clean_older.dedup_by(|a, b| a.time == b.time);

        if clean_older.is_empty() {
            self.bars_has_older = has_older;
            let verified_ok = start_verified
                && !has_older
                && !self.bars.is_empty()
                && !start_time.is_empty()
                && start_time == self.bars[0].time;
            self.history_start_verified = verified_ok;
            self.history_start_time = if verified_ok {
                self.bars[0].time.clone()
            } else {
                String::new()
            };
            self.cached_price_range.set(None);
            return Some(0);
        }

        let prev_first_ts = self.bars.first().map(|b| b.time.clone());
        let anchor_idx = self.first_floor().min(self.bars.len().saturating_sub(1));
        let anchor_ts = self.bars.get(anchor_idx).map(|b| b.time.clone());
        let anchor_offset = self.first - anchor_idx as f64;

        // Deduplicated ascending merge preserving existing bars on timestamp ties
        // (protects live forming candles at the right edge).
        let mut merged = Vec::with_capacity(clean_older.len() + self.bars.len());
        let (mut i, mut j) = (0usize, 0usize);
        while i < clean_older.len() && j < self.bars.len() {
            match clean_older[i].time.cmp(&self.bars[j].time) {
                std::cmp::Ordering::Less => {
                    merged.push(clean_older[i].clone());
                    i += 1;
                }
                std::cmp::Ordering::Greater => {
                    merged.push(self.bars[j].clone());
                    j += 1;
                }
                std::cmp::Ordering::Equal => {
                    merged.push(self.bars[j].clone());
                    i += 1;
                    j += 1;
                }
            }
        }
        merged.extend(clean_older.into_iter().skip(i));
        merged.extend(self.bars.drain(j..));

        let prepended_shift = prev_first_ts
            .as_deref()
            .and_then(|ts| merged.iter().position(|b| b.time == ts))
            .unwrap_or(0) as i32;

        self.bars = merged;
        if prepended_shift > 0 {
            for tm in &mut self.trade_markers {
                if tm.entry_pos >= 0 {
                    tm.entry_pos += prepended_shift;
                }
                if tm.exit_pos >= 0 {
                    tm.exit_pos += prepended_shift;
                }
            }
            if let Some(f) = &mut self.focused {
                if f.entry_pos >= 0 {
                    f.entry_pos += prepended_shift;
                }
                if f.exit_pos >= 0 {
                    f.exit_pos += prepended_shift;
                }
            }
            for sm in &mut self.strategy_markers {
                if sm.bar >= 0 {
                    sm.bar += prepended_shift;
                }
            }
            for ray in &mut self.strategy_rays {
                if ray.start >= 0 {
                    ray.start += prepended_shift;
                }
            }
            for ln in &mut self.strategy_lines {
                if ln.start_bar >= 0 {
                    ln.start_bar += prepended_shift;
                }
                if ln.end_bar >= 0 {
                    ln.end_bar += prepended_shift;
                }
            }
            for tx in &mut self.strategy_text {
                if tx.bar >= 0 {
                    tx.bar += prepended_shift;
                }
            }
        }
        self.bars_has_older = has_older;
        let verified_ok = start_verified
            && !has_older
            && !self.bars.is_empty()
            && !start_time.is_empty()
            && start_time == self.bars[0].time;
        self.history_start_verified = verified_ok;
        self.history_start_time = if verified_ok {
            self.bars[0].time.clone()
        } else {
            String::new()
        };
        if let Some(ts) = anchor_ts {
            if let Some(new_idx) = self.bars.iter().position(|b| b.time == ts) {
                self.first = self.clamp_first(new_idx as f64 + anchor_offset);
            } else if prepended_shift > 0 {
                self.first = self.clamp_first(self.first + prepended_shift as f64);
            }
        }
        self.cached_price_range.set(None);
        Some(prepended_shift)
    }

    /// Merge page-scoped historical overlays returned by `load_older_bars`
    /// strictly into the newly prepended bar range `[0..prepended_shift)`.
    ///
    /// Matches rows by exact bar timestamp when provided (falling back to the
    /// page bar index), deduplicates safely at page boundaries, and replaces
    /// rays/lines clipped at `prepended_shift` with their unclipped origins.
    pub fn merge_older_overlays(
        &mut self,
        symbol: &str,
        timeframe: &str,
        prepended_shift: i32,
        payload: &serde_json::Value,
    ) -> usize {
        if self.bars_stale
            || prepended_shift <= 0
            || !symbol.eq_ignore_ascii_case(&self.selected_symbol)
            || !timeframe.eq_ignore_ascii_case(&self.timeframe)
        {
            return 0;
        }
        let shift = (prepended_shift as usize).min(self.bars.len());
        if shift == 0 {
            return 0;
        }
        let mut ts_to_bar: std::collections::HashMap<&str, i32> =
            std::collections::HashMap::with_capacity(shift);
        for (idx, bar) in self.bars.iter().take(shift).enumerate() {
            ts_to_bar.insert(bar.time.as_str(), idx as i32);
        }
        let resolve_bar = |row: &serde_json::Value, ts_key: &str, idx_key: &str| -> Option<i32> {
            let ts = row.get(ts_key).and_then(|v| v.as_str()).unwrap_or("");
            if !ts.is_empty() {
                return ts_to_bar.get(ts).copied();
            }
            let idx = row.get(idx_key)?.as_i64()? as i32;
            (0 <= idx && idx < prepended_shift).then_some(idx)
        };
        let price_key = |p: f64| -> i64 { (p * 1_000_000.0).round() as i64 };
        let mut merged_count = 0usize;

        if let Some(rows) = payload.get("strategy_markers").and_then(|v| v.as_array()) {
            let mut seen: std::collections::HashSet<(i32, String, i64, String, String)> = self
                .strategy_markers
                .iter()
                .map(|m| {
                    (
                        m.bar,
                        m.kind.clone(),
                        price_key(m.price),
                        m.semantic.clone(),
                        m.text.clone(),
                    )
                })
                .collect();
            let mut added = Vec::new();
            for row in rows {
                let Some(bar) = resolve_bar(row, "time", "bar") else {
                    continue;
                };
                let Some(price) = row.get("price").and_then(|v| v.as_f64()) else {
                    continue;
                };
                if !price.is_finite() {
                    continue;
                }
                let kind = snap_str(row, "kind");
                let text = snap_str(row, "text");
                let semantic = semantic_of(row);
                let key = (
                    bar,
                    kind.clone(),
                    price_key(price),
                    semantic.clone(),
                    text.clone(),
                );
                if seen.insert(key) {
                    added.push(StrategyMarker {
                        bar,
                        price,
                        kind,
                        text,
                        layer: row.get("layer").and_then(|v| v.as_i64()).unwrap_or(60) as i32,
                        order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                        semantic,
                    });
                }
            }
            if !added.is_empty() {
                merged_count += added.len();
                self.strategy_markers.extend(added);
                self.strategy_markers
                    .sort_by_key(|m| (m.bar, m.order, m.layer));
            }
        }

        if let Some(rows) = payload.get("strategy_rays").and_then(|v| v.as_array()) {
            let mut seen: std::collections::HashSet<(i32, i64, String)> = self
                .strategy_rays
                .iter()
                .map(|r| (r.start, price_key(r.price), r.semantic.clone()))
                .collect();
            let mut added = Vec::new();
            for row in rows {
                let Some(start) = resolve_bar(row, "time", "start") else {
                    continue;
                };
                let Some(price) = row.get("price").and_then(|v| v.as_f64()) else {
                    continue;
                };
                if !price.is_finite() {
                    continue;
                }
                let cap = row.get("cap").and_then(|v| v.as_i64()).unwrap_or(-1) as i32;
                let layer = row.get("layer").and_then(|v| v.as_i64()).unwrap_or(60) as i32;
                let order = row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let semantic = semantic_of(row);
                // Replace a tail ray previously clipped at `prepended_shift` with its
                // true unclipped earlier origin instead of leaving a duplicate stub.
                if let Some(clipped) = self.strategy_rays.iter_mut().find(|r| {
                    r.start == prepended_shift
                        && r.semantic == semantic
                        && (r.price - price).abs() <= 1e-6
                }) {
                    clipped.start = start;
                    clipped.cap = cap;
                    clipped.layer = layer;
                    clipped.order = order;
                    seen.insert((start, price_key(price), semantic));
                    merged_count += 1;
                    continue;
                }
                let key = (start, price_key(price), semantic.clone());
                if seen.insert(key) {
                    added.push(StrategyRay {
                        start,
                        price,
                        cap,
                        layer,
                        order,
                        semantic,
                    });
                }
            }
            if !added.is_empty() {
                merged_count += added.len();
                self.strategy_rays.extend(added);
                self.strategy_rays
                    .sort_by_key(|r| (r.start, r.order, r.layer));
            }
        }

        if let Some(rows) = payload.get("strategy_lines").and_then(|v| v.as_array()) {
            let mut seen: std::collections::HashSet<(i32, i32, i64, i64, i32, String)> = self
                .strategy_lines
                .iter()
                .map(|l| {
                    (
                        l.start_bar,
                        l.end_bar,
                        price_key(l.start_price),
                        price_key(l.end_price),
                        l.color,
                        l.owner.clone(),
                    )
                })
                .collect();
            let mut added = Vec::new();
            for row in rows {
                let Some(start_bar) = resolve_bar(row, "start_time", "start_bar") else {
                    continue;
                };
                let end_bar = resolve_bar(row, "end_time", "end_bar")
                    .unwrap_or(start_bar)
                    .max(start_bar);
                let Some(start_price) = row
                    .get("start_price")
                    .or_else(|| row.get("price"))
                    .and_then(|v| v.as_f64())
                else {
                    continue;
                };
                let end_price = row
                    .get("end_price")
                    .or_else(|| row.get("price2"))
                    .and_then(|v| v.as_f64())
                    .unwrap_or(start_price);
                if !start_price.is_finite() || !end_price.is_finite() {
                    continue;
                }
                let layer = row.get("layer").and_then(|v| v.as_i64()).unwrap_or(30) as i32;
                let order = row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let color = row.get("color").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                let wide = row.get("wide").and_then(|v| v.as_bool()).unwrap_or(false);
                let owner = snap_str(row, "owner");
                if end_bar == prepended_shift - 1 {
                    if let Some(clipped) = self.strategy_lines.iter_mut().find(|l| {
                        l.start_bar == prepended_shift
                            && l.owner == owner
                            && l.color == color
                            && l.layer == layer
                            && l.wide == wide
                            && (l.start_price - end_price).abs() <= 1e-6
                            && (l.start_price - l.end_price).abs() <= 1e-6
                            && (start_price - end_price).abs() <= 1e-6
                    }) {
                        clipped.start_bar = start_bar;
                        merged_count += 1;
                        continue;
                    }
                }
                let key = (
                    start_bar,
                    end_bar,
                    price_key(start_price),
                    price_key(end_price),
                    color,
                    owner.clone(),
                );
                if seen.insert(key) {
                    added.push(StrategyLine {
                        start_bar,
                        end_bar,
                        start_price,
                        end_price,
                        layer,
                        order,
                        color,
                        wide,
                        owner,
                    });
                }
            }
            if !added.is_empty() {
                merged_count += added.len();
                self.strategy_lines.extend(added);
                self.strategy_lines
                    .sort_by_key(|l| (l.start_bar, l.end_bar, l.order, l.layer));
            }
        }

        if let Some(rows) = payload.get("strategy_text").and_then(|v| v.as_array()) {
            let mut seen: std::collections::HashSet<(i32, i64, String, String)> = self
                .strategy_text
                .iter()
                .map(|t| (t.bar, price_key(t.price), t.text.clone(), t.owner.clone()))
                .collect();
            let mut added = Vec::new();
            for row in rows {
                let Some(bar) = resolve_bar(row, "time", "bar") else {
                    continue;
                };
                let Some(price) = row.get("price").and_then(|v| v.as_f64()) else {
                    continue;
                };
                let text = snap_str(row, "text");
                if !price.is_finite() || text.is_empty() {
                    continue;
                }
                let owner = snap_str(row, "owner");
                let key = (bar, price_key(price), text.clone(), owner.clone());
                if seen.insert(key) {
                    added.push(StrategyText {
                        bar,
                        price,
                        text,
                        layer: row.get("layer").and_then(|v| v.as_i64()).unwrap_or(70) as i32,
                        order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                        color: row.get("color").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                        owner,
                    });
                }
            }
            if !added.is_empty() {
                merged_count += added.len();
                self.strategy_text.extend(added);
                self.strategy_text
                    .sort_by_key(|t| (t.bar, t.order, t.layer));
            }
        }

        if merged_count > 0 {
            self.cached_price_range.set(None);
        }
        merged_count
    }

    /// Compute the right-axis MM:SS candle close countdown at `now_ms`.
    pub fn countdown_at(&self, now_ms: i64) -> (bool, String, bool) {
        if self.bars_stale || self.bars.is_empty() {
            return (false, String::new(), false);
        }
        let has_live_meta = self.live_bucket_end_ms > 0
            || self.live_timeframe_sec > 0
            || !self.live_conn_state.is_empty()
            || !self.live_session_label.is_empty();
        if !has_live_meta {
            return (false, String::new(), false);
        }
        if self.live_session_label == "UNVERIFIED_SESSION" {
            return (true, "UNVERIFIED".to_string(), false);
        }
        let server_now = now_ms.saturating_add(self.live_clock_offset_ms);
        if !self.live_market_open
            || (self.live_session_close_ms > 0 && server_now >= self.live_session_close_ms)
        {
            return (true, "CLOSED".to_string(), false);
        }
        match self.live_conn_state.as_str() {
            "OFFLINE" | "DISCONNECTED" => return (true, "OFFLINE".to_string(), false),
            "STALE" => return (true, "STALE".to_string(), false),
            "RECONNECTING" => return (true, "RECONN".to_string(), false),
            _ => {}
        }
        if self.live_bucket_end_ms <= 0 {
            return (false, String::new(), false);
        }
        let tf_sec = if self.live_timeframe_sec > 0 {
            self.live_timeframe_sec
        } else {
            timeframe_minutes(&self.timeframe).unwrap_or(15) * 60
        };
        let server_sec = server_now.div_euclid(1000);
        let end_sec = self.live_bucket_end_ms.div_euclid(1000);
        let rem_sec = if server_sec < end_sec {
            end_sec - server_sec
        } else {
            let past = server_sec - end_sec;
            let cycle = tf_sec.max(60);
            let rem_in_cycle = cycle - (past % cycle);
            if past == 0 || rem_in_cycle == cycle {
                0
            } else {
                rem_in_cycle
            }
        };
        let mins = rem_sec / 60;
        let secs = rem_sec % 60;
        (true, format!("{mins:02}:{secs:02}"), true)
    }

    /// Maximum candles readable at the current plot width (legacy
    /// `max_visible_bars`): density cap bounded by the MAX_VISIBLE_BARS limit.
    pub fn max_visible_bars(&self) -> usize {
        self.width_cap.max(MIN_VISIBLE_BARS).min(MAX_VISIBLE_BARS)
    }

    /// Live plot metrics reported by the screen (geometry tier). Recomputes
    /// the height-aware price-label count: with a real height the axis shows
    /// ~one label per [`PRICE_LABEL_SPACING_PX`] pixels, floored at
    /// [`PRICE_TICKS_MIN`] and capped at [`PRICE_TICKS_MAX`]. Zero/unknown
    /// heights keep the legacy default of 6 so headless callers behave as
    /// before.
    pub fn set_plot_metrics(&mut self, height_px: f32) {
        self.price_axis_h = height_px;
        self.price_tick_max = if height_px.is_finite() && height_px > 0.0 {
            ((height_px / PRICE_LABEL_SPACING_PX).round() as usize)
                .clamp(PRICE_TICKS_MIN, PRICE_TICKS_MAX)
        } else {
            6
        };
    }

    /// legacy `_anchor_first`: latest bar sits `RIGHT_MARGIN_FRACTION` from the
    /// right edge (empty space to its right).
    fn anchor_first(&self, total: usize, count: usize) -> usize {
        if total == 0 {
            return 0;
        }
        // Clamp the computed target into `0..total` BEFORE the usize cast: an
        // `as usize` cast of an out-of-range/negative f64 saturates silently
        // and would pin the viewport to an unrelated edge.
        let target = round_py((1.0 - RIGHT_MARGIN_FRACTION) * count as f64 + 0.5);
        let target = if target.is_finite() {
            (target as i64).clamp(0, total as i64) as usize
        } else {
            total
        };
        total.saturating_sub(target).min(total - 1)
    }

    /// Live-edge anchor: rightmost `first` that still reads as "following".
    /// Follow-latest re-engages only exactly here (see `DragEnd`/`WheelPanX`).
    fn max_first(&self) -> usize {
        let total = self.bars.len();
        if total == 0 {
            return 0;
        }
        self.anchor_first(total, self.window_size())
    }

    /// Rightmost `first` a pan gesture may reach.
    ///
    /// One-sided free pan: dragging/shifting the candles LEFT is free until
    /// the newest bar sits on the plot's left edge, so the whole right side of
    /// the chart can be real empty space (`[CANDLES] [EMPTY …]`). The mirror
    /// case does not exist — the other direction still stops at the oldest bar
    /// (`first = 0`), never showing empty space left of it. The newest bar
    /// always stays visible, so the viewport is never fully blank.
    /// Record the live logical chart plot width for collision-free X-axis ticks.
    pub fn set_plot_width(&mut self, width_px: f32) {
        self.plot_width_px = if width_px.is_finite() && width_px > 0.0 {
            width_px
        } else {
            0.0
        };
    }

    /// Acknowledge `symbol:*` / `timeframe:*` intents already dispatched
    /// directly by the native shell so `pending_actions` never saturates
    /// with dead navigation wires. Never touches `dl:*`, `indicator:*`,
    /// or any other action.
    pub fn ack_dispatched_nav(&mut self) -> usize {
        let before = self.pending_actions.len();
        self.pending_actions
            .retain(|w| !w.starts_with("symbol:") && !w.starts_with("timeframe:"));
        let removed = before.saturating_sub(self.pending_actions.len());
        self.consumed_nav_actions += removed as u64;
        removed
    }

    fn max_pan_first(&self) -> usize {
        // Intentional, test-locked one-sided free pan (legacy TradingView-style
        // future area): dragging left keeps the newest 6 bars visible so the
        // chart is never blank while still allowing crosshair/zoom in the
        // future margin (see `free_pan_left_opens_large_empty_right_space`).
        const MIN_EDGE_VISIBLE_BARS: usize = 6;
        let keep = self.bars.len().min(MIN_EDGE_VISIBLE_BARS);
        self.bars.len().saturating_sub(keep)
    }

    /// Left bound: allows scrolling the verified earliest candle to the middle
    /// of the plot ONLY once the backend proved no older rows exist in CandleDB.
    fn min_pan_first(&self) -> f64 {
        if self.history_start_verified && !self.bars_has_older && !self.bars.is_empty() {
            -(self.count.max(MIN_VISIBLE_BARS) as f64 * 0.5)
        } else {
            0.0
        }
    }

    /// Continuous viewport clamp: `first` is fractional bar-space, so the
    /// bounds are exact — no integer rounding ever shifts the viewport.
    fn clamp_first(&self, first: f64) -> f64 {
        first.clamp(self.min_pan_first(), self.max_pan_first() as f64)
    }

    /// Apply saved viewport preferences after bars load. Follow-latest snaps to
    /// the live edge; a pinned viewport is clamped into the real bar range.
    pub fn restore_viewport(&mut self, first: f64, count: usize, follow_latest: bool) {
        self.count = count.clamp(10, 10_000);
        self.zoom_count_f64 = self.count as f64;
        self.follow_latest = follow_latest;
        self.first = if follow_latest {
            self.max_first() as f64
        } else {
            self.clamp_first(first)
        };
    }

    /// Leftmost whole bar index the viewport touches (`first` is fractional).
    pub fn first_floor(&self) -> usize {
        self.first.floor().max(0.0) as usize
    }

    /// THE canonical data→screen transform: bar index → horizontal plot
    /// fraction. Candles, overlays, markers, ticks and the crosshair all
    /// position through this one formula (single source of truth — a second
    /// formula anywhere is a zoom-anchor drift bug).
    pub fn x_of(&self, idx: usize) -> f32 {
        let slots = self.window_size().max(1) as f64;
        (((idx as f64 - self.first) + 0.5) / slots) as f32
    }

    /// THE canonical screen→data inverse: horizontal plot fraction → bar
    /// index under that point (clamped into real data).
    pub fn index_at(&self, x_frac: f64) -> usize {
        let slots = self.window_size().max(1) as f64;
        let idx = (self.first + x_frac.clamp(0.0, 1.0) * slots).floor();
        (idx.max(0.0) as usize).min(self.bars.len().saturating_sub(1))
    }

    /// Follow-latest re-engages only at the live edge; with a fractional
    /// viewport "at the edge" means within a quarter bar of the anchor
    /// (sub-pixel at every zoom level — no visible snap).
    fn at_live_edge(&self) -> bool {
        (self.first - self.max_first() as f64).abs() <= 0.25
    }

    pub fn window_size(&self) -> usize {
        self.count
    }

    /// Ingest a backend bar snapshot. Mirrors legacy `set_model`: a fresh
    /// lifecycle opens at the latest readable window; the same series
    /// re-anchors while following, else shifts so the same bars stay put.
    pub fn set_bars(
        &mut self,
        symbol: &str,
        timeframe: &str,
        exchange: &str,
        bars: Vec<MarketBar>,
    ) {
        let before_manual = self.price_manual;
        let before_first = self.first;
        let before_count = self.count;
        let mut clean = bars;
        clean.retain(|b| {
            b.open.is_finite()
                && b.high.is_finite()
                && b.low.is_finite()
                && b.close.is_finite()
                && b.volume.is_finite()
        });
        if !clean.windows(2).all(|w| w[0].time <= w[1].time) {
            clean.sort_by(|a, b| a.time.cmp(&b.time));
        }
        self.cached_price_range.set(None);
        let previous_symbol = std::mem::take(&mut self.selected_symbol);
        let previous_timeframe = std::mem::take(&mut self.timeframe);
        let previous_total = self.bars.len();
        let incoming_series = format!("{symbol}\u{1}{timeframe}");
        let previous_series = std::mem::take(&mut self.bars_series);
        let same_series = !self.bars.is_empty()
            && (previous_series == incoming_series
                || (previous_series.is_empty()
                    && previous_symbol == symbol
                    && previous_timeframe == timeframe));
        self.bars_series = incoming_series;
        self.selected_symbol = symbol.to_string();
        self.timeframe = timeframe.to_string();
        self.exchange = exchange.to_string();
        if !self.timeframes.contains(&self.timeframe) && !self.timeframe.is_empty() {
            self.timeframes.push(self.timeframe.clone());
        }
        self.hover = None;
        if !same_series {
            self.price_manual = None;
            self.plot_series.clear();
            self.strategy_rays.clear();
            self.strategy_markers.clear();
            self.strategy_lines.clear();
            self.strategy_text.clear();
            self.trade_markers.clear();
            self.performance = None;
            self.performance_series.clear();
            self.reset_strategy_status_for_series();
            self.focused = None;
            self.focused_trade = None;
            self.provisional_bar_time = None;
            self.bars_has_older = false;
            self.history_start_verified = false;
            self.history_start_time.clear();
            self.older_loading = false;
            self.older_error.clear();
            self.live_series_gen = 0;
            self.live_tick_seq = 0;
            self.live_exchange_timestamp.clear();
            self.live_bucket_end_ms = 0;
            self.live_session_close_ms = 0;
            self.live_timeframe_sec = 0;
            self.live_market_open = false;
            self.live_session_label.clear();
            self.live_conn_state.clear();
            self.live_volume_unverified = false;
            self.live_badge_label.clear();
            self.live_badge_tone = 0;
            self.live_detail_message.clear();
            self.live_is_active = false;
        }
        chart_trace(format!(
            "set_bars symbol={symbol} tf={timeframe} same_series={same_series} \
             prev_series={previous_series:?} incoming_series={} \
             total={} before(first={before_first},count={before_count},manual={before_manual:?}) \
             after(first={},count={},manual={:?})",
            self.bars_series,
            self.bars.len(),
            self.first,
            self.count,
            self.price_manual
        ));
        self.bars = clean;
        if !self.bars.is_empty() {
            self.notice.clear();
        }
        // Bars now belong to the header's series: the optimistic header change
        // from SelectSymbol/SelectTimeframe is resolved.
        self.bars_stale = false;
        if self.bars.is_empty() {
            self.status = MarketStatus::Empty;
            self.first = 0.0;
            self.count = 0;
            self.zoom_count_f64 = 0.0;
        } else {
            let total = self.bars.len();
            if !same_series || self.follow_latest {
                let count = if same_series {
                    self.count
                        .max(MIN_VISIBLE_BARS)
                        .min(total.max(1))
                        .min(self.max_visible_bars())
                } else {
                    self.initial_count(total)
                };
                self.first = self.anchor_first(total, count) as f64;
                self.count = count;
                self.zoom_count_f64 = count as f64;
                self.follow_latest = true;
            } else {
                let added = total.saturating_sub(previous_total);
                self.first = self.clamp_first(self.first + added as f64);
            }
            self.status = MarketStatus::Ready;
        }
        chart_trace(format!(
            "set_bars_final same_series={same_series} first={} count={} follow={} manual={:?}",
            self.first, self.count, self.follow_latest, self.price_manual
        ));
    }

    fn initial_count(&self, total: usize) -> usize {
        if total == 0 {
            return INITIAL_BARS;
        }
        INITIAL_BARS
            .min(total)
            .min(self.max_visible_bars())
            .max(MIN_VISIBLE_BARS)
    }

    /// Visible slice for rendering: every bar the fractional viewport
    /// `[first, first + count)` touches. With a fractional origin this is at
    /// most `count + 1` bars — the two edge bars render partially and the
    /// plot's `clip: true` cuts them at the border (no overscan pass needed,
    /// nothing outside the viewport is ever processed).
    ///
    /// A `count == 0` viewport is an EMPTY viewport: it renders nothing. The
    /// old `count.max(1)` guard invented a phantom bar in that state (the
    /// plot has zero slots, yet one candle was drawn into it).
    pub fn visible_window(&self) -> &[MarketBar] {
        if self.bars.is_empty() || self.count == 0 {
            return &[];
        }
        let first = self.first_floor().min(self.bars.len().saturating_sub(1));
        let last = ((self.first + self.count as f64).ceil() as usize).clamp(first, self.bars.len());
        &self.bars[first..last]
    }

    /// Effective vertical price range (legacy `_price_range`): manual override
    /// or auto-fit with the small edge margins.
    pub fn price_range(&self) -> (f64, f64) {
        if let Some((low, high)) = self.price_manual {
            if high > low {
                return (low, high);
            }
        }
        let (first, count, total) = (self.first, self.count, self.bars.len());
        if let Some((cf, cc, ct, cached)) = self.cached_price_range.get() {
            if cf == first && cc == count && ct == total {
                return cached;
            }
        }
        let window = self.visible_window();
        if window.is_empty() {
            return (0.0, 1.0);
        }
        let mut low = f64::INFINITY;
        let mut high = f64::NEG_INFINITY;
        for bar in window {
            low = low.min(bar.low);
            high = high.max(bar.high);
        }
        let mut span = high - low;
        if span <= 0.0 {
            span = high.abs() * 0.01;
            if span <= 0.0 {
                span = 0.01;
            }
        }
        let pad = span * PRICE_EDGE_MARGIN;
        let result = (low - pad, high + pad);
        self.cached_price_range
            .set(Some((first, count, total, result)));
        result
    }

    fn series_key(symbol: &str, timeframe: &str) -> String {
        format!(
            "{}\u{1}{}",
            symbol.trim().to_ascii_uppercase(),
            timeframe.trim().to_ascii_lowercase()
        )
    }

    fn active_strategy_key(&self) -> String {
        let mut parts: Vec<String> = self
            .indicators
            .iter()
            .map(|e| format!("{}|{}|{}", e.id, e.name, e.visible))
            .collect();
        parts.sort();
        let mut param_parts: Vec<String> = self
            .indicator_params
            .iter()
            .map(|(name, rows)| {
                let vals: Vec<String> = rows
                    .iter()
                    .map(|r| format!("{}={:.6}", r.key, r.value))
                    .collect();
                format!("{name}:[{}]", vals.join(","))
            })
            .collect();
        param_parts.sort();
        format!("{};;{}", parts.join(","), param_parts.join(","))
    }

    fn reset_strategy_status_for_series(&mut self) {
        let has_strat = !self.strategy_status.strategy_id.is_empty();
        self.strategy_status.symbol.clear();
        self.strategy_status.timeframe.clear();
        self.strategy_status.events_generated = 0;
        self.strategy_status.events_rendered = 0;
        self.strategy_status.last_event_time.clear();
        self.strategy_status.last_error.clear();
        self.strategy_status.data_status.clear();
        self.strategy_status.message.clear();
        self.strategy_status.runtime_status = if has_strat {
            "DATA_LOADING".to_string()
        } else {
            String::new()
        };
    }

    fn save_current_to_cache(&mut self) {
        if self.bars.is_empty()
            || self.bars_stale
            || self.status != MarketStatus::Ready
            || self.selected_symbol.is_empty()
            || self.timeframe.is_empty()
        {
            return;
        }
        let key = Self::series_key(&self.selected_symbol, &self.timeframe);
        if Self::series_key(
            self.bars_series.split('\u{1}').next().unwrap_or(""),
            self.bars_series.split('\u{1}').nth(1).unwrap_or(""),
        ) != key
        {
            return;
        }
        if self.performance.is_some()
            && !self.performance_series.is_empty()
            && self.performance_series != key
        {
            return;
        }
        self.series_cache.retain(|e| e.series_key != key);
        self.series_cache.push_back(CachedSeriesEntry {
            series_key: key,
            bars_series: self.bars_series.clone(),
            strategy_key: self.active_strategy_key(),
            bars: self.bars.clone(),
            bars_has_older: self.bars_has_older,
            history_start_verified: self.history_start_verified,
            history_start_time: self.history_start_time.clone(),
            exchange: self.exchange.clone(),
            first: self.first,
            count: self.count,
            zoom_count_f64: self.zoom_count_f64,
            follow_latest: self.follow_latest,
            price_manual: self.price_manual,
            plot_series: self.plot_series.clone(),
            strategy_rays: self.strategy_rays.clone(),
            strategy_markers: self.strategy_markers.clone(),
            strategy_lines: self.strategy_lines.clone(),
            strategy_text: self.strategy_text.clone(),
            trade_markers: self.trade_markers.clone(),
            performance: self.performance.clone(),
            performance_series: self.performance_series.clone(),
            strategy_status: self.strategy_status.clone(),
        });
        while self.series_cache.len() > SERIES_CACHE_CAP {
            self.series_cache.pop_front();
        }
    }

    fn restore_from_cache(&mut self, symbol: &str, timeframe: &str) -> bool {
        let key = Self::series_key(symbol, timeframe);
        let strat_key = self.active_strategy_key();
        let Some(pos) = self.series_cache.iter().position(|e| {
            e.series_key == key
                && e.strategy_key == strat_key
                && !e.bars.is_empty()
                && (e.performance.is_none()
                    || e.performance_series.is_empty()
                    || e.performance_series == key)
        }) else {
            return false;
        };
        let Some(entry) = self.series_cache.remove(pos) else {
            return false;
        };
        self.bars = entry.bars.clone();
        self.bars_series = entry.bars_series.clone();
        self.bars_has_older = entry.bars_has_older;
        self.history_start_verified = entry.history_start_verified;
        self.history_start_time = entry.history_start_time.clone();
        self.older_loading = false;
        self.older_error.clear();
        self.exchange = entry.exchange.clone();
        self.first = entry.first;
        self.count = entry.count;
        self.zoom_count_f64 = entry.count as f64;
        self.follow_latest = entry.follow_latest;
        self.price_manual = entry.price_manual;
        self.plot_series = entry.plot_series.clone();
        self.strategy_rays = entry.strategy_rays.clone();
        self.strategy_markers = entry.strategy_markers.clone();
        self.strategy_lines = entry.strategy_lines.clone();
        self.strategy_text = entry.strategy_text.clone();
        self.trade_markers = entry.trade_markers.clone();
        self.performance = entry.performance.clone();
        self.performance_series = entry.performance_series.clone();
        self.strategy_status = entry.strategy_status.clone();
        self.series_cache.push_back(entry);
        self.bars_stale = false;
        self.status = MarketStatus::Ready;
        self.notice.clear();
        self.hover = None;
        self.drag_origin = None;
        self.price_drag_active = false;
        self.cached_price_range.set(None);
        true
    }

    fn clear_series_data(&mut self) {
        self.bars.clear();
        self.bars_series.clear();
        self.bars_has_older = false;
        self.history_start_verified = false;
        self.history_start_time.clear();
        self.older_loading = false;
        self.older_error.clear();
        self.status = MarketStatus::Loading;
        self.notice.clear();
        self.first = 0.0;
        self.count = 0;
        self.zoom_count_f64 = 0.0;
        self.follow_latest = true;
        self.hover = None;
        self.price_manual = None;
        self.drag_origin = None;
        self.price_drag_active = false;
        self.cached_price_range.set(None);
        self.plot_series.clear();
        self.strategy_rays.clear();
        self.strategy_markers.clear();
        self.strategy_lines.clear();
        self.strategy_text.clear();
        self.trade_markers.clear();
        self.performance = None;
        self.performance_series.clear();
        self.reset_strategy_status_for_series();
        self.focused = None;
        self.focused_trade = None;
        self.provisional_bar_time = None;
        self.live_series_gen = 0;
        self.live_tick_seq = 0;
        self.live_exchange_timestamp.clear();
        self.live_bucket_end_ms = 0;
        self.live_session_close_ms = 0;
        self.live_timeframe_sec = 0;
        self.live_market_open = false;
        self.live_session_label.clear();
        self.live_conn_state.clear();
        self.live_volume_unverified = false;
        self.live_badge_label.clear();
        self.live_badge_tone = 0;
        self.live_detail_message.clear();
        self.live_is_active = false;
    }

    /// Shared selection mutation for mouse clicks and keyboard stepping:
    /// header switches immediately, previous series data is cleared (or a
    /// verified matching cache entry is restored) so no intermediate frame
    /// ever displays another symbol's candles, OHLC, overlays or backtest.
    fn apply_select_symbol(&mut self, symbol: String) -> bool {
        if self.selected_symbol != symbol {
            let had_bars = !self.bars.is_empty() || self.bars_stale;
            self.save_current_to_cache();
            let tf = self.timeframe.clone();
            self.selected_symbol = symbol.clone();
            if !self.restore_from_cache(&symbol, &tf) {
                self.clear_series_data();
                self.bars_stale = had_bars;
            }
            return true;
        }
        self.selected_symbol = symbol;
        true
    }

    /// Neighbor of the current symbol in the visible (filtered + sorted)
    /// watchlist, clamped at both ends. When the current symbol is not in
    /// the visible list (filtered out), Down lands on the first row and
    /// Up on the last. `None` means no movement (empty list or clamped).
    fn step_symbol(&self, delta: i32) -> Option<String> {
        let rows = self.listed_symbols();
        if rows.is_empty() {
            return None;
        }
        let current = normalize_watch_symbol(&self.selected_symbol);
        match rows
            .iter()
            .position(|s| normalize_watch_symbol(&s.symbol) == current)
        {
            Some(idx) => {
                let next = (idx as i32 + delta).clamp(0, rows.len() as i32 - 1) as usize;
                (next != idx).then(|| rows[next].symbol.clone())
            }
            None => Some(
                if delta > 0 { rows.first() } else { rows.last() }?
                    .symbol
                    .clone(),
            ),
        }
    }

    /// Apply one explicit UI action. Returns false when the action names
    /// something unknown (never invents state for it).
    pub fn apply(&mut self, action: MarketAction) -> bool {
        match action {
            MarketAction::PanelToggle => {
                self.panel_visible = !self.panel_visible;
                true
            }
            MarketAction::SelectSymbol(symbol) => self.apply_select_symbol(symbol),
            MarketAction::SelectPrevSymbol => match self.step_symbol(-1) {
                Some(symbol) => self.apply_select_symbol(symbol),
                None => false,
            },
            MarketAction::SelectNextSymbol => match self.step_symbol(1) {
                Some(symbol) => self.apply_select_symbol(symbol),
                None => false,
            },
            MarketAction::SelectTimeframe(timeframe) => {
                if self.timeframes.iter().any(|t| t == &timeframe) {
                    if self.timeframe != timeframe {
                        let had_bars = !self.bars.is_empty() || self.bars_stale;
                        self.save_current_to_cache();
                        let sym = self.selected_symbol.clone();
                        self.timeframe = timeframe.clone();
                        if !self.restore_from_cache(&sym, &timeframe) {
                            self.clear_series_data();
                            self.bars_stale = had_bars;
                        }
                    } else {
                        self.timeframe = timeframe;
                    }
                    true
                } else {
                    false
                }
            }
            MarketAction::SetFilter(text) => {
                self.filter = text;
                true
            }
            MarketAction::SortAsc => {
                self.sort_ascending = true;
                self.sync_download_from_market(false);
                true
            }
            MarketAction::SortDesc => {
                self.sort_ascending = false;
                self.sync_download_from_market(false);
                true
            }
            MarketAction::AddWatchlist => {
                self.ensure_all_symbols_first();
                let mut n = 1;
                let name = loop {
                    let candidate = format!("Watchlist {n}");
                    if !self.watchlists.iter().any(|w| w == &candidate) {
                        break candidate;
                    }
                    n += 1;
                };
                self.watchlists.push(name.clone());
                self.watchlist_symbols.entry(name.clone()).or_default();
                self.active_watchlist = name;
                self.watchlist_feedback.clear();
                self.sync_download_from_market(true);
                true
            }
            MarketAction::RemoveWatchlist => {
                if self.active_watchlist == ALL_SYMBOLS_WATCHLIST {
                    return false;
                }
                let removed = self.active_watchlist.clone();
                self.watchlists.retain(|w| w != &removed);
                self.watchlist_symbols.remove(&removed);
                self.active_watchlist = ALL_SYMBOLS_WATCHLIST.to_string();
                self.ensure_all_symbols_first();
                self.watchlist_feedback.clear();
                self.sync_download_from_market(true);
                true
            }
            MarketAction::SelectWatchlist(name) => {
                let norm = normalize_watchlist_name(&name);
                if self.watchlists.iter().any(|w| w == &norm) {
                    self.active_watchlist = norm;
                    self.new_list_open = false;
                    self.watchlist_feedback.clear();
                    self.sync_download_from_market(true);
                    true
                } else {
                    false
                }
            }
            MarketAction::OpenNewWatchlist => {
                self.new_list_open = true;
                self.new_list_name.clear();
                self.watchlist_feedback.clear();
                true
            }
            MarketAction::CancelNewWatchlist => {
                self.new_list_open = false;
                self.new_list_name.clear();
                true
            }
            MarketAction::SetNewWatchlistName(text) => {
                self.new_list_name = text;
                true
            }
            MarketAction::CreateWatchlist(raw_name) => {
                let name = normalize_watchlist_name(&raw_name);
                if name.is_empty() || name == ALL_SYMBOLS_WATCHLIST {
                    self.watchlist_feedback = "Enter a custom list name.".to_string();
                    return true;
                }
                self.ensure_custom_watchlist(&name);
                self.active_watchlist = name.clone();
                self.new_list_open = false;
                self.new_list_name.clear();
                self.watchlist_feedback = format!("List \"{name}\" ready");
                self.sync_download_from_market(true);
                true
            }
            MarketAction::TogglePinSymbol(symbol) => {
                let sym = normalize_watch_symbol(&symbol);
                if sym.is_empty() {
                    return false;
                }
                if let Some(pos) = self.pinned_symbols.iter().position(|s| s == &sym) {
                    self.pinned_symbols.remove(pos);
                } else {
                    self.pinned_symbols.push(sym);
                }
                self.sync_download_from_market(false);
                true
            }
            MarketAction::RemoveSymbolFromWatchlist(symbol) => {
                if self.active_watchlist == ALL_SYMBOLS_WATCHLIST {
                    return false;
                }
                let sym = normalize_watch_symbol(&symbol);
                if sym.is_empty() {
                    return false;
                }
                if let Some(items) = self.watchlist_symbols.get_mut(&self.active_watchlist) {
                    let before = items.len();
                    items.retain(|s| s != &sym);
                    if items.len() != before {
                        self.watchlist_feedback =
                            format!("{sym} removed from {}", self.active_watchlist);
                        self.sync_download_from_market(false);
                        return true;
                    }
                }
                false
            }
            MarketAction::ClearWatchlistFeedback => {
                self.watchlist_feedback.clear();
                true
            }
            MarketAction::OpenAddStocks => {
                self.ensure_all_symbols_first();
                self.add_popup_open = true;
                self.add_popup_mode = "search".to_string();
                self.add_popup_search.clear();
                self.add_popup_checked.clear();
                self.add_popup_new_list_name.clear();
                if self.add_popup_strategy.is_empty()
                    || !self
                        .strategy_stocks
                        .iter()
                        .any(|s| s.name == self.add_popup_strategy)
                {
                    self.add_popup_strategy = self.default_strategy_name();
                }
                if self.active_watchlist != ALL_SYMBOLS_WATCHLIST
                    && self.watchlists.iter().any(|w| w == &self.active_watchlist)
                {
                    self.add_popup_target = self.active_watchlist.clone();
                    self.add_popup_creating_list = false;
                } else if let Some(first_custom) = self.custom_watchlists().into_iter().next() {
                    self.add_popup_target = first_custom;
                    self.add_popup_creating_list = false;
                } else {
                    self.add_popup_target.clear();
                    self.add_popup_creating_list = true;
                }
                true
            }
            MarketAction::CloseAddStocks => {
                self.add_popup_open = false;
                self.add_popup_checked.clear();
                self.add_popup_creating_list = false;
                self.add_popup_new_list_name.clear();
                true
            }
            MarketAction::SetAddStocksMode(mode) => {
                self.add_popup_mode = if mode == "strategy" {
                    "strategy".to_string()
                } else {
                    "search".to_string()
                };
                if self.add_popup_mode == "strategy"
                    && (self.add_popup_strategy.is_empty()
                        || !self
                            .strategy_stocks
                            .iter()
                            .any(|s| s.name == self.add_popup_strategy))
                {
                    self.add_popup_strategy = self.default_strategy_name();
                }
                true
            }
            MarketAction::SetAddStocksTarget(name) => {
                let norm = normalize_watchlist_name(&name);
                if norm != ALL_SYMBOLS_WATCHLIST && self.watchlists.iter().any(|w| w == &norm) {
                    self.add_popup_target = norm;
                    self.add_popup_creating_list = false;
                    self.prune_add_popup_checked();
                    true
                } else {
                    false
                }
            }
            MarketAction::SetAddStocksCreatingList(creating) => {
                self.add_popup_creating_list = creating;
                if creating {
                    self.add_popup_new_list_name.clear();
                }
                true
            }
            MarketAction::SetAddStocksNewListName(name) => {
                self.add_popup_new_list_name = name;
                true
            }
            MarketAction::CreateAddStocksTarget(raw_name) => {
                let name = normalize_watchlist_name(&raw_name);
                if name.is_empty() || name == ALL_SYMBOLS_WATCHLIST {
                    return false;
                }
                self.ensure_custom_watchlist(&name);
                self.add_popup_target = name;
                self.add_popup_creating_list = false;
                self.add_popup_new_list_name.clear();
                self.prune_add_popup_checked();
                true
            }
            MarketAction::SetAddStocksSearch(query) => {
                self.add_popup_search = query;
                true
            }
            MarketAction::SelectAddStocksStrategy(strategy) => {
                if self.strategy_stocks.iter().any(|s| s.name == strategy) {
                    self.add_popup_strategy = strategy;
                    true
                } else {
                    false
                }
            }
            MarketAction::ToggleAddStocksSymbol(symbol) => {
                let sym = normalize_watch_symbol(&symbol);
                if sym.is_empty() {
                    return false;
                }
                let target = self.effective_add_target();
                if !target.is_empty() && self.is_in_list(&target, &sym) {
                    self.add_popup_checked.retain(|s| s != &sym);
                    return false;
                }
                if let Some(pos) = self.add_popup_checked.iter().position(|s| s == &sym) {
                    self.add_popup_checked.remove(pos);
                } else {
                    self.add_popup_checked.push(sym);
                }
                true
            }
            MarketAction::ToggleAddStocksSelectAll => {
                let candidates = self.add_popup_candidates();
                let selectable: Vec<String> = candidates
                    .into_iter()
                    .filter(|r| !r.already_added)
                    .map(|r| r.symbol)
                    .collect();
                if selectable.is_empty() {
                    return false;
                }
                let all_checked = selectable
                    .iter()
                    .all(|sym| self.add_popup_checked.iter().any(|c| c == sym));
                if all_checked {
                    self.add_popup_checked
                        .retain(|c| !selectable.iter().any(|s| s == c));
                } else {
                    for sym in selectable {
                        if !self.add_popup_checked.iter().any(|c| c == &sym) {
                            self.add_popup_checked.push(sym);
                        }
                    }
                }
                true
            }
            MarketAction::CommitAddStocks => {
                let target = self.effective_add_target();
                if target.is_empty() || target == ALL_SYMBOLS_WATCHLIST {
                    self.watchlist_feedback = "Select or create a list first.".to_string();
                    return false;
                }
                self.ensure_custom_watchlist(&target);
                let mut added = 0usize;
                let members = self.watchlist_symbols.entry(target.clone()).or_default();
                for raw in std::mem::take(&mut self.add_popup_checked) {
                    let sym = normalize_watch_symbol(&raw);
                    if !sym.is_empty() && !members.iter().any(|existing| existing == &sym) {
                        members.push(sym);
                        added += 1;
                    }
                }
                self.active_watchlist = target.clone();
                self.add_popup_open = false;
                self.add_popup_creating_list = false;
                self.add_popup_new_list_name.clear();
                self.add_popup_search.clear();
                self.watchlist_feedback = if added == 0 {
                    format!("Selected stocks are already in {target}")
                } else if added == 1 {
                    format!("1 stock added to {target}")
                } else {
                    format!("{added} stocks added to {target}")
                };
                self.sync_download_from_market(true);
                true
            }
            MarketAction::ResetView => {
                if self.bars.is_empty() {
                    return true;
                }
                let total = self.bars.len();
                let count = self.initial_count(total);
                self.first = self.anchor_first(total, count) as f64;
                self.count = count;
                self.zoom_count_f64 = count as f64;
                self.follow_latest = true;
                self.price_manual = None;
                self.hover = None;
                true
            }
            MarketAction::HoverMoved(x_frac, y_frac) => {
                self.apply_hover_coords(x_frac, y_frac, false)
            }
            MarketAction::HoverVolumeMoved(x_frac, y_frac) => {
                self.apply_hover_coords(x_frac, y_frac, true)
            }
            MarketAction::HoverLeft => {
                self.hover = None;
                true
            }
            MarketAction::ResizeVolumePane(height_px) => {
                if !height_px.is_finite() {
                    return false;
                }
                let clamped = height_px
                    .clamp(VOLUME_PANE_MIN_H, VOLUME_PANE_MAX_H)
                    .round();
                if (clamped - self.volume_pane_height()).abs() < 0.5 {
                    return false;
                }
                self.set_volume_param("pane_height", f64::from(clamped));
                true
            }
            MarketAction::ResizeVolumePaneEnd => true,
            MarketAction::WheelZoom(x_frac, steps) => {
                // No-op suppression: clamped zooms (already at min/max width)
                // report false so the screen skips a full scene rebuild for
                // zero viewport change (and keeps a valid hover instead of
                // clearing it).
                if self.bars.is_empty() || !x_frac.is_finite() || !steps.is_finite() {
                    return false;
                }
                // Inverted wheel direction: wheel UP zooms OUT, wheel DOWN
                // zooms IN (deliberate divergence from legacy _zoom_at_px, which
                // uses ZOOM_STEP ** -steps). Step size and cursor anchor are
                // unchanged.
                let steps = steps.clamp(-4.0, 4.0);
                let scale = ZOOM_STEP.powf(f64::from(steps));
                if scale <= 0.0 {
                    return false;
                }
                let (prev_first, prev_count, prev_follow) =
                    (self.first, self.count, self.follow_latest);
                let total = self.bars.len();
                let count = self.window_size().max(1);
                let fraction = f64::from(x_frac).clamp(0.0, 1.0);
                // Cursor-anchored zoom in exact bar-space: the data coordinate
                // under the pointer is preserved, so the point under the cursor
                // stays at the same screen X while the slot width changes. No
                // rounding of `first` - fractional precision kills cumulative
                // drift.
                //
                // The anchor is NOT clamped into the data range. Clamping it
                // (the previous `.clamp(first, total - 1)`) silently re-anchored
                // the zoom to the NEWEST BAR whenever the cursor sat in the
                // empty right-hand area, which is what made the candles jump
                // sideways under a stationary mouse. Whatever the cursor is
                // over - a candle, a gap, or empty future space - is the anchor.
                // Only the resulting viewport offset is clamped (below), so the
                // data edges still bound the view.
                let anchor_bar = self.first + fraction * count as f64;
                // HARD CAP: zoom-out never exposes more than the viewport
                // maximum (1600 slots), regardless of dataset size.
                // `clamp` PANICS when min > max, and a series shorter than
                // MIN_VISIBLE_BARS inverted the two bounds, so the upper bound
                // is lifted first: fewer bars than the minimum simply pins the
                // width at the minimum (the extra slots stay empty).
                let upper = (total as f64).max(MIN_VISIBLE_BARS as f64);
                let max_vis = self.max_visible_bars() as f64;
                let base_count = if self.zoom_count_f64 >= MIN_VISIBLE_BARS as f64
                    && (self.zoom_count_f64 - count as f64).abs() <= 1.0
                {
                    self.zoom_count_f64
                } else {
                    count as f64
                };
                let prev_zoom_f = self.zoom_count_f64;
                let new_count_f = (base_count * scale)
                    .clamp(MIN_VISIBLE_BARS as f64, upper)
                    .min(max_vis)
                    .max(MIN_VISIBLE_BARS as f64);
                let new_count = round_py(new_count_f) as usize;
                let new_count = new_count.max(MIN_VISIBLE_BARS);
                self.zoom_count_f64 = new_count_f;
                // Re-centre on the ANCHOR, not on the chart: the offset that
                // puts `anchor_bar` back under the cursor at the new scale.
                let new_first_raw = (anchor_bar - fraction * new_count as f64).max(0.0);
                // Same right boundary as panning (never yank a view parked in
                // the empty right space back to the live-edge anchor - that
                // re-anchor WAS the "chart slides during zoom" jump).
                let new_first = self.clamp_first(new_first_raw);
                self.first = new_first;
                self.count = new_count;
                self.follow_latest = self.at_live_edge();
                if self.first == prev_first
                    && self.count == prev_count
                    && self.follow_latest == prev_follow
                {
                    let _ = prev_zoom_f;
                    return false;
                }
                chart_trace(format!(
                    "WheelZoom x={x_frac} steps={steps} before(first={prev_first},count={prev_count}) \
                     after(first={},count={})",
                    self.first, self.count
                ));
                self.refresh_crosshair();
                true
            }
            MarketAction::WheelPanX(delta_frac) => {
                // Same no-op contract as WheelZoom: panning against the
                // clamped edge (oldest bar, or newest-bar pin) changes
                // nothing and must not rebuild the scene.
                if self.bars.is_empty() || !delta_frac.is_finite() {
                    return false;
                }
                let count = self.window_size().max(1);
                let delta_bars = -f64::from(delta_frac) * count as f64;
                if delta_bars == 0.0 {
                    return false;
                }
                let (prev_first, prev_follow) = (self.first, self.follow_latest);
                // Continuous pan: the exact fractional delta moves the
                // viewport (no integer rounding — sub-bar wheel steps still
                // track the gesture instead of accumulating into jumps).
                self.first = self.clamp_first(self.first + delta_bars);
                // Follow-latest only while sitting on the live edge; a view
                // shifted into the empty right space is a manual view.
                self.follow_latest = self.at_live_edge();
                if self.first == prev_first && self.follow_latest == prev_follow {
                    return false;
                }
                self.refresh_crosshair();
                true
            }
            MarketAction::DragStart(x, y) => {
                let window = self.visible_window();
                if window.is_empty() || !x.is_finite() || !y.is_finite() {
                    return false;
                }
                self.drag_origin = Some((
                    x,
                    y,
                    self.first,
                    self.price_range(),
                    self.price_manual.is_some(),
                ));
                self.hover = None;
                true
            }
            MarketAction::DragMove(x, y) => {
                let before = (
                    self.first,
                    self.count,
                    self.follow_latest,
                    self.price_manual,
                );
                let Some((origin_x, origin_y, drag_first, (low, high), was_manual)) =
                    self.drag_origin
                else {
                    return false;
                };
                if self.bars.is_empty() || !x.is_finite() || !y.is_finite() {
                    return false;
                }
                let count = self.window_size().max(1);
                // Continuous drag: exact fractional bar-space delta from the
                // gesture ORIGIN (never per-move rounding, so no candle-to-
                // candle snapping and no accumulated integer error).
                let delta_bars = -(f64::from(x) - f64::from(origin_x)) * count as f64;
                self.first = self.clamp_first(drag_first + delta_bars);
                // Free one-sided pan: the drag may continue past the live edge
                // into the empty right space; follow-latest only ever holds at
                // the edge itself.
                self.follow_latest = self.at_live_edge();
                let span = high - low;
                if span > 0.0 {
                    let delta_y = f64::from(y) - f64::from(origin_y);
                    if delta_y.abs() > 0.04 {
                        // Explicit vertical plot drag (>=4% plot height): shift
                        // the range (and lock it manual). Small vertical wobble
                        // during a horizontal pan must never freeze Y scaling.
                        let shift = span * delta_y;
                        self.price_manual = Some((low + shift, high + shift));
                    } else if !was_manual {
                        // Horizontal-only pan: never freeze the auto Y range
                        // into a manual one — time pan/zoom must keep
                        // refitting Y until the user explicitly drags the
                        // price axis vertically (PriceDrag/PriceZoom).
                        self.price_manual = None;
                    }
                    // was_manual && horizontal-only: leave the explicit
                    // price-axis range exactly as the user set it.
                }
                chart_trace(format!(
                    "DragMove pointer=({x},{y}) origin=({origin_x},{origin_y}) \
                     before={before:?} after=({},{},{},{:?})",
                    self.first, self.count, self.follow_latest, self.price_manual
                ));
                true
            }
            MarketAction::DragEnd => {
                self.drag_origin = None;
                // Dropping on the live edge re-engages follow; a view
                // parked in the empty right space stays exactly where the user
                // released it (no snap-back, no re-centering).
                if self.at_live_edge() {
                    self.follow_latest = true;
                }
                true
            }
            MarketAction::PriceZoom(steps, y_frac) => {
                let before = self.price_manual;
                // No-op contract (see WheelZoom): zero/invalid steps or a
                // degenerate range change nothing and must not rebuild.
                if !steps.is_finite() || steps == 0.0 || !y_frac.is_finite() {
                    return false;
                }
                let prev_manual = self.price_manual;
                let (low, high) = self.price_range();
                let span = high - low;
                if span <= 0.0 {
                    return false;
                }
                let factor = PRICE_ZOOM_STEP.powf(-f64::from(steps));
                let fraction = (1.0 - f64::from(y_frac)).clamp(0.0, 1.0);
                let anchor = low + fraction * span;
                let new_span = (span * factor).max(span * 0.01);
                let new_low = anchor - fraction * new_span;
                self.price_manual = Some((new_low, new_low + new_span));
                chart_trace(format!(
                    "PriceZoom steps={steps} y={y_frac} before={before:?} after={:?}",
                    self.price_manual
                ));
                self.price_manual != prev_manual
            }
            MarketAction::PriceDrag(notches, anchor_frac) => {
                let (prev_active, prev_manual) = (self.price_drag_active, self.price_manual);
                self.price_drag_active = true;
                if !notches.is_finite() || !anchor_frac.is_finite() || notches == 0.0 {
                    return self.price_drag_active != prev_active;
                }
                // The gesture re-sends the CUMULATIVE offset from the press
                // point on every pointer-move, so applying the whole value again
                // each time compounded the zoom (1.25^n1 * 1.25^n2 ... instead of
                // 1.25^(n1+n2)). Only the step since the last event is new.
                let step = f64::from(notches) - f64::from(self.price_drag_notches);
                self.price_drag_notches = notches;
                if step == 0.0 {
                    return self.price_drag_active != prev_active;
                }
                let (low, high) = self.price_range();
                let span = high - low;
                if span <= 0.0 {
                    return self.price_drag_active != prev_active;
                }
                // legacy _drag_price_from -> _zoom_price_at(anchor_y, factor):
                // the live range zooms around the fixed press point, so the
                // price under the press cursor stays under it.
                let factor = PRICE_ZOOM_STEP.powf(step);
                let fraction = (1.0 - f64::from(anchor_frac)).clamp(0.0, 1.0);
                let anchor = low + fraction * span;
                let new_span = (span * factor).max(span * 0.01);
                let new_low = anchor - fraction * new_span;
                self.price_manual = Some((new_low, new_low + new_span));
                chart_trace(format!(
                    "PriceDrag notches={notches} anchor={anchor_frac} step={step} \
                     before={prev_manual:?} after={:?}",
                    self.price_manual
                ));
                self.price_drag_active != prev_active || self.price_manual != prev_manual
            }
            MarketAction::PriceDragEnd => {
                self.price_drag_active = false;
                self.price_drag_notches = 0.0;
                true
            }
            MarketAction::PriceReset => {
                self.price_manual = None;
                true
            }
            MarketAction::IndicatorPopup(open) => {
                self.popup_open = open;
                if !open {
                    self.popup_query.clear();
                    self.popup_category = "ALL".to_string();
                }
                true
            }
            MarketAction::IndicatorQuery(text) => {
                self.popup_query = text;
                true
            }
            MarketAction::IndicatorCategory(cat) => {
                self.popup_category = cat;
                true
            }
            MarketAction::AddIndicator(name) => {
                self.series_cache.clear();
                let key = normalize_indicator_name(&name);
                self.clear_indicator_removed(&key);
                self.mark_indicator_pending_add(&key);
                if self
                    .indicators
                    .iter()
                    .any(|e| indicator_alias_matches(e, &key))
                {
                    if key == "Vol" {
                        self.seed_default_volume_params();
                    }
                    return true;
                }
                let id = if key == "Vol" {
                    self.seed_default_volume_params();
                    "volume".to_string()
                } else {
                    String::new()
                };
                self.indicators.push(IndicatorEntry {
                    id,
                    name: key,
                    visible: true,
                    order: self.indicators.len() as i32,
                    available: true,
                    error: String::new(),
                });
                true
            }
            MarketAction::ToggleIndicatorVisible(name) => {
                self.series_cache.clear();
                let key = normalize_indicator_name(&name);
                if let Some(entry) = self
                    .indicators
                    .iter_mut()
                    .find(|e| indicator_alias_matches(e, &key))
                {
                    entry.visible = !entry.visible;
                    true
                } else {
                    false
                }
            }
            MarketAction::SettingsPopup(open, name) => {
                if !open {
                    self.settings_open = false;
                    self.settings_name.clear();
                    self.settings_rows.clear();
                    return true;
                }
                // Open only for a row that actually exists, seeded from the
                // backend's parameter specs for that indicator (defaults
                // already merged with stored overrides in the snapshot).
                let key = normalize_indicator_name(&name);
                if !self
                    .indicators
                    .iter()
                    .any(|e| indicator_alias_matches(e, &key))
                {
                    return false;
                }
                self.settings_rows = self.indicator_params.get(&key).cloned().unwrap_or_default();
                self.settings_name = key.clone();
                self.settings_open = true;
                true
            }
            MarketAction::SettingsEdit(key, value) => {
                // Local buffer only — nothing reaches the backend until SAVE.
                if let Some(row) = self.settings_rows.iter_mut().find(|r| r.key == key) {
                    if value.is_finite() {
                        row.value = clamp_and_round_setting(value, row);
                    }
                    true
                } else {
                    false
                }
            }
            MarketAction::SettingsEditText(key, raw) => {
                // Strict parse: empty, partial ("0."), or invalid text keeps the
                // prior valid f64 intact instead of silently corrupting to 0.
                if let Some(row) = self.settings_rows.iter_mut().find(|r| r.key == key) {
                    if let Some(parsed) = parse_and_clamp_setting(&raw, row) {
                        row.value = parsed;
                        return true;
                    }
                }
                false
            }
            MarketAction::SettingsStep(key, direction) => {
                if let Some(row) = self.settings_rows.iter_mut().find(|r| r.key == key) {
                    row.value = step_setting_value(row, direction);
                    true
                } else {
                    false
                }
            }
            MarketAction::ApplyIndicatorSettings(name, _payload) => {
                // Commit: the wire carries the JSON payload to the backend,
                // which stores the parameters and re-runs the indicator's
                // plots (calculation logic untouched — inputs only).
                let key = normalize_indicator_name(&name);
                let known = self
                    .indicators
                    .iter()
                    .any(|e| indicator_alias_matches(e, &key));
                if known {
                    self.series_cache.clear();
                    // Keep the retained parameter rows in lockstep with the
                    // commit so the persistence snapshot is durable immediately
                    // instead of waiting for the next backend snapshot.
                    let mut rows = self
                        .indicator_params
                        .get(&key)
                        .cloned()
                        .unwrap_or_else(|| self.settings_rows.clone());
                    for edited in &self.settings_rows {
                        if let Some(row) = rows.iter_mut().find(|r| r.key == edited.key) {
                            if edited.value.is_finite() {
                                let lo = row.min.min(row.max);
                                let hi = row.min.max(row.max);
                                row.value = edited.value.clamp(lo, hi);
                            }
                        }
                    }
                    if !rows.is_empty() {
                        self.indicator_params.insert(key.clone(), rows);
                    }
                    self.settings_open = false;
                    self.settings_name.clear();
                    self.settings_rows.clear();
                }
                known
            }
            MarketAction::ResetIndicatorSettings(name) => {
                let key = normalize_indicator_name(&name);
                if !self
                    .indicators
                    .iter()
                    .any(|e| indicator_alias_matches(e, &key))
                {
                    return false;
                }
                self.series_cache.clear();
                if key == "Vol" {
                    let defaults = default_volume_settings_rows();
                    self.settings_rows = defaults.clone();
                    self.indicator_params.insert("Vol".to_string(), defaults);
                    return true;
                }
                // The backend drops its stored overrides (a fresh snapshot re-seeds these
                // rows with the strategy defaults). The local SPEC must
                // survive: removing it emptied the panel and disabled SAVE
                // until the next snapshot, so a parameter could not be set at
                // all for the rest of the session. Keep the open panel buffer,
                // but drop the retained override rows so an immediate settings
                // save records defaults rather than resurrecting the override.
                self.settings_rows = self.indicator_params.get(&key).cloned().unwrap_or_default();
                self.indicator_params.remove(&key);
                true
            }
            MarketAction::RemoveIndicator(name) => {
                let key = normalize_indicator_name(&name);
                // The panel ROWS drive the bar: a deleted name leaves the row
                // list entirely, so no refresh / timeframe / symbol change can
                // re-list it. The backend clears its plots + state in parallel.
                if self.settings_open && self.settings_name == key {
                    self.settings_open = false;
                    self.settings_name.clear();
                    self.settings_rows.clear();
                }
                let before = self.indicators.len();
                self.indicators
                    .retain(|e| !indicator_alias_matches(e, &key));
                let removed_any = self.indicators.len() != before;
                self.clear_indicator_pending_add(&key);
                if removed_any {
                    self.mark_indicator_removed(&key);
                    self.series_cache.clear();
                }
                if key != "Vol" && !self.has_strategy_indicators() {
                    self.performance = None;
                    self.performance_series.clear();
                    self.strategy_status = StrategyStatus::default();
                    self.strategy_markers.clear();
                    self.strategy_rays.clear();
                    self.strategy_lines.clear();
                    self.strategy_text.clear();
                    self.plot_series.clear();
                    self.trade_markers.clear();
                    self.focused = None;
                    self.focused_trade = None;
                }
                removed_any
            }
            MarketAction::ShowIndicator(name) => {
                let key = normalize_indicator_name(&name);
                self.clear_indicator_removed(&key);
                self.mark_indicator_pending_add(&key);
                if let Some(entry) = self
                    .indicators
                    .iter_mut()
                    .find(|e| indicator_alias_matches(e, &key))
                {
                    entry.visible = true;
                    if key == "Vol" {
                        if entry.id.is_empty() {
                            entry.id = "volume".to_string();
                        }
                        self.seed_default_volume_params();
                    }
                } else {
                    let id = if key == "Vol" {
                        self.seed_default_volume_params();
                        "volume".to_string()
                    } else {
                        String::new()
                    };
                    self.indicators.push(IndicatorEntry {
                        id,
                        name: key,
                        visible: true,
                        order: self.indicators.len() as i32,
                        available: true,
                        error: String::new(),
                    });
                }
                true
            }
            MarketAction::HideIndicator(name) => {
                let key = normalize_indicator_name(&name);
                if let Some(entry) = self
                    .indicators
                    .iter_mut()
                    .find(|e| indicator_alias_matches(e, &key))
                {
                    entry.visible = false;
                    true
                } else {
                    false
                }
            }
            MarketAction::ClearIndicators => {
                let changed = !self.indicators.is_empty()
                    || !self.strategy_markers.is_empty()
                    || !self.strategy_rays.is_empty()
                    || !self.strategy_lines.is_empty()
                    || !self.strategy_text.is_empty();
                let removed_keys: Vec<String> = self
                    .indicators
                    .iter()
                    .map(|entry| {
                        if is_volume_entry(entry) {
                            "Vol".to_string()
                        } else {
                            normalize_indicator_name(&entry.name)
                        }
                    })
                    .collect();
                for key in &removed_keys {
                    self.clear_indicator_pending_add(key);
                    self.mark_indicator_removed(key);
                }
                self.indicators.clear();
                self.pending_indicator_adds.clear();
                self.settings_open = false;
                self.settings_name.clear();
                self.settings_rows.clear();
                self.strategy_markers.clear();
                self.strategy_rays.clear();
                self.strategy_lines.clear();
                self.strategy_text.clear();
                self.plot_series.clear();
                self.trade_markers.clear();
                self.focused = None;
                self.focused_trade = None;
                self.performance = None;
                self.strategy_status = StrategyStatus::default();
                changed
            }
            MarketAction::TradePrev | MarketAction::TradeNext | MarketAction::TradeOpen => true,
            MarketAction::CycleScaleMode => {
                self.scale_mode = self.scale_mode.cycle();
                true
            }
            MarketAction::ToggleCrosshair => {
                self.cross_visible = !self.cross_visible;
                true
            }
            MarketAction::ToggleRecoveryHealth(open) => {
                if self.recovery_health.panel_open == open {
                    false
                } else {
                    self.recovery_health.panel_open = open;
                    true
                }
            }
        }
    }

    fn apply_hover_coords(&mut self, x_frac: f32, y_frac: f32, in_volume: bool) -> bool {
        if self.bars.is_empty() || !x_frac.is_finite() || !y_frac.is_finite() {
            self.hover = None;
            return true;
        }
        let idx = self.index_at(f64::from(x_frac));
        let (low, high) = self.price_range();
        let span = high - low;
        let frac = f64::from(y_frac).clamp(0.0, 1.0);
        let price = if span > 0.0 { high - frac * span } else { high };
        self.hover = Some(MarketHover {
            index: idx,
            x_frac: x_frac.clamp(0.0, 1.0),
            y_frac: y_frac.clamp(0.0, 1.0),
            price,
            in_volume,
        });
        true
    }

    /// Remember a locally removed indicator (normalized name + any alias id)
    /// so a stale backend snapshot can never resurrect its row.
    fn mark_indicator_removed(&mut self, key: &str) {
        let mut aliases = vec![
            key.trim().to_ascii_lowercase(),
            normalize_indicator_name(key).to_ascii_lowercase(),
        ];
        if key == "Vol" {
            aliases.push("volume".to_string());
        }
        for alias in aliases {
            if !alias.is_empty() && !self.locally_removed_indicators.contains(&alias) {
                self.locally_removed_indicators.push(alias);
            }
        }
    }

    /// Forget a removal once the user explicitly re-adds/shows the indicator.
    fn clear_indicator_removed(&mut self, key: &str) {
        let aliases: Vec<String> = {
            let mut v = vec![
                key.trim().to_ascii_lowercase(),
                normalize_indicator_name(key).to_ascii_lowercase(),
            ];
            if key == "Vol" {
                v.push("volume".to_string());
            }
            v
        };
        self.locally_removed_indicators
            .retain(|g| !aliases.contains(g));
    }

    fn mark_indicator_pending_add(&mut self, key: &str) {
        let mut aliases = vec![
            key.trim().to_ascii_lowercase(),
            normalize_indicator_name(key).to_ascii_lowercase(),
        ];
        if key == "Vol" {
            aliases.push("volume".to_string());
        }
        for alias in aliases {
            if !alias.is_empty() && !self.pending_indicator_adds.contains(&alias) {
                self.pending_indicator_adds.push(alias);
            }
        }
    }

    fn clear_indicator_pending_add(&mut self, key: &str) {
        let mut aliases = vec![
            key.trim().to_ascii_lowercase(),
            normalize_indicator_name(key).to_ascii_lowercase(),
        ];
        if key == "Vol" {
            aliases.push("volume".to_string());
        }
        self.pending_indicator_adds.retain(|g| !aliases.contains(g));
    }

    fn indicator_is_pending_add(&self, entry: &IndicatorEntry) -> bool {
        let name = entry.name.trim().to_ascii_lowercase();
        let norm = normalize_indicator_name(&entry.name).to_ascii_lowercase();
        let id = entry.id.trim().to_ascii_lowercase();
        self.pending_indicator_adds.iter().any(|p| {
            (!name.is_empty() && p == &name)
                || (!norm.is_empty() && p == &norm)
                || (!id.is_empty() && p == &id)
        })
    }

    /// True when this entry was removed locally (or reported removed by the
    /// backend) and no stale snapshot row may bring it back.
    fn indicator_is_locally_removed(&self, entry: &IndicatorEntry) -> bool {
        let name_l = entry.name.trim().to_ascii_lowercase();
        let id_l = entry.id.trim().to_ascii_lowercase();
        let norm_l = normalize_indicator_name(&entry.name).to_ascii_lowercase();
        self.locally_removed_indicators
            .iter()
            .any(|g| g == &name_l || g == &id_l || g == &norm_l)
    }

    /// Attach default visible Volume indicator when not already present (fresh install).
    pub fn ensure_default_volume(&mut self) {
        self.seed_default_volume_params();
        if !self.volume_attached() {
            self.indicators.push(IndicatorEntry {
                id: "volume".to_string(),
                name: "Vol".to_string(),
                visible: true,
                order: self.indicators.len() as i32,
                available: true,
                error: String::new(),
            });
        }
    }

    pub fn volume_attached(&self) -> bool {
        self.indicators.iter().any(is_volume_entry)
    }

    pub fn volume_visible(&self) -> bool {
        self.indicators
            .iter()
            .find(|e| is_volume_entry(e))
            .map(|e| e.visible)
            .unwrap_or(false)
    }

    pub fn has_strategy_indicators(&self) -> bool {
        self.indicators.iter().any(|e| !is_volume_entry(e))
    }

    fn seed_default_volume_params(&mut self) {
        self.indicator_params
            .entry("Vol".to_string())
            .or_insert_with(default_volume_settings_rows);
    }

    pub fn volume_param_value(&self, key: &str, default: f64, lo: f64, hi: f64) -> f64 {
        let rows = self
            .indicator_params
            .get("Vol")
            .or_else(|| self.indicator_params.get("Volume"));
        rows.and_then(|list| list.iter().find(|r| r.key == key))
            .map(|r| r.value)
            .filter(|v| v.is_finite())
            .unwrap_or(default)
            .clamp(lo, hi)
    }

    pub fn volume_pane_height(&self) -> f32 {
        self.volume_param_value(
            "pane_height",
            f64::from(VOLUME_PANE_DEFAULT_H),
            f64::from(VOLUME_PANE_MIN_H),
            f64::from(VOLUME_PANE_MAX_H),
        ) as f32
    }

    pub fn volume_ma_length(&self) -> usize {
        self.volume_param_value("ma_length", 0.0, 0.0, 200.0)
            .round() as usize
    }

    pub fn volume_bar_opacity(&self) -> f32 {
        (self.volume_param_value("bar_opacity", 85.0, 25.0, 100.0) / 100.0) as f32
    }

    fn set_volume_param(&mut self, key: &str, value: f64) {
        let rows = self
            .indicator_params
            .entry("Vol".to_string())
            .or_insert_with(default_volume_settings_rows);
        if let Some(row) = rows.iter_mut().find(|r| r.key == key) {
            let lo = row.min.min(row.max);
            let hi = row.min.max(row.max);
            row.value = value.clamp(lo, hi);
        }
        if self.settings_open && self.settings_name.eq_ignore_ascii_case("Vol") {
            if let Some(row) = self.settings_rows.iter_mut().find(|r| r.key == key) {
                let lo = row.min.min(row.max);
                let hi = row.min.max(row.max);
                row.value = value.clamp(lo, hi);
            }
        }
    }

    fn refresh_crosshair(&mut self) {
        // legacy re-snaps at the stored pixel after viewport changes; the native
        // screen re-reports on the next pointer move, so clearing is honest.
        self.hover = None;
    }

    /// Build the SAVE payload (indicator name, JSON object) from the local
    /// edit buffer. ``None`` when no settings panel is open. The JSON only
    /// carries numbers — keys/labels live in the specs, never here.
    ///
    /// The key is escaped through `serde_json::to_string`, never pasted raw
    /// between quotes: a key containing `"` or `\` would otherwise produce
    /// malformed JSON and the whole settings save would be rejected by the
    /// backend parser. A value that cannot be represented as a JSON number
    /// is omitted rather than written as `NaN` (which is not valid JSON).
    pub fn settings_payload(&self) -> Option<(String, String)> {
        if !self.settings_open || self.settings_name.is_empty() {
            return None;
        }
        let name = self.settings_name.clone();
        let mut map = serde_json::Map::new();
        for row in self.settings_rows.iter() {
            if !row.value.is_finite() {
                continue;
            }
            // serde_json::Number::from_f64 is the only f64 → JSON conversion
            // that stays valid for every finite value (it refuses inf/NaN).
            if let Some(number) = serde_json::Number::from_f64(row.value) {
                map.insert(row.key.clone(), serde_json::Value::Number(number));
            }
        }
        let json = serde_json::to_string(&serde_json::Value::Object(map))
            .unwrap_or_else(|_| "{}".to_string());
        Some((name, json))
    }

    /// Slint-reported interaction: apply optimistically, then queue the wire
    /// string for the legacy host when the action names backend behavior.
    /// Returns false when the action names something unknown.
    pub fn interact(&mut self, wire: &str, action: MarketAction) -> bool {
        let backend_owned = matches!(
            action,
            MarketAction::SelectSymbol(_)
                | MarketAction::SelectPrevSymbol
                | MarketAction::SelectNextSymbol
                | MarketAction::SelectTimeframe(_)
                | MarketAction::AddWatchlist
                | MarketAction::RemoveWatchlist
                | MarketAction::SelectWatchlist(_)
                | MarketAction::ResetView
                | MarketAction::AddIndicator(_)
                | MarketAction::ToggleIndicatorVisible(_)
                | MarketAction::ApplyIndicatorSettings(_, _)
                | MarketAction::ResetIndicatorSettings(_)
                | MarketAction::RemoveIndicator(_)
                | MarketAction::ShowIndicator(_)
                | MarketAction::HideIndicator(_)
                | MarketAction::ClearIndicators
                | MarketAction::ResizeVolumePaneEnd
                | MarketAction::TradePrev
                | MarketAction::TradeNext
                | MarketAction::TradeOpen
        );
        if !self.apply(action) {
            return false;
        }
        if backend_owned {
            self.queue_pending(wire);
        }
        true
    }

    /// Queue one backend wire string, honouring the queue cap.
    ///
    /// A full queue used to swallow the wire SILENTLY: the UI had already
    /// applied its optimistic change, so the row appeared to toggle while the
    /// backend never heard about it — a permanent, invisible divergence. The
    /// drop is now counted in `dropped_pending_actions` and logged, so the
    /// condition is observable instead of pretending success.
    fn queue_pending(&mut self, wire: &str) {
        // Latest-selection-wins coalescing ONLY for direct symbol/timeframe
        // selections (never cumulative arrow steps, indicator, download, or
        // any trading/risk/order/safety command).
        if wire.starts_with("symbol:select:") {
            let before = self.pending_actions.len();
            self.pending_actions
                .retain(|w| !w.starts_with("symbol:select:"));
            self.coalesced_nav_actions += (before - self.pending_actions.len()) as u64;
        } else if wire.starts_with("timeframe:select:") {
            let before = self.pending_actions.len();
            self.pending_actions
                .retain(|w| !w.starts_with("timeframe:select:"));
            self.coalesced_nav_actions += (before - self.pending_actions.len()) as u64;
        } else if wire == "reset" {
            let before = self.pending_actions.len();
            self.pending_actions.retain(|w| w != "reset");
            self.coalesced_nav_actions += (before - self.pending_actions.len()) as u64;
        }
        if self.pending_actions.len() < PENDING_ACTIONS_CAP {
            self.pending_actions.push(wire.to_string());
            return;
        }
        self.dropped_pending_actions += 1;
        eprintln!(
            "market: pending-action queue full ({PENDING_ACTIONS_CAP} entries) — dropped '{wire}' ({} dropped total)",
            self.dropped_pending_actions
        );
    }

    /// Apply a Historical-Download console action; when it names backend
    /// behavior the returned wire is queued for the legacy host to replay on the
    /// retained panel/manager. Pure view moves (calendar paging, filter, chip
    /// toggles handled locally) produce no wire.
    pub fn interact_download(&mut self, action: DownloadAction) {
        let was_open = self.download.open;
        let is_wl_pick = matches!(&action, DownloadAction::SelectWatchlist(_));
        if let Some(wire) = self.download.apply(action) {
            self.queue_pending(&wire);
        }
        if !was_open && self.download.open {
            self.sync_download_from_market(true);
        } else if is_wl_pick {
            self.sync_download_from_market(false);
        }
    }

    /// Compare two symbols with the left MARKET list comparator (pinned first,
    /// then active sort direction A-Z / Z-A).
    fn compare_watch_symbols(&self, a: &str, b: &str) -> std::cmp::Ordering {
        let a_pin = self
            .pinned_symbols
            .iter()
            .any(|p| p == &normalize_watch_symbol(a));
        let b_pin = self
            .pinned_symbols
            .iter()
            .any(|p| p == &normalize_watch_symbol(b));
        match b_pin.cmp(&a_pin) {
            std::cmp::Ordering::Equal => {
                if self.sort_ascending {
                    a.cmp(b)
                } else {
                    b.cmp(a)
                }
            }
            other => other,
        }
    }

    /// Full ordered symbol list for a MARKET watchlist (All Symbols, custom,
    /// or strategy-backed) using the exact same ordering as `listed_symbols()`.
    pub fn full_watchlist_symbols(&self, list_name: &str) -> Vec<String> {
        let mut syms: Vec<String> = if list_name == ALL_SYMBOLS_WATCHLIST {
            self.symbols.iter().map(|s| s.symbol.clone()).collect()
        } else if let Some(items) = self
            .watchlist_symbols
            .get(list_name)
            .filter(|v| !v.is_empty())
        {
            items.clone()
        } else if let Some(strat) = self.strategy_stocks.iter().find(|s| s.name == list_name) {
            strat.symbols.clone()
        } else {
            self.watchlist_symbols
                .get(list_name)
                .cloned()
                .unwrap_or_default()
        };
        syms.sort_by(|a, b| self.compare_watch_symbols(a, b));
        syms.dedup();
        syms
    }

    /// Synchronize active MARKET watchlist, custom watchlists, and strategy
    /// watchlists into `self.download` without ever shrinking `download.symbols`
    /// or overriding the independent backend stock sources (`NSE Symbols`,
    /// `VAYREN Symbols`, saved strategies) once initialized.
    pub fn sync_download_from_market(&mut self, follow_active: bool) {
        if self.download.is_active() {
            return;
        }
        // When backend multi-source options are live, NEVER let MARKET's active
        // watchlist override the user's Download source (`NSE Symbols`,
        // `VAYREN Symbols`, or a strategy). Keep only `VAYREN Symbols`'s
        // optimistic count/symbols in sync when it is active.
        if !self.download.source_options.is_empty() {
            let vayren_syms = self.full_watchlist_symbols(ALL_SYMBOLS_WATCHLIST);
            let vayren_count = vayren_syms.len();
            if let Some(opt) = self
                .download
                .source_options
                .iter_mut()
                .find(|o| !o.is_header && (o.kind == "vayren" || o.id == "VAYREN Symbols"))
            {
                opt.count_text = format!("({})", vayren_count);
            }
            if self.download.watchlist_name == "VAYREN Symbols" && !vayren_syms.is_empty() {
                self.download.symbols = vayren_syms.clone();
                self.download.total_available = Some(vayren_count as i32);
                self.download
                    .selected
                    .retain(|s| vayren_syms.iter().any(|x| x == s));
            }
            return;
        }
        let mut names = vec![ALL_SYMBOLS_WATCHLIST.to_string()];
        for w in self.custom_watchlists() {
            if !names.iter().any(|n| n.eq_ignore_ascii_case(&w)) {
                names.push(w);
            }
        }
        for sw in &self.strategy_stocks {
            if !sw.name.is_empty() && !names.iter().any(|n| n.eq_ignore_ascii_case(&sw.name)) {
                names.push(sw.name.clone());
            }
        }
        self.download.watchlists = names;
        let prev_name = self.download.watchlist_name.clone();
        if follow_active {
            // Only mirror MARKET active watchlist when it is a specific named
            // list OR no backend master universe has loaded yet.
            if self.active_watchlist != ALL_SYMBOLS_WATCHLIST
                || self.download.total_available.is_none()
            {
                self.download.watchlist_name = self.active_watchlist.clone();
            }
        }
        let target = self.download.watchlist_name.clone();
        let allow_market_all = self.download.total_available.is_none();
        let has_resolved_source = if target == ALL_SYMBOLS_WATCHLIST {
            allow_market_all && !self.symbols.is_empty()
        } else {
            true
        };
        if has_resolved_source {
            let syms = self.full_watchlist_symbols(&target);
            self.download.symbols = syms.clone();
            if target != prev_name {
                self.download.selected.clear();
            } else {
                self.download
                    .selected
                    .retain(|s| syms.iter().any(|x| x == s));
            }
        }
    }

    /// JSON wire payload syncing VAYREN Symbols (MARKET All Symbols), custom
    /// watchlists, and strategy watchlists cleanly without mixing NSE Master.
    pub fn download_watchlist_sync_wire(&self) -> String {
        let mut entries = Vec::new();
        let vayren_syms = self.full_watchlist_symbols(ALL_SYMBOLS_WATCHLIST);
        entries.push(serde_json::json!({
            "name": "VAYREN Symbols",
            "kind": "vayren",
            "symbols": vayren_syms,
        }));
        for w in self.custom_watchlists() {
            if self
                .strategy_stocks
                .iter()
                .any(|s| s.name.eq_ignore_ascii_case(&w))
                && self
                    .watchlist_symbols
                    .get(&w)
                    .is_none_or(|items| items.is_empty())
            {
                continue;
            }
            let syms = self.full_watchlist_symbols(&w);
            entries.push(serde_json::json!({"name": w, "kind": "custom", "symbols": syms}));
        }
        for sw in &self.strategy_stocks {
            let has_non_empty_custom = self.custom_watchlists().iter().any(|c| {
                c.eq_ignore_ascii_case(&sw.name)
                    && self
                        .watchlist_symbols
                        .get(c)
                        .is_some_and(|items| !items.is_empty())
            });
            if !has_non_empty_custom {
                let syms = self.full_watchlist_symbols(&sw.name);
                entries.push(serde_json::json!({
                    "name": sw.name,
                    "kind": "strategy",
                    "symbols": syms,
                }));
            }
        }
        let payload = serde_json::json!({
            "active_watchlist": serde_json::Value::Null,
            "watchlists": entries,
        });
        format!("dl:sync-watchlists:{payload}")
    }

    pub fn ensure_all_symbols_first(&mut self) {
        let mut custom = Vec::new();
        for w in std::mem::take(&mut self.watchlists) {
            let norm = normalize_watchlist_name(&w);
            if !norm.is_empty()
                && norm != ALL_SYMBOLS_WATCHLIST
                && !custom
                    .iter()
                    .any(|c: &String| c.eq_ignore_ascii_case(&norm))
            {
                custom.push(norm);
            }
        }
        let mut ordered = vec![ALL_SYMBOLS_WATCHLIST.to_string()];
        ordered.extend(custom);
        self.watchlists = ordered;
        let active_norm = normalize_watchlist_name(&self.active_watchlist);
        if self.watchlists.iter().any(|w| w == &active_norm) {
            self.active_watchlist = active_norm;
        } else {
            self.active_watchlist = ALL_SYMBOLS_WATCHLIST.to_string();
        }
    }

    fn ensure_custom_watchlist(&mut self, name: &str) {
        self.ensure_all_symbols_first();
        if !self.watchlists.iter().any(|w| w == name) {
            self.watchlists.push(name.to_string());
        }
        self.watchlist_symbols.entry(name.to_string()).or_default();
    }

    pub fn custom_watchlists(&self) -> Vec<String> {
        self.watchlists
            .iter()
            .filter(|w| w.as_str() != ALL_SYMBOLS_WATCHLIST)
            .cloned()
            .collect()
    }

    fn default_strategy_name(&self) -> String {
        self.strategy_stocks
            .iter()
            .find(|s| s.name.eq_ignore_ascii_case("OBR C1C4"))
            .or_else(|| self.strategy_stocks.first())
            .map(|s| s.name.clone())
            .unwrap_or_default()
    }

    fn effective_add_target(&self) -> String {
        let typed = normalize_watchlist_name(&self.add_popup_new_list_name);
        if self.add_popup_creating_list && !typed.is_empty() && typed != ALL_SYMBOLS_WATCHLIST {
            return typed;
        }
        let target = normalize_watchlist_name(&self.add_popup_target);
        if target.is_empty() || target == ALL_SYMBOLS_WATCHLIST {
            String::new()
        } else {
            target
        }
    }

    pub fn is_in_list(&self, list_name: &str, sym: &str) -> bool {
        let norm_sym = normalize_watch_symbol(sym);
        if list_name == ALL_SYMBOLS_WATCHLIST {
            return self
                .symbols
                .iter()
                .any(|s| normalize_watch_symbol(&s.symbol) == norm_sym);
        }
        self.watchlist_symbols
            .get(list_name)
            .is_some_and(|items| items.iter().any(|s| s == &norm_sym))
    }

    fn prune_add_popup_checked(&mut self) {
        let target = self.effective_add_target();
        if target.is_empty() {
            return;
        }
        if let Some(items) = self.watchlist_symbols.get(&target) {
            self.add_popup_checked
                .retain(|s| !items.iter().any(|existing| existing == s));
        }
    }

    /// Restore persisted watchlists, active list, selected symbol, and pins from UiSettings.
    pub fn restore_watchlist_settings(
        &mut self,
        watchlists: Vec<(String, Vec<String>)>,
        active_watchlist: Option<String>,
        selected_symbol: Option<String>,
        pinned_symbols: Vec<String>,
    ) {
        self.watchlist_symbols.clear();
        let mut names = vec![ALL_SYMBOLS_WATCHLIST.to_string()];
        for (raw_name, raw_symbols) in watchlists {
            let name = normalize_watchlist_name(&raw_name);
            if name.is_empty() || name == ALL_SYMBOLS_WATCHLIST {
                continue;
            }
            if !names.iter().any(|w| w.eq_ignore_ascii_case(&name)) {
                names.push(name.clone());
            }
            let entry = self.watchlist_symbols.entry(name).or_default();
            for raw_sym in raw_symbols {
                let sym = normalize_watch_symbol(&raw_sym);
                if !sym.is_empty() && !entry.iter().any(|s| s == &sym) {
                    entry.push(sym);
                }
            }
        }
        self.watchlists = names;

        let mut clean_pins = Vec::new();
        for raw_pin in pinned_symbols {
            let sym = normalize_watch_symbol(&raw_pin);
            if !sym.is_empty() && !clean_pins.iter().any(|p| p == &sym) {
                clean_pins.push(sym);
            }
        }
        self.pinned_symbols = clean_pins;

        if let Some(active) = active_watchlist {
            let norm = normalize_watchlist_name(&active);
            if self.watchlists.iter().any(|w| w == &norm) {
                self.active_watchlist = norm;
            } else {
                self.active_watchlist = ALL_SYMBOLS_WATCHLIST.to_string();
            }
        } else {
            self.active_watchlist = ALL_SYMBOLS_WATCHLIST.to_string();
        }

        if let Some(sym) = selected_symbol {
            let clean = normalize_watch_symbol(&sym);
            if !clean.is_empty() {
                self.selected_symbol = clean;
            }
        }
        self.ensure_all_symbols_first();
        self.sync_download_from_market(true);
    }

    /// Export custom watchlists, active list, selected symbol, and pins for UiSettings.
    pub fn export_watchlist_settings(
        &self,
    ) -> (Vec<(String, Vec<String>)>, String, String, Vec<String>) {
        let mut custom = Vec::new();
        for name in &self.watchlists {
            if name == ALL_SYMBOLS_WATCHLIST {
                continue;
            }
            let symbols = self
                .watchlist_symbols
                .get(name)
                .cloned()
                .unwrap_or_default();
            custom.push((name.clone(), symbols));
        }
        (
            custom,
            self.active_watchlist.clone(),
            self.selected_symbol.clone(),
            self.pinned_symbols.clone(),
        )
    }

    fn entry_for_symbol(&self, sym: &str) -> WatchEntry {
        let norm = normalize_watch_symbol(sym);
        if let Some(found) = self
            .symbols
            .iter()
            .find(|s| normalize_watch_symbol(&s.symbol) == norm)
        {
            return found.clone();
        }
        WatchEntry {
            symbol: norm,
            price: None,
            change_pct: None,
            trend: Vec::new(),
        }
    }

    pub fn add_popup_candidates(&self) -> Vec<AddStockRow> {
        let target = self.effective_add_target();
        let target_set: &[String] = self
            .watchlist_symbols
            .get(&target)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        let make_row = |entry: WatchEntry| -> AddStockRow {
            let sym = normalize_watch_symbol(&entry.symbol);
            let already_added = !target.is_empty() && target_set.iter().any(|s| s == &sym);
            let checked = !already_added && self.add_popup_checked.iter().any(|s| s == &sym);
            AddStockRow {
                symbol: sym,
                price: entry
                    .price
                    .map(fmt_price)
                    .unwrap_or_else(|| "N/A".to_string()),
                change: fmt_signed_pct(entry.change_pct),
                tone: tone_of_change(entry.change_pct),
                already_added,
                checked,
            }
        };

        if self.add_popup_mode == "strategy" {
            let strat_syms: &[String] = self
                .strategy_stocks
                .iter()
                .find(|s| s.name == self.add_popup_strategy)
                .map(|s| s.symbols.as_slice())
                .unwrap_or(&[]);
            return strat_syms
                .iter()
                .map(|sym| make_row(self.entry_for_symbol(sym)))
                .collect();
        }

        let needle = self.add_popup_search.trim().to_lowercase();
        let mut entries: Vec<&WatchEntry> = self
            .symbols
            .iter()
            .filter(|s| needle.is_empty() || s.symbol.to_lowercase().contains(&needle))
            .collect();
        entries.sort_by(|a, b| a.symbol.cmp(&b.symbol));
        entries.into_iter().cloned().map(make_row).collect()
    }

    /// Filtered + sorted watchlist rows for the active list (pins stay on top).
    pub fn listed_symbols(&self) -> Vec<WatchEntry> {
        let needle = self.filter.trim().to_lowercase();
        let mut rows: Vec<WatchEntry> = if self.active_watchlist == ALL_SYMBOLS_WATCHLIST {
            self.symbols
                .iter()
                .filter(|s| needle.is_empty() || s.symbol.to_lowercase().contains(&needle))
                .cloned()
                .collect()
        } else {
            self.watchlist_symbols
                .get(&self.active_watchlist)
                .filter(|v| !v.is_empty())
                .map(|syms| {
                    syms.iter()
                        .filter(|sym| needle.is_empty() || sym.to_lowercase().contains(&needle))
                        .map(|sym| self.entry_for_symbol(sym))
                        .collect()
                })
                .unwrap_or_else(|| {
                    self.strategy_stocks
                        .iter()
                        .find(|s| s.name == self.active_watchlist)
                        .map(|s| {
                            s.symbols
                                .iter()
                                .filter(|sym| {
                                    needle.is_empty() || sym.to_lowercase().contains(&needle)
                                })
                                .map(|sym| self.entry_for_symbol(sym))
                                .collect()
                        })
                        .unwrap_or_default()
                })
        };
        rows.sort_by(|a, b| self.compare_watch_symbols(&a.symbol, &b.symbol));
        rows
    }

    /// Whether the chart region has something real to draw for the active series.
    pub fn has_data(&self) -> bool {
        !self.bars_stale && self.status == MarketStatus::Ready && !self.visible_window().is_empty()
    }
}

/// Round half to even — Python `round()` semantics. The legacy widget
/// computes every viewport index with Python `round`, so an exact .5 must
/// settle on the even neighbor rather than away from zero (Rust's
/// `f64::round`), otherwise pan/zoom anchors drift off-by-one from the old
/// Market on the same input.
fn round_py(value: f64) -> f64 {
    if !value.is_finite() {
        return value;
    }
    let floor = value.floor();
    let diff = value - floor;
    if diff < 0.5 {
        floor
    } else if diff > 0.5 {
        floor + 1.0
    } else {
        // exact half → nearest even (matches Python round, incl. negatives).
        // The parity test is done on the f64 (`floor % 2.0 == 0.0`) instead of
        // a `floor as i64` cast: outside i64 range that cast SATURATES to
        // i64::MAX/MIN, whose parity is an artifact of the clamp rather than
        // of the value, and the answer silently flips to the wrong neighbour.
        if is_even_f64(floor) {
            floor
        } else {
            floor + 1.0
        }
    }
}

/// True when this whole-valued f64 is an even integer. Only meaningful for
/// integral values; parity is decided on the double itself so no integer cast
/// (and therefore no saturation) can influence the result.
fn is_even_f64(value: f64) -> bool {
    value % 2.0 == 0.0
}

/// legacy name normalization: "Volume" renders as "Vol".
pub fn normalize_indicator_name(name: &str) -> String {
    if name.eq_ignore_ascii_case("volume") {
        "Vol".to_string()
    } else {
        name.to_string()
    }
}

pub fn is_volume_entry(entry: &IndicatorEntry) -> bool {
    entry.id.eq_ignore_ascii_case("volume")
        || entry.name.eq_ignore_ascii_case("vol")
        || entry.name.eq_ignore_ascii_case("volume")
}

/// True when `entry` is the indicator a (normalized) action key names.
/// Volume additionally matches by its `volume` id / `Volume` alias so a row
/// restored under any legacy spelling still hides/removes/settings correctly.
fn indicator_alias_matches(entry: &IndicatorEntry, key: &str) -> bool {
    entry.name.eq_ignore_ascii_case(key) || (key == "Vol" && is_volume_entry(entry))
}

pub fn clamp_and_round_setting(value: f64, row: &SettingsRow) -> f64 {
    let lo = row.min.min(row.max);
    let hi = row.min.max(row.max);
    let clamped = value.clamp(lo, hi);
    let dec = row.decimals.clamp(0, 6);
    if dec == 0 {
        clamped.round()
    } else {
        let scale = 10_f64.powi(dec);
        let rounded = (clamped * scale).round() / scale;
        if rounded == 0.0 {
            0.0
        } else {
            rounded.clamp(lo, hi)
        }
    }
}

/// Strictly parse manual numeric input without ever turning invalid/blank text into 0.
pub fn parse_and_clamp_setting(raw: &str, row: &SettingsRow) -> Option<f64> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let val = trimmed.parse::<f64>().ok()?;
    if !val.is_finite() {
        return None;
    }
    Some(clamp_and_round_setting(val, row))
}

/// Increment or decrement a parameter by its declared decimal step (zero float drift).
pub fn step_setting_value(row: &SettingsRow, direction: i32) -> f64 {
    let step = if row.step.is_finite() && row.step > 0.0 {
        row.step
    } else if row.decimals > 0 {
        10_f64.powi(-row.decimals.clamp(0, 6))
    } else {
        1.0
    };
    clamp_and_round_setting(row.value + (direction as f64) * step, row)
}

/// Format an `f64` parameter cleanly at its declared precision (never integer-truncated).
pub fn format_setting_value(value: f64, decimals: i32) -> String {
    if !value.is_finite() {
        return "0".to_string();
    }
    let dec = decimals.clamp(0, 6);
    if dec == 0 {
        return (value.round() as i64).to_string();
    }
    let scale = 10_f64.powi(dec);
    let rounded = (value * scale).round() / scale;
    if rounded == 0.0 {
        return "0".to_string();
    }
    let raw = format!("{rounded:.prec$}", prec = dec as usize);
    let trimmed = raw.trim_end_matches('0').trim_end_matches('.');
    if trimmed.is_empty() || trimmed == "-0" {
        "0".to_string()
    } else {
        trimmed.to_string()
    }
}

pub fn default_volume_settings_rows() -> Vec<SettingsRow> {
    vec![
        SettingsRow {
            key: "pane_height".to_string(),
            label: "Pane Height (px)".to_string(),
            value: f64::from(VOLUME_PANE_DEFAULT_H),
            min: f64::from(VOLUME_PANE_MIN_H),
            max: f64::from(VOLUME_PANE_MAX_H),
            step: 4.0,
            decimals: 0,
        },
        SettingsRow {
            key: "ma_length".to_string(),
            label: "Volume MA Length".to_string(),
            value: 0.0,
            min: 0.0,
            max: 200.0,
            step: 1.0,
            decimals: 0,
        },
        SettingsRow {
            key: "bar_opacity".to_string(),
            label: "Bar Opacity (%)".to_string(),
            value: 85.0,
            min: 25.0,
            max: 100.0,
            step: 5.0,
            decimals: 0,
        },
    ]
}

fn bar_is_vol_unverified(state: &MarketState, bar: &MarketBar) -> bool {
    state.live_volume_unverified && state.provisional_bar_time.as_deref() == Some(bar.time.as_str())
}

fn volume_sma_at(state: &MarketState, idx: usize, length: usize) -> Option<f64> {
    if length == 0 || idx >= state.bars.len() || idx + 1 < length {
        return None;
    }
    let start = idx + 1 - length;
    let mut sum = 0.0f64;
    for bar in &state.bars[start..=idx] {
        if bar_is_vol_unverified(state, bar) || !bar.volume.is_finite() {
            return None;
        }
        sum += bar.volume.max(0.0);
    }
    Some(sum / length as f64)
}

/// Grouped 2dp price (`2,451.10`); non-finite renders `N/A`, never invents.
pub fn fmt_price(value: f64) -> String {
    fmt_price_prec(value, 2)
}

/// Grouped price with explicit decimals (adaptive axis precision,
/// TradingView parity: the tick step decides the decimals so 50-steps
/// read "1,200.00" while 0.005-steps keep "1.200").
pub fn fmt_price_prec(value: f64, decimals: usize) -> String {
    if !value.is_finite() {
        return "N/A".to_string();
    }
    let decimals = decimals.min(6);
    let negative = value < 0.0;
    let rounded = format!("{:.decimals$}", value.abs());
    let (int_part, frac_part) = match rounded.split_once('.') {
        Some((i, f)) => (i, f),
        None => (rounded.as_str(), ""),
    };
    let chars: Vec<char> = int_part.chars().collect();
    let mut grouped = String::new();
    for (i, ch) in chars.iter().enumerate() {
        if i > 0 && (chars.len() - i) % 3 == 0 {
            grouped.push(',');
        }
        grouped.push(*ch);
    }
    if decimals == 0 {
        format!("{}{}", if negative { "-" } else { "" }, grouped)
    } else {
        format!(
            "{}{}.{}",
            if negative { "-" } else { "" },
            grouped,
            frac_part
        )
    }
}

/// Decimals that keep the tick step readable: steps ≥ 1 stay at the
/// product-standard 2dp; sub-1 steps gain exactly the decimals they need.
fn step_decimals(step: f64) -> usize {
    if !step.is_finite() || step <= 0.0 {
        return 2;
    }
    let mut dec = 0usize;
    let mut s = step;
    while s < 1.0 && dec < 5 {
        s *= 10.0;
        dec += 1;
    }
    dec.max(2)
}

/// Signed 2dp percent (`+1.24%`); absent renders `N/A`.
pub fn fmt_signed_pct(value: Option<f64>) -> String {
    match value {
        Some(v) if v.is_finite() => format!("{:+.2}%", v),
        _ => "N/A".to_string(),
    }
}

/// Grouped integer (`1,240,500`); used for counts.
///
/// A value that does not fit `i64` is NOT silently saturated (a saturated
/// cast renders a plausible-looking but wrong number, e.g. 1e30 → a
/// 19-digit constant). Such a value is unmeasurable as a count, so it renders
/// the same honest `N/A` as a non-finite one.
pub fn fmt_int(value: f64) -> String {
    let Some(rounded) = bounded_i64(value.round()) else {
        return "N/A".to_string();
    };
    let negative = rounded < 0;
    let digits: Vec<char> = rounded.unsigned_abs().to_string().chars().collect();
    let mut grouped = String::new();
    for (i, ch) in digits.iter().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            grouped.push(',');
        }
        grouped.push(*ch);
    }
    format!("{}{}", if negative { "-" } else { "" }, grouped)
}

/// Compact TradingView-style volume label (`795`, `5.62K`, `26.84K`, `122K`,
/// `1.04M`, `20M`, `2.5B`): strips trailing fractional zeros and carries across
/// unit boundaries when rounding reaches `1000.00`.
pub fn fmt_volume(value: f64) -> String {
    if !value.is_finite() {
        return "N/A".to_string();
    }
    let sign = if value < 0.0 { "-" } else { "" };
    let v = value.abs();
    let format_unit = |scaled: f64, suffix: &str| -> String {
        let mut s = format!("{scaled:.2}");
        if s.contains('.') {
            while s.ends_with('0') {
                s.pop();
            }
            if s.ends_with('.') {
                s.pop();
            }
        }
        format!("{sign}{s}{suffix}")
    };
    if v >= 999_995_000.0 {
        format_unit(v / 1e9, "B")
    } else if v >= 999_995.0 {
        format_unit(v / 1e6, "M")
    } else if v >= 1e3 {
        format_unit(v / 1e3, "K")
    } else {
        // Below 1e3 the double is comfortably inside i64, but the cast is
        // still bounded so no future threshold change can reintroduce a
        // saturating cast here.
        match bounded_i64(value.round()) {
            Some(n) => format!("{n}"),
            None => "N/A".to_string(),
        }
    }
}

/// `f64 → i64` without saturation: `None` when the rounded value does not fit
/// the integer range (a saturating `as i64` would report a plausible but
/// wrong number, so callers render honest absence instead).
fn bounded_i64(value: f64) -> Option<i64> {
    if !value.is_finite() || value < i64::MIN as f64 || value > i64::MAX as f64 {
        return None;
    }
    Some(value as i64)
}

/// Short axis timestamp (`2024-01-02 09:15` from ISO input, else passthrough).
pub fn short_time(stamp: &str) -> String {
    let cleaned = stamp.replace('T', " ");
    if cleaned.len() > 16 {
        cleaned[..16].to_string()
    } else {
        cleaned
    }
}

/// Approximate day index from a `YYYY-MM-DD` prefix of a bar stamp: enough
/// to tell a one-day span from a multi-day span without calendar math.
fn approx_day_index(date_part: &str) -> i64 {
    let y = date_part
        .get(..4)
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0);
    let m = date_part
        .get(5..7)
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0);
    let d = date_part
        .get(8..10)
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0);
    y * 372 + m * 31 + d
}

/// Adaptive axis timestamp formatting (Problem 2):
/// - Intraday (1m, 5m, 15m, 1h): clean times like `09:15`, `10:30`, `14:45`
/// - Daily (1D): clean dates like `Jun 10`, `Jun 11`, `Jun 12`
/// - Multi-day intraday windows: date labels for every bar — the HH:MM
///   stamp repeats across days and would read as garbage
/// - Macro / Multi-month (1W, 1M, or window > 3 months): clean `Jun 2026`
pub fn format_axis_time_precomputed(
    stamp: &str,
    timeframe: &str,
    multi_day_span: bool,
    span_macro: bool,
) -> String {
    let cleaned = stamp.replace('T', " ");
    let cleaned = cleaned.trim();
    if cleaned.len() < 10 {
        return short_time(stamp);
    }
    let parts: Vec<&str> = cleaned.split_whitespace().collect();
    let date_part = parts.first().copied().unwrap_or("");
    let time_part = parts.get(1).copied().unwrap_or("");

    let date_segs: Vec<&str> = date_part.split('-').collect();
    if date_segs.len() < 3 {
        return short_time(stamp);
    }
    let year = date_segs[0];
    let month = date_segs[1];
    let day = date_segs[2];

    let month_name = match month {
        "01" => "Jan",
        "02" => "Feb",
        "03" => "Mar",
        "04" => "Apr",
        "05" => "May",
        "06" => "Jun",
        "07" => "Jul",
        "08" => "Aug",
        "09" => "Sep",
        "10" => "Oct",
        "11" => "Nov",
        "12" => "Dec",
        _ => month,
    };

    let tf = timeframe.trim().to_lowercase();
    let is_explicit_macro = tf == "1w"
        || tf == "1m" && timeframe == "1M"
        || tf == "1y"
        || tf == "w"
        || tf == "m" && timeframe == "M";
    let is_explicit_daily = tf == "1d" || tf == "d" || tf == "day" || tf == "daily";
    let is_explicit_intraday = tf.ends_with('m') && timeframe != "1M" && timeframe != "M"
        || tf.ends_with('h')
        || tf.ends_with('s')
        || tf.contains("min")
        || tf.contains("sec")
        || tf.contains("hour");
    let has_intraday_time =
        !time_part.is_empty() && time_part != "00:00" && time_part != "00:00:00";
    let multi_day = !is_explicit_macro && !is_explicit_daily && multi_day_span;
    let day_num = day
        .parse::<u32>()
        .map(|d| d.to_string())
        .unwrap_or_else(|_| day.to_string());

    if is_explicit_macro || span_macro {
        format!("{month_name} {year}")
    } else if multi_day {
        format!("{month_name} {day_num}")
    } else if is_explicit_intraday || (has_intraday_time && !is_explicit_daily) {
        if time_part.len() >= 5 {
            time_part[..5].to_string()
        } else {
            format!("{month_name} {day}")
        }
    } else {
        format!("{month_name} {day_num}")
    }
}

pub fn format_axis_time(stamp: &str, timeframe: &str, window: &[MarketBar]) -> String {
    let (multi_day_span, span_macro) = window_time_span_flags(window);
    format_axis_time_precomputed(stamp, timeframe, multi_day_span, span_macro)
}

fn window_time_span_flags(window: &[MarketBar]) -> (bool, bool) {
    if window.len() < 2 {
        return (false, false);
    }
    let first_date = window.first().map(|b| b.time.as_str()).unwrap_or("");
    let last_date = window.last().map(|b| b.time.as_str()).unwrap_or("");
    let multi_day_span = approx_day_index(last_date) - approx_day_index(first_date) >= 2;
    let y1 = first_date
        .get(..4)
        .and_then(|s| s.parse::<i32>().ok())
        .unwrap_or(0);
    let y2 = last_date
        .get(..4)
        .and_then(|s| s.parse::<i32>().ok())
        .unwrap_or(0);
    let m1 = first_date
        .get(5..7)
        .and_then(|s| s.parse::<i32>().ok())
        .unwrap_or(0);
    let m2 = last_date
        .get(5..7)
        .and_then(|s| s.parse::<i32>().ok())
        .unwrap_or(0);
    let span_macro = (y2 - y1) * 12 + (m2 - m1) >= 3;
    (multi_day_span, span_macro)
}

/// Compact adaptive crosshair timestamp (TradingView parity):
/// intraday frames read `17 Jul 2026 09:45`, daily and above read
/// `17 Jul 2026` — no weekday, no short-year, no filler spaces, so the
/// axis badge stays small at every zoom.
/// One timeframe expressed in whole minutes (`15m` -> 15, `1h` -> 60,
/// `1D` -> 1440, `1W` -> 10080). `None` for anything this chart does not
/// price, so the future-area time badge can say "unknown" instead of
/// guessing a step.
fn timeframe_minutes(timeframe: &str) -> Option<i64> {
    let tf = timeframe.trim();
    let split = tf.find(|c: char| !c.is_ascii_digit()).unwrap_or(tf.len());
    let (digits, unit) = tf.split_at(split);
    let n: i64 = digits.parse().ok()?;
    let per_unit = match unit {
        "" | "m" => 1,
        "h" => 60,
        "D" | "d" => 1440,
        "W" | "w" => 10080,
        _ => return None,
    };
    Some(n * per_unit)
}

/// Days since 1970-01-01 for a proleptic Gregorian date (std-only civil-days
/// arithmetic - the same well-known algorithm the Lab date range uses).
fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if m > 2 { m - 3 } else { m + 9 };
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Inverse of [`days_from_civil`]: (year, month, day) for a day count.
fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// Shift an ISO-ish bar stamp by whole minutes, preserving the input shape
/// (`T` separator, seconds present or not). `None` when the stamp is not a
/// parseable date-time - the caller then leaves the time badge empty rather
/// than inventing a timestamp.
fn shift_stamp_minutes(stamp: &str, minutes: i64) -> Option<String> {
    let iso_sep = stamp.contains('T');
    let cleaned = stamp.replace('T', " ");
    let (date_part, time_part) = cleaned.trim().split_once(' ')?;
    let mut dp = date_part.split('-');
    let y: i64 = dp.next()?.parse().ok()?;
    let mo: i64 = dp.next()?.parse().ok()?;
    let d: i64 = dp.next()?.parse().ok()?;
    let mut tp = time_part.split(':');
    let h: i64 = tp.next()?.parse().ok()?;
    let mi: i64 = tp.next()?.parse().ok()?;
    let (sec, had_seconds) = match tp.next() {
        Some(s) => (s.parse::<i64>().ok()?, true),
        None => (0, false),
    };
    let total = h * 60 + mi + minutes;
    let (ny, nm, nd) = civil_from_days(days_from_civil(y, mo, d) + total.div_euclid(1440));
    let rem = total.rem_euclid(1440);
    let (nh, nmi) = (rem / 60, rem % 60);
    let sep = if iso_sep { 'T' } else { ' ' };
    Some(if had_seconds {
        format!("{ny:04}-{nm:02}-{nd:02}{sep}{nh:02}:{nmi:02}:{sec:02}")
    } else {
        format!("{ny:04}-{nm:02}-{nd:02}{sep}{nh:02}:{nmi:02}")
    })
}

pub fn format_crosshair_time(stamp: &str, timeframe: &str) -> String {
    let cleaned = stamp.replace('T', " ");
    let cleaned = cleaned.trim();
    if cleaned.len() < 10 {
        return short_time(stamp);
    }
    let parts: Vec<&str> = cleaned.split_whitespace().collect();
    let date_part = parts.first().copied().unwrap_or("");
    let time_part = parts.get(1).copied().unwrap_or("");

    let date_segs: Vec<&str> = date_part.split('-').collect();
    if date_segs.len() < 3 {
        return short_time(stamp);
    }
    let Ok(year) = date_segs[0].parse::<i32>() else {
        return short_time(stamp);
    };
    let Ok(month) = date_segs[1].parse::<u32>() else {
        return short_time(stamp);
    };
    let Ok(day) = date_segs[2].parse::<u32>() else {
        return short_time(stamp);
    };
    if month == 0 || month > 12 || day == 0 || day > 31 {
        return short_time(stamp);
    }

    const MONTHS: [&str; 13] = [
        "", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];

    let month_name = MONTHS[month as usize];
    let intraday = timeframe.contains('m') || timeframe.contains('h');
    if intraday {
        let time_clean = if time_part.len() >= 5 {
            &time_part[..5]
        } else {
            ""
        };
        if !time_clean.is_empty() {
            return format!("{day} {month_name} {year} {time_clean}");
        }
    }
    format!("{day} {month_name} {year}")
}

fn tone_of_change(change_pct: Option<f64>) -> Tone {
    match change_pct {
        Some(v) if v.is_finite() && v > 0.0 => Tone::Positive,
        Some(v) if v.is_finite() && v < 0.0 => Tone::Negative,
        Some(_) => Tone::Neutral,
        None => Tone::Muted,
    }
}

fn tone_of_bar(bar: &MarketBar) -> Tone {
    if bar.close > bar.open {
        Tone::Positive
    } else if bar.close < bar.open {
        Tone::Negative
    } else {
        Tone::Neutral
    }
}

// ── projection: MarketState -> flat render view ─────────────────────────────

/// Build normalized SVG sparkline commands inside a 36x14 viewport.
pub fn sparkline_path_and_tone(trend: &[f64], change_pct: Option<f64>) -> (String, Tone) {
    let pts: Vec<f64> = trend.iter().copied().filter(|v| v.is_finite()).collect();
    if pts.len() < 2 {
        return (String::new(), Tone::Neutral);
    }
    let min = pts.iter().copied().fold(f64::INFINITY, f64::min);
    let max = pts.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let first = pts[0];
    let last = pts[pts.len() - 1];
    let tone = if last > first + 1e-9 {
        Tone::Positive
    } else if last < first - 1e-9 {
        Tone::Negative
    } else {
        tone_of_change(change_pct)
    };
    let span = max - min;
    let n = pts.len();
    let mut cmds = String::with_capacity(n * 14);
    for (i, val) in pts.iter().enumerate() {
        let x = 1.0 + (i as f64 / (n - 1) as f64) * 34.0;
        let y = if span > 1e-9 {
            1.5 + ((max - *val) / span) * 11.0
        } else {
            7.0
        };
        if i == 0 {
            cmds.push_str(&format!("M {x:.1} {y:.1}"));
        } else {
            cmds.push_str(&format!(" L {x:.1} {y:.1}"));
        }
    }
    (cmds, tone)
}

/// One watchlist row, fully formatted for single-line Watchlist rows.
#[derive(Debug, Clone, PartialEq)]
pub struct WatchRow {
    pub symbol: String,
    pub price: String,
    pub change: String,
    pub tone: Tone,
    pub selected: bool,
    pub trend_path: String,
    pub trend_tone: Tone,
    pub pinned: bool,
    pub removable: bool,
}

/// One selectable stock row inside the "Add stocks" popup.
#[derive(Debug, Clone, PartialEq)]
pub struct AddStockRow {
    pub symbol: String,
    pub price: String,
    pub change: String,
    pub tone: Tone,
    pub already_added: bool,
    pub checked: bool,
}

/// One timeframe button.
#[derive(Debug, Clone, PartialEq)]
pub struct TimeframeRow {
    pub label: String,
    pub selected: bool,
}

/// One candle in viewport-normalized coordinates (0..1, origin top-left).
/// `top`/`body` precompute body placement so Slint needs no min/max math;
/// `body` floors at a visible fraction so flat candles still paint.
#[derive(Debug, Clone, PartialEq)]
pub struct CandlePoint {
    pub x: f32,
    pub open: f32,
    pub high: f32,
    pub low: f32,
    pub close: f32,
    pub volume: f32,
    pub vol_unverified: bool,
    pub tone: Tone,
    pub top: f32,
    pub body: f32,
    pub provisional: bool,
}

/// One strategy-owned REF level tag: fractional axis position plus the
/// preformatted value in the line's own color. Every persistent horizontal
/// line carries one — no unexplained levels, ever.
#[derive(Debug, Clone, PartialEq)]
pub struct RayLevel {
    pub pos: f32,
    pub label: String,
    pub color: i32,
}

/// One axis tick: fractional position plus preformatted label. `hidden`
/// marks a price-tick label whose slot is covered by a resolved axis pill
/// (see `place_axis_pill`): the screen suppresses the label text only —
/// the plot gridline at the same position still draws.
#[derive(Debug, Clone, PartialEq)]
pub struct AxisTick {
    pub pos: f32,
    pub label: String,
    pub hidden: bool,
}

/// One floating indicator-bar row.
#[derive(Debug, Clone, PartialEq)]
pub struct IndicatorRow {
    pub id: String,
    pub name: String,
    pub visible: bool,
    pub order: i32,
    pub available: bool,
    pub error: String,
}

/// One popup row: section headers are non-selectable labels.
#[derive(Debug, Clone, PartialEq)]
pub struct PopupRow {
    pub kind: String, // "section" | "item" | "empty"
    pub label: String,
    pub name: String,
    pub category: String,
}

/// One LIVE horizontal level (entry, protective stop or pending order),
/// normalized to the plot rect. Read-only visualization.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LiveLevel {
    /// Compact in-chart label, e.g. "ENTRY | 21 Qty | ₹133.70".
    pub label: String,
    /// Normalized y inside the plot (0 = top).
    pub pos: f32,
    /// 0 blue entry, 1 red protective SL, 2 orange SELL SL-M, 3 cyan BUY SL-M.
    pub tone: i32,
    /// Thin dotted line (pending orders) vs solid (position/SL).
    pub dotted: bool,
    /// Right-axis badge text (formatted price).
    pub axis_label: String,
}

/// One row of the historical performance table.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct PerformanceRow {
    pub label: String,
    pub value: String,
    /// 0 neutral, 1 positive, 2 negative.
    pub tone: i32,
}

/// Historical backtest performance table view (never LIVE results).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct PerformanceView {
    pub visible: bool,
    pub title: String,
    /// BUY / SELL / BOTH badge ("" = none).
    pub direction: String,
    pub rows: Vec<PerformanceRow>,
    /// Footer "72 Days · 40 NT" (empty when no result).
    pub footer: String,
    /// Formatted "Total Tested Days" value shown below the footer row
    /// ("" when no result / unavailable).
    pub total_tested_days: String,
    pub loading: bool,
    /// "No Backtest Data" / loading text (empty with a real result).
    pub message: String,
}

/// One overlay line segment, normalized to the plot rect.
#[derive(Debug, Clone, PartialEq)]
pub struct PlotSegment {
    pub x1: f32,
    pub y1: f32,
    pub x2: f32,
    pub y2: f32,
    pub color: i32, // 0 accent, 1 warn, 2 pos, 3 neg
    pub series: i32,
    /// Highlighted (selected-trade) connection: thicker hairline.
    pub wide: bool,
    /// Reference-level hairline (1px): genuine REF HIGH/LOW rays only.
    pub thin: bool,
}

/// One marker glyph, normalized to the plot rect (mirrors the legacy painter:
/// tip-anchored triangles, pills above/below, solid vs dark pill fills).
#[derive(Debug, Clone, PartialEq)]
pub struct MarkerGlyph {
    pub x: f32,
    pub y: f32,
    /// 0 up-triangle, 1 down-triangle, 2 square, 3 circle, 4 circle-x,
    /// 5 diamond, 6 dot, 16 no-trade golden circled-cross (below bar low),
    /// 17 EOD hollow-blue diamond group (below bar low).
    pub kind: i32,
    /// Shared tone convention (1 warn/amber, 2 pos, 3 neg) plus 4 blue,
    /// 5 purple, 6 muted.
    pub color: i32,
    pub label: String,
    /// 0 none, 1 above, 2 below.
    pub pill: i32,
    /// true = solid marker-color fill + white text (legacy strategy/text
    /// pills); false = dark fill + colored border (legacy trade pills).
    /// Ignored when `trade_label` is set (transparent reference labels).
    pub pill_solid: bool,
    /// 0 tip at anchor (strategy), 1 tip above (trade entry), 2 tip below.
    pub tip: i32,
    /// Pre-measured pill width, legacy fallback formula (len*6+6).
    pub pill_w: f32,
    /// Reference trade-label style: transparent background (no pill fill or
    /// border), split verb/price/P&L segments, 1px elbow connector and a
    /// small triangle pointing at the anchor. `label` stays the joined
    /// full text for every non-visual consumer.
    pub trade_label: bool,
    /// Label segments: action/reason verb ("BUY"/"SELL"/"EOD"/"SL"/...),
    /// execution price, signed P&L in price points ("" when unknown).
    pub label_verb: String,
    pub label_price: String,
    pub label_pnl: String,
    /// P&L segment tone: 0 none/zero, 2 positive, 3 negative.
    pub pnl_tone: i32,
    /// Extra label shift away from the anchor (logical px) chosen by the
    /// collision tiers; 0 = base reference geometry.
    pub label_off: f32,
    /// Focused single-trade detail markers win label collisions first.
    pub focused: bool,
}

/// legacy pill measure fallback (`len(text) * 6.0 + 6.0`) — deterministic,
/// font-independent, byte-honest for ASCII labels.
fn pill_w(text: &str) -> f32 {
    text.len() as f32 * 6.0 + 6.0
}

/// NO TRADE day marker glyph kind (16): the same small hollow golden
/// circled-cross as NT invalidation (kind 10), drawn below the day's last
/// candle low instead of centred on a price.
const NO_TRADE_GLYPH: i32 = 16;

/// EOD exit marker glyph kind (17): small hollow blue diamond below the
/// exit candle's low wick, with `@exit` + day-P&L lines beneath it.
const EOD_GLYPH: i32 = 17;

/// Trade-marker tones (Slint maps these to the palette trade-*/ref-*
/// tokens): 7 coral SELL/SL, 8 mint BUY/TP, 9 sky E (EOD), 10 REF HIGH,
/// 11 REF LOW, 12 golden NT (invalidation), 16 bright-pink SL hit.
const TRADE_SELL: i32 = 7;
const TRADE_BUY: i32 = 8;
const TRADE_EOD: i32 = 9;
const REF_HIGH: i32 = 10;
const REF_LOW: i32 = 11;
const TRADE_NT: i32 = 12;
const TRADE_SL: i32 = 16;
/// Universal solid block arrows (entries + exits): 14 blue BUY (up),
/// 15 red SELL (down). 13 kept for legacy pink mappings if any arrive.
const TRADE_ARROW: i32 = 13;
const ARROW_BUY: i32 = 14;
const ARROW_SELL: i32 = 15;

/// Horizontal label-centre shift (logical px) in the Slint trade geometry:
/// the label sits this far right of the candle axis and the 1px connector
/// elbows from the axis to the label. De-overlap reserves it here.
const TRADE_LABEL_DX: f32 = 16.0;

/// Label-centre distance from the anchor (logical px) in the Slint trade
/// geometry: tip gap + triangle + connector runs + half the label row.
/// De-overlap converts it through the estimated plot height.
const TRADE_LABEL_CENTRE: f32 = 34.0;

/// Price-centre distance for block arrows (kinds 8/9): tip gap (6) +
/// arrow height (18) + gap (2) + half the price row (7).
const TRADE_BLOCK_CENTRE: f32 = 33.0;

/// Group-centre distance for the EOD diamond group (kind 17): wick gap (4)
/// + diamond (11) + gap (2) + two text rows (~11 each) — centre of the
/// whole group below the candle low, for de-overlap reservation.
const EOD_GROUP_CENTRE: f32 = 24.0;

/// Width estimate (px) of a transparent trade label at 12px medium:
/// ~6.5px per glyph plus segment padding (digits/dots narrower, letters
/// wider — the estimate only reserves collision/clamp space; Slint lays
/// the real text out at its intrinsic width).
fn trade_label_w(text: &str) -> f32 {
    text.chars().count() as f32 * 6.5 + 4.0
}

/// `"{value:+.2f}"` with `-0.00` normalized to `+0.00` (reference P&L form).
fn fmt_pnl2(value: f64) -> String {
    if !value.is_finite() {
        return String::new();
    }
    let v = if value == 0.0 { 0.0 } else { value };
    format!("{v:+.2}")
}

fn pnl_tone_of(value: f64) -> i32 {
    if !value.is_finite() || value == 0.0 {
        0
    } else if value > 0.0 {
        2
    } else {
        3
    }
}

/// Day-P&L rupee line for the EOD diamond group: profit `+₹12.34` (tone 2,
/// green), loss `−₹0.67` (tone 3, red), zero `₹0.00` (tone 0, grey).
/// Sub-cent residues round to the grey zero form so sign and tone agree.
fn fmt_day_pnl_rupee(value: f64) -> (String, i32) {
    if !value.is_finite() || value.abs() < 0.005 {
        ("₹0.00".to_string(), 0)
    } else if value > 0.0 {
        (format!("+₹{value:.2}"), 2)
    } else {
        (format!("−₹{:.2}", -value), 3)
    }
}

fn parse_num(token: &str) -> Option<f64> {
    let clean: String = token.chars().filter(|c| *c != ',' && *c != '₹').collect();
    clean.parse::<f64>().ok().filter(|v| v.is_finite())
}

/// Split a producer label ("SELL 48.36", "EOD 48.11 +0.25", "BUY",
/// "TARGET 120.00 -1.50") into verb/price/P&L segments for the transparent
/// trade label. A lone verb (or empty text) borrows `fallback_price` as the
/// price segment — always the marker's own execution/visual price, never a
/// hardcoded value. Non-numeric tails stay verbatim in the price segment.
fn split_trade_text(text: &str, fallback_price: f64) -> (String, String, String, i32) {
    let tokens: Vec<&str> = text.split_whitespace().collect();
    if tokens.is_empty() {
        let price = if fallback_price.is_finite() {
            western2(fallback_price)
        } else {
            String::new()
        };
        return (String::new(), price, String::new(), 0);
    }
    let verb = tokens[0].to_ascii_uppercase();
    if tokens.len() == 1 {
        let price = if fallback_price.is_finite() {
            western2(fallback_price)
        } else {
            String::new()
        };
        return (verb, price, String::new(), 0);
    }
    match parse_num(tokens[1]) {
        Some(price) => {
            let pnl_token = tokens.get(2).copied();
            match pnl_token.and_then(parse_num) {
                Some(pnl) => (verb, western2(price), fmt_pnl2(pnl), pnl_tone_of(pnl)),
                None => {
                    let tail = tokens[1..].join(" ");
                    (verb, western2(price), tail, 0)
                }
            }
        }
        None => (verb, tokens[1..].join(" "), String::new(), 0),
    }
}

/// `@price` for block arrows: plain (ungrouped) formatting at the
/// instrument's axis precision (`dec`), e.g. `@1223`, `@48.36`,
/// `@2746.50`. Non-finite renders "" — never an invented price.
fn fmt_at_price(value: f64, dec: usize) -> String {
    if !value.is_finite() {
        return String::new();
    }
    let dec = dec.min(6);
    format!("@{value:.dec$}", dec = dec)
}

/// Wick price of a bar for visual arrow anchoring: BUY arrows anchor to
/// the bar low, SELL arrows to the bar high. The execution price itself
/// is preserved untouched in the label/data — this is presentation only.
fn wick_price(bars: &[MarketBar], pos: i32, fallback: f64, high: bool) -> f64 {
    if pos >= 0 {
        if let Some(bar) = bars.get(pos as usize) {
            let wick = if high { bar.high } else { bar.low };
            if wick.is_finite() {
                return wick;
            }
        }
    }
    fallback
}

/// Build one universal hollow block-arrow marker (kind 8 up / 9 down).
/// The visual label is the `@price` only; verb/P&L stay in the segment
/// fields as data (hover/details read state) without permanent text.
fn arrow_glyph(
    x: f32,
    y: f32,
    kind: i32,
    pill: i32,
    price_at: &str,
    verb: &str,
    pnl: &str,
    pnl_tone: i32,
    focused: bool,
) -> MarkerGlyph {
    MarkerGlyph {
        x,
        y,
        kind,
        color: if kind == 8 { ARROW_BUY } else { ARROW_SELL },
        // @price renders at 0.8x the elbow-label size (~9.6px font).
        pill_w: price_at.chars().count() as f32 * 5.2 + 4.0,
        label: price_at.to_string(),
        pill,
        pill_solid: false,
        tip: 0,
        trade_label: true,
        label_verb: verb.to_string(),
        label_price: price_at.to_string(),
        label_pnl: pnl.to_string(),
        pnl_tone,
        label_off: 0.0,
        focused,
    }
}

/// Build one EOD-exit diamond marker (kind 17): hollow blue diamond under
/// the exit candle's low wick with `@exit` (line 1) and formatted day P&L
/// (line 2) as permanent data; verb "E" stays in the label fields for
/// hover/details but is never drawn by the Slint kind-17 branch.
fn eod_glyph(
    x: f32,
    y: f32,
    price_at: &str,
    day_pnl: &str,
    pnl_tone: i32,
    focused: bool,
) -> MarkerGlyph {
    MarkerGlyph {
        x,
        y,
        kind: EOD_GLYPH,
        color: TRADE_EOD,
        pill_w: trade_label_w(price_at).max(trade_label_w(day_pnl)),
        label: join_label("E", price_at, day_pnl),
        pill: 2,
        pill_solid: false,
        tip: 0,
        trade_label: true,
        label_verb: "E".to_string(),
        label_price: price_at.to_string(),
        label_pnl: day_pnl.to_string(),
        pnl_tone,
        label_off: 0.0,
        focused,
    }
}

/// Signed P&L in price points for a closed trade (the unit the OBR EOD
/// label already uses: exit/entry difference after its own adjustments;
/// here the raw execution prices are all the snapshot carries).
fn trade_pnl(side_long: bool, entry_price: f64, exit_price: f64) -> Option<f64> {
    if !entry_price.is_finite() || !exit_price.is_finite() {
        return None;
    }
    Some(if side_long {
        exit_price - entry_price
    } else {
        entry_price - exit_price
    })
}

fn join_label(verb: &str, price: &str, pnl: &str) -> String {
    let mut parts: Vec<&str> = Vec::with_capacity(3);
    if !verb.is_empty() {
        parts.push(verb);
    }
    if !price.is_empty() {
        parts.push(price);
    }
    if !pnl.is_empty() {
        parts.push(pnl);
    }
    parts.join(" ")
}

/// Build one reference-style transparent trade marker. `pill` keeps the
/// shared placement vocabulary (1 above, 2 below); the Slint geometry
/// points the small triangle at the anchor from that side.
fn trade_glyph(
    x: f32,
    y: f32,
    kind: i32,
    color: i32,
    pill: i32,
    verb: &str,
    price: &str,
    pnl: &str,
    pnl_tone: i32,
    focused: bool,
) -> MarkerGlyph {
    let label = join_label(verb, price, pnl);
    MarkerGlyph {
        x,
        y,
        kind,
        color,
        pill_w: trade_label_w(&label),
        label,
        pill,
        pill_solid: false,
        tip: 0,
        trade_label: true,
        label_verb: verb.to_string(),
        label_price: price.to_string(),
        label_pnl: pnl.to_string(),
        pnl_tone,
        label_off: 0.0,
        focused,
    }
}

/// Exit verb + tone for ambient trades. Known reasons keep their reference
/// identity (EOD blue, SL red, TARGET green); signal exits keep the legacy
/// action verb (SELL/COVER) toned by the trade result; anything else is
/// shown verbatim (uppercased first token) so no reason is silently lost.
fn exit_verb_color(reason: &str, long: bool, pnl: Option<f64>, winning: bool) -> (String, i32) {
    let norm: String = reason
        .trim()
        .to_ascii_uppercase()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect();
    // The backend `winning` flag stays the tone authority for signal
    // exits (it already encodes the adjusted P&L); `pnl` here only mirrors
    // that the caller computed the displayed amount from the same prices.
    let _ = pnl;
    let win_tone = if winning { TRADE_BUY } else { TRADE_SELL };
    match norm.as_str() {
        "EOD" | "TIME" | "TIMEEXIT" | "ENDOFDAY" => ("E".to_string(), TRADE_EOD),
        "SL" | "STOP" | "STOPLOSS" | "EXITSL" => ("SL".to_string(), TRADE_SELL),
        "TARGET" | "TP" | "TAKEPROFIT" => ("TP".to_string(), TRADE_BUY),
        "SIGNAL" | "" => (if long { "SELL" } else { "COVER" }.to_string(), win_tone),
        "END" => ("EXIT".to_string(), win_tone),
        _ => {
            let verb: String = reason
                .split_whitespace()
                .next()
                .unwrap_or("EXIT")
                .to_ascii_uppercase()
                .chars()
                .take(10)
                .collect();
            (
                if verb.is_empty() {
                    "EXIT".to_string()
                } else {
                    verb
                },
                win_tone,
            )
        }
    }
}

/// Flat render view: every string formatted, every tone resolved, every
/// collection pre-ordered. The screen binds these and reports actions.
#[derive(Debug, Clone, PartialEq)]
pub struct MarketView {
    pub panel_visible: bool,
    pub symbol_title: String,
    pub timeframe_label: String,
    pub exchange_label: String,
    pub status_message: String,
    pub has_data: bool,
    /// The bars on screen belong to a DIFFERENT series than the one the
    /// snapshot header names (symbol/timeframe switched while the previous
    /// series was still loaded). The real data stays visible - never swapped
    /// away - and the screen marks it stale instead.
    pub bars_stale: bool,
    pub header_ohlc: String,
    pub live_badge_label: String,
    pub live_badge_tone: i32,
    pub live_detail_message: String,
    pub watch_rows: Vec<WatchRow>,
    /// Index of the selected row inside `watch_rows` (-1 when the current
    /// selection is filtered out / no rows): drives watchlist auto-scroll.
    pub watch_selected_index: i32,
    pub watchlists: Vec<String>,
    pub custom_watchlists: Vec<String>,
    pub watchlist_name: String,
    pub is_all_symbols: bool,
    pub new_list_open: bool,
    pub new_list_name: String,
    pub watchlist_feedback: String,
    pub add_popup_open: bool,
    pub add_popup_mode: String,
    pub add_popup_target: String,
    pub add_popup_creating_list: bool,
    pub add_popup_new_list_name: String,
    pub add_popup_search: String,
    pub add_popup_strategies: Vec<String>,
    pub add_popup_strategy: String,
    pub add_popup_rows: Vec<AddStockRow>,
    pub add_popup_selected_count: i32,
    pub add_popup_all_selected: bool,
    pub add_popup_selectable_count: i32,
    pub add_popup_primary_label: String,
    pub add_popup_can_submit: bool,
    pub filter: String,
    pub sort_ascending: bool,
    pub timeframes_visible: Vec<TimeframeRow>,
    pub timeframes_overflow: Vec<TimeframeRow>,
    /// Logical slot count of the time window. The plot divides its width by
    /// these slots (not by the bars currently available), so candles keep
    /// their slot width while panning and any bars the data does not have yet
    /// render as real empty space on the right.
    pub plot_slots: i32,
    pub candles: Vec<CandlePoint>,
    pub price_ticks: Vec<AxisTick>,
    pub price_axis_w: f32,
    pub time_ticks: Vec<AxisTick>,
    /// TradingView parity: permanent last-price line + badge (direction
    /// colored, pinned to the axis edge when panned out of view).
    pub last_price: String,
    pub last_price_pos: f32,
    pub last_price_up: bool,
    pub has_last_price: bool,
    /// Candle-close countdown pill stacked directly under the solid LTP
    /// badge (empty/hidden unless a live session is forming a candle).
    pub countdown_text: String,
    pub countdown_visible: bool,
    pub countdown_live: bool,
    pub countdown_pos: f32,
    /// Verified Start of History marker anchored directly to `bars[0]`.
    pub history_start_visible: bool,
    pub history_start_x: f32,
    pub history_start_y: f32,
    pub history_start_label: String,
    /// TradingView parity: volume scale over the VISIBLE window (max label)
    /// plus the latest bar's volume pinned at its own height.
    pub volume_attached: bool,
    pub volume_visible: bool,
    pub volume_pane_height: f32,
    pub volume_bar_opacity: f32,
    pub volume_ma_length: i32,
    pub last_vol_ma: String,
    pub volume_segments: Vec<PlotSegment>,
    pub volume_max_label: String,
    pub last_volume: String,
    pub last_volume_pos: f32,
    pub last_volume_up: bool,
    pub has_last_volume: bool,
    pub last_volume_unverified: bool,
    /// Axis tags for strategy-owned REF levels (same count/order as the
    /// rays they label; empty when no levels are live).
    pub ray_levels: Vec<RayLevel>,
    pub plot_segments: Vec<PlotSegment>,
    pub markers: Vec<MarkerGlyph>,
    /// LIVE entry / protective-SL horizontal levels (selected symbol only).
    pub position_levels: Vec<LiveLevel>,
    /// Remaining pending entry-order levels (selected symbol only).
    pub pending_levels: Vec<LiveLevel>,
    /// Historical backtest performance table of the selected strategy.
    pub performance: PerformanceView,
    pub hover_x: f32,
    pub hover_y: f32,
    /// Collision-resolved crosshair tag position (the `hover_y` crosshair
    /// line itself never moves; only the axis pill stacks around neighbours).
    pub hover_tag_pos: f32,
    pub hover_price: String,
    pub hover_time: String,
    pub hover_volume: String,
    /// Compact axis rendering of `hover_volume` for the right-axis flag.
    pub hover_volume_axis: String,
    pub hover_vol_ma: String,
    pub hover_vol_pos: f32,
    pub hover_bull: bool,
    pub hover_in_volume: bool,
    pub hover_volume_unverified: bool,
    pub has_hover: bool,
    pub indicator_rows: Vec<IndicatorRow>,
    pub popup_open: bool,
    pub popup_query: String,
    pub popup_category: String,
    pub popup_rows: Vec<PopupRow>,
    pub settings_open: bool,
    pub settings_name: String,
    pub settings_rows: Vec<SettingsRow>,
    pub active_label: String,
    pub trade_context: TradeContext,
    /// Chart display settings echo (Slint binds visibility + scale label).
    pub scale_mode: i32,
    pub scale_label: String,
    pub cross_visible: bool,
    pub volume_unverified: bool,
    pub hover_details: String,
    pub download: DownloadView,
    pub recovery_health: RecoveryHealthState,
}

fn last_change(bars: &[MarketBar]) -> (String, Tone) {
    if bars.len() < 2 {
        return ("—".to_string(), Tone::Muted);
    }
    let prev = bars[bars.len() - 2].close;
    let last = bars[bars.len() - 1].close;
    if !prev.is_finite() || !last.is_finite() || prev == 0.0 {
        return ("—".to_string(), Tone::Muted);
    }
    let pct = 100.0 * (last - prev) / prev.abs();
    (fmt_signed_pct(Some(pct)), tone_of_change(Some(pct)))
}

/// Western-grouped 2-decimals (legacy `f"{price:,.2f}"` in focused labels).
///
/// The fraction is CARRIED: an amount whose fractional part rounds to 100
/// (`1.999`) increments the whole part instead of printing an impossible
/// "1.100". A value outside `i64` renders `N/A` rather than a saturated
/// 19-digit constant.
fn western2(value: f64) -> String {
    if !value.is_finite() {
        return "N/A".to_string();
    }
    let sign = if value < 0.0 { "-" } else { "" };
    let abs = value.abs();
    let hundredths = abs * 100.0;
    if !hundredths.is_finite() || hundredths > i64::MAX as f64 {
        return "N/A".to_string();
    }
    let hundredths = hundredths.round() as i64;
    let whole = hundredths / 100;
    let frac = hundredths % 100;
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

/// Hover-only projection: crosshair tags + OHLC readout, nothing else.
///
/// The crosshair fast path — moving the pointer must never rebuild candle
/// geometry, ticks, segments, markers or list models. `plot_slots` mirrors
/// the `project()` grid so positions agree byte-for-byte.
#[derive(Debug, Clone, PartialEq)]
pub struct HoverView {
    pub hover_x: f32,
    pub hover_y: f32,
    /// Collision-resolved crosshair tag slot (vs LTP + countdown here; the
    /// full projection additionally stacks around REF-level pills).
    pub hover_tag_pos: f32,
    pub hover_price: String,
    pub hover_time: String,
    pub hover_volume: String,
    /// Compact axis rendering of the same value (`1.02 M`) for the narrow
    /// right-axis flag; the pane header shows the exact grouped `hover_volume`.
    pub hover_volume_axis: String,
    pub hover_vol_ma: String,
    /// Hovered bar's volume as a fraction of the VISIBLE max (positions the
    /// volume tag at the bar's own height — never a fixed middle slot).
    pub hover_vol_pos: f32,
    pub hover_bull: bool,
    pub hover_in_volume: bool,
    pub hover_volume_unverified: bool,
    pub has_hover: bool,
    pub header_ohlc: String,
    pub hover_details: String,
}

pub fn project_hover(state: &MarketState) -> HoverView {
    let frame = scale_frame(state);
    let mut out = HoverView {
        hover_x: 0.5,
        hover_y: 0.5,
        hover_tag_pos: 0.5,
        hover_price: String::new(),
        hover_time: String::new(),
        hover_volume: String::new(),
        hover_volume_axis: String::new(),
        hover_vol_ma: String::new(),
        hover_vol_pos: 0.0,
        hover_bull: true,
        hover_in_volume: false,
        hover_volume_unverified: false,
        has_hover: false,
        header_ohlc: "—".to_string(),
        hover_details: String::new(),
    };
    if state.bars_stale {
        return out;
    }
    if state.has_data() {
        if let Some(last) = state.bars.last() {
            let tag = if state.provisional_bar_time.as_deref() == Some(last.time.as_str()) {
                "  [PROVISIONAL]"
            } else {
                ""
            };
            out.header_ohlc = format!(
                "O {}  H {}  L {}  C {}{}",
                fmt_price(last.open),
                fmt_price(last.high),
                fmt_price(last.low),
                fmt_price(last.close),
                tag
            );
        }
    }
    if let Some(hover) = state.hover {
        // The crosshair belongs to the VIEWPORT, not to the data extent: it is
        // visible across the full plot width and its X is the pointer
        // fraction, so it keeps following the cursor into the empty area to
        // the right of the last candle. Only BAR-DERIVED facts need a bar.
        out.has_hover = true;
        out.hover_x = hover.x_frac;
        out.hover_y = hover.y_frac;
        out.hover_in_volume = hover.in_volume;
        // Read crosshair price directly from the same projected frame the axis
        // ticks use so pan, zoom, and dynamic Y auto-scale never display a
        // stale cached price.
        let dec = axis_decimals(frame.xform, frame.low, frame.high);
        out.hover_price = if hover.in_volume {
            String::new()
        } else {
            let frac = f64::from(hover.y_frac).clamp(0.0, 1.0);
            let value = frame.high - frac * (frame.high - frame.low);
            match frame.xform {
                ScaleXform::Identity => fmt_price_prec(value, dec),
                xform => fmt_scale_dec(xform, value, dec),
            }
        };
        // Data coordinate of the pointer: bar i owns [i, i+1) and is drawn
        // at its centre (i + 0.5) - the exact inverse of `x_of`. Past the
        // last bar the pointer is in FUTURE space: the index is clamped
        // into data, so this test - not the index - decides which facts
        // exist.
        let slots = state.window_size().max(1) as f64;
        let cursor_slot = state.first + f64::from(hover.x_frac) * slots;
        let data_slots = state.bars.len() as f64;
        if cursor_slot >= data_slots {
            // Future area: no bar owns this X, but the crosshair still
            // does. The time badge advances from the newest bar by whole
            // timeframes, so one candle-width to the right is the next
            // interval. Nothing else is invented - no volume and no OHLC
            // for a bar that is not there.
            if let (Some(last), Some(step)) =
                (state.bars.last(), timeframe_minutes(&state.timeframe))
            {
                let ahead = cursor_slot.floor() as i64 - (data_slots as i64 - 1);
                if ahead >= 1 {
                    if let Some(stamp) = shift_stamp_minutes(&last.time, ahead * step) {
                        out.hover_time = format_crosshair_time(&stamp, &state.timeframe);
                    }
                }
            }
        } else if let Some(bar) = state.bars.get(hover.index) {
            out.hover_time = format_crosshair_time(&bar.time, &state.timeframe);
            let vol_unverified = bar_is_vol_unverified(state, bar);
            let vol_max = state
                .visible_window()
                .iter()
                .filter(|b| !bar_is_vol_unverified(state, b))
                .map(|b| {
                    if b.volume.is_finite() {
                        b.volume.max(0.0)
                    } else {
                        0.0
                    }
                })
                .fold(0.0f64, f64::max)
                .max(1.0);
            if vol_unverified {
                out.hover_volume = "UNVERIFIED".to_string();
                out.hover_vol_pos = 0.0;
                out.hover_volume_unverified = true;
                out.hover_vol_ma.clear();
            } else {
                out.hover_volume = fmt_int(bar.volume.max(0.0));
                out.hover_volume_axis = fmt_volume(bar.volume.max(0.0));
                let bv = if bar.volume.is_finite() {
                    bar.volume.max(0.0)
                } else {
                    0.0
                };
                out.hover_vol_pos = (bv / vol_max).clamp(0.0, 1.0) as f32;
                let ma_len = state.volume_ma_length();
                if ma_len > 0 {
                    if let Some(sma) = volume_sma_at(state, hover.index, ma_len) {
                        out.hover_vol_ma = fmt_int(sma);
                    }
                }
            }
            out.hover_bull = bar.close >= bar.open;
            let tag = if state.provisional_bar_time.as_deref() == Some(bar.time.as_str()) {
                "  [PROVISIONAL]"
            } else {
                ""
            };
            out.header_ohlc = format!(
                "O {}  H {}  L {}  C {}{}",
                fmt_price(bar.open),
                fmt_price(bar.high),
                fmt_price(bar.low),
                fmt_price(bar.close),
                tag
            );
            let hbar = hover.index as i32;
            let mut details: Vec<String> = Vec::new();
            for sm in &state.strategy_markers {
                if (sm.bar - hbar).abs() <= 1 && !sm.text.is_empty() && !details.contains(&sm.text)
                {
                    details.push(sm.text.clone());
                    if details.len() >= 3 {
                        break;
                    }
                }
            }
            if details.len() < 3 {
                for st_txt in &state.strategy_text {
                    if (st_txt.bar - hbar).abs() <= 1
                        && !st_txt.text.is_empty()
                        && !details.contains(&st_txt.text)
                    {
                        details.push(st_txt.text.clone());
                        if details.len() >= 3 {
                            break;
                        }
                    }
                }
            }
            if details.len() < 3 {
                for tm in &state.trade_markers {
                    if (tm.entry_pos - hbar).abs() <= 1 || (tm.exit_pos - hbar).abs() <= 1 {
                        let summary = format!(
                            "{} {:.2}->{:.2}{}",
                            tm.side,
                            tm.entry_price,
                            tm.exit_price,
                            if tm.exit_reason.is_empty() {
                                String::new()
                            } else {
                                format!(" ({})", tm.exit_reason)
                            }
                        );
                        if !details.contains(&summary) {
                            details.push(summary);
                            if details.len() >= 3 {
                                break;
                            }
                        }
                    }
                }
            }
            if hover.in_volume {
                let vol_exact = if vol_unverified {
                    "Vol: UNVERIFIED".to_string()
                } else {
                    format!("Vol: {}", out.hover_volume)
                };
                details.insert(0, vol_exact);
            }
            out.hover_details = details.join("  ·  ");
        }
    }
    // Collision-resolved crosshair tag slot: the pointer line (`hover_y`)
    // never moves, but the axis pill stacks clear of the solid LTP badge
    // (and the countdown slot reserved beneath it) on this cheap tier.
    if out.has_hover {
        let (spacing, half, _) = axis_pill_metrics(state);
        let mut placed: Vec<f32> = Vec::new();
        if state.bars_stale {
            return out;
        }
        if state.has_data() {
            if let Some(last) = state.bars.last() {
                if let Some(t) = transform_price(frame.xform, last.close) {
                    let span = frame.high - frame.low;
                    if span > 0.0 {
                        let lp = ((frame.high - t) / span) as f32;
                        placed.push(place_axis_pill(lp, &[], spacing, half));
                    }
                }
            }
        }
        let (_, cd_visible, _) = countdown_at(state, now_epoch_ms());
        if cd_visible {
            if let Some(&lp) = placed.first() {
                let below = lp + spacing;
                let desired = if below <= 1.0 - half {
                    below
                } else {
                    lp - spacing
                };
                let cp = place_axis_pill(desired, &placed, spacing, half);
                placed.push(cp);
            }
        }
        out.hover_tag_pos = place_axis_pill(out.hover_y, &placed, spacing, half);
    } else {
        out.hover_tag_pos = out.hover_y;
    }
    out
}

/// Transformed price frame for the current scale mode: how a raw price maps
/// into the 0..1 plot band plus the range it normalizes against. Regular is
/// the identity over `price_range()`; Percent/Log fall back to it whenever
/// the visible data cannot represent them (zero anchor, non-positive prices).
#[derive(Debug, Clone, Copy, PartialEq)]
enum ScaleXform {
    Identity,
    Percent { anchor: f64 },
    Log,
}

#[derive(Debug, Clone, Copy, PartialEq)]
struct ScaleFrame {
    xform: ScaleXform,
    low: f64,
    high: f64,
}

fn transform_price(xform: ScaleXform, value: f64) -> Option<f64> {
    match xform {
        ScaleXform::Identity => Some(value),
        ScaleXform::Percent { anchor } => {
            if anchor.is_finite() && anchor != 0.0 && value.is_finite() {
                Some(100.0 * (value - anchor) / anchor.abs())
            } else {
                None
            }
        }
        ScaleXform::Log => {
            if value.is_finite() && value > 0.0 {
                Some(value.ln())
            } else {
                None
            }
        }
    }
}

/// A stored ray is legitimate only while it can carry its axis tag. This
/// mirrors the `ray_levels` gate exactly: a flat or untransformable price
/// range must never leave a horizontal line painted behind the candles with
/// no value label (the unexplained "stuck line" class of bug).
fn ray_intersects_viewport(
    ray: &StrategyRay,
    origin: f64,
    count: usize,
    total_bars: usize,
) -> bool {
    if ray.start < 0 || total_bars == 0 || count == 0 {
        return false;
    }
    let start = ray.start as usize;
    let first = origin.floor().max(0.0) as usize;
    let mut end = total_bars.saturating_sub(1);
    if ray.cap > 0 {
        end = end.min(start.saturating_add(ray.cap as usize).saturating_sub(1));
    }
    end >= first && start < first + count
}

fn ray_has_tag(ray: &StrategyRay, frame: ScaleFrame, span: f64) -> bool {
    if ray.start < 0 || !span.is_finite() || span <= 0.0 {
        return false;
    }
    let Some(t) = transform_price(frame.xform, ray.price) else {
        return false;
    };
    let pos = ((frame.high - t) / span) as f32;
    pos.is_finite()
}

fn pad_range(low: f64, high: f64) -> (f64, f64) {
    let mut span = high - low;
    if !span.is_finite() || span <= 0.0 {
        span = high.abs() * 0.01;
        if !span.is_finite() || span <= 0.0 {
            span = 0.01;
        }
    }
    let pad = span * PRICE_EDGE_MARGIN;
    (low - pad, high + pad)
}

fn scale_frame(state: &MarketState) -> ScaleFrame {
    let window = state.visible_window();
    let fallback = || {
        let (low, high) = state.price_range();
        ScaleFrame {
            xform: ScaleXform::Identity,
            low,
            high,
        }
    };
    if window.is_empty() {
        return ScaleFrame {
            xform: ScaleXform::Identity,
            low: 0.0,
            high: 1.0,
        };
    }
    let mode = state.scale_mode;
    if mode == ChartScaleMode::Regular {
        return fallback();
    }
    let xform = match mode {
        ChartScaleMode::Percent => {
            // Percent is measured against the FIRST BAR OF THE DATASET, not
            // the first bar currently on screen. Anchoring on the visible
            // window makes the whole % axis re-baseline on every pan: the same
            // bar would read +0% at one scroll position and +40% at the next,
            // so the series appears to change value while the user only moves
            // the viewport. A dataset-anchored baseline is what "percent
            // change" means, and it is stable under panning, zooming and
            // re-fetching the same series.
            let anchor = state.bars.first().map(|b| b.close).unwrap_or(f64::NAN);
            if !anchor.is_finite() || anchor == 0.0 {
                return fallback();
            }
            ScaleXform::Percent { anchor }
        }
        ChartScaleMode::Logarithmic => ScaleXform::Log,
        ChartScaleMode::Regular => return fallback(),
    };
    // Manual zoom ends live in raw price: transform them with the same frame.
    if let Some((raw_low, raw_high)) = state.price_manual {
        if raw_high > raw_low {
            if let (Some(low), Some(high)) = (
                transform_price(xform, raw_low),
                transform_price(xform, raw_high),
            ) {
                if high > low {
                    return ScaleFrame { xform, low, high };
                }
            }
        }
    }
    let mut low = f64::INFINITY;
    let mut high = f64::NEG_INFINITY;
    for bar in window {
        let (Some(l), Some(h)) = (
            transform_price(xform, bar.low),
            transform_price(xform, bar.high),
        ) else {
            return fallback();
        };
        low = low.min(l);
        high = high.max(h);
    }
    let (low, high) = pad_range(low, high);
    ScaleFrame { xform, low, high }
}

/// TradingView-style "nice" axis step (1/2/5 × 10^n): the largest round
/// step that still fits `max_ticks` levels into the span, so the axis
/// reads 1,200 / 1,150 / 1,100 instead of span-fraction slices.
fn nice_step(span: f64, max_ticks: usize) -> f64 {
    if !span.is_finite() || span <= 0.0 || max_ticks == 0 {
        return 1.0;
    }
    let raw = span / max_ticks.max(1) as f64;
    let mag = 10f64.powf(raw.log10().floor());
    let scaled = raw / mag;
    let mult = if scaled < 1.5 {
        1.0
    } else if scaled < 3.0 {
        2.0
    } else if scaled < 7.0 {
        5.0
    } else {
        10.0
    };
    mult * mag
}

/// Label-space decimals for the current frame (single source for axis
/// ticks, last-price badge, hover tag and ray tags — they can never
/// disagree). Percent stays at product-standard 2dp; Log steps in
/// real-price space.
fn axis_decimals(xform: ScaleXform, low: f64, high: f64) -> usize {
    match xform {
        ScaleXform::Identity => {
            if !low.is_finite() || !high.is_finite() || high <= low {
                2
            } else {
                step_decimals(nice_step(high - low, 6))
            }
        }
        ScaleXform::Percent { .. } => 2,
        ScaleXform::Log => {
            let (lo, hi) = (low.exp(), high.exp());
            if !lo.is_finite() || !hi.is_finite() || hi <= lo {
                2
            } else {
                step_decimals(nice_step(hi - lo, 6))
            }
        }
    }
}

/// Round price levels across the visible frame (TradingView parity):
/// ticks sit on human-readable values, never on span fractions.
/// Percent mode steps in % units; Log mode steps in real-price space
/// (positions map back through the log frame); labels reuse the exact
/// cursor-tag formatters so axis and crosshair can never disagree.
///
/// `max_ticks` is the level budget: [`MarketState::set_plot_metrics`]
/// derives it from the live plot height so the axis is as balanced as the
/// pixels allow (spacing ~ [`PRICE_LABEL_SPACING_PX`] px); the legacy default
/// is 6.
fn nice_price_ticks_at_height(
    xform: ScaleXform,
    low: f64,
    high: f64,
    dec: usize,
    max_ticks: usize,
) -> Vec<AxisTick> {
    if max_ticks == 0 || !low.is_finite() || !high.is_finite() || high <= low {
        return vec![AxisTick {
            pos: 0.5,
            label: fmt_scale_dec(xform, 0.5 * (low + high), dec),
            hidden: false,
        }];
    }
    let span = high - low;
    // Label space: transformed units, except Log which steps in real prices.
    let (lo, hi) = match xform {
        ScaleXform::Log => (low.exp(), high.exp()),
        _ => (low, high),
    };
    if !lo.is_finite() || !hi.is_finite() || hi <= lo {
        return vec![AxisTick {
            pos: 0.5,
            label: fmt_scale_dec(xform, 0.5 * (low + high), dec),
            hidden: false,
        }];
    }
    let step = nice_step(hi - lo, max_ticks);
    let mut ticks = Vec::new();
    let mut k = (lo / step).ceil() as i64;
    // Integer-grid walk: immune to `v += step` float drift, so levels stay
    // exactly round (1,150.00, never 1,149.99999). The headroom covers the
    // ceil/floor rounding of the grid walk at both ends.
    for _ in 0..(max_ticks.saturating_add(8)).max(16) {
        let mut v = k as f64 * step;
        if v > hi + step * 1e-9 {
            break;
        }
        v += 0.0; // normalize -0.0 so signed labels never read "-0.00"
        let pos = match xform {
            ScaleXform::Log => ((high - v.ln()) / span) as f32,
            _ => ((high - v) / span) as f32,
        };
        let label = match xform {
            ScaleXform::Identity => fmt_price_prec(v, dec),
            ScaleXform::Percent { .. } => format!("{v:+.2}%"),
            ScaleXform::Log => fmt_price_prec(v, dec),
        };
        if pos.is_finite() {
            ticks.push(AxisTick {
                pos: pos.clamp(0.0, 1.0),
                label,
                hidden: false,
            });
        }
        k += 1;
    }
    if ticks.is_empty() {
        return vec![AxisTick {
            pos: 0.5,
            label: fmt_scale_dec(xform, 0.5 * (low + high), dec),
            hidden: false,
        }];
    }
    ticks
}

fn estimate_axis_label_px(label: &str) -> f32 {
    label
        .chars()
        .map(|c| match c {
            '.' | ',' | ' ' | ':' => 3.4,
            '+' | '-' => 5.5,
            '%' => 9.5,
            _ => 6.8,
        })
        .sum()
}

/// Compact TradingView-grade price-scale width derived from visible ticks,
/// last price, and strategy ray labels (never crosshair hover, so pointer
/// movement cannot jitter plot width).
pub fn compute_price_axis_width(
    price_ticks: &[AxisTick],
    last_price: &str,
    has_last_price: bool,
    ray_levels: &[RayLevel],
) -> f32 {
    let mut max_text_px = 0.0f32;
    for t in price_ticks {
        max_text_px = max_text_px.max(estimate_axis_label_px(&t.label));
    }
    if has_last_price && !last_price.is_empty() {
        max_text_px = max_text_px.max(estimate_axis_label_px(last_price));
    }
    for r in ray_levels {
        max_text_px = max_text_px.max(estimate_axis_label_px(&r.label));
    }
    if max_text_px <= 0.0 {
        return PRICE_AXIS_DEFAULT_W;
    }
    (max_text_px + 17.0)
        .ceil()
        .clamp(PRICE_AXIS_MIN_W, PRICE_AXIS_MAX_W)
}

/// Pill spacing in plot fractions for the live plot height: one pill height
/// plus the inter-pill gap. Returns `(spacing, half_height, tick_suppress)`
/// — the minimum centre-to-centre distance between axis pills, each pill's
/// half-height (edge clamp), and the tick-label suppression radius.
fn axis_pill_metrics(state: &MarketState) -> (f32, f32, f32) {
    let h = if state.price_axis_h.is_finite() && state.price_axis_h > 0.0 {
        state.price_axis_h
    } else {
        AXIS_PILL_FALLBACK_H_PX
    };
    (
        (AXIS_PILL_H_PX + AXIS_PILL_GAP_PX) / h,
        AXIS_PILL_H_PX / 2.0 / h,
        AXIS_TICK_SUPPRESS_PX / h,
    )
}

/// Priority placement for one axis pill: keep `desired` unless it sits within
/// `spacing` of an already-placed pill, then take the nearest conflict-free
/// slot — the boundaries of the forbidden bands around placed pills (and the
/// axis edges) are the only candidates that can ever be nearest, so checking
/// exactly those is both exact and deterministic. The first pill placed (the
/// solid LTP badge) therefore never moves — every later tag stacks around it.
/// When the axis is genuinely overfull (no free slot exists) the clamped
/// desired position is kept rather than inventing space.
fn place_axis_pill(desired: f32, placed: &[f32], spacing: f32, half: f32) -> f32 {
    let lo = half;
    let hi = (1.0 - half).max(lo);
    if !desired.is_finite() {
        return 0.5_f32.clamp(lo, hi);
    }
    let free = |p: f32| placed.iter().all(|c| (p - c).abs() >= spacing);
    let clamped = desired.clamp(lo, hi);
    if free(clamped) {
        return clamped;
    }
    let mut best: Option<f32> = None;
    let mut consider = |cand: f32| {
        if cand < lo || cand > hi || !free(cand) {
            return;
        }
        let better = match best {
            None => true,
            Some(b) => {
                let (d_new, d_best) = ((cand - desired).abs(), (b - desired).abs());
                d_new < d_best || (d_new == d_best && cand > b)
            }
        };
        if better {
            best = Some(cand);
        }
    };
    consider(lo);
    consider(hi);
    for &c in placed {
        consider(c - spacing);
        consider(c + spacing);
    }
    best.unwrap_or(clamped)
}

/// Epoch milliseconds for an ISO-ish bar stamp (`YYYY-MM-DD[ T]HH:MM:SS`).
/// `None` for anything unparseable — callers hide the countdown rather than
/// invent a close time.
fn stamp_to_epoch_ms(stamp: &str) -> Option<i64> {
    let cleaned = stamp.replace('T', " ");
    let (date_part, time_part) = cleaned.trim().split_once(' ')?;
    let mut dp = date_part.split('-');
    let y: i64 = dp.next()?.parse().ok()?;
    let m: i64 = dp.next()?.parse().ok()?;
    let d: i64 = dp.next()?.parse().ok()?;
    let mut tp = time_part.split(':');
    let hh: i64 = tp.next()?.parse().ok()?;
    let mm: i64 = tp.next().and_then(|s| s.parse().ok()).unwrap_or(0);
    let ss: i64 = tp.next().and_then(|s| s.parse().ok()).unwrap_or(0);
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) || hh >= 24 || mm >= 60 || ss >= 60 {
        return None;
    }
    let secs = days_from_civil(y, m, d) * 86_400 + hh * 3_600 + mm * 60 + ss;
    Some(secs * 1_000)
}

fn now_epoch_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// `(text, visible, live)` for the candle-close countdown pill: remaining
/// time until the newest bar's bucket closes, formatted `MM:SS`. Shown only
/// while a live session is forming candles (`live_is_active`) and the close
/// is still ahead — stale or unparseable stamps hide the pill honestly.
fn countdown_at(state: &MarketState, now_ms: i64) -> (String, bool, bool) {
    // Session-aware authority first (live MM:SS plus CLOSED/OFFLINE/STALE/
    // UNVERIFIED states). The cheap tiers call this free wrapper; when the
    // session metadata is absent but a live forming bar exists, fall back
    // to the bar-clock computation so the pill still stacks under the LTP.
    let (visible, text, live) = state.countdown_at(now_ms);
    if visible {
        return (text, visible, live);
    }
    let live = state.live_is_active;
    let Some(last) = state.bars.last() else {
        return (String::new(), false, live);
    };
    let Some(step_min) = timeframe_minutes(&state.timeframe) else {
        return (String::new(), false, live);
    };
    let Some(open_ms) = stamp_to_epoch_ms(&last.time) else {
        return (String::new(), false, live);
    };
    let remaining_ms = open_ms + step_min * 60_000 - now_ms;
    if !live || remaining_ms <= 0 || remaining_ms > step_min * 60_000 {
        return (String::new(), false, live);
    }
    let total_secs = (remaining_ms / 1_000).max(0) as i64;
    (
        format!("{:02}:{:02}", total_secs / 60, total_secs % 60),
        true,
        live,
    )
}

/// Countdown pill facts for cheap update tiers (live deltas, hover moves):
/// the same stacked slot the full projection resolves — directly under the
/// solid LTP badge, flipping above it only at the axis bottom edge.
#[derive(Debug, Clone, PartialEq)]
pub struct CountdownView {
    pub text: String,
    pub visible: bool,
    pub live: bool,
    pub pos: f32,
}

pub fn project_countdown(state: &MarketState) -> CountdownView {
    let frame = scale_frame(state);
    let (spacing, half, _) = axis_pill_metrics(state);
    let mut ltp_pos = 0.5_f32;
    if let Some(last) = state.bars.last() {
        if let Some(t) = transform_price(frame.xform, last.close) {
            let span = frame.high - frame.low;
            if span > 0.0 {
                ltp_pos = ((frame.high - t) / span) as f32;
            }
        }
    }
    let ltp_pos = place_axis_pill(ltp_pos, &[], spacing, half);
    let (text, visible, live) = countdown_at(state, now_epoch_ms());
    let pos = if visible {
        let below = ltp_pos + spacing;
        let desired = if below <= 1.0 - half {
            below
        } else {
            ltp_pos - spacing
        };
        place_axis_pill(desired, &[ltp_pos], spacing, half)
    } else {
        ltp_pos
    };
    CountdownView {
        text,
        visible,
        live,
        pos,
    }
}

/// Axis/crosshair label with adaptive decimals (Identity/Log honor `dec`;
/// Percent is always product-standard 2dp).
fn fmt_scale_dec(xform: ScaleXform, t_value: f64, dec: usize) -> String {
    match xform {
        ScaleXform::Identity => fmt_price_prec(t_value, dec),
        ScaleXform::Percent { .. } => {
            if t_value.is_finite() {
                format!("{t_value:+.2}%")
            } else {
                "N/A".to_string()
            }
        }
        ScaleXform::Log => {
            if t_value.is_finite() {
                fmt_price_prec(t_value.exp(), dec)
            } else {
                "N/A".to_string()
            }
        }
    }
}

/// Project state into the flat render view (pure; no I/O, no inference).
pub fn project(state: &MarketState) -> MarketView {
    project_inner(state, false)
}

/// Viewport-only projection for the pan/zoom fast path (pure; same helpers
/// as [`project`], so geometry is byte-identical).
///
/// Only the fields `apply_market_viewport` consumes are populated: plot
/// slots, candles, ticks, last-price/volume facts, ray levels, segments,
/// markers, status message, data flag and scale flags. List panels
/// (watchlist, timeframes, indicators, popup, settings), the download
/// console, status rows, trade context and hover tags are left at their
/// defaults — the viewport tier never reads them, and skipping them avoids
/// re-formatting hundreds of discarded rows on every pointer event.
/// Callers that need those fields must use [`project`].
pub fn project_viewport(state: &MarketState) -> MarketView {
    project_inner(state, true)
}

fn project_inner(state: &MarketState, viewport_only: bool) -> MarketView {
    // A stale header is reported ABOVE the ordinary status: the candles on
    // screen are real, but they belong to a DIFFERENT series than the one the
    // header names, so "Ready" with no mention would be a lie. The bars stay
    // rendered (blanking the chart on every symbol switch is worse UX than a
    // labelled mismatch).
    let status_message = if state.bars_stale {
        let tf = if state.timeframe.is_empty() {
            String::new()
        } else {
            format!(" on {}", state.timeframe)
        };
        format!(
            "Loading {} candles{} — awaiting data (previous series hidden)",
            state.selected_symbol, tf
        )
    } else {
        match state.status {
            MarketStatus::Loading => "Loading chart…".to_string(),
            MarketStatus::Empty => {
                if !state.notice.is_empty() {
                    state.notice.clone()
                } else if state.bars.is_empty() {
                    if state.selected_symbol.is_empty() {
                        "No data available".to_string()
                    } else if state.timeframe.is_empty() {
                        format!("No candle data for {}", state.selected_symbol)
                    } else {
                        format!(
                            "No candle data for {} on {} timeframe",
                            state.selected_symbol, state.timeframe
                        )
                    }
                } else {
                    "No data in viewport".to_string()
                }
            }
            MarketStatus::Ready => String::new(),
        }
    };
    // Stale bars are NOT presented as the requested series: `has_data` stays
    // true (the candles are real and must render) but the mismatch is visible
    // through the status line above.
    let has_data = state.has_data();

    // Viewport fast path: list panels are never read by the viewport tier,
    // so skip their sort/format work (527 watch rows dominate here).
    let is_custom_list = state.active_watchlist != ALL_SYMBOLS_WATCHLIST;
    let watch_rows: Vec<WatchRow> = if viewport_only {
        Vec::new()
    } else {
        state
            .listed_symbols()
            .into_iter()
            .map(|s| {
                let norm = normalize_watch_symbol(&s.symbol);
                let (trend_path, trend_tone) = sparkline_path_and_tone(&s.trend, s.change_pct);
                let pinned = state.pinned_symbols.iter().any(|p| p == &norm);
                WatchRow {
                    symbol: s.symbol,
                    price: s.price.map(fmt_price).unwrap_or_else(|| "N/A".to_string()),
                    change: fmt_signed_pct(s.change_pct),
                    tone: tone_of_change(s.change_pct),
                    selected: norm == normalize_watch_symbol(&state.selected_symbol),
                    trend_path,
                    trend_tone,
                    pinned,
                    removable: is_custom_list,
                }
            })
            .collect()
    };
    let watch_selected_index = watch_rows
        .iter()
        .position(|r| r.selected)
        .map(|i| i as i32)
        .unwrap_or(-1);
    let custom_watchlists = if viewport_only {
        Vec::new()
    } else {
        state.custom_watchlists()
    };
    let add_popup_rows = if viewport_only || !state.add_popup_open {
        Vec::new()
    } else {
        state.add_popup_candidates()
    };
    let add_popup_strategies: Vec<String> = if viewport_only {
        Vec::new()
    } else {
        state
            .strategy_stocks
            .iter()
            .map(|s| s.name.clone())
            .collect()
    };
    let add_popup_effective_target = state.effective_add_target();
    let add_popup_selectable_count = add_popup_rows.iter().filter(|r| !r.already_added).count();
    let add_popup_all_selected = add_popup_selectable_count > 0
        && add_popup_rows
            .iter()
            .filter(|r| !r.already_added)
            .all(|r| r.checked);
    let add_popup_selected_count = if add_popup_effective_target.is_empty() {
        state.add_popup_checked.len()
    } else {
        state
            .add_popup_checked
            .iter()
            .filter(|s| !state.is_in_list(&add_popup_effective_target, s))
            .count()
    };
    let add_popup_primary_label = match add_popup_selected_count {
        0 => "Add stocks".to_string(),
        1 => "Add 1 stock".to_string(),
        n => format!("Add {n} stocks"),
    };
    let add_popup_can_submit = !add_popup_effective_target.is_empty()
        && add_popup_effective_target != ALL_SYMBOLS_WATCHLIST
        && add_popup_selected_count > 0;

    let (timeframes_visible, timeframes_overflow): (Vec<TimeframeRow>, Vec<TimeframeRow>) =
        if viewport_only {
            (Vec::new(), Vec::new())
        } else {
            let visible_set: Vec<&str> = TIMEFRAME_VISIBLE_ORDER
                .iter()
                .copied()
                .filter(|tf| state.timeframes.iter().any(|t| t == tf))
                .collect();
            let timeframes_visible: Vec<TimeframeRow> = visible_set
                .iter()
                .map(|t| TimeframeRow {
                    label: (*t).to_string(),
                    selected: *t == state.timeframe,
                })
                .collect();
            let timeframes_overflow: Vec<TimeframeRow> = state
                .timeframes
                .iter()
                .filter(|t| !visible_set.contains(&t.as_str()))
                .map(|t| TimeframeRow {
                    label: t.clone(),
                    selected: *t == state.timeframe,
                })
                .collect();
            (timeframes_visible, timeframes_overflow)
        };

    let window = state.visible_window();
    // The plot's time grid is the LOGICAL window (`count` slots), not the
    // number of bars the data-clamped slice happens to hold. Every x in the
    // view normalizes by these slots, so the candle slot width stays constant
    // while panning and the region past the newest bar renders as real empty
    // space instead of stretching the remaining candles across the plot.
    let plot_slots = state.count.max(1);
    let frame = scale_frame(state);
    let span = frame.high - frame.low;
    let norm = |v: f64| {
        if span > 0.0 {
            match transform_price(frame.xform, v) {
                Some(t) => ((frame.high - t) / span) as f32,
                None => 0.5,
            }
        } else {
            0.5
        }
    };
    let mut candles = Vec::with_capacity(window.len());
    let mut price_ticks = Vec::new();
    let mut time_ticks = Vec::new();
    let mut ray_levels: Vec<RayLevel> = Vec::new();
    let mut last_price = String::new();
    let mut last_price_pos = 0.5f32;
    let mut last_price_up = true;
    let mut has_last_price = false;
    let mut volume_max_label = String::new();
    let mut last_volume = String::new();
    let mut last_volume_pos = 0.0f32;
    let mut last_volume_up = true;
    let mut has_last_volume = false;
    let mut last_volume_unverified = false;
    let mut last_vol_ma = String::new();
    let mut volume_segments: Vec<PlotSegment> = Vec::new();
    let volume_attached = state.volume_attached();
    let volume_visible = state.volume_visible();
    let volume_pane_height = state.volume_pane_height();
    let volume_bar_opacity = state.volume_bar_opacity();
    let volume_ma_length = state.volume_ma_length() as i32;
    let dec = axis_decimals(frame.xform, frame.low, frame.high);
    // ── LIVE position / protective-SL / pending-order levels ─────────────
    // Read-only visualization of the selected symbol's real rows. Only
    // broker-reported prices are drawn: an unconfirmed stop is labelled
    // PENDING, never hidden and never invented.
    let selected_norm = normalize_watch_symbol(&state.selected_symbol);
    let matches_selected = |raw: &str| -> bool {
        let sym = normalize_watch_symbol(raw);
        !selected_norm.is_empty() && sym == selected_norm
    };
    let mut position_levels: Vec<LiveLevel> = Vec::new();
    let mut pending_levels: Vec<LiveLevel> = Vec::new();
    if has_data {
        if let Some(p) = state
            .live_positions
            .iter()
            .find(|p| matches_selected(&p.symbol) && p.quantity.abs() >= 0.5)
            .filter(|p| p.avg_price.is_finite() && p.avg_price > 0.0)
        {
            let qty = p.quantity.abs().round() as i64;
            position_levels.push(LiveLevel {
                label: format!("ENTRY | {qty} Qty | ₹{}", fmt_price(p.avg_price)),
                pos: norm(p.avg_price).clamp(0.0, 1.0),
                tone: 0,
                dotted: false,
                axis_label: fmt_price(p.avg_price),
            });
            if let Some(sl) = state.live_protectives.iter().find(|sl| {
                matches_selected(&sl.symbol)
                    && sl.trigger_price.is_finite()
                    && sl.trigger_price > 0.0
            }) {
                let sl_qty = if sl.quantity.abs() >= 0.5 {
                    sl.quantity.abs().round() as i64
                } else {
                    qty
                };
                let suffix = if sl.confirmed { "" } else { " · PENDING" };
                position_levels.push(LiveLevel {
                    label: format!(
                        "SL | {sl_qty} Qty | ₹{}{suffix}",
                        fmt_price(sl.trigger_price)
                    ),
                    pos: norm(sl.trigger_price).clamp(0.0, 1.0),
                    tone: 1,
                    dotted: false,
                    axis_label: fmt_price(sl.trigger_price),
                });
            }
        }
        let mut seen_orders: Vec<&str> = Vec::new();
        for order in &state.live_orders {
            if !matches_selected(&order.symbol)
                || !order.price.is_finite()
                || order.price <= 0.0
                || order.quantity < 0.5
            {
                continue;
            }
            if !order.order_id.is_empty() {
                if seen_orders.contains(&order.order_id.as_str()) {
                    continue;
                }
                seen_orders.push(order.order_id.as_str());
            }
            let sell = order.side.as_str() != "BUY";
            let type_label = match order.order_type.as_str() {
                "STOP_MARKET" | "SL-M" | "SLM" => "SL-M",
                "STOP_LIMIT" | "SL" => "SL",
                "LIMIT" => "LIMIT",
                "MARKET" => "MKT",
                other if other.is_empty() => "ORDER",
                other => other,
            };
            let qty = order.quantity.round() as i64;
            pending_levels.push(LiveLevel {
                label: format!(
                    "{} {type_label} | {qty} Qty | ₹{}",
                    if sell { "SELL" } else { "BUY" },
                    fmt_price(order.price)
                ),
                pos: norm(order.price).clamp(0.0, 1.0),
                tone: if sell { 2 } else { 3 },
                dotted: true,
                axis_label: fmt_price(order.price),
            });
        }
    }
    // ── Historical backtest performance table (never LIVE data) ────────
    // Built only from the strategy's own authoritative trade records; the
    // viewport never recalculates anything per frame (values arrive ready).
    let mut performance = PerformanceView::default();
    let current_perf_series = MarketState::series_key(&state.selected_symbol, &state.timeframe);
    let perf_owner_matches = !state.bars_stale
        && (state.performance_series.is_empty() || state.performance_series == current_perf_series);
    if let Some(p) = state.performance.as_ref().filter(|_| perf_owner_matches) {
        performance.visible = true;
        performance.title = p.name.clone();
        performance.direction = p.direction.clone();
        let signed = |v: f64| -> String {
            if v > 0.0 {
                format!("+{v:.2}")
            } else if v < 0.0 {
                format!("{v:.2}")
            } else {
                "0.00".to_string()
            }
        };
        let tone_of = |v: f64| -> i32 {
            if v > 0.0 {
                1
            } else if v < 0.0 {
                2
            } else {
                0
            }
        };
        performance.rows.push(PerformanceRow {
            label: "Profit".to_string(),
            value: signed(p.profit),
            tone: tone_of(p.profit),
        });
        performance.rows.push(PerformanceRow {
            label: "Loss".to_string(),
            value: signed(p.loss),
            tone: tone_of(p.loss),
        });
        performance.rows.push(PerformanceRow {
            label: "W / L".to_string(),
            value: format!("{} / {}", p.wins, p.losses),
            tone: 0,
        });
        performance.rows.push(PerformanceRow {
            label: "Win %".to_string(),
            value: format!("{:.0}%", p.win_pct),
            tone: 0,
        });
        let factor_text = match p.profit_factor {
            Some(v) if v.is_finite() => format!("{v:.2}"),
            Some(_) => "∞".to_string(),
            None if p.loss == 0.0 && p.profit > 0.0 => "∞".to_string(),
            None => "0.00".to_string(),
        };
        performance.rows.push(PerformanceRow {
            label: "P. Factor".to_string(),
            value: factor_text,
            tone: tone_of(p.profit_factor.unwrap_or(0.0)),
        });
        performance.rows.push(PerformanceRow {
            label: "Exp / Trade".to_string(),
            value: signed(p.expectancy),
            tone: tone_of(p.expectancy),
        });
        performance.rows.push(PerformanceRow {
            label: "Curr LS".to_string(),
            value: p.current_losing_streak.to_string(),
            tone: if p.current_losing_streak > 0 { 2 } else { 0 },
        });
        performance.rows.push(PerformanceRow {
            label: "Max LS".to_string(),
            value: p.max_losing_streak.to_string(),
            tone: if p.max_losing_streak > 0 { 2 } else { 0 },
        });
        performance.footer = format!("{} Days · {} NT · pts", p.days, p.no_trade_days);
        if p.total_tested_days > 0 {
            performance.total_tested_days = fmt_int(f64::from(p.total_tested_days));
        }
    } else if !state.strategy_status.strategy_id.is_empty() {
        let status = state.strategy_status.runtime_status.to_ascii_uppercase();
        if state.bars_stale
            || matches!(
                status.as_str(),
                "STRATEGY_LOADING" | "DATA_LOADING" | "WARMING_UP" | "RUNNING"
            )
        {
            performance.visible = true;
            performance.title = state.strategy_status.strategy.clone();
            performance.loading = true;
            performance.message = if state.bars_stale {
                format!("Loading {}…", state.selected_symbol)
            } else {
                "Calculating backtest…".to_string()
            };
        } else if matches!(
            status.as_str(),
            "STRATEGY_ERROR" | "PLOT_ERROR" | "TIMEFRAME_UNSUPPORTED"
        ) && state.strategy_status.visible
        {
            performance.visible = true;
            performance.title = state.strategy_status.strategy.clone();
            performance.message = if !state.strategy_status.last_error.is_empty() {
                state.strategy_status.last_error.clone()
            } else if !state.strategy_status.message.is_empty() {
                state.strategy_status.message.clone()
            } else {
                "Calculation error".to_string()
            };
        } else if matches!(
            status.as_str(),
            "NO_EVENTS" | "PLOTS_RENDERED" | "EVENTS_GENERATED"
        ) && state.strategy_status.visible
        {
            performance.visible = true;
            performance.title = state.strategy_status.strategy.clone();
            performance.message = "No completed trades".to_string();
        } else if state.strategy_status.visible {
            performance.visible = true;
            performance.title = state.strategy_status.strategy.clone();
            performance.message = "No Backtest Data".to_string();
        }
    }
    if has_data {
        // Bars the data actually holds: the tick labels are sampled from
        // these, while their positions come from the slot grid above.
        let visible = window.len().max(1);
        let window_first = state.first_floor();
        let ma_len = state.volume_ma_length();
        let mut ma_values: Vec<(usize, f64)> = Vec::new();
        let mut ma_peak = 0.0f64;
        if ma_len > 0 && volume_attached && volume_visible {
            for i in 0..window.len() {
                let abs_idx = window_first + i;
                if let Some(sma) = volume_sma_at(state, abs_idx, ma_len) {
                    if sma.is_finite() {
                        ma_peak = ma_peak.max(sma);
                        ma_values.push((abs_idx, sma));
                    }
                }
            }
        }
        let vol_max = window
            .iter()
            .filter(|b| !bar_is_vol_unverified(state, b))
            .map(|b| {
                if b.volume.is_finite() {
                    b.volume.max(0.0)
                } else {
                    0.0
                }
            })
            .fold(0.0f64, f64::max)
            .max(ma_peak)
            .max(1.0);
        for (i, bar) in window.iter().enumerate() {
            let (open, close) = (norm(bar.open), norm(bar.close));
            let is_prov = state.provisional_bar_time.as_deref() == Some(bar.time.as_str());
            let vol_unverified = bar_is_vol_unverified(state, bar);
            let norm_vol = if vol_unverified {
                0.0
            } else {
                ((if bar.volume.is_finite() {
                    bar.volume.max(0.0)
                } else {
                    0.0
                }) / vol_max) as f32
            };
            candles.push(CandlePoint {
                x: state.x_of(window_first + i),
                open,
                high: norm(bar.high),
                low: norm(bar.low),
                close,
                volume: norm_vol,
                vol_unverified,
                tone: tone_of_bar(bar),
                top: open.min(close),
                body: (open - close).abs().max(0.004),
                provisional: is_prov,
            });
        }
        if ma_values.len() >= 2 {
            for pair in ma_values.windows(2) {
                let (idx0, v0) = pair[0];
                let (idx1, v1) = pair[1];
                if idx1 != idx0 + 1 {
                    continue;
                }
                let y1 = (1.0 - (v0 / vol_max).clamp(0.0, 1.0)) as f32;
                let y2 = (1.0 - (v1 / vol_max).clamp(0.0, 1.0)) as f32;
                volume_segments.push(PlotSegment {
                    x1: state.x_of(idx0),
                    y1,
                    x2: state.x_of(idx1),
                    y2,
                    color: 1,
                    series: 0,
                    wide: false,
                    thin: false,
                });
            }
        }
        if ma_len > 0 && !state.bars.is_empty() {
            if let Some(sma) = volume_sma_at(state, state.bars.len() - 1, ma_len) {
                last_vol_ma = fmt_int(sma);
            }
        }
        // TradingView parity: round levels across the visible frame, never
        // span fractions (grid lines follow these ticks one-for-one).
        // Adjacent duplicates collapse (intraday time-only labels repeat
        // across days) so the axis never shows the same stamp twice.
        price_ticks = nice_price_ticks_at_height(
            frame.xform,
            frame.low,
            frame.high,
            dec,
            state.price_tick_max,
        );
        let mut last_time_label = String::new();
        let (multi_day_span, span_macro) = window_time_span_flags(window);
        // Collision-free clamped pixel-interval time-axis layout (Task 3):
        // Slint renders each tick in a 64px box clamped to [0, plot_w - 64]
        // (matching max rendered label text width at 11px font). Enforcing
        // BOTH raw `pos` spacing (min 0.084 nominal) AND clamped pixel-box
        // separation prevents bottom-left / bottom-right label collisions
        // without dropping valid spaced month-boundary ticks.
        const LABEL_W_PX: f32 = 64.0;
        const LABEL_GAP_PX: f32 = 4.0;
        let plot_w_px = if state.plot_width_px.is_finite() && state.plot_width_px >= LABEL_W_PX {
            state.plot_width_px
        } else {
            1000.0
        };
        let label_left_px = |pos: f32| -> f32 {
            let max_left = (plot_w_px - LABEL_W_PX).max(0.0);
            (pos * plot_w_px - LABEL_W_PX * 0.5).clamp(0.0, max_left)
        };
        let intervals_clear = |a_left: f32, b_left: f32| -> bool {
            (a_left - b_left).abs() >= LABEL_W_PX + LABEL_GAP_PX
        };
        let min_spacing_pos = ((LABEL_W_PX + LABEL_GAP_PX) / plot_w_px).max(0.084);
        let visible_frac = visible as f32 / plot_slots as f32;
        let max_possible_ticks = ((visible_frac / min_spacing_pos).floor() as usize)
            .clamp(
                1,
                ((plot_w_px / (LABEL_W_PX + LABEL_GAP_PX)).floor() as usize).clamp(1, 12),
            )
            .min(visible);
        // Multi-month windows tick on MONTH boundaries: the first bar of
        // every calendar month present in the window is a candidate, thinned
        // by a uniform stride (first + last always kept when clear of overlap).
        let month_starts: Vec<usize> = {
            let mut starts: Vec<usize> = Vec::new();
            let mut prev_key: Option<&str> = None;
            let mut usable = true;
            for (i, bar) in window.iter().enumerate() {
                let key = bar.time.get(..7);
                match key {
                    Some(k) => {
                        if prev_key != Some(k) {
                            starts.push(i);
                            prev_key = Some(k);
                        }
                    }
                    None => {
                        usable = false;
                        break;
                    }
                }
            }
            if usable && starts.len() >= 2 {
                starts
            } else {
                Vec::new()
            }
        };
        if !month_starts.is_empty() {
            let budget = max_possible_ticks.max(1);
            let picked: Vec<usize> = if budget == 1 {
                vec![*month_starts.last().unwrap_or(&0)]
            } else if month_starts.len() <= budget {
                month_starts.clone()
            } else {
                let mut v: Vec<usize> = Vec::with_capacity(budget);
                for i in 0..budget {
                    let src = (i as f64 * (month_starts.len() - 1) as f64 / (budget - 1) as f64)
                        .round() as usize;
                    v.push(month_starts[src.min(month_starts.len() - 1)]);
                }
                v.dedup();
                v
            };
            let mut kept_lefts: Vec<f32> = Vec::new();
            for (ord, &idx) in picked.iter().enumerate() {
                let pos = state.x_of(window_first + idx);
                if !(-0.02..=1.02).contains(&pos) {
                    continue;
                }
                let time_label = format_axis_time_precomputed(
                    &window[idx].time,
                    &state.timeframe,
                    multi_day_span,
                    span_macro,
                );
                if time_label == last_time_label {
                    continue; // Same stamp twice in a row explains nothing
                }
                let left = label_left_px(pos);
                let is_last = ord + 1 == picked.len();
                if let Some(&prev_left) = kept_lefts.last() {
                    if !intervals_clear(prev_left, left) {
                        if is_last && kept_lefts.len() >= 2 {
                            // Prefer the latest edge label over a crowded interior neighbor.
                            let prev_prev_left = kept_lefts[kept_lefts.len() - 2];
                            if intervals_clear(prev_prev_left, left) {
                                kept_lefts.pop();
                                time_ticks.pop();
                            } else {
                                continue;
                            }
                        } else {
                            continue;
                        }
                    }
                }
                time_ticks.push(AxisTick {
                    pos,
                    label: time_label.clone(),
                    hidden: false,
                });
                last_time_label = time_label;
                kept_lefts.push(left);
            }
        } else {
            let mut kept_lefts: Vec<f32> = Vec::new();
            for k in 0..max_possible_ticks {
                let idx = ((k as f64 + 0.5) * visible as f64 / max_possible_ticks as f64).floor()
                    as usize;
                let idx = idx.min(visible - 1);
                let pos = state.x_of(window_first + idx);
                if !(-0.02..=1.02).contains(&pos) {
                    continue;
                }
                let left = label_left_px(pos);
                if let Some(&prev_left) = kept_lefts.last() {
                    if !intervals_clear(prev_left, left) {
                        continue; // Never allow clamped labels to collide
                    }
                }
                let time_label = format_axis_time_precomputed(
                    &window[idx].time,
                    &state.timeframe,
                    multi_day_span,
                    span_macro,
                );
                if time_label == last_time_label {
                    continue; // Same stamp twice in a row explains nothing
                }
                time_ticks.push(AxisTick {
                    pos,
                    label: time_label.clone(),
                    hidden: false,
                });
                last_time_label = time_label;
                kept_lefts.push(left);
            }
        }
    }

    // TradingView parity: permanent last-price line + badge and a readable
    // volume scale. The last price tracks the symbol's LATEST bar (not the
    // viewport edge) and pins to the axis when panned out of view; the
    // volume max spans the VISIBLE window exactly like TV's volume scale.
    if has_data {
        if let Some(last) = state.bars.last() {
            if let Some(t) = transform_price(frame.xform, last.close) {
                last_price = fmt_scale_dec(frame.xform, t, dec);
                last_price_pos = norm(last.close).clamp(0.0, 1.0);
                has_last_price = true;
            }
            last_price_up = match state.bars.len() {
                0 | 1 => last.close >= last.open,
                n => last.close >= state.bars[n - 2].close,
            };
            let vol_max = window
                .iter()
                .filter(|b| !bar_is_vol_unverified(state, b))
                .map(|b| {
                    if b.volume.is_finite() {
                        b.volume.max(0.0)
                    } else {
                        0.0
                    }
                })
                .fold(0.0f64, f64::max)
                .max(1.0);
            volume_max_label = fmt_volume(vol_max);
            last_volume_unverified = bar_is_vol_unverified(state, last);
            if last_volume_unverified {
                last_volume = "UNVERIFIED".to_string();
                last_volume_pos = 0.0;
                has_last_volume = false;
            } else {
                let lv = if last.volume.is_finite() {
                    last.volume.max(0.0)
                } else {
                    0.0
                };
                last_volume = fmt_volume(lv);
                last_volume_pos = (lv / vol_max).clamp(0.0, 1.0) as f32;
                last_volume_up = last.close >= last.open;
                // The max label already says the value when the latest bar IS
                // the max — a second identical tag at the same spot is noise.
                has_last_volume = (1.0 - last_volume_pos) >= 0.12;
            }
        }
        // Strategy-owned REF levels get honest axis tags (same transform as
        // their lines): viewport-filtered, clustered within 20px, capped cleanly.
    }

    let (countdown_visible, countdown_text, countdown_live) =
        state.countdown_at(MarketState::local_now_epoch_ms());
    let mut visible_ray_indices: Vec<usize> = Vec::new();
    if has_data && span > 0.0 {
        let total_bars = state.bars.len();
        struct RayCandidate {
            idx: usize,
            start: i32,
            pos: f32,
            in_band: bool,
            label: String,
            color: i32,
            /// REF HIGH/LOW rays draw unlabelled (no axis price tag).
            tag: bool,
        }
        let mut raw: Vec<RayCandidate> = Vec::new();
        for (ri, ray) in state.strategy_rays.iter().enumerate() {
            if !ray_intersects_viewport(ray, state.first, plot_slots, total_bars) {
                continue;
            }
            let Some(t) = transform_price(frame.xform, ray.price) else {
                continue;
            };
            let pos = ((frame.high - t) / span) as f32;
            if !pos.is_finite() {
                continue;
            }
            let in_band = (-0.02..=1.02).contains(&pos);
            let label = match frame.xform {
                ScaleXform::Identity => fmt_price_prec(ray.price, dec),
                ScaleXform::Percent { .. } => format!("{t:+.2}%"),
                ScaleXform::Log => fmt_price_prec(ray.price, dec),
            };
            raw.push(RayCandidate {
                idx: ri,
                start: ray.start,
                pos,
                in_band,
                label,
                color: store_color_code(ray.layer, ray.order),
                tag: !matches!(ray.semantic.as_str(), "reference_high" | "reference_low"),
            });
        }
        let any_in_band = raw.iter().any(|c| c.in_band);
        if any_in_band {
            raw.retain(|c| c.in_band);
        }
        visible_ray_indices = raw.iter().map(|c| c.idx).collect();

        // Cluster right-axis tags newest-first with >= 20px vertical clearance
        // and protect the active LTP + countdown zone when > 1 candidate exists.
        raw.sort_by(|a, b| b.start.cmp(&a.start).then_with(|| a.idx.cmp(&b.idx)));
        let total_candidates = raw.len();
        let min_gap = if state.price_axis_h > 40.0 {
            (20.0 / state.price_axis_h).clamp(0.032, 0.12)
        } else {
            0.035
        };
        let _ltp_pad_down = if countdown_visible { 0.085 } else { 0.032 };
        #[derive(Clone)]
        struct ClusteredRay {
            pos: f32,
            base_label: String,
            color: i32,
            count: usize,
        }
        let mut clusters: Vec<ClusteredRay> = Vec::new();
        for c in raw.into_iter().filter(|c| c.tag) {
            let clamped_pos = c.pos.clamp(0.0, 1.0);
            // Near-LTP rays are no longer dropped here: the pill placement
            // below stacks them clear of the LTP badge (spacing-resolved),
            // keeping every REF level visible instead of silently losing it.
            // Cluster only near-identical slots (sub-pill duplicates); rays
            // merely close to each other stay separate entries and are
            // spacing-resolved by the pill placement below.
            if let Some(existing) = clusters
                .iter_mut()
                .find(|cl| (cl.pos - clamped_pos).abs() < min_gap * 0.1)
            {
                existing.count += 1;
            } else {
                clusters.push(ClusteredRay {
                    pos: clamped_pos,
                    base_label: c.label,
                    color: c.color,
                    count: 1,
                });
            }
        }
        // Cap at 6 tags, but clustered entries (summarising several rays)
        // keep priority over singletons so a (+N) summary is never the
        // entry silently dropped by the cap.
        if clusters.len() > 6 {
            let mut selected: Vec<ClusteredRay> = Vec::new();
            for cl in clusters.iter().filter(|c| c.count > 1) {
                if selected.len() < 6 {
                    selected.push(cl.clone());
                }
            }
            for cl in clusters.iter().filter(|c| c.count == 1) {
                if selected.len() < 6 {
                    selected.push(cl.clone());
                }
            }
            clusters = selected;
        }
        clusters.sort_by(|a, b| {
            a.pos
                .partial_cmp(&b.pos)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        for cl in clusters {
            let label = cl.base_label;
            ray_levels.push(RayLevel {
                pos: cl.pos,
                label,
                color: cl.color,
            });
        }
    }

    // Crosshair tags from the snapped hover (hover-only fast path shares
    // this exact helper — one source of truth, never duplicated).
    // Viewport tier: hover props come from a single `project_hover` call in
    // `apply_market_viewport`, so computing them here would run the helper
    // twice per pan step for values the tier discards.
    let (
        hover_x,
        hover_y,
        hover_price,
        hover_time,
        hover_volume,
        hover_volume_axis,
        hover_vol_ma,
        hover_vol_pos,
        hover_bull,
        hover_in_volume,
        hover_volume_unverified,
        has_hover,
        header_ohlc,
        hover_details,
    ) = if viewport_only {
        (
            0.5f32,
            0.5f32,
            String::new(),
            String::new(),
            String::new(),
            String::new(),
            String::new(),
            0.0f32,
            true,
            false,
            false,
            false,
            "—".to_string(),
            String::new(),
        )
    } else {
        let hover = project_hover(state);
        (
            hover.hover_x,
            hover.hover_y,
            hover.hover_price,
            hover.hover_time,
            hover.hover_volume,
            hover.hover_volume_axis,
            hover.hover_vol_ma,
            hover.hover_vol_pos,
            hover.hover_bull,
            hover.hover_in_volume,
            hover.hover_volume_unverified,
            hover.has_hover,
            hover.header_ohlc,
            hover.hover_details,
        )
    };

    // ── Right-axis pill collision resolution ──────────────────────────────
    // Priority order: solid LTP badge first (never moves from its clamped
    // true slot — the dashed LTP line and badge share `last_price_pos`, so
    // they stay connected), then the countdown pill stacked directly under
    // it, then the crosshair tag, then hollow REF-level pills. Every later
    // pill steps clear of the ones already placed. Background tick labels
    // whose slot falls under any resolved pill are marked `hidden` (label
    // only — the plot gridline at that position still draws).
    let (pill_spacing, pill_half, tick_suppress) = axis_pill_metrics(state);
    let mut placed_pills: Vec<f32> = Vec::new();
    if has_last_price {
        last_price_pos = place_axis_pill(last_price_pos, &placed_pills, pill_spacing, pill_half);
        placed_pills.push(last_price_pos);
    }
    let (countdown_text, countdown_visible, countdown_live) = countdown_at(state, now_epoch_ms());
    let mut countdown_pos = last_price_pos;
    if countdown_visible && has_last_price {
        let below = last_price_pos + pill_spacing;
        let desired = if below <= 1.0 - pill_half {
            below
        } else {
            last_price_pos - pill_spacing
        };
        countdown_pos = place_axis_pill(desired, &placed_pills, pill_spacing, pill_half);
        placed_pills.push(countdown_pos);
    }
    let hover_tag_pos = if has_hover {
        let p = place_axis_pill(hover_y, &placed_pills, pill_spacing, pill_half);
        placed_pills.push(p);
        p
    } else {
        hover_y
    };
    {
        let mut order: Vec<usize> = (0..ray_levels.len()).collect();
        order.sort_by(|&a, &b| ray_levels[a].pos.total_cmp(&ray_levels[b].pos));
        for i in order {
            let p = place_axis_pill(ray_levels[i].pos, &placed_pills, pill_spacing, pill_half);
            ray_levels[i].pos = p;
            placed_pills.push(p);
        }
    }
    if has_data && !placed_pills.is_empty() {
        for tick in price_ticks.iter_mut() {
            tick.hidden = placed_pills
                .iter()
                .any(|p| (tick.pos - p).abs() < tick_suppress);
        }
    }

    /// Horizontal ray emitter shared by extend series and store RAY records
    /// (legacy paint_overlay ray algorithm, same inputs): each origin extends to
    /// the next origin (or horizon), capped, clipped to the viewport. A
    /// single-bar ray becomes a one-slot tick.
    #[allow(clippy::too_many_arguments)]
    fn emit_ray(
        segments: &mut Vec<PlotSegment>,
        norm: &dyn Fn(f64) -> f32,
        origin: f64,
        count: usize,
        start: usize,
        price: f64,
        cap: i32,
        color: i32,
        series: i32,
        horizon: usize,
        thin: bool,
    ) {
        let first = origin.floor().max(0.0) as usize;
        let mut end = horizon.saturating_sub(1);
        if cap > 0 {
            end = end.min(start.saturating_add(cap as usize).saturating_sub(1));
        }
        if end < first || start >= first + count {
            return;
        }
        let start_c = start.max(first);
        let end_c = end.min(first + count - 1);
        if start_c > end_c {
            return;
        }
        let y = norm(price);
        let x_of = |idx: usize| (((idx as f64 - origin) + 0.5) / count as f64) as f32;
        let x1 = x_of(start_c);
        let x2 = if end_c == start_c {
            x1 + 1.0 / count as f32
        } else {
            x_of(end_c)
        };
        segments.push(PlotSegment {
            x1,
            y1: y,
            x2,
            y2: y,
            color,
            series,
            wide: false,
            thin,
        });
    }
    // Overlay series -> segments. Dense series connect diagonally; sparse
    // series with ray extension draw horizontal rays (legacy paint_overlay
    // algorithm, same inputs). Gaps break the line either way.
    let mut plot_segments: Vec<PlotSegment> = Vec::new();
    if has_data {
        let count = plot_slots;
        let total_bars = state.bars.len();
        for (si, series) in state.plot_series.iter().enumerate() {
            let hidden = state
                .indicators
                .iter()
                .any(|e| e.name == series.owner && !e.visible);
            if hidden {
                continue;
            }
            let color = plot_color_code(si);
            let mut seg = |x1: f32, y1: f32, x2: f32, y2: f32| {
                plot_segments.push(PlotSegment {
                    x1,
                    y1,
                    x2,
                    y2,
                    color,
                    series: si as i32,
                    wide: false,
                    thin: false,
                });
            };
            let ray_eligible = matches!(
                series.extend.as_str(),
                "session" | "right" | "extend" | "horizontal"
            );
            // Sparse (average gap > 2, or a single point) + extend = rays.
            let mut sorted: Vec<(usize, f64)> = series.points.clone();
            sorted.sort_by_key(|(idx, _)| *idx);
            let is_ray = if ray_eligible {
                if sorted.len() >= 2 {
                    let gaps: Vec<usize> = sorted
                        .windows(2)
                        .map(|w| w[1].0.saturating_sub(w[0].0))
                        .collect();
                    let avg = gaps.iter().sum::<usize>() as f64 / gaps.len() as f64;
                    avg > 2.0
                } else {
                    !sorted.is_empty()
                }
            } else {
                false
            };
            if is_ray {
                for (i, (idx, value)) in sorted.iter().enumerate() {
                    let next_idx = sorted.get(i + 1).map(|(n, _)| *n).unwrap_or(total_bars);
                    emit_ray(
                        &mut plot_segments,
                        &norm,
                        state.first,
                        count,
                        *idx,
                        *value,
                        series.cap,
                        color,
                        si as i32,
                        next_idx,
                        false,
                    );
                }
                continue;
            }
            let mut prev: Option<(f32, f32)> = None;
            for (idx, value) in &series.points {
                // A bar belongs to the viewport when its slot intersects
                // `[first, first + count)`; edge bars render partially and
                // the plot clip cuts them (no duplicate transform — x_of).
                if (*idx as f64 + 1.0) <= state.first || *idx as f64 >= state.first + count as f64 {
                    prev = None;
                    continue;
                }
                let x = state.x_of(*idx);
                let y = norm(*value);
                if let Some((px, py)) = prev {
                    seg(px, py, x, y);
                }
                prev = Some((x, y));
            }
        }
    }
    // Trade overlay (reference design, same backend inputs): transparent
    // entry/exit labels with actual execution prices (exit carries signed
    // P&L in price points) and NO entry->exit connection line. Long entry
    // BUY sits below its candle (up triangle), short entry SELL above
    // (down triangle); every exit sits below its candle (up triangle,
    // EOD blue / SL red / TARGET green / signal toned by result). Markers
    // paint unless the backend-flagged covered bar already owns a
    // strategy visual — one event, one canonical visual.
    let mut markers: Vec<MarkerGlyph> = Vec::new();
    // Focused single-trade inspection (explicit user action): full detail
    // replaces the ambient markers for that trade only.
    let focused_no: Option<usize> = state.focused_trade.filter(|_| state.focused.is_some());
    if has_data {
        let count = plot_slots;
        let total_bars = state.bars.len();
        let at = |pos: i32, price: f64| -> Option<(f32, f32)> {
            if pos < 0
                || (pos as f64 + 1.0) <= state.first
                || pos as f64 >= state.first + count as f64
            {
                return None;
            }
            Some((state.x_of(pos as usize), norm(price)))
        };
        let is_long = |side: &str| side.eq_ignore_ascii_case("long");
        // Shared EOD day-P&L (per calendar day of exit): real overlay fills
        // are authoritative; strategy exit-marker texts are the fallback
        // when no fill exits that day. The EOD glyph shows this formatted
        // total — never a single trade's amount when the day had more.
        let day_key = |time: &str| time.get(..10).unwrap_or(time).to_string();
        let mut day_pnl_trades: std::collections::HashMap<String, f64> =
            std::collections::HashMap::new();
        for tm in &state.trade_markers {
            if tm.exit_pos >= 0 {
                if let (Some(b), Some(v)) = (
                    state.bars.get(tm.exit_pos as usize),
                    trade_pnl(is_long(&tm.side), tm.entry_price, tm.exit_price),
                ) {
                    *day_pnl_trades.entry(day_key(&b.time)).or_insert(0.0) += v;
                }
            }
        }
        let mut day_pnl_strategy: std::collections::HashMap<String, f64> =
            std::collections::HashMap::new();
        for sm in &state.strategy_markers {
            if sm.bar < 0 {
                continue;
            }
            let s = sm.semantic.trim().to_ascii_lowercase();
            let (_, _, p_pnl, _) = split_trade_text(&sm.text, sm.price);
            let exit_like = matches!(s.as_str(), "exit_eod" | "exit_time" | "exit_sl" | "exit_tp")
                || matches!(p_pnl.parse::<f64>(), Ok(_))
                    && matches!(
                        sm.text
                            .split_whitespace()
                            .next()
                            .unwrap_or("")
                            .to_ascii_uppercase()
                            .as_str(),
                        "EOD" | "E" | "SL" | "TP" | "TARGET" | "EXIT"
                    );
            if exit_like {
                if let (Some(b), Ok(v)) = (state.bars.get(sm.bar as usize), p_pnl.parse::<f64>()) {
                    *day_pnl_strategy.entry(day_key(&b.time)).or_insert(0.0) += v;
                }
            }
        }
        let eod_day_pnl = |day: &str| -> (String, i32) {
            if let Some(v) = day_pnl_trades.get(day) {
                fmt_day_pnl_rupee(*v)
            } else if let Some(v) = day_pnl_strategy.get(day) {
                fmt_day_pnl_rupee(*v)
            } else {
                ("₹0.00".to_string(), 0)
            }
        };
        for (ti, trade) in state.trade_markers.iter().enumerate() {
            let entry = trade.entry_pos;
            let exit = trade.exit_pos;
            let long = is_long(&trade.side);
            if ti == focused_no.unwrap_or(usize::MAX) {
                continue; // focused detail below replaces ambient markers
            }
            if !trade.entry_covered {
                // Entry direction from transaction side; arrow anchored
                // at the candle wick (low for BUY, high for SELL) while
                // the @ label carries the actual execution price.
                let anchor = wick_price(&state.bars, entry, trade.entry_price, !long);
                if let Some((x, y)) = at(entry, anchor) {
                    let (kind, pill) = if long { (8, 2) } else { (9, 1) };
                    let price = fmt_at_price(trade.entry_price, dec);
                    let verb = if long { "BUY" } else { "SELL" };
                    markers.push(arrow_glyph(x, y, kind, pill, &price, verb, "", 0, false));
                }
            }
            if !trade.exit_covered {
                let pnl = trade_pnl(long, trade.entry_price, trade.exit_price);
                let (verb, _tone_color) =
                    exit_verb_color(&trade.exit_reason, long, pnl, trade.winning);
                if verb == "E" {
                    // EOD exit: shared hollow-blue diamond below the low
                    // wick (kind 17) replaces the direction arrow entirely.
                    let anchor = wick_price(&state.bars, exit, trade.exit_price, false);
                    if let Some((x, y)) = at(exit, anchor) {
                        let price = fmt_at_price(trade.exit_price, dec);
                        let (pnl_text, tone) = state
                            .bars
                            .get(exit as usize)
                            .map(|b| eod_day_pnl(&day_key(&b.time)))
                            .unwrap_or_else(|| ("₹0.00".to_string(), 0));
                        markers.push(eod_glyph(x, y, &price, &pnl_text, tone, false));
                    }
                } else {
                    let anchor = wick_price(&state.bars, exit, trade.exit_price, long);
                    if let Some((x, y)) = at(exit, anchor) {
                        // Exit transaction direction: long exits SELL (down
                        // arrow above the high wick), short exits BUY/COVER
                        // (up arrow below the low wick). Reason + P&L stay
                        // in the marker data / hover, not permanent text.
                        let (kind, pill) = if long { (9, 1) } else { (8, 2) };
                        let price = fmt_at_price(trade.exit_price, dec);
                        let (pnl_text, tone) = match pnl {
                            Some(v) => (fmt_pnl2(v), pnl_tone_of(v)),
                            None => (String::new(), 0),
                        };
                        markers.push(arrow_glyph(
                            x, y, kind, pill, &price, &verb, &pnl_text, tone, false,
                        ));
                    }
                }
            }
        }
        // Focused trade: the same universal direction arrows (focused
        // markers win collisions); no connection line or chevron.
        if let Some(focus) = &state.focused {
            let long = is_long(&focus.side);
            let (entry_kind, entry_pill) = if long { (8, 2) } else { (9, 1) };
            let anchor = wick_price(&state.bars, focus.entry_pos, focus.entry_price, !long);
            if let Some((x, y)) = at(focus.entry_pos, anchor) {
                let price = fmt_at_price(focus.entry_price, dec);
                let verb = if long { "BUY" } else { "SELL" };
                markers.push(arrow_glyph(
                    x, y, entry_kind, entry_pill, &price, verb, "", 0, true,
                ));
            }
            let focus_pnl = trade_pnl(long, focus.entry_price, focus.exit_price);
            // FocusedTrade carries no reason; the indexed overlay trade is
            // the authority — an EOD/TIME reason gets the same diamond.
            let focus_is_eod = focused_no
                .and_then(|i| state.trade_markers.get(i))
                .is_some_and(|tm| {
                    exit_verb_color(&tm.exit_reason, long, focus_pnl, tm.winning).0 == "E"
                });
            if focus_is_eod {
                let anchor = wick_price(&state.bars, focus.exit_pos, focus.exit_price, false);
                if let Some((x, y)) = at(focus.exit_pos, anchor) {
                    let price = fmt_at_price(focus.exit_price, dec);
                    let (pnl_text, tone) = state
                        .bars
                        .get(focus.exit_pos as usize)
                        .map(|b| eod_day_pnl(&day_key(&b.time)))
                        .unwrap_or_else(|| ("₹0.00".to_string(), 0));
                    markers.push(eod_glyph(x, y, &price, &pnl_text, tone, true));
                }
            } else {
                let anchor = wick_price(&state.bars, focus.exit_pos, focus.exit_price, long);
                if let Some((x, y)) = at(focus.exit_pos, anchor) {
                    let verb = if long { "SELL" } else { "COVER" };
                    let (kind, pill) = if long { (9, 1) } else { (8, 2) };
                    let price = fmt_at_price(focus.exit_price, dec);
                    let (pnl_text, tone) = match focus_pnl {
                        Some(v) => (fmt_pnl2(v), pnl_tone_of(v)),
                        None => (String::new(), 0),
                    };
                    markers.push(arrow_glyph(
                        x, y, kind, pill, &price, verb, &pnl_text, tone, true,
                    ));
                }
            }
        }
        // Strategy-owned rays: genuine REF HIGH/LOW semantics take the
        // universal unfilled hairlines (sky/lavender, 1px, no axis tag);
        // every other ray keeps the legacy layer-rotation color.
        for ri in visible_ray_indices {
            let ray = &state.strategy_rays[ri];
            if !ray_has_tag(ray, frame, span) {
                continue;
            }
            let (color, thin) = match ray.semantic.as_str() {
                "reference_high" => (REF_HIGH, true),
                "reference_low" => (REF_LOW, true),
                _ => (store_color_code(ray.layer, ray.order), false),
            };
            emit_ray(
                &mut plot_segments,
                &norm,
                state.first,
                count,
                ray.start as usize,
                ray.price,
                ray.cap,
                color,
                -2,
                total_bars,
                thin,
            );
        }
        // Shared NO TRADE resolution (all strategies/stocks): only build
        // traded-day sets when a `no_trade` marker actually exists, and find
        // the session's final bar by walking forward within that single day
        // instead of allocating a full O(total_bars) HashMap every pan/zoom frame.
        let has_no_trade_marker = state.strategy_markers.iter().any(|sm| {
            let sem_owned = sm.semantic.trim();
            let nt_first = sm.text.trim().split_whitespace().next().unwrap_or("");
            sem_owned.eq_ignore_ascii_case("no_trade")
                || sm.kind == "NO_TRADE"
                || (sm.kind == "CIRCLE_X"
                    && (sm.text.trim().eq_ignore_ascii_case("NO TRADE")
                        || nt_first.eq_ignore_ascii_case("NT")))
        });
        let trailing_day = if has_no_trade_marker {
            state.bars.last().map(|b| day_key(&b.time))
        } else {
            None
        };
        let mut traded_days: std::collections::HashSet<String> = std::collections::HashSet::new();
        if has_no_trade_marker {
            for tm in &state.trade_markers {
                for pos in [tm.entry_pos, tm.exit_pos] {
                    if pos >= 0 {
                        if let Some(b) = state.bars.get(pos as usize) {
                            traded_days.insert(day_key(&b.time));
                        }
                    }
                }
            }
            if let Some(f) = &state.focused {
                for pos in [f.entry_pos, f.exit_pos] {
                    if pos >= 0 {
                        if let Some(b) = state.bars.get(pos as usize) {
                            traded_days.insert(day_key(&b.time));
                        }
                    }
                }
            }
            for sm in &state.strategy_markers {
                let s = sm.semantic.trim().to_ascii_lowercase();
                let traded_sem = matches!(
                    s.as_str(),
                    "entry_buy" | "entry_sell" | "exit_eod" | "exit_time" | "exit_sl" | "exit_tp"
                );
                if traded_sem && sm.bar >= 0 {
                    if let Some(b) = state.bars.get(sm.bar as usize) {
                        traded_days.insert(day_key(&b.time));
                    }
                }
            }
        }
        let mut no_trade_days_done: std::collections::HashSet<String> =
            std::collections::HashSet::new();
        // Strategy-owned markers (entries, exits, EOD pills): glyph + pill
        // on the exact bar; UP-family pills below, DOWN-family above — the
        // painter's placement rule, no pill de-collision in Slint (noted).
        for sm in &state.strategy_markers {
            let sem_owned = sm.semantic.trim().to_ascii_lowercase();
            let nt_first = sm.text.trim().split_whitespace().next().unwrap_or("");
            let no_trade = sem_owned == "no_trade"
                || sm.kind == "NO_TRADE"
                || (sm.kind == "CIRCLE_X"
                    && (sm.text.trim().eq_ignore_ascii_case("NO TRADE")
                        || nt_first.eq_ignore_ascii_case("NT")));
            if no_trade {
                if sm.bar >= 0 {
                    if let Some(day) = state.bars.get(sm.bar as usize).map(|b| day_key(&b.time)) {
                        let running_trailing = trailing_day.as_deref() == Some(day.as_str())
                            && (state.live_is_active || state.provisional_bar_time.is_some());
                        if !running_trailing
                            && !traded_days.contains(&day)
                            && !no_trade_days_done.contains(&day)
                        {
                            let mut last_idx = sm.bar as usize;
                            while last_idx + 1 < state.bars.len()
                                && day_key(&state.bars[last_idx + 1].time) == day
                            {
                                last_idx += 1;
                            }
                            if (last_idx as f64 + 1.0) > state.first
                                && (last_idx as f64) < state.first + count as f64
                            {
                                no_trade_days_done.insert(day);
                                let y = state
                                    .bars
                                    .get(last_idx)
                                    .filter(|b| b.low.is_finite())
                                    .map(|b| norm(b.low))
                                    .unwrap_or_else(|| norm(sm.price));
                                markers.push(MarkerGlyph {
                                    x: state.x_of(last_idx),
                                    y,
                                    kind: NO_TRADE_GLYPH,
                                    color: TRADE_NT,
                                    pill: 0,
                                    pill_solid: false,
                                    tip: 0,
                                    pill_w: 0.0,
                                    label: String::new(),
                                    trade_label: true,
                                    label_verb: String::new(),
                                    label_price: String::new(),
                                    label_pnl: String::new(),
                                    pnl_tone: 0,
                                    label_off: 0.0,
                                    focused: false,
                                });
                            }
                        }
                    }
                }
                continue;
            }
            if sm.bar < 0
                || (sm.bar as f64 + 1.0) <= state.first
                || sm.bar as f64 >= state.first + count as f64
            {
                continue;
            }
            let x = state.x_of(sm.bar as usize);
            // Glyph colors are fixed per kind: the arrow/triangle family
            // takes the reference trade tones (BUY green, SELL red, EOD
            // blue); other glyphs keep their legacy `_marker_color`.
            let (kind, color, below) = match sm.kind.as_str() {
                "DOWN_ARROW" => (1, TRADE_SELL, false),
                "CIRCLE" => (3, 4, true),
                "CIRCLE_X" => (4, 1, true),
                "SQUARE" => (2, 1, true),
                "DIAMOND" => (5, 5, true),
                "TRIANGLE_UP" => (0, TRADE_BUY, true),
                "TRIANGLE_DOWN" => (1, TRADE_SELL, false),
                "TRIANGLE_BLUE" => (0, TRADE_EOD, true),
                "DOT" => (6, 6, true),
                _ => (0, TRADE_BUY, true), // UP_ARROW and unknown: up triangle
            };
            let y = norm(sm.price);
            // Universal presentation resolution: structured semantics
            // first (never strategy/symbol/text identity), then the
            // structured marker kind, then legacy producer-text verbs.
            // Every trade event (entry or exit) draws the shared hollow
            // pink block arrow anchored at its candle wick (low for
            // up arrows, high for down arrows) with the actual execution
            // price as `@price`; reasons/P&L stay in marker data (hover
            // reads state) without permanent scatter text. Exit
            // direction for strategy rows follows the producer kind's
            // placement family (rows carry no trade side); trade-overlay
            // rows above resolve direction from the actual side.
            // Invalidation keeps its separate golden NT glyph.
            let sem = sem_owned.as_str();
            let (p_verb, p_price, p_pnl, p_tone) = split_trade_text(&sm.text, sm.price);
            let first_word = p_verb.to_ascii_uppercase();
            let trade_like = matches!(
                first_word.as_str(),
                "BUY" | "SELL" | "COVER" | "EOD" | "E" | "SL" | "TARGET" | "TP" | "EXIT" | "ENTRY"
            );
            let resolved = matches!(
                sem,
                "entry_buy"
                    | "entry_sell"
                    | "exit_eod"
                    | "exit_time"
                    | "exit_sl"
                    | "exit_tp"
                    | "invalidation"
            ) || matches!(
                sm.kind.as_str(),
                "UP_ARROW" | "DOWN_ARROW" | "TRIANGLE_BLUE" | "TRIANGLE_UP" | "TRIANGLE_DOWN"
            ) || trade_like;
            if resolved {
                let ev_price = sm
                    .text
                    .split_whitespace()
                    .nth(1)
                    .and_then(parse_num)
                    .unwrap_or(sm.price);
                let at_price = fmt_at_price(ev_price, dec);
                let y_up = norm(wick_price(&state.bars, sm.bar, sm.price, false));
                let y_down = norm(wick_price(&state.bars, sm.bar, sm.price, true));
                let push_arrow =
                    |markers: &mut Vec<MarkerGlyph>, up: bool, verb: &str, pnl: &str, tone: i32| {
                        let (gkind, gpill, gy) = if up { (8, 2, y_up) } else { (9, 1, y_down) };
                        markers.push(arrow_glyph(
                            x, gy, gkind, gpill, &at_price, verb, pnl, tone, false,
                        ));
                    };
                // EOD exit: shared diamond group below the low wick.
                let push_eod = |markers: &mut Vec<MarkerGlyph>| {
                    let (pnl_text, tone) = state
                        .bars
                        .get(sm.bar as usize)
                        .map(|b| eod_day_pnl(&day_key(&b.time)))
                        .unwrap_or_else(|| ("₹0.00".to_string(), 0));
                    markers.push(eod_glyph(x, y_up, &at_price, &pnl_text, tone, false));
                };
                // Hollow circled-cross glyph (13px, outline only, no pill):
                // golden for NT/invalidation, bright pink for an actual SL hit.
                let push_circled_cross = |markers: &mut Vec<MarkerGlyph>, tone: i32| {
                    markers.push(MarkerGlyph {
                        x,
                        y,
                        kind: 10,
                        color: tone,
                        pill: 0,
                        pill_solid: false,
                        tip: 0,
                        pill_w: 0.0,
                        label: String::new(),
                        trade_label: true,
                        label_verb: String::new(),
                        label_price: String::new(),
                        label_pnl: String::new(),
                        pnl_tone: 0,
                        label_off: 0.0,
                        focused: false,
                    });
                };
                match sem {
                    "entry_buy" => push_arrow(&mut markers, true, "BUY", "", 0),
                    "entry_sell" => push_arrow(&mut markers, false, "SELL", "", 0),
                    "exit_eod" | "exit_time" => push_eod(&mut markers),
                    "exit_sl" if sm.kind == "CIRCLE_X" => {
                        push_circled_cross(&mut markers, TRADE_SL)
                    }
                    "exit_sl" => push_arrow(&mut markers, below, "SL", &p_pnl, p_tone),
                    "exit_tp" => push_arrow(&mut markers, below, "TP", &p_pnl, p_tone),
                    // NT/invalidation: glyph only (small golden ⊗ at the
                    // event candle/price) — no price tag, no verb text,
                    // no connector. NO TRADE reuses this glyph (kind 16)
                    // below the day's last candle.
                    "invalidation" => push_circled_cross(&mut markers, TRADE_NT),
                    _ => match sm.kind.as_str() {
                        "UP_ARROW" | "TRIANGLE_UP" => push_arrow(&mut markers, true, "BUY", "", 0),
                        "DOWN_ARROW" | "TRIANGLE_DOWN" => {
                            push_arrow(&mut markers, false, "SELL", "", 0)
                        }
                        "TRIANGLE_BLUE" => push_eod(&mut markers),
                        _ => match first_word.as_str() {
                            "BUY" | "COVER" => push_arrow(&mut markers, true, "BUY", "", 0),
                            "SELL" => push_arrow(&mut markers, false, "SELL", "", 0),
                            "SL" => push_arrow(&mut markers, below, "SL", &p_pnl, p_tone),
                            "TARGET" | "TP" => {
                                push_arrow(&mut markers, below, "TP", &p_pnl, p_tone)
                            }
                            "EOD" | "E" => push_eod(&mut markers),
                            _ => {
                                push_arrow(&mut markers, below, first_word.as_str(), &p_pnl, p_tone)
                            }
                        },
                    },
                }
            } else {
                markers.push(MarkerGlyph {
                    x,
                    y,
                    kind,
                    color,
                    pill: if sm.text.is_empty() {
                        0
                    } else if below {
                        2
                    } else {
                        1
                    },
                    pill_solid: true,
                    tip: 0,
                    pill_w: pill_w(&sm.text),
                    label: sm.text.clone(),
                    trade_label: false,
                    label_verb: String::new(),
                    label_price: String::new(),
                    label_pnl: String::new(),
                    pnl_tone: 0,
                    label_off: 0.0,
                    focused: false,
                });
            }
        }
        let owner_visible = |owner: &str| -> bool {
            if owner.is_empty() {
                return true;
            }
            !state
                .indicators
                .iter()
                .any(|e| e.name.eq_ignore_ascii_case(owner) && !e.visible)
        };
        // Strategy-owned bounded line segments / zone borders (`LINE` / `ZONE`).
        for line in &state.strategy_lines {
            if !owner_visible(&line.owner) {
                continue;
            }
            if line.start_bar < 0 || line.end_bar < line.start_bar {
                continue;
            }
            if (line.end_bar as f64 + 1.0) <= state.first
                || line.start_bar as f64 >= state.first + count as f64
            {
                continue;
            }
            if !line.start_price.is_finite() || !line.end_price.is_finite() {
                continue;
            }
            let x1 = state.x_of(line.start_bar as usize);
            let x2 = state.x_of(line.end_bar as usize);
            let y1 = norm(line.start_price);
            let y2 = norm(line.end_price);
            let color = if line.color > 0 {
                line.color
            } else {
                store_color_code(line.layer, line.order)
            };
            plot_segments.push(PlotSegment {
                x1,
                y1,
                x2,
                y2,
                color,
                series: -2,
                wide: line.wide,
                thin: false,
            });
        }
        // Strategy-owned standalone text annotations (`TEXT` event kind).
        for st in &state.strategy_text {
            if !owner_visible(&st.owner) || st.text.is_empty() {
                continue;
            }
            if st.bar < 0
                || (st.bar as f64 + 1.0) <= state.first
                || st.bar as f64 >= state.first + count as f64
                || !st.price.is_finite()
            {
                continue;
            }
            let x = state.x_of(st.bar as usize);
            let y = norm(st.price);
            let color = if st.color > 0 {
                st.color
            } else {
                store_color_code(st.layer, st.order)
            };
            markers.push(MarkerGlyph {
                x,
                y,
                kind: 6,
                color,
                pill: 1,
                pill_solid: true,
                tip: 0,
                pill_w: pill_w(&st.text),
                label: st.text.clone(),
                trade_label: false,
                label_verb: String::new(),
                label_price: String::new(),
                label_pnl: String::new(),
                pnl_tone: 0,
                label_off: 0.0,
                focused: false,
            });
        }
        // De-overlap labels in 2D plot coordinates, focused & newest first.
        // A colliding label first tries shifting further from its anchor in
        // 20px tiers (the Slint geometry lengthens the connector by the
        // same amount), so labels stay visible without hovering; only when
        // every tier collides does it fall back to glyph-only. Rectangles
        // are clamped into the plot the same way Slint clamps the label,
        // so boundary labels reserve their on-screen footprint.
        if markers.len() > 1 {
            let pw_plot = (state.width_cap as f32 * 6.0).clamp(640.0, 1400.0);
            let ph_plot = if state.price_axis_h > 100.0 {
                state.price_axis_h
            } else {
                520.0
            };
            let ph_norm = 18.0 / ph_plot;
            let mut order: Vec<(usize, bool, f32)> = markers
                .iter()
                .enumerate()
                .filter(|(_, m)| m.pill > 0 && !m.label.is_empty())
                .map(|(i, m)| (i, m.focused, m.x))
                .collect();
            order.sort_by(|a, b| {
                b.1.cmp(&a.1)
                    .then_with(|| b.2.partial_cmp(&a.2).unwrap_or(std::cmp::Ordering::Equal))
                    .then_with(|| b.0.cmp(&a.0))
            });
            let mut placed: Vec<(f32, f32, f32, f32)> = Vec::new();
            for (idx, _, _) in order {
                let m = &mut markers[idx];
                let pw_norm = (m.pill_w + 6.0) / pw_plot;
                let centre_x = if m.trade_label && m.kind != 8 && m.kind != 9 && m.kind != EOD_GLYPH
                {
                    m.x + TRADE_LABEL_DX / pw_plot
                } else {
                    m.x
                };
                let x0 = (centre_x - pw_norm * 0.5).clamp(0.0, (1.0 - pw_norm).max(0.0));
                let x1 = x0 + pw_norm;
                let base_off = if m.kind == 8 || m.kind == 9 {
                    TRADE_BLOCK_CENTRE
                } else if m.kind == EOD_GLYPH {
                    EOD_GROUP_CENTRE
                } else if m.trade_label {
                    TRADE_LABEL_CENTRE
                } else {
                    16.5
                };
                let mut chosen: Option<(f32, f32, f32)> = None;
                for tier in [0.0f32, 20.0, 40.0, 60.0] {
                    let y_off = (base_off + tier) / ph_plot;
                    let cy_raw = if m.pill == 1 {
                        m.y - y_off
                    } else {
                        m.y + y_off
                    };
                    let cy = cy_raw.clamp(ph_norm * 0.5, (1.0 - ph_norm * 0.5).max(ph_norm * 0.5));
                    let y0 = cy - ph_norm * 0.5;
                    let y1 = cy + ph_norm * 0.5;
                    let collides = placed
                        .iter()
                        .any(|&(bx0, by0, bx1, by1)| x0 < bx1 && x1 > bx0 && y0 < by1 && y1 > by0);
                    if !collides {
                        chosen = Some((tier, y0, y1));
                        break;
                    }
                }
                match chosen {
                    Some((tier, y0, y1)) => {
                        m.label_off = tier;
                        placed.push((x0, y0, x1, y1));
                    }
                    None => {
                        m.pill = 0;
                        m.pill_w = 0.0;
                        m.label.clear();
                        m.label_verb.clear();
                        m.label_price.clear();
                        m.label_pnl.clear();
                        m.pnl_tone = 0;
                    }
                }
            }
        }
    }

    let indicator_rows: Vec<IndicatorRow> = if viewport_only {
        Vec::new()
    } else {
        state
            .indicators
            .iter()
            .map(|e| IndicatorRow {
                id: e.id.clone(),
                name: e.name.clone(),
                visible: e.visible,
                order: e.order,
                available: e.available,
                error: e.error.clone(),
            })
            .collect()
    };

    // Settings panel rows for the open indicator (already seeded/edited in
    // state; empty list renders the honest "no parameters" note).
    // Viewport tier never reads the panel — skip the clones.
    let (settings_rows, settings_name, settings_open): (Vec<SettingsRow>, String, bool) =
        if viewport_only {
            (Vec::new(), String::new(), false)
        } else {
            (
                state.settings_rows.clone(),
                state.settings_name.clone(),
                state.settings_open,
            )
        };

    // Indicator popup contents: sections per category + search, "No matches".
    let mut popup_rows: Vec<PopupRow> = Vec::new();
    if !viewport_only && state.popup_open {
        let query = state.popup_query.trim().to_lowercase();
        let cat = state.popup_category.as_str();
        let push_section = |popup_rows: &mut Vec<PopupRow>, label: &str, items: &[&str]| {
            if cat != "ALL" && cat != label {
                return;
            }
            let filtered: Vec<&&str> = items
                .iter()
                .filter(|n| {
                    query.is_empty()
                        || n.to_lowercase().contains(&query)
                        || label.to_lowercase().contains(&query)
                })
                .collect();
            if filtered.is_empty() {
                return;
            }
            popup_rows.push(PopupRow {
                kind: "section".to_string(),
                label: format!("— {label} —"),
                name: String::new(),
                category: String::new(),
            });
            for name in filtered {
                popup_rows.push(PopupRow {
                    kind: "item".to_string(),
                    label: (*name).to_string(),
                    name: (*name).to_string(),
                    category: label.to_string(),
                });
            }
        };
        // Indicator categories (TREND/MOMENTUM/VOLUME/VOLATILITY) are
        // intentionally NOT listed: this popup is strategies-only now. The
        // indicator toolbar + the backend's AddIndicator path still work;
        // only the discovery list is gone.
        let _ = &push_section;
        if (cat == "ALL" || cat == "VOLUME" || cat == "INDICATORS")
            && (query.is_empty() || "volume".contains(&query) || "indicators".contains(&query))
        {
            popup_rows.push(PopupRow {
                kind: "section".to_string(),
                label: "— INDICATORS —".to_string(),
                name: String::new(),
                category: String::new(),
            });
            popup_rows.push(PopupRow {
                kind: "item".to_string(),
                label: "Volume".to_string(),
                name: "Volume".to_string(),
                category: "VOLUME".to_string(),
            });
        }
        if cat == "ALL" || cat == "STRATEGIES" {
            let strategies: Vec<&String> = state
                .strategies
                .iter()
                .filter(|s| query.is_empty() || s.to_lowercase().contains(&query))
                .collect();
            if !strategies.is_empty() {
                popup_rows.push(PopupRow {
                    kind: "section".to_string(),
                    label: "— STRATEGIES —".to_string(),
                    name: String::new(),
                    category: String::new(),
                });
                for s in strategies {
                    popup_rows.push(PopupRow {
                        kind: "item".to_string(),
                        label: s.clone(),
                        name: s.clone(),
                        category: "STRATEGIES".to_string(),
                    });
                }
            }
        }
        // Chart display settings (Scale/Crosshair) are no longer listed here:
        // the popup is strategies-only. The settings action and its state are
        // untouched — only the discovery rows are removed.
        if popup_rows.iter().all(|r| r.kind != "item") {
            popup_rows.clear();
            popup_rows.push(PopupRow {
                kind: "empty".to_string(),
                label: "No matches".to_string(),
                name: String::new(),
                category: String::new(),
            });
        }
    }

    let active_label = if viewport_only {
        String::new()
    } else {
        state
            .indicators
            .last()
            .map(|e| format!("Indicator: {}", e.name))
            .unwrap_or_default()
    };

    let (_change_text, _change_tone) = if state.bars_stale {
        (String::new(), Tone::Muted)
    } else {
        last_change(&state.bars)
    };

    // Viewport tier never reads the trade context, download console or
    // status rows — leave them at their defaults instead of projecting
    // (and cloning) hundreds of discarded rows per pointer event.
    let trade_context = if viewport_only {
        TradeContext::default()
    } else {
        state.trade_context.clone()
    };
    let download = if viewport_only {
        mdownload::DownloadView::default()
    } else {
        mdownload::project_download(&state.download)
    };
    let recovery_health = if viewport_only {
        RecoveryHealthState::default()
    } else {
        state.recovery_health.clone()
    };

    fn format_history_start_ist(stamp: &str) -> String {
        let cleaned = stamp.replace('T', " ");
        let trimmed = cleaned.trim();
        if trimmed.len() < 10 {
            return trimmed.to_string();
        }
        let mut parts = trimmed.split_whitespace();
        let date_part = parts.next().unwrap_or("");
        let time_part = parts.next().unwrap_or("");
        let segs: Vec<&str> = date_part.split('-').collect();
        if segs.len() < 3 {
            return trimmed.to_string();
        }
        let month = match segs[1] {
            "01" => "Jan",
            "02" => "Feb",
            "03" => "Mar",
            "04" => "Apr",
            "05" => "May",
            "06" => "Jun",
            "07" => "Jul",
            "08" => "Aug",
            "09" => "Sep",
            "10" => "Oct",
            "11" => "Nov",
            "12" => "Dec",
            _ => segs[1],
        };
        let day = segs[2]
            .parse::<u32>()
            .map(|d| d.to_string())
            .unwrap_or_else(|_| segs[2].to_string());
        if time_part.len() >= 5 && &time_part[..5] != "00:00" {
            format!("{day} {month} {} · {} IST", segs[0], &time_part[..5])
        } else {
            format!("{day} {month} {}", segs[0])
        }
    }

    let price_axis_w =
        compute_price_axis_width(&price_ticks, &last_price, has_last_price, &ray_levels);

    let (history_start_visible, history_start_x, history_start_y, history_start_label) = if !state
        .bars_stale
        && !state.bars.is_empty()
        && state.history_start_verified
        && !state.bars_has_older
        && !state.history_start_time.is_empty()
        && state.bars[0].time == state.history_start_time
    {
        let fx = state.x_of(0);
        if (-0.05..=1.05).contains(&fx) {
            let low_y = norm(state.bars[0].low).clamp(0.0, 1.0);
            (
                true,
                fx,
                low_y,
                format_history_start_ist(&state.bars[0].time),
            )
        } else {
            (false, -1.0, 0.0, String::new())
        }
    } else {
        (false, -1.0, 0.0, String::new())
    };

    MarketView {
        panel_visible: state.panel_visible,
        symbol_title: state.selected_symbol.clone(),
        timeframe_label: state.timeframe.clone(),
        exchange_label: state.exchange.clone(),
        status_message,
        has_data,
        bars_stale: state.bars_stale,
        header_ohlc,
        live_badge_label: state.live_badge_label.clone(),
        live_badge_tone: state.live_badge_tone,
        live_detail_message: state.live_detail_message.clone(),
        watch_rows,
        watch_selected_index,
        watchlists: state.watchlists.clone(),
        custom_watchlists,
        watchlist_name: state.active_watchlist.clone(),
        is_all_symbols: state.active_watchlist == ALL_SYMBOLS_WATCHLIST,
        new_list_open: state.new_list_open,
        new_list_name: state.new_list_name.clone(),
        watchlist_feedback: state.watchlist_feedback.clone(),
        add_popup_open: state.add_popup_open,
        add_popup_mode: state.add_popup_mode.clone(),
        add_popup_target: add_popup_effective_target,
        add_popup_creating_list: state.add_popup_creating_list,
        add_popup_new_list_name: state.add_popup_new_list_name.clone(),
        add_popup_search: state.add_popup_search.clone(),
        add_popup_strategies,
        add_popup_strategy: state.add_popup_strategy.clone(),
        add_popup_rows,
        add_popup_selected_count: add_popup_selected_count as i32,
        add_popup_all_selected,
        add_popup_selectable_count: add_popup_selectable_count as i32,
        add_popup_primary_label,
        add_popup_can_submit,
        filter: state.filter.clone(),
        sort_ascending: state.sort_ascending,
        timeframes_visible,
        timeframes_overflow,
        plot_slots: plot_slots as i32,
        candles,
        price_ticks,
        price_axis_w,
        time_ticks,
        last_price,
        last_price_pos,
        last_price_up,
        has_last_price,
        volume_attached,
        volume_visible,
        volume_pane_height,
        volume_bar_opacity,
        volume_ma_length,
        last_vol_ma,
        volume_segments,
        countdown_text,
        countdown_visible,
        countdown_live,
        countdown_pos,
        history_start_visible,
        history_start_x,
        history_start_y,
        history_start_label,
        volume_max_label,
        last_volume,
        last_volume_pos,
        last_volume_up,
        has_last_volume,
        last_volume_unverified,
        ray_levels,
        plot_segments,
        markers,
        position_levels,
        pending_levels,
        performance,
        hover_x,
        hover_y,
        hover_tag_pos,
        hover_price,
        hover_time,
        hover_volume,
        hover_volume_axis,
        hover_vol_ma,
        hover_vol_pos,
        hover_bull,
        hover_in_volume,
        hover_volume_unverified,
        has_hover,
        indicator_rows,
        popup_open: state.popup_open,
        popup_query: state.popup_query.clone(),
        popup_category: state.popup_category.clone(),
        popup_rows,
        settings_open,
        settings_name,
        settings_rows,
        active_label,
        trade_context,
        scale_mode: state.scale_mode.kind(),
        scale_label: state.scale_mode.label().to_string(),
        cross_visible: state.cross_visible,
        volume_unverified: state.live_volume_unverified,
        hover_details,
        download,
        recovery_health,
    }
}

// ── bridge: Python backend snapshot -> canonical state (embedded view) ────

fn snap_str(value: &serde_json::Value, key: &str) -> String {
    value
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

/// Structured plot semantics of a compiled strategy row: the plot-bus
/// `semantic_style` key (older/alternate producers may send `semantic`).
/// Lowercased/trimmed so presentation compares canonical keys only.
fn semantic_of(row: &serde_json::Value) -> String {
    let raw = snap_str(row, "semantic_style");
    let raw = if raw.is_empty() {
        snap_str(row, "semantic")
    } else {
        raw
    };
    raw.trim().to_ascii_lowercase()
}

fn snap_f64(value: &serde_json::Value, key: &str) -> Option<f64> {
    value.get(key).and_then(|v| v.as_f64())
}

fn snap_bool(value: &serde_json::Value, key: &str) -> Option<bool> {
    value.get(key).and_then(|v| v.as_bool())
}

fn snap_str_list(value: &serde_json::Value, key: &str) -> Option<Vec<String>> {
    value.get(key).and_then(|v| v.as_array()).map(|arr| {
        arr.iter()
            .filter_map(|t| t.as_str().map(str::to_string))
            .collect()
    })
}

/// Replace backend-owned fields of the canonical state from the bridge JSON
/// (schema documented on `market_snapshot_dict` Python side). Slint-local UI
/// fields (filter text, sort direction, panel visibility, popup, viewport
/// window, hover, pending actions) are preserved. Missing or mistyped
/// sections degrade to honest absence (Loading/Empty), never invented values.
pub fn apply_snapshot_json(state: &mut MarketState, value: &serde_json::Value) {
    // A payload that carries `bars` is a full snapshot: every backend-owned
    // overlay section it omits is honestly absent. Keeping the previous
    // section in that case is what left a stale ray/series drawn on the chart
    // after a reload whose payload had no overlay keys.
    let full_snapshot = value.get("bars").is_some();
    // Diff contract: when the backend says plot output did not change, keep
    // the existing overlay arrays instead of clearing them — unless Rust has
    // no plots yet (e.g. cleared during A -> B -> A stock switch) while the
    // L1-cached payload actually carries plots to populate.
    let raw_plots_unchanged = snap_bool(value, "plots_unchanged").unwrap_or(false);
    let payload_has_plots = [
        "strategy_markers",
        "strategy_rays",
        "strategy_lines",
        "strategy_text",
    ]
    .iter()
    .any(|k| {
        value
            .get(*k)
            .and_then(|v| v.as_array())
            .is_some_and(|a| !a.is_empty())
    });
    let state_missing_plots = state.strategy_markers.is_empty()
        && state.strategy_rays.is_empty()
        && state.strategy_lines.is_empty()
        && state.strategy_text.is_empty();
    let plots_unchanged = raw_plots_unchanged && !(state_missing_plots && payload_has_plots);
    if let Some(rows) = value.get("symbols").and_then(|v| v.as_array()) {
        state.symbols = rows
            .iter()
            .map(|row| WatchEntry {
                symbol: snap_str(row, "symbol"),
                price: snap_f64(row, "price"),
                change_pct: snap_f64(row, "change_pct"),
                trend: row
                    .get("trend")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|t| t.as_f64())
                            .filter(|v| v.is_finite())
                            .collect()
                    })
                    .unwrap_or_default(),
            })
            .filter(|s| !s.symbol.is_empty())
            .collect();
    }
    if let Some(qmap) = value.get("symbol_quotes").and_then(|v| v.as_object()) {
        for (raw_sym, qval) in qmap {
            let norm_q = normalize_watch_symbol(raw_sym);
            if let Some(entry) = state
                .symbols
                .iter_mut()
                .find(|s| normalize_watch_symbol(&s.symbol) == norm_q)
            {
                if let Some(px) = snap_f64(qval, "price").filter(|p| p.is_finite()) {
                    entry.price = Some(px);
                }
                if let Some(chg) = snap_f64(qval, "change_pct").filter(|c| c.is_finite()) {
                    entry.change_pct = Some(chg);
                }
            }
        }
    }
    let allow_header_switch = full_snapshot
        || (snap_str(value, "status") == "loading" && !(state.bars_stale && state.bars.is_empty()));
    let selected = snap_str(value, "selected_symbol");
    if !selected.is_empty() && (allow_header_switch || state.selected_symbol.is_empty()) {
        state.selected_symbol = selected;
    }
    if let Some(lists) = snap_str_list(value, "watchlists") {
        for raw in lists {
            let norm = normalize_watchlist_name(&raw);
            if !norm.is_empty()
                && norm != ALL_SYMBOLS_WATCHLIST
                && !state
                    .watchlists
                    .iter()
                    .any(|w| w.eq_ignore_ascii_case(&norm))
            {
                state.watchlists.push(norm.clone());
                state.watchlist_symbols.entry(norm).or_default();
            }
        }
    }
    state.ensure_all_symbols_first();
    let active = normalize_watchlist_name(&snap_str(value, "active_watchlist"));
    if !active.is_empty() && state.watchlists.iter().any(|w| w == &active) {
        state.active_watchlist = active;
    }
    if let Some(frames) = snap_str_list(value, "timeframes") {
        state.timeframes = frames;
    }
    let timeframe = snap_str(value, "timeframe");
    if !timeframe.is_empty() && (allow_header_switch || state.timeframe.is_empty()) {
        state.timeframe = timeframe;
    }
    if let Some(strategies) = snap_str_list(value, "strategies") {
        state.strategies = strategies;
    }
    if let Some(raw_strategy_stocks) = value.get("strategy_stocks").and_then(|v| v.as_array()) {
        let mut parsed = Vec::new();
        for item in raw_strategy_stocks {
            let name = snap_str(item, "name");
            if name.trim().is_empty() {
                continue;
            }
            let mut seen = std::collections::HashSet::new();
            let mut syms = Vec::new();
            if let Some(arr) = item.get("symbols").and_then(|v| v.as_array()) {
                for raw in arr {
                    if let Some(s) = raw.as_str() {
                        let norm = normalize_watch_symbol(s);
                        if !norm.is_empty() && seen.insert(norm.clone()) {
                            syms.push(norm);
                        }
                    }
                }
            }
            parsed.push(StrategyWatchlist {
                name: name.trim().to_string(),
                symbols: syms,
            });
        }
        state.strategy_stocks = parsed;
        if state.add_popup_strategy.is_empty()
            || !state
                .strategy_stocks
                .iter()
                .any(|s| s.name == state.add_popup_strategy)
        {
            state.add_popup_strategy = state.default_strategy_name();
        }
    }
    let exchange = snap_str(value, "exchange");
    if !exchange.is_empty() {
        state.exchange = exchange;
    }
    if let Some(raw_bars) = value.get("bars").and_then(|v| v.as_array()) {
        let bars: Vec<MarketBar> = raw_bars
            .iter()
            .map(|b| MarketBar {
                time: snap_str(b, "time"),
                open: snap_f64(b, "open").unwrap_or(f64::NAN),
                high: snap_f64(b, "high").unwrap_or(f64::NAN),
                low: snap_f64(b, "low").unwrap_or(f64::NAN),
                close: snap_f64(b, "close").unwrap_or(f64::NAN),
                volume: snap_f64(b, "volume").unwrap_or(f64::NAN),
            })
            .collect();
        let symbol = state.selected_symbol.clone();
        let timeframe = state.timeframe.clone();
        let exchange = state.exchange.clone();
        state.set_bars(&symbol, &timeframe, &exchange, bars);
        // Bars for the series the header now names: the mismatch is resolved.
        state.bars_stale = false;
        state.bars_series = format!("{}\u{1}{}", symbol, timeframe);
        state.bars_has_older = snap_bool(value, "has_more_bars").unwrap_or(false);
        let verified = snap_bool(value, "history_start_verified").unwrap_or(false);
        let start_ts = snap_str(value, "history_start_time");
        let ok = verified
            && !state.bars_has_older
            && !state.bars.is_empty()
            && !start_ts.is_empty()
            && start_ts == state.bars[0].time;
        state.history_start_verified = ok;
        state.history_start_time = if ok {
            state.bars[0].time.clone()
        } else {
            String::new()
        };
        state.older_loading = false;
        state.older_error.clear();
    } else {
        // No `bars` key in the payload. If the header just changed series, the
        // candles on screen still belong to the PREVIOUS symbol/timeframe —
        // mark the mismatch instead of presenting them as the new series. The
        // bars themselves are kept (they are real data for a real series) and
        // the projection reports the staleness.
        let header_series = format!("{}\u{1}{}", state.selected_symbol, state.timeframe);
        // Series the CURRENT bars belong to, as recorded when they were
        // ingested. It used to be re-derived from the header here, which is
        // mutated by the previous poll, so the second identical poll found
        // "header == owner" and cleared the warning while the wrong candles
        // were still up. Only the bars branch rewrites it.
        let previous_series = state.bars_series.clone();
        let stale = (state.bars_stale && state.bars.is_empty())
            || (!state.bars.is_empty() && header_series != previous_series);
        state.bars_stale = stale;
        if stale {
            state.performance = None;
            state.performance_series.clear();
            state.reset_strategy_status_for_series();
        } else {
            state.bars_series = header_series;
        }
        if !(state.bars_stale && state.bars.is_empty()) {
            state.status = match snap_str(value, "status").as_str() {
                "ready" => {
                    if state.bars.is_empty() {
                        MarketStatus::Empty
                    } else {
                        MarketStatus::Ready
                    }
                }
                "empty" => MarketStatus::Empty,
                _ => MarketStatus::Loading,
            };
        }
    }
    let notice = snap_str(value, "notice");
    if !notice.is_empty() {
        state.notice = notice;
    }
    // Indicator visibility: the retained panel ROWS (name -> bool). Merged
    // BY KEY, never wholesale-replaced: the user can add an indicator
    // optimistically and the very next snapshot (fetched for an unrelated
    // reason) does not yet carry that row — a wholesale replace would silently
    // delete the just-added indicator from the panel, so the click appeared to
    // do nothing. Merge keeps unknown-to-the-snapshot rows (still being
    // persisted) and applies the backend's flag to every row it does report.
    // Genuine removal still works: the panel has no delete gesture that does
    // not also drop the row locally first.
    let incoming_indicator_rows: Option<Vec<IndicatorEntry>> = value
        .get("indicator_rows")
        .and_then(|v| v.as_array())
        .map(|rows| {
            rows.iter()
                .filter_map(|row| {
                    let name = normalize_indicator_name(&snap_str(row, "name"));
                    let id = snap_str(row, "id");
                    if name.is_empty() && id.is_empty() {
                        return None;
                    }
                    Some(IndicatorEntry {
                        id,
                        name,
                        visible: snap_bool(row, "visible").unwrap_or(true),
                        order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                        available: snap_bool(row, "available").unwrap_or(true),
                        error: snap_str(row, "error"),
                    })
                })
                .collect()
        });
    if let Some(removed) = snap_str_list(value, "removed_indicators") {
        for raw in removed {
            let key = normalize_indicator_name(&raw);
            let probe = IndicatorEntry {
                id: raw.clone(),
                name: key.clone(),
                visible: true,
                order: 0,
                available: true,
                error: String::new(),
            };
            let present_in_rows = incoming_indicator_rows.as_ref().is_some_and(|rows| {
                rows.iter().any(|r| {
                    indicator_alias_matches(r, &key)
                        || r.name.eq_ignore_ascii_case(&raw)
                        || (!r.id.is_empty() && r.id.eq_ignore_ascii_case(&raw))
                })
            });
            // Never let a stale `removed_indicators` entry wipe a row that is
            // present in this payload's authoritative rows or just re-added locally.
            if present_in_rows || state.indicator_is_pending_add(&probe) {
                continue;
            }
            state.mark_indicator_removed(&key);
            state.indicators.retain(|e| {
                !indicator_alias_matches(e, &key)
                    && !e.name.eq_ignore_ascii_case(&raw)
                    && !e.id.eq_ignore_ascii_case(&raw)
            });
        }
    }
    let authoritative_indicators = snap_bool(value, "indicators_authoritative").unwrap_or(false);
    // Ordered authoritative rows are the restore contract: they preserve
    // display order and carry unavailable saved ids so a missing strategy
    // never silently disappears (and never blocks the rest of the chart).
    if let Some(mut entries) = incoming_indicator_rows {
        entries.sort_by_key(|entry| entry.order);
        // A snapshot built before a local Remove landed still carries the
        // old row; the locally-removed guard must win over that stale row,
        // and duplicate spellings (Vol/volume) must collapse to one entry.
        let mut deduped: Vec<IndicatorEntry> = Vec::with_capacity(entries.len());
        for entry in entries {
            if state.indicator_is_pending_add(&entry) {
                state.clear_indicator_removed(&entry.name);
                if !entry.id.is_empty() {
                    state.clear_indicator_removed(&entry.id);
                }
                state.clear_indicator_pending_add(&entry.name);
                if !entry.id.is_empty() {
                    state.clear_indicator_pending_add(&entry.id);
                }
            } else if state.indicator_is_locally_removed(&entry) {
                continue;
            }
            let duplicate = deduped.iter().any(|kept: &IndicatorEntry| {
                (!entry.name.is_empty() && kept.name.eq_ignore_ascii_case(&entry.name))
                    || (!entry.id.is_empty() && kept.id.eq_ignore_ascii_case(&entry.id))
                    || (is_volume_entry(&entry) && is_volume_entry(kept))
            });
            if !duplicate {
                deduped.push(entry);
            }
        }
        // Preserve any optimistic local re-add still awaiting backend echo.
        for existing in &state.indicators {
            if state.indicator_is_pending_add(existing) {
                let present = deduped.iter().any(|kept| {
                    (!existing.name.is_empty() && kept.name.eq_ignore_ascii_case(&existing.name))
                        || (!existing.id.is_empty() && kept.id.eq_ignore_ascii_case(&existing.id))
                        || (is_volume_entry(existing) && is_volume_entry(kept))
                });
                if !present {
                    deduped.push(existing.clone());
                }
            }
        }
        state.indicators = deduped;
    } else if let Some(map) = value.get("indicators").and_then(|v| v.as_object()) {
        if authoritative_indicators {
            state.indicators.clear();
        }
        for (name, visible) in map {
            let name = normalize_indicator_name(name);
            let visible = visible.as_bool().unwrap_or(true);
            let candidate = IndicatorEntry {
                id: if name == "Vol" {
                    "volume".to_string()
                } else {
                    String::new()
                },
                name: name.clone(),
                visible,
                order: 0,
                available: true,
                error: String::new(),
            };
            if state.indicator_is_locally_removed(&candidate) {
                continue;
            }
            match state
                .indicators
                .iter_mut()
                .find(|e| indicator_alias_matches(e, &name))
            {
                Some(entry) => entry.visible = visible,
                None => state.indicators.push(IndicatorEntry {
                    id: String::new(),
                    name,
                    visible,
                    order: state.indicators.len() as i32,
                    available: true,
                    error: String::new(),
                }),
            }
        }
    }
    // Legacy/alternate unavailable list (rows normally already carry these).
    if value.get("indicator_rows").is_none() {
        if let Some(rows) = value
            .get("unavailable_indicators")
            .and_then(|v| v.as_array())
        {
            for row in rows {
                let id = snap_str(row, "id");
                let name = normalize_indicator_name(&snap_str(row, "name"));
                if id.is_empty() && name.is_empty() {
                    continue;
                }
                if state
                    .indicators
                    .iter()
                    .any(|e| (!id.is_empty() && e.id == id) || (!name.is_empty() && e.name == name))
                {
                    continue;
                }
                state.indicators.push(IndicatorEntry {
                    id,
                    name,
                    visible: false,
                    order: state.indicators.len() as i32,
                    available: false,
                    error: snap_str(row, "error"),
                });
            }
        }
    }
    // Editable parameter specs per indicator: {name: [{key,label,value,
    // min,max,step,decimals}]}. Feeds the native settings panel; the values
    // already merge the indicator's stored overrides.
    if let Some(vu) = snap_bool(value, "volume_unverified") {
        state.live_volume_unverified = vu;
    }
    if let Some(map) = value.get("indicator_params").and_then(|v| v.as_object()) {
        let mut params = std::collections::HashMap::new();
        for (name, rows) in map {
            if let Some(arr) = rows.as_array() {
                let mut out = Vec::with_capacity(arr.len());
                for row in arr {
                    let key = snap_str(row, "key");
                    if key.is_empty() {
                        continue;
                    }
                    out.push(SettingsRow {
                        key,
                        label: snap_str(row, "label"),
                        value: row.get("value").and_then(|v| v.as_f64()).unwrap_or(0.0),
                        min: row.get("min").and_then(|v| v.as_f64()).unwrap_or(0.0),
                        max: row.get("max").and_then(|v| v.as_f64()).unwrap_or(1.0),
                        step: row.get("step").and_then(|v| v.as_f64()).unwrap_or(0.1),
                        decimals: row.get("decimals").and_then(|v| v.as_i64()).unwrap_or(2) as i32,
                    });
                }
                if !out.is_empty() {
                    params.insert(normalize_indicator_name(name), out);
                }
            }
        }
        {
            if let Some(prev_vol) = state.indicator_params.get("Vol").cloned() {
                // Local Volume values are the freshest copy: every local edit
                // (splitter drag, settings save/reset) updates these rows
                // immediately, while a snapshot built before that wire landed
                // still carries the old value. Backend rows keep the spec
                // shape (label/min/max/step); local values win per key so a
                // stale snapshot can never snap the pane back to an old height.
                match params.get_mut("Vol") {
                    Some(rows) => {
                        for row in rows.iter_mut() {
                            if let Some(local) = prev_vol.iter().find(|r| r.key == row.key) {
                                if local.value.is_finite() {
                                    let lo = row.min.min(row.max);
                                    let hi = row.min.max(row.max);
                                    row.value = local.value.clamp(lo, hi);
                                }
                            }
                        }
                    }
                    None => {
                        params.insert("Vol".to_string(), prev_vol);
                    }
                }
            }
        }
        state.indicator_params = params;
    }
    if state.volume_attached() {
        state.seed_default_volume_params();
    }
    // Verify payload identity before accepting series-specific overlays or performance.
    let resp_symbol = {
        let s = snap_str(value, "symbol");
        if s.is_empty() {
            snap_str(value, "selected_symbol")
        } else {
            s
        }
    };
    let resp_tf = snap_str(value, "timeframe");
    let status_symbol = value
        .get("strategy_status")
        .filter(|v| v.is_object())
        .map(|v| snap_str(v, "symbol"))
        .unwrap_or_default();
    let status_tf = value
        .get("strategy_status")
        .filter(|v| v.is_object())
        .map(|v| snap_str(v, "timeframe"))
        .unwrap_or_default();
    let sym_mismatch = (!resp_symbol.is_empty()
        && !state.selected_symbol.is_empty()
        && !resp_symbol.eq_ignore_ascii_case(&state.selected_symbol))
        || (!status_symbol.is_empty()
            && !state.selected_symbol.is_empty()
            && !status_symbol.eq_ignore_ascii_case(&state.selected_symbol));
    let tf_mismatch = (!resp_tf.is_empty()
        && !state.timeframe.is_empty()
        && !resp_tf.eq_ignore_ascii_case(&state.timeframe))
        || (!status_tf.is_empty()
            && !state.timeframe.is_empty()
            && !status_tf.eq_ignore_ascii_case(&state.timeframe));
    let reply_series_ok = !sym_mismatch && !tf_mismatch && (full_snapshot || !state.bars_stale);
    // Strategy plot series: [{owner,title,points,extend,cap}]
    if !reply_series_ok {
        // Drop mismatched/stale-series overlay payloads without touching current state.
    } else if let Some(rows) = value
        .get("plot_series")
        .and_then(|v| v.as_array())
        .filter(|_| !plots_unchanged)
    {
        state.plot_series = rows
            .iter()
            .filter_map(|row| {
                let owner = snap_str(row, "owner");
                let title = snap_str(row, "title");
                let points: Vec<(usize, f64)> = row
                    .get("points")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|p| {
                                let pair = p.as_array()?;
                                let idx = pair.first()?.as_u64()? as usize;
                                let val = pair.get(1)?.as_f64()?;
                                if val.is_finite() {
                                    Some((idx, val))
                                } else {
                                    None
                                }
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                if owner.is_empty() || points.is_empty() {
                    return None;
                }
                Some(PlotSeries {
                    owner,
                    title,
                    points,
                    extend: snap_str(row, "extend"),
                    cap: row
                        .get("cap")
                        .and_then(|v| v.as_i64())
                        .map(|v| v as i32)
                        .unwrap_or(-1),
                })
            })
            .collect();
    } else if full_snapshot && !plots_unchanged {
        state.plot_series.clear();
    }
    // Trade markers: chart positions resolved backend-side through chart
    // timestamps (replay indices never index chart bars) + covered flags
    // evaluated backend-side in replay basis (exact legacy rule).
    if !reply_series_ok {
        // Ignore trade markers belonging to a superseded series.
    } else if let Some(rows) = value.get("trades").and_then(|v| v.as_array()) {
        state.trade_markers = rows
            .iter()
            .filter_map(|row| {
                let side = snap_str(row, "side");
                if side.is_empty() {
                    return None;
                }
                let opt_pos = |key: &str| {
                    row.get(key)
                        .and_then(|v| v.as_i64())
                        .map(|v| v as i32)
                        .filter(|v| *v >= 0)
                        .unwrap_or(-1)
                };
                Some(TradeMarker {
                    side,
                    entry_price: snap_f64(row, "entry_price").unwrap_or(f64::NAN),
                    exit_price: snap_f64(row, "exit_price").unwrap_or(f64::NAN),
                    winning: row
                        .get("winning")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
                    entry_pos: opt_pos("entry_pos"),
                    exit_pos: opt_pos("exit_pos"),
                    entry_covered: row
                        .get("entry_covered")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
                    exit_covered: row
                        .get("exit_covered")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
                    exit_reason: snap_str(row, "exit_reason"),
                })
            })
            .collect();
        state.focused_trade = value
            .get("focused_trade")
            .and_then(|v| v.as_u64())
            .map(|v| v as usize);
    } else if full_snapshot && !plots_unchanged {
        state.trade_markers.clear();
        state.focused_trade = None;
    }
    if reply_series_ok {
        // Focused single-trade detail (explicit inspection replaces ambient).
        state.focused = value.get("focused").and_then(|f| {
            if f.is_null() {
                return None;
            }
            let opt_pos = |key: &str| {
                f.get(key)
                    .and_then(|v| v.as_i64())
                    .map(|v| v as i32)
                    .filter(|v| *v >= 0)
                    .unwrap_or(-1)
            };
            Some(FocusedTrade {
                side: snap_str(f, "side"),
                entry_pos: opt_pos("entry_pos"),
                exit_pos: opt_pos("exit_pos"),
                entry_price: snap_f64(f, "entry_price").unwrap_or(f64::NAN),
                exit_price: snap_f64(f, "exit_price").unwrap_or(f64::NAN),
                winning: f.get("winning").and_then(|v| v.as_bool()).unwrap_or(false),
            })
        });
    }
    // Strategy-owned marker visuals (entries, exits, EOD pills).
    if !reply_series_ok {
        // Ignore markers belonging to a superseded series.
    } else if let Some(rows) = value
        .get("strategy_markers")
        .and_then(|v| v.as_array())
        .filter(|_| !plots_unchanged)
    {
        state.strategy_markers = rows
            .iter()
            .filter_map(|row| {
                let bar = row.get("bar")?.as_i64()? as i32;
                if bar < 0 {
                    return None;
                }
                let price = row.get("price")?.as_f64()?;
                if !price.is_finite() {
                    return None;
                }
                Some(StrategyMarker {
                    bar,
                    price,
                    kind: snap_str(row, "kind"),
                    text: snap_str(row, "text"),
                    layer: row.get("layer").and_then(|v| v.as_i64()).unwrap_or(60) as i32,
                    order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                    semantic: semantic_of(row),
                })
            })
            .collect();
    } else if full_snapshot && !plots_unchanged {
        state.strategy_markers.clear();
    }
    // Strategy-owned rays (REF HIGH/LOW horizontals).
    if !reply_series_ok {
        // Ignore rays belonging to a superseded series.
    } else if let Some(rows) = value
        .get("strategy_rays")
        .and_then(|v| v.as_array())
        .filter(|_| !plots_unchanged)
    {
        state.strategy_rays = rows
            .iter()
            .filter_map(|row| {
                let start = row.get("start")?.as_i64()? as i32;
                if start < 0 {
                    return None;
                }
                let price = row.get("price")?.as_f64()?;
                if !price.is_finite() {
                    return None;
                }
                Some(StrategyRay {
                    start,
                    price,
                    cap: row.get("cap").and_then(|v| v.as_i64()).unwrap_or(-1) as i32,
                    layer: row.get("layer").and_then(|v| v.as_i64()).unwrap_or(60) as i32,
                    order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                    semantic: semantic_of(row),
                })
            })
            .collect();
    } else if full_snapshot && !plots_unchanged {
        state.strategy_rays.clear();
    }
    // Strategy-owned finite lines / zone borders (`LINE` / `ZONE`).
    if !reply_series_ok {
        // Ignore lines belonging to a superseded series.
    } else if let Some(rows) = value
        .get("strategy_lines")
        .and_then(|v| v.as_array())
        .filter(|_| !plots_unchanged)
    {
        state.strategy_lines = rows
            .iter()
            .filter_map(|row| {
                let start_bar = row.get("start_bar")?.as_i64()? as i32;
                let end_bar = row
                    .get("end_bar")
                    .and_then(|v| v.as_i64())
                    .map(|v| v as i32)
                    .unwrap_or(start_bar);
                if start_bar < 0 || end_bar < start_bar {
                    return None;
                }
                let start_price = row
                    .get("start_price")
                    .or_else(|| row.get("price"))
                    .and_then(|v| v.as_f64())?;
                let end_price = row
                    .get("end_price")
                    .or_else(|| row.get("price2"))
                    .and_then(|v| v.as_f64())
                    .unwrap_or(start_price);
                if !start_price.is_finite() || !end_price.is_finite() {
                    return None;
                }
                Some(StrategyLine {
                    start_bar,
                    end_bar,
                    start_price,
                    end_price,
                    layer: row.get("layer").and_then(|v| v.as_i64()).unwrap_or(30) as i32,
                    order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                    color: row.get("color").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                    wide: row.get("wide").and_then(|v| v.as_bool()).unwrap_or(false),
                    owner: snap_str(row, "owner"),
                })
            })
            .collect();
    } else if full_snapshot && !plots_unchanged {
        state.strategy_lines.clear();
    }
    // Strategy-owned text annotations (`TEXT`).
    if !reply_series_ok {
        // Ignore text annotations belonging to a superseded series.
    } else if let Some(rows) = value
        .get("strategy_text")
        .and_then(|v| v.as_array())
        .filter(|_| !plots_unchanged)
    {
        state.strategy_text = rows
            .iter()
            .filter_map(|row| {
                let bar = row.get("bar")?.as_i64()? as i32;
                if bar < 0 {
                    return None;
                }
                let price = row.get("price")?.as_f64()?;
                let text = snap_str(row, "text");
                if !price.is_finite() || text.is_empty() {
                    return None;
                }
                Some(StrategyText {
                    bar,
                    price,
                    text,
                    layer: row.get("layer").and_then(|v| v.as_i64()).unwrap_or(70) as i32,
                    order: row.get("order").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                    color: row.get("color").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                    owner: snap_str(row, "owner"),
                })
            })
            .collect();
    } else if full_snapshot && !plots_unchanged {
        state.strategy_text.clear();
    }
    // LIVE position / protective-SL / pending-order rows (read-only chart
    // lines from persisted execution checkpoints; never broker API calls).
    if value.get("live_positions").is_some() || value.get("live_orders").is_some() {
        state.live_positions = value
            .get("live_positions")
            .and_then(|v| v.as_array())
            .map(|rows| {
                rows.iter()
                    .filter_map(|row| {
                        let quantity = snap_f64(row, "quantity")?;
                        let avg_price = snap_f64(row, "avg_price")?;
                        if !avg_price.is_finite() || avg_price <= 0.0 || quantity == 0.0 {
                            return None;
                        }
                        Some(LivePositionRow {
                            symbol: snap_str(row, "symbol"),
                            quantity,
                            avg_price,
                        })
                    })
                    .collect()
            })
            .unwrap_or_default();
        state.live_protectives = value
            .get("live_protectives")
            .and_then(|v| v.as_array())
            .map(|rows| {
                rows.iter()
                    .filter_map(|row| {
                        let trigger_price = snap_f64(row, "trigger_price")?;
                        if !trigger_price.is_finite() || trigger_price <= 0.0 {
                            return None;
                        }
                        Some(LiveProtectiveRow {
                            symbol: snap_str(row, "symbol"),
                            quantity: snap_f64(row, "quantity").unwrap_or(0.0),
                            trigger_price,
                            state: snap_str(row, "state"),
                            confirmed: snap_bool(row, "confirmed").unwrap_or(false),
                        })
                    })
                    .collect()
            })
            .unwrap_or_default();
        state.live_orders = value
            .get("live_orders")
            .and_then(|v| v.as_array())
            .map(|rows| {
                rows.iter()
                    .filter_map(|row| {
                        let price = snap_f64(row, "price")?;
                        let quantity = snap_f64(row, "quantity")?;
                        if !price.is_finite() || price <= 0.0 || quantity <= 0.0 {
                            return None;
                        }
                        Some(LiveOrderRow {
                            order_id: snap_str(row, "order_id"),
                            symbol: snap_str(row, "symbol"),
                            side: snap_str(row, "side").to_ascii_uppercase(),
                            order_type: snap_str(row, "order_type").to_ascii_uppercase(),
                            quantity,
                            price,
                            state: snap_str(row, "state"),
                        })
                    })
                    .collect()
            })
            .unwrap_or_default();
    } else if full_snapshot && !plots_unchanged {
        // Honest absence: an older/empty backend clears stale LIVE lines.
        state.live_positions.clear();
        state.live_protectives.clear();
        state.live_orders.clear();
    }
    // Universal strategy performance table (historical backtest only).
    // A non-empty result replaces the table; an EMPTY/missing object clears it
    // on a full snapshot (including when `plots_unchanged` is true after the
    // last strategy is removed). Late results for a locally removed strategy
    // must never resurrect the table.
    let incoming_status_obj = value.get("strategy_status").filter(|st| st.is_object());
    let incoming_strategy_removed = incoming_status_obj.is_some_and(|st| {
        let sid = snap_str(st, "strategy_id");
        let sname = snap_str(st, "strategy");
        if sid.is_empty() && sname.is_empty() {
            return false;
        }
        let probe = IndicatorEntry {
            id: sid,
            name: sname,
            visible: true,
            order: 0,
            available: true,
            error: String::new(),
        };
        !state.indicator_is_pending_add(&probe) && state.indicator_is_locally_removed(&probe)
    });
    if incoming_strategy_removed {
        state.performance = None;
        state.performance_series.clear();
        state.series_cache.clear();
        state.strategy_markers.clear();
        state.strategy_rays.clear();
        state.strategy_lines.clear();
        state.strategy_text.clear();
        state.plot_series.clear();
        state.trade_markers.clear();
        state.strategy_status = StrategyStatus::default();
    } else if !reply_series_ok {
        // Reject performance rows whose series identity does not match the active selection.
    } else if let Some(perf) = value.get("strategy_performance") {
        if perf.is_object() && !snap_str(perf, "name").is_empty() {
            state.performance = Some(StrategyPerformance {
                name: snap_str(perf, "name"),
                direction: snap_str(perf, "direction").to_ascii_uppercase(),
                profit: snap_f64(perf, "profit").unwrap_or(0.0),
                loss: snap_f64(perf, "loss").unwrap_or(0.0),
                wins: perf.get("wins").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                losses: perf.get("losses").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                win_pct: snap_f64(perf, "win_pct").unwrap_or(0.0),
                profit_factor: snap_f64(perf, "profit_factor"),
                expectancy: snap_f64(perf, "expectancy").unwrap_or(0.0),
                current_losing_streak: perf
                    .get("current_losing_streak")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as i32,
                max_losing_streak: perf
                    .get("max_losing_streak")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as i32,
                days: perf.get("days").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                no_trade_days: perf
                    .get("no_trade_days")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as i32,
                total_tested_days: perf
                    .get("total_tested_days")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as i32,
                closed_trades: perf
                    .get("closed_trades")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as i32,
                status: snap_str(perf, "status"),
            });
            state.performance_series =
                MarketState::series_key(&state.selected_symbol, &state.timeframe);
        } else if full_snapshot {
            state.performance = None;
            state.performance_series.clear();
        }
    } else if full_snapshot {
        state.performance = None;
        state.performance_series.clear();
    }
    // Compact strategy runtime status strip facts.
    if !incoming_strategy_removed && reply_series_ok {
        if let Some(st) = value.get("strategy_status") {
            if st.is_object() {
                state.strategy_status = StrategyStatus {
                    visible: snap_bool(st, "visible").unwrap_or(false),
                    strategy: snap_str(st, "strategy"),
                    strategy_id: snap_str(st, "strategy_id"),
                    symbol: snap_str(st, "symbol"),
                    timeframe: snap_str(st, "timeframe"),
                    runtime_status: snap_str(st, "runtime_status"),
                    events_generated: st
                        .get("events_generated")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0) as i32,
                    events_rendered: st
                        .get("events_rendered")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0) as i32,
                    last_event_time: snap_str(st, "last_event_time"),
                    last_error: snap_str(st, "last_error"),
                    data_status: snap_str(st, "data_status"),
                    message: snap_str(st, "message"),
                    tone: snap_str(st, "tone"),
                    restore_status: snap_str(st, "restore_status"),
                    restored_count: st
                        .get("restored_count")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0) as i32,
                    unavailable_count: st
                        .get("unavailable_count")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0) as i32,
                    restore_message: snap_str(st, "restore_message"),
                    last_restore_error: snap_str(st, "last_restore_error"),
                    plot_revision: st
                        .get("plot_revision")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0),
                    plots_unchanged: snap_bool(st, "plots_unchanged").unwrap_or(false),
                };
            }
        }
    } else if full_snapshot && !plots_unchanged {
        state.strategy_status = StrategyStatus::default();
    }
    if let Some(revision) = value.get("plot_revision").and_then(|v| v.as_i64()) {
        state.strategy_status.plot_revision = revision;
    }
    if let Some(unchanged) = snap_bool(value, "plots_unchanged") {
        state.strategy_status.plots_unchanged = unchanged;
    }
    // Trade context strip facts (pre-formatted labels from the retained legacy
    // panel — the bridge carries them verbatim).
    if let Some(ctx) = value.get("trade_context") {
        if ctx.is_object() {
            state.trade_context = TradeContext {
                visible: snap_bool(ctx, "visible").unwrap_or(false),
                trade: snap_str(ctx, "trade"),
                symbol_side: snap_str(ctx, "symbol_side"),
                time: snap_str(ctx, "time"),
                pnl: snap_str(ctx, "pnl"),
                r: snap_str(ctx, "r"),
            };
        }
    }
    // Historical-Download console (retained-panel facts; open/calendar/modal
    // view-local fields are preserved).
    if let Some(dl) = value.get("download") {
        if dl.is_object() {
            mdownload::apply_download_snapshot(&mut state.download, dl);
        }
    }
    state.sync_download_from_market(false);
    if let Some(lc) = value.get("live_candle") {
        state.apply_live_delta(lc);
    }
    if let Some(rh) = value.get("recovery_health") {
        if rh.is_object() {
            state.apply_recovery_health_json(rh);
        }
    }
}

fn parse_live_bar(value: &serde_json::Value) -> Option<MarketBar> {
    let time = snap_str(value, "time");
    if time.is_empty() {
        return None;
    }
    let open = snap_f64(value, "open")?;
    let high = snap_f64(value, "high")?;
    let low = snap_f64(value, "low")?;
    let close = snap_f64(value, "close")?;
    let volume = snap_f64(value, "volume").unwrap_or(0.0);
    if !open.is_finite()
        || !high.is_finite()
        || !low.is_finite()
        || !close.is_finite()
        || !volume.is_finite()
        || open <= 0.0
        || close <= 0.0
        || high < low
        || volume < 0.0
    {
        return None;
    }
    Some(MarketBar {
        time,
        open,
        high,
        low,
        close,
        volume,
    })
}

fn bars_approx_eq(a: &MarketBar, b: &MarketBar) -> bool {
    a.time == b.time
        && a.open.to_bits() == b.open.to_bits()
        && a.high.to_bits() == b.high.to_bits()
        && a.low.to_bits() == b.low.to_bits()
        && a.close.to_bits() == b.close.to_bits()
        && a.volume.to_bits() == b.volume.to_bits()
}

fn upsert_bar_ordered(bars: &mut Vec<MarketBar>, bar: MarketBar) -> (bool, usize) {
    if let Some(last) = bars.last_mut() {
        if last.time == bar.time {
            if bars_approx_eq(last, &bar) {
                return (false, 0);
            }
            *last = bar;
            return (true, 0);
        }
        if bar.time > last.time {
            bars.push(bar);
            return (true, 1);
        }
    } else {
        bars.push(bar);
        return (true, 1);
    }
    match bars.binary_search_by(|existing| existing.time.cmp(&bar.time)) {
        Ok(idx) => {
            if bars_approx_eq(&bars[idx], &bar) {
                (false, 0)
            } else {
                bars[idx] = bar;
                (true, 0)
            }
        }
        Err(idx) => {
            bars.insert(idx, bar);
            (true, 1)
        }
    }
}

/// Outcome of applying one live-candle delta (drives zero-waste coalesced UI redraws).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LiveDeltaOutcome {
    pub any_changed: bool,
    pub bars_changed: bool,
    pub closed_arrived: bool,
    pub watchlist_changed: Option<String>,
}

impl MarketState {
    /// Apply one incremental live-candle delta without reloading full DB history.
    ///
    /// Guards against stale symbol/timeframe/generation/sequence replies and never jumps `first`
    /// while the user is panned away from the live edge (`follow_latest == false`).
    pub fn apply_live_delta(&mut self, delta: &serde_json::Value) -> LiveDeltaOutcome {
        if !delta.is_object() || snap_bool(delta, "ok") == Some(false) {
            return LiveDeltaOutcome::default();
        }
        let d_sym = normalize_watch_symbol(&snap_str(delta, "symbol"));
        let s_sym = normalize_watch_symbol(&self.selected_symbol);
        if !d_sym.is_empty() && !s_sym.is_empty() && d_sym != s_sym {
            return LiveDeltaOutcome::default();
        }
        let d_tf = snap_str(delta, "timeframe");
        if !d_tf.is_empty()
            && !self.timeframe.is_empty()
            && !d_tf.eq_ignore_ascii_case(&self.timeframe)
        {
            return LiveDeltaOutcome::default();
        }
        let gen = delta
            .get("series_generation")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        if self.live_series_gen > 0 && gen > 0 && gen < self.live_series_gen {
            return LiveDeltaOutcome::default();
        }
        let tick_seq = delta.get("tick_seq").and_then(|v| v.as_u64()).unwrap_or(0);
        let has_closed = delta
            .get("closed_bars")
            .and_then(|v| v.as_array())
            .map_or(false, |a| !a.is_empty());
        if gen == self.live_series_gen
            && !has_closed
            && tick_seq > 0
            && self.live_tick_seq > 0
            && tick_seq < self.live_tick_seq
        {
            return LiveDeltaOutcome::default();
        }
        if gen > self.live_series_gen {
            self.live_series_gen = gen;
            self.live_tick_seq = tick_seq;
        } else if tick_seq > self.live_tick_seq {
            self.live_tick_seq = tick_seq;
        }

        let mut bars_changed = false;
        let mut closed_arrived = false;
        let mut added_bars = 0usize;
        if let Some(arr) = delta.get("closed_bars").and_then(|v| v.as_array()) {
            for item in arr {
                if let Some(bar) = parse_live_bar(item) {
                    if self.provisional_bar_time.as_deref() == Some(bar.time.as_str()) {
                        self.provisional_bar_time = None;
                        bars_changed = true;
                    }
                    let (changed, added) = upsert_bar_ordered(&mut self.bars, bar);
                    bars_changed |= changed;
                    closed_arrived |= changed;
                    added_bars += added;
                }
            }
        }
        match delta.get("provisional_bar") {
            Some(prov) if prov.is_object() => {
                if let Some(bar) = parse_live_bar(prov) {
                    let stamp = bar.time.clone();
                    let (changed, added) = upsert_bar_ordered(&mut self.bars, bar);
                    if self.provisional_bar_time.as_deref() != Some(stamp.as_str()) {
                        self.provisional_bar_time = Some(stamp);
                        bars_changed = true;
                    }
                    bars_changed |= changed;
                    added_bars += added;
                }
            }
            Some(prov) if prov.is_null() => {
                if self.provisional_bar_time.take().is_some() {
                    bars_changed = true;
                }
            }
            _ => {}
        }

        if bars_changed {
            self.cached_price_range.set(None);
            self.bars_stale = false;
            if self.bars_series.is_empty() && !self.selected_symbol.is_empty() {
                self.bars_series = format!("{}\u{1}{}", self.selected_symbol, self.timeframe);
            }
            if !self.bars.is_empty() && self.status != MarketStatus::Ready {
                self.status = MarketStatus::Ready;
                self.notice.clear();
                let total = self.bars.len();
                self.count = self.initial_count(total);
                self.first = self.anchor_first(total, self.count) as f64;
                self.follow_latest = true;
            } else if added_bars > 0 && self.follow_latest {
                let total = self.bars.len();
                let count = self
                    .count
                    .max(MIN_VISIBLE_BARS)
                    .min(total.max(1))
                    .min(self.max_visible_bars());
                self.count = count;
                self.first = self.anchor_first(total, count) as f64;
            }
        }

        let mut watchlist_changed = None;
        let quote_sym = if !d_sym.is_empty() { d_sym } else { s_sym };
        let ltp_opt = snap_f64(delta, "last_ltp")
            .or_else(|| snap_f64(delta, "quote_price"))
            .filter(|v| v.is_finite() && *v > 0.0)
            .or_else(|| {
                self.bars
                    .last()
                    .map(|b| b.close)
                    .filter(|v| v.is_finite() && *v > 0.0)
            });
        let quote_chg_opt = snap_f64(delta, "quote_change_pct").filter(|v| v.is_finite());
        let prev_close_opt = snap_f64(delta, "prev_close").filter(|v| v.is_finite() && *v > 0.0);
        if !quote_sym.is_empty() {
            if let Some(new_px) = ltp_opt {
                if let Some(entry) = self
                    .symbols
                    .iter_mut()
                    .find(|s| normalize_watch_symbol(&s.symbol) == quote_sym)
                {
                    let new_chg = quote_chg_opt
                        .or_else(|| prev_close_opt.map(|pc| ((new_px - pc) / pc) * 100.0));
                    let px_diff = entry.price.map_or(true, |p| (p - new_px).abs() > 1e-6);
                    let chg_diff = match (entry.change_pct, new_chg) {
                        (Some(a), Some(b)) => (a - b).abs() > 1e-4,
                        (None, Some(_)) => true,
                        _ => false,
                    };
                    if px_diff || chg_diff {
                        entry.price = Some(new_px);
                        if let Some(chg) = new_chg {
                            entry.change_pct = Some(chg);
                        }
                        watchlist_changed = Some(entry.symbol.clone());
                    }
                }
            }
        }

        let conn_state = snap_str(delta, "connection_state");
        let conn_reason = snap_str(delta, "connection_reason");
        let market_open = snap_bool(delta, "market_open").unwrap_or(false);
        let session_label = snap_str(delta, "session_label");
        let candle_state = snap_str(delta, "candle_state");
        let volume_unverified = snap_bool(delta, "volume_unverified")
            .or_else(|| {
                delta
                    .get("provisional_bar")
                    .and_then(|p| snap_bool(p, "volume_unverified"))
            })
            .unwrap_or(false);
        let gap_status = snap_str(delta, "gap_status");
        let missing_count = delta
            .get("missing_count")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let revision_status = snap_str(delta, "revision_status");
        let last_error = snap_str(delta, "last_error");
        let exchange_ts = snap_str(delta, "exchange_timestamp");
        if !exchange_ts.is_empty() {
            self.live_exchange_timestamp = exchange_ts;
        }
        if let Some(server_now) = delta.get("server_now_epoch_ms").and_then(|v| v.as_i64()) {
            if server_now > 0 {
                self.live_clock_offset_ms = server_now.saturating_sub(Self::local_now_epoch_ms());
            }
        }
        if let Some(bend) = delta.get("bucket_end_epoch_ms").and_then(|v| v.as_i64()) {
            self.live_bucket_end_ms = bend;
        }
        if let Some(send) = delta.get("session_close_epoch_ms").and_then(|v| v.as_i64()) {
            self.live_session_close_ms = send;
        }
        if let Some(tf_sec) = delta.get("timeframe_seconds").and_then(|v| v.as_i64()) {
            if tf_sec > 0 {
                self.live_timeframe_sec = tf_sec;
            }
        }

        let (badge_label, badge_tone) = if session_label == "UNVERIFIED_SESSION" {
            ("UNVERIFIED".to_string(), 2)
        } else if missing_count > 0 || !gap_status.is_empty() {
            let lbl = if candle_state == "PROVISIONAL" {
                "LIVE · GAP"
            } else {
                "GAP"
            };
            (lbl.to_string(), 2)
        } else if !market_open {
            ("CLOSED".to_string(), 0)
        } else if conn_state == "LIVE" {
            let lbl = if candle_state == "PROVISIONAL" {
                if volume_unverified {
                    "LIVE · PROVISIONAL · VOL*"
                } else {
                    "LIVE · PROVISIONAL"
                }
            } else {
                "LIVE"
            };
            (lbl.to_string(), 1)
        } else if conn_state == "RECONNECTING" || conn_state == "STALE" {
            (conn_state.clone(), 2)
        } else {
            ("OFFLINE".to_string(), 3)
        };

        let mut details: Vec<String> = Vec::new();
        if !gap_status.is_empty() {
            details.push(gap_status);
        } else if missing_count > 0 {
            details.push(format!("GAP: {missing_count} missing 15m"));
        }
        if !revision_status.is_empty() {
            details.push(revision_status);
        }
        if volume_unverified && market_open {
            details.push("Vol unverified".to_string());
        }
        if market_open && conn_state != "LIVE" && !conn_reason.is_empty() && conn_reason.len() <= 48
        {
            details.push(conn_reason);
        } else if session_label == "UNVERIFIED_SESSION"
            && !last_error.is_empty()
            && details.is_empty()
        {
            details.push(last_error);
        }
        let detail_message = details.join("  ·  ");

        let status_changed = self.live_badge_label != badge_label
            || self.live_badge_tone != badge_tone
            || self.live_detail_message != detail_message
            || self.live_is_active != (market_open && conn_state == "LIVE")
            || self.live_market_open != market_open
            || self.live_session_label != session_label
            || self.live_conn_state != conn_state
            || self.live_volume_unverified != volume_unverified;

        self.live_badge_label = badge_label;
        self.live_badge_tone = badge_tone;
        self.live_detail_message = detail_message;
        self.live_is_active = market_open && conn_state == "LIVE";
        self.live_market_open = market_open;
        self.live_session_label = session_label;
        self.live_conn_state = conn_state;
        self.live_volume_unverified = volume_unverified;
        LiveDeltaOutcome {
            any_changed: bars_changed || status_changed || watchlist_changed.is_some(),
            bars_changed,
            closed_arrived,
            watchlist_changed,
        }
    }

    /// Ingest the backend `recovery_health` payload while preserving `panel_open`.
    pub fn apply_recovery_health_json(&mut self, value: &serde_json::Value) -> bool {
        if !value.is_object() {
            return false;
        }
        let panel_open = self.recovery_health.panel_open;
        let sym = snap_str(value, "symbol");
        let stages = value
            .get("stages")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .map(|item| RecoveryStageRow {
                        name: snap_str(item, "name"),
                        owner: snap_str(item, "owner"),
                        status: snap_str(item, "status"),
                        tone: item
                            .get("tone")
                            .and_then(|t| t.as_i64())
                            .unwrap_or(0)
                            .clamp(0, 3) as i32,
                        detail: snap_str(item, "detail"),
                    })
                    .collect()
            })
            .unwrap_or_default();
        let next = RecoveryHealthState {
            panel_open,
            loading: false,
            overall_state: snap_str(value, "overall_state"),
            overall_tone: value
                .get("overall_tone")
                .and_then(|t| t.as_i64())
                .unwrap_or(0)
                .clamp(0, 3) as i32,
            complete: snap_bool(value, "complete").unwrap_or(true),
            storage_blocked: snap_bool(value, "storage_blocked").unwrap_or(false),
            symbol: if sym.is_empty() {
                self.selected_symbol.clone()
            } else {
                sym
            },
            last_received_tick: snap_str(value, "last_received_tick"),
            last_buffered_candle: snap_str(value, "last_buffered_candle"),
            last_locally_verified_candle: snap_str(value, "last_locally_verified_candle"),
            last_successful_sync_at: snap_str(value, "last_successful_sync_at"),
            oldest_unacked_candle: snap_str(value, "oldest_unacked_candle"),
            ec2_buffer_usage: snap_str(value, "ec2_buffer_usage"),
            ec2_disk_reserve: snap_str(value, "ec2_disk_reserve"),
            fyers_lookback_label: snap_str(value, "fyers_lookback_label"),
            pending_gaps_summary: snap_str(value, "pending_gaps_summary"),
            recoverable_period: snap_str(value, "recoverable_period"),
            unrecoverable_period: snap_str(value, "unrecoverable_period"),
            alert_message: snap_str(value, "alert_message"),
            action_note: snap_str(value, "action_note"),
            collector_selection_active: snap_bool(value, "collector_selection_active")
                .unwrap_or(false),
            api_day_used: value
                .get("api_day_used")
                .and_then(|t| t.as_i64())
                .unwrap_or(0) as i32,
            api_day_limit: value
                .get("api_day_limit")
                .and_then(|t| t.as_i64())
                .unwrap_or(0) as i32,
            api_remaining: value
                .get("api_remaining")
                .and_then(|t| t.as_i64())
                .unwrap_or(0) as i32,
            ec2_collector_state: snap_str(value, "ec2_collector_state"),
            collection_stocks: value
                .get("collection_stocks")
                .and_then(|t| t.as_i64())
                .unwrap_or(0) as i32,
            next_retry_seconds: value
                .get("next_retry_seconds")
                .and_then(|t| t.as_i64())
                .unwrap_or(0) as i32,
            stages,
        };
        if self.recovery_health == next {
            return false;
        }
        self.recovery_health = next;
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bars(n: usize) -> Vec<MarketBar> {
        (0..n)
            .map(|i| MarketBar {
                time: format!("2024-01-02T09:{:02}:00", i % 60),
                open: 100.0 + i as f64,
                high: 101.0 + i as f64,
                low: 99.0 + i as f64,
                close: 100.5 + i as f64,
                volume: 1000.0 + i as f64,
            })
            .collect()
    }

    /// Two 13-bar 30m sessions (09:15..15:15): day0 base 100, day1 base 200.
    fn two_day_bars() -> Vec<MarketBar> {
        let mut v = Vec::new();
        for (day, base) in [("2026-01-02", 100.0), ("2026-01-05", 200.0)] {
            for slot in 0..13 {
                let mins = 9 * 60 + 15 + 30 * slot;
                v.push(MarketBar {
                    time: format!("{day}T{:02}:{:02}:00", mins / 60, mins % 60),
                    open: base,
                    high: base + 2.0,
                    low: base - 2.0,
                    close: base + 0.5,
                    volume: 1000.0,
                });
            }
        }
        v
    }

    fn strat_marker(
        bar: i32,
        price: f64,
        kind: &str,
        text: &str,
        semantic: &str,
    ) -> StrategyMarker {
        StrategyMarker {
            bar,
            price,
            kind: kind.to_string(),
            text: text.to_string(),
            layer: 60,
            order: 4,
            semantic: semantic.to_string(),
        }
    }

    /// Interaction bench (§23 measurement): worst-case zoom-out on a
    /// production-scale dataset, then timed pan/zoom loops through the
    /// viewport projection. Prints timings under `--nocapture`; asserts only
    /// generous ceilings so CI machines never flake.
    #[test]
    #[ignore = "perf benchmark: run with `cargo test -- --ignored` or `make bench`"]
    fn bench_viewport_interactions() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", bars(62_800));
        for _ in 0..40 {
            st.apply(MarketAction::WheelZoom(0.5, 1.0));
        }
        let max_count = st.count;
        assert!(max_count <= MAX_VISIBLE_BARS);
        let t0 = std::time::Instant::now();
        for _ in 0..200 {
            st.apply(MarketAction::WheelPanX(0.0005));
            std::hint::black_box(project_viewport(&st));
        }
        let pan200 = t0.elapsed();
        let t1 = std::time::Instant::now();
        for i in 0..100 {
            st.apply(MarketAction::WheelZoom(
                0.5,
                if i % 2 == 0 { -0.5 } else { 0.5 },
            ));
            std::hint::black_box(project_viewport(&st));
        }
        let zoom100 = t1.elapsed();
        println!("bench: max_count={max_count} pan200={pan200:?} zoom100={zoom100:?}");
        assert!(pan200.as_secs() < 20);
        assert!(zoom100.as_secs() < 20);
    }

    /// Hard viewport cap (§2A-D/F): whatever the dataset size, zooming out
    /// can never expose more than MAX_VISIBLE_BARS slots — and the dataset
    /// itself is never touched to enforce it.
    #[test]
    fn viewport_cap_holds_for_every_dataset_size() {
        for total in [500usize, MAX_VISIBLE_BARS, 5000, 10_000] {
            let mut st = MarketState::default();
            st.set_bars("TEST", "15m", "NSE", bars(total));
            for _ in 0..60 {
                st.apply(MarketAction::WheelZoom(0.5, 1.0));
            }
            assert!(
                st.count <= MAX_VISIBLE_BARS,
                "total {total}: count {}",
                st.count
            );
            assert_eq!(st.bars.len(), total, "data must never shrink");
            let view = project_viewport(&st);
            assert!(
                view.candles.len() <= MAX_VISIBLE_BARS + 1,
                "total {total}: rendered {}",
                view.candles.len()
            );
            if total <= MAX_VISIBLE_BARS {
                // Whole dataset fits: all of it may be visible at once.
                assert_eq!(st.count, total);
            }
        }
    }

    /// Cursor-anchored zoom (§3/§22G-J): the data coordinate under the
    /// pointer stays under the pointer at left, center and right anchors,
    /// for both zoom directions. Beyond the newest bar (empty right margin)
    /// the anchor is the last data bar — there is nothing else to anchor to.
    #[test]
    fn zoom_keeps_the_data_under_the_cursor() {
        for x in [0.05f32, 0.5, 0.95] {
            for steps in [-1.0f32, 1.0] {
                let mut st = MarketState::default();
                st.set_bars("TEST", "15m", "NSE", bars(5000));
                let last = (st.bars.len() - 1) as f64;
                let before = (st.first + f64::from(x) * st.count as f64).min(last);
                assert!(st.apply(MarketAction::WheelZoom(x, steps)));
                let after = (st.first + f64::from(x) * st.count as f64).min(last);
                assert!(
                    (after - before).abs() <= 0.5,
                    "x={x} steps={steps}: anchor {before} -> {after}"
                );
            }
        }
    }

    /// No cumulative drift (§22K): repeated in/out zoom cycles at a fixed
    /// cursor keep the anchored data coordinate within one bar.
    #[test]
    fn repeated_zoom_cycles_do_not_drift() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(8000));
        let last = (st.bars.len() - 1) as f64;
        for x in [0.1f32, 0.5, 0.9] {
            let anchor = (st.first + f64::from(x) * st.count as f64).min(last);
            for i in 0..40 {
                st.apply(MarketAction::WheelZoom(
                    x,
                    if i % 2 == 0 { -1.0 } else { 1.0 },
                ));
            }
            let after = (st.first + f64::from(x) * st.count as f64).min(last);
            assert!(
                (after - anchor).abs() <= 1.0,
                "x={x}: anchor {anchor} -> {after}"
            );
        }
    }

    /// Continuous pan (§8/§22L-M): sub-bar gestures move the viewport by the
    /// exact fractional delta (integer rounding used to swallow them — the
    /// chart felt stuck, then jumped), and both boundaries stop naturally.
    #[test]
    fn pan_is_continuous_and_stops_at_boundaries() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(5000));
        st.follow_latest = false;
        st.first = 2000.0;
        // Sub-bar wheel step: 0.0001 * the window slots ≈ 0.026 bars of
        // movement (INITIAL_BARS is 260; the legacy probe used 1400 slots).
        let before = st.first;
        assert!(st.apply(MarketAction::WheelPanX(0.0001)));
        assert!((st.first - (before - 0.0001 * st.count as f64)).abs() < 1e-6);
        // Sub-bar drag step tracks the gesture origin exactly (f32 gesture
        // precision: 0.5001f32 - 0.5f32 is not exactly 1e-4).
        let before = st.first;
        assert!(st.apply(MarketAction::DragStart(0.5, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.5001, 0.5)));
        assert!((st.first - (before - 0.0001 * st.count as f64)).abs() < 1e-4);
        assert!(st.apply(MarketAction::DragEnd));
        // Oldest-bar boundary: clamps to exactly 0 and reports no-op after.
        for _ in 0..40 {
            st.apply(MarketAction::WheelPanX(0.5));
        }
        assert_eq!(st.first, 0.0);
        assert!(!st.apply(MarketAction::WheelPanX(0.5)));
        // Newest-bar boundary (one-sided free pan pin): clamps and no-ops.
        for _ in 0..80 {
            st.apply(MarketAction::WheelPanX(-0.5));
        }
        assert_eq!(st.first, st.max_pan_first() as f64);
        assert!(!st.apply(MarketAction::WheelPanX(-0.5)));
    }

    /// Symbol/timeframe switches (§19/§20/§22O-P): the new series always
    /// opens on a valid, capped viewport — no stale indices from the old one.
    #[test]
    fn symbol_and_timeframe_switches_keep_a_valid_capped_viewport() {
        let mut st = MarketState::default();
        st.set_bars("AAA", "15m", "NSE", bars(5000));
        st.apply(MarketAction::WheelZoom(0.5, -1.0));
        st.apply(MarketAction::WheelPanX(0.3));
        // Symbol switch onto a SMALLER dataset.
        st.set_bars("BBB", "15m", "NSE", bars(300));
        assert!(st.count <= MAX_VISIBLE_BARS.min(300));
        assert!(st.first >= 0.0 && st.first <= st.max_pan_first() as f64);
        assert!(st.follow_latest);
        assert!(!st.visible_window().is_empty());
        // Timeframe switch onto a LARGER dataset.
        st.set_bars("BBB", "1h", "NSE", bars(9000));
        assert!(st.count <= MAX_VISIBLE_BARS);
        assert!(st.first >= 0.0 && st.first <= st.max_pan_first() as f64);
        assert!(st.follow_latest);
        assert!(!st.visible_window().is_empty());
    }

    /// Optimistic `SelectSymbol` updates the header BEFORE the backend's bars
    /// arrive. The incoming series must re-fit from its own data instead of
    /// inheriting the previous symbol's fractional viewport (corner cluster).
    #[test]
    fn optimistic_symbol_select_refits_when_new_bars_land() {
        let mut st = MarketState::default();
        st.set_bars("AAA", "15m", "NSE", bars(5000));
        st.apply(MarketAction::WheelZoom(0.5, -1.0));
        st.apply(MarketAction::WheelPanX(0.3));
        let stale_count = st.count;
        st.apply(MarketAction::SelectSymbol("BBB".into()));
        assert!(st.bars_stale);
        assert!(st.hover.is_none());
        st.set_bars("BBB", "15m", "NSE", bars(120));
        assert_eq!(st.bars.len(), 120);
        assert!(st.count <= 120, "stale count {stale_count} leaked into BBB");
        assert!(st.first >= 0.0 && st.first <= st.max_pan_first() as f64);
        assert!(st.follow_latest);
        assert!(!st.bars_stale);
        assert!(!st.visible_window().is_empty());
    }

    /// Viewport-based rendering (§7/§22Q): the projection processes only the
    /// bars the viewport touches — never the full history — and zooming in
    /// shrinks the processed set one-for-one.
    #[test]
    fn projection_processes_only_viewport_bars() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(62_800));
        for _ in 0..40 {
            st.apply(MarketAction::WheelZoom(0.5, 1.0));
        }
        assert_eq!(st.count, MAX_VISIBLE_BARS);
        let view = project_viewport(&st);
        assert_eq!(view.candles.len(), st.visible_window().len());
        assert!(view.candles.len() <= MAX_VISIBLE_BARS + 1);
        let wide = view.candles.len();
        st.apply(MarketAction::WheelZoom(0.5, -1.0));
        let view2 = project_viewport(&st);
        assert_eq!(view2.candles.len(), st.visible_window().len());
        assert!(view2.candles.len() < wide);
    }

    #[test]
    fn initial_window_matches_legacy_anchor() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(INITIAL_BARS + 500));
        assert_eq!(st.status, MarketStatus::Ready);
        assert_eq!(st.count, INITIAL_BARS);
        assert!(st.follow_latest);
        // Latest bar sits at (1 - RIGHT_MARGIN) across the window.
        // Python `round` (half-to-even) — the legacy widget's own rule.
        let target = round_py((1.0 - RIGHT_MARGIN_FRACTION) * INITIAL_BARS as f64 + 0.5) as usize;
        assert_eq!(st.first, (st.bars.len() - target) as f64);
        assert!(st.has_data());
        // Anchor keeps the window inside the data (clamped visible slice).
        assert_eq!(st.visible_window().len(), st.bars.len() - st.first as usize);
        assert!(st.visible_window().len() <= INITIAL_BARS);
    }

    #[test]
    fn small_history_opens_whole_and_empty_is_honest() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(5));
        assert_eq!(st.first, 0.0);
        assert_eq!(st.visible_window().len(), 5);
        st.set_bars("TEST", "15m", "NSE", Vec::new());
        assert_eq!(st.status, MarketStatus::Empty);
        assert!(!st.has_data());
        assert!(st.visible_window().is_empty());
    }

    #[test]
    fn wheel_zoom_anchors_and_clamps_and_pans() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        let before = st.count;
        assert!(st.apply(MarketAction::WheelZoom(0.5, -1.0))); // zoom in (inverted wheel)
        assert!(st.count < before);
        let mid_before = st.first;
        assert!(st.apply(MarketAction::WheelZoom(0.5, 2.0))); // zoom way out, capped
        assert!(st.count >= before.min(st.max_visible_bars()));
        // pan resets follow at left
        assert!(st.apply(MarketAction::WheelPanX(-0.2)));
        assert!(st.first > mid_before || st.first < mid_before);
        assert!(!st.follow_latest || st.first >= st.max_first() as f64);
    }

    #[test]
    fn drag_pan_moves_time_and_price_then_reset_restores() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::DragStart(0.5, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.6, 0.5)));
        assert!(!st.follow_latest);
        assert!(st.apply(MarketAction::DragEnd));
        assert!(st.apply(MarketAction::ResetView));
        assert!(st.follow_latest);
        assert_eq!(st.count, INITIAL_BARS);
        assert!(st.price_manual.is_none());
    }

    /// Viewport-only projection parity: the pan/zoom fast path must render
    /// byte-identical geometry to the full projection (same helpers, list
    /// panels skipped). Any divergence here is a chart-rendering regression.
    #[test]
    fn viewport_projection_matches_full_geometry() {
        let mut st = MarketState::default();
        st.symbols = (0..40)
            .map(|i| WatchEntry {
                symbol: format!("SYM{i:03}"),
                price: Some(1000.0 + i as f64),
                change_pct: Some(i as f64 * 0.1),
                trend: vec![100.0, 101.0, 102.0],
            })
            .collect();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        st.indicators = vec![IndicatorEntry {
            id: String::new(),
            name: "SMA".to_string(),
            visible: true,
            order: 0,
            available: true,
            error: String::new(),
        }];
        st.plot_series = vec![PlotSeries {
            owner: "SMA".to_string(),
            title: "SMA".to_string(),
            points: (st.first as usize..st.first as usize + 50)
                .map(|i| (i, 100.0 + i as f64))
                .collect(),
            extend: "none".to_string(),
            cap: 0,
        }];
        st.trade_markers = vec![TradeMarker {
            side: "long".to_string(),
            entry_price: 1500.0,
            exit_price: 1600.0,
            winning: true,
            entry_pos: st.first as i32 + 10,
            exit_pos: st.first as i32 + 60,
            entry_covered: false,
            exit_covered: false,
            exit_reason: String::new(),
        }];
        st.strategy_rays = vec![StrategyRay {
            start: st.first as i32,
            price: 1500.0,
            cap: 0,
            layer: 0,
            order: 0,
            semantic: String::new(),
        }];
        st.popup_open = true;
        st.settings_open = true;
        st.settings_name = "SMA".to_string();
        assert!(st.apply(MarketAction::HoverMoved(0.5, 0.5)));
        let full = project(&st);
        let vp = project_viewport(&st);
        assert_eq!(vp.plot_slots, full.plot_slots);
        assert_eq!(vp.candles, full.candles);
        assert_eq!(vp.price_ticks, full.price_ticks);
        assert_eq!(vp.price_axis_w, full.price_axis_w);
        assert_eq!(vp.time_ticks, full.time_ticks);
        assert_eq!(vp.last_price, full.last_price);
        assert_eq!(vp.last_price_pos, full.last_price_pos);
        assert_eq!(vp.last_price_up, full.last_price_up);
        assert_eq!(vp.has_last_price, full.has_last_price);
        assert_eq!(vp.volume_max_label, full.volume_max_label);
        assert_eq!(vp.last_volume, full.last_volume);
        assert_eq!(vp.last_volume_pos, full.last_volume_pos);
        assert_eq!(vp.last_volume_up, full.last_volume_up);
        assert_eq!(vp.has_last_volume, full.has_last_volume);
        assert_eq!(vp.ray_levels, full.ray_levels);
        assert_eq!(vp.plot_segments, full.plot_segments);
        assert_eq!(vp.markers, full.markers);
        assert_eq!(vp.status_message, full.status_message);
        assert_eq!(vp.has_data, full.has_data);
        assert_eq!(vp.scale_mode, full.scale_mode);
        assert_eq!(vp.scale_label, full.scale_label);
        assert_eq!(vp.cross_visible, full.cross_visible);
        // List panels are skipped, never stale-copied: empty by contract.
        assert!(vp.watch_rows.is_empty());
        assert!(!full.watch_rows.is_empty());
        assert!(vp.timeframes_visible.is_empty());
        assert!(vp.indicator_rows.is_empty());
        assert!(vp.popup_rows.is_empty());
        assert!(vp.settings_rows.is_empty());
    }

    /// Sustained-interaction stress (Phase 18, headless): thousands of mixed
    /// pan/zoom/hover/drag/price gestures must never mutate bar data, never
    /// leave the viewport out of range, and keep the viewport projection in
    /// lockstep with the full projection throughout.
    #[test]
    fn sustained_interaction_stress_no_growth_no_drift() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(5000));
        let fingerprint: Vec<(f64, f64, f64, f64, f64)> = st
            .bars
            .iter()
            .map(|b| (b.open, b.high, b.low, b.close, b.volume))
            .collect();
        let mut ui_ops = 0usize;
        for i in 0..2000 {
            match i % 8 {
                0 => {
                    if st.apply(MarketAction::WheelPanX(0.01)) {
                        ui_ops += 1;
                    }
                }
                1 => {
                    if st.apply(MarketAction::WheelPanX(-0.01)) {
                        ui_ops += 1;
                    }
                }
                2 => {
                    if st.apply(MarketAction::WheelZoom(0.5, -0.5)) {
                        ui_ops += 1;
                    }
                }
                3 => {
                    if st.apply(MarketAction::WheelZoom(0.5, 0.5)) {
                        ui_ops += 1;
                    }
                }
                4 => {
                    st.apply(MarketAction::HoverMoved((i % 100) as f32 / 100.0, 0.5));
                }
                5 => {
                    st.apply(MarketAction::DragStart(0.4, 0.5));
                    if st.apply(MarketAction::DragMove(0.4 + (i % 20) as f32 * 0.001, 0.5)) {
                        ui_ops += 1;
                    }
                    st.apply(MarketAction::DragEnd);
                }
                6 => {
                    if st.apply(MarketAction::PriceZoom(0.5, 0.5)) {
                        ui_ops += 1;
                    }
                }
                _ => {
                    st.apply(MarketAction::PriceReset);
                }
            }
            assert!(st.first <= st.bars.len().saturating_sub(1) as f64);
            assert!(st.count >= MIN_VISIBLE_BARS);
            assert_eq!(st.bars.len(), fingerprint.len());
            if i % 100 == 0 {
                let full = project(&st);
                let vp = project_viewport(&st);
                assert_eq!(vp.candles, full.candles, "drift at op {i}");
                assert_eq!(vp.plot_segments, full.plot_segments, "drift at op {i}");
                assert_eq!(vp.price_ticks, full.price_ticks, "drift at op {i}");
            }
        }
        // Bar data is immutable under interaction: same values, same order.
        for (b, f) in st.bars.iter().zip(fingerprint.iter()) {
            assert_eq!((b.open, b.high, b.low, b.close, b.volume), *f);
        }
        assert!(ui_ops > 1000, "stress must exercise real refreshes");
    }

    /// Clamped viewport gestures report no-op and preserve a valid hover:
    /// rebuilding the whole scene (and dropping the crosshair) for zero
    /// viewport change is the stutter path this guards.
    #[test]
    fn clamped_viewport_gestures_report_noop_and_keep_hover() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::HoverMoved(0.5, 0.5)));
        assert!(st.hover.is_some());
        // Park at the oldest bar, then pan further into the past: clamped.
        st.first = 0.0;
        st.follow_latest = false;
        assert!(!st.apply(MarketAction::WheelPanX(0.05)));
        assert_eq!(st.first, 0.0);
        assert!(
            st.hover.is_some(),
            "clamped pan must not drop the crosshair"
        );
        // Zero-delta gestures change nothing.
        assert!(!st.apply(MarketAction::WheelPanX(0.0)));
        assert!(!st.apply(MarketAction::PriceZoom(0.0, 0.5)));
        assert!(!st.apply(MarketAction::PriceZoom(f32::NAN, 0.5)));
        // Price drag with zero notches only flips the active flag once.
        assert!(!st.price_drag_active);
        assert!(st.apply(MarketAction::PriceDrag(0.0, 0.5)));
        assert!(st.price_drag_active);
        assert!(!st.apply(MarketAction::PriceDrag(0.0, 0.5)));
        // Real gestures still report change.
        assert!(st.apply(MarketAction::WheelPanX(-0.2)));
        assert!(st.apply(MarketAction::PriceZoom(1.0, 0.5)));
    }

    /// One-side free pan (the requested screenshot behavior): dragging the
    /// candles LEFT keeps moving past the live edge until the newest bar sits
    /// on the plot's left edge — everything to its right is real empty space.
    #[test]
    fn free_pan_left_opens_large_empty_right_space() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        let total = st.bars.len();
        let slots = st.count;
        assert_eq!(st.first, st.max_first() as f64);
        // One long gesture: the pointer leaves the plot, the chart still owns
        // the drag (same as the legacy widget's mouse grab).
        assert!(st.apply(MarketAction::DragStart(0.95, 0.5)));
        assert!(st.apply(MarketAction::DragMove(-1.5, 0.5)));
        assert!(st.apply(MarketAction::DragEnd));
        // Newest 6 bars stay visible at the right pan boundary (never blank).
        assert_eq!(st.first, (total - 6) as f64);
        assert_eq!(st.visible_window().len(), 6);
        assert!(!st.follow_latest);
        let view = project(&st);
        assert_eq!(view.plot_slots as usize, slots);
        assert_eq!(view.candles.len(), 6);
        assert!((view.candles[0].x - 0.5 / slots as f32).abs() < 1e-6);
        // No time tick floats over the empty space either.
        assert!(view.time_ticks.iter().all(|t| t.pos <= 6.0 / slots as f32));
    }

    /// The other direction stays bounded: the viewport stops at the oldest bar
    /// and never shows empty space left of it (the pan is one-sided by design).
    #[test]
    fn pan_toward_the_past_still_stops_at_the_oldest_bar() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        // Early pans move; once clamped at the oldest bar the action reports
        // a no-op (false) so the screen skips rebuilding an unchanged scene.
        // With the smaller default opening window (INITIAL_BARS), each
        // WheelPanX(0.5) step covers ~half the window, so a few more steps
        // are needed to reach the clamp.
        let mut moved = 0;
        let mut noop = 0;
        for _ in 0..40 {
            if st.apply(MarketAction::WheelPanX(0.5)) {
                moved += 1;
            } else {
                noop += 1;
            }
        }
        assert!(moved > 0, "pan must move before clamping");
        assert!(noop > 0, "clamped pans must report no-op");
        assert_eq!(st.first, 0.0);
        assert!(!st.follow_latest);
        let slots = st.count;
        let view = project(&st);
        assert_eq!(view.candles.len(), slots);
        assert!((view.candles[0].x - 0.5 / slots as f32).abs() < 1e-6);
    }

    /// Released in the empty-space position the view stays there: the next
    /// backend snapshot of the same series shifts the same bars, it does not
    /// snap back to the live edge.
    #[test]
    fn released_free_pan_view_does_not_snap_back_on_new_bars() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::DragStart(0.5, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.1, 0.5)));
        assert!(st.apply(MarketAction::DragEnd));
        let parked = st.first;
        assert!(
            parked > st.max_first() as f64,
            "parked past the live edge: {parked}"
        );
        assert!(!st.follow_latest);
        // Same series, one more bar: the window keeps the same bars in view.
        st.set_bars("TEST", "15m", "NSE", bars(3001));
        assert_eq!(st.first, parked + 1.0);
        assert!(!st.follow_latest);
    }

    /// Candle slot width is the time grid, not the number of bars the data
    /// happens to hold: at the data end the remaining candles keep their slot
    /// width instead of stretching across the plot, so the right margin is
    /// real empty space.
    #[test]
    fn candles_keep_slot_width_at_the_data_end() {
        let st = golden_state(); // 3000 bars, legacy 1200px plot width
        let view = project(&st);
        assert_eq!(view.plot_slots, 1200);
        assert_eq!(view.candles.len(), 1020);
        let slot = view.candles[1].x - view.candles[0].x;
        assert!((slot - 1.0 / 1200.0).abs() < 1e-6, "slot width {slot}");
        let last_x = view.candles.last().unwrap().x;
        assert!(1.0 - last_x > 0.14, "right space {}", 1.0 - last_x);
        assert!(
            view.time_ticks
                .iter()
                .all(|t| t.pos < last_x + 1.0 / 1200.0),
            "ticks stay on the candle slots"
        );
    }

    #[test]
    fn price_scale_drag_and_doubleclick_reset() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        let (l0, h0) = st.price_range();
        assert!(st.apply(MarketAction::PriceDrag(0.2, 0.5)));
        assert!(st.price_manual.is_some());
        assert_ne!(st.price_range().0, l0);
        assert!(st.apply(MarketAction::PriceReset));
        let (l1, h1) = st.price_range();
        assert!((l1 - l0).abs() < 1e-6 && (h1 - h0).abs() < 1e-6);
        assert!(st.apply(MarketAction::PriceZoom(1.0, 0.5)));
        assert!(st.price_manual.is_some());
        assert!(st.apply(MarketAction::PriceReset));
    }

    #[test]
    fn same_series_snapshots_keep_manual_price_scale() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::PriceDrag(0.4, 0.5)));
        let manual = st.price_manual.unwrap();
        // Normal refresh, one new candle and a changed history length are all
        // the SAME series: none of them may drop the user's price position.
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert_eq!(st.price_manual, Some(manual));
        st.set_bars("TEST", "15m", "NSE", bars(3001));
        assert_eq!(st.price_manual, Some(manual));
        st.set_bars("TEST", "15m", "NSE", bars(1200));
        assert_eq!(st.price_manual, Some(manual));
    }

    #[test]
    fn viewport_only_reply_does_not_clear_manual_price_scale() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::PriceDrag(0.4, 0.5)));
        let manual = st.price_manual.unwrap();
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "symbol": "TEST", "timeframe": "15m", "status": "ready",
                "bars_revision": "abc123", "plots_unchanged": true
            }),
        );
        assert_eq!(st.price_manual, Some(manual));
        assert_eq!(st.bars.len(), 3000);
    }

    fn bars_json(n: usize) -> serde_json::Value {
        serde_json::Value::Array(
            bars(n)
                .into_iter()
                .map(|b| {
                    serde_json::json!({
                        "time": b.time,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "volume": b.volume,
                    })
                })
                .collect(),
        )
    }

    #[test]
    fn delayed_full_snapshot_after_drag_keeps_manual_price_scale() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::PriceDrag(0.4, 0.5)));
        let manual = st.price_manual.unwrap();
        // A late full snapshot (e.g. the delayed response that used to wipe the
        // gesture) carries bars but is still the SAME series.
        let snapshot = serde_json::json!({
            "selected_symbol": "TEST", "timeframe": "15m", "exchange": "NSE",
            "status": "ready",
            "bars": bars_json(3001),
            "bars_revision": "late-same-series"
        });
        apply_snapshot_json(&mut st, &snapshot);
        assert_eq!(st.price_manual, Some(manual));
        assert_eq!(st.bars.len(), 3001);
    }

    #[test]
    fn symbol_timeframe_and_explicit_resets_clear_manual_price_scale() {
        let mut st = MarketState::default();
        st.set_bars("AAA", "15m", "NSE", bars(3000));
        assert!(st.apply(MarketAction::PriceZoom(1.0, 0.5)));
        assert!(st.price_manual.is_some());
        st.set_bars("BBB", "15m", "NSE", bars(3000));
        assert!(st.price_manual.is_none());
        st.set_bars("BBB", "1h", "NSE", bars(3000));
        assert!(st.apply(MarketAction::PriceZoom(1.0, 0.5)));
        assert!(st.price_manual.is_some());
        st.set_bars("BBB", "1h", "NSE", bars(3000));
        assert!(st.price_manual.is_some());
        assert!(st.apply(MarketAction::PriceReset));
        assert!(st.price_manual.is_none());
        assert!(st.apply(MarketAction::PriceZoom(1.0, 0.5)));
        assert!(st.apply(MarketAction::ResetView));
        assert!(st.price_manual.is_none());
    }

    #[test]
    fn horizontal_only_drag_never_locks_manual_price_range() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(3000));
        assert!(st.price_manual.is_none());
        // Pure horizontal plot drag (y never moves): pans time only and must
        // NOT freeze the current Y auto-range into a manual range.
        assert!(st.apply(MarketAction::DragStart(0.3, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.45, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.6, 0.5)));
        assert!(
            st.price_manual.is_none(),
            "horizontal-only drag must not lock price_manual"
        );
        assert!(st.apply(MarketAction::DragEnd));
        // Time pan/zoom afterwards still refit the Y auto-range.
        assert!(st.apply(MarketAction::WheelPanX(0.3)));
        assert!(st.price_manual.is_none());
        assert!(st.apply(MarketAction::WheelZoom(0.5, 1.0)));
        assert!(
            st.price_manual.is_none(),
            "time zoom must keep the Y auto-range"
        );
        // An explicit vertical plot drag still shifts + locks the range.
        assert!(st.apply(MarketAction::DragStart(0.5, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.5, 0.65)));
        assert!(st.price_manual.is_some());
        assert!(st.apply(MarketAction::DragEnd));
        // A later horizontal-only drag preserves that explicit range exactly.
        let manual = st.price_manual.unwrap();
        assert!(st.apply(MarketAction::DragStart(0.3, 0.4)));
        assert!(st.apply(MarketAction::DragMove(0.55, 0.4)));
        assert_eq!(st.price_manual, Some(manual));
        assert!(st.apply(MarketAction::DragEnd));
    }

    #[test]
    fn time_ticks_land_on_month_boundaries_and_reach_latest_month() {
        // Two 15m bars per calendar day, 2026-10-20 .. 2027-02-15.
        let month_days = [31u32, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
        let mut series: Vec<MarketBar> = Vec::new();
        let (mut y, mut m, mut d) = (2026u32, 10u32, 20u32);
        let mut price = 100.0f64;
        while (y, m, d) <= (2027, 2, 15) {
            for time in ["09:15", "09:30"] {
                series.push(MarketBar {
                    time: format!("{y:04}-{m:02}-{d:02}T{time}:00"),
                    open: price,
                    high: price + 1.0,
                    low: price - 1.0,
                    close: price + 0.5,
                    volume: 1000.0,
                });
                price += 0.25;
            }
            d += 1;
            if d > month_days[(m - 1) as usize] {
                d = 1;
                m += 1;
                if m > 12 {
                    m = 1;
                    y += 1;
                }
            }
        }
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", series);
        st.count = st.bars.len();
        st.first = 0.0;
        st.follow_latest = false;
        let view = project(&st);
        let labels: Vec<&str> = view.time_ticks.iter().map(|t| t.label.as_str()).collect();
        assert_eq!(
            labels,
            vec!["Oct 2026", "Nov 2026", "Dec 2026", "Jan 2027", "Feb 2027"],
            "ticks sit on month boundaries and reach the latest loaded month"
        );
        for i in 1..view.time_ticks.len() {
            assert!(
                view.time_ticks[i].pos - view.time_ticks[i - 1].pos >= 0.084,
                "month ticks keep readable spacing"
            );
        }
    }

    #[test]
    fn hover_snaps_to_candle_and_clears() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        assert!(st.apply(MarketAction::HoverMoved(0.99, 0.5)));
        assert!(st.hover.is_some());
        assert!(st.apply(MarketAction::HoverLeft));
        assert!(st.hover.is_none());
    }

    #[test]
    fn timeframe_order_and_overflow() {
        let mut st = MarketState::default();
        st.timeframes = vec![
            "1D".to_string(),
            "15m".to_string(),
            "1h".to_string(),
            "1W".to_string(),
        ];
        let v = project(&st);
        let labels: Vec<&str> = v
            .timeframes_visible
            .iter()
            .map(|t| t.label.as_str())
            .collect();
        assert_eq!(labels, vec!["15m", "1h"]);
        let of: Vec<&str> = v
            .timeframes_overflow
            .iter()
            .map(|t| t.label.as_str())
            .collect();
        assert!(of.contains(&"1D") && of.contains(&"1W"));
    }

    #[test]
    fn indicator_popup_is_strategies_only() {
        let mut st = MarketState::default();
        st.strategies = vec!["OBR".to_string()];
        assert!(st.apply(MarketAction::IndicatorPopup(true)));
        let v = project(&st);
        assert!(v.popup_open);
        // Strategies stay listed.
        assert!(v
            .popup_rows
            .iter()
            .any(|r| r.kind == "item" && r.name == "OBR" && r.category == "STRATEGIES"));
        // Indicator categories + the CHART section are gone.
        for removed in [
            "SMA",
            "EMA",
            "VWAP",
            "Supertrend",
            "RSI",
            "MACD",
            "Stochastic",
        ] {
            assert!(
                !v.popup_rows.iter().any(|r| r.name == removed),
                "{removed} must not be listed in the strategies-only popup"
            );
        }
        assert!(!v.popup_rows.iter().any(|r| r.category == "CHART"));
        // Search still applies, and a miss is honest-empty.
        assert!(st.apply(MarketAction::IndicatorQuery("zzz".to_string())));
        let v = project(&st);
        assert_eq!(v.popup_rows.len(), 1);
        assert_eq!(v.popup_rows[0].kind, "empty");
        assert!(st.apply(MarketAction::IndicatorQuery("obr".to_string())));
        let v = project(&st);
        assert!(v.popup_rows.iter().any(|r| r.name == "OBR"));
        assert!(st.apply(MarketAction::IndicatorPopup(false)));
        assert!(!st.popup_open);
    }

    #[test]
    fn add_toggle_remove_indicator_bar_semantics() {
        let mut st = MarketState::default();
        assert!(st.apply(MarketAction::AddIndicator("SMA".to_string())));
        assert_eq!(st.indicators.len(), 1);
        assert!(st.indicators[0].visible);
        assert!(st.apply(MarketAction::ToggleIndicatorVisible("SMA".to_string())));
        assert!(!st.indicators[0].visible);
        // One indicator's toggle must not touch another.
        assert!(st.apply(MarketAction::AddIndicator("Stochastic".to_string())));
        assert!(st.indicators[1].visible);
        assert!(st.apply(MarketAction::RemoveIndicator("SMA".to_string())));
        assert_eq!(st.indicators.len(), 1);
        assert_eq!(st.indicators[0].name, "Stochastic");
        // Delete removes completely (OBR too) — no resurrection on refresh.
        assert!(st.apply(MarketAction::RemoveIndicator("Stochastic".to_string())));
        assert!(st.indicators.is_empty());
        assert!(st.apply(MarketAction::AddIndicator("Volume".to_string())));
        assert_eq!(st.indicators[0].name, "Vol");
        assert!(st.apply(MarketAction::RemoveIndicator("Volume".to_string())));
        assert!(st.indicators.is_empty());
    }

    #[test]
    fn settings_popup_semantics() {
        let mut st = MarketState::default();
        assert!(st.apply(MarketAction::AddIndicator("OBR".to_string())));
        // Seed backend-reported specs (as the snapshot would).
        st.indicator_params.insert(
            "OBR".to_string(),
            vec![SettingsRow {
                key: "c1_thresh".to_string(),
                label: "C1 Threshold".to_string(),
                value: 1.25,
                min: 0.5,
                max: 5.0,
                step: 0.05,
                decimals: 2,
            }],
        );
        // Opening for a missing row fails; for an existing row it seeds.
        assert!(!st.apply(MarketAction::SettingsPopup(true, "RSI".to_string())));
        assert!(st.apply(MarketAction::SettingsPopup(true, "OBR".to_string())));
        assert!(st.settings_open);
        assert_eq!(st.settings_name, "OBR");
        assert_eq!(st.settings_rows.len(), 1);
        let v = project(&st);
        assert!(v.settings_open);
        assert_eq!(v.settings_name, "OBR");
        assert_eq!(v.settings_rows.len(), 1);
        assert_eq!(v.settings_rows[0].key, "c1_thresh");
        // Edits hit the local buffer only, one indicator at a time.
        assert!(st.apply(MarketAction::SettingsEdit("c1_thresh".to_string(), 2.0)));
        assert!(!st.apply(MarketAction::SettingsEdit("nope".to_string(), 1.0)));
        assert_eq!(st.settings_rows[0].value, 2.0);
        assert!(st.indicators[0].visible);
        // SAVE payload is name + JSON over the buffer.
        // Re-pinned: the payload is now built with `serde_json` (required to
        // ESCAPE keys — a raw `"`/`\` in a key used to emit malformed JSON the
        // backend could not parse). serde_json renders a whole double as
        // "2.0" where the old hand-rolled `format!("{}", 2.0f64)` produced
        // "2". The VALUE is the same JSON number either way; only its textual
        // rendering changed, so the pin moves with it.
        let (name, json) = st.settings_payload().expect("payload");
        assert_eq!(name, "OBR");
        assert_eq!(json, "{\"c1_thresh\":2.0}");
        // A key needing escapes stays valid JSON, and a non-finite value is
        // dropped rather than written as the invalid literal `NaN`.
        st.settings_rows[0].key = "we\"ird\\key".to_string();
        st.settings_rows[0].value = f64::NAN;
        let (name, json) = st.settings_payload().expect("payload");
        assert_eq!(name, "OBR");
        assert_eq!(json, "{}");
        st.settings_rows[0].key = "we\"ird\\key".to_string();
        st.settings_rows[0].value = 1.5;
        let (_, json) = st.settings_payload().expect("payload");
        assert_eq!(json, "{\"we\\\"ird\\\\key\":1.5}");
        st.settings_rows[0].key = "c1_thresh".to_string();
        st.settings_rows[0].value = 2.0;
        // Commit closes and stays backend-owned (wire queued by the view).
        let mut q = MarketState::default();
        assert!(q.apply(MarketAction::AddIndicator("OBR".to_string())));
        assert!(q.apply(MarketAction::SettingsPopup(true, "OBR".to_string())));
        q.interact(
            "indicator:params:OBR:{\"c1_thresh\":2}",
            MarketAction::ApplyIndicatorSettings(
                "OBR".to_string(),
                "{\"c1_thresh\":2}".to_string(),
            ),
        );
        assert_eq!(
            q.pending_actions,
            vec!["indicator:params:OBR:{\"c1_thresh\":2}".to_string()]
        );
        assert!(!q.settings_open);
        // Unknown indicator: apply fails, no wire queued.
        q.interact(
            "indicator:params:GHOST:{}",
            MarketAction::ApplyIndicatorSettings("GHOST".to_string(), "{}".to_string()),
        );
        assert_eq!(q.pending_actions.len(), 1);
        // RESET drops overrides and re-seeds an empty panel.
        assert!(q.apply(MarketAction::SettingsPopup(true, "OBR".to_string())));
        assert!(q.apply(MarketAction::ResetIndicatorSettings("OBR".to_string())));
        assert!(q.settings_rows.is_empty());
    }

    #[test]
    fn plot_series_and_trade_markers() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        // Use indices inside the anchored visible window (first > 0).
        let first = st.first as usize;
        st.plot_series = vec![PlotSeries {
            owner: "SMA".to_string(),
            title: "SMA20".to_string(),
            points: vec![(first, 110.0), (first + 1, 111.0), (first + 5, 120.0)],
            extend: String::new(),
            cap: -1,
        }];
        st.trade_markers = vec![TradeMarker {
            side: "LONG".to_string(),
            entry_price: 110.0,
            exit_price: 120.0,
            winning: true,
            entry_pos: first as i32,
            exit_pos: (first + 5) as i32,
            entry_covered: false,
            exit_covered: false,
            exit_reason: "SIGNAL".to_string(),
        }];
        let v = project(&st);
        assert!(!v.plot_segments.is_empty());
        // Universal markers are hollow pink block arrows with `@price`
        // only; long exit SELL is a down arrow. No connection segments.
        let buy = v.markers.iter().find(|m| m.kind == 8).unwrap();
        assert!(buy.trade_label && buy.pill == 2 && buy.color == ARROW_BUY);
        assert_eq!(buy.label_verb, "BUY");
        assert!(buy.label_price.starts_with('@') && buy.label_price.contains("110"));
        assert_eq!(buy.label, buy.label_price);
        let exit = v.markers.iter().find(|m| m.kind == 9).unwrap();
        assert_eq!((exit.color, exit.pill), (ARROW_SELL, 1));
        assert_eq!(exit.label_verb, "SELL");
        assert!(exit.label_price.starts_with('@') && exit.label_price.contains("120"));
        assert_eq!(exit.label_pnl, "+10.00");
        assert!(v.plot_segments.iter().all(|s| s.series != -1));
        // Hidden owner (eye off) drops the series (trade labels stay).
        st.indicators = vec![IndicatorEntry {
            id: String::new(),
            name: "SMA".to_string(),
            visible: false,
            order: 0,
            available: true,
            error: String::new(),
        }];
        let v = project(&st);
        assert!(v.plot_segments.iter().all(|s| s.series != 0));
        assert!(v.markers.iter().any(|m| m.kind == 8));
    }

    #[test]
    fn covered_bars_suppress_signal_markers_without_connection_line() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as usize;
        st.trade_markers = vec![TradeMarker {
            side: "LONG".to_string(),
            entry_price: 110.0,
            exit_price: 100.0,
            winning: false,
            entry_pos: first as i32,
            exit_pos: (first + 5) as i32,
            entry_covered: true,
            exit_covered: false,
            exit_reason: "SIGNAL".to_string(),
        }];
        // Strategy owns the entry bar: entry triangle suppressed, exit stays.
        let v = project(&st);
        let labels: Vec<&str> = v.markers.iter().map(|m| m.label.as_str()).collect();
        assert!(!labels.iter().any(|l| l.starts_with("BUY")));
        // Reference design: no entry->exit connection line is emitted.
        assert!(v.plot_segments.is_empty());
        // Losing long exit SELL is a pink down arrow above the wick; the
        // reason/P&L remain in marker data (hover), not permanent text.
        let sell = v.markers.iter().find(|m| m.kind == 9).unwrap();
        assert_eq!((sell.kind, sell.color, sell.pill), (9, ARROW_SELL, 1));
        assert!(sell.trade_label);
        assert_eq!(sell.label_verb, "SELL");
        assert!(sell.label_price.starts_with('@') && sell.label_price.contains("100"));
        assert_eq!(sell.label_pnl, "-10.00");
        assert_eq!(sell.pnl_tone, 3);
    }

    #[test]
    fn sparse_extend_series_draw_rays_not_diagonals() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as usize;
        st.plot_series = vec![PlotSeries {
            owner: "OBR".to_string(),
            title: "REF HIGH".to_string(),
            points: vec![(first, 120.0), (first + 20, 121.0)],
            extend: "session".to_string(),
            cap: -1,
        }];
        let v = project(&st);
        // Ray: horizontal segments at the plotted price (no diagonal drift).
        assert!(!v.plot_segments.is_empty());
        for seg in &v.plot_segments {
            assert!((seg.y1 - seg.y2).abs() < 1e-6);
        }
    }

    #[test]
    fn strategy_markers_map_kinds_and_eod_pills() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as usize;
        st.strategy_markers = vec![
            StrategyMarker {
                bar: first as i32,
                price: 110.0,
                kind: "UP_ARROW".to_string(),
                text: "BUY 110.00".to_string(),
                layer: 60,
                order: 0,
                semantic: String::new(),
            },
            StrategyMarker {
                bar: (first + 5) as i32,
                price: 115.0,
                kind: "TRIANGLE_BLUE".to_string(),
                text: "EOD 115.00 +5.00".to_string(),
                layer: 60,
                order: 1,
                semantic: String::new(),
            },
            StrategyMarker {
                bar: (first + 8) as i32,
                price: 112.0,
                kind: "CIRCLE_X".to_string(),
                text: String::new(),
                layer: 60,
                order: 2,
                semantic: String::new(),
            },
        ];
        let v = project(&st);
        assert_eq!(v.markers.len(), 3);
        let eod = v.markers.iter().find(|m| m.label_verb == "E").unwrap();
        // TRIANGLE_BLUE EOD becomes the shared hollow-blue diamond group
        // below the low wick: `@price` line + day-P&L line as data.
        assert_eq!((eod.kind, eod.color), (EOD_GLYPH, TRADE_EOD));
        assert_eq!(eod.pill, 2);
        assert!(eod.trade_label && !eod.pill_solid);
        assert!(eod.label_price.starts_with('@') && eod.label_price.contains("115"));
        assert_eq!(eod.label_pnl, "+₹5.00");
        assert_eq!(eod.pnl_tone, 2);
        let buy = v.markers.iter().find(|m| m.label_verb == "BUY").unwrap();
        assert!(buy.trade_label && buy.color == ARROW_BUY && buy.pill == 2);
        assert!(buy.label_price.starts_with('@') && buy.label_price.contains("110"));
        let glyph_only = v.markers.iter().find(|m| m.kind == 4).unwrap();
        assert_eq!(glyph_only.pill, 0);
    }

    #[test]
    fn semantic_resolution_drives_universal_marker_presentation() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as i32;
        let buy_price = 101.0 + first as f64;
        let sl_price = 101.0 + (first + 5) as f64;
        let nt_price = 101.0 + (first + 8) as f64;
        st.strategy_markers = vec![
            // Producer glyph kind is irrelevant once semantics exist.
            StrategyMarker {
                bar: first,
                price: buy_price,
                kind: "DIAMOND".to_string(),
                text: String::new(),
                layer: 60,
                order: 0,
                semantic: "entry_buy".to_string(),
            },
            StrategyMarker {
                bar: first + 5,
                price: sl_price,
                kind: "DIAMOND".to_string(),
                text: format!("SL {sl_price:.2} -1.25"),
                layer: 60,
                order: 1,
                semantic: "exit_sl".to_string(),
            },
            StrategyMarker {
                bar: first + 8,
                price: nt_price,
                kind: "CIRCLE_X".to_string(),
                text: String::new(),
                layer: 60,
                order: 2,
                semantic: "invalidation".to_string(),
            },
        ];
        let v = project(&st);
        let buy = v.markers.iter().find(|m| m.label_verb == "BUY").unwrap();
        assert_eq!((buy.kind, buy.color, buy.pill), (8, ARROW_BUY, 2));
        assert!(buy.label.starts_with('@'));
        let sl = v.markers.iter().find(|m| m.label_verb == "SL").unwrap();
        // DIAMOND (below placement) SL exit resolves to an up pink arrow.
        assert_eq!((sl.kind, sl.color, sl.pill), (8, ARROW_BUY, 2));
        assert_eq!((sl.label_pnl.as_str(), sl.pnl_tone), ("-1.25", 3));
        let nt = v.markers.iter().find(|m| m.kind == 10).unwrap();
        // NT is glyph-only: no price tag, verb text or connector (`pill`
        // carries the label in this renderer; 0 = none ever drawn).
        assert_eq!((nt.color, nt.pill), (TRADE_NT, 0));
        assert!(nt.label.is_empty() && nt.label_price.is_empty() && nt.label_verb.is_empty());
    }

    #[test]
    fn exit_sl_circle_x_paints_bright_pink_glyph_only() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as i32;
        let sl_price = 101.0 + (first + 5) as f64;
        st.strategy_markers = vec![StrategyMarker {
            bar: first + 5,
            price: sl_price,
            kind: "CIRCLE_X".to_string(),
            text: String::new(),
            layer: 60,
            order: 0,
            semantic: "exit_sl".to_string(),
        }];
        let v = project(&st);
        let sl = v.markers.iter().find(|m| m.kind == 10).unwrap();
        // Actual SL hit: same hollow circled-cross as NT, bright-pink ink,
        // glyph-only (no price tag, verb text or connector).
        assert_eq!((sl.color, sl.pill), (TRADE_SL, 0));
        assert!(sl.label.is_empty() && sl.label_price.is_empty() && sl.label_verb.is_empty());
    }

    #[test]
    fn live_levels_and_performance_project_from_snapshot_json() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        st.selected_symbol = "TEST".to_string();
        st.timeframe = "15m".to_string();
        let payload = serde_json::json!({
            "status": "ready",
            "live_positions": [
                {"symbol": "NSE:TEST-EQ", "quantity": -21, "avg_price": 150.0},
                {"symbol": "NSE:OTHER-EQ", "quantity": 5, "avg_price": 99.0}
            ],
            "live_protectives": [
                {"symbol": "NSE:TEST-EQ", "quantity": 21, "trigger_price": 155.0,
                 "state": "WORKING", "confirmed": true}
            ],
            "live_orders": [
                {"order_id": "O2", "symbol": "NSE:TEST-EQ", "side": "SELL",
                 "order_type": "STOP_MARKET", "quantity": 10, "price": 145.0,
                 "state": "OPEN"},
                {"order_id": "O2", "symbol": "NSE:TEST-EQ", "side": "SELL",
                 "order_type": "STOP_MARKET", "quantity": 10, "price": 145.0,
                 "state": "OPEN"},
                {"order_id": "O9", "symbol": "NSE:OTHER-EQ", "side": "BUY",
                 "order_type": "LIMIT", "quantity": 7, "price": 100.0,
                 "state": "OPEN"}
            ],
            "strategy_performance": {
                "name": "OBR C1C4", "direction": "SELL", "profit": 1.6,
                "loss": -5.0, "wins": 6, "losses": 14, "win_pct": 30.0,
                "profit_factor": 0.32, "expectancy": -0.17,
                "current_losing_streak": 0, "max_losing_streak": 6,
                "days": 72, "no_trade_days": 40, "total_tested_days": 2108,
                "closed_trades": 20, "status": "OK"
            }
        });
        apply_snapshot_json(&mut st, &payload);
        let v = project(&st);
        // Entry + confirmed SL only for the SELECTED symbol.
        assert_eq!(
            v.position_levels.len(),
            2,
            "pos={:?} sel={:?} has_data={} entries={:?}",
            st.live_positions,
            st.selected_symbol,
            v.has_data,
            v.position_levels
        );
        assert_eq!(v.position_levels[0].tone, 0);
        assert!(v.position_levels[0].label.starts_with("ENTRY | 21 Qty"));
        assert_eq!(v.position_levels[1].tone, 1);
        assert!(v.position_levels[1].label.starts_with("SL | 21 Qty"));
        // Duplicate order id collapses to one line; other symbols excluded.
        assert_eq!(v.pending_levels.len(), 1);
        assert_eq!(v.pending_levels[0].tone, 2);
        assert!(v.pending_levels[0].dotted);
        // Historical backtest table: units are points (footer), never LIVE.
        assert!(v.performance.visible);
        assert_eq!(v.performance.title, "OBR C1C4");
        assert_eq!(v.performance.direction, "SELL");
        assert_eq!(v.performance.rows.len(), 8);
        assert_eq!(v.performance.rows[0].value, "+1.60");
        assert_eq!(v.performance.rows[0].tone, 1);
        assert_eq!(v.performance.rows[1].value, "-5.00");
        assert_eq!(v.performance.rows[1].tone, 2);
        assert_eq!(v.performance.rows[2].value, "6 / 14");
        assert_eq!(v.performance.rows[3].value, "30%");
        assert_eq!(v.performance.rows[4].value, "0.32");
        assert_eq!(v.performance.rows[5].value, "-0.17");
        assert_eq!(v.performance.rows[6].value, "0");
        assert_eq!(v.performance.rows[7].value, "6");
        assert_eq!(v.performance.footer, "72 Days · 40 NT · pts");
        assert_eq!(v.performance.total_tested_days, "2,108");
    }

    #[test]
    fn live_lines_clear_on_a_full_snapshot_without_live_rows() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "selected_symbol": "TEST",
                "live_positions": [{"symbol": "TEST", "quantity": 21, "avg_price": 120.0}],
                "live_orders": [{"order_id": "O1", "symbol": "TEST", "side": "SELL",
                    "order_type": "STOP_MARKET", "quantity": 10, "price": 118.0,
                    "state": "OPEN"}],
                "strategy_performance": {"name": "OBR C1C4", "direction": "SELL"}
            }),
        );
        assert_eq!(st.live_positions.len(), 1);
        assert!(st.performance.is_some());
        // A viewport (pan/zoom) reply carries an empty performance object but
        // no bars: it must NOT wipe the authoritative table.
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({"strategy_performance": {}, "plots_unchanged": false}),
        );
        assert!(
            st.performance.is_some(),
            "pan/zoom keeps the backtest table"
        );
        // A later full snapshot with no LIVE rows / no performance clears the
        // stale lines and table instead of keeping them forever.
        apply_snapshot_json(&mut st, &serde_json::json!({"bars": []}));
        assert!(st.live_positions.is_empty());
        assert!(st.live_protectives.is_empty());
        assert!(st.live_orders.is_empty());
        assert!(st.performance.is_none());
    }

    #[test]
    fn reference_rays_are_unfilled_thin_hairlines_without_axis_tags() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as i32;
        st.strategy_rays = vec![
            StrategyRay {
                start: first,
                price: 150.0,
                cap: 10,
                layer: 30,
                order: 0,
                semantic: "reference_high".to_string(),
            },
            StrategyRay {
                start: first,
                price: 120.0,
                cap: 10,
                layer: 30,
                order: 1,
                semantic: "reference_low".to_string(),
            },
        ];
        let v = project(&st);
        let hi = v
            .plot_segments
            .iter()
            .find(|s| s.color == REF_HIGH)
            .expect("REF HIGH hairline");
        let lo = v
            .plot_segments
            .iter()
            .find(|s| s.color == REF_LOW)
            .expect("REF LOW hairline");
        assert!(hi.thin && lo.thin);
        assert!(hi.y1 == hi.y2 && lo.y1 == lo.y2, "horizontal, unfilled");
        assert!(v.ray_levels.is_empty(), "no reference price tags");
    }

    #[test]
    fn short_entry_sell_above_and_eod_exit_below_reference_geometry() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as usize;
        st.trade_markers = vec![TradeMarker {
            side: "SHORT".to_string(),
            entry_price: 148.36,
            exit_price: 148.11,
            winning: true,
            entry_pos: first as i32,
            exit_pos: (first + 5) as i32,
            entry_covered: false,
            exit_covered: false,
            exit_reason: "EOD".to_string(),
        }];
        let v = project(&st);
        let sell = v.markers.iter().find(|m| m.kind == 9).unwrap();
        // Universal SELL entry: solid down arrow above the candle with
        // `@price`; the EOD cover exit is the hollow-blue diamond below.
        assert_eq!((sell.kind, sell.color, sell.pill), (9, ARROW_SELL, 1));
        assert_eq!(sell.label_verb, "SELL");
        assert!(sell.label_price.starts_with('@') && sell.label_price.contains("148"));
        let eod = v.markers.iter().find(|m| m.label_verb == "E").unwrap();
        assert_eq!((eod.kind, eod.color, eod.pill), (EOD_GLYPH, TRADE_EOD, 2));
        assert!(eod.label_price.starts_with('@') && eod.label_price.contains("148"));
        assert_eq!(eod.label_pnl, "+₹0.25");
        assert_eq!(eod.pnl_tone, 2);
        assert!(v.plot_segments.iter().all(|s| s.series != -1));
    }

    #[test]
    fn exit_reasons_keep_reference_verbs_and_tones() {
        for (reason, verb, color) in [
            ("SL", "SL", TRADE_SELL),
            ("TARGET", "TP", TRADE_BUY),
            ("TP", "TP", TRADE_BUY),
            ("TIME", "E", TRADE_EOD),
        ] {
            let (v, c) = exit_verb_color(reason, true, Some(-1.0), false);
            assert_eq!((v.as_str(), c), (verb, color), "reason {reason}");
        }
        let (v, c) = exit_verb_color("SIGNAL", false, Some(2.0), true);
        assert_eq!((v.as_str(), c), ("COVER", TRADE_BUY));
    }

    #[test]
    fn split_trade_text_borrows_fallback_price_for_lone_verbs() {
        let (verb, price, pnl, tone) = split_trade_text("SELL", 48.36);
        assert_eq!(
            (verb.as_str(), price.as_str(), pnl.as_str(), tone),
            ("SELL", "48.36", "", 0)
        );
        let (verb, price, pnl, tone) = split_trade_text("EOD 48.11 +0.25", 0.0);
        assert_eq!(
            (verb.as_str(), price.as_str(), pnl.as_str(), tone),
            ("EOD", "48.11", "+0.25", 2)
        );
        let (_, _, pnl, tone) = split_trade_text("SL 100.00 -3.50", 0.0);
        assert_eq!((pnl.as_str(), tone), ("-3.50", 3));
    }

    #[test]
    fn block_arrows_anchor_at_candle_wicks_not_execution_price() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as i32;
        let close = st.bars[first as usize].close;
        let close2 = st.bars[(first + 5) as usize].close;
        st.strategy_markers = vec![
            StrategyMarker {
                bar: first,
                price: close,
                kind: "UP_ARROW".to_string(),
                text: String::new(),
                layer: 60,
                order: 0,
                semantic: "entry_buy".to_string(),
            },
            StrategyMarker {
                bar: first + 5,
                price: close2,
                kind: "DOWN_ARROW".to_string(),
                text: String::new(),
                layer: 60,
                order: 1,
                semantic: "entry_sell".to_string(),
            },
        ];
        let v = project(&st);
        let up = v.markers.iter().find(|m| m.kind == 8).unwrap();
        let down = v.markers.iter().find(|m| m.kind == 9).unwrap();
        let candle_up = v
            .candles
            .iter()
            .find(|c| (c.x - up.x).abs() < 1e-6)
            .unwrap();
        let candle_down = v
            .candles
            .iter()
            .find(|c| (c.x - down.x).abs() < 1e-6)
            .unwrap();
        // Visual anchor is the wick extreme; execution price stays in data.
        assert!(
            (up.y - candle_up.low).abs() < 1e-6,
            "BUY anchors at low wick"
        );
        assert!(
            (down.y - candle_down.high).abs() < 1e-6,
            "SELL anchors at high wick"
        );
        assert!(up.label_price.starts_with('@'));
        assert!(down.label_price.starts_with('@'));
    }

    #[test]
    fn at_price_formatting_respects_precision() {
        assert_eq!(fmt_at_price(1223.0, 0), "@1223");
        assert_eq!(fmt_at_price(48.36, 2), "@48.36");
        assert_eq!(fmt_at_price(2746.5, 2), "@2746.50");
        assert_eq!(fmt_at_price(f64::NAN, 2), "");
    }

    #[test]
    fn vikran_single_sell_per_event_and_refresh_never_duplicates() {
        // Regression (VIKRAN 30m screenshot): one executed SELL drawn
        // twice (`@53.31` + `@53.31`, stray SELL/E/P&L segments). Data
        // side is proven single-row per event (bus dedups by event_id);
        // the duplicate was the renderer drawing block-arrow AND elbow
        // label for kinds 8/9. Two distinct fills at the same candle and
        // price must BOTH survive (never dedupe by price), and applying
        // the same snapshot again (refresh / stock switch back) must
        // not accumulate labels.
        let mut st = MarketState::default();
        st.set_bars("VIKRAN", "30m", "NSE", bars(160));
        let first = st.first as i32;
        let bar = first + 10;
        let sell_price = st.bars[bar as usize].high;
        let exit_bar = bar + 20;
        let exit_price = st.bars[exit_bar as usize].low;
        let snap = serde_json::json!({
            "selected_symbol": "VIKRAN", "timeframe": "30m", "exchange": "NSE",
            "status": "ready",
            "bars": bars_json(160),
            "strategy_markers": [
                {"bar": bar, "price": sell_price, "kind": "DOWN_ARROW",
                 "text": format!("SELL {sell_price:.2}"), "layer": 60, "order": 1,
                 "semantic_style": "entry_sell", "event_id": "VIKRAN:sell_a"},
                {"bar": bar, "price": sell_price, "kind": "DOWN_ARROW",
                 "text": format!("SELL {sell_price:.2}"), "layer": 60, "order": 1,
                 "semantic_style": "entry_sell", "event_id": "VIKRAN:sell_b"},
                {"bar": exit_bar, "price": exit_price, "kind": "TRIANGLE_BLUE",
                 "text": format!("EOD {exit_price:.2} +0.25"), "layer": 60, "order": 3,
                 "semantic_style": "exit_eod", "event_id": "VIKRAN:eod"},
            ],
            "strategy_rays": [],
        });
        let count_arrows = |st: &MarketState| {
            let v = project(st);
            let sells: Vec<(String, String, String)> = v
                .markers
                .iter()
                .filter(|m| m.kind == 9)
                .map(|m| (m.label.clone(), m.label_price.clone(), m.label_verb.clone()))
                .collect();
            let eod_pnl: Vec<String> = v
                .markers
                .iter()
                .filter(|m| m.label_verb == "E")
                .map(|m| m.label_pnl.clone())
                .collect();
            (sells, eod_pnl)
        };
        apply_snapshot_json(&mut st, &snap);
        let (sells1, eod1) = count_arrows(&st);
        assert_eq!(
            sells1.len(),
            2,
            "both same-candle fills survive: {sells1:?}"
        );
        for (label, label_price, verb) in &sells1 {
            assert_eq!(label, label_price, "one @price label per arrow");
            assert!(label.starts_with('@'));
            assert_eq!(verb, "SELL", "reason kept in data, not drawn");
        }
        assert_eq!(eod1.len(), 1);
        assert_eq!(eod1[0], "+₹0.25", "day P&L preserved for trade details");
        // Refresh: same snapshot again must not accumulate duplicates.
        apply_snapshot_json(&mut st, &snap);
        let (sells2, eod2) = count_arrows(&st);
        assert_eq!(sells2.len(), 2, "refresh must not re-add labels");
        assert_eq!(eod2.len(), 1);
    }

    #[test]
    fn colliding_trade_labels_shift_in_tiers_instead_of_dropping() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as usize;
        // Two exits anchored on the same bar/price: identical footprints.
        let mk = |reason: &str| TradeMarker {
            side: "LONG".to_string(),
            entry_price: 110.0,
            exit_price: 120.0,
            winning: true,
            entry_pos: first as i32,
            exit_pos: (first + 5) as i32,
            entry_covered: true,
            exit_covered: false,
            exit_reason: reason.to_string(),
        };
        // Two identical-footprint TARGET exits (EOD now diamonds below the
        // low, so it no longer collides with the above-candle TARGET label).
        st.trade_markers = vec![mk("TARGET"), mk("TARGET")];
        let v = project(&st);
        let exits: Vec<&MarkerGlyph> = v
            .markers
            .iter()
            .filter(|m| m.kind == 9 && !m.label.is_empty())
            .collect();
        assert_eq!(
            exits.len(),
            2,
            "both labels stay visible: {:?}",
            v.markers.iter().map(|m| &m.label).collect::<Vec<_>>()
        );
        let offsets: Vec<f32> = exits.iter().map(|m| m.label_off).collect();
        assert!(
            offsets.contains(&20.0),
            "second label shifts one tier: {offsets:?}"
        );
    }

    #[test]
    fn eod_strategy_marker_renders_diamond_below_low_with_price_and_day_pnl() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", two_day_bars());
        st.first = 0.0;
        st.count = 26;
        let exit_bar: i32 = 12;
        let low = st.bars[exit_bar as usize].low;
        st.strategy_markers = vec![
            strat_marker(8, 99.0, "DIAMOND", "SL 99.00 -1.25", "exit_sl"),
            strat_marker(
                exit_bar,
                low - 3.0,
                "TRIANGLE_BLUE",
                "EOD 155.88 -0.67",
                "exit_eod",
            ),
            // Plain glyph at the same bar/low: position reference.
            strat_marker(exit_bar, low, "CIRCLE_X", "", ""),
        ];
        let v = project(&st);
        let eods: Vec<_> = v.markers.iter().filter(|m| m.kind == EOD_GLYPH).collect();
        assert_eq!(eods.len(), 1, "exactly one EOD diamond for the exit");
        let eod = eods[0];
        assert_eq!((eod.color, eod.pill), (TRADE_EOD, 2));
        assert_eq!(eod.label_verb, "E");
        assert_eq!(eod.label_price, "@155.88");
        // No overlay fills: strategy texts sum to the day total (-1.25-0.67).
        assert_eq!(eod.label_pnl, "−₹1.92");
        assert_eq!(eod.pnl_tone, 3);
        assert!(
            !eod.label.contains("EOD"),
            "no EOD text on the glyph: {}",
            eod.label
        );
        let plain = v.markers.iter().find(|m| m.kind == 4).unwrap();
        assert_eq!(
            (eod.x, eod.y),
            (plain.x, plain.y),
            "diamond anchors at the exit candle low"
        );
        assert!(
            v.markers.iter().any(|m| m.label_verb == "SL"),
            "SL arrow unchanged"
        );
        assert!(
            !v.markers
                .iter()
                .any(|m| m.label_verb == "E" && m.kind != EOD_GLYPH),
            "no second arrow for the same EOD exit"
        );
        // Zero day P&L renders the grey ₹0.00 form (tone 0).
        st.strategy_markers = vec![strat_marker(
            25,
            198.0,
            "TRIANGLE_BLUE",
            "EOD 201.00 +0.00",
            "exit_eod",
        )];
        let v = project(&st);
        let eod = v.markers.iter().find(|m| m.kind == EOD_GLYPH).unwrap();
        assert_eq!(eod.label_pnl, "₹0.00");
        assert_eq!(eod.pnl_tone, 0);
    }

    #[test]
    fn eod_day_pnl_prefers_real_fills_and_aggregates_same_day_exits() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", two_day_bars());
        st.first = 0.0;
        st.count = 26;
        let mk_trade =
            |entry_pos: i32, exit_pos: i32, entry: f64, exit: f64, reason: &str, covered: bool| {
                TradeMarker {
                    side: "LONG".to_string(),
                    entry_price: entry,
                    exit_price: exit,
                    winning: exit >= entry,
                    entry_pos,
                    exit_pos,
                    entry_covered: covered,
                    exit_covered: covered,
                    exit_reason: reason.to_string(),
                }
            };
        // Day0 fills: +3.00 (TARGET) and -4.67 (EOD) -> day total -1.67.
        st.trade_markers = vec![
            mk_trade(2, 10, 100.0, 103.0, "TARGET", false),
            mk_trade(4, 12, 106.0, 101.33, "EOD", true),
        ];
        // Strategy text claims +9.99, but the covered EOD fill is the
        // authority for both the glyph owner and the day P&L.
        st.strategy_markers = vec![strat_marker(
            12,
            101.33,
            "TRIANGLE_BLUE",
            "EOD 101.33 +9.99",
            "exit_eod",
        )];
        let v = project(&st);
        let eods: Vec<_> = v.markers.iter().filter(|m| m.kind == EOD_GLYPH).collect();
        assert_eq!(eods.len(), 1);
        assert_eq!(eods[0].label_price, "@101.33");
        assert_eq!(eods[0].label_pnl, "−₹1.67");
        assert_eq!(eods[0].pnl_tone, 3);
        assert!(
            v.markers.iter().any(|m| m.label_verb == "TP"),
            "TARGET arrow unchanged"
        );
        // Focused detail on the EOD fill renders the same diamond group.
        st.strategy_markers = vec![];
        st.focused_trade = Some(1);
        st.focused = Some(FocusedTrade {
            side: "LONG".to_string(),
            entry_pos: 4,
            exit_pos: 12,
            entry_price: 106.0,
            exit_price: 101.33,
            winning: false,
        });
        let v = project(&st);
        let eods: Vec<_> = v.markers.iter().filter(|m| m.kind == EOD_GLYPH).collect();
        assert_eq!(eods.len(), 1);
        assert!(eods[0].focused);
        assert_eq!(eods[0].label_pnl, "−₹1.67");
    }

    #[test]
    fn eod_diamond_collision_shifts_one_group_a_tier() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(100));
        let first = st.first as i32;
        let bar = first + 5;
        st.strategy_markers = vec![
            strat_marker(bar, 108.0, "TRIANGLE_BLUE", "EOD 108.00 +1.00", "exit_eod"),
            strat_marker(bar, 108.5, "TRIANGLE_BLUE", "EOD 108.50 +2.00", "exit_eod"),
        ];
        let v = project(&st);
        let eods: Vec<_> = v.markers.iter().filter(|m| m.kind == EOD_GLYPH).collect();
        assert_eq!(eods.len(), 2, "both EOD groups stay visible");
        let offsets: Vec<f32> = eods.iter().map(|m| m.label_off).collect();
        assert!(
            offsets.contains(&0.0) && offsets.contains(&20.0),
            "tiers: {offsets:?}"
        );
        assert!(
            eods.iter().all(|m| m.label_pnl == "+₹3.00"),
            "both show the day total"
        );
    }

    #[test]
    fn no_trade_completed_zero_trade_day_renders_one_golden_cross_below_last_candle() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", two_day_bars());
        // Pin the viewport to all 26 bars so bar indices below are absolute.
        st.first = 0.0;
        st.count = 26;
        let first = st.first as i32;
        let day0_last = first + 12;
        let low = st.bars[day0_last as usize].low;
        st.strategy_markers = vec![
            // Producer NO TRADE at day0's final bar (visual price below low).
            strat_marker(day0_last, low - 5.0, "CIRCLE_X", "NO TRADE", "no_trade"),
            // Plain CIRCLE_X at the same bar/low: x/y reference for the glyph.
            strat_marker(day0_last, low, "CIRCLE_X", "", ""),
            // Intraday invalidation keeps its own event bar/price (kind 10).
            strat_marker(first + 4, 102.0, "CIRCLE_X", "", "invalidation"),
        ];
        let v = project(&st);
        let marks: Vec<_> = v
            .markers
            .iter()
            .filter(|m| m.kind == NO_TRADE_GLYPH)
            .collect();
        assert_eq!(marks.len(), 1, "one NO TRADE glyph for the zero-trade day");
        let glyph = marks[0];
        assert_eq!((glyph.color, glyph.pill), (TRADE_NT, 0));
        assert!(
            glyph.label.is_empty() && glyph.label_price.is_empty() && glyph.label_verb.is_empty(),
            "no text/price tag on the glyph"
        );
        assert!(!v.markers.iter().any(|m| m.label == "NO TRADE"));
        let plain = v.markers.iter().find(|m| m.kind == 4).unwrap();
        assert_eq!(
            (glyph.x, glyph.y),
            (plain.x, plain.y),
            "glyph sits on the day's last candle (screen offsets below its low)"
        );
        let inv = v.markers.iter().find(|m| m.kind == 10).unwrap();
        assert_eq!((inv.color, inv.pill), (TRADE_NT, 0));
        assert_ne!(inv.x, glyph.x, "invalidation keeps its own bar");
    }

    #[test]
    fn no_trade_marker_suppressed_on_traded_day() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", two_day_bars());
        // Pin the viewport to all 26 bars so bar indices below are absolute.
        st.first = 0.0;
        st.count = 26;
        let first = st.first as i32;
        // Day0: entry activity same day. Day1: a real fill (trade marker).
        st.strategy_markers = vec![
            strat_marker(first + 12, 98.0, "CIRCLE_X", "NO TRADE", "no_trade"),
            strat_marker(first + 3, 100.0, "UP_ARROW", "BUY 100.00", "entry_buy"),
            strat_marker(first + 25, 198.0, "CIRCLE_X", "NO TRADE", "no_trade"),
        ];
        st.trade_markers = vec![TradeMarker {
            side: "short".to_string(),
            entry_price: 200.0,
            exit_price: 201.0,
            winning: false,
            entry_pos: first + 20,
            exit_pos: first + 25,
            entry_covered: false,
            exit_covered: false,
            exit_reason: "TIME".to_string(),
        }];
        let v = project(&st);
        assert!(
            !v.markers.iter().any(|m| m.kind == NO_TRADE_GLYPH),
            "any fill/entry that day suppresses its NO TRADE glyph"
        );
    }

    #[test]
    fn no_trade_marker_suppressed_while_trailing_session_runs() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", two_day_bars());
        // Pin the viewport to all 26 bars so bar indices below are absolute.
        st.first = 0.0;
        st.count = 26;
        let first = st.first as i32;
        st.strategy_markers = vec![strat_marker(
            first + 25,
            198.0,
            "CIRCLE_X",
            "NO TRADE",
            "no_trade",
        )];
        st.live_is_active = true;
        let v = project(&st);
        assert!(
            !v.markers.iter().any(|m| m.kind == NO_TRADE_GLYPH),
            "running trailing session is not a completed NO TRADE day"
        );
        st.live_is_active = false;
        st.provisional_bar_time = Some(st.bars.last().unwrap().time.clone());
        let v = project(&st);
        assert!(
            !v.markers.iter().any(|m| m.kind == NO_TRADE_GLYPH),
            "forming (provisional) trailing candle is still incomplete"
        );
        st.provisional_bar_time = None;
        let v = project(&st);
        assert_eq!(
            v.markers
                .iter()
                .filter(|m| m.kind == NO_TRADE_GLYPH)
                .count(),
            1,
            "same marker renders once the session is closed"
        );
    }

    #[test]
    fn no_trade_duplicate_markers_render_once_at_last_candle() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", two_day_bars());
        // Pin the viewport to all 26 bars so bar indices below are absolute.
        st.first = 0.0;
        st.count = 26;
        let first = st.first as i32;
        let day0_last = first + 12;
        let low = st.bars[day0_last as usize].low;
        // Refresh/replay duplicates: same bar twice plus an earlier same-day one.
        st.strategy_markers = vec![
            strat_marker(first + 5, 98.0, "CIRCLE_X", "NO TRADE", "no_trade"),
            strat_marker(day0_last, low - 5.0, "CIRCLE_X", "NO TRADE", "no_trade"),
            strat_marker(day0_last, low - 5.0, "CIRCLE_X", "NO TRADE", "no_trade"),
            strat_marker(day0_last, low, "CIRCLE_X", "", ""),
        ];
        let v = project(&st);
        let marks: Vec<_> = v
            .markers
            .iter()
            .filter(|m| m.kind == NO_TRADE_GLYPH)
            .collect();
        assert_eq!(marks.len(), 1, "duplicate NO TRADE markers collapse to one");
        let plain = v.markers.iter().find(|m| m.kind == 4).unwrap();
        assert_eq!(
            (marks[0].x, marks[0].y),
            (plain.x, plain.y),
            "the single glyph anchors at the day's last candle low"
        );
    }

    #[test]
    fn watchlist_panel_switch_sort_filter_watchlists() {
        let mut st = MarketState::default();
        st.symbols = vec![
            WatchEntry {
                symbol: "A".to_string(),
                price: Some(1.0),
                change_pct: Some(0.5),
                trend: vec![1.0, 1.2],
            },
            WatchEntry {
                symbol: "B".to_string(),
                price: None,
                change_pct: None,
                trend: Vec::new(),
            },
        ];
        assert_eq!(st.watchlists[0], ALL_SYMBOLS_WATCHLIST);
        assert!(st.apply(MarketAction::SortDesc));
        let v = project(&st);
        assert_eq!(v.watch_rows[0].symbol, "B");
        assert!(st.apply(MarketAction::AddWatchlist));
        assert!(st.apply(MarketAction::RemoveWatchlist));
        assert_eq!(st.active_watchlist, ALL_SYMBOLS_WATCHLIST);
        assert!(!st.apply(MarketAction::RemoveWatchlist));
        assert!(st.apply(MarketAction::PanelToggle));
        assert!(!st.panel_visible);
        let v = project(&st);
        assert!(!v.panel_visible);
    }

    fn watch_entries(names: &[&str]) -> Vec<WatchEntry> {
        names
            .iter()
            .map(|s| WatchEntry {
                symbol: (*s).to_string(),
                price: Some(1.0),
                change_pct: Some(0.0),
                trend: vec![1.0],
            })
            .collect()
    }

    #[test]
    fn arrow_selection_steps_listed_order_and_clamps_at_ends() {
        let mut st = MarketState::default();
        st.symbols = watch_entries(&["AAA", "ABC", "BBB", "CCC"]);
        st.selected_symbol = "BBB".to_string();
        assert!(st.apply(MarketAction::SelectNextSymbol));
        assert_eq!(st.selected_symbol, "CCC");
        assert!(
            !st.apply(MarketAction::SelectNextSymbol),
            "clamped at last row"
        );
        assert_eq!(st.selected_symbol, "CCC");
        assert!(st.apply(MarketAction::SelectPrevSymbol));
        assert_eq!(st.selected_symbol, "BBB");
        assert!(st.apply(MarketAction::SelectPrevSymbol));
        assert_eq!(st.selected_symbol, "ABC");
        assert!(st.apply(MarketAction::SelectPrevSymbol));
        assert_eq!(st.selected_symbol, "AAA");
        assert!(
            !st.apply(MarketAction::SelectPrevSymbol),
            "clamped at first row"
        );
        assert_eq!(st.selected_symbol, "AAA");
    }

    #[test]
    fn arrow_selection_respects_filter_and_sort() {
        let mut st = MarketState::default();
        st.symbols = watch_entries(&["AAA", "ABC", "BBB", "CCC"]);
        // Filter "B" leaves [ABC, BBB] visible; stepping stays inside it.
        assert!(st.apply(MarketAction::SetFilter("B".to_string())));
        st.selected_symbol = "ABC".to_string();
        assert!(st.apply(MarketAction::SelectNextSymbol));
        assert_eq!(st.selected_symbol, "BBB");
        assert!(!st.apply(MarketAction::SelectNextSymbol));
        // Descending sort reverses the walk direction.
        assert!(st.apply(MarketAction::SetFilter(String::new())));
        assert!(st.apply(MarketAction::SortDesc));
        st.selected_symbol = "BBB".to_string();
        assert!(st.apply(MarketAction::SelectNextSymbol));
        assert_eq!(st.selected_symbol, "ABC");
        assert!(st.apply(MarketAction::SelectPrevSymbol));
        assert_eq!(st.selected_symbol, "BBB");
    }

    #[test]
    fn arrow_selection_when_current_filtered_out_and_empty_list() {
        let mut st = MarketState::default();
        st.symbols = watch_entries(&["AAA", "ABC", "BBB", "CCC"]);
        assert!(st.apply(MarketAction::SetFilter("A".to_string())));
        st.selected_symbol = "CCC".to_string(); // filtered out of [AAA, ABC]
        assert!(st.apply(MarketAction::SelectNextSymbol));
        assert_eq!(
            st.selected_symbol, "AAA",
            "Down lands on the first visible row"
        );
        st.selected_symbol = "CCC".to_string();
        assert!(st.apply(MarketAction::SelectPrevSymbol));
        assert_eq!(
            st.selected_symbol, "ABC",
            "Up lands on the last visible row"
        );

        let mut empty = MarketState::default();
        empty.selected_symbol = "AAA".to_string();
        assert!(!empty.apply(MarketAction::SelectNextSymbol));
        assert!(!empty.apply(MarketAction::SelectPrevSymbol));
        assert_eq!(empty.selected_symbol, "AAA");
    }

    #[test]
    fn arrow_selection_rapid_taps_land_on_latest() {
        let mut st = MarketState::default();
        st.symbols = watch_entries(&["AAA", "ABC", "BBB", "CCC"]);
        st.set_bars("AAA", "15m", "NSE", bars(10));
        st.selected_symbol = "AAA".to_string();
        // Rapid taps apply sequentially; the final tap wins, exactly like
        // rapid mouse clicks through the same selection mutation.
        for action in [
            MarketAction::SelectNextSymbol,
            MarketAction::SelectNextSymbol,
            MarketAction::SelectNextSymbol,
            MarketAction::SelectPrevSymbol,
            MarketAction::SelectNextSymbol,
        ] {
            assert!(st.apply(action));
        }
        assert_eq!(st.selected_symbol, "CCC");
        assert!(st.bars_stale, "selection mutation marks prior bars stale");
    }

    #[test]
    fn watchlist_morning_desk_add_from_search_and_obr_c1c4_dedup_remove() {
        let mut st = MarketState::default();
        let snap = serde_json::json!({
            "symbols": [
                {"symbol": "RELIANCE", "price": 2451.10, "change_pct": 1.24, "trend": [2400.0, 2425.0, 2451.1]},
                {"symbol": "KAYNES", "price": 3124.90, "change_pct": -0.45, "trend": [3150.0, 3130.0, 3124.9]},
                {"symbol": "AVANTIFEED", "price": 1068.90, "change_pct": 0.80, "trend": [1050.0, 1060.0, 1068.9]},
                {"symbol": "KEC", "price": 497.00, "change_pct": 0.15, "trend": [490.0, 495.0, 497.0]},
                {"symbol": "TCS", "price": 3802.55, "change_pct": -0.32, "trend": [3820.0, 3810.0, 3802.55]}
            ],
            "selected_symbol": "RELIANCE",
            "strategy_stocks": [
                {"name": "OBR C1C4", "symbols": ["NSE:KAYNES", "NSE:AVANTIFEED", "NSE:KEC"]}
            ],
            "timeframes": ["15m", "45m"],
            "timeframe": "45m",
            "bars": [{"time": "2026-12-01 09:15:00", "open": 2440.0, "high": 2455.0, "low": 2435.0, "close": 2451.1, "volume": 1000}]
        });
        apply_snapshot_json(&mut st, &snap);
        assert_eq!(st.watchlists, vec![ALL_SYMBOLS_WATCHLIST.to_string()]);
        assert_eq!(st.active_watchlist, ALL_SYMBOLS_WATCHLIST);

        // Open Add Stocks from All Symbols -> create "Morning Desk" -> add 1 stock via Search
        assert!(st.apply(MarketAction::OpenAddStocks));
        assert!(st.add_popup_creating_list);
        assert!(st.apply(MarketAction::CreateAddStocksTarget(
            "Morning Desk".to_string()
        )));
        assert_eq!(st.add_popup_target, "Morning Desk");
        assert!(st.apply(MarketAction::SetAddStocksSearch("rel".to_string())));
        let search_rows = project(&st).add_popup_rows;
        assert_eq!(search_rows.len(), 1);
        assert_eq!(search_rows[0].symbol, "RELIANCE");
        assert!(st.apply(MarketAction::ToggleAddStocksSymbol("RELIANCE".to_string())));
        assert_eq!(project(&st).add_popup_primary_label, "Add 1 stock");
        assert!(st.apply(MarketAction::CommitAddStocks));
        let v = project(&st);
        assert_eq!(v.watchlist_name, "Morning Desk");
        assert_eq!(v.watchlist_feedback, "1 stock added to Morning Desk");
        assert_eq!(v.watch_rows.len(), 1);
        assert_eq!(v.watch_rows[0].symbol, "RELIANCE");
        assert!(!v.watch_rows[0].trend_path.is_empty());

        // Re-open Add Stocks -> From strategy (OBR C1C4) -> Select all (3 stocks)
        assert!(st.apply(MarketAction::OpenAddStocks));
        assert!(st.apply(MarketAction::SetAddStocksMode("strategy".to_string())));
        assert_eq!(st.add_popup_strategy, "OBR C1C4");
        assert!(st.apply(MarketAction::ToggleAddStocksSelectAll));
        assert_eq!(project(&st).add_popup_primary_label, "Add 3 stocks");
        assert!(st.apply(MarketAction::CommitAddStocks));
        let v = project(&st);
        assert_eq!(v.watchlist_feedback, "3 stocks added to Morning Desk");
        assert_eq!(v.watch_rows.len(), 4);

        // Re-open Add Stocks -> OBR C1C4 rows show Already added and cannot be re-added
        assert!(st.apply(MarketAction::OpenAddStocks));
        assert!(st.apply(MarketAction::SetAddStocksMode("strategy".to_string())));
        let strat_rows = project(&st).add_popup_rows;
        assert_eq!(strat_rows.len(), 3);
        assert!(strat_rows.iter().all(|r| r.already_added));
        assert!(!st.apply(MarketAction::ToggleAddStocksSymbol("KAYNES".to_string())));
        assert!(!st.apply(MarketAction::ToggleAddStocksSelectAll));
        assert!(st.apply(MarketAction::CloseAddStocks));

        // Removing a stock from custom list keeps it in All Symbols and OBR C1C4
        assert!(st.apply(MarketAction::RemoveSymbolFromWatchlist(
            "KAYNES".to_string()
        )));
        assert!(!st.is_in_list("Morning Desk", "KAYNES"));
        assert!(st.is_in_list(ALL_SYMBOLS_WATCHLIST, "KAYNES"));
        assert!(st.strategy_stocks[0]
            .symbols
            .contains(&"KAYNES".to_string()));

        // Selection persists across list switch and search clear
        assert!(st.apply(MarketAction::SelectSymbol("AVANTIFEED".to_string())));
        assert!(st.apply(MarketAction::SetFilter("AVAN".to_string())));
        assert!(st.apply(MarketAction::SetFilter(String::new())));
        assert!(st.apply(MarketAction::SelectWatchlist(
            ALL_SYMBOLS_WATCHLIST.to_string()
        )));
        assert_eq!(st.selected_symbol, "AVANTIFEED");
        assert!(
            project(&st)
                .watch_rows
                .iter()
                .find(|r| r.symbol == "AVANTIFEED")
                .unwrap()
                .selected
        );
    }

    #[test]
    fn layout_tiers_follow_design_tokens() {
        assert_eq!(layout_mode(1920.0), MarketLayoutMode::Wide);
        assert_eq!(layout_mode(1179.0), MarketLayoutMode::Medium);
        assert_eq!(layout_mode(819.0), MarketLayoutMode::Narrow);
        let tokens = include_str!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../vayren-shell/ui/palette.slint"
        ));
        assert!(tokens.contains("market-wide: 1180px"));
        assert!(tokens.contains("market-medium: 820px"));
    }

    #[test]
    fn formatting_matches_product_conventions() {
        assert_eq!(fmt_price(2451.10), "2,451.10");
        assert_eq!(fmt_price(f64::NAN), "N/A");
        assert_eq!(fmt_signed_pct(Some(1.236)), "+1.24%");
        assert_eq!(fmt_signed_pct(None), "N/A");
        assert_eq!(fmt_volume(795.0), "795");
        assert_eq!(fmt_volume(5_618.0), "5.62K");
        assert_eq!(fmt_volume(26_842.0), "26.84K");
        assert_eq!(fmt_volume(121_998.0), "122K");
        assert_eq!(fmt_volume(1_037_503.0), "1.04M");
        assert_eq!(fmt_volume(20_000_000.0), "20M");
        assert_eq!(fmt_volume(2_500_000_000.0), "2.5B");
        assert_eq!(normalize_indicator_name("Volume"), "Vol");
        assert_eq!(normalize_indicator_name("volume"), "Vol");
        assert_eq!(normalize_indicator_name("SMA"), "SMA");
    }

    #[test]
    fn count_formatting_never_saturates_into_a_wrong_number() {
        // A saturating `as i64` would render 1e30 as a plausible-looking
        // 19-digit constant. Out-of-range is honest absence, not a wrong count.
        assert_eq!(fmt_int(1e30), "N/A");
        assert_eq!(fmt_int(f64::INFINITY), "N/A");
        assert_eq!(fmt_int(f64::NEG_INFINITY), "N/A");
        assert_eq!(fmt_int(f64::NAN), "N/A");
        // In-range values keep their exact grouping.
        assert_eq!(fmt_int(1_240_500.0), "1,240,500");
        assert_eq!(fmt_int(0.0), "0");
        assert_eq!(fmt_int(-1_240_500.4), "-1,240,500");
        assert_eq!(fmt_int(i64::MAX as f64), "9,223,372,036,854,775,807");
        assert_eq!(fmt_volume(f64::NAN), "N/A");
        assert_eq!(fmt_volume(-950.0), "-950");
    }

    #[test]
    fn money_split_carries_a_hundredth_that_rounds_to_one_hundred() {
        // 1234.999 → 123499.9 hundredths → rounds to 123500 → whole 1235, frac
        // 0. The old trunc()+round() pair produced the impossible ".100".
        assert_eq!(western2(1.999), "2.00");
        assert_eq!(western2(-1.999), "-2.00");
        assert_eq!(western2(0.999), "1.00");
        assert_eq!(western2(1234.5), "1,234.50");
        assert_eq!(western2(0.0), "0.00");
        assert_eq!(western2(f64::NAN), "N/A");
        assert_eq!(western2(f64::INFINITY), "N/A");
        assert_eq!(western2(1e30), "N/A");
        assert!(!western2(9.999).contains(".100"));
    }

    #[test]
    fn round_py_half_to_even_survives_values_outside_i64() {
        // The old `floor as i64` cast SATURATED outside i64, so the parity test
        // read the clamp's parity instead of the value's and picked the wrong
        // neighbour. Decided on the f64 now, so the result is exact.
        assert_eq!(round_py(0.5), 0.0);
        assert_eq!(round_py(1.5), 2.0);
        assert_eq!(round_py(2.5), 2.0);
        assert_eq!(round_py(-0.5), -0.0);
        assert_eq!(round_py(-1.5), -2.0);
        assert_eq!(round_py(2.4), 2.0);
        assert_eq!(round_py(2.6), 3.0);
        // Far outside i64: the value is already integral, so the half case
        // cannot arise; the result must be the value itself, not a clamped one.
        let huge = 1e300;
        assert_eq!(round_py(huge), huge);
        assert!(is_even_f64(round_py(1e300 + 0.5)));
    }

    #[test]
    fn snapshot_feeds_and_interact_queues_only_backend() {
        let mut st = MarketState::default();
        let value: serde_json::Value = serde_json::from_str(
            r#"{"symbols":[{"symbol":"TEST","price":101.5,"change_pct":2.0}],
               "selected_symbol":"TEST","timeframes":["15m","1D"],
               "timeframe":"15m","exchange":"NSE","strategies":["OBR"],
               "bars":[{"time":"2024-01-02T09:15:00","open":100.0,"high":102.0,
               "low":99.0,"close":101.5,"volume":1000.0}],
               "indicators":{"SMA":true},"volume_visible":true}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &value);
        assert_eq!(st.symbols.len(), 1);
        assert_eq!(st.status, MarketStatus::Ready);
        assert!(st.indicators.iter().any(|e| e.name == "SMA" && e.visible));
        assert_eq!(st.strategies, vec!["OBR".to_string()]);
        assert!(st.interact("select:X", MarketAction::SelectSymbol("X".to_string())));
        assert_eq!(st.pending_actions, vec!["select:X".to_string()]);
        assert!(st.interact("filter:y", MarketAction::SetFilter("y".to_string())));
        assert_eq!(st.pending_actions.len(), 1); // filter is view-local
    }

    // ── Golden parity vs the legacy CandleChartWidget ───────────────
    // Bars, widget size and the input sequence are byte-identical to the
    // Python golden probe (`Temp/opencode/parity_legacy.py`): a 1200x700 widget
    // (chart rect 1200x571 → density cap 1200) over a 3000-bar closed-form
    // series. Every expected value below was produced by the REAL legacy widget
    // on the same inputs — drift here means a behavioral parity gap.

    fn golden_bars(n: usize) -> Vec<MarketBar> {
        (0..n)
            .map(|i| {
                let open = 1000.0 + i as f64 * 0.01;
                let close = open + 2.0;
                MarketBar {
                    time: format!("2024-01-02T{:02}:{:02}:00", 9 + i / 60, i % 60),
                    open,
                    high: open.max(close) + 1.0 + (i % 7) as f64,
                    low: open.min(close) - 1.0 - (i % 5) as f64,
                    close,
                    volume: 1000.0 + i as f64,
                }
            })
            .collect()
    }

    const GOLD_CHART_W: usize = 1200;
    const GOLD_CHART_H: usize = 571;

    fn golden_state() -> MarketState {
        let mut st = MarketState::default();
        st.width_cap = GOLD_CHART_W; // legacy max_visible_bars at 1200px width
        st.set_bars("PAR", "15m", "NSE", golden_bars(3000));
        // The golden suite probes legacy 1200px-density geometry
        // ("every expected value below was produced by the REAL legacy
        // widget on the same inputs"). The product default opening window is
        // now `INITIAL_BARS` (smaller — see `initial_window_matches_legacy_anchor`
        // and the new-behavior tests), so pin the legacy density explicitly:
        // `set_bars` uses INITIAL_BARS, which has since changed.
        st.count = GOLD_CHART_W;
        st.first = st.anchor_first(3000, GOLD_CHART_W) as f64;
        st
    }

    /// legacy `_price_from_y` fraction for a pointer pixel: the chart rect spans
    /// y 0..=570 (height 571), so fraction = (bottom - py) / (bottom - top).
    fn gold_price_frac(py: f64) -> f64 {
        (GOLD_CHART_H as f64 - 1.0 - py) / (GOLD_CHART_H as f64 - 1.0)
    }

    /// legacy `_zoom_price_at` fraction: divides by the rect height (571), not
    /// bottom-top — the legacy's own convention, mirrored exactly.
    fn gold_zoom_frac(py: f64) -> f64 {
        (GOLD_CHART_H as f64 - 1.0 - py) / GOLD_CHART_H as f64
    }

    #[test]
    fn golden_initial_window_matches_golden() {
        let st = golden_state();
        // legacy: first 1980, logical count 1200 (visible 1020 — clamped by the
        // data end), follow-latest on, price span over the visible window.
        assert_eq!(st.first, 1980.0);
        assert_eq!(st.count, 1200);
        assert_eq!(st.visible_window().len(), 1020);
        assert!(st.follow_latest);
        let (lo, hi) = st.price_range();
        assert!((lo - 1013.6345).abs() < 5e-4);
        assert!((hi - 1040.1555).abs() < 5e-4);
    }

    #[test]
    fn golden_crosshair_snap_matches_golden() {
        let mut st = golden_state();
        // legacy pointer (600, 300): fraction 0.5; snap lands on bar 2580 and
        // the price tracks the pointer y (legacy _price_from_y fraction).
        let fy = 1.0 - gold_price_frac(300.0);
        assert!(st.apply(MarketAction::HoverMoved(0.5, fy as f32)));
        let hover = st.hover.expect("hover snapped");
        assert_eq!(hover.index, 2580);
        assert!(
            (hover.price - 1026.197079).abs() < 5e-4,
            "price {}",
            hover.price
        );
        let v = project(&st);
        let bar = &st.bars[hover.index];
        assert_eq!(v.hover_volume, fmt_int(bar.volume));
        assert_eq!(
            v.hover_time,
            format_crosshair_time(&bar.time, &st.timeframe)
        );
        assert!(v.header_ohlc.contains(&fmt_price(bar.open)));
    }

    #[test]
    fn golden_zoom_pan_reset_match_golden() {
        let mut st = golden_state();
        // Zoom-in x3 at fx=0.5 (inverted wheel: steps=-1): already at the
        // density cap, nothing changes (zoom-in cannot over-compress) — the
        // clamped no-ops report false so the screen skips the rebuild.
        for _ in 0..3 {
            assert!(!st.apply(MarketAction::WheelZoom(0.5, 1.0)));
        }
        assert_eq!((st.first, st.count), (1980.0, 1200));
        assert!(st.follow_latest);
        // Horizontal pan +300px x4 (delta_frac = 0.25): first 780.
        for _ in 0..4 {
            assert!(st.apply(MarketAction::WheelPanX(0.25)));
        }
        assert_eq!((st.first, st.count), (780.0, 1200));
        assert!(!st.follow_latest);
        let (lo, hi) = st.price_range();
        assert!((lo - 1001.5455).abs() < 5e-4 && (hi - 1030.0245).abs() < 5e-4);
        // Zoom-out x3 (inverted wheel: steps=-2 per notch pair): count 315.
        // The viewport origin is now EXACT bar-space (1222.5, not the legacy
        // integer 1222): the cursor anchor is preserved without the
        // half-to-even rounding that made zoom drift bar-to-bar. Deliberate
        // divergence — the fractional origin is what makes pan continuous.
        for _ in 0..3 {
            assert!(st.apply(MarketAction::WheelZoom(0.5, -2.0)));
        }
        assert_eq!((st.first, st.count), (1222.5, 315));
        let (lo, hi) = st.price_range();
        assert!((lo - 1006.386).abs() < 5e-4 && (hi - 1025.174).abs() < 5e-4);
        // legacy reset → the fresh-chart viewport (the product default opening
        // window: INITIAL_BARS, capped by the width; this suite pins 1200 above).
        assert!(st.apply(MarketAction::ResetView));
        assert_eq!((st.first, st.count), (2778.0, INITIAL_BARS));
        assert!(st.follow_latest);
    }

    #[test]
    fn golden_drag_pan_2d_and_price_scale_match_golden() {
        let mut st = golden_state();
        // legacy left-drag (600,300) → (720,360): time shifts -120 bars and the
        // price range shifts by span/height * 60px.
        let y0 = 300.0 / GOLD_CHART_H as f64;
        let y1 = 360.0 / GOLD_CHART_H as f64;
        assert!(st.apply(MarketAction::DragStart(0.5, y0 as f32)));
        assert!(st.apply(MarketAction::DragMove(0.6, y1 as f32)));
        // f32 gesture precision: 0.6f32 - 0.5f32 is not exactly 0.1, so the
        // fractional origin lands within a millionth of the legacy integer.
        assert!(
            (st.first - 1860.0).abs() < 1e-3,
            "drag time shift: first {}",
            st.first
        );
        assert!(!st.follow_latest);
        let (lo, hi) = st.price_range();
        assert!((lo - 1016.421295).abs() < 5e-4, "drag price low {lo}");
        assert!((hi - 1042.942295).abs() < 5e-4, "drag price high {hi}");
        assert!(st.apply(MarketAction::DragEnd));
        // legacy price-strip wheel zoom at the anchor y=200 (dy=-120): zooms the
        // live range around that pixel (factor 1.25, legacy _zoom_price_at).
        let anchor = 1.0 - gold_zoom_frac(200.0);
        assert!(st.apply(MarketAction::PriceZoom(-1.0, anchor as f32)));
        let (lo, hi) = st.price_range();
        assert!((lo - 1012.124986).abs() < 5e-4, "price zoom low {lo}");
        assert!((hi - 1045.276236).abs() < 5e-4, "price zoom high {hi}");
        // legacy price double-click reset (auto-fit over the current window).
        // Divergence from the legacy integers (1012.3745/1040.2155): the f32
        // drag lands at first=1859.99997…, so the fractional viewport
        // legitimately includes a sliver of bar 1859 in the auto-fit — one
        // extra real bar at the left edge, exactly what the user sees.
        assert!(st.apply(MarketAction::PriceReset));
        let (lo, hi) = st.price_range();
        assert!(
            (lo - 1012.322).abs() < 5e-4 && (hi - 1040.218).abs() < 5e-4,
            "price reset: lo {lo} hi {hi}"
        );

        // Drag toward the latest bar: ONE-SIDE FREE PAN (requested behavior —
        // deliberate divergence from the legacy clamp at the live edge). The
        // candles keep moving left past the anchor; released there the view
        // stays exactly where the user left it, so follow-latest does NOT
        // re-engage (no snap-back).
        let x0 = 1100.0 / GOLD_CHART_W as f64;
        let x1 = 100.0 / GOLD_CHART_W as f64;
        assert!(st.apply(MarketAction::DragStart(x0 as f32, y0 as f32)));
        assert!(st.apply(MarketAction::DragMove(x1 as f32, y0 as f32)));
        assert!(st.apply(MarketAction::DragEnd));
        assert!(
            (2859.0..=2861.0).contains(&st.first),
            "free pan left: first {}",
            st.first
        );
        assert!(!st.follow_latest);
        // The live edge itself is unchanged (still the follow anchor).
        assert_eq!(st.max_first(), 1980);
    }

    #[test]
    fn golden_price_strip_drag_anchors_at_press() {
        // legacy _drag_price_from: factor = PRICE_ZOOM_STEP ** (delta_y/120),
        // applied to the LIVE range around the press point.
        let mut st = golden_state();
        let anchor = 1.0 - gold_zoom_frac(200.0);
        // Press at y=200, drag to y=260 (+60px = +0.5 notches): factor
        // 1.25^0.5 expands the range around the press price.
        assert!(st.apply(MarketAction::PriceDrag(0.5, anchor as f32)));
        let (lo0, hi0) = st.price_range();
        let base = 1013.6345_f64;
        let top = 1040.1555_f64;
        let span = top - base;
        let frac = 1.0 - anchor;
        let anchor_price = base + frac * span;
        let new_span = span * 1.25f64.powf(0.5);
        assert!((lo0 - (anchor_price - frac * new_span)).abs() < 1e-6);
        assert!((hi0 - (lo0 + new_span)).abs() < 1e-6);
    }

    #[test]
    fn crosshair_candle_index_equals_timestamp_volume_and_ohlc_indices() {
        for tf in ["5m", "15m", "30m", "1h"] {
            let mut st = MarketState::default();
            st.set_bars("TEST", tf, "NSE", bars(200));

            // Positions that sit ON data (the newest bar is anchored
            // RIGHT_MARGIN_FRACTION from the right edge, so the tail of the
            // plot is empty future space by design - probed separately below).
            for fx in [0.1f32, 0.25, 0.5, 0.7] {
                assert!(st.apply(MarketAction::HoverMoved(fx, 0.5)));
                let hover = st.hover.expect("hover active");
                let v = project(&st);
                assert!(v.has_hover);
                assert!((v.hover_x - fx).abs() < 1e-6, "line follows the pointer");

                let bar = &st.bars[hover.index];
                // Acceptance test: crosshair candle == timestamp == volume == OHLC
                assert_eq!(
                    v.hover_time,
                    format_crosshair_time(&bar.time, &st.timeframe)
                );
                assert_eq!(v.hover_volume, fmt_int(bar.volume));
                assert!(v.header_ohlc.contains(&fmt_price(bar.open)));
                assert!(v.header_ohlc.contains(&fmt_price(bar.high)));
                assert!(v.header_ohlc.contains(&fmt_price(bar.low)));
                assert!(v.header_ohlc.contains(&fmt_price(bar.close)));
            }

            // Test after Zoom
            assert!(st.apply(MarketAction::WheelZoom(0.5, -1.0)));
            assert!(st.apply(MarketAction::HoverMoved(0.3, 0.5)));
            let hover_zoom = st.hover.expect("hover active after zoom");
            let v_zoom = project(&st);
            let bar_zoom = &st.bars[hover_zoom.index];
            assert_eq!(v_zoom.hover_volume, fmt_int(bar_zoom.volume));
            assert_eq!(
                v_zoom.hover_time,
                format_crosshair_time(&bar_zoom.time, &st.timeframe)
            );
            assert!(v_zoom.header_ohlc.contains(&fmt_price(bar_zoom.close)));

            // Test after Pan
            assert!(st.apply(MarketAction::WheelPanX(0.2)));
            assert!(st.apply(MarketAction::HoverMoved(0.6, 0.5)));
            let hover_pan = st.hover.expect("hover active after pan");
            let v_pan = project(&st);
            let bar_pan = &st.bars[hover_pan.index];
            assert_eq!(v_pan.hover_volume, fmt_int(bar_pan.volume));
            assert_eq!(
                v_pan.hover_time,
                format_crosshair_time(&bar_pan.time, &st.timeframe)
            );
            assert!(v_pan.header_ohlc.contains(&fmt_price(bar_pan.close)));

            // The anchored right margin is EMPTY future space: the crosshair
            // still follows the pointer there and the time badge advances by
            // whole timeframes instead of pretending the newest bar is under
            // the cursor. The data-end fraction is derived, not assumed (a
            // state whose window ends exactly on the data has no margin).
            let slots = st.window_size().max(1) as f64;
            let data_end = ((st.bars.len() as f64 - st.first) / slots).clamp(0.0, 1.0);
            if data_end < 0.999 {
                let newest = st.bars.last().expect("bars").time.clone();
                assert!(
                    data_end < 1.0,
                    "the newest bar leaves empty space to its right"
                );
                for fx in [data_end + 0.005, (data_end + 1.0) / 2.0, 1.0] {
                    let fx = fx.min(1.0);
                    assert!(st.apply(MarketAction::HoverMoved(fx as f32, 0.5)));
                    let v = project(&st);
                    assert!(v.has_hover, "margin: crosshair must stay visible");
                    assert!(
                        (v.hover_x - fx as f32).abs() < 1e-5,
                        "margin: follows pointer"
                    );
                    assert_ne!(
                        v.hover_time,
                        format_crosshair_time(&newest, &st.timeframe),
                        "margin: the time badge must not stay pinned to the last bar"
                    );
                    assert!(v.hover_volume.is_empty(), "margin: no bar, no volume");
                }
            }
        }
    }

    fn scale_bars() -> Vec<MarketBar> {
        (0..100)
            .map(|i| {
                let close = 100.0 + i as f64;
                MarketBar {
                    time: format!("2024-01-02T{:02}:{:02}:00", 9 + i / 60, i % 60),
                    open: close - 1.0,
                    high: close + 1.0,
                    low: close - 2.0,
                    close,
                    volume: 1000.0,
                }
            })
            .collect()
    }

    #[test]
    fn scale_cycle_order_and_flag_toggles() {
        let mut st = MarketState::default();
        assert_eq!(st.scale_mode, ChartScaleMode::Regular);
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert_eq!(st.scale_mode, ChartScaleMode::Percent);
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert_eq!(st.scale_mode, ChartScaleMode::Logarithmic);
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert_eq!(st.scale_mode, ChartScaleMode::Regular);
        assert_eq!(ChartScaleMode::Percent.label(), "%");
        assert_eq!(ChartScaleMode::Logarithmic.kind(), 2);
        assert!(st.cross_visible);
        assert!(st.apply(MarketAction::ToggleCrosshair));
        assert!(!st.cross_visible);
    }

    #[test]
    fn nice_step_picks_round_tv_levels() {
        // Span 182 over ≤6 ticks: raw 30.3 -> magnitude 10 -> 5x -> 50.
        assert_eq!(nice_step(182.0, 6), 50.0);
        assert_eq!(nice_step(0.83, 6), 0.1);
        assert_eq!(nice_step(9.0, 6), 2.0);
        assert_eq!(nice_step(0.0, 6), 1.0);
        assert_eq!(nice_step(f64::NAN, 6), 1.0);
    }

    #[test]
    fn price_ticks_land_on_round_values() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        let view = project(&st);
        assert!(view.has_data);
        assert!((2..=7).contains(&view.price_ticks.len()));
        // Strictly descending positions inside the band, labels parse back
        // to exact multiples of one shared round step (never 1,159.72-style
        // span fractions).
        let mut prev = f32::INFINITY;
        let mut values = Vec::new();
        for t in &view.price_ticks {
            assert!((0.0..=1.0).contains(&t.pos), "tick out of band: {t:?}");
            assert!(t.pos < prev, "ticks must descend: {t:?}");
            prev = t.pos;
            let v: f64 = t.label.replace(',', "").parse().expect("tick parses");
            values.push(v);
        }
        let step = (values[0] - values[1]).abs();
        assert!(step > 0.0);
        for v in &values {
            let ratio = (v / step).round();
            assert!(
                (v - ratio * step).abs() < step * 1e-9,
                "{v} is not a multiple of step {step}"
            );
        }
    }

    #[test]
    fn plot_metrics_scale_the_price_label_count_with_height() {
        let mut st = MarketState::default();
        assert_eq!(
            st.price_tick_max, 6,
            "unreported height keeps the legacy default"
        );
        st.set_plot_metrics(900.0);
        // 900px / ~64px-per-label ≈ 14 — a 900px axis shows a wider band of
        // readable levels than the legacy default.
        assert!(
            (12..=PRICE_TICKS_MAX).contains(&st.price_tick_max),
            "900px -> {}",
            st.price_tick_max
        );
        st.set_plot_metrics(300.0);
        assert!(
            (PRICE_TICKS_MIN..=6).contains(&st.price_tick_max),
            "300px -> {}",
            st.price_tick_max
        );
        st.set_plot_metrics(1200.0);
        assert_eq!(
            st.price_tick_max, PRICE_TICKS_MAX,
            "capped at the readable maximum"
        );
        // Degenerate metrics fall back to the legacy default rather than 0.
        st.set_plot_metrics(0.0);
        assert_eq!(st.price_tick_max, 6);
        st.set_plot_metrics(f32::NAN);
        assert_eq!(st.price_tick_max, 6);
    }

    #[test]
    fn taller_axis_shows_more_readable_price_levels() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", scale_bars()); // 100 bars, closes 100..199
        st.set_plot_metrics(300.0);
        let ticks_300 = project(&st).price_ticks;
        assert!(
            (PRICE_TICKS_MIN..=6).contains(&ticks_300.len()),
            "300px -> {} ticks",
            ticks_300.len()
        );
        st.set_plot_metrics(900.0);
        let ticks_900 = project(&st).price_ticks;
        assert!(
            ticks_900.len() >= ticks_300.len() + 2,
            "900px -> {} vs 300px -> {}",
            ticks_900.len(),
            ticks_300.len()
        );
        // Levels stay on the round grid (never span fractions) at any height.
        for t in &ticks_900 {
            let v: f64 = t.label.replace(',', "").parse().expect("tick parses");
            assert!(v.is_finite() && v > 0.0);
        }
    }

    #[test]
    fn opening_window_uses_the_smaller_default() {
        // The product default opening window is the smaller INITIAL_BARS cap,
        // never the historical wide one; nothing is deleted — the full
        // history stays reachable by zoom-out/pan.
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(9000));
        assert_eq!(st.count, INITIAL_BARS);
        assert!(st.visible_window().len() <= INITIAL_BARS);
        assert!(st.follow_latest);
        // A shorter dataset opens on what it has, never a phantom extra slot.
        st.set_bars("TEST", "15m", "NCE", bars(100));
        assert!(st.count <= 100);
        assert!(st.visible_window().len() >= 1);
    }

    #[test]
    fn time_axis_labels_dates_across_multi_day_windows() {
        let mk = |day: u32, h: u32, m: u32| MarketBar {
            time: format!("2026-03-{day:02} {h:02}:{m:02}:00"),
            open: 100.0,
            high: 101.0,
            low: 99.0,
            close: 100.5,
            volume: 100.0,
        };
        // 3 distinct days at 15m.
        let window: Vec<MarketBar> = (0..18)
            .map(|i| mk(10 + i / 6, 10 + i % 60 / 15, (i * 15) % 60))
            .collect();
        let labels: Vec<String> = window
            .iter()
            .map(|b| format_axis_time(&b.time, "15m", &window))
            .collect();
        assert!(
            labels.iter().any(|l| l == "Mar 11"),
            "multi-day window must carry date labels: {labels:?}"
        );
        assert!(
            labels.iter().all(|l| !l.contains(':')),
            "intraday stamps repeat across days and read as garbage: {labels:?}"
        );
        // Same data on ONE day keeps the intraday labels.
        let one_day: Vec<MarketBar> = (0..18).map(|i| mk(10, 10 + i / 60, i * 15 % 60)).collect();
        let s = format_axis_time(&one_day[3].time, "15m", &one_day);
        assert!(
            s.contains(':'),
            "single-day intraday keeps HH:MM labels: {s}"
        );
    }

    #[test]
    fn last_price_and_volume_project_tv_badges() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        let view = project(&st);
        assert!(view.has_data);
        // scale_bars rise 100 -> 199: last close 199.0, direction up.
        assert!(view.has_last_price);
        assert_eq!(view.last_price, fmt_price(199.0));
        assert!(view.last_price_up);
        assert!((0.0..=1.0).contains(&view.last_price_pos));
        // Volume is flat 1000 over the window: the max label is honest, and
        // the latest bar (also the max) hides its duplicate tag.
        assert!(!view.has_last_volume);
        assert_eq!(view.volume_max_label, fmt_volume(1000.0));
        assert_eq!(view.last_volume, fmt_volume(1000.0));
        assert!((PRICE_AXIS_MIN_W..=PRICE_AXIS_MAX_W).contains(&view.price_axis_w));
    }

    #[test]
    fn price_axis_width_stays_compact_and_fits_wide_prices() {
        assert_eq!(
            compute_price_axis_width(&[], "", false, &[]),
            PRICE_AXIS_DEFAULT_W
        );
        let typical = vec![AxisTick {
            pos: 0.5,
            label: "1,350.00".to_string(),
            hidden: false,
        }];
        let typical_w = compute_price_axis_width(&typical, "1,207.42", true, &[]);
        assert!(
            (PRICE_AXIS_MIN_W..=70.0).contains(&typical_w),
            "4-digit axis width must be sleek, got {typical_w}"
        );
        let wide = vec![AxisTick {
            pos: 0.5,
            label: "135,000.00".to_string(),
            hidden: false,
        }];
        let wide_w = compute_price_axis_width(&wide, "135,000.00", true, &[]);
        assert!(
            wide_w > typical_w && wide_w <= PRICE_AXIS_MAX_W,
            "6-digit price must widen cleanly without clipping, got {wide_w}"
        );
    }

    #[test]
    fn step_decimals_follow_tick_size() {
        assert_eq!(step_decimals(50.0), 2);
        assert_eq!(step_decimals(0.5), 2);
        assert_eq!(step_decimals(0.05), 2);
        assert_eq!(step_decimals(0.005), 3);
        assert_eq!(step_decimals(0.0), 2);
        assert_eq!(step_decimals(f64::NAN), 2);
        assert_eq!(fmt_price_prec(1150.0, 2), "1,150.00");
        assert_eq!(fmt_price_prec(1.23456, 3), "1.235");
        assert_eq!(fmt_price_prec(f64::NAN, 3), "N/A");
    }

    #[test]
    fn sub_rupee_ticks_keep_precision() {
        // Penny-stock frame: cent-level steps keep 3dp labels, never "0.05"
        // rounded to "0.05" vs "0.050" ambiguity — axis and badge agree.
        let bars: Vec<MarketBar> = (0..50)
            .map(|i| {
                let close = 0.05 + i as f64 * 0.0004;
                MarketBar {
                    time: format!("2024-01-02T09:{:02}:00", 15 + i / 60),
                    open: close - 0.0001,
                    high: close + 0.0001,
                    low: close - 0.0002,
                    close,
                    volume: 1000.0,
                }
            })
            .collect();
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("P", "15m", "", bars);
        let view = project(&st);
        assert!(view.has_data);
        assert!(!view.price_ticks.is_empty());
        for t in &view.price_ticks {
            let frac = t.label.split('.').nth(1).expect("has decimals");
            assert_eq!(frac.len(), 3, "adaptive 3dp: {}", t.label);
        }
        let frac = view
            .last_price
            .split('.')
            .nth(1)
            .expect("badge has decimals");
        assert_eq!(frac.len(), 3);
    }

    #[test]
    fn series_change_clears_stale_overlays() {
        // The 932.68-class bug: overlays index into the OLD series' bars.
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("A", "15m", "", scale_bars());
        st.strategy_rays.push(StrategyRay {
            start: 0,
            price: 932.68,
            cap: -1,
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        st.strategy_markers.push(StrategyMarker {
            bar: 10,
            price: 150.0,
            kind: "DOT".to_string(),
            text: String::new(),
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        st.trade_markers.push(TradeMarker {
            side: "long".to_string(),
            entry_pos: 1,
            exit_pos: 5,
            entry_price: 101.0,
            exit_price: 105.0,
            winning: true,
            entry_covered: false,
            exit_covered: false,
            exit_reason: String::new(),
        });
        // An extend series paints the same persistent horizontal ray as a
        // stored ray; its points index into the old bars too.
        st.plot_series.push(PlotSeries {
            owner: "OBR".to_string(),
            title: "REF".to_string(),
            points: vec![(5, 932.68)],
            extend: "session".to_string(),
            cap: -1,
        });
        assert!(!project(&st).ray_levels.is_empty());
        // New symbol: every overlay dies with the old series.
        st.set_bars("B", "15m", "", scale_bars());
        assert!(st.plot_series.is_empty());
        assert!(st.strategy_rays.is_empty());
        assert!(st.strategy_markers.is_empty());
        assert!(st.trade_markers.is_empty());
        assert!(st.focused.is_none());
        assert!(st.focused_trade.is_none());
        let view = project(&st);
        assert!(view.ray_levels.is_empty());
        // Same-series append keeps live overlays (indices stay valid).
        st.strategy_rays.push(StrategyRay {
            start: 0,
            price: 150.0,
            cap: -1,
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        st.set_bars("B", "15m", "", scale_bars());
        assert_eq!(st.strategy_rays.len(), 1);
    }

    #[test]
    fn ray_levels_tag_live_rays() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        st.strategy_rays.push(StrategyRay {
            start: 5,
            price: 150.0,
            cap: -1,
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        let view = project(&st);
        assert_eq!(view.ray_levels.len(), 1);
        let tag = &view.ray_levels[0];
        assert!((0.0..=1.0).contains(&tag.pos));
        assert_eq!(tag.label, fmt_price_prec(150.0, 2));
        assert_eq!(tag.color, store_color_code(60, 0));
    }

    #[test]
    fn axis_pills_stack_clear_and_suppress_covered_ticks() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_plot_metrics(600.0);
        st.set_bars("S", "15m", "", bars(50));
        // Two REF levels crowding the last price (149.5 close).
        for price in [149.0, 148.0] {
            st.strategy_rays.push(StrategyRay {
                start: 5,
                price,
                cap: -1,
                layer: 60,
                order: 0,
                semantic: String::new(),
            });
        }
        // Crosshair tag also crowding the same slot.
        assert!(st.apply(MarketAction::HoverMoved(0.5, 0.06)));
        let view = project(&st);
        let spacing = (AXIS_PILL_H_PX + AXIS_PILL_GAP_PX) / 600.0;
        assert_eq!(view.ray_levels.len(), 2);
        let mut slots: Vec<f32> = vec![view.last_price_pos, view.hover_tag_pos];
        slots.extend(view.ray_levels.iter().map(|r| r.pos));
        let mut sorted = slots.clone();
        sorted.sort_by(|a, b| a.total_cmp(b));
        for w in sorted.windows(2) {
            assert!(
                w[1] - w[0] >= spacing - 1e-6,
                "resolved pills must not collide: {sorted:?} (spacing {spacing})"
            );
        }
        // The crosshair line itself never moves — only its tag stacks clear
        // of the LTP badge slot.
        assert!((view.hover_y - 0.06).abs() < 1e-6);
        assert!(view.hover_tag_pos - view.last_price_pos >= spacing - 1e-6);
        // The solid LTP badge keeps its true (clamped) slot: the dashed line
        // and the badge share this position, so they stay connected.
        let (low, high) = (103.8, 152.2);
        let true_ltp = ((high - 149.5) / (high - low)) as f32;
        assert!((view.last_price_pos - true_ltp).abs() < 1e-4);
        // Tick labels under a pill are suppressed; neighbours keep theirs.
        let at = |label: &str| {
            view.price_ticks
                .iter()
                .find(|t| t.label == label)
                .unwrap_or_else(|| panic!("tick {label} present"))
        };
        assert!(at("150.00").hidden, "tick under the LTP pill hides");
        assert!(at("145.00").hidden, "tick under a stacked REF pill hides");
        assert!(!at("140.00").hidden, "clear tick keeps its label");
        assert!(view.time_ticks.iter().all(|t| !t.hidden));
    }

    #[test]
    fn countdown_pill_stacks_under_live_ltp() {
        let secs = (now_epoch_ms() - 5 * 60_000) / 1_000;
        let days = secs.div_euclid(86_400);
        let tod = secs.rem_euclid(86_400);
        let (y, m, d) = civil_from_days(days);
        let stamp = format!(
            "{y:04}-{m:02}-{d:02} {:02}:{:02}:{:02}",
            tod / 3_600,
            (tod % 3_600) / 60,
            tod % 60
        );
        let mut st = MarketState::default();
        st.set_plot_metrics(600.0);
        st.set_bars(
            "S",
            "15m",
            "",
            vec![MarketBar {
                time: stamp,
                open: 100.0,
                high: 101.0,
                low: 99.0,
                close: 100.0,
                volume: 10.0,
            }],
        );
        // Not live: no countdown pill is invented.
        let cold = project(&st);
        assert!(!cold.countdown_visible);
        st.live_is_active = true;
        let view = project(&st);
        assert!(view.countdown_visible);
        assert_eq!(
            view.countdown_text.len(),
            5,
            "MM:SS, got {:?}",
            view.countdown_text
        );
        assert!(view.countdown_text.contains(':'));
        assert!(view.countdown_live);
        let spacing = (AXIS_PILL_H_PX + AXIS_PILL_GAP_PX) / 600.0;
        assert!(
            view.countdown_pos > view.last_price_pos,
            "countdown stacks under the LTP badge"
        );
        assert!((view.countdown_pos - view.last_price_pos - spacing).abs() < 1e-4);
        // The cheap live-delta tier resolves the identical slot.
        assert_eq!(project_countdown(&st).pos, view.countdown_pos);
    }

    #[test]
    fn reload_snapshot_without_overlay_keys_clears_stale_lines() {
        // A full snapshot that omits the overlay sections must not leave the
        // previous ray/series painted on the chart — that was the stuck line.
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        st.strategy_rays.push(StrategyRay {
            start: 3,
            price: 932.68,
            cap: -1,
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        st.plot_series.push(PlotSeries {
            owner: "OBR".to_string(),
            title: "REF".to_string(),
            points: vec![(3, 932.68)],
            extend: "session".to_string(),
            cap: -1,
        });
        st.strategy_markers.push(StrategyMarker {
            bar: 3,
            price: 150.0,
            kind: "DOT".to_string(),
            text: String::new(),
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        assert!(!project(&st).ray_levels.is_empty());

        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "selected_symbol": "S", "timeframe": "15m",
                "bars": [{"time": "2026-06-10T09:15:00", "open": 1.0, "high": 2.0,
                          "low": 0.5, "close": 1.5, "volume": 100.0}],
            }),
        );
        assert!(st.strategy_rays.is_empty());
        assert!(st.plot_series.is_empty());
        assert!(st.strategy_markers.is_empty());
        let view = project(&st);
        assert!(view.ray_levels.is_empty());
        assert!(
            view.plot_segments.iter().all(|s| s.series != -2),
            "no untagged ray segment survives the reload"
        );
        // The chart is clean, not blank: gridlines and the price badge remain.
        assert!(!view.price_ticks.is_empty());
        assert!(!view.time_ticks.is_empty());
        assert!(view.has_last_price);
    }

    #[test]
    fn untransformable_ray_is_not_drawn_without_a_tag() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert_eq!(st.scale_mode, ChartScaleMode::Logarithmic);
        // Log scale cannot place a non-positive price: it has no axis tag, so
        // it must not leave a horizontal line at the fallback centre position.
        st.strategy_rays.push(StrategyRay {
            start: 5,
            price: -10.0,
            cap: -1,
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        // Control: a transformable ray still carries its tag and its line.
        st.strategy_rays.push(StrategyRay {
            start: 5,
            price: 150.0,
            cap: -1,
            layer: 60,
            order: 0,
            semantic: String::new(),
        });
        let view = project(&st);
        assert_eq!(view.ray_levels.len(), 1);
        assert_eq!(
            view.plot_segments.iter().filter(|s| s.series == -2).count(),
            1,
            "only the tagged ray paints a line"
        );
    }

    #[test]
    fn hover_clamps_to_price_pane() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        // Below the pane (volume zone) and above it: the stored fraction
        // pins to the band so line, badge and tag share one value.
        assert!(st.apply(MarketAction::HoverMoved(0.5, 1.6)));
        assert_eq!(st.hover.expect("hover").y_frac, 1.0);
        assert!(st.apply(MarketAction::HoverMoved(0.5, -0.4)));
        assert_eq!(st.hover.expect("hover").y_frac, 0.0);
        let view = project(&st);
        assert!((0.0..=1.0).contains(&view.hover_y));
    }

    #[test]
    fn time_ticks_never_repeat_a_stamp() {
        // Fifty bars inside one minute on a 15m frame: every raw label is
        // "09:15" — the axis must collapse to exactly one tick.
        let bars: Vec<MarketBar> = (0..50)
            .map(|i| MarketBar {
                time: format!("2024-01-02T09:15:{:02}", i % 60),
                open: 100.0 + i as f64 * 0.01,
                high: 101.0,
                low: 99.0,
                close: 100.5 + i as f64 * 0.01,
                volume: 1000.0,
            })
            .collect();
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", bars);
        let view = project(&st);
        assert_eq!(view.time_ticks.len(), 1);
    }

    #[test]
    fn empty_state_has_no_tv_badges() {
        let st = MarketState::default();
        let view = project(&st);
        assert!(!view.has_data);
        assert!(!view.has_last_price);
        assert!(!view.has_last_volume);
        assert!(view.last_price.is_empty());
        assert!(view.last_volume.is_empty());
    }

    #[test]
    fn percent_scale_anchors_the_first_dataset_bar_at_zero() {
        // CONTRACT CHANGE (re-pinned): percent mode anchors on the FIRST BAR
        // OF THE DATASET, not the first bar of the current viewport. The old
        // anchor re-baselined the whole % axis on every pan, so the same bar
        // read +0% at one scroll position and +40% at the next — the series
        // looked like it was changing value when only the viewport moved.
        // The assertions below (ordering, % ticks, OHLC header) are unchanged;
        // the added pan check pins the stability that the dataset anchor buys.
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        assert!(st.apply(MarketAction::CycleScaleMode));
        let view = project(&st);
        assert!(view.has_data);
        // Price order still reads monotonically in percent space.
        assert!(view.candles.len() > 10);
        for w in view.candles.windows(2) {
            assert!(w[0].close >= w[1].close, "percent order must follow price");
        }
        assert!(view.price_ticks.iter().all(|t| t.label.ends_with('%')));
        let proj = project_hover(&st);
        assert!(proj.header_ohlc.starts_with('O'));

        // Panning must NOT re-baseline: the lowest % level on screen is the
        // same before and after the viewport moves.
        let frame_before = scale_frame(&st);
        let before_ticks: Vec<String> = nice_price_ticks_at_height(
            frame_before.xform,
            frame_before.low,
            frame_before.high,
            axis_decimals(frame_before.xform, frame_before.low, frame_before.high),
            6,
        )
        .into_iter()
        .map(|t| t.label)
        .collect();
        let total = st.bars.len();
        st.first = (st.first - 5.0).clamp(0.0, st.max_pan_first() as f64);
        assert!(st.first < (total as f64) - 1.0, "pan must actually move");
        let frame_after = scale_frame(&st);
        let after_ticks: Vec<String> = nice_price_ticks_at_height(
            frame_after.xform,
            frame_after.low,
            frame_after.high,
            axis_decimals(frame_after.xform, frame_after.low, frame_after.high),
            6,
        )
        .into_iter()
        .map(|t| t.label)
        .collect();
        assert_eq!(
            before_ticks, after_ticks,
            "percent labels must not re-baseline while panning"
        );
    }

    #[test]
    fn log_scale_keeps_price_labels_and_order() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars("S", "15m", "", scale_bars());
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert!(st.apply(MarketAction::CycleScaleMode));
        assert_eq!(st.scale_mode, ChartScaleMode::Logarithmic);
        let view = project(&st);
        assert!(!view.price_ticks.is_empty());
        assert!(view.price_ticks.iter().all(|t| !t.label.ends_with('%')));
        // Geometry stays in band and ordered.
        for c in &view.candles {
            for v in [c.open, c.high, c.low, c.close] {
                assert!((0.0..=1.0).contains(&v));
            }
        }
    }

    #[test]
    fn degenerate_scale_falls_back_to_regular() {
        // Zero anchor: percent cannot represent, regular geometry survives.
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.set_bars(
            "S",
            "15m",
            "",
            vec![MarketBar {
                time: "2024-01-02T10:00:00".to_string(),
                open: 0.0,
                high: 0.0,
                low: 0.0,
                close: 0.0,
                volume: 0.0,
            }],
        );
        assert!(st.apply(MarketAction::CycleScaleMode));
        let view = project(&st);
        assert!(view.price_ticks.iter().all(|t| !t.label.ends_with('%')));
    }

    #[test]
    fn settings_project_into_view() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", scale_bars());
        let view = project(&st);
        assert_eq!(view.scale_mode, 0);
        assert_eq!(view.scale_label, "₹");
        assert!(view.cross_visible);
    }

    #[test]
    fn popup_has_no_chart_section_but_scale_still_works() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", scale_bars());
        assert!(st.apply(MarketAction::IndicatorPopup(true)));
        let view = project(&st);
        assert!(!view.popup_rows.iter().any(|r| r.category == "CHART"));
        assert!(!view
            .popup_rows
            .iter()
            .any(|r| r.name == "scale" || r.name == "cross"));
        // The scale state machine itself is untouched by the popup removal.
        assert!(st.apply(MarketAction::CycleScaleMode));
        let view = project(&st);
        assert_eq!(view.scale_mode, 1);
        assert_eq!(view.scale_label, "%");
    }

    #[test]
    fn backend_notice_replaces_generic_empty_message() {
        let mut state = MarketState::default();
        let json = serde_json::json!({
            "symbols": [],
            "selected_symbol": "RELIANCE",
            "timeframes": ["15m"],
            "timeframe": "5m",
            "exchange": "",
            "bars": [],
            "notice": "No candle data for RELIANCE on 5m timeframe",
        });
        apply_snapshot_json(&mut state, &json);
        assert_eq!(state.selected_symbol, "RELIANCE");
        assert!(state.bars.is_empty());
        let view = project(&state);
        assert!(!view.has_data);
        assert_eq!(
            view.status_message,
            "No candle data for RELIANCE on 5m timeframe"
        );
    }

    #[test]
    fn empty_without_notice_names_symbol_and_timeframe() {
        let mut state = MarketState::default();
        state.set_bars("RELIANCE", "5m", "", Vec::new());
        let view = project(&state);
        assert_eq!(
            view.status_message,
            "No candle data for RELIANCE on 5m timeframe"
        );
    }

    #[test]
    fn fresh_bars_clear_a_prior_notice() {
        let mut state = MarketState::default();
        state.notice = "stale notice".to_string();
        state.set_bars(
            "RELIANCE",
            "15m",
            "",
            vec![MarketBar {
                time: "2026-06-10 09:15:00".to_string(),
                open: 1.0,
                high: 2.0,
                low: 0.5,
                close: 1.5,
                volume: 100.0,
            }],
        );
        assert!(state.notice.is_empty());
        assert!(project(&state).has_data);
    }

    #[test]
    fn a_barless_snapshot_for_a_new_series_is_reported_as_stale() {
        // The header switching series while the payload carries no bars used
        // to leave the OLD candles on screen under the NEW symbol's name — a
        // chart that silently lies about what it is showing. The bars stay
        // (blanking on every click is worse) but the mismatch is reported.
        let mut st = MarketState::default();
        let with_bars = serde_json::json!({
            "selected_symbol": "TCS", "timeframe": "15m",
            "bars": [{"time": "2026-06-10T09:15:00", "open": 1.0, "high": 2.0,
                      "low": 0.5, "close": 1.5, "volume": 100.0}],
        });
        apply_snapshot_json(&mut st, &with_bars);
        assert!(!st.bars_stale);
        assert_eq!(st.selected_symbol, "TCS");
        assert_eq!(project(&st).status_message, "");

        // Same series, no bars → nothing changed, so nothing is stale.
        let same_series = serde_json::json!({
            "selected_symbol": "TCS", "timeframe": "15m", "status": "ready"
        });
        apply_snapshot_json(&mut st, &same_series);
        assert!(!st.bars_stale, "same series is not a mismatch");

        // Series switched, still no bars → stale, and the status says so.
        let switched = serde_json::json!({
            "selected_symbol": "RELIANCE", "timeframe": "15m", "status": "loading"
        });
        apply_snapshot_json(&mut st, &switched);
        assert!(st.bars_stale);
        assert_eq!(st.selected_symbol, "RELIANCE");
        // Real data of the previous series is still on screen (not invented
        // away) but the status names the mismatch.
        assert!(!st.bars.is_empty());
        let view = project(&st);
        assert!(view.status_message.contains("RELIANCE"));
        assert!(view.status_message.contains("previous series"));

        // A timeframe-only switch is the same mismatch.
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({"timeframe": "1h", "status": "loading"}),
        );
        assert!(st.bars_stale);

        // Bars arriving for the new series clear the flag.
        let resolved = serde_json::json!({
            "selected_symbol": "RELIANCE", "timeframe": "1h",
            "bars": [{"time": "2026-06-10T09:15:00", "open": 9.0, "high": 10.0,
                      "low": 8.0, "close": 9.5, "volume": 50.0}],
        });
        apply_snapshot_json(&mut st, &resolved);
        assert!(!st.bars_stale);
        assert_eq!(project(&st).status_message, "");
    }

    #[test]
    fn a_repeated_barless_poll_keeps_reporting_the_mismatch() {
        // The owner of the loaded bars is recorded when they are INGESTED. It
        // used to be re-derived from the header at the top of every poll, so
        // the second identical poll found "header == owner" and cleared the
        // warning while the wrong candles were still up.
        let mut st = MarketState::default();
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "selected_symbol": "TCS", "timeframe": "15m",
                "bars": [{"time": "2026-06-10T09:15:00", "open": 1.0, "high": 2.0,
                          "low": 0.5, "close": 1.5, "volume": 100.0}],
            }),
        );
        let switched = serde_json::json!({
            "selected_symbol": "RELIANCE", "timeframe": "15m", "status": "loading"
        });
        for poll in 1..=3 {
            apply_snapshot_json(&mut st, &switched);
            assert!(
                st.bars_stale,
                "poll {poll} dropped the mismatch while the TCS bars stayed up"
            );
            assert!(project(&st).status_message.contains("previous series"));
        }
    }

    #[test]
    fn wheel_zoom_never_panics_on_a_series_shorter_than_the_minimum() {
        // `clamp` panics when min > max, and a series shorter than
        // MIN_VISIBLE_BARS inverted the two bounds: the first wheel gesture on
        // a freshly listed symbol killed the app.
        for n in [1usize, 2, 5, 9, MIN_VISIBLE_BARS, 40] {
            let mut st = MarketState::default();
            st.set_bars("NEW", "1W", "NSE", bars(n));
            for steps in [-3.0f32, -1.0, 1.0, 3.0] {
                st.apply(MarketAction::WheelZoom(0.5, steps));
                assert!(
                    st.count >= MIN_VISIBLE_BARS,
                    "{n} bars, steps {steps}: count {} below the minimum",
                    st.count
                );
            }
            assert!(!st.visible_window().is_empty());
        }
    }

    #[test]
    fn price_drag_applies_the_whole_gesture_once_not_once_per_event() {
        // The UI re-sends the cumulative offset from the press point on every
        // move, so applying it whole each time compounded the zoom.
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(300));
        let (low, high) = st.price_range();
        let span = high - low;
        for step in 1..=5 {
            st.apply(MarketAction::PriceDrag(step as f32 * 0.2, 0.5));
        }
        let (low, high) = st.price_range();
        let ratio = (high - low) / span;
        assert!(
            (ratio - PRICE_ZOOM_STEP).abs() < 1e-9,
            "one notch of drag zoomed {ratio}x, expected {}x",
            PRICE_ZOOM_STEP
        );
        // A released drag re-arms: the next gesture starts from zero again.
        st.apply(MarketAction::PriceDragEnd);
        st.apply(MarketAction::PriceDrag(1.0, 0.5));
        let (low, high) = st.price_range();
        assert!(((high - low) / span - PRICE_ZOOM_STEP * PRICE_ZOOM_STEP).abs() < 1e-9);
    }

    #[test]
    fn reset_indicator_settings_keeps_the_parameter_spec() {
        // RESET used to delete the whole spec, which emptied the panel and
        // disabled SAVE until the next snapshot.
        let mut st = MarketState::default();
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "selected_symbol": "TEST", "timeframe": "15m",
                "indicators": {"SMA": true},
                "indicator_params": {"SMA": [
                    {"key": "period", "label": "Period", "value": 20.0,
                     "min": 2.0, "max": 200.0, "step": 1.0, "decimals": 0},
                    {"key": "source", "label": "Source", "value": 1.0,
                     "min": 0.0, "max": 2.0, "step": 1.0, "decimals": 0},
                ]},
            }),
        );
        st.apply(MarketAction::SettingsPopup(true, "SMA".into()));
        assert_eq!(st.settings_rows.len(), 2);
        st.apply(MarketAction::SettingsEdit("period".into(), 50.0));
        st.apply(MarketAction::ResetIndicatorSettings("SMA".into()));
        assert_eq!(
            st.settings_rows.len(),
            2,
            "RESET emptied the panel and disabled SAVE"
        );
        // The retained override rows are dropped so an immediate persistence
        // snapshot records the strategy defaults, not the value the user just
        // reset. The panel buffer above survives for the rest of the session.
        assert!(
            st.indicator_params.get("SMA").is_none(),
            "RESET must not keep the stale override in the persisted snapshot"
        );
        // The backend answers with a fresh snapshot that re-seeds the spec from
        // the strategy defaults.
        apply_snapshot_json(
            &mut st,
            &serde_json::json!({
                "selected_symbol": "TEST", "timeframe": "15m",
                "indicators": {"SMA": true},
                "indicator_params": {"SMA": [
                    {"key": "period", "label": "Period", "value": 20.0,
                     "min": 2.0, "max": 200.0, "step": 1.0, "decimals": 0},
                    {"key": "source", "label": "Source", "value": 1.0,
                     "min": 0.0, "max": 2.0, "step": 1.0, "decimals": 0},
                ]},
            }),
        );
        assert_eq!(
            st.indicator_params.get("SMA").map(|v| v.len()),
            Some(2),
            "a fresh snapshot re-seeds the parameter spec"
        );
        // Reopening the panel shows the re-seeded rows.
        st.apply(MarketAction::SettingsPopup(false, String::new()));
        st.apply(MarketAction::SettingsPopup(true, "SMA".into()));
        assert_eq!(st.settings_rows.len(), 2);
        assert_eq!(
            st.settings_rows[0].value, 20.0,
            "reset restored the default"
        );
    }

    #[test]
    fn indicator_rows_merge_by_key_instead_of_being_replaced() {
        // An optimistic add must survive the next snapshot: the panel has no
        // row for it yet because the backend has not persisted it, and a
        // wholesale replace deleted it again — the click looked broken.
        let mut st = MarketState::default();
        let value: serde_json::Value = serde_json::from_str(
            r#"{"selected_symbol":"TEST","timeframe":"15m",
               "bars":[{"time":"2024-01-02T09:15:00","open":100.0,"high":102.0,
               "low":99.0,"close":101.5,"volume":1000.0}],
               "indicators":{"SMA":true}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &value);
        assert_eq!(st.indicators.len(), 1);
        assert_eq!(st.indicators[0].name, "SMA");

        // Optimistic local add (this is what the toolbar does).
        assert!(st.apply(MarketAction::AddIndicator("RSI".to_string())));
        assert_eq!(st.indicators.len(), 2);

        // A snapshot that still lacks RSI must not delete it.
        apply_snapshot_json(&mut st, &value);
        assert!(
            st.indicators.iter().any(|e| e.name == "RSI"),
            "optimistic add must survive a snapshot lacking it"
        );
        assert!(st.indicators.iter().any(|e| e.name == "SMA"));

        // A snapshot that DOES report RSI updates it in place (no duplicate).
        let with_rsi: serde_json::Value = serde_json::from_str(
            r#"{"selected_symbol":"TEST","timeframe":"15m","indicators":{"SMA":true,"RSI":false}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &with_rsi);
        assert_eq!(st.indicators.len(), 2);
        assert!(
            !st.indicators
                .iter()
                .find(|e| e.name == "RSI")
                .unwrap()
                .visible
        );

        // Volume still normalizes through the shared merge path.
        let with_vol: serde_json::Value =
            serde_json::from_str(r#"{"indicators":{"volume":true}}"#).unwrap();
        apply_snapshot_json(&mut st, &with_vol);
        assert!(st.indicators.iter().any(|e| e.name == "Vol"));
    }

    #[test]
    fn indicator_rows_are_ordered_and_keep_unavailable_saved_ids() {
        let mut st = MarketState::default();
        let value: serde_json::Value = serde_json::from_str(
            r#"{"bars":[{"time":"2024-01-02T09:15:00","open":100.0,"high":102.0,
                "low":99.0,"close":101.5,"volume":1000.0}],
               "indicator_rows":[
                 {"id":"sma","name":"SMA","visible":true,"order":1,"available":true,"error":""},
                 {"id":"gone_1","name":"Gone","visible":false,"order":0,"available":false,
                  "error":"Unknown strategy: gone_1"}]}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &value);
        assert_eq!(st.indicators.len(), 2);
        assert_eq!(st.indicators[0].id, "gone_1");
        assert!(!st.indicators[0].available);
        assert!(st.indicators[0].error.contains("Unknown"));
        assert_eq!(st.indicators[1].id, "sma");
        assert_eq!(st.indicators[1].order, 1);
        let view = project(&st);
        assert_eq!(view.indicator_rows.len(), 2);
        assert_eq!(view.indicator_rows[0].name, "Gone");
        assert!(!view.indicator_rows[0].available);
    }

    #[test]
    fn plots_unchanged_keeps_existing_overlay_arrays() {
        let mut st = MarketState::default();
        // Seed the series first: a diff snapshot for the SAME series must keep
        // the cached overlay arrays. (A series switch legitimately clears them
        // before the diff gate is even consulted.)
        st.set_bars("TEST", "15m", "", bars(3));
        st.strategy_markers = vec![StrategyMarker {
            bar: 0,
            price: 100.0,
            kind: "BUY".to_string(),
            text: "BUY".to_string(),
            layer: 60,
            order: 0,
            semantic: String::new(),
        }];
        let unchanged: serde_json::Value = serde_json::from_str(
            r#"{"selected_symbol":"TEST","timeframe":"15m",
               "bars":[{"time":"2024-01-02T09:15:00","open":100.0,"high":102.0,
                "low":99.0,"close":101.5,"volume":1000.0}],
               "plots_unchanged":true,"plot_revision":3,"strategy_markers":[]}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &unchanged);
        assert_eq!(
            st.strategy_markers.len(),
            1,
            "unchanged diff never clears arrays"
        );
        assert_eq!(st.strategy_status.plot_revision, 3);
        assert!(st.strategy_status.plots_unchanged);

        let changed: serde_json::Value = serde_json::from_str(
            r#"{"selected_symbol":"TEST","timeframe":"15m",
               "bars":[{"time":"2024-01-02T09:15:00","open":100.0,"high":102.0,
                "low":99.0,"close":101.5,"volume":1000.0}],
               "plots_unchanged":false,"plot_revision":4,"strategy_markers":[]}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &changed);
        assert!(
            st.strategy_markers.is_empty(),
            "changed diff replaces arrays"
        );
        assert_eq!(st.strategy_status.plot_revision, 4);
        assert!(!st.strategy_status.plots_unchanged);
    }

    #[test]
    fn restore_viewport_clamps_saved_window_into_real_bars() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", bars(100));
        st.restore_viewport(500.0, 5, false);
        assert_eq!(
            st.first, 94.0,
            "pinned viewport clamps keeping 6 bars visible"
        );
        assert_eq!(st.count, 10, "minimum window is preserved");
        assert!(!st.follow_latest);
        st.restore_viewport(0.0, 5000, true);
        assert!(st.follow_latest);
        assert!(st.first <= 99.0);
        assert_eq!(st.count, 5000);
    }

    #[test]
    fn an_empty_window_renders_nothing_instead_of_a_phantom_bar() {
        // `count == 0` is a zero-slot viewport. The old `count.max(1)` guard
        // drew one candle into a plot with no slots.
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", bars(40));
        assert!(!st.visible_window().is_empty());
        st.count = 0;
        assert!(st.visible_window().is_empty(), "no phantom bar at count 0");
        assert!(!st.has_data());
        let view = project(&st);
        assert!(view.candles.is_empty());
        assert!(!view.has_data);
        // The data is untouched — the user is not punished for an empty window.
        assert_eq!(st.bars.len(), 40);
    }

    #[test]
    fn a_shrinking_dataset_clamps_the_viewport_instead_of_pointing_past_the_data() {
        // Same series, but the backend returns far fewer bars. The viewport
        // used to keep its old `first`, landing beyond the last bar: nothing
        // to render and no way to reason about it.
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "", bars(2000));
        // Free-pan to the far left of a large history, then stop following.
        st.first = st.max_pan_first() as f64;
        st.follow_latest = false;
        assert!(st.first > 0.0);

        // Same symbol/timeframe, but only 20 bars come back.
        st.set_bars("S", "15m", "", bars(20));
        assert_eq!(st.bars.len(), 20);
        // The old origin (past the end of a 20-bar dataset) is clamped into
        // the reachable pan range, so a real bar is under the left edge.
        assert!(
            st.first <= st.max_pan_first() as f64,
            "viewport must stay inside the data"
        );
        // Every rendered bar is real data from the new dataset — the slice
        // itself is bounds-clamped, so nothing outside the bars is reachable.
        let window = st.visible_window();
        assert!(!window.is_empty(), "a real bar stays visible");
        assert_eq!(window.last().unwrap().time, st.bars[st.bars.len() - 1].time);
        assert!(st.first + st.count as f64 > st.bars.len() as f64 - 1.0);
    }

    #[test]
    fn a_full_pending_queue_counts_and_logs_the_drop() {
        // The queue used to swallow wires silently past 64: the UI had already
        // applied the optimistic change, so the row looked toggled while the
        // backend never heard about it — a permanent invisible divergence.
        let mut st = MarketState::default();
        for i in 0..PENDING_ACTIONS_CAP {
            st.interact(
                &format!("select:SYM{i}"),
                MarketAction::SelectSymbol(format!("SYM{i}")),
            );
        }
        assert_eq!(st.pending_actions.len(), PENDING_ACTIONS_CAP);
        assert_eq!(st.dropped_pending_actions, 0);

        st.interact(
            "select:OVERFLOW",
            MarketAction::SelectSymbol("OVERFLOW".into()),
        );
        assert_eq!(
            st.pending_actions.len(),
            PENDING_ACTIONS_CAP,
            "the queue never grows past the cap"
        );
        assert_eq!(st.dropped_pending_actions, 1, "the drop is counted");
        assert!(
            !st.pending_actions.iter().any(|w| w == "select:OVERFLOW"),
            "the dropped wire is honestly absent"
        );

        // The download console shares the same counter.
        st.interact_download(mdownload::DownloadAction::Toggle);
        for _ in 0..PENDING_ACTIONS_CAP {
            st.interact_download(mdownload::DownloadAction::ClearLog);
        }
        assert_eq!(st.dropped_pending_actions, 1 + PENDING_ACTIONS_CAP as u64);
    }

    #[test]
    fn adaptive_time_formatting_and_non_colliding_ticks() {
        let dummy_window = vec![
            MarketBar {
                time: "2026-06-10 09:15:00".to_string(),
                open: 100.0,
                high: 105.0,
                low: 99.0,
                close: 102.0,
                volume: 1000.0,
            },
            MarketBar {
                time: "2026-06-10 10:30:00".to_string(),
                open: 102.0,
                high: 106.0,
                low: 101.0,
                close: 104.0,
                volume: 1200.0,
            },
        ];
        // Intraday
        assert_eq!(
            format_axis_time("2026-06-10 09:15:00", "15m", &dummy_window),
            "09:15"
        );
        assert_eq!(
            format_axis_time("2026-06-10 14:45:00", "1h", &dummy_window),
            "14:45"
        );
        // Daily
        assert_eq!(
            format_axis_time("2026-06-10 00:00:00", "1D", &dummy_window),
            "Jun 10"
        );
        assert_eq!(
            format_axis_time("2026-06-11 00:00:00", "1D", &dummy_window),
            "Jun 11"
        );
        // Macro
        assert_eq!(
            format_axis_time("2026-06-10 00:00:00", "1M", &dummy_window),
            "Jun 2026"
        );

        // Verify ticks never collide on state projection
        let mut state = MarketState::default();
        state.set_bars("TEST", "15m", "NSE", bars(500));
        let view = project(&state);
        for i in 1..view.time_ticks.len() {
            assert!(
                view.time_ticks[i].pos - view.time_ticks[i - 1].pos >= 0.084,
                "ticks must maintain minimum readable spacing"
            );
        }
    }

    #[test]
    fn price_range_caching_and_invalidation() {
        let mut state = MarketState::default();
        state.set_bars("TEST", "15m", "NSE", bars(100));
        let r1 = state.price_range();
        // Cached read:
        let r2 = state.price_range();
        assert_eq!(r1, r2);
        // After panning, recalculates and caches new range:
        state.apply(MarketAction::WheelPanX(0.2));
        let r3 = state.price_range();
        let r4 = state.price_range();
        assert_eq!(r3, r4);
    }

    #[test]
    fn crosshair_time_adapts_to_timeframe() {
        // Intraday carries the time; daily and above carry the full date.
        assert_eq!(
            format_crosshair_time("2026-09-16 10:15:00", "15m"),
            "16 Sep 2026 10:15"
        );
        assert_eq!(
            format_crosshair_time("2026-09-17 14:30:00", "1h"),
            "17 Sep 2026 14:30"
        );
        assert_eq!(
            format_crosshair_time("2026-09-21 09:15:00", "1D"),
            "21 Sep 2026"
        );
        assert_eq!(
            format_crosshair_time("2026-09-16T10:15:00", "1W"),
            "16 Sep 2026"
        );
        assert_eq!(format_crosshair_time("garbage", "15m"), "garbage");
    }

    /// Crosshair acceptance (TradingView behaviour): the crosshair is bound to
    /// the VISIBLE VIEWPORT, not to the last available candle.
    #[test]
    fn crosshair_follows_the_pointer_into_the_future_area() {
        // A plot WIDER than the data: the right half is empty future space, so
        // several candle-widths past the newest bar are reachable.
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(120));
        st.follow_latest = false;
        st.count = st.bars.len() * 2;
        st.first = 0.0;
        let last_x = st.x_of(st.bars.len() - 1);
        assert!(
            last_x < 0.6,
            "the newest bar must leave empty space to its right"
        );

        // A. Over an existing candle: the crosshair sits under the pointer and
        //    the bar facts are the hovered bar's own.
        let on_bar = st.x_of(60) as f32;
        assert!(st.apply(MarketAction::HoverMoved(on_bar, 0.5)));
        let v = project_hover(&st);
        assert!(v.has_hover);
        assert!((v.hover_x - on_bar).abs() < 1e-6, "A: line follows pointer");
        let bar = &st.bars[st.hover.expect("hover").index];
        assert_eq!(
            v.hover_time,
            format_crosshair_time(&bar.time, &st.timeframe)
        );
        assert_eq!(v.hover_volume, fmt_int(bar.volume));

        // B. Between candles: continuous, never snapped back to a bar centre.
        let mut prev = v.hover_x;
        for step in 1..=8 {
            let fx = (on_bar + step as f32 * 0.004).min(last_x + 0.02);
            assert!(st.apply(MarketAction::HoverMoved(fx, 0.5)));
            let v = project_hover(&st);
            assert!(v.hover_x > prev, "B: crosshair must move continuously");
            assert!((v.hover_x - fx).abs() < 1e-6, "B: line sits on the pointer");
            prev = v.hover_x;
        }

        // C. Immediately right of the newest candle: the line CONTINUES past
        //    the data end instead of sticking to the last candle.
        let step_x = 1.0 / st.count as f32;
        let just_after = (last_x + step_x / 2.0).min(0.999);
        assert!(
            just_after > last_x,
            "C: probe must be right of the last candle"
        );
        assert!(st.apply(MarketAction::HoverMoved(just_after, 0.5)));
        let v = project_hover(&st);
        assert!(v.has_hover, "C: crosshair must stay visible past the data");
        assert!(v.hover_x > last_x, "C: line must leave the last candle's x");
        assert!(v.hover_x <= 1.0, "C: line stays inside the viewport");

        // D. Far into the empty right-hand area: still following, still visible.
        for fx in [last_x + 0.05, 0.8, 0.95] {
            let fx = fx.min(1.0);
            assert!(st.apply(MarketAction::HoverMoved(fx, 0.5)));
            let v = project_hover(&st);
            assert!(v.has_hover, "D: crosshair must not vanish in empty space");
            assert!((v.hover_x - fx).abs() < 1e-6, "D: line follows pointer");
        }

        // E. The right edge of the chart: the line stops at the viewport edge
        //    (and not one bar earlier).
        assert!(st.apply(MarketAction::HoverMoved(1.0, 0.5)));
        let v = project_hover(&st);
        assert!(
            (v.hover_x - 1.0).abs() < 1e-6,
            "E: line reaches the viewport edge"
        );
        assert!(v.hover_x > last_x);

        // F. The time badge keeps updating in the future area: one
        //    candle-width right of the newest bar is the next 15-minute
        //    interval, two widths the one after that.
        let last_time = st.bars.last().expect("bars").time.clone();
        let mut seen: Vec<String> = Vec::new();
        for widths in [1.0f32, 2.0, 4.0] {
            let fx = (last_x + widths * step_x).min(1.0);
            assert!(st.apply(MarketAction::HoverMoved(fx, 0.5)));
            let v = project_hover(&st);
            assert!(v.has_hover);
            assert!(
                !v.hover_time.is_empty(),
                "F: future area keeps a time badge"
            );
            assert_ne!(
                v.hover_time,
                format_crosshair_time(&last_time, &st.timeframe)
            );
            seen.push(v.hover_time);
        }
        // 15m steps from the newest bar (09:59): 1 width -> 10:14,
        // 2 -> 10:29, 4 -> 10:59.
        let step = timeframe_minutes(&st.timeframe).expect("15m");
        for (widths, expect) in [
            (1i64, "2 Jan 2024 10:14"),
            (2, "2 Jan 2024 10:29"),
            (4, "2 Jan 2024 10:59"),
        ] {
            let shifted = shift_stamp_minutes(&last_time, widths * step).expect("shift");
            assert_eq!(
                seen[widths as usize / 2],
                format_crosshair_time(&shifted, "15m")
            );
            assert_eq!(seen[widths as usize / 2], expect);
        }

        // G. Zoom/pan/timeframe are untouched by the fix: the line keeps
        //    following the pointer at every viewport, and bar facts stay bound
        //    to the bar under the pointer.
        assert!(st.apply(MarketAction::WheelZoom(0.5, -3.0)));
        for fx in [0.1f32, 0.5, 0.99] {
            assert!(st.apply(MarketAction::HoverMoved(fx, 0.4)));
            let v = project_hover(&st);
            assert!(
                (v.hover_x - fx).abs() < 1e-6,
                "G: follows the pointer after zoom"
            );
        }
        assert!(st.apply(MarketAction::HoverMoved(0.25, 0.5)));
        let zoom_bar = st.bars[st.hover.expect("hover").index].clone();
        let v = project_hover(&st);
        assert_eq!(
            v.hover_time,
            format_crosshair_time(&zoom_bar.time, &st.timeframe)
        );
        assert_eq!(v.hover_volume, fmt_int(zoom_bar.volume));
        // Pan (free until the newest bar hits the left edge): the viewport
        // change honestly drops the crosshair, and the next pointer report
        // behaves exactly like the first one - including in the empty right
        // space the pan opens up.
        assert!(st.apply(MarketAction::WheelPanX(0.2)));
        assert!(
            st.hover.is_none(),
            "G: a viewport change re-reports on move"
        );
        let data_end_after = {
            let slots = st.window_size().max(1) as f64;
            ((st.bars.len() as f64 - st.first) / slots).clamp(0.0, 1.0)
        };
        let probe = (((data_end_after + 1.0) / 2.0).min(1.0)) as f32;
        assert!(st.apply(MarketAction::HoverMoved(probe, 0.5)));
        let v = project_hover(&st);
        assert!(v.has_hover, "G: crosshair returns after a pan");
        assert!(
            (v.hover_x - probe).abs() < 1e-6,
            "G: still follows the pointer after a pan"
        );
    }

    /// Zoom acceptance (TradingView behaviour): whatever sits under the cursor
    /// stays at the same screen X. Measured through the canonical transform -
    /// the data coordinate under the cursor must be identical before and after
    /// every zoom, in both directions, at every cursor position (middle, both
    /// edges and the empty future area), with no cumulative drift.
    #[test]
    fn zoom_is_anchored_on_the_cursor_not_the_chart() {
        // 400 bars in a 200-slot window: 200 slots of empty space to the right
        // of the newest bar, so the future area is genuinely reachable.
        let fresh = || {
            let mut st = MarketState::default();
            st.set_bars("TEST", "15m", "NSE", bars(400));
            st.follow_latest = false;
            st.count = 200;
            st.first = 0.0;
            st
        };
        // Data coordinate under the cursor (inverse of `x_of`).
        let under = |st: &MarketState, fx: f32| st.first + f64::from(fx) * st.window_size() as f64;

        // A. Middle of the chart, zoom IN. The cursor sits exactly on a
        // candle's centre, so that candle must keep the same screen X.
        let mut st = fresh();
        let mid = 100usize;
        let fx = st.x_of(mid);
        let before = under(&st, fx);
        assert!(st.apply(MarketAction::WheelZoom(fx, -1.0)));
        assert!(
            (under(&st, fx) - before).abs() < 1e-9,
            "A: mid-chart anchor drifted by {}",
            under(&st, fx) - before
        );
        assert!(
            (st.x_of(mid) - fx).abs() < 1e-6,
            "A: that candle moved off the cursor ({} -> {})",
            fx,
            st.x_of(mid)
        );

        // B. Near the LEFT edge, cursor on a candle centre: repeated zoom
        //    in/out stays anchored.
        let mut st = fresh();
        let left = 4usize;
        let fx = st.x_of(left);
        for _ in 0..6 {
            let before = under(&st, fx);
            assert!(st.apply(MarketAction::WheelZoom(fx, -1.0)));
            assert!(
                (under(&st, fx) - before).abs() < 1e-9,
                "B: left-edge zoom-in drifted"
            );
            assert!(
                (st.x_of(left) - fx).abs() < 1e-6,
                "B: the left candle left the cursor"
            );
            let before = under(&st, fx);
            assert!(st.apply(MarketAction::WheelZoom(fx, 1.0)));
            assert!(
                (under(&st, fx) - before).abs() < 1e-9,
                "B: left-edge zoom-out drifted"
            );
        }

        // C. Near the RIGHT side (still on data), cursor on a candle centre:
        //    no jump toward the centre.
        let mut st = fresh();
        let right = 190usize;
        let fx = st.x_of(right);
        assert!(
            (fx - 0.95).abs() < 0.01,
            "C: fixture should sit near the right"
        );
        assert!(st.apply(MarketAction::WheelZoom(fx, -1.0)));
        assert!(
            (st.x_of(right) - fx).abs() < 1e-6,
            "C: right-side candle jumped ({} -> {})",
            fx,
            st.x_of(right)
        );
        assert!(
            st.x_of(right) > 0.9,
            "C: the anchored candle must stay near the cursor, not recentre"
        );

        // D. EMPTY future area, right of the newest bar: the exact viewport
        //    position under the cursor stays anchored in both directions.
        //    The window is parked so its right half has no bars at all.
        let future_state = || {
            let mut st = MarketState::default();
            st.set_bars("TEST", "15m", "NSE", bars(400));
            st.follow_latest = false;
            st.count = 200;
            st.first = 300.0;
            st
        };
        let st = future_state();
        assert!(
            st.first + st.window_size() as f64 > st.bars.len() as f64 + 50.0,
            "D: the fixture must have empty space to the right"
        );
        for fx in [0.7f32, 0.85, 0.95, 1.0] {
            let mut st = future_state();
            let before = under(&st, fx);
            assert!(st.apply(MarketAction::WheelZoom(fx, -1.0)), "D: zoom in");
            assert!(
                (under(&st, fx) - before).abs() < 1e-9,
                "D: future-area zoom-in drifted at fx={fx}"
            );
            let before = under(&st, fx);
            assert!(st.apply(MarketAction::WheelZoom(fx, 1.0)), "D: zoom out");
            assert!(
                (under(&st, fx) - before).abs() < 1e-9,
                "D: future-area zoom-out drifted at fx={fx}"
            );
        }

        // E. Repeated zoom in -> zoom out: zero accumulated horizontal drift.
        let mut st = fresh();
        let anchor = under(&st, 0.62);
        for _ in 0..10 {
            assert!(st.apply(MarketAction::WheelZoom(0.62, -1.0)));
            assert!(st.apply(MarketAction::WheelZoom(0.62, 1.0)));
        }
        assert!(
            (under(&st, 0.62) - anchor).abs() < 1e-9,
            "E: accumulated drift {}",
            under(&st, 0.62) - anchor
        );
        // And the round trip returns to the original scale and viewport.
        assert_eq!(st.window_size(), 200);
        assert!(
            (st.first - 0.0).abs() < 1e-9,
            "E: viewport did not round trip"
        );

        // The cap and the data edge still bound the view: a cursor at the far
        // left cannot drag the viewport before bar 0.
        let mut st = fresh();
        for _ in 0..40 {
            st.apply(MarketAction::WheelZoom(0.0, -1.0));
        }
        assert!(st.first >= 0.0, "the data edge must still bound the view");
    }

    /// The wheel direction contract is unchanged by the anchor fix: wheel UP
    /// (negative steps) zooms IN (fewer slots), wheel DOWN zooms OUT.
    #[test]
    fn zoom_direction_and_scale_contract_hold() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(4000));
        st.follow_latest = false;
        st.first = 500.0;
        let base = st.window_size();
        assert!(st.apply(MarketAction::WheelZoom(0.5, -1.0)));
        assert!(st.window_size() < base, "wheel up must zoom IN");
        assert!(st.apply(MarketAction::WheelZoom(0.5, 1.0)));
        assert!(
            st.window_size() >= base,
            "wheel down must zoom OUT (round trip back to the base scale)"
        );
    }

    #[test]
    fn future_area_time_badge_needs_no_invented_facts() {
        let mut st = MarketState::default();
        st.set_bars("TEST", "15m", "NSE", bars(60));
        st.follow_latest = false;
        st.first = 0.0;
        st.count = st.bars.len();
        // Far right of the data: the crosshair is there, the time badge says a
        // future interval, and nothing else is claimed.
        assert!(st.apply(MarketAction::HoverMoved(1.0, 0.5)));
        let v = project_hover(&st);
        assert!(v.has_hover);
        assert_eq!(v.hover_x, 1.0);
        assert_eq!(
            v.hover_time,
            format_crosshair_time("2024-01-02T10:14:00", "15m"),
            "one slot past the newest bar is the next 15 minutes"
        );
        // No bar is under the pointer, so no volume/OHLC is claimed for it.
        assert!(v.hover_volume.is_empty());
        // An unparseable timeframe leaves the badge empty rather than guessing.
        st.set_bars("TEST", "3mo", "NSE", bars(60));
        st.first = 0.0;
        st.count = st.bars.len();
        assert!(st.apply(MarketAction::HoverMoved(1.0, 0.5)));
        let v = project_hover(&st);
        assert!(v.has_hover);
        assert_eq!(v.hover_x, 1.0);
        assert!(v.hover_time.is_empty());
    }

    #[test]
    fn timeframe_minutes_and_stamp_shift_cover_the_whole_vocabulary() {
        assert_eq!(timeframe_minutes("1m"), Some(1));
        assert_eq!(timeframe_minutes("15m"), Some(15));
        assert_eq!(timeframe_minutes("45m"), Some(45));
        assert_eq!(timeframe_minutes("1h"), Some(60));
        assert_eq!(timeframe_minutes("4h"), Some(240));
        assert_eq!(timeframe_minutes("1D"), Some(1440));
        assert_eq!(timeframe_minutes("1W"), Some(10_080));
        assert_eq!(timeframe_minutes("3mo"), None);
        assert_eq!(timeframe_minutes(""), None);
        assert_eq!(timeframe_minutes("junk"), None);

        // Shape is preserved, minutes roll over, days roll over.
        assert_eq!(
            shift_stamp_minutes("2024-01-02T10:15:00", 15).as_deref(),
            Some("2024-01-02T10:30:00")
        );
        assert_eq!(
            shift_stamp_minutes("2024-01-02 10:15", 30).as_deref(),
            Some("2024-01-02 10:45")
        );
        assert_eq!(
            shift_stamp_minutes("2024-01-02T23:50:00", 20).as_deref(),
            Some("2024-01-03T00:10:00")
        );
        // Month / leap-year rollover.
        assert_eq!(
            shift_stamp_minutes("2024-02-28T23:30:00", 60).as_deref(),
            Some("2024-02-29T00:30:00")
        );
        assert_eq!(
            shift_stamp_minutes("2024-12-31T23:45:00", 30).as_deref(),
            Some("2025-01-01T00:15:00")
        );
        // Backwards works too (the same transform, negated).
        assert_eq!(
            shift_stamp_minutes("2024-01-03T00:10:00", -20).as_deref(),
            Some("2024-01-02T23:50:00")
        );
        // Unparseable input yields nothing rather than a fabricated stamp.
        assert_eq!(shift_stamp_minutes("garbage", 15), None);
        assert_eq!(shift_stamp_minutes("", 15), None);
    }

    #[test]
    fn download_panel_opens_on_market_watchlist_and_matches_left_order() {
        let mut st = MarketState::default();
        let snap = serde_json::json!({
            "symbols": [
                {"symbol": "ACUTAAS", "price": 1200.0, "change_pct": 0.4},
                {"symbol": "KAYNES", "price": 3200.0, "change_pct": -0.2},
                {"symbol": "AARTIIND", "price": 540.0, "change_pct": 1.1},
                {"symbol": "360ONE", "price": 980.0, "change_pct": 0.9},
                {"symbol": "KEC", "price": 490.0, "change_pct": 0.0}
            ],
            "strategy_stocks": [
                {"name": "OBR C1C4", "symbols": ["ACUTAAS", "KAYNES", "AARTIIND"]}
            ]
        });
        apply_snapshot_json(&mut st, &snap);
        st.restore_watchlist_settings(
            vec![("OBR Desk".into(), vec!["ACUTAAS".into(), "KAYNES".into()])],
            Some("OBR Desk".into()),
            None,
            vec!["KEC".into()],
        );
        st.interact("", MarketAction::SelectWatchlist("OBR Desk".into()));
        st.interact_download(mdownload::DownloadAction::Toggle);
        assert!(st.download.open);
        assert_eq!(st.download.watchlist_name, "OBR Desk");
        assert_eq!(st.download.symbols, vec!["ACUTAAS", "KAYNES"]);

        st.interact_download(mdownload::DownloadAction::SelectWatchlist(
            "OBR C1C4".into(),
        ));
        assert_eq!(st.download.watchlist_name, "OBR C1C4");
        assert_eq!(st.download.symbols, vec!["AARTIIND", "ACUTAAS", "KAYNES"]);

        st.interact(
            "",
            MarketAction::SelectWatchlist(ALL_SYMBOLS_WATCHLIST.into()),
        );
        let left_order: Vec<String> = st.listed_symbols().into_iter().map(|r| r.symbol).collect();
        assert_eq!(st.download.watchlist_name, ALL_SYMBOLS_WATCHLIST);
        assert_eq!(
            left_order,
            vec!["KEC", "360ONE", "AARTIIND", "ACUTAAS", "KAYNES"]
        );
        assert_eq!(st.download.symbols, left_order);

        st.interact("", MarketAction::SortDesc);
        let left_desc: Vec<String> = st.listed_symbols().into_iter().map(|r| r.symbol).collect();
        assert_eq!(
            left_desc,
            vec!["KEC", "KAYNES", "ACUTAAS", "AARTIIND", "360ONE"]
        );
        assert_eq!(st.download.symbols, left_desc);

        // Regression: empty custom stub `"OBR C1C4": []` must NOT shadow strategy `"OBR C1C4"`.
        st.restore_watchlist_settings(
            vec![("OBR C1C4".into(), Vec::new())],
            Some("OBR C1C4".into()),
            None,
            Vec::new(),
        );
        assert_eq!(
            st.full_watchlist_symbols("OBR C1C4"),
            vec!["KAYNES", "ACUTAAS", "AARTIIND"]
        );
        assert_eq!(st.download.symbols, vec!["KAYNES", "ACUTAAS", "AARTIIND"]);

        // Once backend multi-source options are present, opening Download or
        // syncing MARKET watchlists preserves Download's independent source.
        st.download.source_options = vec![
            crate::market_download::DlSourceOption {
                id: "NSE Symbols".into(),
                label: "NSE Symbols".into(),
                count_text: "(3,170)".into(),
                kind: "nse".into(),
                is_header: false,
            },
            crate::market_download::DlSourceOption {
                id: "VAYREN Symbols".into(),
                label: "VAYREN Symbols".into(),
                count_text: "(5)".into(),
                kind: "vayren".into(),
                is_header: false,
            },
        ];
        st.download.watchlist_name = "NSE Symbols".into();
        st.download.symbols = vec!["INFY".into(), "TCS".into(), "HDFCBANK".into()];
        st.download.total_available = Some(3);
        st.sync_download_from_market(true);
        assert_eq!(st.download.watchlist_name, "NSE Symbols");
        assert_eq!(st.download.symbols.len(), 3);
        let wire = st.download_watchlist_sync_wire();
        assert!(wire.contains("\"VAYREN Symbols\""));
        assert!(wire.contains("\"kind\":\"vayren\""));
    }

    #[test]
    fn universal_dummy_strategy_overlays_status_and_clearing() {
        let mut st = MarketState::default();
        let bars: Vec<serde_json::Value> = (0..10)
            .map(|i| {
                serde_json::json!({
                    "time": format!("2026-01-05T09:{:02}:00", 15 + i * 3),
                    "open": 100.0,
                    "high": 105.0,
                    "low": 98.0,
                    "close": 102.0,
                    "volume": 1000
                })
            })
            .collect();
        let snap = serde_json::json!({
            "symbols": [{"symbol": "TEXRAIL", "price": 102.0, "change_pct": 0.5}],
            "selected_symbol": "TEXRAIL",
            "timeframes": ["15m", "30m"],
            "timeframe": "30m",
            "bars": bars,
            "strategies": ["OBR C1C4", "DummyStrategy"],
            "indicators": {"DummyStrategy": true},
            "indicators_authoritative": true,
            "strategy_markers": [
                {"bar": 2, "price": 105.0, "kind": "UP_ARROW", "text": "DM", "layer": 60, "order": 0}
            ],
            "strategy_rays": [
                {"start": 2, "price": 98.0, "cap": 4, "layer": 30, "order": 1}
            ],
            "strategy_lines": [
                {"start_bar": 0, "end_bar": 2, "start_price": 102.0, "end_price": 104.0, "color": 4, "layer": 30, "order": 2, "wide": false, "owner": "DummyStrategy"}
            ],
            "strategy_text": [
                {"bar": 2, "price": 102.0, "text": "DUMMY TXT", "color": 0, "layer": 70, "order": 0, "owner": "DummyStrategy"}
            ],
            "strategy_status": {
                "visible": true,
                "strategy": "DummyStrategy",
                "symbol": "TEXRAIL",
                "timeframe": "30m",
                "runtime_status": "PLOTS_RENDERED",
                "events_generated": 4,
                "events_rendered": 4,
                "last_event_time": "2026-01-05T09:21:00",
                "last_error": "",
                "data_status": "READY (10 bars)",
                "message": "",
                "tone": "ok"
            }
        });
        apply_snapshot_json(&mut st, &snap);
        let v = project(&st);
        assert_eq!(st.strategy_markers.len(), 1);
        assert_eq!(st.strategy_rays.len(), 1);
        assert_eq!(st.strategy_lines.len(), 1);
        assert_eq!(st.strategy_text.len(), 1);
        assert!(v.plot_segments.len() >= 2, "ray + line segments rendered");
        assert_eq!(v.markers.len(), 2, "marker + standalone text rendered");
        assert!(st.strategy_status.visible);
        assert_eq!(st.strategy_status.strategy, "DummyStrategy");
        assert_eq!(st.strategy_status.events_generated, 4);
        assert_eq!(st.strategy_status.events_rendered, 4);
        assert_eq!(st.strategy_status.tone, "ok");

        // Hiding DummyStrategy hides its owned line + text in projection.
        assert!(st.apply(MarketAction::HideIndicator("DummyStrategy".to_string())));
        let hidden_v = project(&st);
        assert_eq!(hidden_v.markers.len(), 1);

        // Switching series (bars) clears stale lines/text/rays/markers.
        st.set_bars("INFY", "15m", "NSE", Vec::new());
        assert!(st.strategy_lines.is_empty());
        assert!(st.strategy_text.is_empty());
        assert!(st.strategy_rays.is_empty());
        assert!(st.strategy_markers.is_empty());

        // ClearIndicators resets indicators + overlays + status cleanly.
        apply_snapshot_json(&mut st, &snap);
        assert!(st.interact("indicator:clear", MarketAction::ClearIndicators));
        assert!(st.indicators.is_empty());
        assert!(st.strategy_lines.is_empty());
        assert!(!st.strategy_status.visible);
        assert_eq!(st.pending_actions, vec!["indicator:clear".to_string()]);
    }

    #[test]
    fn live_candle_delta_updates_provisional_closes_and_respects_pan_and_generation() {
        let mut st = MarketState::default();
        let snap = serde_json::json!({
            "selected_symbol": "ZEEL",
            "timeframe": "15m",
            "bars": [
                {"time": "2026-12-04 09:15:00", "open": 97.0, "high": 99.0, "low": 96.0, "close": 98.0, "volume": 900.0},
                {"time": "2026-12-04 09:30:00", "open": 98.0, "high": 100.0, "low": 97.5, "close": 99.0, "volume": 950.0},
                {"time": "2026-12-04 09:45:00", "open": 99.0, "high": 101.0, "low": 98.5, "close": 100.0, "volume": 980.0},
                {"time": "2026-12-04 10:00:00", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000.0},
                {"time": "2026-12-04 10:15:00", "open": 101.0, "high": 103.0, "low": 100.5, "close": 102.0, "volume": 1200.0},
                {"time": "2026-12-04 10:30:00", "open": 102.0, "high": 104.0, "low": 101.0, "close": 103.0, "volume": 1300.0},
                {"time": "2026-12-04 10:45:00", "open": 103.0, "high": 105.0, "low": 102.0, "close": 104.0, "volume": 1400.0},
            ],
            "live_candle": {
                "ok": true,
                "symbol": "ZEEL",
                "timeframe": "15m",
                "series_generation": 2,
                "connection_state": "LIVE",
                "market_open": true,
                "session_label": "OPEN",
                "candle_state": "PROVISIONAL",
                "volume_unverified": false,
                "gap_status": "",
                "missing_count": 0,
                "revision_status": "",
                "closed_bars": [],
                "provisional_bar": {
                    "time": "2026-12-04 11:00:00",
                    "open": 104.0,
                    "high": 106.0,
                    "low": 103.5,
                    "close": 105.5,
                    "volume": 500
                }
            }
        });
        apply_snapshot_json(&mut st, &snap);
        assert_eq!(st.bars.len(), 8);
        assert_eq!(st.live_series_gen, 2);
        assert_eq!(
            st.provisional_bar_time.as_deref(),
            Some("2026-12-04 11:00:00")
        );
        let v0 = project(&st);
        assert_eq!(v0.live_badge_label, "LIVE · PROVISIONAL");
        assert_eq!(v0.live_badge_tone, 1);
        assert!(v0.candles.last().unwrap().provisional);
        assert!(!v0.candles[0].provisional);
        assert!(v0.header_ohlc.contains("[PROVISIONAL]"));

        // Stale symbol or stale generation rejected cleanly.
        let stale_gen = serde_json::json!({
            "ok": true, "symbol": "ZEEL", "timeframe": "15m", "series_generation": 1,
            "connection_state": "OFFLINE", "market_open": true,
            "closed_bars": [], "provisional_bar": null
        });
        assert!(!st.apply_live_delta(&stale_gen).any_changed);
        let stale_sym = serde_json::json!({
            "ok": true, "symbol": "KEC", "timeframe": "15m", "series_generation": 3,
            "connection_state": "LIVE", "market_open": true,
            "closed_bars": [], "provisional_bar": null
        });
        assert!(!st.apply_live_delta(&stale_sym).any_changed);

        // Pan away from latest (`follow_latest = false`), then close 11:00 + open 11:15:
        // viewport `first` must NOT jump back to live edge!
        st.apply(MarketAction::WheelPanX(-1.0));
        assert!(!st.follow_latest);
        let panned_first = st.first;
        let rollover = serde_json::json!({
            "ok": true,
            "symbol": "ZEEL",
            "timeframe": "15m",
            "series_generation": 2,
            "connection_state": "LIVE",
            "market_open": true,
            "session_label": "OPEN",
            "candle_state": "PROVISIONAL",
            "closed_bars": [
                {"time": "2026-12-04 11:00:00", "open": 104.0, "high": 106.0, "low": 103.5, "close": 105.8, "volume": 750}
            ],
            "provisional_bar": {
                "time": "2026-12-04 11:15:00",
                "open": 105.8, "high": 106.5, "low": 105.2, "close": 106.1, "volume": 120
            }
        });
        let outcome = st.apply_live_delta(&rollover);
        assert!(outcome.any_changed && outcome.bars_changed && outcome.closed_arrived);
        assert_eq!(st.bars.len(), 9);
        assert_eq!(st.first, panned_first);
        assert!(!st.follow_latest);
        assert_eq!(
            st.provisional_bar_time.as_deref(),
            Some("2026-12-04 11:15:00")
        );
        assert!(
            !project_viewport(&st)
                .candles
                .iter()
                .rev()
                .nth(1)
                .unwrap()
                .provisional
        );

        // Market closed / gap status reflects honestly.
        let closed_gap = serde_json::json!({
            "ok": true, "symbol": "ZEEL", "timeframe": "15m", "series_generation": 2,
            "connection_state": "DISCONNECTED", "market_open": false, "session_label": "CLOSED",
            "candle_state": "MARKET_CLOSED", "gap_status": "GAP: 2 missing 15m slot(s)",
            "missing_count": 2, "closed_bars": [], "provisional_bar": null
        });
        assert!(st.apply_live_delta(&closed_gap).any_changed);
        assert_eq!(st.live_badge_label, "GAP");
        assert_eq!(st.live_badge_tone, 2);
        assert!(st.live_detail_message.contains("GAP: 2"));
    }

    #[test]
    fn recovery_health_ingests_storage_blocked_and_unrecoverable_split() {
        let mut st = MarketState::default();
        assert!(!st.recovery_health.panel_open);
        assert!(st.apply(MarketAction::ToggleRecoveryHealth(true)));
        assert!(st.recovery_health.panel_open);

        let snap = serde_json::json!({
            "symbol": "ZEEL",
            "timeframe": "15m",
            "bars": [
                {"time": "2026-12-04 09:15:00", "open": 100.0, "high": 102.0, "low": 99.5, "close": 101.0, "volume": 500.0}
            ],
            "recovery_health": {
                "ok": true,
                "symbol": "ZEEL",
                "overall_state": "STORAGE_BLOCKED",
                "overall_tone": 3,
                "complete": false,
                "storage_blocked": true,
                "last_received_tick": "2026-12-04 15:29:58",
                "last_buffered_candle": "2026-12-04 15:15:00",
                "last_locally_verified_candle": "2026-12-03 15:15:00",
                "last_successful_sync_at": "2026-12-03T15:31:00+05:30",
                "oldest_unacked_candle": "2026-12-04 09:15:00",
                "ec2_buffer_usage": "512.0 MiB / 512.0 MiB (100%)",
                "ec2_disk_reserve": "1.20 GiB free (reserve 2.00 GiB)",
                "fyers_lookback_label": "366d (>= 2025-12-06, chunk <= 60d / 99d max)",
                "pending_gaps_summary": "5 missing (2 recoverable, 3 >366d)",
                "recoverable_period": "2026-12-04..2026-12-04 (2 bars)",
                "unrecoverable_period": "2024-08-01..2024-08-01 (3 bars >366d)",
                "alert_message": "EC2 buffer stopped collecting: low disk reserve; unacked bars preserved.",
                "action_note": "Refused new buffering while unacked rows remain.",
                "collector_selection_active": false,
                "stages": [
                    {"name": "1. Live Tick Stream", "owner": "market_stream", "status": "ONLINE", "tone": 1, "detail": "tick 15:29:58"},
                    {"name": "2. EC2 Temp Buffer", "owner": "ec2_buffer", "status": "STORAGE_BLOCKED", "tone": 3, "detail": "512 MiB cap reached"}
                ]
            }
        });
        apply_snapshot_json(&mut st, &snap);
        assert!(st.recovery_health.panel_open);
        assert_eq!(st.recovery_health.overall_state, "STORAGE_BLOCKED");
        assert_eq!(st.recovery_health.overall_tone, 3);
        assert!(st.recovery_health.storage_blocked);
        assert!(!st.recovery_health.complete);
        assert!(!st.recovery_health.collector_selection_active);
        assert_eq!(st.recovery_health.stages.len(), 2);
        assert_eq!(st.recovery_health.stages[1].status, "STORAGE_BLOCKED");
        assert!(st.recovery_health.unrecoverable_period.contains(">366d"));

        let view = project(&st);
        assert!(view.recovery_health.panel_open);
        assert_eq!(view.recovery_health.overall_state, "STORAGE_BLOCKED");
        assert!(st.apply(MarketAction::ToggleRecoveryHealth(false)));
        assert!(!st.recovery_health.panel_open);
    }

    #[test]
    fn ray_levels_viewport_filtered_clustered_and_capped() {
        let mut st = MarketState::default();
        st.width_cap = 200;
        st.price_axis_h = 500.0;
        st.set_bars("S", "30m", "NSE", scale_bars());
        // Ended historical rays (bars 0..5, cap 5) do NOT intersect zoomed viewport [40..100).
        assert!(st.apply(MarketAction::WheelPanX(-0.2)));
        st.first = 40.0;
        st.count = 60;
        for i in 0..80 {
            st.strategy_rays.push(StrategyRay {
                start: 0,
                price: 155.0 + (i as f64) * 0.05,
                cap: 5,
                layer: 60,
                order: 0,
                semantic: String::new(),
            });
        }
        // In-viewport cluster of 4 rays within 1px of 160.0 + 10 distinct levels.
        for j in 0..4 {
            st.strategy_rays.push(StrategyRay {
                start: 50 + j,
                price: 160.0 + (j as f64) * 0.1,
                cap: -1,
                layer: 60,
                order: j,
                semantic: String::new(),
            });
        }
        for k in 0..10 {
            st.strategy_rays.push(StrategyRay {
                start: 60 + k,
                price: 145.0 + (k as f64) * 4.5,
                cap: -1,
                layer: 60,
                order: k % 4,
                semantic: String::new(),
            });
        }
        let view = project(&st);
        assert!(
            view.ray_levels.len() <= 6,
            "ray_levels must be capped at 6, got {}",
            view.ray_levels.len()
        );
        assert!(
            !view.ray_levels.iter().any(|r| r.label.contains("(+")),
            "clustered REF axis labels must show only the base price, without a (+N) suffix: {:?}",
            view.ray_levels
        );
    }

    #[test]
    fn marker_labels_deoverlap_via_tiers_newest_first_and_hover_reveals_details() {
        let mut st = MarketState::default();
        st.width_cap = 160;
        st.price_axis_h = 520.0;
        st.set_bars("TEST", "30m", "NSE", scale_bars());
        let b = (st.first as i32) + 10;
        st.strategy_markers = vec![
            StrategyMarker {
                bar: b,
                price: 170.0,
                kind: "UP_ARROW".to_string(),
                text: "OLD_OBR_ENTRY".to_string(),
                layer: 60,
                order: 0,
                semantic: String::new(),
            },
            StrategyMarker {
                bar: b,
                price: 170.0,
                kind: "TRIANGLE_BLUE".to_string(),
                text: "NEW_OBR_EOD".to_string(),
                layer: 60,
                order: 1,
                semantic: String::new(),
            },
        ];
        let view = project(&st);
        assert_eq!(view.markers.len(), 2, "both marker glyphs survive");
        let with_pills: Vec<&MarkerGlyph> = view.markers.iter().filter(|m| m.pill > 0).collect();
        // Both labels stay visible: the newest keeps the base tier, the
        // older colliding label shifts further from the anchor.
        assert_eq!(with_pills.len(), 2, "tiers keep every label visible");
        let newest = with_pills.iter().find(|m| m.label_verb == "E").unwrap();
        assert_eq!(newest.label_off, 0.0);
        let older = with_pills.iter().find(|m| m.label_verb == "BUY").unwrap();
        assert!(older.label.starts_with('@') && older.label.contains("170"));
        assert!(
            older.label_off > 0.0,
            "older label shifts: {}",
            older.label_off
        );

        // Hover at colliding candle reveals stacked details.
        let x_center = st.x_of(b as usize);
        assert!(st.apply(MarketAction::HoverMoved(x_center, 0.5)));
        let hv = project_hover(&st);
        assert!(hv.hover_details.contains("OLD_OBR_ENTRY"));
        assert!(hv.hover_details.contains("NEW_OBR_EOD"));
    }

    #[test]
    fn live_delta_syncs_candle_watchlist_and_drops_stale_seq() {
        let mut st = MarketState::default();
        st.symbols = vec![WatchEntry {
            symbol: "AVANTIFEED".to_string(),
            price: Some(600.0),
            change_pct: Some(0.0),
            trend: vec![595.0, 600.0],
        }];
        st.set_bars("AVANTIFEED", "15m", "NSE", scale_bars());
        let last_t = st.bars.last().unwrap().time.clone();

        let delta = serde_json::json!({
            "ok": true,
            "symbol": "AVANTIFEED",
            "timeframe": "15m",
            "series_generation": 2,
            "tick_seq": 10,
            "connection_state": "LIVE",
            "market_open": true,
            "candle_state": "PROVISIONAL",
            "last_ltp": 615.5,
            "prev_close": 600.0,
            "quote_change_pct": 2.58,
            "provisional_bar": {
                "time": last_t,
                "open": 600.0,
                "high": 616.0,
                "low": 599.5,
                "close": 615.5,
                "volume": 25000.0
            }
        });
        let out = st.apply_live_delta(&delta);
        assert!(out.any_changed);
        assert!(out.bars_changed);
        assert_eq!(out.watchlist_changed.as_deref(), Some("AVANTIFEED"));
        assert_eq!(st.bars.last().unwrap().close, 615.5);
        assert_eq!(st.symbols[0].price, Some(615.5));
        assert_eq!(st.symbols[0].change_pct, Some(2.58));

        // Out-of-order stale tick_seq must be dropped.
        let stale = serde_json::json!({
            "ok": true,
            "symbol": "AVANTIFEED",
            "timeframe": "15m",
            "series_generation": 2,
            "tick_seq": 9,
            "connection_state": "LIVE",
            "market_open": true,
            "last_ltp": 500.0,
            "provisional_bar": {
                "time": st.bars.last().unwrap().time,
                "open": 600.0,
                "high": 616.0,
                "low": 500.0,
                "close": 500.0,
                "volume": 25000.0
            }
        });
        let stale_out = st.apply_live_delta(&stale);
        assert!(!stale_out.any_changed);
        assert_eq!(st.bars.last().unwrap().close, 615.5);
    }

    #[test]
    fn countdown_boundary_wraps_and_handles_closed_stale_unverified() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "NSE", scale_bars());
        let end_ms = 1_765_080_000_000i64; // aligned boundary
        st.live_clock_offset_ms = 0;
        st.live_bucket_end_ms = end_ms;
        st.live_session_close_ms = end_ms + 3_600_000;
        st.live_timeframe_sec = 900;
        st.live_market_open = true;
        st.live_conn_state = "LIVE".to_string();

        assert_eq!(
            st.countdown_at(end_ms - 1_000),
            (true, "00:01".to_string(), true)
        );
        assert_eq!(st.countdown_at(end_ms), (true, "00:00".to_string(), true));
        assert_eq!(
            st.countdown_at(end_ms + 1_000),
            (true, "14:59".to_string(), true)
        );
        assert_eq!(
            st.countdown_at(end_ms + 3_600_000),
            (true, "CLOSED".to_string(), false)
        );

        st.live_conn_state = "STALE".to_string();
        assert_eq!(
            st.countdown_at(end_ms - 5_000),
            (true, "STALE".to_string(), false)
        );
        st.live_conn_state = "OFFLINE".to_string();
        assert_eq!(
            st.countdown_at(end_ms - 5_000),
            (true, "OFFLINE".to_string(), false)
        );
        st.live_session_label = "UNVERIFIED_SESSION".to_string();
        assert_eq!(
            st.countdown_at(end_ms - 5_000),
            (true, "UNVERIFIED".to_string(), false)
        );
    }

    #[test]
    fn needs_older_bars_tracks_left_pan_and_live_edge_reset() {
        let mut st = MarketState::default();
        st.set_bars("S", "15m", "NSE", bars(1500));
        st.bars_has_older = true;
        assert!(st.follow_latest);
        assert!(st.needs_older_bars().is_none());

        st.first = 20.0;
        st.follow_latest = false;
        assert_eq!(
            st.needs_older_bars(),
            Some(("S".to_string(), "15m".to_string(), 1500))
        );

        assert!(st.apply(MarketAction::ResetView));
        assert!(st.follow_latest);
        assert!(st.needs_older_bars().is_none());
        assert_eq!(st.first, st.anchor_first(1500, st.count) as f64);
    }

    #[test]
    fn volume_indicator_lifecycle_dedupe_resize_ma_and_unverified() {
        let mut st = MarketState::default();
        st.set_bars("SAGILITY", "15m", "BSE", scale_bars());

        // Popup offers Volume without breaking strategy-only exclusion invariants.
        assert!(st.apply(MarketAction::IndicatorPopup(true)));
        let v_popup = project(&st);
        assert!(v_popup
            .popup_rows
            .iter()
            .any(|r| r.kind == "item" && r.name == "Volume"));
        assert!(st.apply(MarketAction::IndicatorPopup(false)));

        // Adding Volume twice / by alias never duplicates and populates default settings.
        assert!(st.apply(MarketAction::AddIndicator("Volume".to_string())));
        assert!(st.apply(MarketAction::AddIndicator("Vol".to_string())));
        assert_eq!(st.indicators.len(), 1);
        assert_eq!(st.indicators[0].id, "volume");
        assert_eq!(st.indicators[0].name, "Vol");
        assert!(st.volume_attached());
        assert!(st.volume_visible());
        assert!(!st.has_strategy_indicators());

        // Resize clamps to [VOLUME_PANE_MIN_H, VOLUME_PANE_MAX_H] and updates settings row.
        assert!(st.apply(MarketAction::ResizeVolumePane(12.0)));
        assert_eq!(st.volume_pane_height(), VOLUME_PANE_MIN_H);
        assert!(st.apply(MarketAction::ResizeVolumePane(400.0)));
        assert_eq!(st.volume_pane_height(), VOLUME_PANE_MAX_H);
        assert!(st.apply(MarketAction::ResizeVolumePane(138.0)));
        assert_eq!(st.volume_pane_height(), 138.0);

        // Enable Volume MA(3) and verify continuous normalized MA segments + hover readout.
        assert!(st.apply(MarketAction::SettingsPopup(true, "Vol".to_string())));
        assert!(st.apply(MarketAction::SettingsEdit("ma_length".to_string(), 3.0)));
        assert!(st.apply(MarketAction::ApplyIndicatorSettings(
            "Vol".to_string(),
            r#"{"ma_length":3}"#.to_string()
        )));
        let v_ma = project(&st);
        assert!(v_ma.volume_attached);
        assert!(v_ma.volume_visible);
        assert_eq!(v_ma.volume_pane_height, 138.0);
        assert_eq!(v_ma.volume_ma_length, 3);
        assert!(!v_ma.volume_segments.is_empty());
        assert_eq!(v_ma.last_vol_ma, fmt_int(1000.0));

        // Hover inside Volume pane reports synced candle volume + hover_in_volume without fake price.
        assert!(st.apply(MarketAction::HoverVolumeMoved(0.5, 0.4)));
        let hv = project_hover(&st);
        assert!(hv.has_hover);
        assert!(hv.hover_in_volume);
        assert!(hv.hover_price.is_empty());
        assert_eq!(hv.hover_volume, fmt_int(1000.0));
        assert_eq!(hv.hover_volume_axis, fmt_volume(1000.0));
        assert_eq!(hv.hover_vol_ma, fmt_int(1000.0));

        // Unverified live provisional candle suppresses bar drawing and surfaces UNVERIFIED.
        let last_time = st.bars.last().unwrap().time.clone();
        st.provisional_bar_time = Some(last_time);
        st.live_volume_unverified = true;
        let v_unv = project(&st);
        let last_pt = v_unv.candles.last().unwrap();
        assert!(last_pt.vol_unverified);
        assert_eq!(last_pt.volume, 0.0);
        assert!(v_unv.last_volume_unverified);
        assert_eq!(v_unv.last_volume, "UNVERIFIED");

        // Hide -> keeps attached, visible=false; Remove -> clears completely.
        assert!(st.apply(MarketAction::HideIndicator("Vol".to_string())));
        let v_hidden = project(&st);
        assert!(v_hidden.volume_attached);
        assert!(!v_hidden.volume_visible);
        assert!(st.apply(MarketAction::RemoveIndicator("Vol".to_string())));
        let v_removed = project(&st);
        assert!(!v_removed.volume_attached);
        assert!(!v_removed.volume_visible);
    }

    #[test]
    fn stale_snapshot_cannot_resurrect_removed_volume_or_revert_pane_height() {
        let mut st = MarketState::default();
        st.set_bars("SAGILITY", "15m", "BSE", scale_bars());
        assert!(st.apply(MarketAction::AddIndicator("Volume".to_string())));
        assert!(st.apply(MarketAction::ResizeVolumePane(150.0)));
        assert_eq!(st.volume_pane_height(), 150.0);

        // User removes Volume; a snapshot built BEFORE the remove wire landed
        // still carries the Volume row and the old pane height.
        assert!(st.apply(MarketAction::RemoveIndicator("Vol".to_string())));
        assert!(!st.volume_attached());
        let stale: serde_json::Value = serde_json::from_str(
            r#"{"indicator_rows":[
                  {"id":"volume","name":"Vol","visible":true,"order":0,"available":true,"error":""}],
                "indicator_params":{"Vol":[
                  {"key":"pane_height","label":"Pane Height (px)","value":92.0,"min":56.0,"max":240.0,"step":4.0,"decimals":0},
                  {"key":"ma_length","label":"Volume MA Length","value":0.0,"min":0.0,"max":200.0,"step":1.0,"decimals":0},
                  {"key":"bar_opacity","label":"Bar Opacity (%)","value":85.0,"min":25.0,"max":100.0,"step":5.0,"decimals":0}]}}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &stale);
        assert!(
            !st.volume_attached(),
            "stale snapshot must not resurrect a locally removed Volume"
        );

        // Re-add: pane returns with the user's local height; a stale-params
        // snapshot afterwards still cannot snap it back to 92.
        assert!(st.apply(MarketAction::AddIndicator("Volume".to_string())));
        assert!(st.volume_attached());
        apply_snapshot_json(&mut st, &stale);
        assert_eq!(st.volume_pane_height(), 150.0);

        // Duplicate spellings in one snapshot collapse to a single entry.
        let dupes: serde_json::Value = serde_json::from_str(
            r#"{"indicator_rows":[
                  {"id":"volume","name":"Volume","visible":true,"order":0,"available":true,"error":""},
                  {"id":"","name":"Vol","visible":true,"order":1,"available":true,"error":""}]}"#,
        )
        .unwrap();
        apply_snapshot_json(&mut st, &dupes);
        assert_eq!(
            st.indicators.iter().filter(|e| is_volume_entry(e)).count(),
            1,
            "duplicate Volume rows must collapse to one"
        );
    }

    #[test]
    fn volume_alias_entry_hides_settings_and_removes_by_any_spelling() {
        let mut st = MarketState::default();
        st.set_bars("SAGILITY", "15m", "BSE", scale_bars());
        // A row restored under the legacy long spelling.
        st.indicators.push(IndicatorEntry {
            id: "volume".to_string(),
            name: "Volume".to_string(),
            visible: true,
            order: 0,
            available: true,
            error: String::new(),
        });
        assert!(st.apply(MarketAction::HideIndicator("Vol".to_string())));
        assert!(!st.volume_visible());
        assert!(st.apply(MarketAction::SettingsPopup(true, "Vol".to_string())));
        assert!(st.settings_open);
        assert!(st.apply(MarketAction::SettingsPopup(false, "Vol".to_string())));
        assert!(st.apply(MarketAction::ToggleIndicatorVisible("Volume".to_string())));
        assert!(st.volume_visible());
        assert!(st.apply(MarketAction::RemoveIndicator("Volume".to_string())));
        assert!(!st.volume_attached());
    }

    #[test]
    fn chart_14_defects_backtest_lifecycle_scale_crosshair_volume_and_pan() {
        // P01: honest loading / no-trades / error states when performance is None.
        let mut st = MarketState::default();
        st.set_bars("TEST", "30m", "NSE", bars(200));
        st.strategy_status = StrategyStatus {
            visible: true,
            strategy: "OBR C1C4".to_string(),
            strategy_id: "obr-c1c4".to_string(),
            runtime_status: "DATA_LOADING".to_string(),
            ..Default::default()
        };
        let v_load = project(&st);
        assert!(v_load.performance.visible && v_load.performance.loading);
        assert_eq!(v_load.performance.message, "Calculating backtest…");

        st.strategy_status.runtime_status = "PLOTS_RENDERED".to_string();
        let v_no_trades = project(&st);
        assert!(v_no_trades.performance.visible && !v_no_trades.performance.loading);
        assert_eq!(v_no_trades.performance.message, "No completed trades");

        st.strategy_status.runtime_status = "STRATEGY_ERROR".to_string();
        st.strategy_status.last_error = "Bad input".to_string();
        assert_eq!(project(&st).performance.message, "Bad input");

        // P03: RemoveIndicator clears performance & strategy overlays, keeps LIVE overlays.
        st.apply(MarketAction::AddIndicator("OBR C1C4".to_string()));
        st.apply(MarketAction::AddIndicator("Vol".to_string()));
        st.performance = Some(StrategyPerformance {
            name: "OBR C1C4".to_string(),
            days: 120,
            wins: 40,
            losses: 20,
            closed_trades: 60,
            ..Default::default()
        });
        st.live_positions.push(LivePositionRow {
            symbol: "TEST".to_string(),
            quantity: 10.0,
            avg_price: 100.0,
        });
        assert!(st.apply(MarketAction::RemoveIndicator("OBR C1C4".to_string())));
        assert!(st.performance.is_none());
        assert!(st.strategy_status.strategy_id.is_empty());
        assert_eq!(st.live_positions.len(), 1);
        assert!(st.indicators.iter().any(is_volume_entry));

        // Stale snapshot for removed strategy must NOT resurrect performance.
        let stale_snap = serde_json::json!({
            "selected_symbol": "TEST",
            "timeframe": "30m",
            "strategy_status": {
                "visible": true,
                "strategy": "OBR C1C4",
                "strategy_id": "obr-c1c4",
                "runtime_status": "PLOTS_RENDERED"
            },
            "strategy_performance": {"name": "OBR C1C4", "days": 120, "wins": 40, "losses": 20}
        });
        apply_snapshot_json(&mut st, &stale_snap);
        assert!(st.performance.is_none());

        // P04: 100 add/remove/re-add cycles for strategy & Volume + stale removed guard.
        for _ in 0..100 {
            assert!(st.apply(MarketAction::AddIndicator("OBR C1C4".to_string())));
            assert!(st.indicators.iter().any(|e| e.name == "OBR C1C4"));
            let stale_rm = serde_json::json!({
                "selected_symbol": "TEST",
                "timeframe": "30m",
                "removed_indicators": ["OBR C1C4"],
                "indicator_rows": [{"id": "volume", "name": "Vol", "visible": true, "order": 0}]
            });
            apply_snapshot_json(&mut st, &stale_rm);
            assert!(
                st.indicators.iter().any(|e| e.name == "OBR C1C4"),
                "pending re-add must survive stale removed_indicators reply"
            );
            assert!(st.apply(MarketAction::RemoveIndicator("OBR C1C4".to_string())));
            assert!(!st.indicators.iter().any(|e| e.name == "OBR C1C4"));
        }
        for _ in 0..100 {
            assert!(st.apply(MarketAction::RemoveIndicator("Vol".to_string())));
            assert!(st.apply(MarketAction::AddIndicator("Vol".to_string())));
            assert_eq!(
                st.indicators.iter().filter(|e| is_volume_entry(e)).count(),
                1
            );
        }

        // P08 + P14: Rs 2,000 -> Rs 30 transition with horizontal wobble never locks Y scale,
        // and Identity crosshair price matches projected frame instead of stale hover.price.
        let mut mixed: Vec<MarketBar> = Vec::with_capacity(400);
        for i in 0..400 {
            let base = if i < 150 { 29.0 } else { 2000.0 };
            mixed.push(MarketBar {
                time: format!(
                    "2020-{:02}-{:02}T{:02}:15:00",
                    (i / 280) + 1,
                    ((i / 10) % 28) + 1,
                    9 + (i % 6)
                ),
                open: base,
                high: base + if i < 150 { 3.0 } else { 40.0 },
                low: base - if i < 150 { 2.0 } else { 30.0 },
                close: base + 1.0,
                volume: if i == 1 { 0.0 } else { 121_998.0 },
            });
        }
        st.set_bars("HIST", "30m", "NSE", mixed);
        st.live_conn_state = "LIVE".to_string();
        st.live_market_open = true;
        st.live_badge_label = "LIVE".to_string();
        assert!(st.apply(MarketAction::HoverMoved(0.5, 0.5)));
        let (hi_lo, hi_hi) = st.price_range();
        assert!(hi_lo > 1500.0 && hi_hi > 2000.0);

        // Pan back with slight vertical wobble (2% of height) -> must NOT lock price_manual.
        assert!(st.apply(MarketAction::DragStart(0.1, 0.5)));
        assert!(st.apply(MarketAction::DragMove(0.9, 0.52)));
        assert!(st.price_manual.is_none());
        assert!(st.apply(MarketAction::DragEnd));

        st.first = 0.0;
        st.count = 100;
        st.follow_latest = false;
        assert!(st.apply(MarketAction::HoverMoved(0.5, 0.5)));
        // Simulate stale cached hover.price (e.g. from an earlier Y range) and
        // prove project_hover computes Identity crosshair price from `frame`.
        st.hover.as_mut().unwrap().price = 45.46;
        let (lo_lo, lo_hi) = st.price_range();
        assert!(
            lo_lo < 30.0 && lo_hi < 40.0,
            "auto-scale must fit Rs 29 bars"
        );
        let hv = project_hover(&st);
        let expected_mid = lo_hi - 0.5 * (lo_hi - lo_lo);
        let parsed: f64 = hv.hover_price.replace(',', "").parse().unwrap();
        assert!(
            (parsed - expected_mid).abs() < 0.1,
            "crosshair price must read projected frame, got {parsed} vs {expected_mid}"
        );
        // P13: historical pan never mutates live connection status.
        assert_eq!(st.live_conn_state, "LIVE");
        assert!(st.live_market_open);
        assert_eq!(st.live_badge_label, "LIVE");

        // P09: 100 zoom + 100 pan cycles keep >= 6 bars visible; <5 bar dataset keeps all bars.
        for _ in 0..100 {
            st.apply(MarketAction::WheelZoom(0.5, -1.0));
            st.apply(MarketAction::WheelPanX(-0.5));
        }
        assert!(st.visible_window().len() >= 6);
        assert!(st.apply(MarketAction::ResetView));
        assert!(st.price_manual.is_none());
        st.set_bars("TINY", "30m", "NSE", bars(4));
        st.apply(MarketAction::WheelPanX(-2.0));
        assert_eq!(st.visible_window().len(), 4);

        // P12: exact compact formatting + hover exact volume detail.
        assert_eq!(fmt_volume(999_995.0), "1M");
        assert_eq!(fmt_volume(0.0), "0");
        st.set_bars("VOL", "30m", "NSE", bars(20));
        assert!(st.apply(MarketAction::HoverVolumeMoved(0.5, 0.5)));
        let vol_hv = project_hover(&st);
        assert!(vol_hv.hover_details.starts_with("Vol: "));
        let idx = st.hover.as_ref().unwrap().index;
        assert_eq!(vol_hv.hover_volume_axis, fmt_volume(st.bars[idx].volume));
    }

    #[test]
    fn symbol_switch_never_leaks_stale_chart_or_performance_all_14_scenarios() {
        fn load_stock(st: &mut MarketState, sym: &str, tf: &str, base: f64, profit: f64) {
            let mut stock_bars = bars(40);
            for (i, b) in stock_bars.iter_mut().enumerate() {
                b.open = base + i as f64;
                b.high = base + i as f64 + 2.0;
                b.low = base + i as f64 - 1.0;
                b.close = base + i as f64 + 1.0;
            }
            let payload = serde_json::json!({
                "selected_symbol": sym,
                "timeframe": tf,
                "exchange": "NSE",
                "bars": stock_bars.iter().map(|b| serde_json::json!({
                    "time": b.time, "open": b.open, "high": b.high,
                    "low": b.low, "close": b.close, "volume": b.volume
                })).collect::<Vec<_>>(),
                "strategy_markers": [
                    {"bar": 35, "price": base + 35.0, "kind": "arrow_down", "text": format!("SELL {base}"), "semantic_style": "entry_sell"}
                ],
                "strategy_rays": [
                    {"start": 30, "price": base + 32.0, "cap": 5, "semantic_style": "reference_high"}
                ],
                "strategy_status": {
                    "visible": true, "strategy": "OBR C1C4", "strategy_id": "obr-c1c4",
                    "symbol": sym, "timeframe": tf, "runtime_status": "PLOTS_RENDERED",
                    "events_generated": 1, "events_rendered": 1
                },
                "strategy_performance": {
                    "name": "OBR C1C4", "direction": "SELL", "profit": profit,
                    "loss": -10.0, "wins": 5, "losses": 2, "win_pct": 71.4,
                    "profit_factor": profit / 10.0, "expectancy": (profit - 10.0) / 7.0,
                    "current_losing_streak": 0, "max_losing_streak": 1,
                    "days": 100, "no_trade_days": 20, "total_tested_days": 500,
                    "closed_trades": 7, "status": "OK"
                }
            });
            apply_snapshot_json(st, &payload);
        }

        fn assert_no_foreign_data(
            view: &MarketView,
            forbidden_profit: &str,
            forbidden_price: &str,
        ) {
            if !view.performance.rows.is_empty() {
                assert_ne!(view.performance.rows[0].value, forbidden_profit);
            }
            assert!(!view.header_ohlc.contains(forbidden_price));
            assert!(view
                .markers
                .iter()
                .all(|m| !m.label.contains(forbidden_price)));
        }

        let mut st = MarketState::default();
        st.timeframes = vec!["15m".into(), "30m".into(), "1h".into()];
        st.apply(MarketAction::AddIndicator("OBR C1C4".into()));

        // Scenarios 1, 2, 3: exact video pairs IFCI->DCW, CRAMC->KAYNES, IFCI->AVANTIFEED.
        for (from, to, f_px, f_prof) in [
            ("IFCI", "DCW", 40.0, 111.0),
            ("CRAMC", "KAYNES", 1200.0, 222.0),
            ("IFCI", "AVANTIFEED", 40.0, 333.0),
        ] {
            load_stock(&mut st, from, "30m", f_px, f_prof);
            assert_eq!(project(&st).symbol_title, from);
            assert_eq!(
                project(&st).performance.rows[0].value,
                format!("+{f_prof:.2}")
            );

            // Intermediate frame immediately after click (before backend reply).
            assert!(st.apply(MarketAction::SelectSymbol(to.into())));
            let inter = project(&st);
            assert_eq!(inter.symbol_title, to);
            if st.bars_stale {
                assert!(!inter.has_data);
                assert!(inter.candles.is_empty());
                assert!(inter.markers.is_empty());
                assert!(inter.plot_segments.is_empty());
                assert!(inter.performance.rows.is_empty());
                assert!(inter.performance.loading);
                assert_eq!(inter.header_ohlc, "—");
            }
            assert_no_foreign_data(&inter, &format!("+{f_prof:.2}"), &format!("{f_px}"));
        }

        // Scenario 4 & 9: A -> B -> A cached instant restore + uncached B loading.
        let mut st2 = MarketState::default();
        st2.timeframes = vec!["15m".into(), "30m".into(), "1h".into()];
        st2.apply(MarketAction::AddIndicator("OBR C1C4".into()));
        load_stock(&mut st2, "IFCI", "30m", 40.0, 123.0);
        assert!(st2.apply(MarketAction::SelectSymbol("DCW".into())));
        assert!(st2.bars_stale);
        assert!(!project(&st2).has_data);
        load_stock(&mut st2, "DCW", "30m", 200.0, 456.0);
        assert!(st2.apply(MarketAction::SelectSymbol("IFCI".into())));
        // Valid cached IFCI displays immediately with zero stale DCW data.
        let cached_ifci = project(&st2);
        assert!(!st2.bars_stale);
        assert!(cached_ifci.has_data);
        assert_eq!(cached_ifci.symbol_title, "IFCI");
        assert_eq!(cached_ifci.performance.rows[0].value, "+123.00");
        assert_no_foreign_data(&cached_ifci, "+456.00", "200");

        // Scenarios 6, 7, 8: switch during load/backtest + delayed out-of-order reply rejected.
        assert!(st2.apply(MarketAction::SelectSymbol("KAYNES".into())));
        let stale_ifci_viewport = serde_json::json!({
            "symbol": "IFCI",
            "timeframe": "30m",
            "strategy_performance": {"name": "OBR C1C4", "direction": "SELL", "profit": 999.0},
            "strategy_status": {
                "visible": true, "strategy": "OBR C1C4", "strategy_id": "obr-c1c4",
                "symbol": "IFCI", "timeframe": "30m", "runtime_status": "PLOTS_RENDERED"
            },
            "strategy_markers": [{"bar": 5, "price": 42.0, "kind": "arrow_down", "text": "SELL 40"}]
        });
        apply_snapshot_json(&mut st2, &stale_ifci_viewport);
        let after_stale = project(&st2);
        assert!(after_stale.performance.rows.is_empty());
        assert!(after_stale.markers.is_empty());
        assert_eq!(after_stale.header_ohlc, "—");

        // Scenario 10: switching to a stock with zero bars.
        apply_snapshot_json(
            &mut st2,
            &serde_json::json!({
                "selected_symbol": "NODATA", "timeframe": "30m", "bars": [], "status": "empty"
            }),
        );
        let nodata = project(&st2);
        assert!(!nodata.has_data);
        assert!(nodata.candles.is_empty());
        assert!(nodata.performance.rows.is_empty());

        // Scenario 11: calculation failure shows error, never previous stock performance.
        load_stock(&mut st2, "DCW", "30m", 200.0, 456.0);
        assert!(st2.apply(MarketAction::SelectSymbol("BROKEN".into())));
        apply_snapshot_json(
            &mut st2,
            &serde_json::json!({
                "selected_symbol": "BROKEN",
                "timeframe": "30m",
                "bars": [{"time": "2026-06-10T09:15:00", "open": 50.0, "high": 51.0,
                          "low": 49.0, "close": 50.5, "volume": 100.0}],
                "strategy_status": {
                    "visible": true, "strategy": "OBR C1C4", "strategy_id": "obr-c1c4",
                    "symbol": "BROKEN", "timeframe": "30m", "runtime_status": "STRATEGY_ERROR",
                    "last_error": "boom"
                }
            }),
        );
        let broken = project(&st2);
        assert!(broken.performance.rows.is_empty());
        assert_eq!(broken.performance.message, "boom");

        // Scenario 12: timeframe switch during stock switch rejects wrong-tf response.
        assert!(st2.apply(MarketAction::SelectTimeframe("1h".into())));
        assert!(st2.bars_stale);
        assert!(project(&st2).performance.rows.is_empty());
        apply_snapshot_json(
            &mut st2,
            &serde_json::json!({
                "symbol": "BROKEN",
                "timeframe": "30m",
                "strategy_performance": {"name": "OBR C1C4", "direction": "SELL", "profit": 777.0}
            }),
        );
        assert!(project(&st2).performance.rows.is_empty());

        // Scenario 13: strategy removal & reapply invalidates cache and clears stale perf.
        load_stock(&mut st2, "IFCI", "30m", 40.0, 123.0);
        assert!(st2.apply(MarketAction::RemoveIndicator("OBR C1C4".into())));
        assert!(st2.series_cache.is_empty());
        assert!(project(&st2).performance.rows.is_empty());
        assert!(st2.apply(MarketAction::AddIndicator("OBR C1C4".into())));
        assert!(st2.apply(MarketAction::SelectSymbol("DCW".into())));
        assert!(st2.bars_stale);
        assert!(project(&st2).performance.rows.is_empty());

        // Scenarios 5 & 14: 100 consecutive switches + 21 & 530 symbols + P50/P95/P99.
        let mut st_perf = MarketState::default();
        st_perf.timeframes = vec!["15m".into(), "30m".into()];
        let syms_530: Vec<String> = (0..530).map(|i| format!("SYM{i:03}")).collect();
        st_perf.symbols = syms_530
            .iter()
            .map(|s| WatchEntry {
                symbol: s.clone(),
                price: Some(100.0),
                change_pct: Some(0.5),
                trend: vec![99.0, 100.0],
            })
            .collect();
        st_perf.apply(MarketAction::AddIndicator("OBR C1C4".into()));
        load_stock(&mut st_perf, "SYM000", "30m", 100.0, 50.0);

        let mut select_us = Vec::with_capacity(530);
        let mut bad_frames = 0usize;
        for step in 0..100 {
            let sym = &syms_530[step % 21];
            let t0 = std::time::Instant::now();
            st_perf.apply(MarketAction::SelectSymbol(sym.clone()));
            let v = project(&st_perf);
            select_us.push(t0.elapsed().as_micros());
            if v.symbol_title != *sym
                || (st_perf.bars_stale && (v.has_data || !v.performance.rows.is_empty()))
            {
                bad_frames += 1;
            }
            if step % 3 == 0 {
                load_stock(
                    &mut st_perf,
                    sym,
                    "30m",
                    100.0 + step as f64,
                    50.0 + step as f64,
                );
            }
        }
        assert_eq!(
            st_perf.series_cache.len().min(SERIES_CACHE_CAP),
            st_perf.series_cache.len()
        );
        for sym in &syms_530 {
            let t0 = std::time::Instant::now();
            st_perf.apply(MarketAction::SelectSymbol(sym.clone()));
            let v = project_viewport(&st_perf);
            select_us.push(t0.elapsed().as_micros());
            if v.symbol_title != *sym
                || (st_perf.bars_stale && (v.has_data || !v.performance.rows.is_empty()))
            {
                bad_frames += 1;
            }
        }
        assert_eq!(bad_frames, 0);
        select_us.sort_unstable();
        let n = select_us.len();
        eprintln!(
            "TASK_A_BENCH samples={} p50_us={} p95_us={} p99_us={} cache_len={} bad_frames={}",
            n,
            select_us[n / 2],
            select_us[(n * 95) / 100],
            select_us[(n * 99) / 100],
            st_perf.series_cache.len(),
            bad_frames,
        );
    }
}
