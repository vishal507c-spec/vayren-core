//! Historical-Download console view-model — presentation only.
//!
//! The broker is selected and authenticated EXCLUSIVELY in the SYSTEM UI;
//! this projection keeps no broker selector, provider status or credential
//! state. All venue facts arrive from the backend bridge (which reads the
//! authoritative SYSTEM session), and missing pieces degrade to honest
//! absence — never invented. Download logic, validation and progress math
//! stay in the preserved Python engine.

use std::collections::HashSet;
use std::time::{Duration, Instant};

const CANCEL_ACK_TIMEOUT: Duration = Duration::from_secs(10);

/// One symbol's live or final row in the Symbol Status table.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct DlSymbolStatus {
    pub symbol: String,
    /// Pending | Running | Waiting | Retrying | Completed | Failed | Cancelled
    pub status: String,
    pub rows: String,
    pub progress: String,
    pub last_message: String,
}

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
    /// Single authoritative backend state:
    /// IDLE | RUNNING | CANCELLING | CANCELLED | COMPLETED | COMPLETED_WITH_ERRORS | FAILED
    pub run_state: String,
    /// Sticky status bar badge label:
    /// IDLE | RUNNING | WAITING FOR BROKER | SAVING | RETRYING | CANCELLING |
    /// CANCELLED | COMPLETED | COMPLETED WITH ERRORS | FAILED
    pub phase_label: String,
    pub cancel_acknowledged: bool,
    pub broker: String,
    pub status: String,
    pub symbol: String,
    pub interval: String,
    pub range: String,
    pub chunk: String,
    pub chunk_label: String,
    pub current_date_range: String,
    pub rows: String,
    pub coverage: String,
    pub watchlist_label: String,
    pub symbols_progress: String,
    pub symbols_completed_text: String,
    pub missing_symbols_text: String,
    pub local_coverage: String,
    pub missing_range: String,
    pub saved_rows: String,
    pub rate_limit_status: String,
    pub last_error: String,
    pub simple_error: String,
    pub failed_count: i32,
    pub failed_symbols_text: String,
    pub failed_overview: String,
    /// Run progress as an f64. A `f32` here would chop a 16,777,217-scale
    /// percentage (or a `bars/done` ratio above 2^24) to a value that no
    /// longer matches the number the backend measured; the label would then
    /// disagree with the row it describes.
    pub progress_pct: f64,
    pub overall_pct: f64,
    pub chunk_pct: f64,
    pub speed_text: String,
    pub last_activity_at: String,
    pub no_progress_s: i32,
    pub stall_note: String,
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
    /// Broker history capability was actually verified (not guessed).
    pub broker_known: bool,
    /// Plain-language next step when the broker answer is unknown/failed.
    pub broker_action: String,
    /// One-line "what to do next" for the coverage card.
    pub next_action: String,
    /// The completed run's exact selection/range was read back from SQLite.
    pub coverage_verified: bool,
    /// Human-readable verification result (rows present or what is missing).
    pub verification_note: String,
    /// Rows for the EXACT selection + requested range (never a DB-wide count).
    pub range_rows: String,
    /// Whole-DB row total, kept separate so the two facts never mix.
    pub db_total_rows: String,
    /// One-line notice for user-excluded sessions (shown once).
    pub exclusion_notice: String,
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
    // Watchlist scoping and institutional plan summary fields
    pub watchlist_name: String,
    pub watchlists: Vec<String>,
    pub watchlist_label: String,
    pub symbols_summary: String,
    pub requested_range: String,
    pub local_coverage: String,
    pub downloadable_from_broker: String,
    pub unavailable_from_broker: String,
    pub remaining_rows: String,
    pub missing_range: String,
    pub missing_rows: String,
    pub remaining_symbols_text: String,
    pub missing_symbols_text: String,
    pub symbol_rows: Vec<DlSymbolStatus>,
    // Cancellation & UI confirmation workflow (local presentation state only)
    pub cancel_pending: bool,
    pub cancel_timed_out: bool,
    pub cancel_requested_at: Option<Instant>,
    pub close_confirm_open: bool,
    pub close_after_cancel: bool,
    pub clear_log_confirm_open: bool,
    pub coverage_loading: bool,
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
            status: StatusViewFacts {
                run_state: "IDLE".to_string(),
                phase_label: "IDLE".to_string(),
                speed_text: "—".to_string(),
                last_activity_at: "—".to_string(),
                ..Default::default()
            },
            log: Vec::new(),
            log_expanded: false,
            cal_field: String::new(),
            cal_year: 0,
            cal_month: 0,
            watchlist_name: "All Symbols".to_string(),
            watchlists: vec!["All Symbols".to_string()],
            watchlist_label: String::new(),
            symbols_summary: String::new(),
            requested_range: String::new(),
            local_coverage: String::new(),
            downloadable_from_broker: String::new(),
            unavailable_from_broker: String::new(),
            remaining_rows: String::new(),
            missing_range: String::new(),
            missing_rows: String::new(),
            remaining_symbols_text: String::new(),
            missing_symbols_text: String::new(),
            symbol_rows: Vec::new(),
            cancel_pending: false,
            cancel_timed_out: false,
            cancel_requested_at: None,
            close_confirm_open: false,
            close_after_cancel: false,
            clear_log_confirm_open: false,
            coverage_loading: false,
        }
    }
}

/// Console actions. Every variant maps 1:1 to a retained-widget method/signal
/// or a manager call in `apply_market_action` (never a native reimplementation).
#[derive(Debug, Clone, PartialEq)]
pub enum DownloadAction {
    Toggle,
    ConfirmCancelAndClose,
    DismissCloseConfirm,
    Interval(String), // selected display label (resolved to index here)
    ToggleSymbol(String),
    SelectAll,
    ClearAll,
    SetFilter(String),
    SelectWatchlist(String),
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
    RequestClearLog,
    ConfirmClearLog,
    CancelClearLog,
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
    /// True while a download run is actively executing or cancelling.
    pub fn is_active(&self) -> bool {
        self.busy || matches!(self.status.run_state.as_str(), "RUNNING" | "CANCELLING")
    }

    /// True while a continuity proposal waits for explicit approval.
    pub fn is_awaiting_approval(&self) -> bool {
        self.status.run_state == "AWAITING_APPROVAL"
    }

    /// Tick bounded cancellation acknowledgement timeout (10s).
    /// Returns `true` when transitioning to timed-out so the UI can refresh.
    pub fn tick_cancel_timeout(&mut self, now: Instant) -> bool {
        if !self.cancel_pending || self.status.cancel_acknowledged {
            return false;
        }
        if let Some(t0) = self.cancel_requested_at {
            if now.saturating_duration_since(t0) >= CANCEL_ACK_TIMEOUT {
                self.cancel_pending = false;
                self.cancel_timed_out = true;
                self.status.progress_note = "Cancellation timed out".to_string();
                return true;
            }
        }
        false
    }

    fn request_cancel(&mut self, close_after: bool) -> Option<String> {
        if self.cancel_pending || self.status.run_state == "CANCELLING" {
            if close_after {
                self.close_after_cancel = true;
                self.close_confirm_open = false;
            }
            return None;
        }
        self.cancel_pending = true;
        self.cancel_timed_out = false;
        self.cancel_requested_at = Some(Instant::now());
        self.close_confirm_open = false;
        self.close_after_cancel = close_after;
        Some("dl:cancel".to_string())
    }

    /// Apply a console action locally (optimistic UI: filter, calendar, modal
    /// open/close, chips) and report the wire string when the action must
    /// reach the retained backend. Returns `None` for pure view-local moves.
    pub fn apply(&mut self, action: DownloadAction) -> Option<String> {
        if self.is_active() {
            match action {
                DownloadAction::Toggle => {
                    if !self.open {
                        self.open = true;
                    } else {
                        self.close_confirm_open = !self.close_confirm_open;
                    }
                    return None;
                }
                DownloadAction::ConfirmCancelAndClose => {
                    return self.request_cancel(true);
                }
                DownloadAction::DismissCloseConfirm => {
                    self.close_confirm_open = false;
                    self.close_after_cancel = false;
                    return None;
                }
                DownloadAction::Cancel => return self.request_cancel(false),
                DownloadAction::SetFilter(text) => {
                    self.filter = text;
                    return None;
                }
                DownloadAction::CloseCal => {
                    self.cal_field.clear();
                    return None;
                }
                DownloadAction::ToggleErrorDetails => {
                    self.status.error_details_shown = !self.status.error_details_shown;
                    return Some("dl:error-details".to_string());
                }
                DownloadAction::ToggleLog => {
                    self.log_expanded = !self.log_expanded;
                    return Some("dl:log".to_string());
                }
                DownloadAction::RequestClearLog => {
                    self.clear_log_confirm_open = true;
                    return None;
                }
                DownloadAction::ConfirmClearLog => {
                    self.clear_log_confirm_open = false;
                    self.log.clear();
                    return Some("dl:log-clear".to_string());
                }
                DownloadAction::CancelClearLog => {
                    self.clear_log_confirm_open = false;
                    return None;
                }
                DownloadAction::ClearLog => {
                    self.clear_log_confirm_open = false;
                    self.log.clear();
                    return Some("dl:log-clear".to_string());
                }
                _ => return None,
            }
        }
        match action {
            DownloadAction::Toggle => {
                self.close_confirm_open = false;
                self.close_after_cancel = false;
                self.open = !self.open;
                None
            }
            DownloadAction::ConfirmCancelAndClose => {
                self.close_confirm_open = false;
                self.close_after_cancel = false;
                self.open = false;
                None
            }
            DownloadAction::DismissCloseConfirm => {
                self.close_confirm_open = false;
                self.close_after_cancel = false;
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
                if !self.selected.is_empty() && self.plan.error == "Select at least one stock." {
                    self.plan.error.clear();
                }
                Some(format!("dl:select:{sym}"))
            }
            DownloadAction::SelectAll => {
                self.selected = self.symbols.clone();
                self.plan.error.clear();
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
            DownloadAction::SelectWatchlist(name) => {
                let norm = name.trim().to_string();
                if !norm.is_empty() {
                    self.watchlist_name = norm.clone();
                    self.plan.error.clear();
                    return Some(format!("dl:watchlist:{norm}"));
                }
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
                // A pending continuity proposal: Download means "include the
                // missing period", never a silent expanded request.
                if self.is_awaiting_approval() {
                    self.status.mode = "pending".to_string();
                    self.status.progress_note =
                        "Including the missing period and starting Download...".to_string();
                    return Some("dl:include-missing".to_string());
                }
                // Single active run guard + honest pending state until the
                // authoritative backend snapshot replaces it.
                self.status.mode = "pending".to_string();
                self.status.progress_note = "Starting Download...".to_string();
                self.plan.error.clear();
                self.cancel_pending = false;
                self.cancel_timed_out = false;
                self.cancel_requested_at = None;
                self.status.cancel_acknowledged = false;
                if !self.selected.is_empty() {
                    self.busy = true;
                    self.status.run_state = "RUNNING".to_string();
                    self.status.phase_label = "RUNNING".to_string();
                    if self.status.overall_pct < 1.0 {
                        self.status.overall_pct = 1.0;
                        self.status.progress_pct = 1.0;
                    }
                }
                Some("dl:download".to_string())
            }
            DownloadAction::CheckCoverage => {
                // Paint the check immediately; the authoritative coverage
                // snapshot replaces this within the round-trip.
                self.status.mode = "coverage".to_string();
                self.status.progress_note = "Checking coverage...".to_string();
                Some("dl:coverage".to_string())
            }
            DownloadAction::Cancel => {
                if self.is_awaiting_approval() {
                    self.status.progress_note = "Discarding the continuity proposal…".to_string();
                    return Some("dl:discard-continuity".to_string());
                }
                None
            }
            DownloadAction::Retry => {
                if self.status.failed_count <= 0 {
                    return None;
                }
                self.busy = true;
                self.status.mode = "pending".to_string();
                self.status.run_state = "RUNNING".to_string();
                self.status.phase_label = "RETRYING".to_string();
                self.status.progress_note = "Retrying failed symbols...".to_string();
                self.status.cancel_acknowledged = false;
                self.cancel_pending = false;
                self.cancel_timed_out = false;
                self.cancel_requested_at = None;
                self.plan.error.clear();
                Some("dl:retry-failed".to_string())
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
            DownloadAction::RequestClearLog => {
                self.clear_log_confirm_open = true;
                None
            }
            DownloadAction::ConfirmClearLog => {
                self.clear_log_confirm_open = false;
                self.log.clear();
                Some("dl:log-clear".to_string())
            }
            DownloadAction::CancelClearLog => {
                self.clear_log_confirm_open = false;
                None
            }
            DownloadAction::ClearLog => {
                self.clear_log_confirm_open = false;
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
    pub is_active: bool,
    pub run_state: String,
    pub phase_label: String,
    pub interval_index: usize,
    pub interval_label: String,
    pub interval_items: Vec<String>, // display labels (INTERVAL_LABEL order)
    pub selected_count: usize,
    pub selected_text: String, // "Selected: N" (Rust-formatted; no .slint interp)
    pub progress_text: String, // "NN%" run-card progress (Rust-formatted)
    pub overall_pct: f64,
    pub chunk_pct: f64,
    pub overall_progress_text: String,
    pub chunk_progress_text: String,
    pub can_download: bool,
    pub can_cancel: bool,
    pub cancel_button_text: String,
    pub cancel_button_enabled: bool,
    pub can_retry_failed: bool,
    pub retry_button_text: String,
    pub close_confirm_open: bool,
    pub clear_log_confirm_open: bool,
    pub stock_rows: Vec<DlStock>, // filtered checklist rows (symbol + checked)
    pub symbol_rows: Vec<DlSymbolStatus>,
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
    pub watchlist_name: String,
    pub watchlists: Vec<String>,
    pub watchlist_label: String,
    pub symbols_summary: String,
    pub requested_range: String,
    pub local_coverage: String,
    pub downloadable_from_broker: String,
    pub unavailable_from_broker: String,
    pub remaining_rows: String,
    pub missing_range: String,
    pub missing_rows: String,
    pub remaining_symbols_text: String,
    pub missing_symbols_text: String,
    pub symbols_completed_text: String,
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

    let n = state.selected.len();
    let watchlist_label = if !state.watchlist_label.is_empty() {
        state.watchlist_label.clone()
    } else {
        format!("{} ({} symbols)", state.watchlist_name, state.symbols.len())
    };
    let symbols_summary = if !state.symbols_summary.is_empty() {
        state.symbols_summary.clone()
    } else {
        format!("{n} selected of {}", state.symbols.len())
    };
    let requested_range = if !state.requested_range.is_empty() {
        state.requested_range.clone()
    } else if !state.from_display.is_empty() && !state.to_display.is_empty() {
        format!("{} → {}", state.from_display, state.to_display)
    } else {
        "Select dates".to_string()
    };
    let local_coverage = if !state.local_coverage.is_empty() {
        state.local_coverage.clone()
    } else {
        "Select stocks to inspect local DB".to_string()
    };
    let downloadable_from_broker = if !state.downloadable_from_broker.is_empty() {
        state.downloadable_from_broker.clone()
    } else {
        "Check Coverage".to_string()
    };
    let unavailable_from_broker = if !state.unavailable_from_broker.is_empty() {
        state.unavailable_from_broker.clone()
    } else {
        "Check Coverage".to_string()
    };
    let missing_range = if !state.missing_range.is_empty() {
        state.missing_range.clone()
    } else {
        "Select stocks to calculate".to_string()
    };
    let missing_rows = if !state.missing_rows.is_empty() {
        state.missing_rows.clone()
    } else {
        String::new()
    };
    let remaining_rows = if !state.remaining_rows.is_empty() {
        state.remaining_rows.clone()
    } else {
        missing_rows.clone()
    };
    let remaining_symbols_text = if !state.remaining_symbols_text.is_empty() {
        state.remaining_symbols_text.clone()
    } else {
        format!("{n} selected of {}", state.symbols.len())
    };

    let is_active = state.is_active();
    let run_state = normalize_run_state(state.busy, &state.status.mode, &state.status.run_state);
    let phase_label = if !state.status.phase_label.is_empty() {
        state.status.phase_label.clone()
    } else {
        run_state.replace('_', " ")
    };
    let raw_overall = if state.status.overall_pct > 0.0 {
        state.status.overall_pct
    } else {
        state.status.progress_pct
    };
    let overall_pct = if is_active {
        raw_overall.max(1.0).min(100.0)
    } else if run_state == "COMPLETED" {
        100.0
    } else {
        raw_overall.clamp(0.0, 100.0)
    };
    let chunk_pct = state.status.chunk_pct.clamp(0.0, 100.0);
    let awaiting = state.is_awaiting_approval();
    let cancelling_now = state.cancel_pending || run_state == "CANCELLING";
    let cancel_button_text = if cancelling_now {
        "Cancelling…".to_string()
    } else {
        "Cancel".to_string()
    };
    let cancel_button_enabled =
        (is_active || awaiting) && !state.cancel_pending && run_state != "CANCELLING";
    let can_download = !is_active;
    let can_cancel = is_active || awaiting;
    let can_retry_failed = !is_active && !awaiting && state.status.failed_count > 0;
    let retry_button_text = if state.status.failed_count > 0 {
        format!("Retry Failed ({})", state.status.failed_count)
    } else {
        "Retry Failed".to_string()
    };
    let symbol_rows = if !state.symbol_rows.is_empty() {
        state.symbol_rows.clone()
    } else {
        state
            .selected
            .iter()
            .map(|sym| DlSymbolStatus {
                symbol: sym.clone(),
                status: "Pending".to_string(),
                rows: "0".to_string(),
                progress: "0%".to_string(),
                last_message: if state.with_candles.contains(sym.as_str()) {
                    "Local candles present".to_string()
                } else {
                    "Pending".to_string()
                },
            })
            .collect()
    };
    let missing_symbols_text = if !state.status.missing_symbols_text.is_empty() {
        state.status.missing_symbols_text.clone()
    } else if !state.missing_symbols_text.is_empty() {
        state.missing_symbols_text.clone()
    } else {
        format!(
            "{} missing",
            state.symbols.len().saturating_sub(state.with_candles.len())
        )
    };
    let symbols_completed_text = if !state.status.symbols_completed_text.is_empty() {
        state.status.symbols_completed_text.clone()
    } else if !state.status.symbols_progress.is_empty() {
        state.status.symbols_progress.clone()
    } else {
        format!("0 / {}", state.selected.len())
    };
    let mut status = state.status.clone();
    status.run_state = run_state.clone();
    status.phase_label = phase_label.clone();
    status.overall_pct = overall_pct;
    status.chunk_pct = chunk_pct;
    if status.symbols_completed_text.is_empty() {
        status.symbols_completed_text = symbols_completed_text.clone();
    }
    if status.missing_symbols_text.is_empty() {
        status.missing_symbols_text = missing_symbols_text.clone();
    }

    DownloadView {
        open: state.open,
        busy: state.busy,
        is_active,
        run_state,
        phase_label,
        interval_index: state.interval_index,
        interval_label,
        interval_items: state.interval_items.clone(),
        selected_count: state.selected.len(),
        selected_text: format!("Selected: {}", state.selected.len()),
        progress_text: format!("{:.0}%", overall_pct),
        overall_pct,
        chunk_pct,
        overall_progress_text: format!("{:.0}%", overall_pct),
        chunk_progress_text: format!("{:.0}%", chunk_pct),
        can_download,
        can_cancel,
        cancel_button_text,
        cancel_button_enabled,
        can_retry_failed,
        retry_button_text,
        close_confirm_open: state.close_confirm_open,
        clear_log_confirm_open: state.clear_log_confirm_open,
        stock_rows,
        symbol_rows,
        chips,
        chips_note,
        filter: state.filter.clone(),
        from_display: state.from_display.clone(),
        to_display: state.to_display.clone(),
        plan,
        status,
        log: state.log.clone(),
        log_expanded: state.log_expanded,
        cal_open: !state.cal_field.is_empty(),
        cal_title,
        cal_days,
        weekday_labels: WEEKDAYS.iter().map(|s| s.to_string()).collect(),
        watchlist_name: state.watchlist_name.clone(),
        watchlists: if state.watchlists.is_empty() {
            vec!["All Symbols".to_string()]
        } else {
            state.watchlists.clone()
        },
        watchlist_label,
        symbols_summary,
        requested_range,
        local_coverage,
        downloadable_from_broker,
        unavailable_from_broker,
        remaining_rows,
        missing_range,
        missing_rows,
        remaining_symbols_text,
        missing_symbols_text,
        symbols_completed_text,
    }
}

fn normalize_run_state(busy: bool, mode: &str, raw: &str) -> String {
    let trimmed = raw.trim();
    if !trimmed.is_empty() {
        return trimmed.to_string();
    }
    if busy {
        "RUNNING".to_string()
    } else {
        match mode {
            "complete" => "COMPLETED".to_string(),
            "failed" => "FAILED".to_string(),
            _ => "IDLE".to_string(),
        }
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

fn dl_i32(v: &serde_json::Value, key: &str) -> i32 {
    v.get(key)
        .and_then(|x| x.as_i64())
        .map(|x| x.clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32)
        .unwrap_or(0)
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
    let wl = dl_str(value, "watchlist_name");
    if !wl.is_empty() {
        state.watchlist_name = wl;
    }
    let wls = dl_list(value, "watchlists");
    if !wls.is_empty() {
        state.watchlists = wls;
    }
    state.watchlist_label = dl_str(value, "watchlist_label");
    state.symbols_summary = dl_str(value, "symbols_summary");
    state.requested_range = dl_str(value, "requested_range");
    state.local_coverage = dl_str(value, "local_coverage");
    state.downloadable_from_broker = dl_str(value, "downloadable_from_broker");
    state.unavailable_from_broker = dl_str(value, "unavailable_from_broker");
    state.remaining_rows = dl_str(value, "remaining_rows");
    state.missing_range = dl_str(value, "missing_range");
    state.missing_rows = dl_str(value, "missing_rows");
    state.remaining_symbols_text = dl_str(value, "remaining_symbols_text");
    state.missing_symbols_text = dl_str(value, "missing_symbols_text");
    state.coverage_loading = dl_bool(value, "coverage_loading");
    if let Some(rows) = value.get("symbol_rows").and_then(|x| x.as_array()) {
        state.symbol_rows = rows
            .iter()
            .filter_map(|item| {
                let sym = dl_str(item, "symbol");
                if sym.is_empty() {
                    return None;
                }
                Some(DlSymbolStatus {
                    symbol: sym,
                    status: dl_str(item, "status"),
                    rows: dl_str(item, "rows"),
                    progress: dl_str(item, "progress"),
                    last_message: dl_str(item, "last_message"),
                })
            })
            .collect();
    }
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
    let top_run_state = dl_str(value, "run_state");
    let top_phase = dl_str(value, "phase_label");
    let top_cancel_ack = dl_bool(value, "cancel_acknowledged");
    if let Some(st) = value.get("status") {
        let s = &mut state.status;
        s.mode = dl_str(st, "mode");
        let st_run = dl_str(st, "run_state");
        s.run_state = normalize_run_state(
            state.busy,
            &s.mode,
            if !st_run.is_empty() {
                &st_run
            } else {
                &top_run_state
            },
        );
        let st_phase = dl_str(st, "phase_label");
        s.phase_label = if !st_phase.is_empty() {
            st_phase
        } else if !top_phase.is_empty() {
            top_phase
        } else {
            s.run_state.replace('_', " ")
        };
        s.cancel_acknowledged = dl_bool(st, "cancel_acknowledged") || top_cancel_ack;
        s.broker = dl_str(st, "run_broker");
        s.status = dl_str(st, "run_status");
        s.symbol = dl_str(st, "run_symbol");
        s.interval = dl_str(st, "run_interval");
        s.range = dl_str(st, "run_range");
        s.chunk = dl_str(st, "run_chunk");
        s.chunk_label = dl_str(st, "chunk_label");
        s.current_date_range = dl_str(st, "current_date_range");
        s.rows = dl_str(st, "run_rows");
        s.coverage = dl_str(st, "run_coverage");
        s.watchlist_label = dl_str(st, "watchlist_label");
        s.symbols_progress = dl_str(st, "symbols_progress");
        s.symbols_completed_text = dl_str(st, "symbols_completed_text");
        s.missing_symbols_text = dl_str(st, "missing_symbols_text");
        s.local_coverage = dl_str(st, "local_coverage");
        s.missing_range = dl_str(st, "missing_range");
        s.saved_rows = dl_str(st, "saved_rows");
        s.rate_limit_status = dl_str(st, "rate_limit_status");
        s.last_error = dl_str(st, "last_error");
        s.simple_error = dl_str(st, "simple_error");
        s.failed_count = dl_i32(st, "failed_count");
        s.failed_symbols_text = dl_str(st, "failed_symbols_text");
        s.failed_overview = dl_str(st, "failed_overview");
        s.progress_pct = dl_f64(st, "progress_pct");
        s.overall_pct = dl_f64(st, "overall_pct");
        s.chunk_pct = dl_f64(st, "chunk_pct");
        s.speed_text = dl_str(st, "speed_text");
        s.last_activity_at = dl_str(st, "last_activity_at");
        s.no_progress_s = dl_i32(st, "no_progress_s");
        s.stall_note = dl_str(st, "stall_note");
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
        s.broker_known = dl_bool(st, "broker_known");
        s.broker_action = dl_str(st, "broker_action");
        s.next_action = dl_str(st, "next_action");
        s.coverage_verified = dl_bool(st, "coverage_verified");
        s.verification_note = dl_str(st, "verification_note");
        s.range_rows = dl_str(st, "range_rows");
        s.db_total_rows = dl_str(st, "db_total_rows");
        s.exclusion_notice = dl_str(st, "exclusion_notice");
    } else {
        state.status.run_state =
            normalize_run_state(state.busy, &state.status.mode, &top_run_state);
        state.status.phase_label = if !top_phase.is_empty() {
            top_phase
        } else {
            state.status.run_state.replace('_', " ")
        };
        state.status.cancel_acknowledged = top_cancel_ack;
    }
    state.log = dl_list(value, "log");

    if state.status.run_state == "COMPLETED" {
        state.status.failed_count = 0;
        state.status.failed_symbols_text.clear();
        state.status.failed_overview = "0".to_string();
        state.status.simple_error.clear();
        state.status.error_line.clear();
    }

    // Reconcile pending cancel acknowledgement / timeout / close-after-cancel.
    if state.status.cancel_acknowledged
        || matches!(state.status.run_state.as_str(), "CANCELLING" | "CANCELLED")
        || !state.is_active()
    {
        state.cancel_pending = false;
        state.cancel_timed_out = false;
        state.cancel_requested_at = None;
    } else if state.cancel_timed_out {
        state.status.progress_note = "Cancellation timed out".to_string();
    }
    if state.close_after_cancel && !state.is_active() {
        state.close_after_cancel = false;
        state.close_confirm_open = false;
        state.open = false;
    }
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

    #[test]
    fn busy_run_disables_conflicting_controls_and_watchlist_switch_is_explicit() {
        let mut st = DownloadState {
            busy: true,
            symbols: vec!["A".into(), "B".into()],
            selected: vec!["A".into()],
            interval_items: vec!["15m".into(), "1h".into()],
            ..Default::default()
        };
        assert_eq!(st.apply(DownloadAction::SelectAll), None);
        assert_eq!(st.apply(DownloadAction::ClearAll), None);
        assert_eq!(
            st.apply(DownloadAction::SelectWatchlist("All Symbols".into())),
            None
        );
        assert_eq!(st.apply(DownloadAction::Download), None);
        assert_eq!(st.apply(DownloadAction::Cancel), Some("dl:cancel".into()));

        st.busy = false;
        assert_eq!(
            st.apply(DownloadAction::SelectWatchlist("OBR C1C4".into())),
            Some("dl:watchlist:OBR C1C4".into())
        );
        assert_eq!(st.watchlist_name, "OBR C1C4");
    }

    #[test]
    fn button_visibility_and_single_run_lock_follow_authoritative_state() {
        let mut st = DownloadState {
            symbols: vec!["INFY".into(), "TCS".into()],
            selected: vec!["INFY".into(), "TCS".into()],
            ..Default::default()
        };
        let idle = project_download(&st);
        assert_eq!(idle.run_state, "IDLE");
        assert!(idle.can_download);
        assert!(!idle.can_cancel);
        assert!(!idle.can_retry_failed);

        // First click transitions immediately to single active run and disables Download.
        assert_eq!(
            st.apply(DownloadAction::Download).as_deref(),
            Some("dl:download")
        );
        let running = project_download(&st);
        assert!(!running.can_download);
        assert!(running.can_cancel);
        assert!(running.overall_pct >= 1.0);
        // Second click must NOT launch a parallel download.
        assert_eq!(st.apply(DownloadAction::Download), None);
        assert_eq!(st.apply(DownloadAction::Retry), None);
    }

    #[test]
    fn awaiting_approval_download_includes_missing_and_cancel_discards() {
        let mut st = DownloadState {
            symbols: vec!["INFY".into()],
            selected: vec!["INFY".into()],
            ..Default::default()
        };
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "busy": false,
                "run_state": "AWAITING_APPROVAL",
                "phase_label": "AWAITING APPROVAL",
                "status": {
                    "mode": "awaiting",
                    "run_state": "AWAITING_APPROVAL",
                    "phase_label": "AWAITING APPROVAL",
                    "progress_note": "Saved through 01 Jan 2025. Missing 02 Jan 2025 → 31 May 2025."
                }
            }),
        );
        let waiting = project_download(&st);
        assert!(waiting.can_download, "the primary action stays available");
        assert!(waiting.can_cancel, "Cancel is the 'edit dates' escape");
        assert!(!waiting.can_retry_failed);

        // Download means "include the missing period", never a silent expand.
        assert_eq!(
            st.apply(DownloadAction::Download).as_deref(),
            Some("dl:include-missing")
        );
        // Cancel discards the proposal instead of pretending a run exists.
        assert_eq!(
            st.apply(DownloadAction::Cancel).as_deref(),
            Some("dl:discard-continuity")
        );
    }

    #[test]
    fn cancel_button_shows_cancelling_waits_for_ack_and_handles_timeout() {
        let mut st = DownloadState {
            open: true,
            busy: true,
            symbols: vec!["INFY".into()],
            selected: vec!["INFY".into()],
            ..Default::default()
        };
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "busy": true,
                "run_state": "RUNNING",
                "phase_label": "RUNNING",
                "cancel_acknowledged": false,
                "status": {"mode": "running", "run_state": "RUNNING", "phase_label": "RUNNING", "overall_pct": 12.0}
            }),
        );
        assert_eq!(
            st.apply(DownloadAction::Cancel).as_deref(),
            Some("dl:cancel")
        );
        let pending = project_download(&st);
        assert_eq!(pending.cancel_button_text, "Cancelling…");
        assert!(!pending.cancel_button_enabled);
        // Does NOT claim "Cancellation requested" before backend acknowledges.
        assert_eq!(pending.phase_label, "RUNNING");
        assert!(!pending.status.cancel_acknowledged);
        // Duplicate Cancel click is ignored while waiting ack.
        assert_eq!(st.apply(DownloadAction::Cancel), None);

        // Backend timeout after 10s without ack surfaces honest message.
        let t0 = st.cancel_requested_at.unwrap();
        assert!(!st.tick_cancel_timeout(t0 + Duration::from_secs(5)));
        assert!(st.tick_cancel_timeout(t0 + Duration::from_secs(10)));
        assert_eq!(st.status.progress_note, "Cancellation timed out");

        // Backend ack arrives -> transitions cleanly to CANCELLED.
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "busy": false,
                "run_state": "CANCELLED",
                "phase_label": "CANCELLED",
                "cancel_acknowledged": true,
                "status": {"mode": "failed", "run_state": "CANCELLED", "phase_label": "CANCELLED", "cancel_acknowledged": true, "failed_count": 1}
            }),
        );
        let done = project_download(&st);
        assert_eq!(done.run_state, "CANCELLED");
        assert!(done.can_download);
        assert!(!done.can_cancel);
        assert!(done.can_retry_failed);
    }

    #[test]
    fn close_while_running_prompts_and_clear_log_requires_confirmation() {
        let mut st = DownloadState {
            open: true,
            busy: true,
            log: vec!["line 1".into(), "line 2".into()],
            ..Default::default()
        };
        st.status.run_state = "RUNNING".into();

        // Closing while active asks confirmation instead of closing or killing worker.
        assert_eq!(st.apply(DownloadAction::Toggle), None);
        assert!(st.open);
        assert!(st.close_confirm_open);

        // Dismiss keeps running.
        assert_eq!(st.apply(DownloadAction::DismissCloseConfirm), None);
        assert!(st.open);
        assert!(!st.close_confirm_open);

        // ConfirmCancelAndClose requests cancel and closes dock once CANCELLED lands.
        assert_eq!(st.apply(DownloadAction::Toggle), None);
        assert_eq!(
            st.apply(DownloadAction::ConfirmCancelAndClose).as_deref(),
            Some("dl:cancel")
        );
        assert!(!st.close_confirm_open);
        assert!(st.open);
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "busy": false,
                "run_state": "CANCELLED",
                "phase_label": "CANCELLED",
                "cancel_acknowledged": true,
                "log": ["line 1", "line 2"]
            }),
        );
        assert!(!st.open, "dock closes once backend reaches CANCELLED");

        // Clear Log requires confirmation before wiping UI log buffer.
        assert_eq!(st.apply(DownloadAction::RequestClearLog), None);
        assert!(st.clear_log_confirm_open);
        assert_eq!(st.log.len(), 2);
        assert_eq!(st.apply(DownloadAction::CancelClearLog), None);
        assert!(!st.clear_log_confirm_open);
        assert_eq!(st.log.len(), 2);
        assert_eq!(st.apply(DownloadAction::RequestClearLog), None);
        assert_eq!(
            st.apply(DownloadAction::ConfirmClearLog).as_deref(),
            Some("dl:log-clear")
        );
        assert!(!st.clear_log_confirm_open);
        assert!(st.log.is_empty());
    }

    #[test]
    fn retry_failed_disabled_when_zero_and_sends_retry_failed_wire_when_nonzero() {
        let mut st = DownloadState::default();
        assert_eq!(st.apply(DownloadAction::Retry), None);
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "busy": false,
                "run_state": "COMPLETED_WITH_ERRORS",
                "phase_label": "COMPLETED WITH ERRORS",
                "symbol_rows": [
                    {"symbol": "INFY", "status": "Completed", "rows": "375", "progress": "100%", "last_message": "Saved 375 rows"},
                    {"symbol": "AVANTIFEED", "status": "Failed", "rows": "0", "progress": "20%", "last_message": "Broker rejected input"}
                ],
                "status": {
                    "run_state": "COMPLETED_WITH_ERRORS",
                    "failed_count": 1,
                    "failed_symbols_text": "AVANTIFEED",
                    "failed_overview": "1 (AVANTIFEED)",
                    "simple_error": "Broker rejected request parameters for this symbol/date chunk."
                }
            }),
        );
        let view = project_download(&st);
        assert_eq!(view.symbol_rows.len(), 2);
        assert!(view.can_retry_failed);
        assert_eq!(view.retry_button_text, "Retry Failed (1)");
        assert_eq!(
            st.apply(DownloadAction::Retry).as_deref(),
            Some("dl:retry-failed")
        );
    }

    #[test]
    fn snapshot_projects_truthful_coverage_and_verification() {
        let mut st = DownloadState::default();
        apply_download_snapshot(
            &mut st,
            &serde_json::json!({
                "busy": false,
                "status": {
                    "mode": "coverage",
                    "run_state": "IDLE",
                    "range_rows": "2",
                    "db_total_rows": "3",
                    "broker_known": false,
                    "broker_action": "Connect the broker in SYSTEM, then click Check Coverage.",
                    "next_action": "Broker availability unknown.",
                    "coverage_verified": true,
                    "verification_note": "Verified 2 candles in 01 Jan 2025 → 31 Jan 2025."
                }
            }),
        );
        assert_eq!(st.status.range_rows, "2");
        assert_eq!(st.status.db_total_rows, "3");
        assert!(!st.status.broker_known);
        assert!(st.status.broker_action.contains("Check Coverage"));
        assert!(st.status.next_action.contains("unknown"));
        assert!(st.status.coverage_verified);
        assert!(st.status.verification_note.contains("Verified 2 candles"));
    }
}
