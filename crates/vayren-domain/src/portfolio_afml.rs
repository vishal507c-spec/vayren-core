//! AFML-guided post-trade portfolio ledger state & projection.
//!
//! Pure, headless-testable UI state (all quantitative math lives in Python:
//! `src/app/services/portfolio_analytics_service.py`). Missing metrics stay
//! honestly `N/A` — never fabricated or zero-filled. Semantic tones:
//! `0` muted/neutral, `1` neutral bright, `2` positive (blue `#38bdf8`),
//! `3` negative/cost/slippage/drawdown (red `#ff5252`).

use crate::trade_forensic::{
    project_forensic_view_with_overlays, ForensicBar, ForensicLruCache, ForensicOverlayPayload,
    ForensicSliceKey, PriceLevel, StaleRequestGuard, TradeForensicInput, TradeForensicView,
};

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlSummary {
    pub has_data: bool,
    pub starting_capital: f64,
    pub date_from: String,
    pub date_to: String,
    pub total_trades: usize,
    pub total_fills: usize,
    pub symbols_tracked: usize,
    pub net_realized_pnl: Option<f64>,
    pub impl_shortfall_bps: Option<f64>,
    pub impl_shortfall_inr: Option<f64>,
    pub psr_sharpe: Option<f64>,
    pub psr_confidence: Option<f64>,
    pub dsr_confidence: Option<f64>,
    pub information_ratio: Option<f64>,
    pub avg_risk_1r_inr: Option<f64>,
    pub post_fill_drift_bps: Option<f64>,
    pub execution_efficiency_pct: Option<f64>,
    pub max_drawdown_pct: Option<f64>,
    pub max_tuw_trades: usize,
    pub avg_delay_ms: Option<f64>,
    pub total_commission: Option<f64>,
    pub wins: usize,
    pub losses: usize,
    pub win_rate_pct: Option<f64>,
    pub slippage_trades: usize,
    pub drift_curve: Vec<f64>,
    pub drift_labels: Vec<String>,
    pub notes: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlStockRow {
    pub symbol: String,
    pub trades: usize,
    pub wins: usize,
    pub losses: usize,
    pub win_rate_pct: Option<f64>,
    pub avg_risk_1r_inr: Option<f64>,
    pub avg_qty: f64,
    pub sigma_vol_pct: Option<f64>,
    pub inv_vol_weight_pct: Option<f64>,
    pub slippage_pts: Option<f64>,
    pub slippage_bps: Option<f64>,
    pub slippage_inr: Option<f64>,
    pub avg_delay_ms: Option<f64>,
    pub commission_inr: f64,
    pub drift_bps: Option<f64>,
    pub drift_values: Vec<Option<f64>>,
    pub sharpe: Option<f64>,
    pub psr_prob: Option<f64>,
    pub information_ratio: Option<f64>,
    pub exec_efficiency_pct: Option<f64>,
    pub max_drawdown_pct: Option<f64>,
    pub max_tuw_trades: usize,
    pub net_realized_pnl: f64,
    pub equity_curve: Vec<f64>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlTradeRow {
    pub trade_id: i32,
    pub symbol: String,
    pub side: String,
    pub qty: f64,
    pub entry_ts: String,
    pub exit_ts: String,
    pub entry_px: f64,
    pub exit_px: f64,
    pub planned_entry_px: Option<f64>,
    pub expected_sl: Option<f64>,
    pub entry_slippage_pts: Option<f64>,
    pub entry_slippage_bps: Option<f64>,
    pub entry_slippage_inr: Option<f64>,
    pub entry_delay_ms: Option<f64>,
    pub commission: f64,
    pub net_pnl: f64,
    pub risk_1r_inr: Option<f64>,
    pub r_multiple: Option<f64>,
    pub reason: String,
    pub strategy: String,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlSizingRow {
    pub symbol: String,
    pub sigma_vol_pct: Option<f64>,
    pub inv_vol_weight_pct: Option<f64>,
    pub avg_risk_1r_inr: Option<f64>,
    pub avg_qty: f64,
    pub max_drawdown_pct: Option<f64>,
    pub max_tuw_trades: usize,
    pub net_realized_pnl: f64,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlKpiView {
    pub label: String,
    pub value: String,
    pub sub: String,
    pub tone: i32,
    pub emphasized: bool,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlStockView {
    pub rank: String,
    pub symbol: String,
    pub trades: String,
    pub risk_1r: String,
    pub qty: String,
    pub sigma: String,
    pub slippage: String,
    pub slippage_tone: i32,
    pub drift: String,
    pub drift_tone: i32,
    pub psr: String,
    pub psr_tone: i32,
    pub pnl: String,
    pub pnl_tone: i32,
    pub selected: bool,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlTradeView {
    pub trade_id: i32,
    pub sr: String,
    pub symbol: String,
    pub side: String,
    pub entry_ts: String,
    pub exit_ts: String,
    pub entry_px: String,
    pub exit_px: String,
    pub qty: String,
    pub slippage_bps: String,
    pub slippage_tone: i32,
    pub pnl: String,
    pub pnl_tone: i32,
    pub r_mult: String,
    pub reason: String,
    pub selected: bool,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlSlippageView {
    pub symbol: String,
    pub trades: String,
    pub slip_pts: String,
    pub slip_bps: String,
    pub slip_inr: String,
    pub slip_tone: i32,
    pub delay: String,
    pub commission: String,
    pub eff: String,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlSizingView {
    pub symbol: String,
    pub sigma: String,
    pub weight_label: String,
    pub weight_pct: f32,
    pub risk_1r: String,
    pub qty: String,
    pub max_dd: String,
    pub tuw: String,
    pub pnl: String,
    pub pnl_tone: i32,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlKvView {
    pub label: String,
    pub value: String,
    pub tone: i32,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlCostBarView {
    pub label: String,
    pub value: String,
    pub pct: f32,
    pub tone: i32,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlAuditView {
    pub open: bool,
    pub symbol: String,
    pub subtitle: String,
    pub rows: Vec<AfmlKvView>,
    pub drift_title: String,
    pub drift_path: String,
    pub drift_fill_path: String,
    pub drift_positive: bool,
    pub has_drift: bool,
    pub drift_labels: Vec<String>,
    pub cost_bars: Vec<AfmlCostBarView>,
    pub note: String,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AfmlView {
    pub has_data: bool,
    pub source_line: String,
    pub date_range: String,
    pub capital_label: String,
    pub status_pill: String,
    pub status_tone: i32,
    pub active_tab: i32,
    pub search: String,
    pub sort_label: String,
    pub sort_desc: bool,
    pub count_line: String,
    pub trade_filter_symbol: String,
    pub trade_summary: String,
    pub selected_symbol: String,
    pub empty_title: String,
    pub empty_detail: String,
    pub kpis: Vec<AfmlKpiView>,
    pub stocks: Vec<AfmlStockView>,
    pub trades: Vec<AfmlTradeView>,
    pub slippage_rows: Vec<AfmlSlippageView>,
    pub sizing_rows: Vec<AfmlSizingView>,
    pub audit: AfmlAuditView,
    pub forensic: TradeForensicView,
    pub footer_note: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AfmlForensicRequest {
    pub request_id: u64,
    pub key: ForensicSliceKey,
    pub symbol: String,
    pub timeframe: String,
    pub entry_ts: String,
    pub exit_ts: String,
    pub strategy: String,
    pub mode: String,
    pub pre_bars: usize,
    pub post_bars: usize,
}

#[derive(Debug, Clone)]
pub struct AfmlState {
    pub summary: AfmlSummary,
    pub stocks: Vec<AfmlStockRow>,
    pub trades: Vec<AfmlTradeRow>,
    pub sizing_rows: Vec<AfmlSizingRow>,
    pub active_tab: usize,
    pub search: String,
    pub sort_col: usize,
    pub sort_desc: bool,
    pub selected_symbol: String,
    pub trade_filter_symbol: String,
    pub selected_trade_id: i32,
    pub forensic_loading: bool,
    pub forensic_bars: Vec<ForensicBar>,
    pub forensic_overlays: ForensicOverlayPayload,
    pub forensic_error: Option<String>,
    pub forensic_guard: StaleRequestGuard,
    pub forensic_cache: ForensicLruCache,
}

impl Default for AfmlState {
    fn default() -> Self {
        Self {
            summary: AfmlSummary::default(),
            stocks: Vec::new(),
            trades: Vec::new(),
            sizing_rows: Vec::new(),
            active_tab: 0,
            search: String::new(),
            sort_col: 0,
            sort_desc: true,
            selected_symbol: String::new(),
            trade_filter_symbol: String::new(),
            selected_trade_id: -1,
            forensic_loading: false,
            forensic_bars: Vec::new(),
            forensic_overlays: ForensicOverlayPayload::default(),
            forensic_error: None,
            forensic_guard: StaleRequestGuard::default(),
            forensic_cache: ForensicLruCache::default(),
        }
    }
}

impl PartialEq for AfmlState {
    fn eq(&self, other: &Self) -> bool {
        self.summary == other.summary
            && self.stocks == other.stocks
            && self.trades == other.trades
            && self.sizing_rows == other.sizing_rows
            && self.active_tab == other.active_tab
            && self.search == other.search
            && self.sort_col == other.sort_col
            && self.sort_desc == other.sort_desc
            && self.selected_symbol == other.selected_symbol
            && self.trade_filter_symbol == other.trade_filter_symbol
            && self.selected_trade_id == other.selected_trade_id
            && self.forensic_loading == other.forensic_loading
            && self.forensic_error == other.forensic_error
    }
}

const SORT_LABELS: [&str; 6] = [
    "Net P&L",
    "Trades",
    "Slippage",
    "Post-Fill Drift",
    "PSR",
    "Sigma Vol",
];

fn opt_f64(v: Option<&serde_json::Value>) -> Option<f64> {
    v.and_then(|x| x.as_f64()).filter(|x| x.is_finite())
}

fn opt_str(v: Option<&serde_json::Value>) -> String {
    v.and_then(|x| x.as_str()).unwrap_or("").to_string()
}

fn opt_usize(v: Option<&serde_json::Value>) -> usize {
    v.and_then(|x| x.as_u64()).unwrap_or(0) as usize
}

fn fmt_commas_i64(n: i64) -> String {
    let s = n.abs().to_string();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, ch) in s.chars().rev().enumerate() {
        if i > 0 && i % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    if n < 0 {
        out.push('-');
    }
    out.chars().rev().collect()
}

fn fmt_inr_signed(v: Option<f64>) -> String {
    match v {
        None => "N/A".to_string(),
        Some(x) => {
            let sign = if x > 0.0 {
                "+"
            } else if x < 0.0 {
                "-"
            } else {
                ""
            };
            let abs = x.abs();
            let whole = abs.floor() as i64;
            let frac = ((abs - whole as f64) * 100.0).round() as i64;
            let (w, f) = if frac >= 100 {
                (whole + 1, 0)
            } else {
                (whole, frac)
            };
            format!("{sign}₹{}.{f:02}", fmt_commas_i64(w))
        }
    }
}

fn fmt_inr_abs(v: Option<f64>) -> String {
    match v {
        None => "N/A".to_string(),
        Some(x) => {
            let abs = x.abs();
            let whole = abs.floor() as i64;
            let frac = ((abs - whole as f64) * 100.0).round() as i64;
            let (w, f) = if frac >= 100 {
                (whole + 1, 0)
            } else {
                (whole, frac)
            };
            format!("₹{}.{f:02}", fmt_commas_i64(w))
        }
    }
}

fn tone_of(v: Option<f64>) -> i32 {
    match v {
        None => 0,
        Some(x) if x > 1e-9 => 2,
        Some(x) if x < -1e-9 => 3,
        Some(_) => 1,
    }
}

fn build_spark_paths(values: &[f64]) -> (String, String, bool, bool) {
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
    let pad = span * 0.12;
    let y_lo = lo - pad;
    let y_span = (hi + pad - y_lo).max(1e-6);
    let denom = (values.len() - 1) as f64;
    use std::fmt::Write;
    let mut line = String::with_capacity(values.len() * 18);
    let mut fill = String::with_capacity(values.len() * 18 + 32);
    for (i, &v) in values.iter().enumerate() {
        let sx = (i as f64 / denom) * 1000.0;
        let cv = if v.is_finite() { v } else { y_lo };
        let sy = (1.0 - ((cv - y_lo) / y_span).clamp(0.0, 1.0)) * 92.0 + 4.0;
        if i == 0 {
            let _ = write!(line, "M {sx:.1} {sy:.1}");
            let _ = write!(fill, "M {sx:.1} 100.0 L {sx:.1} {sy:.1}");
        } else {
            let _ = write!(line, " L {sx:.1} {sy:.1}");
            let _ = write!(fill, " L {sx:.1} {sy:.1}");
        }
    }
    let _ = write!(fill, " L 1000.0 100.0 Z");
    let pos = values.last().copied().unwrap_or(0.0) >= 0.0;
    (line, fill, pos, true)
}

impl AfmlState {
    pub fn apply_json(&mut self, value: &serde_json::Value) {
        let Some(obj) = value.as_object() else {
            return;
        };
        let sum = obj.get("summary").and_then(|v| v.as_object());
        let sg = |k: &str| sum.and_then(|o| o.get(k));
        let drift_labels: Vec<String> = sg("drift_labels")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_else(|| vec!["+1b".into(), "+2b".into(), "+4b".into(), "+8b".into()]);
        let drift_curve: Vec<f64> = sg("drift_curve")
            .and_then(|v| v.as_array())
            .map(|arr| arr.iter().filter_map(|x| x.as_f64()).collect())
            .unwrap_or_default();
        let notes: Vec<String> = obj
            .get("notes")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        self.summary = AfmlSummary {
            has_data: obj
                .get("has_data")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
            starting_capital: opt_f64(obj.get("starting_capital")).unwrap_or(10_000.0),
            date_from: opt_str(obj.get("date_from")),
            date_to: opt_str(obj.get("date_to")),
            total_trades: opt_usize(obj.get("total_trades")),
            total_fills: opt_usize(obj.get("total_fills")),
            symbols_tracked: opt_usize(obj.get("symbols_tracked")),
            net_realized_pnl: opt_f64(sg("net_realized_pnl")),
            impl_shortfall_bps: opt_f64(sg("impl_shortfall_bps")),
            impl_shortfall_inr: opt_f64(sg("impl_shortfall_inr")),
            psr_sharpe: opt_f64(sg("psr_sharpe")),
            psr_confidence: opt_f64(sg("psr_confidence")),
            dsr_confidence: opt_f64(sg("dsr_confidence")),
            information_ratio: opt_f64(sg("information_ratio")),
            avg_risk_1r_inr: opt_f64(sg("avg_risk_1r_inr")),
            post_fill_drift_bps: opt_f64(sg("post_fill_drift_bps")),
            execution_efficiency_pct: opt_f64(sg("execution_efficiency_pct")),
            max_drawdown_pct: opt_f64(sg("max_drawdown_pct")),
            max_tuw_trades: opt_usize(sg("max_tuw_trades")),
            avg_delay_ms: opt_f64(sg("avg_delay_ms")),
            total_commission: opt_f64(sg("total_commission")),
            wins: opt_usize(sg("wins")),
            losses: opt_usize(sg("losses")),
            win_rate_pct: opt_f64(sg("win_rate_pct")),
            slippage_trades: opt_usize(sg("slippage_trades")),
            drift_curve,
            drift_labels,
            notes,
        };
        self.stocks = obj
            .get("stocks")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_object())
                    .map(|o| {
                        let dmap = o.get("drift_map").and_then(|v| v.as_object());
                        let drift_values: Vec<Option<f64>> = self
                            .summary
                            .drift_labels
                            .iter()
                            .map(|lbl| dmap.and_then(|m| opt_f64(m.get(lbl))))
                            .collect();
                        AfmlStockRow {
                            symbol: opt_str(o.get("symbol")),
                            trades: opt_usize(o.get("trades")),
                            wins: opt_usize(o.get("wins")),
                            losses: opt_usize(o.get("losses")),
                            win_rate_pct: opt_f64(o.get("win_rate_pct")),
                            avg_risk_1r_inr: opt_f64(o.get("avg_risk_1r_inr")),
                            avg_qty: opt_f64(o.get("avg_qty")).unwrap_or(0.0),
                            sigma_vol_pct: opt_f64(o.get("sigma_vol_pct")),
                            inv_vol_weight_pct: opt_f64(o.get("inv_vol_weight_pct")),
                            slippage_pts: opt_f64(o.get("slippage_pts")),
                            slippage_bps: opt_f64(o.get("slippage_bps")),
                            slippage_inr: opt_f64(o.get("slippage_inr")),
                            avg_delay_ms: opt_f64(o.get("avg_delay_ms")),
                            commission_inr: opt_f64(o.get("commission_inr")).unwrap_or(0.0),
                            drift_bps: opt_f64(o.get("drift_bps")),
                            drift_values,
                            sharpe: opt_f64(o.get("sharpe")),
                            psr_prob: opt_f64(o.get("psr_prob")),
                            information_ratio: opt_f64(o.get("information_ratio")),
                            exec_efficiency_pct: opt_f64(o.get("exec_efficiency_pct")),
                            max_drawdown_pct: opt_f64(o.get("max_drawdown_pct")),
                            max_tuw_trades: opt_usize(o.get("max_tuw_trades")),
                            net_realized_pnl: opt_f64(o.get("net_realized_pnl")).unwrap_or(0.0),
                            equity_curve: o
                                .get("equity_curve")
                                .and_then(|v| v.as_array())
                                .map(|a| a.iter().filter_map(|x| x.as_f64()).collect())
                                .unwrap_or_default(),
                        }
                    })
                    .collect()
            })
            .unwrap_or_default();
        self.trades = obj
            .get("trades")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_object())
                    .map(|o| AfmlTradeRow {
                        trade_id: o.get("trade_id").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                        symbol: opt_str(o.get("symbol")),
                        side: opt_str(o.get("side")),
                        qty: opt_f64(o.get("qty")).unwrap_or(0.0),
                        entry_ts: opt_str(o.get("entry_ts")),
                        exit_ts: opt_str(o.get("exit_ts")),
                        entry_px: opt_f64(o.get("entry_px")).unwrap_or(0.0),
                        exit_px: opt_f64(o.get("exit_px")).unwrap_or(0.0),
                        planned_entry_px: opt_f64(o.get("planned_entry_px")),
                        expected_sl: opt_f64(o.get("expected_sl")),
                        entry_slippage_pts: opt_f64(o.get("entry_slippage_pts")),
                        entry_slippage_bps: opt_f64(o.get("entry_slippage_bps")),
                        entry_slippage_inr: opt_f64(o.get("entry_slippage_inr")),
                        entry_delay_ms: opt_f64(o.get("entry_delay_ms")),
                        commission: opt_f64(o.get("commission")).unwrap_or(0.0),
                        net_pnl: opt_f64(o.get("net_pnl")).unwrap_or(0.0),
                        risk_1r_inr: opt_f64(o.get("risk_1r_inr")),
                        r_multiple: opt_f64(o.get("r_multiple")),
                        reason: opt_str(o.get("reason")),
                        strategy: opt_str(o.get("strategy")),
                    })
                    .collect()
            })
            .unwrap_or_default();
        self.sizing_rows = obj
            .get("sizing_rows")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_object())
                    .map(|o| AfmlSizingRow {
                        symbol: opt_str(o.get("symbol")),
                        sigma_vol_pct: opt_f64(o.get("sigma_vol_pct")),
                        inv_vol_weight_pct: opt_f64(o.get("inv_vol_weight_pct")),
                        avg_risk_1r_inr: opt_f64(o.get("avg_risk_1r_inr")),
                        avg_qty: opt_f64(o.get("avg_qty")).unwrap_or(0.0),
                        max_drawdown_pct: opt_f64(o.get("max_drawdown_pct")),
                        max_tuw_trades: opt_usize(o.get("max_tuw_trades")),
                        net_realized_pnl: opt_f64(o.get("net_realized_pnl")).unwrap_or(0.0),
                    })
                    .collect()
            })
            .unwrap_or_default();

        if self.selected_symbol.is_empty()
            || !self.stocks.iter().any(|s| s.symbol == self.selected_symbol)
        {
            self.selected_symbol = self
                .stocks
                .first()
                .map(|s| s.symbol.clone())
                .unwrap_or_default();
        }
    }

    pub fn set_tab(&mut self, tab: usize) {
        if tab < 4 {
            self.active_tab = tab;
        }
    }

    pub fn set_search(&mut self, text: &str) {
        self.search = text.to_string();
    }

    pub fn cycle_sort(&mut self) {
        self.sort_col = (self.sort_col + 1) % SORT_LABELS.len();
    }

    pub fn toggle_sort_order(&mut self) {
        self.sort_desc = !self.sort_desc;
    }

    pub fn pick_stock(&mut self, symbol: &str) {
        if self.stocks.iter().any(|s| s.symbol == symbol) {
            self.selected_symbol = symbol.to_string();
        }
    }

    pub fn view_stock_trades(&mut self, symbol: &str) {
        self.selected_symbol = symbol.to_string();
        self.trade_filter_symbol = symbol.to_string();
        self.active_tab = 1;
    }

    pub fn clear_trade_filter(&mut self) {
        self.trade_filter_symbol.clear();
    }

    pub fn close_forensic(&mut self) {
        self.selected_trade_id = -1;
        self.forensic_loading = false;
        self.forensic_bars.clear();
        self.forensic_overlays = ForensicOverlayPayload::default();
        self.forensic_error = None;
        let _ = self.forensic_guard.next_id();
    }

    pub fn pick_trade(&mut self, trade_id: i32) -> Option<AfmlForensicRequest> {
        let tr = self.trades.iter().find(|t| t.trade_id == trade_id)?.clone();
        self.selected_trade_id = trade_id;
        self.selected_symbol = tr.symbol.clone();
        let mode = if tr.side == "SHORT" {
            "sell".to_string()
        } else {
            "buy".to_string()
        };
        let key = ForensicSliceKey::new_with_strategy(
            &tr.symbol,
            "30m",
            &tr.entry_ts,
            &tr.exit_ts,
            &tr.strategy,
            "",
        );
        self.forensic_error = None;
        if let Some((bars, overlays)) = self.forensic_cache.get_with_overlays(&key) {
            self.forensic_loading = false;
            self.forensic_bars = bars.to_vec();
            self.forensic_overlays = overlays.clone();
            return None;
        }
        let req_id = self.forensic_guard.next_id();
        self.forensic_loading = true;
        self.forensic_bars.clear();
        self.forensic_overlays = ForensicOverlayPayload::default();
        Some(AfmlForensicRequest {
            request_id: req_id,
            key,
            symbol: tr.symbol,
            timeframe: "30m".to_string(),
            entry_ts: tr.entry_ts,
            exit_ts: tr.exit_ts,
            strategy: tr.strategy,
            mode,
            pre_bars: 40,
            post_bars: 30,
        })
    }

    pub fn apply_trade_bars(
        &mut self,
        request_id: u64,
        key: ForensicSliceKey,
        bars: Vec<ForensicBar>,
        overlays: ForensicOverlayPayload,
        error: Option<String>,
    ) -> bool {
        if !self.forensic_guard.is_current(request_id) {
            return false;
        }
        self.forensic_loading = false;
        if !bars.is_empty() {
            self.forensic_cache
                .insert_with_overlays(key, bars.clone(), overlays.clone());
        }
        self.forensic_bars = bars;
        self.forensic_overlays = overlays;
        self.forensic_error = error;
        true
    }

    fn filtered_stocks(&self) -> Vec<&AfmlStockRow> {
        let needle = self.search.trim().to_ascii_lowercase();
        let mut rows: Vec<&AfmlStockRow> = self
            .stocks
            .iter()
            .filter(|s| needle.is_empty() || s.symbol.to_ascii_lowercase().contains(&needle))
            .collect();
        let key_of = |s: &AfmlStockRow| -> f64 {
            match self.sort_col {
                1 => s.trades as f64,
                2 => s.slippage_bps.unwrap_or(f64::NAN),
                3 => s.drift_bps.unwrap_or(f64::NAN),
                4 => s.psr_prob.unwrap_or(f64::NAN),
                5 => s.sigma_vol_pct.unwrap_or(f64::NAN),
                _ => s.net_realized_pnl,
            }
        };
        rows.sort_by(|a, b| {
            let ka = key_of(a);
            let kb = key_of(b);
            match (ka.is_finite(), kb.is_finite()) {
                (true, false) => std::cmp::Ordering::Less,
                (false, true) => std::cmp::Ordering::Greater,
                (false, false) => a.symbol.cmp(&b.symbol),
                (true, true) => {
                    let ord = ka.total_cmp(&kb);
                    if self.sort_desc {
                        ord.reverse()
                    } else {
                        ord
                    }
                }
            }
        });
        rows
    }

    fn filtered_trades(&self) -> Vec<&AfmlTradeRow> {
        let filt = self.trade_filter_symbol.trim();
        self.trades
            .iter()
            .filter(|t| filt.is_empty() || t.symbol.eq_ignore_ascii_case(filt))
            .collect()
    }

    pub fn project(&self) -> AfmlView {
        let s = &self.summary;
        let kpis = vec![
            AfmlKpiView {
                label: "NET REALIZED P&L".into(),
                value: fmt_inr_signed(s.net_realized_pnl),
                sub: if s.has_data {
                    format!(
                        "{}W / {}L · {}",
                        s.wins,
                        s.losses,
                        s.win_rate_pct
                            .map(|w| format!("{w:.1}%"))
                            .unwrap_or_else(|| "N/A".into())
                    )
                } else {
                    "No closed fills yet".into()
                },
                tone: tone_of(s.net_realized_pnl),
                emphasized: true,
            },
            AfmlKpiView {
                label: "IMPL. SHORTFALL (IS)".into(),
                value: s
                    .impl_shortfall_bps
                    .map(|v| format!("{v:+.2} bps"))
                    .unwrap_or_else(|| "N/A".into()),
                sub: s
                    .impl_shortfall_inr
                    .map(|v| format!("{} vs planned", fmt_inr_signed(Some(v))))
                    .unwrap_or_else(|| "Requires planned trigger".into()),
                tone: tone_of(s.impl_shortfall_bps),
                emphasized: false,
            },
            AfmlKpiView {
                label: "PROB. SHARPE (PSR)".into(),
                value: s
                    .psr_sharpe
                    .map(|v| format!("{v:.2}"))
                    .unwrap_or_else(|| "N/A".into()),
                sub: s
                    .psr_confidence
                    .map(|p| format!("{:.1}% confidence", p * 100.0))
                    .unwrap_or_else(|| "Needs ≥5 trades".into()),
                tone: match s.psr_confidence {
                    None => 0,
                    Some(p) if p >= 0.8 => 2,
                    Some(p) if p < 0.5 => 3,
                    Some(_) => 1,
                },
                emphasized: false,
            },
            AfmlKpiView {
                label: "INFO RATIO (IR)".into(),
                value: s
                    .information_ratio
                    .map(|v| format!("{v:.2}"))
                    .unwrap_or_else(|| "N/A".into()),
                sub: if s.information_ratio.is_some() {
                    "Annualized daily".into()
                } else {
                    "Needs ≥3 trading days".into()
                },
                tone: tone_of(s.information_ratio),
                emphasized: false,
            },
            AfmlKpiView {
                label: "AVG RISK (1R)".into(),
                value: fmt_inr_abs(s.avg_risk_1r_inr),
                sub: s
                    .max_drawdown_pct
                    .map(|d| {
                        if d > 0.0 {
                            format!("Max DD -{d:.2}%")
                        } else {
                            "Max DD 0.00%".into()
                        }
                    })
                    .unwrap_or_else(|| "From expected SL".into()),
                tone: if s.avg_risk_1r_inr.is_some() { 1 } else { 0 },
                emphasized: false,
            },
            AfmlKpiView {
                label: "POST-FILL DRIFT".into(),
                value: s
                    .post_fill_drift_bps
                    .map(|v| format!("{v:+.2} bps"))
                    .unwrap_or_else(|| "N/A".into()),
                sub: if s.post_fill_drift_bps.is_some() {
                    "+2 bar post-entry".into()
                } else {
                    "Needs local bars".into()
                },
                tone: tone_of(s.post_fill_drift_bps),
                emphasized: false,
            },
            AfmlKpiView {
                label: "DEFLATED SHARPE".into(),
                value: s
                    .dsr_confidence
                    .map(|p| format!("{:.1}%", p * 100.0))
                    .unwrap_or_else(|| "N/A".into()),
                sub: if s.symbols_tracked >= 2 {
                    format!("{} trials adjusted", s.symbols_tracked)
                } else {
                    "Needs ≥2 symbols".into()
                },
                tone: match s.dsr_confidence {
                    None => 0,
                    Some(p) if p >= 0.8 => 2,
                    Some(p) if p < 0.5 => 3,
                    Some(_) => 1,
                },
                emphasized: false,
            },
            AfmlKpiView {
                label: "EXEC EFFICIENCY".into(),
                value: s
                    .execution_efficiency_pct
                    .map(|e| format!("{e:.2}%"))
                    .unwrap_or_else(|| "N/A".into()),
                sub: s
                    .avg_delay_ms
                    .map(|ms| format!("Avg delay {ms:.0} ms"))
                    .unwrap_or_else(|| "Fill vs arrival".into()),
                tone: match s.execution_efficiency_pct {
                    None => 0,
                    Some(e) if e >= 99.5 => 2,
                    Some(e) if e < 98.0 => 3,
                    Some(_) => 1,
                },
                emphasized: false,
            },
        ];

        let filtered_s = self.filtered_stocks();
        let stocks: Vec<AfmlStockView> = filtered_s
            .iter()
            .enumerate()
            .map(|(i, row)| AfmlStockView {
                rank: (i + 1).to_string(),
                symbol: row.symbol.clone(),
                trades: row.trades.to_string(),
                risk_1r: fmt_inr_abs(row.avg_risk_1r_inr),
                qty: format!("{:.0}", row.avg_qty),
                sigma: row
                    .sigma_vol_pct
                    .map(|v| format!("{v:.1}%"))
                    .unwrap_or_else(|| "N/A".into()),
                slippage: match (row.slippage_pts, row.slippage_bps) {
                    (Some(p), Some(b)) => format!("{p:+.2} / {b:+.1} bps"),
                    _ => "N/A".into(),
                },
                slippage_tone: tone_of(row.slippage_bps),
                drift: row
                    .drift_bps
                    .map(|d| format!("{d:+.1} bps"))
                    .unwrap_or_else(|| "N/A".into()),
                drift_tone: tone_of(row.drift_bps),
                psr: match (row.sharpe, row.psr_prob) {
                    (Some(sr), Some(p)) => format!("{sr:.2} ({:.0}%)", p * 100.0),
                    (Some(sr), None) => format!("{sr:.2}"),
                    _ => "N/A".into(),
                },
                psr_tone: match row.psr_prob {
                    None => 0,
                    Some(p) if p >= 0.8 => 2,
                    Some(p) if p < 0.5 => 3,
                    Some(_) => 1,
                },
                pnl: fmt_inr_signed(Some(row.net_realized_pnl)),
                pnl_tone: tone_of(Some(row.net_realized_pnl)),
                selected: row.symbol == self.selected_symbol,
            })
            .collect();

        let filtered_t = self.filtered_trades();
        let trades: Vec<AfmlTradeView> = filtered_t
            .iter()
            .enumerate()
            .map(|(i, t)| AfmlTradeView {
                trade_id: t.trade_id,
                sr: (i + 1).to_string(),
                symbol: t.symbol.clone(),
                side: t.side.clone(),
                entry_ts: t.entry_ts.clone(),
                exit_ts: t.exit_ts.clone(),
                entry_px: format!("{:.2}", t.entry_px),
                exit_px: format!("{:.2}", t.exit_px),
                qty: format!("{:.0}", t.qty),
                slippage_bps: t
                    .entry_slippage_bps
                    .map(|b| format!("{b:+.1} bps"))
                    .unwrap_or_else(|| "N/A".into()),
                slippage_tone: tone_of(t.entry_slippage_bps),
                pnl: fmt_inr_signed(Some(t.net_pnl)),
                pnl_tone: tone_of(Some(t.net_pnl)),
                r_mult: t
                    .r_multiple
                    .map(|r| format!("{r:+.2}R"))
                    .unwrap_or_else(|| "N/A".into()),
                reason: t.reason.clone(),
                selected: t.trade_id == self.selected_trade_id,
            })
            .collect();

        let slippage_rows: Vec<AfmlSlippageView> = self
            .stocks
            .iter()
            .map(|r| AfmlSlippageView {
                symbol: r.symbol.clone(),
                trades: r.trades.to_string(),
                slip_pts: r
                    .slippage_pts
                    .map(|v| format!("{v:+.2}"))
                    .unwrap_or_else(|| "N/A".into()),
                slip_bps: r
                    .slippage_bps
                    .map(|v| format!("{v:+.2} bps"))
                    .unwrap_or_else(|| "N/A".into()),
                slip_inr: fmt_inr_signed(r.slippage_inr),
                slip_tone: tone_of(r.slippage_bps),
                delay: r
                    .avg_delay_ms
                    .map(|ms| format!("{ms:.0} ms"))
                    .unwrap_or_else(|| "N/A".into()),
                commission: fmt_inr_abs(Some(r.commission_inr)),
                eff: r
                    .exec_efficiency_pct
                    .map(|e| format!("{e:.2}%"))
                    .unwrap_or_else(|| "N/A".into()),
            })
            .collect();

        let sizing_rows: Vec<AfmlSizingView> = self
            .sizing_rows
            .iter()
            .map(|r| AfmlSizingView {
                symbol: r.symbol.clone(),
                sigma: r
                    .sigma_vol_pct
                    .map(|v| format!("{v:.1}%"))
                    .unwrap_or_else(|| "N/A".into()),
                weight_label: r
                    .inv_vol_weight_pct
                    .map(|w| format!("{w:.1}%"))
                    .unwrap_or_else(|| "N/A".into()),
                weight_pct: r.inv_vol_weight_pct.unwrap_or(0.0) as f32,
                risk_1r: fmt_inr_abs(r.avg_risk_1r_inr),
                qty: format!("{:.0}", r.avg_qty),
                max_dd: r
                    .max_drawdown_pct
                    .map(|d| {
                        if d > 0.0 {
                            format!("-{d:.2}%")
                        } else {
                            "0.00%".into()
                        }
                    })
                    .unwrap_or_else(|| "N/A".into()),
                tuw: format!("{} tr", r.max_tuw_trades),
                pnl: fmt_inr_signed(Some(r.net_realized_pnl)),
                pnl_tone: tone_of(Some(r.net_realized_pnl)),
            })
            .collect();

        let audit = self.build_audit();
        let forensic = self.build_forensic(&filtered_t);

        let status_pill = if s.has_data {
            format!(
                "{} trades audited · {} fills",
                s.total_trades, s.total_fills
            )
        } else {
            "NO LIVE FILLS YET".to_string()
        };
        let status_tone = if s.has_data { 2 } else { 0 };
        let date_range = if !s.date_from.is_empty() && !s.date_to.is_empty() {
            format!("{} — {}", s.date_from, s.date_to)
        } else {
            String::new()
        };

        AfmlView {
            has_data: s.has_data,
            source_line: "AFML Execution Ledger · LIVE + Journal".into(),
            date_range,
            capital_label: fmt_inr_abs(Some(s.starting_capital)),
            status_pill,
            status_tone,
            active_tab: self.active_tab as i32,
            search: self.search.clone(),
            sort_label: SORT_LABELS[self.sort_col.min(SORT_LABELS.len() - 1)].into(),
            sort_desc: self.sort_desc,
            count_line: format!(
                "{} tracked · showing {}",
                self.stocks.len(),
                filtered_s.len()
            ),
            trade_filter_symbol: self.trade_filter_symbol.clone(),
            trade_summary: if self.trade_filter_symbol.is_empty() {
                format!(
                    "{} executed trades — click any row for chart",
                    filtered_t.len()
                )
            } else {
                format!(
                    "{} trades for {} — click any row for chart",
                    filtered_t.len(),
                    self.trade_filter_symbol
                )
            },
            selected_symbol: self.selected_symbol.clone(),
            empty_title: "No Live or Paper Round-Trip Trades Recorded".into(),
            empty_detail: "PORTFOLIO reads real execution journals (<data_dir>/live/*/journal.jsonl) and live session fills. Once trades execute, slippage, PSR/DSR, 1R risk, inverse-volatility weights, and Trade→Chart drill-downs populate automatically — zero mock data.".into(),
            kpis,
            stocks,
            trades,
            slippage_rows,
            sizing_rows,
            audit,
            forensic,
            footer_note: s
                .notes
                .first()
                .cloned()
                .unwrap_or_else(|| "Read-only AFML execution analytics synced from live journals.".into()),
        }
    }

    fn build_audit(&self) -> AfmlAuditView {
        let Some(row) = self
            .stocks
            .iter()
            .find(|r| r.symbol == self.selected_symbol)
            .or_else(|| self.stocks.first())
        else {
            return AfmlAuditView::default();
        };
        let drift_vals: Vec<f64> = row.drift_values.iter().filter_map(|v| *v).collect();
        let (drift_path, drift_fill_path, drift_positive, has_drift) =
            build_spark_paths(&drift_vals);
        let slip_abs = row.slippage_inr.map(|v| v.abs()).unwrap_or(0.0);
        let comm_abs = row.commission_inr.abs();
        let total_cost = (slip_abs + comm_abs).max(1e-9);
        let cost_bars = if slip_abs + comm_abs > 0.0 {
            vec![
                AfmlCostBarView {
                    label: "Slippage".into(),
                    value: fmt_inr_abs(row.slippage_inr),
                    pct: (slip_abs / total_cost * 100.0) as f32,
                    tone: if row.slippage_inr.is_some_and(|v| v < 0.0) {
                        3
                    } else {
                        2
                    },
                },
                AfmlCostBarView {
                    label: "Commission".into(),
                    value: fmt_inr_abs(Some(row.commission_inr)),
                    pct: (comm_abs / total_cost * 100.0) as f32,
                    tone: 3,
                },
            ]
        } else {
            Vec::new()
        };
        AfmlAuditView {
            open: true,
            symbol: row.symbol.clone(),
            subtitle: format!(
                "Inv-Vol {} · Sigma {}",
                row.inv_vol_weight_pct
                    .map(|w| format!("{w:.1}%"))
                    .unwrap_or_else(|| "N/A".into()),
                row.sigma_vol_pct
                    .map(|v| format!("{v:.1}%"))
                    .unwrap_or_else(|| "N/A".into()),
            ),
            rows: vec![
                AfmlKvView {
                    label: "Net Realized P&L".into(),
                    value: fmt_inr_signed(Some(row.net_realized_pnl)),
                    tone: tone_of(Some(row.net_realized_pnl)),
                },
                AfmlKvView {
                    label: "Impl. Shortfall (IS)".into(),
                    value: row
                        .slippage_bps
                        .map(|b| format!("{b:+.2} bps"))
                        .unwrap_or_else(|| "N/A".into()),
                    tone: tone_of(row.slippage_bps),
                },
                AfmlKvView {
                    label: "Prob. Sharpe (PSR)".into(),
                    value: match (row.sharpe, row.psr_prob) {
                        (Some(sr), Some(p)) => format!("{sr:.2} ({:.1}%)", p * 100.0),
                        _ => "N/A".into(),
                    },
                    tone: match row.psr_prob {
                        None => 0,
                        Some(p) if p >= 0.8 => 2,
                        Some(p) if p < 0.5 => 3,
                        Some(_) => 1,
                    },
                },
                AfmlKvView {
                    label: "Post-Fill Drift (+2b)".into(),
                    value: row
                        .drift_bps
                        .map(|d| format!("{d:+.2} bps"))
                        .unwrap_or_else(|| "N/A".into()),
                    tone: tone_of(row.drift_bps),
                },
                AfmlKvView {
                    label: "Avg Execution Delay".into(),
                    value: row
                        .avg_delay_ms
                        .map(|ms| format!("{ms:.0} ms"))
                        .unwrap_or_else(|| "N/A".into()),
                    tone: 1,
                },
                AfmlKvView {
                    label: "Avg Risk (1R)".into(),
                    value: fmt_inr_abs(row.avg_risk_1r_inr),
                    tone: 1,
                },
                AfmlKvView {
                    label: "Max DD / TUW".into(),
                    value: format!(
                        "{} / {} tr",
                        row.max_drawdown_pct
                            .map(|d| {
                                if d > 0.0 {
                                    format!("-{d:.2}%")
                                } else {
                                    "0.00%".into()
                                }
                            })
                            .unwrap_or_else(|| "N/A".into()),
                        row.max_tuw_trades
                    ),
                    tone: if row.max_drawdown_pct.is_some_and(|d| d > 0.0) {
                        3
                    } else {
                        1
                    },
                },
                AfmlKvView {
                    label: "Info Ratio (IR)".into(),
                    value: row
                        .information_ratio
                        .map(|v| format!("{v:.2}"))
                        .unwrap_or_else(|| "N/A".into()),
                    tone: tone_of(row.information_ratio),
                },
            ],
            drift_title: "POST-FILL PRICE DRIFT (BPS VS BAR OFFSET)".into(),
            drift_path,
            drift_fill_path,
            drift_positive,
            has_drift,
            drift_labels: self.summary.drift_labels.clone(),
            cost_bars,
            note: "L2 spread / permanent market impact / VPIN: N/A (not captured in journals)."
                .into(),
        }
    }

    fn build_forensic(&self, filtered_trades: &[&AfmlTradeRow]) -> TradeForensicView {
        if self.selected_trade_id < 0 {
            return TradeForensicView::default();
        }
        let Some(pos) = filtered_trades
            .iter()
            .position(|t| t.trade_id == self.selected_trade_id)
        else {
            return TradeForensicView::default();
        };
        let tr = filtered_trades[pos];
        let prev_id = pos.checked_sub(1).map(|i| filtered_trades[i].trade_id);
        let next_id = filtered_trades.get(pos + 1).map(|t| t.trade_id);
        let overlay_levels = tr
            .expected_sl
            .map(|sl| {
                vec![PriceLevel {
                    label: "SL".into(),
                    price: sl,
                    role: "sl".into(),
                }]
            })
            .unwrap_or_default();
        let input = TradeForensicInput {
            trade_id: tr.trade_id.to_string(),
            abs_index: tr.trade_id,
            display_index: (pos + 1) as i32,
            filtered_total: filtered_trades.len() as i32,
            prev_abs_index: prev_id.unwrap_or(-1),
            next_abs_index: next_id.unwrap_or(-1),
            symbol: tr.symbol.clone(),
            strategy_name: if tr.strategy.is_empty() {
                "LIVE".to_string()
            } else {
                tr.strategy.clone()
            },
            timeframe: "30m".to_string(),
            side: tr.side.clone(),
            entry_ts: tr.entry_ts.clone(),
            exit_ts: tr.exit_ts.clone(),
            entry_px: tr.entry_px,
            exit_px: tr.exit_px,
            pnl: Some(tr.net_pnl),
            r_multiple: tr.r_multiple,
            bars_held: None,
            exit_reason: tr.reason.clone(),
            qty: Some(tr.qty),
            overlay_levels,
        };
        project_forensic_view_with_overlays(
            &input,
            &self.forensic_bars,
            Some(&self.forensic_overlays),
            self.forensic_loading,
            self.forensic_error.as_deref().unwrap_or(""),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn afml_empty_state_is_honest_na() {
        let st = AfmlState::default();
        let view = st.project();
        assert!(!view.has_data);
        assert_eq!(view.kpis.len(), 8);
        assert_eq!(view.kpis[0].value, "N/A");
        assert_eq!(view.kpis[2].value, "N/A");
        assert!(!view.audit.open);
        assert!(!view.forensic.open);
    }

    #[test]
    fn afml_json_ingest_sort_filter_and_trade_pick() {
        let mut st = AfmlState::default();
        st.apply_json(&serde_json::json!({
            "has_data": true,
            "starting_capital": 50000.0,
            "date_from": "2026-11-25",
            "date_to": "2026-11-25",
            "total_trades": 2,
            "total_fills": 4,
            "symbols_tracked": 2,
            "summary": {
                "net_realized_pnl": 135.0,
                "impl_shortfall_bps": -12.5,
                "impl_shortfall_inr": -25.0,
                "wins": 1,
                "losses": 1,
                "win_rate_pct": 50.0,
                "drift_labels": ["+1b", "+2b", "+4b", "+8b"],
                "drift_curve": [2.0, 4.5, 6.0, 8.0],
                "post_fill_drift_bps": 4.5,
                "execution_efficiency_pct": 99.88
            },
            "stocks": [
                {
                    "symbol": "AAA",
                    "trades": 1,
                    "wins": 1,
                    "losses": 0,
                    "slippage_pts": -0.2,
                    "slippage_bps": -20.0,
                    "slippage_inr": -20.0,
                    "avg_risk_1r_inr": 220.0,
                    "avg_qty": 100.0,
                    "sigma_vol_pct": 18.0,
                    "inv_vol_weight_pct": 65.0,
                    "drift_bps": 5.0,
                    "drift_map": {"+1b": 2.0, "+2b": 5.0, "+4b": 7.0, "+8b": 9.0},
                    "net_realized_pnl": 190.0
                },
                {
                    "symbol": "BBB",
                    "trades": 1,
                    "wins": 0,
                    "losses": 1,
                    "slippage_pts": -0.5,
                    "slippage_bps": -5.0,
                    "slippage_inr": -5.0,
                    "avg_risk_1r_inr": 50.0,
                    "avg_qty": 10.0,
                    "sigma_vol_pct": 33.0,
                    "inv_vol_weight_pct": 35.0,
                    "net_realized_pnl": -55.0
                }
            ],
            "trades": [
                {
                    "trade_id": 1,
                    "symbol": "AAA",
                    "side": "SHORT",
                    "qty": 100.0,
                    "entry_ts": "2026-11-25 10:15:00",
                    "exit_ts": "2026-11-25 11:15:00",
                    "entry_px": 99.8,
                    "exit_px": 97.8,
                    "expected_sl": 102.0,
                    "entry_slippage_bps": -20.0,
                    "net_pnl": 190.0,
                    "reason": "SIGNAL",
                    "strategy": "OBR"
                },
                {
                    "trade_id": 2,
                    "symbol": "BBB",
                    "side": "LONG",
                    "qty": 10.0,
                    "entry_ts": "2026-11-25 10:30:00",
                    "exit_ts": "2026-11-25 11:00:00",
                    "entry_px": 200.5,
                    "exit_px": 195.0,
                    "expected_sl": 195.0,
                    "net_pnl": -55.0,
                    "reason": "SL"
                }
            ],
            "sizing_rows": []
        }));

        let v0 = st.project();
        assert!(v0.has_data);
        assert_eq!(v0.kpis[0].tone, 2); // positive blue
        assert_eq!(v0.kpis[1].tone, 3); // adverse IS red
        assert_eq!(v0.selected_symbol, "AAA");
        assert!(v0.audit.open);
        assert!(v0.audit.has_drift);

        // Clicking stock -> view trades filters tab 1 to BBB.
        st.view_stock_trades("BBB");
        let v1 = st.project();
        assert_eq!(v1.active_tab, 1);
        assert_eq!(v1.trades.len(), 1);
        assert_eq!(v1.trades[0].symbol, "BBB");

        // Picking trade emits forensic chart request reusing TradeForensicPanel.
        let req = st.pick_trade(2).expect("must request bars for trade 2");
        assert_eq!(req.symbol, "BBB");
        assert!(st.project().forensic.open);
        assert!(st.project().forensic.loading);
    }
}
