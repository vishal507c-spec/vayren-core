//! Historical-Download console view-model — presentation only.
//!
//! The broker is selected and authenticated EXCLUSIVELY in the SYSTEM UI;
//! this projection keeps no broker selector, provider status or credential
//! state. All venue facts arrive from the backend bridge (which reads the
//! authoritative SYSTEM session), and missing pieces degrade to honest
//! absence — never invented. Download logic, validation and progress math
//! stay in the preserved Python engine.

use std::collections::HashSet;

/// Download-plan estimate rows (verbatim from `DownloadPanel._update_plan`).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct PlanView {
    pub stocks: String,
    /// Availability / candle coverage counts, kept separate from selection.
    pub universe: String,
    pub interval: String,
    pub range: String,
    pub days: String,
    pub rows: String,
    pub error: String,
}

/// Live run/complete/error/coverage/provider facts — label strings come from
/// the retained `StatusView` (never recomputed here).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct StatusViewFacts {
    pub mode: String, // idle|running|complete|failed|coverage
    pub broker: String,
    pub status: String,
    pub symbol: String,
    pub interval: String,
    pub range: String,
    pub chunk: String,
    pub rows: String,
    pub coverage: String,
    /// Run progress as an f64. A `f32` here would chop a 16,777,217-scale
    /// percentage (or a `bars/done` ratio above 2^24) to a value that no
    /// longer matches the number the backend measured; the label would then
    /// disagree with the row it describes.
    pub progress_pct: f64,
    pub progress_note: String,
    pub perf_rows: String,
    pub perf_elapsed: String,
    pub perf_eta: String,
    pub perf_size: String,
    // complete card
    pub complete_status: String,
    pub complete_rows: String,
    pub complete_coverage: String,
    pub complete_duration: String,
    pub complete_size: String,
    // error card
    pub error_line: String,
    pub error_detail: String,
    pub error_details_shown: bool,
    // coverage card
    pub cov_symbol: String,
    pub cov_interval: String,
    pub cov_range: String,
    pub cov_coverage: String,
    pub cov_rows: String,
}

/// Full download-console state. `pending` wires are drained by the legacy host to
/// the retained panel/manager (never applied here beyond optimistic UI fields).
#[derive(Debug, Clone, PartialEq)]
pub struct DownloadState {
    pub open: bool,
    pub busy: bool,
    pub interval_index: usize,
    pub interval_items: Vec<String>, // display labels (INTERVAL_LABEL order)
    pub symbols: Vec<String>,
    pub selected: Vec<String>,
    /// Symbols that already have candle DBs — a coverage fact, NOT the universe.
    pub with_candles: HashSet<String>,
    pub filter: String,
    pub from_display: String,
    pub to_display: String,
    /// Calendar bounds as `(year, month, day)`, or `None` when the backend has
    /// not reported them. They used to default to the invented
    /// `(2017, 1, 1)`, which rendered a January-2017 calendar and let the
    /// user "pick" a date they never had data for. `None` is honest absence:
    /// the console shows the display strings the backend sent and no calendar
    /// opens until real bounds arrive.
    pub from_ymd: Option<(i32, i32, i32)>,
    pub to_ymd: Option<(i32, i32, i32)>,
    pub plan: PlanView,
    pub status: StatusViewFacts,
    pub log: Vec<String>,
    pub log_expanded: bool,
    // native calendar (view-local): which field is open + shown month
    pub cal_field: String, // "" | "from" | "to"
    pub cal_year: i32,
    pub cal_month: i32, // 1..=12
}

impl Default for DownloadState {
    fn default() -> Self {
        Self {
            open: false,
            busy: false,
            interval_index: 0,
            interval_items: Vec::new(),
            symbols: Vec::new(),
            selected: Vec::new(),
            with_candles: HashSet::new(),
            filter: String::new(),
            from_display: String::new(),
            to_display: String::new(),
            from_ymd: None,
            to_ymd: None,
            plan: PlanView::default(),
            status: StatusViewFacts::default(),
            log: Vec::new(),
            log_expanded: false,
            cal_field: String::new(),
            cal_year: 0,
            cal_month: 0,
        }
    }
}

/// Console actions. Every variant maps 1:1 to a retained-widget method/signal
/// or a manager call in `apply_market_action` (never a native reimplementation).
#[derive(Debug, Clone, PartialEq)]
pub enum DownloadAction {
    Toggle,
    Interval(String), // selected display label (resolved to index here)
    ToggleSymbol(String),
    SelectAll,
    ClearAll,
    SetFilter(String),
    OpenCal(String), // "from" | "to"
    CloseCal,
    CalPrevMonth,
    CalNextMonth,
    PickDay(i32), // day-of-month of the shown month
    QuickRange(String),
    Download,
    CheckCoverage,
    Cancel,
    Retry,
    ViewCoverage,
    ToggleErrorDetails,
    ToggleLog,
    ClearLog,
}

/// Local-only calendar month arithmetic (pure presentation).
fn shift_month(state: &mut DownloadState, delta: i32) {
    let mut m = state.cal_month + delta;
    let mut y = state.cal_year;
    while m < 1 {
        m += 12;
        y -= 1;
    }
    while m > 12 {
        m -= 12;
        y += 1;
    }
    state.cal_month = m;
    state.cal_year = y;
}

impl DownloadState {
    /// Apply a console action locally (optimistic UI: filter, calendar, modal
    /// open/close, chips) and report the wire string when the action must
    /// reach the retained backend. Returns `None` for pure view-local moves.
    pub fn apply(&mut self, action: DownloadAction) -> Option<String> {
        match action {
            DownloadAction::Toggle => {
                self.open = !self.open;
                None
            }
            DownloadAction::Interval(label) => {
                if let Some(i) = self.interval_items.iter().position(|x| *x == label) {
                    self.interval_index = i;
                    Some(format!("dl:interval:{i}"))
                } else {
                    None
                }
            }
            DownloadAction::ToggleSymbol(sym) => {
                if let Some(pos) = self.selected.iter().position(|s| s == &sym) {
                    self.selected.remove(pos);
                } else {
                    self.selected.push(sym.clone());
                    self.selected.sort();
                }
                Some(format!("dl:select:{sym}"))
            }
            DownloadAction::SelectAll => {
                self.selected = self.symbols.clone();
                Some("dl:select-all".to_string())
            }
            DownloadAction::ClearAll => {
                self.selected.clear();
                Some("dl:clear-all".to_string())
            }
            DownloadAction::SetFilter(text) => {
                self.filter = text;
                None
            }
            DownloadAction::OpenCal(which) => {
                // No reported bounds → no calendar. Inventing a month to draw
                // is exactly the "2017-01-01" lie this state used to carry.
                let bounds = if which == "to" {
                    self.to_ymd
                } else {
                    self.from_ymd
                };
                if let Some((y, m, _)) = bounds {
                    self.cal_year = y;
                    self.cal_month = m;
                    self.cal_field = which.to_string();
                }
                None
            }
            DownloadAction::CloseCal => {
                self.cal_field.clear();
                None
            }
            DownloadAction::CalPrevMonth => {
                shift_month(self, -1);
                None
            }
            DownloadAction::CalNextMonth => {
                shift_month(self, 1);
                None
            }
            DownloadAction::PickDay(day) => {
                // The host turns (field, year, month, day) into a setDate on
                // the retained QDateEdit (which refreshes the plan); close the
                // calendar optimistically like a popup commit.
                let field = std::mem::take(&mut self.cal_field);
                // No calendar open (or a month the calendar never set) means
                // there is no date to pick: emitting `day::0:0:15` would tell
                // the backend to set the date to year 0, month 0, day 15.
                if field.is_empty()
                    || self.cal_month < 1
                    || self.cal_month > 12
                    || day < 1
                    || day > days_in_month(self.cal_year, self.cal_month)
                {
                    return None;
                }
                Some(format!(
                    "dl:day:{field}:{}:{}:{}",
                    self.cal_year, self.cal_month, day
                ))
            }
            DownloadAction::QuickRange(caption) => {
                // Dates refresh from the snapshot; clear the calendar optimistically.
                self.cal_field.clear();
                Some(format!("dl:quick:{caption}"))
            }
            DownloadAction::Download => {
                // Visible pending state ONLY — never a success claim. The
                // authoritative snapshot from the gateway replaces this as
                // soon as the command result arrives.
                self.status.mode = "pending".to_string();
                self.status.progress_note = "Starting Download...".to_string();
                self.plan.error.clear();
                Some("dl:download".to_string())
            }
            DownloadAction::CheckCoverage => Some("dl:coverage".to_string()),
            DownloadAction::Cancel => Some("dl:cancel".to_string()),
            DownloadAction::Retry => {
                self.status.mode = "pending".to_string();
                self.status.progress_note = "Starting Download...".to_string();
                self.plan.error.clear();
                Some("dl:retry".to_string())
            }
            DownloadAction::ViewCoverage => Some("dl:view-coverage".to_string()),
            DownloadAction::ToggleErrorDetails => {
                self.status.error_details_shown = !self.status.error_details_shown;
                Some("dl:error-details".to_string())
            }
            DownloadAction::ToggleLog => {
                self.log_expanded = !self.log_expanded;
                Some("dl:log".to_string())
            }
            DownloadAction::ClearLog => {
                self.log.clear();
                Some("dl:log-clear".to_string())
            }
        }
    }
}

// ── projection (flat render view bound by market.slint) ─────────────────────

#[derive(Debug, Clone, PartialEq)]
pub struct CalDay {
    pub day: i32, // 0 = leading/trailing blank
    pub label: String,
    pub x: f32, // column 0..6
    pub y: f32, // row 0..5
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct DownloadView {
    pub open: bool,
    pub busy: bool,
    pub interval_index: usize,
    pub interval_label: String,
    pub interval_items: Vec<String>, // display labels (INTERVAL_LABEL order)
    pub selected_count: usize,
    pub selected_text: String, // "Selected: N" (Rust-formatted; no .slint interp)
    pub progress_text: String, // "NN%" run-card progress (Rust-formatted)
    pub stock_rows: Vec<DlStock>, // filtered checklist rows (symbol + checked)
    pub chips: Vec<String>,
    pub chips_note: String,
    pub filter: String,
    pub from_display: String,
    pub to_display: String,
    pub plan: PlanView,
    pub status: StatusViewFacts,
    pub log: Vec<String>,
    pub log_expanded: bool,
    pub cal_open: bool,
    pub cal_title: String,
    pub cal_days: Vec<CalDay>,
    pub weekday_labels: Vec<String>,
}

/// One checklist row (filtered universe + its selection flag).
#[derive(Debug, Clone, PartialEq)]
pub struct DlStock {
    pub symbol: String,
    pub selected: bool,
    pub has_candles: bool,
}

const WEEKDAYS: [&str; 7] = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];

fn days_in_month(year: i32, month: i32) -> i32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if (year % 4 == 0 && year % 100 != 0) || year % 400 == 0 {
                29
            } else {
                28
            }
        }
        _ => 30,
    }
}

/// Leading blank cells before the 1st, in a Monday-first grid (0..6).
fn first_weekday_offset(year: i32, month: i32) -> i32 {
    // Tomohiko Sakamoto: day-of-week of the 1st (0 = Sunday .. 6 = Saturday).
    let t = [0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4];
    let mut y = year;
    let m = month;
    if m < 3 {
        y -= 1;
    }
    let dow = (y + y / 4 - y / 100 + y / 400 + i32::from(t[(m - 1) as usize]) + 1) % 7;
    // Monday-first grid: Sunday(0) sits in the last column -> offset (dow+6)%7.
    (dow + 6).rem_euclid(7)
}

pub fn project_download(state: &DownloadState) -> DownloadView {
    let needle = state.filter.trim().to_uppercase();
    // A Set lookup keeps a 3,000-symbol universe responsive even with Select
    // All (the old per-row linear scan was O(universe x selected)).
    let selected: HashSet<&str> = state.selected.iter().map(String::as_str).collect();
    let stock_rows: Vec<DlStock> = state
        .symbols
        .iter()
        .filter(|s| needle.is_empty() || s.to_uppercase().contains(&needle))
        .map(|s| DlStock {
            symbol: s.clone(),
            selected: selected.contains(s.as_str()),
            has_candles: state.with_candles.contains(s.as_str()),
        })
        .collect();
    let selected_sorted = state.selected.clone();
    let (chips, chips_note) = if selected_sorted.is_empty() {
        (Vec::new(), String::new())
    } else if selected_sorted.len() <= 6 {
        (selected_sorted.clone(), String::new())
    } else {
        (
            Vec::new(),
            format!("{} stocks selected", selected_sorted.len()),
        )
    };
    let interval_label = state
        .interval_items
        .get(state.interval_index)
        .cloned()
        .unwrap_or_default();
    // The STOCK COUNT is derived from the authoritative selected list, never
    // from a separately transported backend counter: a stale or dropped
    // counter used to render "0" while three checkboxes were visibly checked.
    let mut plan = state.plan.clone();
    plan.stocks = state.selected.len().to_string();
    let active_job = state.busy || matches!(state.status.mode.as_str(), "pending" | "running");
    if active_job && plan.error == "Select at least one stock." {
        plan.error.clear();
    }
    if plan.universe.is_empty() {
        let with_candles = state
            .symbols
            .iter()
            .filter(|s| state.with_candles.contains(s.as_str()))
            .count();
        plan.universe = format!(
            "{} available · {} with candles · {} need download",
            state.symbols.len(),
            with_candles,
            state.symbols.len().saturating_sub(with_candles)
        );
    }

    // Calendar grid (6 rows x 7 cols).
    let mut cal_days: Vec<CalDay> = Vec::new();
    if !state.cal_field.is_empty() {
        let total = days_in_month(state.cal_year, state.cal_month);
        let lead = first_weekday_offset(state.cal_year, state.cal_month);
        let mut cells = lead + total;
        while cells % 7 != 0 {
            cells += 1;
        }
        let cols = 7.0f32;
        for i in 0..cells {
            let day_num = i - lead;
            let real = day_num >= 1 && day_num <= total;
            let col = (i as f32) % cols;
            let row = (i as f32 / cols).floor();
            cal_days.push(CalDay {
                day: if real { day_num } else { 0 },
                label: if real {
                    day_num.to_string()
                } else {
                    String::new()
                },
                x: col,
                y: row,
            });
        }
    }
    let cal_title = format!("{} {}", month_name(state.cal_month), state.cal_year);

    DownloadView {
        open: state.open,
        busy: state.busy,
        interval_index: state.interval_index,
        interval_label,
        interval_items: state.interval_items.clone(),
        selected_count: state.selected.len(),
        selected_text: format!("Selected: {}", state.selected.len()),
        progress_text: format!("{:.0}%", state.status.progress_pct),
        stock_rows,
        chips,
        chips_note,
        filter: state.filter.clone(),
        from_display: state.from_display.clone(),
        to_display: state.to_display.clone(),
        plan,
        status: state.status.clone(),
        log: state.log.clone(),
        log_expanded: state.log_expanded,
        cal_open: !state.cal_field.is_empty(),
        cal_title,
        cal_days,
        weekday_labels: WEEKDAYS.iter().map(|s| s.to_string()).collect(),
    }
}

fn month_name(m: i32) -> &'static str {
    [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ][(m.clamp(1, 12) - 1) as usize]
}

// ── snapshot parse (retained-panel facts -> DownloadState) ──────────────────

fn dl_str(v: &serde_json::Value, key: &str) -> String {
    v.get(key)
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string()
}

/// f64 read with an explicit non-finite guard: a `NaN` percentage would render
/// as "NaN%" in the run card and would compare false against every threshold.
fn dl_f64(v: &serde_json::Value, key: &str) -> f64 {
    v.get(key)
        .and_then(|x| x.as_f64())
        .filter(|x| x.is_finite())
        .unwrap_or(0.0)
}

fn dl_bool(v: &serde_json::Value, key: &str) -> bool {
    v.get(key).and_then(|x| x.as_bool()).unwrap_or(false)
}

fn dl_list(v: &serde_json::Value, key: &str) -> Vec<String> {
    v.get(key)
        .and_then(|x| x.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|t| t.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

/// Merge the `download` object from the bridge snapshot into `state`,
/// PRESERVING all view-local fields (open toggle, calendar, modal, filter,
/// optimistic selection) — the backend facts overwrite only what legacy owns.
pub fn apply_download_snapshot(state: &mut DownloadState, value: &serde_json::Value) {
    state.busy = dl_bool(value, "busy");
    state.interval_items = dl_list(value, "interval_items");
    if let Some(i) = value.get("interval_index").and_then(|x| x.as_u64()) {
        state.interval_index = i as usize;
    }
    state.symbols = dl_list(value, "universe");
    state.with_candles = dl_list(value, "with_candles").into_iter().collect();
    // Backend selection wins over optimistic ONLY when it differs (the host
    // round-trip); otherwise keep optimistic so the checkbox feels instant.
    if let Some(sel) = value.get("selected").and_then(|x| x.as_array()) {
        state.selected = sel
            .iter()
            .filter_map(|t| t.as_str().map(str::to_string))
            .collect();
    }
    state.from_display = dl_str(value, "from_display");
    state.to_display = dl_str(value, "to_display");
    if let Some(cal) = value.get("calendar").and_then(|x| x.as_object()) {
        for (key, slot) in [("from", &mut state.from_ymd), ("to", &mut state.to_ymd)] {
            if let Some(f) = cal.get(key) {
                // All three parts or nothing: a partial calendar must not
                // fabricate the missing bound (the old code defaulted to
                // 2017/1/1, inventing a date the user never chose).
                let parsed = (
                    f.get("year").and_then(|x| x.as_i64()),
                    f.get("month").and_then(|x| x.as_i64()),
                    f.get("day").and_then(|x| x.as_i64()),
                );
                if let (Some(y), Some(m), Some(d)) = parsed {
                    if (1970..=2099).contains(&y) && (1..=12).contains(&m) && (1..=31).contains(&d)
                    {
                        *slot = Some((y as i32, m as i32, d as i32));
                    }
                }
            }
        }
    }
    if let Some(plan) = value.get("plan") {
        state.plan = PlanView {
            stocks: dl_str(plan, "stocks"),
            universe: dl_str(plan, "universe"),
            interval: dl_str(plan, "interval"),
            range: dl_str(plan, "range"),
            days: dl_str(plan, "days"),
            rows: dl_str(plan, "rows"),
            error: dl_str(plan, "error"),
        };
    }
    if let Some(st) = value.get("status") {
        let s = &mut state.status;
        s.mode = dl_str(st, "mode");
        s.broker = dl_str(st, "run_broker");
        s.status = dl_str(st, "run_status");
        s.symbol = dl_str(st, "run_symbol");
        s.interval = dl_str(st, "run_interval");
        s.range = dl_str(st, "run_range");
        s.chunk = dl_str(st, "run_chunk");
        s.rows = dl_str(st, "run_rows");
        s.coverage = dl_str(st, "run_coverage");
        s.progress_pct = dl_f64(st, "progress_pct");
        s.progress_note = dl_str(st, "progress_note");
        s.perf_rows = dl_str(st, "perf_rows");
        s.perf_elapsed = dl_str(st, "perf_elapsed");
        s.perf_eta = dl_str(st, "perf_eta");
        s.perf_size = dl_str(st, "perf_size");
        s.complete_status = dl_str(st, "complete_status");
        s.complete_rows = dl_str(st, "complete_rows");
        s.complete_coverage = dl_str(st, "complete_coverage");
        s.complete_duration = dl_str(st, "complete_duration");
        s.complete_size = dl_str(st, "complete_size");
        s.error_line = dl_str(st, "error_line");
        s.error_detail = dl_str(st, "error_detail");
        s.cov_symbol = dl_str(st, "cov_symbol");
        s.cov_interval = dl_str(st, "cov_interval");
        s.cov_range = dl_str(st, "cov_range");
        s.cov_coverage = dl_str(st, "cov_coverage");
        s.cov_rows = dl_str(st, "cov_rows");
    }
    state.log = dl_list(value, "log");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn monday_first_grid_offsets() {
        // 2024-09-01 was a Sunday -> Monday-first grid leads with 6 blanks.
        assert_eq!(first_weekday_offset(2024, 9), 6);
        // 2017-01-01 was a Sunday -> 6 blanks.
        assert_eq!(first_weekday_offset(2017, 1), 6);
        // 2024-09-02 Monday -> offset for the 1st is 6; verify a Monday-first
        // month: 2023-10-01 was a Sunday (6), 2023-11-01 Wednesday (2).
        assert_eq!(first_weekday_offset(2023, 11), 2);
    }

    #[test]
    fn leap_and_month_lengths() {
        assert_eq!(days_in_month(2024, 2), 29);
        assert_eq!(days_in_month(2023, 2), 28);
        assert_eq!(days_in_month(2000, 2), 29);
        assert_eq!(days_in_month(1900, 2), 28);
        assert_eq!(days_in_month(2024, 4), 30);
        assert_eq!(days_in_month(2024, 12), 31);
    }

    #[test]
    fn toggle_and_calendar_are_view_local() {
        let mut st = DownloadState::default();
        assert_eq!(st.apply(DownloadAction::Toggle), None);
        assert!(st.open);
        // Re-pinned: the calendar only opens once the backend has REPORTED
        // bounds. The old default `(2017, 1, 1)` let the picker open on a
        // January-2017 month the user never chose, and picking a day there
        // would request data outside any real range. With no reported bounds
        // the honest answer is "no calendar".
        assert_eq!(st.apply(DownloadAction::OpenCal("from".to_string())), None);
        assert_eq!(st.cal_field, "");
        assert_eq!(st.apply(DownloadAction::PickDay(15)), None);

        // Real bounds arrive from the snapshot → the calendar works as before.
        st.from_ymd = Some((2024, 1, 1));
        st.to_ymd = Some((2026, 9, 15));
        assert_eq!(st.apply(DownloadAction::OpenCal("from".to_string())), None);
        assert_eq!(st.cal_field, "from");
        assert_eq!((st.cal_year, st.cal_month), (2024, 1));
        assert_eq!(st.apply(DownloadAction::CalPrevMonth), None);
        assert_eq!((st.cal_year, st.cal_month), (2023, 12));
        assert_eq!(
            st.apply(DownloadAction::PickDay(15)),
            Some("dl:day:from:2023:12:15".to_string())
        );
        assert!(st.cal_field.is_empty());
        // "to" opens its own bound, not the "from" one.
        assert_eq!(st.apply(DownloadAction::OpenCal("to".to_string())), None);
        assert_eq!((st.cal_year, st.cal_month), (2026, 9));
    }

    #[test]
    fn selection_optimistic_and_queued() {
        let mut st = DownloadState {
            symbols: vec!["A".to_string(), "B".to_string()],
            ..Default::default()
        };
        assert_eq!(
            st.apply(DownloadAction::ToggleSymbol("A".to_string())),
            Some("dl:select:A".to_string())
        );
        assert_eq!(st.selected, vec!["A".to_string()]);
        st.apply(DownloadAction::ToggleSymbol("B".to_string()));
        assert_eq!(st.selected, vec!["A".to_string(), "B".to_string()]);
        assert_eq!(
            st.apply(DownloadAction::ClearAll),
            Some("dl:clear-all".to_string())
        );
        assert!(st.selected.is_empty());
        assert_eq!(
            st.apply(DownloadAction::SelectAll),
            Some("dl:select-all".to_string())
        );
        assert_eq!(st.selected.len(), 2);
    }

    #[test]
    fn calendar_bounds_come_from_the_snapshot_or_are_absent_never_invented() {
        let mut st = DownloadState::default();
        // No calendar object at all → no bounds, no invented 2017-01-01.
        apply_download_snapshot(&mut st, &serde_json::json!({"busy": false}));
        assert_eq!(st.from_ymd, None);
        assert_eq!(st.to_ymd, None);

        // A PARTIAL calendar must not fabricate the missing parts.
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({"calendar": {"from": {"year": 2024, "month": 5}}}),
        );
        assert_eq!(st.from_ymd, None, "a partial calendar is not a bound");
        assert_eq!(st.to_ymd, None);

        // An impossible calendar is rejected, not clamped into a real date.
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({"calendar": {"from": {"year": 2024, "month": 13, "day": 1}}}),
        );
        assert_eq!(st.from_ymd, None);

        // A complete, valid calendar lands.
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "calendar": {
                    "from": {"year": 2019, "month": 9, "day": 19},
                    "to": {"year": 2026, "month": 8, "day": 18}
                },
                "status": {"progress_pct": 16777217.0}
            }),
        );
        assert_eq!(st.from_ymd, Some((2019, 9, 19)));
        assert_eq!(st.to_ymd, Some((2026, 8, 18)));
        // Progress keeps full f64 precision: 16777217 is exactly
        // representable in f64 but NOT in f32 (which would round to 16777216).
        assert_eq!(st.status.progress_pct, 16777217.0);
        assert_eq!(st.status.progress_pct as f32, 16777216.0);

        // A non-finite percentage is honest zero, not NaN.
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({"status": {"progress_pct": null}}),
        );
        assert_eq!(st.status.progress_pct, 0.0);
    }

    #[test]
    fn plan_count_follows_selection_and_download_shows_pending() {
        let mut st = DownloadState::default();
        st.symbols = vec!["360ONE".into(), "AARTIIND".into(), "ACUTAAS".into()];
        st.selected = st.symbols.clone();
        st.plan.stocks = "0".into(); // stale backend counter must NOT win
        let view = project_download(&st);
        assert_eq!(view.plan.stocks, "3");
        assert_eq!(view.selected_count, 3);
        assert_eq!(
            st.apply(DownloadAction::Download).as_deref(),
            Some("dl:download")
        );
        assert_eq!(st.status.mode, "pending");
        assert_eq!(st.status.progress_note, "Starting Download...");
    }

    #[test]
    fn large_authoritative_universe_stays_exact_and_responsive() {
        let mut st = DownloadState::default();
        st.symbols = (0..3143).map(|i| format!("EQ{i:04}")).collect();
        st.with_candles = (0..22).map(|i| format!("EQ{i:04}")).collect();
        st.selected = st.symbols.clone(); // Select All
        let view = project_download(&st);
        assert_eq!(view.stock_rows.len(), 3143);
        assert!(view.stock_rows.iter().all(|row| row.selected));
        assert!(view.stock_rows[0].has_candles);
        assert!(!view.stock_rows[22].has_candles);
        assert_eq!(view.plan.stocks, "3143");
        assert_eq!(
            view.plan.universe,
            "3143 available · 22 with candles · 3121 need download"
        );

        // Search runs over the full universe, not just the rendered slice.
        st.filter = "EQ3142".into();
        let filtered = project_download(&st);
        assert_eq!(filtered.stock_rows.len(), 1);
        assert_eq!(filtered.stock_rows[0].symbol, "EQ3142");
    }

    #[test]
    fn snapshot_merges_backend_and_keeps_local() {
        let mut st = DownloadState::default();
        st.open = true; // user opened via rail
        let value: serde_json::Value = serde_json::from_str(
            r#"{"busy":false,"interval_items":["1m","5m","15m","30m","1h"],"interval_index":2,
               "universe":["A","B"],"selected":["A"],"with_candles":["A"],"from_display":"01 Jan 2017",
               "to_display":"15 Sep 2026","plan":{"stocks":"0","interval":"15m","range":"x",
               "days":"2400","rows":"~576K","error":""},
               "log":["→ ready"]}"#,
        )
        .unwrap();
        apply_download_snapshot(&mut st, &value);
        assert!(st.open); // view-local preserved
        assert_eq!(st.interval_index, 2);
        assert_eq!(st.selected, vec!["A".to_string()]);
        assert_eq!(st.plan.rows, "~576K");
        let view = project_download(&st);
        assert_eq!(view.interval_label, "15m");
        assert_eq!(view.chips, vec!["A".to_string()]);
        assert_eq!(view.selected_count, 1);
        assert_eq!(view.plan.stocks, "1"); // stale backend counter must not win
        assert!(view.stock_rows[0].has_candles);
        assert!(!view.stock_rows[1].has_candles);
        assert_eq!(
            view.plan.universe,
            "2 available · 1 with candles · 1 need download"
        );
    }

    #[test]
    fn active_job_projects_broker_and_hides_empty_selection_warning() {
        let mut st = DownloadState::default();
        let value: serde_json::Value = serde_json::from_str(
            r#"{"busy":true,"interval_items":["1m","5m","15m","30m","1h"],"interval_index":2,
               "universe":["AAATECH"],"selected":[],
               "plan":{"stocks":"0","interval":"15m","range":"x","days":"","rows":"","error":"Select at least one stock."},
               "status":{"mode":"running","run_broker":"FYERS","run_status":"Waiting to retry (16:15:00 IST)","run_symbol":"AAATECH","run_interval":"15m","run_chunk":"01/04 · 2024-01-01 → 2024-04-01","run_rows":"0","run_coverage":"No candles in DB yet"}}"#,
        )
        .unwrap();
        apply_download_snapshot(&mut st, &value);
        assert_eq!(st.status.broker, "FYERS");
        assert!(st.status.status.contains("Waiting to retry"));
        assert!(st.status.chunk.contains("01/04"));
        let view = project_download(&st);
        assert_eq!(view.plan.error, "");
        assert_eq!(view.status.broker, "FYERS");
    }
}
