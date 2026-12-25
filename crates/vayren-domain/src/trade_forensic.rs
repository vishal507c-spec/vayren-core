//! Strategy-agnostic trade forensic chart domain logic.
//!
//! Pure, headless-testable data structures, LRU slice cache, stale-request
//! guard, exact MFE/MAE excursion math, and normalized vector-chart projection
//! reused identically by every strategy (breakout, mean-reversion, intraday,
//! swing, multi-timeframe, Long/Short/Compare). Never hardcodes any strategy
//! name, indicator, or timeframe.

use std::collections::{HashMap, VecDeque};

pub const DEFAULT_PRE_BARS: usize = 40;
pub const DEFAULT_POST_BARS: usize = 30;
pub const FORENSIC_LRU_CAPACITY: usize = 32;

/// Generic horizontal price level attached to a trade by any strategy
/// (e.g. `SL`, `TARGET`, `REF_HIGH`, `REF_LOW`). Omitted gracefully if absent.
#[derive(Debug, Clone, PartialEq)]
pub struct PriceLevel {
    pub label: String,
    pub price: f64,
    /// Visual role: `"sl"`, `"target"`, `"ref"`, or generic `"level"`.
    pub role: String,
}

/// One OHLCV candle bar for forensic replay/display.
#[derive(Debug, Clone, PartialEq)]
pub struct ForensicBar {
    pub ts: String,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
}

/// Cache key for a loaded trade chart bar window.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ForensicSliceKey {
    pub symbol: String,
    pub timeframe: String,
    pub entry_ts: String,
    pub exit_ts: String,
}

impl ForensicSliceKey {
    pub fn new(symbol: &str, timeframe: &str, entry_ts: &str, exit_ts: &str) -> Self {
        Self {
            symbol: symbol.trim().to_uppercase(),
            timeframe: timeframe.trim().to_lowercase(),
            entry_ts: normalize_ts_key(entry_ts),
            exit_ts: normalize_ts_key(exit_ts),
        }
    }
}

/// Generic trade execution input driving the entire forensic chart.
#[derive(Debug, Clone, PartialEq)]
pub struct TradeForensicInput {
    pub trade_id: String,
    pub abs_index: i32,
    pub display_index: i32,
    pub filtered_total: i32,
    pub prev_abs_index: i32,
    pub next_abs_index: i32,
    pub symbol: String,
    pub strategy_name: String,
    pub timeframe: String,
    pub side: String,
    pub entry_ts: String,
    pub entry_px: f64,
    pub exit_ts: String,
    pub exit_px: f64,
    pub pnl: Option<f64>,
    pub r_multiple: Option<f64>,
    pub bars_held: Option<i32>,
    pub exit_reason: String,
    pub qty: Option<f64>,
    pub overlay_levels: Vec<PriceLevel>,
}

/// Monotonic generation guard ensuring stale async bar fetches never overwrite
/// a newer trade selection when the user rapidly steps with arrow keys.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StaleRequestGuard {
    latest_id: u64,
}

impl StaleRequestGuard {
    pub fn next_id(&mut self) -> u64 {
        self.latest_id = self.latest_id.wrapping_add(1).max(1);
        self.latest_id
    }

    pub fn latest(&self) -> u64 {
        self.latest_id
    }

    pub fn is_current(&self, request_id: u64) -> bool {
        request_id != 0 && request_id == self.latest_id
    }
}

/// Bounded in-memory LRU cache of the last `capacity` trade bar slices.
#[derive(Debug, Clone, PartialEq)]
pub struct ForensicLruCache {
    capacity: usize,
    entries: HashMap<ForensicSliceKey, Vec<ForensicBar>>,
    order: VecDeque<ForensicSliceKey>,
}

impl Default for ForensicLruCache {
    fn default() -> Self {
        Self::new(FORENSIC_LRU_CAPACITY)
    }
}

impl ForensicLruCache {
    pub fn new(capacity: usize) -> Self {
        let cap = capacity.max(1);
        Self {
            capacity: cap,
            entries: HashMap::with_capacity(cap),
            order: VecDeque::with_capacity(cap),
        }
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn get(&mut self, key: &ForensicSliceKey) -> Option<&[ForensicBar]> {
        if !self.entries.contains_key(key) {
            return None;
        }
        self.touch(key);
        self.entries.get(key).map(|v| v.as_slice())
    }

    pub fn peek(&self, key: &ForensicSliceKey) -> Option<&[ForensicBar]> {
        self.entries.get(key).map(|v| v.as_slice())
    }

    pub fn insert(&mut self, key: ForensicSliceKey, bars: Vec<ForensicBar>) {
        if self.entries.contains_key(&key) {
            self.entries.insert(key.clone(), bars);
            self.touch(&key);
            return;
        }
        while self.entries.len() >= self.capacity {
            if let Some(evicted) = self.order.pop_front() {
                self.entries.remove(&evicted);
            } else {
                break;
            }
        }
        self.order.push_back(key.clone());
        self.entries.insert(key, bars);
    }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.order.clear();
    }

    fn touch(&mut self, key: &ForensicSliceKey) {
        if let Some(pos) = self.order.iter().position(|k| k == key) {
            self.order.remove(pos);
        }
        self.order.push_back(key.clone());
    }
}

/// Convert Unix epoch seconds to `"YYYY-MM-DD HH:MM:SS"` in IST (UTC+05:30).
fn epoch_to_ist_iso(secs: i64) -> String {
    let ist = secs.saturating_add(5 * 3600 + 30 * 60);
    let days = ist.div_euclid(86_400);
    let tod = ist.rem_euclid(86_400);
    let hour = tod / 3600;
    let minute = (tod % 3600) / 60;
    let second = tod % 60;
    // Howard Hinnant civil-from-days algorithm (proleptic Gregorian, std-only).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = if m <= 2 { y + 1 } else { y };
    format!("{year:04}-{m:02}-{d:02} {hour:02}:{minute:02}:{second:02}")
}

/// Normalize ISO/SQLite/epoch timestamps into `"YYYY-MM-DD HH:MM:SS"` (or `"YYYY-MM-DD"`).
pub fn normalize_ts_key(raw: &str) -> String {
    let raw_trim = raw.trim();
    if raw_trim.is_empty() {
        return String::new();
    }
    let digits_only = raw_trim.strip_prefix('-').unwrap_or(raw_trim);
    if digits_only.len() >= 9 && digits_only.bytes().all(|b| b.is_ascii_digit()) {
        if let Ok(val) = raw_trim.parse::<i64>() {
            let secs = if val.abs() >= 100_000_000_000 {
                val / 1000
            } else {
                val
            };
            return epoch_to_ist_iso(secs);
        }
    }
    let trimmed = raw_trim.replace('T', " ");
    let without_z = trimmed.strip_suffix('Z').unwrap_or(trimmed.as_str());
    let without_tz = if let Some(idx) = without_z.find('+') {
        if idx >= 10 {
            &without_z[..idx]
        } else {
            without_z
        }
    } else if let Some(space) = without_z.find(' ') {
        if space >= 10 {
            if let Some(rel) = without_z[space..].find('-') {
                &without_z[..space + rel]
            } else {
                without_z
            }
        } else {
            without_z
        }
    } else {
        without_z
    };
    let without_frac = match without_tz.find('.') {
        Some(idx) if idx >= 10 => &without_tz[..idx],
        _ => without_tz,
    };
    let clean = without_frac.trim();
    if clean.len() >= 19 {
        clean[..19].to_string()
    } else if clean.len() == 16 {
        format!("{clean}:00")
    } else {
        clean.to_string()
    }
}

/// Short display label for tooltips/headers (`"YYYY-MM-DD HH:MM"` or `"YYYY-MM-DD"`).
pub fn short_display_ts(raw: &str) -> String {
    let norm = normalize_ts_key(raw);
    if norm.len() >= 16 {
        norm[..16].to_string()
    } else {
        norm
    }
}

/// Compact HH:MM time (or `"DD Mon"` / `"Mon DD"` when transitioning dates).
fn format_axis_time(raw: &str, show_date: bool) -> String {
    let norm = normalize_ts_key(raw);
    if norm.len() >= 16 {
        if show_date {
            let month = match &norm[5..7] {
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
                other => other,
            };
            let day = norm[8..10].trim_start_matches('0');
            let day = if day.is_empty() { "0" } else { day };
            format!("{month} {day}")
        } else {
            norm[11..16].to_string()
        }
    } else if norm.len() >= 10 {
        norm[..10].to_string()
    } else {
        norm
    }
}

/// Result of slicing a bar sequence to `[entry - pre_bars ..= exit + post_bars]`.
#[derive(Debug, Clone, PartialEq)]
pub struct SlicedWindow {
    pub bars: Vec<ForensicBar>,
    pub entry_idx: usize,
    pub exit_idx: usize,
}

/// Slice an ascending bar slice to `pre_bars` before entry, the inclusive
/// holding span, and `post_bars` after exit — clamped cleanly to dataset bounds.
pub fn slice_bars_around_trade(
    bars: &[ForensicBar],
    entry_ts: &str,
    exit_ts: &str,
    pre_bars: usize,
    post_bars: usize,
) -> Option<SlicedWindow> {
    if bars.is_empty() {
        return None;
    }
    let e_key = normalize_ts_key(entry_ts);
    let x_key = normalize_ts_key(exit_ts);
    let entry_pos = find_bar_index(bars, &e_key)?;
    let exit_pos = find_bar_index(bars, &x_key)
        .unwrap_or(entry_pos)
        .max(entry_pos);
    let start = entry_pos.saturating_sub(pre_bars);
    let end_excl = (exit_pos + post_bars + 1).min(bars.len());
    Some(SlicedWindow {
        bars: bars[start..end_excl].to_vec(),
        entry_idx: entry_pos - start,
        exit_idx: exit_pos - start,
    })
}

fn find_bar_index(bars: &[ForensicBar], target_key: &str) -> Option<usize> {
    if bars.is_empty() || target_key.is_empty() {
        return None;
    }
    // Exact key match first; fallback to first bar >= target, else last bar <= target.
    if let Some(idx) = bars
        .iter()
        .position(|b| normalize_ts_key(&b.ts) == target_key)
    {
        return Some(idx);
    }
    // Date-prefix match for daily bars where trade timestamp includes a clock.
    if target_key.len() >= 10 {
        let day_prefix = &target_key[..10];
        if let Some(idx) = bars.iter().position(|b| {
            let k = normalize_ts_key(&b.ts);
            k.len() == 10 && k == day_prefix
        }) {
            return Some(idx);
        }
    }
    if let Some(idx) = bars
        .iter()
        .position(|b| normalize_ts_key(&b.ts).as_str() >= target_key)
    {
        return Some(idx);
    }
    Some(bars.len() - 1)
}

/// One calculated excursion endpoint (MFE or MAE).
#[derive(Debug, Clone, PartialEq)]
pub struct Excursion {
    pub bar_idx: usize,
    pub price: f64,
    pub move_px: f64,
    pub currency: Option<f64>,
    pub r_mult: Option<f64>,
    pub pct: Option<f64>,
    /// Compact badge text (never contains `NaN`, `inf`, or fake `₹0.00 (0.00R)`).
    pub pill_text: String,
    /// Compact chart wick callout tag text.
    pub tag_text: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MfeMaeResult {
    pub mfe: Excursion,
    pub mae: Excursion,
    pub qty: Option<f64>,
    pub risk_per_unit: Option<f64>,
}

fn finite_opt(v: Option<f64>) -> Option<f64> {
    v.filter(|x| x.is_finite())
}

fn derive_qty(input: &TradeForensicInput) -> Option<f64> {
    if let Some(q) = finite_opt(input.qty) {
        if q > 1e-9 {
            return Some(q);
        }
    }
    let pnl = finite_opt(input.pnl)?;
    let delta = input.exit_px - input.entry_px;
    if delta.is_finite() && delta.abs() > 1e-6 && pnl.abs() > 0.0 {
        let inferred = (pnl / delta).abs();
        if inferred.is_finite() && inferred > 1e-6 {
            return Some(inferred);
        }
    }
    None
}

fn derive_risk_per_unit(input: &TradeForensicInput) -> Option<f64> {
    // 1. Explicit SL overlay level on the trade takes highest priority.
    if let Some(sl) = input
        .overlay_levels
        .iter()
        .find(|lv| lv.role.eq_ignore_ascii_case("sl") || lv.label.eq_ignore_ascii_case("sl"))
    {
        if sl.price.is_finite() && input.entry_px.is_finite() {
            let r = (input.entry_px - sl.price).abs();
            if r > 1e-6 {
                return Some(r);
            }
        }
    }
    // 2. Fallback: infer from |exit_px - entry_px| / |r_multiple|.
    let r_mult = finite_opt(input.r_multiple)?;
    let delta = (input.exit_px - input.entry_px).abs();
    if r_mult.abs() > 1e-6 && delta.is_finite() && delta > 1e-6 {
        let inferred = delta / r_mult.abs();
        if inferred.is_finite() && inferred > 1e-6 {
            return Some(inferred);
        }
    }
    None
}

fn fmt_signed_rupee(v: f64) -> String {
    if v >= 0.0 {
        format!("+₹{v:.2}")
    } else {
        format!("-₹{:.2}", v.abs())
    }
}

fn fmt_signed_r(v: f64) -> String {
    if v >= 0.0 {
        format!("+{v:.2}R")
    } else {
        format!("-{:.2}R", v.abs())
    }
}

fn fmt_signed_pct(v: f64) -> String {
    if v >= 0.0 {
        format!("+{v:.2}%")
    } else {
        format!("-{:.2}%", v.abs())
    }
}

fn format_excursion_labels(
    kind: &str,
    price: f64,
    signed_currency: Option<f64>,
    signed_r: Option<f64>,
    signed_pct: Option<f64>,
) -> (String, String) {
    match (signed_currency, signed_r, signed_pct) {
        (Some(cur), Some(rm), _) => (
            format!("{kind} {} ({})", fmt_signed_rupee(cur), fmt_signed_r(rm)),
            format!("{kind} {price:.2} ({})", fmt_signed_r(rm)),
        ),
        (Some(cur), None, _) => (
            format!("{kind} {}", fmt_signed_rupee(cur)),
            format!("{kind} {price:.2} ({})", fmt_signed_rupee(cur)),
        ),
        (None, Some(rm), _) => (
            format!("{kind} {price:.2} ({})", fmt_signed_r(rm)),
            format!("{kind} {price:.2} ({})", fmt_signed_r(rm)),
        ),
        (None, None, Some(p)) => (
            format!("{kind} {price:.2} ({})", fmt_signed_pct(p)),
            format!("{kind} {price:.2} ({})", fmt_signed_pct(p)),
        ),
        (None, None, None) => (format!("{kind} {price:.2}"), format!("{kind} {price:.2}")),
    }
}

/// Compute exact strategy-agnostic MFE & MAE from in-trade candles `[entry_idx ..= exit_idx]`.
pub fn compute_mfe_mae(
    input: &TradeForensicInput,
    slice: &[ForensicBar],
    entry_idx: usize,
    exit_idx: usize,
) -> Option<MfeMaeResult> {
    if slice.is_empty() || !input.entry_px.is_finite() {
        return None;
    }
    let e_idx = entry_idx.min(slice.len() - 1);
    let x_idx = exit_idx.max(e_idx).min(slice.len() - 1);
    let is_short = input.side.eq_ignore_ascii_case("SHORT");

    let mut mfe_bar = e_idx;
    let mut mae_bar = e_idx;
    let mut mfe_px = if is_short {
        slice[e_idx].low
    } else {
        slice[e_idx].high
    };
    let mut mae_px = if is_short {
        slice[e_idx].high
    } else {
        slice[e_idx].low
    };

    for (offset, bar) in slice[e_idx..=x_idx].iter().enumerate() {
        let i = e_idx + offset;
        if is_short {
            if bar.low < mfe_px {
                mfe_px = bar.low;
                mfe_bar = i;
            }
            if bar.high > mae_px {
                mae_px = bar.high;
                mae_bar = i;
            }
        } else {
            if bar.high > mfe_px {
                mfe_px = bar.high;
                mfe_bar = i;
            }
            if bar.low < mae_px {
                mae_px = bar.low;
                mae_bar = i;
            }
        }
    }

    let mfe_move = if is_short {
        (input.entry_px - mfe_px).max(0.0)
    } else {
        (mfe_px - input.entry_px).max(0.0)
    };
    let mae_move = if is_short {
        (mae_px - input.entry_px).max(0.0)
    } else {
        (input.entry_px - mae_px).max(0.0)
    };

    let qty = derive_qty(input);
    let risk_per_unit = derive_risk_per_unit(input);
    let mfe_cur = qty.map(|q| mfe_move * q).filter(|x| x.is_finite());
    let mae_cur = qty.map(|q| -(mae_move * q)).filter(|x| x.is_finite());
    let mfe_r = risk_per_unit
        .map(|r| mfe_move / r)
        .filter(|x| x.is_finite());
    let mae_r = risk_per_unit
        .map(|r| -(mae_move / r))
        .filter(|x| x.is_finite());
    let mfe_pct = if input.entry_px.abs() > 1e-9 {
        Some((mfe_move / input.entry_px.abs()) * 100.0).filter(|x| x.is_finite())
    } else {
        None
    };
    let mae_pct = if input.entry_px.abs() > 1e-9 {
        Some(-(mae_move / input.entry_px.abs()) * 100.0).filter(|x| x.is_finite())
    } else {
        None
    };

    let (mfe_pill, mfe_tag) = format_excursion_labels("MFE", mfe_px, mfe_cur, mfe_r, mfe_pct);
    let (mae_pill, mae_tag) = format_excursion_labels("MAE", mae_px, mae_cur, mae_r, mae_pct);

    Some(MfeMaeResult {
        mfe: Excursion {
            bar_idx: mfe_bar,
            price: mfe_px,
            move_px: mfe_move,
            currency: mfe_cur,
            r_mult: mfe_r,
            pct: mfe_pct,
            pill_text: mfe_pill,
            tag_text: mfe_tag,
        },
        mae: Excursion {
            bar_idx: mae_bar,
            price: mae_px,
            move_px: mae_move,
            currency: mae_cur,
            r_mult: mae_r,
            pct: mae_pct,
            pill_text: mae_pill,
            tag_text: mae_tag,
        },
        qty,
        risk_per_unit,
    })
}

/// Compact volume formatter (`24.2K`, `1.8M`, `420`).
pub fn format_volume(vol: f64) -> String {
    if !vol.is_finite() || vol <= 0.0 {
        return "0".to_string();
    }
    if vol >= 1_000_000_000.0 {
        format!("{:.1}B", vol / 1_000_000_000.0)
    } else if vol >= 1_000_000.0 {
        if vol >= 10_000_000.0 {
            format!("{:.0}M", vol / 1_000_000.0)
        } else {
            format!("{:.1}M", vol / 1_000_000.0)
        }
    } else if vol >= 1_000.0 {
        format!("{:.1}K", vol / 1_000.0)
    } else {
        format!("{vol:.0}")
    }
}

/// Pre-projected normalized candle ready for pure Slint vector rendering.
#[derive(Debug, Clone, PartialEq)]
pub struct ForensicCandleView {
    pub index: i32,
    pub ts: String,
    pub time_label: String,
    pub is_date_boundary: bool,
    pub open: f32,
    pub high: f32,
    pub low: f32,
    pub close: f32,
    pub volume: f32,
    pub o_str: String,
    pub h_str: String,
    pub l_str: String,
    pub c_str: String,
    pub v_str: String,
    pub bullish: bool,
    pub in_trade: bool,
}

/// Pre-projected axis tick (`pos` in `[0.0, 1.0]`).
#[derive(Debug, Clone, PartialEq)]
pub struct ForensicTickView {
    pub pos: f32,
    pub label: String,
}

/// Pre-projected horizontal reference level (SL, TARGET, etc.).
#[derive(Debug, Clone, PartialEq)]
pub struct ForensicLevelView {
    pub label: String,
    pub price_label: String,
    pub price: f32,
    pub role: String,
}

/// Complete strategy-agnostic view payload bound to `TradeForensicPanel.slint`.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct TradeForensicView {
    pub open: bool,
    pub loading: bool,
    pub has_bars: bool,
    pub empty_message: String,
    pub symbol: String,
    pub trade_id: String,
    pub side: String,
    pub is_long: bool,
    pub is_win: bool,
    pub pnl_text: String,
    pub context_line: String,
    pub display_index: i32,
    pub filtered_total: i32,
    pub prev_abs_index: i32,
    pub next_abs_index: i32,
    pub has_prev: bool,
    pub has_next: bool,
    pub mfe_pill: String,
    pub mae_pill: String,
    pub sl_badge: String,
    pub has_mfe_mae: bool,
    pub mfe_bar_idx: i32,
    pub mfe_price: f32,
    pub mfe_tag: String,
    pub mfe_y_offset: f32,
    pub mae_bar_idx: i32,
    pub mae_price: f32,
    pub mae_tag: String,
    pub mae_y_offset: f32,
    pub entry_bar_idx: i32,
    pub exit_bar_idx: i32,
    pub entry_px: f32,
    pub exit_px: f32,
    pub entry_label: String,
    pub exit_label: String,
    pub entry_y_offset: f32,
    pub exit_y_offset: f32,
    pub qty: f32,
    pub has_qty: bool,
    pub risk_per_unit: f32,
    pub has_risk: bool,
    pub price_min: f32,
    pub price_max: f32,
    pub vol_max: f32,
    pub vol_mid_label: String,
    pub vol_top_label: String,
    pub candles: Vec<ForensicCandleView>,
    pub levels: Vec<ForensicLevelView>,
}

/// Project generic trade metadata + bar slice into the Slint vector payload.
pub fn project_forensic_view(
    input: &TradeForensicInput,
    raw_bars: &[ForensicBar],
    loading: bool,
    error_msg: &str,
) -> TradeForensicView {
    let is_long = !input.side.eq_ignore_ascii_case("SHORT");
    let is_win = input.pnl.unwrap_or(0.0) >= 0.0;
    let pnl_text = match (finite_opt(input.pnl), finite_opt(input.r_multiple)) {
        (Some(p), Some(r)) => format!("{} ({})", fmt_signed_rupee(p), fmt_signed_r(r)),
        (Some(p), None) => fmt_signed_rupee(p),
        (None, Some(r)) => fmt_signed_r(r),
        (None, None) => "—".to_string(),
    };
    let bars_lbl = match input.bars_held {
        Some(n) => format!("{n} BARS"),
        None => "— BARS".to_string(),
    };
    let tf_lbl = if input.timeframe.is_empty() {
        "—"
    } else {
        input.timeframe.as_str()
    };
    let strat_lbl = if input.strategy_name.is_empty() {
        "Strategy"
    } else {
        input.strategy_name.as_str()
    };
    let reason_lbl = if input.exit_reason.is_empty() {
        "EXIT"
    } else {
        input.exit_reason.as_str()
    };
    let context_line = format!(
        "{tf_lbl} · {} → {} · {bars_lbl} · {reason_lbl} · {strat_lbl}",
        short_display_ts(&input.entry_ts),
        short_display_ts(&input.exit_ts),
    );
    let sl_badge = input
        .overlay_levels
        .iter()
        .find(|lv| lv.role.eq_ignore_ascii_case("sl") || lv.label.eq_ignore_ascii_case("sl"))
        .map(|lv| format!("SL {:.2}", lv.price))
        .unwrap_or_default();

    let mut view = TradeForensicView {
        open: true,
        loading,
        has_bars: false,
        empty_message: if !error_msg.is_empty() {
            error_msg.to_string()
        } else {
            format!(
                "No historical bars found for {} ({tf_lbl}) around {}",
                input.symbol,
                short_display_ts(&input.entry_ts)
            )
        },
        symbol: input.symbol.clone(),
        trade_id: format!("#{}", input.trade_id),
        side: input.side.to_uppercase(),
        is_long,
        is_win,
        pnl_text,
        context_line,
        display_index: input.display_index,
        filtered_total: input.filtered_total,
        prev_abs_index: input.prev_abs_index,
        next_abs_index: input.next_abs_index,
        has_prev: input.prev_abs_index >= 0,
        has_next: input.next_abs_index >= 0,
        sl_badge,
        entry_px: input.entry_px as f32,
        exit_px: input.exit_px as f32,
        entry_label: format!(
            "{} ENTRY {:.2}",
            if is_long { "▲" } else { "▼" },
            input.entry_px
        ),
        exit_label: format!("EXIT {:.2} · {reason_lbl}", input.exit_px),
        ..Default::default()
    };

    let Some(sliced) = slice_bars_around_trade(
        raw_bars,
        &input.entry_ts,
        &input.exit_ts,
        DEFAULT_PRE_BARS,
        DEFAULT_POST_BARS,
    ) else {
        return view;
    };

    let mfe_mae = compute_mfe_mae(input, &sliced.bars, sliced.entry_idx, sliced.exit_idx);
    if let Some(ref mm) = mfe_mae {
        view.has_mfe_mae = true;
        view.mfe_pill = mm.mfe.pill_text.clone();
        view.mae_pill = mm.mae.pill_text.clone();
        view.mfe_bar_idx = mm.mfe.bar_idx as i32;
        view.mfe_price = mm.mfe.price as f32;
        view.mfe_tag = mm.mfe.tag_text.clone();
        view.mae_bar_idx = mm.mae.bar_idx as i32;
        view.mae_price = mm.mae.price as f32;
        view.mae_tag = mm.mae.tag_text.clone();
        if let Some(q) = mm.qty {
            view.has_qty = true;
            view.qty = q as f32;
        }
        if let Some(r) = mm.risk_per_unit {
            view.has_risk = true;
            view.risk_per_unit = r as f32;
        }
    }

    // Price scale with ~12% vertical padding so markers & wicks never clip.
    let mut lo = input.entry_px.min(input.exit_px);
    let mut hi = input.entry_px.max(input.exit_px);
    let mut vol_max = 0.0_f64;
    for b in &sliced.bars {
        if b.low.is_finite() {
            lo = lo.min(b.low);
        }
        if b.high.is_finite() {
            hi = hi.max(b.high);
        }
        if b.volume.is_finite() {
            vol_max = vol_max.max(b.volume);
        }
    }
    for lv in &input.overlay_levels {
        if lv.price.is_finite() && lv.price > 0.0 {
            lo = lo.min(lv.price);
            hi = hi.max(lv.price);
        }
    }
    if !lo.is_finite() || !hi.is_finite() {
        return view;
    }
    let span = (hi - lo).max((hi.abs() * 0.002).max(0.10));
    let pad = span * 0.14;
    let p_min = lo - pad;
    let p_max = hi + pad;
    let p_span = (p_max - p_min).max(1e-6);

    // Simple anti-collision offsets (logical px) for Entry/Exit/MFE/MAE tags
    // when two labels land close in both bar X and price Y.
    let norm_y = |px: f64| -> f64 { ((p_max - px) / p_span).clamp(0.0, 1.0) };
    let mut entry_off = 0.0_f32;
    let mut exit_off = 0.0_f32;
    if (sliced.exit_idx as i32 - sliced.entry_idx as i32).abs() <= 4
        && (norm_y(input.entry_px) - norm_y(input.exit_px)).abs() < 0.14
    {
        entry_off = -20.0;
        exit_off = 20.0;
    }
    let mut mfe_off = if is_long { -18.0_f32 } else { 18.0_f32 };
    let mut mae_off = if is_long { 18.0_f32 } else { -18.0_f32 };
    if let Some(ref mm) = mfe_mae {
        if (mm.mfe.bar_idx as i32 - mm.mae.bar_idx as i32).abs() <= 3
            && (norm_y(mm.mfe.price) - norm_y(mm.mae.price)).abs() < 0.12
        {
            if is_long {
                mfe_off = -26.0;
                mae_off = 26.0;
            } else {
                mfe_off = 26.0;
                mae_off = -26.0;
            }
        }
        if (mm.mfe.bar_idx as i32 - sliced.entry_idx as i32).abs() <= 2
            && (norm_y(mm.mfe.price) - norm_y(input.entry_px)).abs() < 0.10
        {
            mfe_off += if is_long { -16.0 } else { 16.0 };
        }
        if (mm.mae.bar_idx as i32 - sliced.exit_idx as i32).abs() <= 2
            && (norm_y(mm.mae.price) - norm_y(input.exit_px)).abs() < 0.10
        {
            mae_off += if is_long { 16.0 } else { -16.0 };
        }
    }

    let mut prev_day = String::new();
    let candles: Vec<ForensicCandleView> = sliced
        .bars
        .iter()
        .enumerate()
        .map(|(i, b)| {
            let norm = normalize_ts_key(&b.ts);
            let day = if norm.len() >= 10 {
                norm[..10].to_string()
            } else {
                norm.clone()
            };
            let is_boundary = !prev_day.is_empty() && day != prev_day;
            let time_label = format_axis_time(&b.ts, is_boundary);
            prev_day = day;
            ForensicCandleView {
                index: i as i32,
                ts: short_display_ts(&b.ts),
                time_label,
                is_date_boundary: is_boundary,
                open: b.open as f32,
                high: b.high as f32,
                low: b.low as f32,
                close: b.close as f32,
                volume: b.volume.max(0.0) as f32,
                o_str: format!("{:.2}", b.open),
                h_str: format!("{:.2}", b.high),
                l_str: format!("{:.2}", b.low),
                c_str: format!("{:.2}", b.close),
                v_str: format_volume(b.volume),
                bullish: b.close >= b.open,
                in_trade: i >= sliced.entry_idx && i <= sliced.exit_idx,
            }
        })
        .collect();

    let safe_vol_max = if vol_max > 0.0 { vol_max } else { 1.0 };
    let levels = input
        .overlay_levels
        .iter()
        .filter(|lv| lv.price.is_finite() && lv.price > 0.0)
        .map(|lv| ForensicLevelView {
            label: lv.label.clone(),
            price_label: format!("{} {:.2}", lv.label, lv.price),
            price: lv.price as f32,
            role: lv.role.to_lowercase(),
        })
        .collect();

    view.has_bars = !candles.is_empty();
    view.loading = false;
    view.empty_message.clear();
    view.entry_bar_idx = sliced.entry_idx as i32;
    view.exit_bar_idx = sliced.exit_idx as i32;
    view.entry_y_offset = entry_off;
    view.exit_y_offset = exit_off;
    view.mfe_y_offset = mfe_off;
    view.mae_y_offset = mae_off;
    view.price_min = p_min as f32;
    view.price_max = p_max as f32;
    view.vol_max = safe_vol_max as f32;
    view.vol_mid_label = format_volume(safe_vol_max * 0.5);
    view.vol_top_label = format_volume(safe_vol_max);
    view.candles = candles;
    view.levels = levels;
    view
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    fn mk_bars(n: usize) -> Vec<ForensicBar> {
        // 30-min bars across 2 days starting 2026-06-12 09:15
        let mut out = Vec::with_capacity(n);
        let mut day = 12_u32;
        let mut mins = 9 * 60 + 15;
        for i in 0..n {
            let h = mins / 60;
            let m = mins % 60;
            let base = 100.0 + (i as f64) * 0.1;
            out.push(ForensicBar {
                ts: format!("2026-06-{day:02} {h:02}:{m:02}:00"),
                open: base,
                high: base + 0.6,
                low: base - 0.5,
                close: base + 0.2,
                volume: 1000.0 + (i as f64) * 50.0,
            });
            mins += 30;
            if mins > 15 * 60 + 15 {
                day += 1;
                mins = 9 * 60 + 15;
            }
        }
        out
    }

    fn base_input(side: &str, entry_ts: &str, exit_ts: &str) -> TradeForensicInput {
        TradeForensicInput {
            trade_id: "4016".into(),
            abs_index: 0,
            display_index: 1,
            filtered_total: 10,
            prev_abs_index: -1,
            next_abs_index: 1,
            symbol: "AEGISLOG".into(),
            strategy_name: "TestStrat".into(),
            timeframe: "30m".into(),
            side: side.into(),
            entry_ts: entry_ts.into(),
            entry_px: 100.0,
            exit_ts: exit_ts.into(),
            exit_px: 104.0,
            pnl: Some(40.0),
            r_multiple: Some(2.0),
            bars_held: Some(4),
            exit_reason: "SIGNAL".into(),
            qty: Some(10.0),
            overlay_levels: vec![],
        }
    }

    #[test]
    fn mfe_mae_long_winning_and_losing() {
        let mut bars = mk_bars(10);
        // Entry at bar 2 (100.0), exit at bar 5
        bars[3].high = 108.0; // MFE = +8.0 * 10 = +₹80.00 (+4.00R)
        bars[4].low = 98.5; // MAE = -1.5 * 10 = -₹15.00 (-0.75R)

        let win = base_input("LONG", &bars[2].ts, &bars[5].ts);
        let mm_w = compute_mfe_mae(&win, &bars, 2, 5).unwrap();
        assert_eq!(mm_w.mfe.bar_idx, 3);
        assert!((mm_w.mfe.price - 108.0).abs() < 1e-9);
        assert!((mm_w.mfe.currency.unwrap() - 80.0).abs() < 1e-9);
        assert!((mm_w.mfe.r_mult.unwrap() - 4.0).abs() < 1e-9);
        assert_eq!(mm_w.mae.bar_idx, 4);
        assert!((mm_w.mae.currency.unwrap() + 15.0).abs() < 1e-9);
        assert!((mm_w.mae.r_mult.unwrap() + 0.75).abs() < 1e-9);

        let mut lose = win.clone();
        lose.exit_px = 98.0;
        lose.pnl = Some(-20.0);
        lose.r_multiple = Some(-1.0);
        let mm_l = compute_mfe_mae(&lose, &bars, 2, 5).unwrap();
        assert!((mm_l.mfe.currency.unwrap() - 80.0).abs() < 1e-9);
        assert!((mm_l.mae.currency.unwrap() + 15.0).abs() < 1e-9);
        assert!(!mm_l.mfe.pill_text.contains("NaN"));
        assert!(!mm_l.mae.pill_text.contains("inf"));
    }

    #[test]
    fn mfe_mae_short_winning_and_losing() {
        let mut bars = mk_bars(10);
        bars[3].low = 95.0; // MFE for SHORT = +5.0 * 10 = +₹50.00 (+2.50R)
        bars[4].high = 103.0; // MAE for SHORT = -3.0 * 10 = -₹30.00 (-1.50R)

        let mut win = base_input("SHORT", &bars[2].ts, &bars[5].ts);
        win.exit_px = 96.0;
        win.pnl = Some(40.0);
        win.r_multiple = Some(2.0);
        let mm_w = compute_mfe_mae(&win, &bars, 2, 5).unwrap();
        assert_eq!(mm_w.mfe.bar_idx, 3);
        assert!((mm_w.mfe.currency.unwrap() - 50.0).abs() < 1e-9);
        assert!((mm_w.mfe.r_mult.unwrap() - 2.5).abs() < 1e-9);
        assert_eq!(mm_w.mae.bar_idx, 4);
        assert!((mm_w.mae.currency.unwrap() + 30.0).abs() < 1e-9);
        assert!((mm_w.mae.r_mult.unwrap() + 1.5).abs() < 1e-9);

        let mut lose = win.clone();
        lose.exit_px = 102.0;
        lose.pnl = Some(-20.0);
        lose.r_multiple = Some(-1.0);
        let mm_l = compute_mfe_mae(&lose, &bars, 2, 5).unwrap();
        assert!((mm_l.mfe.currency.unwrap() - 50.0).abs() < 1e-9);
        assert!((mm_l.mae.currency.unwrap() + 30.0).abs() < 1e-9);
    }

    #[test]
    fn same_bar_entry_exit_and_zero_risk_safe_fallback() {
        let mut bars = mk_bars(5);
        bars[2].high = 102.0;
        bars[2].low = 99.0;
        let mut flat = base_input("LONG", &bars[2].ts, &bars[2].ts);
        flat.exit_px = 100.0; // zero delta!
        flat.pnl = Some(0.0);
        flat.r_multiple = Some(0.0);
        flat.bars_held = Some(0);
        flat.qty = None; // cannot infer qty either!
        let mm = compute_mfe_mae(&flat, &bars, 2, 2).unwrap();
        assert_eq!(mm.mfe.bar_idx, 2);
        assert_eq!(mm.mae.bar_idx, 2);
        assert!(mm.qty.is_none());
        assert!(mm.risk_per_unit.is_none());
        assert!(!mm.mfe.pill_text.contains("NaN"));
        assert!(!mm.mfe.pill_text.contains("inf"));
        assert!(!mm.mfe.pill_text.contains("0.00R"));
        assert!(mm.mfe.pill_text.contains('%'));
        let view = project_forensic_view(&flat, &bars, false, "");
        assert!(view.has_bars);
        assert_eq!(view.entry_bar_idx, view.exit_bar_idx);
        assert_ne!(view.entry_y_offset, view.exit_y_offset);
    }

    #[test]
    fn bar_window_slicing_40_pre_span_30_post_and_boundary_clamp() {
        let bars = mk_bars(120);
        let win = slice_bars_around_trade(
            &bars,
            &bars[50].ts,
            &bars[55].ts,
            DEFAULT_PRE_BARS,
            DEFAULT_POST_BARS,
        )
        .unwrap();
        assert_eq!(win.entry_idx, 40);
        assert_eq!(win.exit_idx, 45);
        assert_eq!(win.bars.len(), 40 + 6 + 30);

        // Near dataset start
        let head = slice_bars_around_trade(&bars, &bars[5].ts, &bars[7].ts, 40, 30).unwrap();
        assert_eq!(head.entry_idx, 5);
        assert_eq!(head.exit_idx, 7);
        assert_eq!(head.bars.len(), 5 + 3 + 30);

        // Near dataset end
        let tail = slice_bars_around_trade(&bars, &bars[115].ts, &bars[118].ts, 40, 30).unwrap();
        assert_eq!(tail.entry_idx, 40);
        assert_eq!(tail.exit_idx, 43);
        assert_eq!(tail.bars.len(), 40 + 4 + 1);
    }

    #[test]
    fn lru_cache_hit_eviction_latency_and_stale_request_guard() {
        let bars = mk_bars(80);
        let mut cache = ForensicLruCache::new(32);
        for i in 0..33 {
            let k = ForensicSliceKey::new("SYM", "30m", &bars[i].ts, &bars[i + 1].ts);
            cache.insert(k, bars[i..i + 2].to_vec());
        }
        assert_eq!(cache.len(), 32);
        let evicted = ForensicSliceKey::new("SYM", "30m", &bars[0].ts, &bars[1].ts);
        assert!(cache.get(&evicted).is_none());

        let hit_key = ForensicSliceKey::new("SYM", "30m", &bars[10].ts, &bars[11].ts);
        let t0 = Instant::now();
        let hit = cache.get(&hit_key);
        let elapsed = t0.elapsed();
        assert!(hit.is_some());
        assert!(elapsed.as_millis() < 5, "LRU hit took {:?}", elapsed);

        // Stale request guard drops earlier IDs after rapid stepping.
        let mut guard = StaleRequestGuard::default();
        let r1 = guard.next_id();
        let r2 = guard.next_id();
        let r3 = guard.next_id();
        assert!(!guard.is_current(r1));
        assert!(!guard.is_current(r2));
        assert!(guard.is_current(r3));
    }

    #[test]
    fn missing_bars_produces_clean_empty_state_with_nav_intact() {
        let inp = base_input("SHORT", "2026-06-13 11:15:00", "2026-06-13 15:15:00");
        let view = project_forensic_view(&inp, &[], false, "");
        assert!(view.open);
        assert!(!view.has_bars);
        assert!(view.empty_message.contains("AEGISLOG"));
        assert!(view.empty_message.contains("30m"));
        assert!(view.has_next);
        assert!(!view.has_prev);
    }

    #[test]
    fn normalize_ts_key_handles_iso_tz_fraction_and_epoch_ist() {
        assert_eq!(normalize_ts_key("2016-06-14 13:45"), "2016-06-14 13:45:00");
        assert_eq!(
            normalize_ts_key("2016-06-14T13:45:00+05:30"),
            "2016-06-14 13:45:00"
        );
        assert_eq!(
            normalize_ts_key("2016-06-14T13:45:00-04:00"),
            "2016-06-14 13:45:00"
        );
        assert_eq!(
            normalize_ts_key("2016-06-14T13:45:00.250Z"),
            "2016-06-14 13:45:00"
        );
        // 2016-06-14 08:15:00 UTC == 2016-06-14 13:45:00 IST (1465892100s).
        assert_eq!(normalize_ts_key("1465892100"), "2016-06-14 13:45:00");
        assert_eq!(normalize_ts_key("1465892100000"), "2016-06-14 13:45:00");
    }
}
