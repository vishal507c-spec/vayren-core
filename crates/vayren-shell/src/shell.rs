//! Shell state + projection logic — pure, headless-testable native UI state
//! (AI_ENTRY.md §1: Rust owns UI state/interaction logic; Slint only
//! renders bound properties).
//!
//! The shell owns the active screen centrally (single state source, mission
//! §14). Workspace content projection binds the [`BrokerPanel`] view-model
//! to Slint properties: every displayed value comes from backend facts,
//! never from UI inference.

use crate::broker_connection::{BrokerWorkspace, ConnectionState};
use crate::lab::{self, LabMode, LabState, LibFilter, RunState};
use crate::live::{self, ExecMode, Gate, GateStatus, LiveState, SymbolPick};
use crate::market;
use crate::market_download as mdownload;
use crate::portfolio::{self, PortfolioState};
use crate::research_state::{self, ResearchState};
use crate::view_model::{BrokerPanel, CapabilityStatus, Environment};
use crate::viewport::ChartViewportZoom;
pub use crate::ShellScreen;
use crate::{
    ui_settings, AfmlAuditView, AfmlCostBar, AfmlKpi, AfmlKvRow, AfmlSizingItem, AfmlSlippageItem,
    AfmlStockItem, AfmlTradeItem, AppWindow, BrokerCheckRow, BrokerRowView, CapabilityRowView,
    CredentialFieldView, DlCalDay, DlPlan, DlSourceItem, DlStatus, DlStock, DlSymbolRow,
    LabBoardCell, LabCheckData, LabDetailMetric, LabForensicCandle, LabForensicLevel,
    LabForensicMarker, LabForensicRayLevel, LabForensicSeg, LabHeader, LabKpi, LabLibraryRow,
    LabMatrixRow, LabParam, LabPoint, LabPreset, LabRankRow, LabStockInspector, LabTradeForensic,
    LabTradeMetric, LabTradeRow, LiveActiveStrategy, LiveBar, LiveEligibility, LiveEligibilityRow,
    LiveEventRow, LiveFill, LiveFooter, LiveGate, LiveKv, LiveMarket, LiveMarketData, LiveOrder,
    LivePipelineStep, LivePosition, LiveRemoteGateway, LiveSelectedStock, LiveSetup, LiveStat,
    LiveSymbolRow, LiveWatchlistRow, LiveWebSocket, MarketAddStockRow, MarketCandle,
    MarketIndicator, MarketLiveLevel, MarketMarker, MarketPerfRow, MarketPlotSeg, MarketPopupRow,
    MarketRayLevel, MarketRecoveryHealth, MarketRecoveryStage, MarketSettingsRow, MarketTick,
    MarketTimeframe, MarketTradeContext, MarketWatchRow, PortfolioAfmlData, PortfolioAlloc,
    PortfolioFill, PortfolioGate, PortfolioKpi, PortfolioOrder, PortfolioPosition, PortfolioRisk,
    ProgressStepView, RankWindow, ResearchCompareRow, ResearchConfigGroup, ResearchEvidenceDim,
    ResearchEvidenceWhy, ResearchExperimentRow, ResearchField, ResearchKv, ResearchKvGroup,
    ResearchMetric, ResearchRobustRow, ResearchSignalRow, ResearchStrategyRow, ResearchTradeRow,
};
use slint::ComponentHandle;
use slint::Model;
use std::cell::RefCell;
use std::rc::Rc;

/// Title text for a navigation target (status bar + pending card).
pub fn screen_title(screen: ShellScreen) -> &'static str {
    match screen {
        ShellScreen::Chart => "CHART",
        ShellScreen::Lab => "STRATEGY LAB",
        ShellScreen::Research => "RESEARCH",
        ShellScreen::Portfolio => "PORTFOLIO",
        ShellScreen::Live => "LIVE",
        ShellScreen::Broker => "BROKER",
        ShellScreen::Data => "DATA",
    }
}

/// Native surfaces migrated so far: broker panel, Strategy Lab, Portfolio and
/// Research (each further workspace migrates in its own slice).
pub fn screen_pending(screen: ShellScreen) -> bool {
    !matches!(
        screen,
        ShellScreen::Broker
            | ShellScreen::Lab
            | ShellScreen::Portfolio
            | ShellScreen::Research
            | ShellScreen::Live
            | ShellScreen::Chart
    )
}

/// Map a `--screen <name>` CLI value to its screen. Unknown names yield
/// `None` so the caller falls back to the default screen (never guess).
pub fn screen_from_name(name: &str) -> Option<ShellScreen> {
    match name {
        "chart" => Some(ShellScreen::Chart),
        "lab" => Some(ShellScreen::Lab),
        "research" => Some(ShellScreen::Research),
        "portfolio" => Some(ShellScreen::Portfolio),
        "live" => Some(ShellScreen::Live),
        "broker" => Some(ShellScreen::Broker),
        "data" => Some(ShellScreen::Data),
        _ => None,
    }
}

/// Persisted screen name (inverse of [`screen_from_name`]).
pub fn screen_name(screen: ShellScreen) -> &'static str {
    match screen {
        ShellScreen::Chart => "chart",
        ShellScreen::Lab => "lab",
        ShellScreen::Research => "research",
        ShellScreen::Portfolio => "portfolio",
        ShellScreen::Live => "live",
        ShellScreen::Broker => "broker",
        ShellScreen::Data => "data",
    }
}

/// Initial screen from CLI args (`--screen <name>` or `--screen=<name>`).
/// Defaults to Lab; unknown values fall back to Lab (never guess, never
/// invent a screen). Pure and headless-testable; `main` passes real argv.
pub fn initial_screen(argv: &[String]) -> ShellScreen {
    let mut index = 0;
    while index < argv.len() {
        let arg = argv[index].as_str();
        let name = if let Some(value) = arg.strip_prefix("--screen=") {
            Some(value)
        } else if arg == "--screen" && index + 1 < argv.len() {
            index += 1;
            Some(argv[index].as_str())
        } else {
            None
        };
        if let Some(screen) = name.and_then(screen_from_name) {
            return screen;
        }
        index += 1;
    }
    ShellScreen::Lab
}

/// Environment badge kind: 0 = unknown / not configured, 2 = live.
pub fn env_kind(environment: Environment) -> i32 {
    match environment {
        Environment::Live => 2,
        Environment::Unknown => 0,
    }
}

/// Capability status kind: 0 = supported, 1 = not supported, 2 = not configured.
fn status_kind(status: CapabilityStatus) -> i32 {
    match status {
        CapabilityStatus::Supported => 0,
        CapabilityStatus::NotSupported => 1,
        CapabilityStatus::NotConfigured => 2,
    }
}

/// Project the backend view-model into the Slint capability-row model.
pub fn capability_rows(panel: &BrokerPanel) -> Vec<CapabilityRowView> {
    panel
        .capabilities
        .iter()
        .map(|row| CapabilityRowView {
            id: row.id.clone().into(),
            label: row.status.label().into(),
            kind: status_kind(row.status),
        })
        .collect()
}

/// Bind the broker panel view-model to the UI properties, including the
/// parity card projection (Rust `project_card`, refresh idle).
pub fn apply(ui: &AppWindow, panel: &BrokerPanel) {
    ui.set_broker_name(panel.display_name.clone().into());
    ui.set_broker_id(panel.broker_id.clone().into());
    ui.set_env_kind(env_kind(panel.environment));
    ui.set_env_label(panel.environment.label().into());
    ui.set_health_label(panel.health.label().into());
    ui.set_health_connected(panel.connected());
    ui.set_live_ready(panel.live_ready());
    ui.set_blockers(
        std::rc::Rc::new(slint::VecModel::from(
            panel
                .blockers
                .iter()
                .map(|b| b.clone().into())
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let card = panel.project_card(false);
    ui.set_status_glyph(card.status_glyph.into());
    ui.set_status_label(card.status_label.into());
    ui.set_status_tone(card.status_tone);
    ui.set_status_explanation(card.status_explanation.into());
    ui.set_reason_line(card.reason_line.into());
    ui.set_account_id(card.account_id.into());
    ui.set_conn_label(card.conn_label.into());
    ui.set_conn_tone(card.conn_tone);
    ui.set_last_sync(card.last_sync.into());
    ui.set_health_summary(card.health_summary.into());
    ui.set_health_summary_tone(card.health_summary_tone);
    ui.set_check_rows(
        std::rc::Rc::new(slint::VecModel::from(
            card.check_rows
                .into_iter()
                .map(|c| BrokerCheckRow {
                    key: c.key.into(),
                    label: c.label.into(),
                    value: c.value.into(),
                    tone: c.tone,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_funds_line(card.funds_line.into());
    ui.set_funds_sub(card.funds_sub.into());
    ui.set_positions_line(card.positions_line.into());
    ui.set_positions_sub(card.positions_sub.into());
    ui.set_orders_line(card.orders_line.into());
    ui.set_orders_sub(card.orders_sub.into());
    ui.set_credentials_line(card.credentials_line.into());
    ui.set_callback_display(card.callback_display.into());
    ui.set_refresh_visible(card.refresh_visible);
    ui.set_refresh_label(card.refresh_label.into());
    ui.set_refresh_enabled(card.refresh_enabled);
    ui.set_refresh_primary(card.refresh_primary);
    ui.set_login_label(card.login_label.into());
    ui.set_login_enabled(card.login_enabled);
    ui.set_login_primary(card.login_primary);
    ui.set_configure_label(card.configure_label.into());
    ui.set_disconnect_visible(card.disconnect_visible);
    ui.set_disconnect_enabled(card.disconnect_enabled);
    ui.set_remove_visible(card.remove_visible);
}

/// Pre-fill stand-in written into credential fields that already hold a value
/// in the OS vault: the connect handler reads it as "unchanged — use the vault
/// value", and the screen compares against it so its SAVED indicator can never
/// claim a value the user has since retyped.
pub const SAVED_CREDENTIAL_SENTINEL: &str =
    "\u{2022}\u{2022}\u{2022}\u{2022}\u{2022}\u{2022}\u{2022}\u{2022}";

/// Bind the broker CONNECTION workspace view-model to the Slint screen.
/// Every displayed value comes from backend facts + the venue's existing
/// credential schema — the screen never infers sessions or secrets.
pub fn apply_connection(ui: &AppWindow, workspace: &BrokerWorkspace) {
    ui.set_conn_brokers(
        Rc::new(slint::VecModel::from(
            workspace
                .brokers
                .iter()
                .map(|b| {
                    let is_sel = b.selected || b.id == workspace.selected_id;
                    let (status_label, status_tone, is_conn) = if is_sel {
                        match workspace.state {
                            ConnectionState::Connected => ("Connected", 1, true),
                            ConnectionState::Authenticating
                            | ConnectionState::GettingToken
                            | ConnectionState::Verifying => ("Authenticating", 2, false),
                            ConnectionState::Failed => ("Connection Failed", 3, false),
                            ConnectionState::NotConfigured | ConnectionState::Ready => {
                                ("Not Connected", 0, false)
                            }
                        }
                    } else {
                        (b.status_label(), b.status_tone(), b.connected)
                    };
                    BrokerRowView {
                        id: b.id.clone().into(),
                        display_name: b.display_name.clone().into(),
                        mark: b.mark().into(),
                        venue_subtitle: b.venue_subtitle.clone().into(),
                        status_label: status_label.into(),
                        status_tone,
                        selected: is_sel,
                        connected: is_conn,
                    }
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_display_name(workspace.display_name.clone().into());
    // The open detail panel and the authoritative default are separate: the
    // header shows `panel_id` while the button compares against `default_id`.
    ui.set_conn_broker_id(workspace.panel_id.clone().into());
    ui.set_conn_default_id(workspace.default_id.clone().into());
    ui.set_conn_mark(
        workspace
            .display_name
            .chars()
            .next()
            .map(|c| c.to_uppercase().to_string())
            .unwrap_or_default()
            .into(),
    );
    ui.set_conn_venue_subtitle(workspace.venue_subtitle.clone().into());
    ui.set_conn_env_label(workspace.env_label.clone().into());
    ui.set_conn_description(workspace.description().into());
    let (pill_label, pill_tone) = workspace.pill();
    ui.set_conn_pill_label(pill_label.into());
    ui.set_conn_pill_tone(pill_tone);
    ui.set_conn_status_message(workspace.status_message().into());
    ui.set_conn_fields(
        Rc::new(slint::VecModel::from(
            workspace
                .fields
                .iter()
                .map(|f| CredentialFieldView {
                    key: f.key.clone().into(),
                    label: f.label.clone().into(),
                    placeholder: f.placeholder.clone().into(),
                    secret: f.secret,
                    required: f.required,
                    saved: f.saved,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_progress(
        Rc::new(slint::VecModel::from(
            workspace
                .progress()
                .into_iter()
                .map(|s| ProgressStepView {
                    index: s.index,
                    title: s.title.into(),
                    subtitle: s.subtitle.into(),
                    state: s.state,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_conn_cta_label(workspace.cta().into());
    ui.set_conn_cta_arrow(!matches!(
        workspace.state,
        ConnectionState::Authenticating
            | ConnectionState::GettingToken
            | ConnectionState::Verifying
            | ConnectionState::Failed
    ));
    ui.set_conn_cta_enabled(workspace.can_connect);
    ui.set_conn_form_enabled(workspace.form_enabled());
    ui.set_conn_is_connected(workspace.state == ConnectionState::Connected);
    ui.set_conn_is_failed(workspace.state == ConnectionState::Failed);
    ui.set_conn_error_message(if workspace.state == ConnectionState::Failed {
        workspace.status_message().into()
    } else {
        "".into()
    });
    ui.set_conn_disconnect_visible(workspace.can_disconnect);
    ui.set_conn_disconnect_enabled(workspace.can_disconnect);
    ui.set_conn_saved_sentinel(SAVED_CREDENTIAL_SENTINEL.into());
    // Pre-fill saved-credential sentinel so the user sees which fields already
    // have stored values and does not need to re-enter them on reconnect.
    // The sentinel is a non-empty placeholder that the connect handler
    // recognises as "unchanged — use vault value".
    const SAVED_SENTINEL: &str = SAVED_CREDENTIAL_SENTINEL;
    let setters: [fn(&AppWindow, slint::SharedString); 6] = [
        AppWindow::set_broker_field_v0,
        AppWindow::set_broker_field_v1,
        AppWindow::set_broker_field_v2,
        AppWindow::set_broker_field_v3,
        AppWindow::set_broker_field_v4,
        AppWindow::set_broker_field_v5,
    ];
    // Full rebuild of every slot: saved fields get the sentinel, ALL other
    // fields are cleared — otherwise a broker switch keeps the previous
    // broker's typed/sentinel values and the next submit leaks them across.
    for (i, setter) in setters.iter().enumerate() {
        let value = workspace
            .fields
            .get(i)
            .filter(|f| f.saved)
            .map(|_| SAVED_SENTINEL)
            .unwrap_or("");
        setter(ui, value.into());
    }
}

/// Testing-backend init shared with headless perf/UI tests (test-only).
#[cfg(test)]
pub(crate) fn init_test_backend() {
    static ONCE: std::sync::Once = std::sync::Once::new();
    ONCE.call_once(i_slint_backend_testing::init_no_event_loop);
}

/// Test-only counters for the chart interaction fast path. They let a focused
/// test prove that a wheel burst coalesces into one repaint and that a vertical
/// drag sends no backend viewport request, without changing production code.
#[cfg(test)]
pub(crate) mod chart_counters {
    use std::cell::Cell;

    thread_local! {
        static VIEWPORT_REFRESHES: Cell<usize> = const { Cell::new(0) };
        static VIEWPORT_DISPATCHES: Cell<usize> = const { Cell::new(0) };
        static VIEWPORT_REQUESTS: Cell<usize> = const { Cell::new(0) };
    }

    pub fn reset() {
        VIEWPORT_REFRESHES.with(|c| c.set(0));
        VIEWPORT_DISPATCHES.with(|c| c.set(0));
        VIEWPORT_REQUESTS.with(|c| c.set(0));
    }

    pub fn note_refresh() {
        VIEWPORT_REFRESHES.with(|c| c.set(c.get() + 1));
    }

    pub fn note_dispatch() {
        VIEWPORT_DISPATCHES.with(|c| c.set(c.get() + 1));
    }

    pub fn refreshes() -> usize {
        VIEWPORT_REFRESHES.with(Cell::get)
    }

    pub fn dispatches() -> usize {
        VIEWPORT_DISPATCHES.with(Cell::get)
    }

    pub fn note_request() {
        VIEWPORT_REQUESTS.with(|c| c.set(c.get() + 1));
    }

    pub fn requests() -> usize {
        VIEWPORT_REQUESTS.with(Cell::get)
    }
}

/// Chart geometry in logical window coordinates: (x, y, width, height).
type ChartGeometry = (f32, f32, f32, f32);

/// Fraction of a chart geometry under a logical cursor position. Returns None
/// when the cursor is outside the region (or the geometry is not laid out yet),
/// so callers can fall back to the value Slint supplied.
fn geometry_fraction(cursor: (f32, f32), geometry: ChartGeometry, vertical: bool) -> Option<f32> {
    let (origin, size) = if vertical {
        (geometry.1, geometry.3)
    } else {
        (geometry.0, geometry.2)
    };
    if !size.is_finite() || size <= 0.0 {
        return None;
    }
    let position = if vertical { cursor.1 } else { cursor.0 };
    let fraction = (position - origin) / size;
    if (-0.01..=1.01).contains(&fraction) {
        Some(fraction.clamp(0.0, 1.0))
    } else {
        None
    }
}

#[cfg(windows)]
#[repr(C)]
struct WinPoint {
    x: i32,
    y: i32,
}

#[cfg(windows)]
extern "system" {
    fn GetCursorPos(point: *mut WinPoint) -> i32;
    fn ClientToScreen(hwnd: *mut core::ffi::c_void, point: *mut WinPoint) -> i32;
    fn GetForegroundWindow() -> *mut core::ffi::c_void;
    fn GetWindowThreadProcessId(hwnd: *mut core::ffi::c_void, pid: *mut u32) -> u32;
    fn GetCurrentProcessId() -> u32;
}

/// Physical screen origin of the app's client area. `Window::position()` is
/// the OUTER frame position (title bar + borders), while Slint pointer
/// coordinates are client-relative; using the outer origin biases the anchor
/// by the non-client height. A wheel event reaches this process's foreground
/// window, so its client origin is the right reference.
#[cfg(windows)]
fn client_screen_origin(ui: &AppWindow) -> (i32, i32) {
    unsafe {
        let hwnd = GetForegroundWindow();
        if !hwnd.is_null() {
            let mut pid = 0u32;
            GetWindowThreadProcessId(hwnd, &mut pid);
            if pid == GetCurrentProcessId() {
                let mut origin = WinPoint { x: 0, y: 0 };
                if ClientToScreen(hwnd, &mut origin) != 0 {
                    return (origin.x, origin.y);
                }
            }
        }
    }
    let outer = ui.window().position();
    (outer.x, outer.y)
}

/// OS cursor in logical window coordinates. Slint/winit reuse the last
/// `CursorMoved` position for wheel events, so a wheel without a prior move
/// would otherwise anchor on a stale point.
fn cursor_in_window(ui: &AppWindow) -> Option<(f32, f32)> {
    #[cfg(windows)]
    {
        let mut point = WinPoint { x: 0, y: 0 };
        if unsafe { GetCursorPos(&mut point) } == 0 {
            return None;
        }
        let (origin_x, origin_y) = client_screen_origin(ui);
        let scale = ui.window().scale_factor().max(0.01);
        Some((
            (point.x - origin_x) as f32 / scale,
            (point.y - origin_y) as f32 / scale,
        ))
    }
    #[cfg(not(windows))]
    {
        let _ = ui;
        None
    }
}

fn market_model<T: Clone + 'static>(rows: Vec<T>) -> slint::ModelRc<T> {
    Rc::new(slint::VecModel::from(rows)).into()
}

/// Project the native Market state onto the standalone chart screen.
///
/// Mirrors the embed-view binding one-to-one (same projection, different
/// bind target): every rendered value comes from `MarketState`.
pub fn apply_market(ui: &AppWindow, state: &market::MarketState) {
    let view = market::project(state);
    apply_market_levels_props(ui, &view);
    apply_volume_view_props(ui, &view);
    ui.set_market_panel_visible(view.panel_visible);
    ui.set_market_symbol_title(view.symbol_title.into());
    ui.set_market_timeframe_label(view.timeframe_label.into());
    ui.set_market_exchange_label(view.exchange_label.into());
    ui.set_market_status_message(view.status_message.into());
    ui.set_market_has_data(view.has_data);
    ui.set_market_live_badge_label(view.live_badge_label.into());
    ui.set_market_live_badge_tone(view.live_badge_tone);
    ui.set_market_live_detail_message(view.live_detail_message.into());
    ui.set_market_watch_rows(market_model(
        view.watch_rows
            .into_iter()
            .map(|w| MarketWatchRow {
                symbol: w.symbol.into(),
                price: w.price.into(),
                change: w.change.into(),
                tone: w.tone.cell(),
                selected: w.selected,
                trend_path: w.trend_path.into(),
                trend_tone: w.trend_tone.cell(),
                pinned: w.pinned,
                removable: w.removable,
            })
            .collect(),
    ));
    ui.set_market_watch_selected_index(view.watch_selected_index);
    ui.set_market_watchlists(market_model(
        view.watchlists
            .into_iter()
            .map(slint::SharedString::from)
            .collect::<Vec<_>>(),
    ));
    ui.set_market_custom_watchlists(market_model(
        view.custom_watchlists
            .into_iter()
            .map(slint::SharedString::from)
            .collect::<Vec<_>>(),
    ));
    ui.set_market_watchlist_name(view.watchlist_name.into());
    ui.set_market_is_all_symbols(view.is_all_symbols);
    ui.set_market_new_list_open(view.new_list_open);
    ui.set_market_new_list_name(view.new_list_name.into());
    ui.set_market_watchlist_feedback(view.watchlist_feedback.into());
    ui.set_market_add_popup_open(view.add_popup_open);
    ui.set_market_add_popup_mode(view.add_popup_mode.into());
    ui.set_market_add_popup_target(view.add_popup_target.into());
    ui.set_market_add_popup_creating_list(view.add_popup_creating_list);
    ui.set_market_add_popup_new_list_name(view.add_popup_new_list_name.into());
    ui.set_market_add_popup_search(view.add_popup_search.into());
    ui.set_market_add_popup_strategies(market_model(
        view.add_popup_strategies
            .into_iter()
            .map(slint::SharedString::from)
            .collect::<Vec<_>>(),
    ));
    ui.set_market_add_popup_strategy(view.add_popup_strategy.into());
    ui.set_market_add_popup_rows(market_model(
        view.add_popup_rows
            .into_iter()
            .map(|r| MarketAddStockRow {
                symbol: r.symbol.into(),
                price: r.price.into(),
                change: r.change.into(),
                tone: r.tone.cell(),
                already_added: r.already_added,
                checked: r.checked,
            })
            .collect(),
    ));
    ui.set_market_add_popup_selected_count(view.add_popup_selected_count);
    ui.set_market_add_popup_all_selected(view.add_popup_all_selected);
    ui.set_market_add_popup_selectable_count(view.add_popup_selectable_count);
    ui.set_market_add_popup_primary_label(view.add_popup_primary_label.into());
    ui.set_market_add_popup_can_submit(view.add_popup_can_submit);
    ui.set_market_filter(view.filter.into());
    ui.set_market_sort_ascending(view.sort_ascending);
    let tf = |rows: Vec<market::TimeframeRow>| {
        market_model(
            rows.into_iter()
                .map(|t| MarketTimeframe {
                    label: t.label.into(),
                    selected: t.selected,
                })
                .collect(),
        )
    };
    ui.set_market_timeframes_visible(tf(view.timeframes_visible));
    ui.set_market_timeframes_overflow(tf(view.timeframes_overflow));
    ui.set_market_plot_slots(view.plot_slots);
    ui.set_market_candles(candles_model(view.candles));
    ui.set_market_price_ticks(ticks_model(view.price_ticks));
    ui.set_market_price_axis_w(view.price_axis_w);
    ui.set_market_time_ticks(ticks_model(view.time_ticks));
    ui.set_market_last_price(view.last_price.clone().into());
    ui.set_market_last_price_pos(view.last_price_pos);
    ui.set_market_last_price_up(view.last_price_up);
    ui.set_market_has_last_price(view.has_last_price);
    ui.set_market_countdown_text(view.countdown_text.clone().into());
    ui.set_market_countdown_visible(view.countdown_visible);
    ui.set_market_countdown_live(view.countdown_live);
    ui.set_market_countdown_pos(view.countdown_pos);
    ui.set_market_volume_max_label(view.volume_max_label.into());
    ui.set_market_last_volume(view.last_volume.into());
    ui.set_market_last_volume_pos(view.last_volume_pos);
    ui.set_market_last_volume_up(view.last_volume_up);
    ui.set_market_has_last_volume(view.has_last_volume);
    ui.set_market_ray_levels(ray_levels_model(view.ray_levels));
    ui.set_market_plot_segments(segments_model(view.plot_segments));
    ui.set_market_markers(markers_model(view.markers));
    apply_flags_props(
        ui,
        view.scale_mode,
        view.scale_label.as_str(),
        view.cross_visible,
    );
    ui.set_market_countdown_text(view.countdown_text.clone().into());
    ui.set_market_countdown_visible(view.countdown_visible);
    ui.set_market_countdown_live(view.countdown_live);
    ui.set_market_history_start_visible(view.history_start_visible);
    ui.set_market_history_start_x(view.history_start_x);
    ui.set_market_history_start_y(view.history_start_y);
    ui.set_market_history_start_label(view.history_start_label.clone().into());
    ui.set_market_volume_unverified(view.volume_unverified);
    apply_hover_props(
        ui,
        &market::HoverView {
            hover_x: view.hover_x,
            hover_y: view.hover_y,
            hover_tag_pos: view.hover_tag_pos,
            hover_price: view.hover_price,
            hover_time: view.hover_time,
            hover_volume: view.hover_volume,
            hover_volume_axis: view.hover_volume_axis,
            hover_vol_ma: view.hover_vol_ma,
            hover_vol_pos: view.hover_vol_pos,
            hover_bull: view.hover_bull,
            hover_in_volume: view.hover_in_volume,
            hover_volume_unverified: view.hover_volume_unverified,
            has_hover: view.has_hover,
            header_ohlc: view.header_ohlc,
            hover_details: view.hover_details,
        },
    );
    ui.set_market_overlay_indicator_rows(market_model(
        view.indicator_rows
            .iter()
            .filter(|i| {
                !i.id.eq_ignore_ascii_case("volume")
                    && !i.name.eq_ignore_ascii_case("vol")
                    && !i.name.eq_ignore_ascii_case("volume")
            })
            .map(to_market_indicator)
            .collect(),
    ));
    ui.set_market_indicator_rows(market_model(
        view.indicator_rows
            .iter()
            .map(to_market_indicator)
            .collect(),
    ));
    ui.set_market_popup_open(view.popup_open);
    ui.set_market_popup_query(view.popup_query.into());
    ui.set_market_popup_category(view.popup_category.into());
    ui.set_market_popup_rows(market_model(
        view.popup_rows
            .into_iter()
            .map(|r| MarketPopupRow {
                kind: r.kind.into(),
                label: r.label.into(),
                name: r.name.into(),
                category: r.category.into(),
            })
            .collect(),
    ));
    ui.set_market_settings_open(view.settings_open);
    ui.set_market_settings_name(view.settings_name.into());
    ui.set_market_settings_rows(market_model(
        view.settings_rows
            .into_iter()
            .map(|r| MarketSettingsRow {
                key: r.key.into(),
                label: r.label.into(),
                value: r.value as f32,
                value_text: market::format_setting_value(r.value, r.decimals).into(),
                min: r.min as f32,
                max: r.max as f32,
                step: r.step as f32,
                decimals: r.decimals,
            })
            .collect(),
    ));
    ui.set_market_active_label(view.active_label.into());
    ui.set_market_trade_context(MarketTradeContext {
        visible: view.trade_context.visible,
        trade: view.trade_context.trade.into(),
        symbol_side: view.trade_context.symbol_side.into(),
        time: view.trade_context.time.into(),
        pnl: view.trade_context.pnl.into(),
        r: view.trade_context.r.into(),
    });
    apply_download_props(ui, &state.download);
    apply_market_recovery_health(ui, state);
}

/// LIVE position/order levels + the historical performance table.
///
/// Separate from the plot geometry bindings on purpose: these values change
/// only when a snapshot brings new broker/backtest facts, so the fast
/// trailing path never rebuilds them.
fn apply_market_levels_props(ui: &AppWindow, view: &market::MarketView) {
    let next_pos: Vec<MarketLiveLevel> = view
        .position_levels
        .iter()
        .map(|l| MarketLiveLevel {
            label: l.label.clone().into(),
            pos: l.pos,
            tone: l.tone,
            dotted: l.dotted,
            axis_label: l.axis_label.clone().into(),
        })
        .collect();
    sync_vec_model(
        ui.get_market_position_levels(),
        |m| ui.set_market_position_levels(m),
        next_pos,
    );
    let next_pend: Vec<MarketLiveLevel> = view
        .pending_levels
        .iter()
        .map(|l| MarketLiveLevel {
            label: l.label.clone().into(),
            pos: l.pos,
            tone: l.tone,
            dotted: l.dotted,
            axis_label: l.axis_label.clone().into(),
        })
        .collect();
    sync_vec_model(
        ui.get_market_pending_levels(),
        |m| ui.set_market_pending_levels(m),
        next_pend,
    );
    let perf = &view.performance;
    if ui.get_market_perf_visible() != perf.visible {
        ui.set_market_perf_visible(perf.visible);
    }
    if ui.get_market_perf_title().as_str() != perf.title {
        ui.set_market_perf_title(perf.title.clone().into());
    }
    if ui.get_market_perf_direction().as_str() != perf.direction {
        ui.set_market_perf_direction(perf.direction.clone().into());
    }
    let next_rows: Vec<MarketPerfRow> = perf
        .rows
        .iter()
        .map(|r| MarketPerfRow {
            label: r.label.clone().into(),
            value: r.value.clone().into(),
            tone: r.tone,
        })
        .collect();
    sync_vec_model(
        ui.get_market_perf_rows(),
        |m| ui.set_market_perf_rows(m),
        next_rows,
    );
    if ui.get_market_perf_footer().as_str() != perf.footer {
        ui.set_market_perf_footer(perf.footer.clone().into());
    }
    if ui.get_market_perf_total_days().as_str() != perf.total_tested_days {
        ui.set_market_perf_total_days(perf.total_tested_days.clone().into());
    }
    if ui.get_market_perf_loading() != perf.loading {
        ui.set_market_perf_loading(perf.loading);
    }
    if ui.get_market_perf_message().as_str() != perf.message {
        ui.set_market_perf_message(perf.message.clone().into());
    }
}

fn apply_download_props(ui: &AppWindow, dl_state: &mdownload::DownloadState) {
    use std::cell::RefCell;
    use std::collections::hash_map::DefaultHasher;
    use std::hash::{Hash, Hasher};

    #[derive(Default)]
    struct DlModelSigCache {
        intervals: u64,
        stock_rows: u64,
        symbol_rows: u64,
        chips: u64,
        log: u64,
        cal_days: u64,
        weekdays: u64,
        watchlists: u64,
        source_options: u64,
    }

    thread_local! {
        static SIG_CACHE: RefCell<DlModelSigCache> = RefCell::new(DlModelSigCache::default());
    }

    let dl = mdownload::project_download(dl_state);
    ui.set_market_dl_open(dl.open);
    ui.set_market_dl_busy(dl.busy);
    ui.set_market_dl_is_active(dl.is_active);
    ui.set_market_dl_run_state(dl.run_state.clone().into());
    ui.set_market_dl_phase_label(dl.phase_label.clone().into());

    let mut hasher = DefaultHasher::new();
    dl.interval_items.hash(&mut hasher);
    let interval_sig = hasher.finish();

    let mut h_stocks = DefaultHasher::new();
    for s in &dl.stock_rows {
        s.symbol.hash(&mut h_stocks);
        s.selected.hash(&mut h_stocks);
        s.has_candles.hash(&mut h_stocks);
    }
    let stocks_sig = h_stocks.finish();

    let mut h_syms = DefaultHasher::new();
    for s in &dl.symbol_rows {
        s.symbol.hash(&mut h_syms);
        s.selected.hash(&mut h_syms);
        s.status.hash(&mut h_syms);
        s.rows.hash(&mut h_syms);
        s.progress.hash(&mut h_syms);
        s.available_from.hash(&mut h_syms);
        s.available_to.hash(&mut h_syms);
        s.missing.hash(&mut h_syms);
        s.action_label.hash(&mut h_syms);
        s.status_tone.hash(&mut h_syms);
    }
    let syms_sig = h_syms.finish();

    let mut h_chips = DefaultHasher::new();
    dl.chips.hash(&mut h_chips);
    let chips_sig = h_chips.finish();

    let mut h_log = DefaultHasher::new();
    dl.log.len().hash(&mut h_log);
    if let Some(last) = dl.log.last() {
        last.hash(&mut h_log);
    }
    let log_sig = h_log.finish();

    let mut h_cal = DefaultHasher::new();
    dl.cal_title.hash(&mut h_cal);
    for c in &dl.cal_days {
        c.day.hash(&mut h_cal);
        c.x.to_bits().hash(&mut h_cal);
        c.y.to_bits().hash(&mut h_cal);
    }
    let cal_sig = h_cal.finish();

    let mut h_wd = DefaultHasher::new();
    dl.weekday_labels.hash(&mut h_wd);
    let wd_sig = h_wd.finish();

    let mut h_wl = DefaultHasher::new();
    dl.watchlists.hash(&mut h_wl);
    let wl_sig = h_wl.finish();

    let mut h_src = DefaultHasher::new();
    for opt in &dl.source_options {
        opt.id.hash(&mut h_src);
        opt.label.hash(&mut h_src);
        opt.count_text.hash(&mut h_src);
        opt.kind.hash(&mut h_src);
        opt.is_header.hash(&mut h_src);
    }
    let src_sig = h_src.finish();

    SIG_CACHE.with(|cache| {
        let mut c = cache.borrow_mut();
        if c.intervals != interval_sig || interval_sig == 0 {
            c.intervals = interval_sig;
            ui.set_market_dl_interval_items(market_model(
                dl.interval_items
                    .iter()
                    .map(|s| slint::SharedString::from(s.clone()))
                    .collect(),
            ));
        }
        if c.stock_rows != stocks_sig {
            c.stock_rows = stocks_sig;
            ui.set_market_dl_stock_rows(market_model(
                dl.stock_rows
                    .iter()
                    .map(|s| DlStock {
                        symbol: s.symbol.clone().into(),
                        selected: s.selected,
                        has_candles: s.has_candles,
                    })
                    .collect(),
            ));
        }
        if c.symbol_rows != syms_sig {
            c.symbol_rows = syms_sig;
            ui.set_market_dl_symbol_rows(market_model(
                dl.symbol_rows
                    .iter()
                    .map(|s| DlSymbolRow {
                        symbol: s.symbol.clone().into(),
                        selected: s.selected,
                        status: s.status.clone().into(),
                        rows: s.rows.clone().into(),
                        progress: s.progress.clone().into(),
                        last_message: s.last_message.clone().into(),
                        available_from: s.available_from.clone().into(),
                        available_to: s.available_to.clone().into(),
                        missing: s.missing.clone().into(),
                        action_label: s.action_label.clone().into(),
                        status_tone: s.status_tone,
                    })
                    .collect(),
            ));
        }
        if c.chips != chips_sig {
            c.chips = chips_sig;
            ui.set_market_dl_chips(market_model(
                dl.chips
                    .iter()
                    .map(|s| slint::SharedString::from(s.clone()))
                    .collect(),
            ));
        }
        if c.log != log_sig {
            c.log = log_sig;
            ui.set_market_dl_log(market_model(
                dl.log
                    .iter()
                    .map(|s| slint::SharedString::from(s.clone()))
                    .collect(),
            ));
        }
        if c.cal_days != cal_sig {
            c.cal_days = cal_sig;
            ui.set_market_dl_cal_days(market_model(
                dl.cal_days
                    .iter()
                    .map(|c_day| DlCalDay {
                        day: c_day.day,
                        label: c_day.label.clone().into(),
                        x: c_day.x,
                        y: c_day.y,
                    })
                    .collect(),
            ));
        }
        if c.weekdays != wd_sig || wd_sig == 0 {
            c.weekdays = wd_sig;
            ui.set_market_dl_weekdays(market_model(
                dl.weekday_labels
                    .iter()
                    .map(|s| slint::SharedString::from(s.clone()))
                    .collect(),
            ));
        }
        if c.watchlists != wl_sig || wl_sig == 0 {
            c.watchlists = wl_sig;
            ui.set_market_dl_watchlists(market_model(
                dl.watchlists
                    .iter()
                    .map(|s| slint::SharedString::from(s.clone()))
                    .collect(),
            ));
        }
        if c.source_options != src_sig || src_sig == 0 {
            c.source_options = src_sig;
            ui.set_market_dl_source_options(market_model(
                dl.source_options
                    .iter()
                    .map(|opt| DlSourceItem {
                        id: opt.id.clone().into(),
                        label: opt.label.clone().into(),
                        count_text: opt.count_text.clone().into(),
                        kind: opt.kind.clone().into(),
                        is_header: opt.is_header,
                    })
                    .collect(),
            ));
        }
    });

    ui.set_market_dl_interval_index(dl.interval_index as i32);
    ui.set_market_dl_interval_label(dl.interval_label.clone().into());
    ui.set_market_dl_selected_count(dl.selected_count as i32);
    ui.set_market_dl_selected_text(dl.selected_text.clone().into());
    ui.set_market_dl_progress_text(dl.progress_text.clone().into());
    ui.set_market_dl_overall_pct(dl.overall_pct as f32);
    ui.set_market_dl_chunk_pct(dl.chunk_pct as f32);
    ui.set_market_dl_overall_progress_text(dl.overall_progress_text.clone().into());
    ui.set_market_dl_chunk_progress_text(dl.chunk_progress_text.clone().into());
    ui.set_market_dl_can_download(dl.can_download);
    ui.set_market_dl_can_cancel(dl.can_cancel);
    ui.set_market_dl_cancel_button_text(dl.cancel_button_text.clone().into());
    ui.set_market_dl_cancel_button_enabled(dl.cancel_button_enabled);
    ui.set_market_dl_can_retry_failed(dl.can_retry_failed);
    ui.set_market_dl_retry_button_text(dl.retry_button_text.clone().into());
    ui.set_market_dl_close_confirm_open(dl.close_confirm_open);
    ui.set_market_dl_clear_log_confirm_open(dl.clear_log_confirm_open);
    ui.set_market_dl_chips_note(dl.chips_note.clone().into());
    ui.set_market_dl_filter(dl.filter.clone().into());
    ui.set_market_dl_from_display(dl.from_display.clone().into());
    ui.set_market_dl_to_display(dl.to_display.clone().into());
    ui.set_market_dl_plan(DlPlan {
        stocks: dl.plan.stocks.clone().into(),
        universe: dl.plan.universe.clone().into(),
        interval: dl.plan.interval.clone().into(),
        range: dl.plan.range.clone().into(),
        days: dl.plan.days.clone().into(),
        rows: dl.plan.rows.clone().into(),
        error: dl.plan.error.clone().into(),
    });
    let dl_status = &dl.status;
    ui.set_market_dl_status(DlStatus {
        mode: dl_status.mode.clone().into(),
        run_state: dl_status.run_state.clone().into(),
        phase_label: dl_status.phase_label.clone().into(),
        cancel_acknowledged: dl_status.cancel_acknowledged,
        broker: dl_status.broker.clone().into(),
        status: dl_status.status.clone().into(),
        symbol: dl_status.symbol.clone().into(),
        interval: dl_status.interval.clone().into(),
        range: dl_status.range.clone().into(),
        chunk: dl_status.chunk.clone().into(),
        chunk_label: dl_status.chunk_label.clone().into(),
        current_date_range: dl_status.current_date_range.clone().into(),
        rows: dl_status.rows.clone().into(),
        coverage: dl_status.coverage.clone().into(),
        watchlist_label: dl_status.watchlist_label.clone().into(),
        symbols_progress: dl_status.symbols_progress.clone().into(),
        symbols_completed_text: dl_status.symbols_completed_text.clone().into(),
        missing_symbols_text: dl_status.missing_symbols_text.clone().into(),
        local_coverage: dl_status.local_coverage.clone().into(),
        missing_range: dl_status.missing_range.clone().into(),
        saved_rows: dl_status.saved_rows.clone().into(),
        rate_limit_status: dl_status.rate_limit_status.clone().into(),
        last_error: dl_status.last_error.clone().into(),
        simple_error: dl_status.simple_error.clone().into(),
        failed_count: dl_status.failed_count,
        failed_symbols_text: dl_status.failed_symbols_text.clone().into(),
        failed_overview: dl_status.failed_overview.clone().into(),
        progress_pct: dl_status.progress_pct as f32,
        overall_pct: dl_status.overall_pct as f32,
        chunk_pct: dl_status.chunk_pct as f32,
        speed_text: dl_status.speed_text.clone().into(),
        last_activity_at: dl_status.last_activity_at.clone().into(),
        no_progress_s: dl_status.no_progress_s,
        stall_note: dl_status.stall_note.clone().into(),
        progress_note: dl_status.progress_note.clone().into(),
        perf_rows: dl_status.perf_rows.clone().into(),
        perf_elapsed: dl_status.perf_elapsed.clone().into(),
        perf_eta: dl_status.perf_eta.clone().into(),
        perf_size: dl_status.perf_size.clone().into(),
        complete_status: dl_status.complete_status.clone().into(),
        complete_rows: dl_status.complete_rows.clone().into(),
        complete_coverage: dl_status.complete_coverage.clone().into(),
        complete_duration: dl_status.complete_duration.clone().into(),
        complete_size: dl_status.complete_size.clone().into(),
        error_line: dl_status.error_line.clone().into(),
        error_detail: dl_status.error_detail.clone().into(),
        error_details_shown: dl_status.error_details_shown,
        cov_symbol: dl_status.cov_symbol.clone().into(),
        cov_interval: dl_status.cov_interval.clone().into(),
        cov_range: dl_status.cov_range.clone().into(),
        cov_coverage: dl_status.cov_coverage.clone().into(),
        cov_rows: dl_status.cov_rows.clone().into(),
        broker_known: dl_status.broker_known,
        broker_action: dl_status.broker_action.clone().into(),
        next_action: dl_status.next_action.clone().into(),
        coverage_verified: dl_status.coverage_verified,
        verification_note: dl_status.verification_note.clone().into(),
        range_rows: dl_status.range_rows.clone().into(),
        db_total_rows: dl_status.db_total_rows.clone().into(),
        exclusion_notice: dl_status.exclusion_notice.clone().into(),
    });
    ui.set_market_dl_log_expanded(dl.log_expanded);
    ui.set_market_dl_cal_open(dl.cal_open);
    ui.set_market_dl_cal_title(dl.cal_title.clone().into());
    let wl_idx = dl
        .watchlists
        .iter()
        .position(|w| w == &dl.watchlist_name)
        .unwrap_or(0) as i32;
    ui.set_market_dl_watchlist_name(dl.watchlist_name.clone().into());
    ui.set_market_dl_watchlist_index(wl_idx);
    ui.set_market_dl_watchlist_label(dl.watchlist_label.clone().into());
    ui.set_market_dl_active_source_display(dl.active_source_display.clone().into());
    ui.set_market_dl_active_source_kind(dl.active_source_kind.clone().into());
    ui.set_market_dl_universe_loading(dl.universe_loading);
    ui.set_market_dl_symbols_summary(dl.symbols_summary.clone().into());
    ui.set_market_dl_requested_range(dl.requested_range.clone().into());
    ui.set_market_dl_local_coverage(dl.local_coverage.clone().into());
    ui.set_market_dl_downloadable_from_broker(dl.downloadable_from_broker.clone().into());
    ui.set_market_dl_unavailable_from_broker(dl.unavailable_from_broker.clone().into());
    ui.set_market_dl_remaining_rows(dl.remaining_rows.clone().into());
    ui.set_market_dl_missing_range(dl.missing_range.clone().into());
    ui.set_market_dl_missing_rows(dl.missing_rows.clone().into());
    ui.set_market_dl_remaining_symbols(dl.remaining_symbols_text.clone().into());
    ui.set_market_dl_missing_symbols_text(dl.missing_symbols_text.clone().into());
    ui.set_market_dl_symbols_completed_text(dl.symbols_completed_text.clone().into());
    ui.set_market_dl_download_mode(dl.download_mode.clone().into());
    ui.set_market_dl_stock_mode(dl.stock_mode.clone().into());
    ui.set_market_dl_broker_connected(dl.broker_connected);
    ui.set_market_dl_broker_label(dl.broker_label.clone().into());
    ui.set_market_dl_last_successful_update(dl.last_successful_update.clone().into());
    ui.set_market_dl_requested_count(dl.requested_count);
    ui.set_market_dl_downloaded_rows(dl.downloaded_rows as i32);
    ui.set_market_dl_saved_rows_count(dl.saved_rows_count as i32);
    ui.set_market_dl_verified_count(dl.verified_count);
    ui.set_market_dl_remaining_count(dl.remaining_count);
    ui.set_market_dl_failed_count(dl.failed_count);
    ui.set_market_dl_eta_text(dl.eta_text.clone().into());
    ui.set_market_dl_can_pause(dl.can_pause);
    ui.set_market_dl_can_resume(dl.can_resume);
    ui.set_market_dl_can_verify(dl.can_verify);
    ui.set_market_dl_has_resumable_checkpoint(dl.has_resumable_checkpoint);
    ui.set_market_dl_counters_summary(dl.counters_summary.clone().into());
    ui.set_market_dl_total_available_text(dl.total_available_text.clone().into());
    ui.set_market_dl_selected_count_text(dl.selected_count_text.clone().into());
    ui.set_market_dl_showing_count_text(dl.showing_count_text.clone().into());
    ui.set_market_dl_show_selected_only(dl.show_selected_only);
    ui.set_market_dl_sort_asc(dl.sort_asc);
    ui.set_market_dl_focused_index(dl.focused_index);
    ui.set_market_dl_start_disabled_reason(dl.start_disabled_reason.clone().into());
}

/// Update ONLY the Historical-Download properties (used for streaming log frames
/// so a single log line never rebuilds 530 watchlist rows or chart candles).
pub fn apply_market_download(ui: &AppWindow, state: &market::MarketState) {
    apply_download_props(ui, &state.download);
}

/// Fast-path streaming progress update (scalars only; zero list clones).
pub fn apply_market_download_progress(ui: &AppWindow, dl_state: &mdownload::DownloadState) {
    let pct = if dl_state.busy {
        dl_state.status.overall_pct.clamp(0.0, 95.0)
    } else {
        dl_state.status.overall_pct
    };
    let req = if dl_state.requested_count > 0 {
        dl_state.requested_count
    } else {
        dl_state.selected.len() as i32
    };
    let dl_status = &dl_state.status;
    let mut cur_status = ui.get_market_dl_status();
    cur_status.phase_label = dl_status.phase_label.clone().into();
    cur_status.run_state = dl_status.run_state.clone().into();
    cur_status.cancel_acknowledged = dl_status.cancel_acknowledged;
    cur_status.symbol = dl_status.symbol.clone().into();
    cur_status.progress_note = dl_status.progress_note.clone().into();
    cur_status.rate_limit_status = dl_status.rate_limit_status.clone().into();
    cur_status.overall_pct = pct as f32;
    cur_status.progress_pct = pct as f32;
    ui.set_market_dl_status(cur_status);
    ui.set_market_dl_overall_pct(pct as f32);
    ui.set_market_dl_chunk_pct(dl_status.chunk_pct as f32);
    ui.set_market_dl_overall_progress_text(format!("{pct:.0}%").into());
    ui.set_market_dl_chunk_progress_text(format!("{:.0}%", dl_status.chunk_pct).into());
    ui.set_market_dl_progress_text(format!("{pct:.0}%").into());
    ui.set_market_dl_verified_count(dl_state.verified_count);
    ui.set_market_dl_remaining_count(dl_state.remaining_count);
    ui.set_market_dl_failed_count(dl_status.failed_count);
    ui.set_market_dl_downloaded_rows(dl_state.downloaded_rows as i32);
    ui.set_market_dl_saved_rows_count(dl_state.saved_rows_count as i32);
    ui.set_market_dl_eta_text(dl_state.eta_text.clone().into());
    ui.set_market_dl_counters_summary(
        format!(
            "Req: {req} \u{00b7} Downloaded: {} \u{00b7} Saved: {} \u{00b7} Verified: {} \u{00b7} Failed: {}",
            dl_state.downloaded_rows,
            dl_state.saved_rows_count,
            dl_state.verified_count,
            dl_status.failed_count
        )
        .into(),
    );
}

/// Update ONLY the 1-second right-axis MM:SS candle countdown scalar properties.
pub fn apply_market_countdown(ui: &AppWindow, state: &market::MarketState) {
    let (cd_vis, cd_text, cd_live) = state.countdown_at(market::MarketState::local_now_epoch_ms());
    ui.set_market_countdown_visible(cd_vis);
    ui.set_market_countdown_text(cd_text.into());
    ui.set_market_countdown_live(cd_live);
}

/// Incremental watchlist selection highlight & header title on click (<0.2ms, zero 530-row rebuild).
pub fn apply_market_selection(ui: &AppWindow, state: &market::MarketState) {
    ui.set_market_symbol_title(state.selected_symbol.clone().into());
    ui.set_market_timeframe_label(state.timeframe.clone().into());
    // Immediately clear stale candles/OHLC/overlays/performance (or paint a
    // verified cache hit) so zero intermediate frame shows another stock.
    apply_market_viewport(ui, state);
    let visible_set: Vec<&str> = market::TIMEFRAME_VISIBLE_ORDER
        .iter()
        .copied()
        .filter(|tf| state.timeframes.iter().any(|t| t == tf))
        .collect();
    let make_tf = |labels: Vec<&str>| {
        market_model(
            labels
                .into_iter()
                .map(|t| MarketTimeframe {
                    label: t.into(),
                    selected: t == state.timeframe,
                })
                .collect(),
        )
    };
    ui.set_market_timeframes_visible(make_tf(visible_set.clone()));
    let overflow: Vec<&str> = state
        .timeframes
        .iter()
        .map(|s| s.as_str())
        .filter(|t| !visible_set.contains(t))
        .collect();
    ui.set_market_timeframes_overflow(make_tf(overflow));

    use slint::Model;
    let existing = ui.get_market_watch_rows();
    if let Some(vec_model) = existing
        .as_any()
        .downcast_ref::<slint::VecModel<MarketWatchRow>>()
    {
        for idx in 0..vec_model.row_count() {
            let Some(mut row) = vec_model.row_data(idx) else {
                continue;
            };
            let should_select = row.symbol.as_str() == state.selected_symbol.as_str();
            if row.selected != should_select {
                row.selected = should_select;
                vec_model.set_row_data(idx, row);
            }
        }
    }
}

/// Incremental single-row watchlist LTP update from a live tick (exact same tick as candle).
pub fn apply_market_watchlist_tick(ui: &AppWindow, state: &market::MarketState, symbol: &str) {
    let Some(entry) = state
        .symbols
        .iter()
        .find(|s| s.symbol.eq_ignore_ascii_case(symbol))
    else {
        return;
    };
    let price_str = entry
        .price
        .filter(|p| p.is_finite())
        .map(market::fmt_price)
        .unwrap_or_else(|| "—".to_string());
    let chg_str = market::fmt_signed_pct(entry.change_pct);
    let tone = match entry.change_pct {
        Some(c) if c > 0.0 => 1,
        Some(c) if c < 0.0 => 3,
        _ => 0,
    };

    use slint::Model;
    let existing = ui.get_market_watch_rows();
    if let Some(vec_model) = existing
        .as_any()
        .downcast_ref::<slint::VecModel<MarketWatchRow>>()
    {
        for idx in 0..vec_model.row_count() {
            let Some(mut row) = vec_model.row_data(idx) else {
                continue;
            };
            if row.symbol.as_str().eq_ignore_ascii_case(symbol) {
                row.price = price_str.clone().into();
                row.change = chg_str.clone().into();
                row.tone = tone;
                vec_model.set_row_data(idx, row);
                break;
            }
        }
    }
}

/// Update only the Phase 5 recovery-health modal/badge properties on [`AppWindow`].
pub fn apply_market_recovery_health(ui: &AppWindow, state: &market::MarketState) {
    let rh = &state.recovery_health;
    ui.set_market_recovery_health(MarketRecoveryHealth {
        panel_open: rh.panel_open,
        loading: rh.loading,
        overall_state: rh.overall_state.clone().into(),
        overall_tone: rh.overall_tone,
        complete: rh.complete,
        storage_blocked: rh.storage_blocked,
        symbol: rh.symbol.clone().into(),
        last_received_tick: rh.last_received_tick.clone().into(),
        last_buffered_candle: rh.last_buffered_candle.clone().into(),
        last_locally_verified_candle: rh.last_locally_verified_candle.clone().into(),
        last_successful_sync_at: rh.last_successful_sync_at.clone().into(),
        oldest_unacked_candle: rh.oldest_unacked_candle.clone().into(),
        ec2_buffer_usage: rh.ec2_buffer_usage.clone().into(),
        ec2_disk_reserve: rh.ec2_disk_reserve.clone().into(),
        fyers_lookback_label: rh.fyers_lookback_label.clone().into(),
        pending_gaps_summary: rh.pending_gaps_summary.clone().into(),
        recoverable_period: rh.recoverable_period.clone().into(),
        unrecoverable_period: rh.unrecoverable_period.clone().into(),
        alert_message: rh.alert_message.clone().into(),
        action_note: rh.action_note.clone().into(),
        collector_selection_active: rh.collector_selection_active,
        api_day_used: rh.api_day_used,
        api_day_limit: rh.api_day_limit,
        api_remaining: rh.api_remaining,
        ec2_collector_state: rh.ec2_collector_state.clone().into(),
        collection_stocks: rh.collection_stocks,
        next_retry_seconds: rh.next_retry_seconds,
        stages: market_model(
            rh.stages
                .iter()
                .map(|s| MarketRecoveryStage {
                    name: s.name.clone().into(),
                    owner: s.owner.clone().into(),
                    status: s.status.clone().into(),
                    tone: s.tone,
                    detail: s.detail.clone().into(),
                })
                .collect(),
        ),
    });
}

/// Wire the Phase 5 health pill & recovery drawer callbacks independently of
/// viewport/chart wiring so explicit user clicks refresh or recover gaps on demand.
pub fn wire_market_recovery(
    ui: &AppWindow,
    state: Rc<RefCell<market::MarketState>>,
    refresh_rh: Rc<dyn Fn(String)>,
    run_rh: Rc<dyn Fn(String)>,
) {
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_recovery_toggle(move |open: bool| {
            let Some(ui) = weak.upgrade() else { return };
            let changed = strong
                .borrow_mut()
                .apply(market::MarketAction::ToggleRecoveryHealth(open));
            if changed {
                apply_market_recovery_health(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = refresh_rh.clone();
        ui.on_market_recovery_refresh(move || {
            let Some(ui) = weak.upgrade() else { return };
            let sym = {
                let mut st = strong.borrow_mut();
                st.recovery_health.loading = true;
                st.selected_symbol.clone()
            };
            apply_market_recovery_health(&ui, &strong.borrow());
            dispatch(sym);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = run_rh;
        ui.on_market_recovery_run(move || {
            let Some(ui) = weak.upgrade() else { return };
            let sym = {
                let mut st = strong.borrow_mut();
                st.recovery_health.loading = true;
                st.selected_symbol.clone()
            };
            apply_market_recovery_health(&ui, &strong.borrow());
            dispatch(sym);
        });
    }
}

/// Wire the Market chart interactions: Slint reports, Rust mutates centrally,
/// the screen re-projects. Symbol/timeframe refetch through `fetch` (bridge
/// snapshot, same bars the startup path loads). Backend-owned wires stay
/// queued on the state (bounded at 64, replayed by a future engine bridge) —
/// the legacy host drain is gone, nothing is dropped silently.
/// Dirty-flag apply tiers (Phase 22): each interaction refreshes ONLY the
/// Slint properties it can change. Full `apply_market` stays for data /
/// selection / list changes; viewport ops rebuild geometry lists only;
/// hover moves touch 9 scalar props and zero models.
fn to_market_candle(c: market::CandlePoint) -> MarketCandle {
    MarketCandle {
        x: c.x,
        o: c.open,
        h: c.high,
        l: c.low,
        c: c.close,
        vol: c.volume,
        top: c.top,
        body: c.body,
        tone: c.tone.cell(),
        provisional: c.provisional,
        vol_unverified: c.vol_unverified,
    }
}

fn to_market_indicator(i: &market::IndicatorRow) -> MarketIndicator {
    MarketIndicator {
        id: i.id.clone().into(),
        name: i.name.clone().into(),
        visible: i.visible,
        order: i.order,
        available: i.available,
        error: i.error.clone().into(),
    }
}

fn apply_volume_view_props(ui: &AppWindow, view: &market::MarketView) {
    ui.set_market_volume_attached(view.volume_attached);
    ui.set_market_volume_visible(view.volume_visible);
    ui.set_market_volume_pane_height(view.volume_pane_height);
    ui.set_market_volume_bar_opacity(view.volume_bar_opacity);
    ui.set_market_volume_ma_length(view.volume_ma_length);
    ui.set_market_last_vol_ma(view.last_vol_ma.clone().into());
    ui.set_market_volume_segments(segments_model(view.volume_segments.clone()));
    ui.set_market_volume_max_label(view.volume_max_label.clone().into());
    ui.set_market_last_volume(view.last_volume.clone().into());
    ui.set_market_last_volume_pos(view.last_volume_pos);
    ui.set_market_last_volume_up(view.last_volume_up);
    ui.set_market_has_last_volume(view.has_last_volume);
    ui.set_market_last_volume_unverified(view.last_volume_unverified);
}

fn candles_model(rows: Vec<market::CandlePoint>) -> slint::ModelRc<MarketCandle> {
    market_model(rows.into_iter().map(to_market_candle).collect())
}

fn ticks_model(rows: Vec<market::AxisTick>) -> slint::ModelRc<MarketTick> {
    market_model(
        rows.into_iter()
            .map(|t| MarketTick {
                pos: t.pos,
                label: t.label.into(),
                hidden: t.hidden,
            })
            .collect(),
    )
}

fn ray_levels_model(rows: Vec<market::RayLevel>) -> slint::ModelRc<MarketRayLevel> {
    market_model(
        rows.into_iter()
            .map(|r| MarketRayLevel {
                pos: r.pos,
                label: r.label.into(),
                color: r.color,
            })
            .collect(),
    )
}

fn segments_model(rows: Vec<market::PlotSegment>) -> slint::ModelRc<MarketPlotSeg> {
    market_model(
        rows.into_iter()
            .map(|s| MarketPlotSeg {
                x1: s.x1,
                y1: s.y1,
                x2: s.x2,
                y2: s.y2,
                color: s.color,
                wide: s.wide,
                thin: s.thin,
            })
            .collect(),
    )
}

fn markers_model(rows: Vec<market::MarkerGlyph>) -> slint::ModelRc<MarketMarker> {
    market_model(
        rows.into_iter()
            .map(|m| MarketMarker {
                x: m.x,
                y: m.y,
                kind: m.kind,
                color: m.color,
                label: m.label.into(),
                pill: m.pill,
                pill_solid: m.pill_solid,
                tip: m.tip,
                pill_w: m.pill_w,
                trade_label: m.trade_label,
                label_verb: m.label_verb.into(),
                label_price: m.label_price.into(),
                label_pnl: m.label_pnl.into(),
                pnl_tone: m.pnl_tone,
                label_off: m.label_off,
            })
            .collect(),
    )
}

fn apply_hover_props(ui: &AppWindow, hover: &market::HoverView) {
    ui.set_market_hover_x(hover.hover_x);
    ui.set_market_hover_y(hover.hover_y);
    ui.set_market_hover_tag_pos(hover.hover_tag_pos);
    ui.set_market_hover_price(hover.hover_price.clone().into());
    ui.set_market_hover_time(hover.hover_time.clone().into());
    ui.set_market_hover_volume(hover.hover_volume.clone().into());
    ui.set_market_hover_volume_axis(hover.hover_volume_axis.clone().into());
    ui.set_market_hover_vol_ma(hover.hover_vol_ma.clone().into());
    ui.set_market_hover_vol_pos(hover.hover_vol_pos);
    ui.set_market_hover_bull(hover.hover_bull);
    ui.set_market_hover_in_volume(hover.hover_in_volume);
    ui.set_market_hover_volume_unverified(hover.hover_volume_unverified);
    ui.set_market_has_hover(hover.has_hover);
    ui.set_market_header_ohlc(hover.header_ohlc.clone().into());
    ui.set_market_hover_details(hover.hover_details.clone().into());
}

/// CROSSHAIR_DIRTY only: pointer moves never rebuild geometry or lists.
pub fn apply_market_hover(ui: &AppWindow, state: &market::MarketState) {
    apply_hover_props(ui, &market::project_hover(state));
}

/// Detected primary display characteristics (read-only; falls back safely).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DisplayInfo {
    pub hz: u32,
    pub width: u32,
    pub height: u32,
    pub dpi_pct: u32,
    pub monitor_count: u32,
}

/// Read-only Windows display telemetry for adaptive refresh budgeting.
pub fn detect_display_info() -> DisplayInfo {
    let mut info = DisplayInfo {
        hz: 60,
        width: 1920,
        height: 1080,
        dpi_pct: 100,
        monitor_count: 1,
    };
    #[cfg(windows)]
    {
        #[repr(C)]
        struct DevModeW {
            dm_device_name: [u16; 32],
            dm_spec_version: u16,
            dm_driver_version: u16,
            dm_size: u16,
            dm_driver_extra: u16,
            dm_fields: u32,
            dm_position_x: i32,
            dm_position_y: i32,
            dm_display_orientation: u32,
            dm_display_fixed_output: u32,
            dm_color: i16,
            dm_duplex: i16,
            dm_y_resolution: i16,
            dm_tt_option: i16,
            dm_collate: i16,
            dm_form_name: [u16; 32],
            dm_log_pixels: u16,
            dm_bits_per_pel: u32,
            dm_pels_width: u32,
            dm_pels_height: u32,
            dm_display_flags: u32,
            dm_display_frequency: u32,
            dm_icm_method: u32,
            dm_icm_intent: u32,
            dm_media_type: u32,
            dm_dither_type: u32,
            dm_reserved1: u32,
            dm_reserved2: u32,
            dm_panning_width: u32,
            dm_panning_height: u32,
        }
        extern "system" {
            fn EnumDisplaySettingsW(
                device_name: *const u16,
                mode_num: u32,
                dev_mode: *mut DevModeW,
            ) -> i32;
            fn GetSystemMetrics(index: i32) -> i32;
            fn GetDpiForSystem() -> u32;
        }
        const ENUM_CURRENT_SETTINGS: u32 = u32::MAX;
        const SM_CMONITORS: i32 = 80;
        let mut dm: DevModeW = unsafe { std::mem::zeroed() };
        dm.dm_size = std::mem::size_of::<DevModeW>() as u16;
        let ok = unsafe { EnumDisplaySettingsW(std::ptr::null(), ENUM_CURRENT_SETTINGS, &mut dm) };
        if ok != 0 {
            if dm.dm_display_frequency > 0 {
                info.hz = dm.dm_display_frequency;
            }
            if dm.dm_pels_width > 0 && dm.dm_pels_height > 0 {
                info.width = dm.dm_pels_width;
                info.height = dm.dm_pels_height;
            }
        }
        let monitors = unsafe { GetSystemMetrics(SM_CMONITORS) };
        if monitors > 0 {
            info.monitor_count = monitors as u32;
        }
        let dpi = unsafe { GetDpiForSystem() };
        if dpi >= 72 {
            info.dpi_pct = ((dpi * 100) + 48) / 96;
        }
    }
    info
}

/// Detect the primary display refresh interval once (read-only; falls back to 60 Hz).
fn detect_frame_timer_ms() -> u64 {
    vayren_domain::render_perf::RefreshBudget::from_hz(detect_display_info().hz).timer_ms
}

/// Read-only available system RAM ratio (`0.0..=1.0`), or `None` if unavailable.
fn probe_free_ram_ratio() -> Option<f32> {
    #[cfg(windows)]
    {
        #[repr(C)]
        struct MemoryStatusEx {
            dw_length: u32,
            dw_memory_load: u32,
            ull_total_phys: u64,
            ull_avail_phys: u64,
            ull_total_page_file: u64,
            ull_avail_page_file: u64,
            ull_total_virtual: u64,
            ull_avail_virtual: u64,
            ull_avail_extended_virtual: u64,
        }
        extern "system" {
            fn GlobalMemoryStatusEx(buffer: *mut MemoryStatusEx) -> i32;
        }
        let mut st: MemoryStatusEx = unsafe { std::mem::zeroed() };
        st.dw_length = std::mem::size_of::<MemoryStatusEx>() as u32;
        let ok = unsafe { GlobalMemoryStatusEx(&mut st) };
        if ok != 0 && st.ull_total_phys > 0 {
            return Some((st.ull_avail_phys as f64 / st.ull_total_phys as f64) as f32);
        }
    }
    None
}

/// Structured renderer startup outcome with single bounded software fallback.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RendererInitReport {
    pub backend_used: String,
    pub used_fallback: bool,
    pub attempts: u32,
    pub primary_error: String,
}

/// Fault-injectable single-retry renderer initialization policy (no restart loop).
pub fn init_renderer_with_fallback<T, F, S>(
    mut create: F,
    mut select_software_fallback: S,
) -> Result<(T, RendererInitReport), String>
where
    F: FnMut() -> Result<T, String>,
    S: FnMut(),
{
    match create() {
        Ok(window) => Ok((
            window,
            RendererInitReport {
                backend_used: std::env::var("SLINT_BACKEND")
                    .unwrap_or_else(|_| "default-hardware".to_string()),
                used_fallback: false,
                attempts: 1,
                primary_error: String::new(),
            },
        )),
        Err(primary_err) => {
            select_software_fallback();
            match create() {
                Ok(window) => Ok((
                    window,
                    RendererInitReport {
                        backend_used: "winit-software".to_string(),
                        used_fallback: true,
                        attempts: 2,
                        primary_error: primary_err,
                    },
                )),
                Err(fallback_err) => Err(format!(
                    "Renderer init failed (primary: {primary_err}; software fallback: {fallback_err})"
                )),
            }
        }
    }
}

/// Live hardware-aware rendering state integrated into the Desktop shell loop.
struct RenderRuntime {
    controller: vayren_domain::render_perf::AdaptiveRenderController,
    telemetry: vayren_domain::render_perf::FrameTelemetry,
    prefetcher: vayren_domain::render_perf::DirectionPrefetcher,
    last_ram_probe: std::time::Instant,
    cached_free_ram: Option<f32>,
}

impl RenderRuntime {
    fn new(raw_hz: u32) -> Self {
        Self {
            controller: vayren_domain::render_perf::AdaptiveRenderController::new(raw_hz),
            telemetry: vayren_domain::render_perf::FrameTelemetry::new(raw_hz),
            prefetcher: vayren_domain::render_perf::DirectionPrefetcher::default(),
            last_ram_probe: std::time::Instant::now()
                .checked_sub(std::time::Duration::from_secs(10))
                .unwrap_or_else(std::time::Instant::now),
            cached_free_ram: None,
        }
    }

    fn observe_frame(&mut self, elapsed_us: u64) -> vayren_domain::render_perf::RenderTier {
        if self.last_ram_probe.elapsed() >= std::time::Duration::from_secs(2) {
            self.cached_free_ram = probe_free_ram_ratio();
            self.last_ram_probe = std::time::Instant::now();
        }
        self.telemetry.record_us(elapsed_us);
        self.controller.observe(elapsed_us, self.cached_free_ram)
    }

    fn timer_ms(&self) -> u64 {
        let base = self.controller.budget().timer_ms;
        match self.controller.tier() {
            vayren_domain::render_perf::RenderTier::High => base,
            vayren_domain::render_perf::RenderTier::Balanced => ((base * 3) / 2).max(20),
            vayren_domain::render_perf::RenderTier::LowPower => 33,
            vayren_domain::render_perf::RenderTier::Suspended => 120,
        }
    }
}

/// VIEWPORT_DIRTY (+ crosshair): pan/zoom/scale ops update existing geometry
/// models in-place — zero full VecModel teardown, zero unnecessary perf table
/// or LIVE level churn when unchanged.
pub fn apply_market_viewport(ui: &AppWindow, state: &market::MarketState) {
    #[cfg(test)]
    chart_counters::note_refresh();
    let view = market::project_viewport(state);
    // In-place diffing on LIVE levels & performance table avoids both full
    // VecModel teardown and any cross-window thread-local staleness.
    apply_market_levels_props(ui, &view);
    apply_volume_view_props(ui, &view);
    ui.set_market_plot_slots(view.plot_slots);
    let next_candles: Vec<MarketCandle> = view.candles.into_iter().map(to_market_candle).collect();
    sync_vec_model(
        ui.get_market_candles(),
        |m| ui.set_market_candles(m),
        next_candles,
    );
    let next_price_ticks: Vec<MarketTick> = view
        .price_ticks
        .into_iter()
        .map(|t| MarketTick {
            pos: t.pos,
            label: t.label.into(),
            hidden: t.hidden,
        })
        .collect();
    sync_vec_model(
        ui.get_market_price_ticks(),
        |m| ui.set_market_price_ticks(m),
        next_price_ticks,
    );
    ui.set_market_price_axis_w(view.price_axis_w);
    let next_time_ticks: Vec<MarketTick> = view
        .time_ticks
        .into_iter()
        .map(|t| MarketTick {
            pos: t.pos,
            label: t.label.into(),
            hidden: t.hidden,
        })
        .collect();
    sync_vec_model(
        ui.get_market_time_ticks(),
        |m| ui.set_market_time_ticks(m),
        next_time_ticks,
    );
    ui.set_market_last_price(view.last_price.clone().into());
    ui.set_market_last_price_pos(view.last_price_pos);
    ui.set_market_last_price_up(view.last_price_up);
    ui.set_market_has_last_price(view.has_last_price);
    ui.set_market_countdown_text(view.countdown_text.clone().into());
    ui.set_market_countdown_visible(view.countdown_visible);
    ui.set_market_countdown_live(view.countdown_live);
    ui.set_market_countdown_pos(view.countdown_pos);
    ui.set_market_volume_max_label(view.volume_max_label.into());
    ui.set_market_last_volume(view.last_volume.into());
    ui.set_market_last_volume_pos(view.last_volume_pos);
    ui.set_market_last_volume_up(view.last_volume_up);
    ui.set_market_has_last_volume(view.has_last_volume);
    let next_rays: Vec<MarketRayLevel> = view
        .ray_levels
        .into_iter()
        .map(|r| MarketRayLevel {
            pos: r.pos,
            label: r.label.into(),
            color: r.color,
        })
        .collect();
    sync_vec_model(
        ui.get_market_ray_levels(),
        |m| ui.set_market_ray_levels(m),
        next_rays,
    );
    let next_segs: Vec<MarketPlotSeg> = view
        .plot_segments
        .into_iter()
        .map(|s| MarketPlotSeg {
            x1: s.x1,
            y1: s.y1,
            x2: s.x2,
            y2: s.y2,
            color: s.color,
            wide: s.wide,
            thin: s.thin,
        })
        .collect();
    sync_vec_model(
        ui.get_market_plot_segments(),
        |m| ui.set_market_plot_segments(m),
        next_segs,
    );
    let next_markers: Vec<MarketMarker> = view
        .markers
        .into_iter()
        .map(|m| MarketMarker {
            x: m.x,
            y: m.y,
            kind: m.kind,
            color: m.color,
            label: m.label.into(),
            pill: m.pill,
            pill_solid: m.pill_solid,
            tip: m.tip,
            pill_w: m.pill_w,
            trade_label: m.trade_label,
            label_verb: m.label_verb.into(),
            label_price: m.label_price.into(),
            label_pnl: m.label_pnl.into(),
            pnl_tone: m.pnl_tone,
            label_off: m.label_off,
        })
        .collect();
    sync_vec_model(
        ui.get_market_markers(),
        |m| ui.set_market_markers(m),
        next_markers,
    );
    ui.set_market_status_message(view.status_message.into());
    ui.set_market_has_data(view.has_data);
    ui.set_market_live_badge_label(view.live_badge_label.into());
    ui.set_market_live_badge_tone(view.live_badge_tone);
    ui.set_market_live_detail_message(view.live_detail_message.into());
    if ui.get_market_history_start_visible() != view.history_start_visible {
        ui.set_market_history_start_visible(view.history_start_visible);
    }
    if (ui.get_market_history_start_x() - view.history_start_x).abs() > 1e-6 {
        ui.set_market_history_start_x(view.history_start_x);
    }
    if (ui.get_market_history_start_y() - view.history_start_y).abs() > 1e-6 {
        ui.set_market_history_start_y(view.history_start_y);
    }
    if ui.get_market_history_start_label().as_str() != view.history_start_label {
        ui.set_market_history_start_label(view.history_start_label.into());
    }
    ui.set_market_volume_unverified(view.volume_unverified);
    apply_flags_props(
        ui,
        view.scale_mode,
        view.scale_label.as_str(),
        view.cross_visible,
    );
    apply_hover_props(ui, &market::project_hover(state));
}

/// Apply live-candle status scalars and (only when bar data changed) update
/// either the trailing candle row in-place or viewport geometry — never
/// touching the 530-row watchlist or list panels.
pub fn apply_market_live_delta(ui: &AppWindow, state: &market::MarketState, bars_changed: bool) {
    ui.set_market_live_badge_label(state.live_badge_label.clone().into());
    ui.set_market_live_badge_tone(state.live_badge_tone);
    ui.set_market_live_detail_message(state.live_detail_message.clone().into());
    ui.set_market_volume_unverified(state.live_volume_unverified);
    apply_market_countdown(ui, state);
    if !bars_changed {
        // The countdown pill is a live scalar: refresh it cheaply even when
        // no bar changed, so the MM:SS keeps ticking between bar closes.
        let cd = market::project_countdown(state);
        ui.set_market_countdown_text(cd.text.into());
        ui.set_market_countdown_visible(cd.visible);
        ui.set_market_countdown_live(cd.live);
        ui.set_market_countdown_pos(cd.pos);
        return;
    }
    #[cfg(test)]
    chart_counters::note_refresh();
    let view = market::project_viewport(state);
    ui.set_market_last_price(view.last_price.clone().into());
    ui.set_market_last_price_pos(view.last_price_pos);
    ui.set_market_last_price_up(view.last_price_up);
    ui.set_market_has_last_price(view.has_last_price);
    apply_volume_view_props(ui, &view);
    ui.set_market_countdown_text(view.countdown_text.clone().into());
    ui.set_market_countdown_visible(view.countdown_visible);
    ui.set_market_countdown_live(view.countdown_live);
    ui.set_market_countdown_pos(view.countdown_pos);
    ui.set_market_volume_max_label(view.volume_max_label.into());
    ui.set_market_last_volume(view.last_volume.into());
    ui.set_market_last_volume_pos(view.last_volume_pos);
    ui.set_market_last_volume_up(view.last_volume_up);
    ui.set_market_has_last_volume(view.has_last_volume);
    ui.set_market_status_message(view.status_message.into());
    ui.set_market_has_data(view.has_data);

    use slint::Model;
    let existing = ui.get_market_candles();
    let same_scale_trailing_only = if !view.candles.is_empty()
        && existing.row_count() == view.candles.len()
        && ui.get_market_plot_slots() == view.plot_slots
    {
        let last_idx = view.candles.len() - 1;
        let unchanged_prefix = (0..last_idx).all(|idx| {
            let Some(prev) = existing.row_data(idx) else {
                return false;
            };
            let cur = &view.candles[idx];
            prev.x.to_bits() == cur.x.to_bits()
                && prev.o.to_bits() == cur.open.to_bits()
                && prev.h.to_bits() == cur.high.to_bits()
                && prev.l.to_bits() == cur.low.to_bits()
                && prev.c.to_bits() == cur.close.to_bits()
                && prev.vol.to_bits() == cur.volume.to_bits()
                && prev.vol_unverified == cur.vol_unverified
                && prev.top.to_bits() == cur.top.to_bits()
                && prev.body.to_bits() == cur.body.to_bits()
                && prev.tone == cur.tone.cell()
                && prev.provisional == cur.provisional
        });
        if unchanged_prefix {
            if let Some(vec_model) = existing
                .as_any()
                .downcast_ref::<slint::VecModel<MarketCandle>>()
            {
                vec_model.set_row_data(last_idx, to_market_candle(view.candles[last_idx].clone()));
                true
            } else {
                false
            }
        } else {
            false
        }
    } else {
        false
    };

    if !same_scale_trailing_only {
        ui.set_market_plot_slots(view.plot_slots);
        ui.set_market_candles(candles_model(view.candles));
        ui.set_market_price_ticks(ticks_model(view.price_ticks));
        ui.set_market_price_axis_w(view.price_axis_w);
        ui.set_market_time_ticks(ticks_model(view.time_ticks));
        ui.set_market_ray_levels(ray_levels_model(view.ray_levels));
        ui.set_market_plot_segments(segments_model(view.plot_segments));
        ui.set_market_markers(markers_model(view.markers));
    }
    apply_hover_props(ui, &market::project_hover(state));
}

fn apply_flags_props(ui: &AppWindow, scale_mode: i32, scale_label: &str, cross: bool) {
    ui.set_market_scale_mode(scale_mode);
    ui.set_market_scale_label(scale_label.into());
    ui.set_market_cross_visible(cross);
}

/// Build the versioned MARKET chart section from the current native state.
/// Array order is the indicator order; parameters come from the backend's
/// merged spec rows (never invented).
pub fn market_chart_settings(state: &market::MarketState) -> ui_settings::MarketChartSettings {
    let indicators = state
        .indicators
        .iter()
        .enumerate()
        .map(|(index, entry)| {
            let parameters = state
                .indicator_params
                .get(&entry.name)
                .map(|rows| {
                    rows.iter()
                        .map(|row| (row.key.clone(), row.value))
                        .collect::<std::collections::BTreeMap<_, _>>()
                })
                .unwrap_or_default();
            ui_settings::SavedIndicator {
                id: entry.id.clone(),
                name: entry.name.clone(),
                visible: entry.visible,
                order: index as i32,
                parameters,
                extra: std::collections::BTreeMap::new(),
            }
        })
        .collect();
    ui_settings::MarketChartSettings {
        schema_version: ui_settings::MARKET_CHART_SCHEMA_VERSION,
        indicators,
        scale_mode: Some(
            match state.scale_mode {
                market::ChartScaleMode::Regular => "regular",
                market::ChartScaleMode::Percent => "percent",
                market::ChartScaleMode::Logarithmic => "log",
            }
            .to_string(),
        ),
        panel_visible: Some(state.panel_visible),
        viewport: Some(ui_settings::SavedViewport {
            first: state.first,
            count: state.count,
            follow_latest: state.follow_latest,
            symbol: state.selected_symbol.clone(),
            timeframe: state.timeframe.clone(),
        }),
        last_screen: None,
        extra: std::collections::BTreeMap::new(),
    }
}

/// Apply watchlist/symbol/chart preferences onto a settings snapshot without
/// clobbering `chart_timeframe` or unrecognized user keys.
pub fn apply_market_settings(settings: &mut ui_settings::UiSettings, state: &market::MarketState) {
    let (watchlists, active_watchlist, selected_symbol, pinned_symbols) =
        state.export_watchlist_settings();
    settings.watchlists = watchlists
        .into_iter()
        .map(|(name, symbols)| ui_settings::SavedWatchlist { name, symbols })
        .collect();
    settings.active_watchlist = if active_watchlist.trim().is_empty() {
        None
    } else {
        Some(active_watchlist)
    };
    settings.selected_symbol = if selected_symbol.trim().is_empty() {
        None
    } else {
        Some(selected_symbol)
    };
    settings.pinned_symbols = pinned_symbols;
    let last_screen = settings
        .market_chart
        .as_ref()
        .and_then(|chart| chart.last_screen.clone());
    let mut chart = market_chart_settings(state);
    chart.last_screen = last_screen;
    settings.market_chart = Some(chart);
}

/// Persist through a debounced writer (critical mutations call `store_now`
/// through this helper, layout-only mutations use `schedule_market_settings`).
pub fn persist_market_settings_with(
    writer: &ui_settings::SettingsWriter,
    state: &market::MarketState,
) {
    let mut settings = writer.settings();
    apply_market_settings(&mut settings, state);
    writer.store_async(settings);
}

/// Debounced persistence for high-frequency layout changes (viewport, scale,
/// panel) — coalesced into one trailing atomic save.
pub fn schedule_market_settings(writer: &ui_settings::SettingsWriter, state: &market::MarketState) {
    let mut settings = writer.settings();
    apply_market_settings(&mut settings, state);
    writer.store(settings);
}

/// Backward-compatible synchronous entry point (tests and non-debounced
/// callers). Production wiring uses [`persist_market_settings_with`].
pub fn persist_market_settings(state: &market::MarketState) {
    let writer = ui_settings::SettingsWriter::new(ui_settings::default_settings_path());
    persist_market_settings_with(&writer, state);
}

pub fn wire_market(
    ui: &AppWindow,
    state: Rc<RefCell<market::MarketState>>,
    fetch: Rc<dyn Fn(Option<String>, Option<String>)>,
    dispatch_download: Rc<dyn Fn(String)>,
) {
    wire_market_with_indicator_dispatch(ui, state, fetch, dispatch_download, Rc::new(|_| {}));
}

pub fn wire_market_with_indicator_dispatch(
    ui: &AppWindow,
    state: Rc<RefCell<market::MarketState>>,
    fetch: Rc<dyn Fn(Option<String>, Option<String>)>,
    dispatch_download: Rc<dyn Fn(String)>,
    dispatch_indicator: Rc<dyn Fn(String)>,
) {
    let writer = ui_settings::SettingsWriter::new(ui_settings::default_settings_path());
    wire_market_with_settings(
        ui,
        state,
        fetch,
        dispatch_download,
        dispatch_indicator,
        Rc::new(|_, _| {}),
        writer,
    );
}

#[allow(clippy::too_many_arguments)]
pub fn wire_market_with_settings(
    ui: &AppWindow,
    state: Rc<RefCell<market::MarketState>>,
    fetch: Rc<dyn Fn(Option<String>, Option<String>)>,
    dispatch_download: Rc<dyn Fn(String)>,
    dispatch_indicator: Rc<dyn Fn(String)>,
    dispatch_viewport: Rc<dyn Fn(usize, usize)>,
    writer: ui_settings::SettingsWriter,
) {
    fn refresh(ui: &AppWindow, state: &Rc<RefCell<market::MarketState>>) {
        apply_market(ui, &state.borrow());
    }
    /// Forward only Historical-Download wires to the backend; all other
    /// market wires stay queued for their existing host paths.
    fn flush_download_wires(
        state: &Rc<RefCell<market::MarketState>>,
        dispatch: &Rc<dyn Fn(String)>,
    ) {
        let (download, keep): (Vec<String>, Vec<String>) = state
            .borrow_mut()
            .pending_actions
            .drain(..)
            .partition(|wire| wire.starts_with("dl:"));
        state.borrow_mut().pending_actions = keep;
        for wire in download {
            dispatch(wire);
        }
    }
    /// Route central `indicator:*` wires directly to Python so commands never
    /// remain queued indefinitely.
    fn flush_indicator_wires(
        state: &Rc<RefCell<market::MarketState>>,
        dispatch: &Rc<dyn Fn(String)>,
    ) {
        let (ind, keep): (Vec<String>, Vec<String>) = state
            .borrow_mut()
            .pending_actions
            .drain(..)
            .partition(|wire| wire.starts_with("indicator:"));
        state.borrow_mut().pending_actions = keep;
        for wire in ind {
            dispatch(wire);
        }
    }
    /// Crosshair-only refresh: 9 scalar props, zero model rebuilds.
    fn refresh_hover(ui: &AppWindow, state: &Rc<RefCell<market::MarketState>>) {
        apply_market_hover(ui, &state.borrow());
    }
    /// Viewport refresh: visible geometry lists only, no list panels.
    fn refresh_viewport(ui: &AppWindow, state: &Rc<RefCell<market::MarketState>>) {
        apply_market_viewport(ui, &state.borrow());
    }
    // Critical MARKET mutations are durable immediately; layout-only changes
    // use the debounced `schedule_market_settings` path.
    let persist: Rc<dyn Fn(&market::MarketState)> = {
        let writer = writer.clone();
        Rc::new(move |state| persist_market_settings_with(&writer, state))
    };
    let schedule_layout: Rc<dyn Fn(&market::MarketState)> = {
        let writer = writer.clone();
        Rc::new(move |state| schedule_market_settings(&writer, state))
    };
    let plot_geometry: Rc<RefCell<Option<ChartGeometry>>> = Rc::new(RefCell::new(None));
    let price_axis_geometry: Rc<RefCell<Option<ChartGeometry>>> = Rc::new(RefCell::new(None));
    {
        let geometry = plot_geometry.clone();
        let strong = state.clone();
        ui.on_market_plot_geometry(move |x: f32, y: f32, w: f32, h: f32| {
            *geometry.borrow_mut() = Some((x, y, w, h));
            strong.borrow_mut().set_plot_width(w);
        });
    }
    {
        let geometry = price_axis_geometry.clone();
        ui.on_market_price_axis_geometry(move |x: f32, y: f32, w: f32, h: f32| {
            *geometry.borrow_mut() = Some((x, y, w, h));
        });
    }
    // Leading-edge frame-aligned coalescer backed by live AdaptiveRenderController,
    // FrameTelemetry, RAM pressure probe, and DirectionPrefetcher.
    let display_info = detect_display_info();
    let render_rt = Rc::new(RefCell::new(RenderRuntime::new(display_info.hz)));
    let repaint_timer = Rc::new(slint::Timer::default());
    let repaint_pending = Rc::new(std::cell::Cell::new(false));
    let _frame_timer_ms = detect_frame_timer_ms();
    let schedule_repaint: Rc<dyn Fn()> = {
        let timer = repaint_timer.clone();
        let pending = repaint_pending.clone();
        let state = state.clone();
        let weak = ui.as_weak();
        let rt = render_rt.clone();
        Rc::new(move || {
            if pending.replace(true) {
                return; // frame repaint already scheduled; do not reset/starve it
            }
            let state = state.clone();
            let weak = weak.clone();
            let pending_done = pending.clone();
            let rt_fire = rt.clone();
            let delay_ms = rt.borrow().timer_ms();
            timer.start(
                slint::TimerMode::SingleShot,
                std::time::Duration::from_millis(delay_ms),
                move || {
                    pending_done.set(false);
                    if let Some(ui) = weak.upgrade() {
                        let t0 = std::time::Instant::now();
                        let minimized = ui.window().is_minimized();
                        rt_fire.borrow_mut().controller.set_minimized(minimized);
                        if !minimized {
                            refresh_viewport(&ui, &state);
                            let elapsed_us = t0.elapsed().as_micros() as u64;
                            rt_fire.borrow_mut().observe_frame(elapsed_us);
                        }
                    }
                },
            );
        })
    };
    // Viewport-only overlay recompile: trailing 120 ms debounce so a pan/zoom
    // burst never floods the worker; the host coalesces to one in-flight
    // request. A vertical-only price drag never schedules this path — it does
    // not change the visible bar window the overlay is compiled for.
    let viewport_timer = std::rc::Rc::new(slint::Timer::default());
    let schedule_viewport: Rc<dyn Fn()> = {
        let timer = viewport_timer.clone();
        let state = state.clone();
        let dispatch = dispatch_viewport.clone();
        let rt = render_rt.clone();
        Rc::new(move || {
            let state = state.clone();
            let dispatch = dispatch.clone();
            let rt_vp = rt.clone();
            #[cfg(test)]
            chart_counters::note_dispatch();
            timer.start(
                slint::TimerMode::SingleShot,
                std::time::Duration::from_millis(120),
                move || {
                    let (first, count, first_f64, total_bars) = {
                        let st = state.borrow();
                        (
                            st.first.max(0.0).floor() as usize,
                            st.count.max(1),
                            st.first,
                            st.bars.len(),
                        )
                    };
                    // Direction-aware prefetch planning cancels stale ranges on reversal
                    // and coordinates cleanly with Problem 5 LoadOlderBars (no duplicate loader).
                    let _plan = rt_vp
                        .borrow_mut()
                        .prefetcher
                        .plan(first_f64, count, total_bars, 2000);
                    #[cfg(test)]
                    chart_counters::note_request();
                    dispatch(first, count);
                },
            );
        })
    };
    macro_rules! act {
        ($cb:ident, $wire:expr, $action:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let dispatch_ind = dispatch_indicator.clone();
            ui.$cb(move || {
                let Some(ui) = weak.upgrade() else { return };
                strong.borrow_mut().interact($wire, $action);
                flush_indicator_wires(&strong, &dispatch_ind);
                refresh(&ui, &strong);
            });
        }};
    }
    macro_rules! act_str {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let dispatch_ind = dispatch_indicator.clone();
            ui.$cb(move |text: slint::SharedString| {
                let Some(ui) = weak.upgrade() else { return };
                let (wire, action) = $make(text.to_string());
                strong.borrow_mut().interact(&wire, action);
                flush_indicator_wires(&strong, &dispatch_ind);
                refresh(&ui, &strong);
            });
        }};
    }
    // Indicator configuration mutations are durable: the row list/visibility
    // is user preference and must survive a close/reopen even if it happens
    // inside the debounce window.
    macro_rules! act_ind {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let dispatch_ind = dispatch_indicator.clone();
            let persist = persist.clone();
            ui.$cb(move |text: slint::SharedString| {
                let Some(ui) = weak.upgrade() else { return };
                let (wire, action) = $make(text.to_string());
                if strong.borrow_mut().interact(&wire, action) {
                    persist(&strong.borrow());
                }
                flush_indicator_wires(&strong, &dispatch_ind);
                refresh(&ui, &strong);
            });
        }};
    }
    macro_rules! act_bool {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$cb(move |open: bool| {
                let Some(ui) = weak.upgrade() else { return };
                let (wire, action) = $make(open);
                strong.borrow_mut().interact(&wire, action);
                refresh(&ui, &strong);
            });
        }};
    }
    // Viewport-tier variants: geometry lists only, list panels untouched.
    macro_rules! act_vp {
        ($cb:ident, $wire:expr, $action:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let schedule = schedule_layout.clone();
            let schedule_vp = schedule_viewport.clone();
            ui.$cb(move || {
                let Some(ui) = weak.upgrade() else { return };
                let (prev_first, prev_count, prev_manual) = {
                    let st = strong.borrow();
                    (st.first, st.count, st.price_manual)
                };
                strong.borrow_mut().interact($wire, $action);
                refresh_viewport(&ui, &strong);
                let (visible_changed, after) = {
                    let st = strong.borrow();
                    (
                        st.first != prev_first || st.count != prev_count,
                        (st.first, st.count, st.price_manual),
                    )
                };
                market::chart_trace(format!(
                    "input cb={} before=({prev_first},{prev_count},{prev_manual:?}) after={after:?} \
                     visible_changed={visible_changed}",
                    stringify!($cb)
                ));
                schedule(&strong.borrow());
                if visible_changed {
                    schedule_vp();
                }
            });
        }};
    }
    macro_rules! act_vp2 {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let schedule = schedule_layout.clone();
            let schedule_vp = schedule_viewport.clone();
            ui.$cb(move |a: f32, b: f32| {
                let Some(ui) = weak.upgrade() else { return };
                let (wire, action) = $make(a, b);
                let (prev_first, prev_count, prev_manual) = {
                    let st = strong.borrow();
                    (st.first, st.count, st.price_manual)
                };
                if strong.borrow_mut().interact(&wire, action) {
                    let st = strong.borrow();
                    if st.first != prev_first
                        || st.count != prev_count
                        || st.price_manual != prev_manual
                    {
                        // Price-only changes still paint now; only a changed
                        // bar window triggers the backend overlay recompile.
                        refresh_viewport(&ui, &strong);
                        schedule(&st);
                        if st.first != prev_first || st.count != prev_count {
                            schedule_vp();
                        }
                        market::chart_trace(format!(
                            "input cb={} a={a} b={b} before=({prev_first},{prev_count},{prev_manual:?}) \
                             after=({},{},{:?})",
                            stringify!($cb), st.first, st.count, st.price_manual
                        ));
                    }
                }
            });
        }};
    }
    // Coalesced wheel variant: state changes land immediately, the geometry
    // model replacement happens once per frame instead of once per notch.
    macro_rules! act_vp2_wheel {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let geometry = plot_geometry.clone();
            let schedule = schedule_layout.clone();
            let schedule_vp = schedule_viewport.clone();
            let schedule_repaint = schedule_repaint.clone();
            ui.$cb(move |passed_x: f32, b: f32| {
                // Slint/winit reuse the last CursorMoved position for wheel
                // events. Prefer the real OS cursor under the wheel, converted
                // through the reported plot geometry; fall back only when the
                // cursor is outside the plot (headless tests, off-window wheel).
                let fresh_x = weak
                    .upgrade()
                    .and_then(|ui| {
                        let cursor = cursor_in_window(&ui)?;
                        let bounds = geometry.borrow().clone()?;
                        geometry_fraction(cursor, bounds, false)
                    })
                    .unwrap_or(passed_x);
                let (wire, action) = $make(fresh_x, b);
                let (prev_first, prev_count) = {
                    let st = strong.borrow();
                    (st.first, st.count)
                };
                if strong.borrow_mut().interact(&wire, action) {
                    let st = strong.borrow();
                    if st.first != prev_first || st.count != prev_count {
                        schedule(&st);
                        schedule_vp();
                        schedule_repaint();
                        market::chart_trace(format!(
                            "input cb={} passed_x={passed_x} anchor_x={fresh_x} b={b} \
                             before=({prev_first},{prev_count}) after=({},{}) repaint=coalesced",
                            stringify!($cb),
                            st.first,
                            st.count
                        ));
                    }
                }
            });
        }};
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let schedule = schedule_layout.clone();
        ui.on_market_panel_toggle(move || {
            let Some(ui) = weak.upgrade() else { return };
            strong
                .borrow_mut()
                .interact("panel", market::MarketAction::PanelToggle);
            refresh(&ui, &strong);
            schedule(&strong.borrow());
        });
    }
    {
        // Geometry tier: the screen reports the live plot height; the domain
        // derives the height-aware price-label count from it
        // (`MarketState::set_plot_metrics`). Fires on layout settle and every
        // resize, so the price axis stays balanced as pixels change.
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_plot_metrics(move |height: f32| {
            let Some(ui) = weak.upgrade() else { return };
            strong.borrow_mut().set_plot_metrics(height);
            refresh_viewport(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        ui.on_market_sort_asc(move || {
            let Some(ui) = weak.upgrade() else { return };
            strong
                .borrow_mut()
                .interact("sort", market::MarketAction::SortAsc);
            if strong.borrow().download.open {
                let sync_wire = strong.borrow().download_watchlist_sync_wire();
                dispatch(sync_wire);
            }
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        ui.on_market_sort_desc(move || {
            let Some(ui) = weak.upgrade() else { return };
            strong
                .borrow_mut()
                .interact("sort", market::MarketAction::SortDesc);
            if strong.borrow().download.open {
                let sync_wire = strong.borrow().download_watchlist_sync_wire();
                dispatch(sync_wire);
            }
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_add_watchlist(move || {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("watchlist:add", market::MarketAction::AddWatchlist)
            {
                persist(&strong.borrow());
                if strong.borrow().download.open {
                    let sync_wire = strong.borrow().download_watchlist_sync_wire();
                    dispatch(sync_wire);
                }
            }
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_remove_watchlist(move || {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("watchlist:remove", market::MarketAction::RemoveWatchlist)
            {
                persist(&strong.borrow());
                if strong.borrow().download.open {
                    let sync_wire = strong.borrow().download_watchlist_sync_wire();
                    dispatch(sync_wire);
                }
            }
            refresh(&ui, &strong);
        });
    }
    act!(
        on_market_open_new_watchlist,
        "",
        market::MarketAction::OpenNewWatchlist
    );
    act!(
        on_market_cancel_new_watchlist,
        "",
        market::MarketAction::CancelNewWatchlist
    );
    act_str!(on_market_new_list_name_changed, |s| (
        String::new(),
        market::MarketAction::SetNewWatchlistName(s)
    ));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_create_watchlist(move |name: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::CreateWatchlist(name.to_string()))
            {
                persist(&strong.borrow());
                if strong.borrow().download.open {
                    let sync_wire = strong.borrow().download_watchlist_sync_wire();
                    dispatch(sync_wire);
                }
            }
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_toggle_pin_symbol(move |sym: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::TogglePinSymbol(sym.to_string()))
            {
                persist(&strong.borrow());
                if strong.borrow().download.open {
                    let sync_wire = strong.borrow().download_watchlist_sync_wire();
                    dispatch(sync_wire);
                }
            }
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_remove_watchlist_symbol(move |sym: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            if strong.borrow_mut().interact(
                "",
                market::MarketAction::RemoveSymbolFromWatchlist(sym.to_string()),
            ) {
                persist(&strong.borrow());
                if strong.borrow().download.open {
                    let sync_wire = strong.borrow().download_watchlist_sync_wire();
                    dispatch(sync_wire);
                }
            }
            refresh(&ui, &strong);
        });
    }
    act!(
        on_market_clear_watchlist_feedback,
        "",
        market::MarketAction::ClearWatchlistFeedback
    );
    act!(
        on_market_open_add_stocks,
        "",
        market::MarketAction::OpenAddStocks
    );
    act!(
        on_market_close_add_stocks,
        "",
        market::MarketAction::CloseAddStocks
    );
    act_str!(on_market_set_add_stocks_mode, |s| (
        String::new(),
        market::MarketAction::SetAddStocksMode(s)
    ));
    act_str!(on_market_set_add_stocks_target, |s| (
        String::new(),
        market::MarketAction::SetAddStocksTarget(s)
    ));
    act_bool!(on_market_set_add_stocks_creating_list, |b| (
        String::new(),
        market::MarketAction::SetAddStocksCreatingList(b)
    ));
    act_str!(on_market_set_add_stocks_new_list_name, |s| (
        String::new(),
        market::MarketAction::SetAddStocksNewListName(s)
    ));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let persist = persist.clone();
        ui.on_market_create_add_stocks_target(move |name: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            if strong.borrow_mut().interact(
                "",
                market::MarketAction::CreateAddStocksTarget(name.to_string()),
            ) {
                persist(&strong.borrow());
            }
            refresh(&ui, &strong);
        });
    }
    act_str!(on_market_set_add_stocks_search, |s| (
        String::new(),
        market::MarketAction::SetAddStocksSearch(s)
    ));
    act_str!(on_market_select_add_stocks_strategy, |s| (
        String::new(),
        market::MarketAction::SelectAddStocksStrategy(s)
    ));
    act_str!(on_market_toggle_add_stocks_symbol, |s| (
        String::new(),
        market::MarketAction::ToggleAddStocksSymbol(s)
    ));
    act!(
        on_market_toggle_add_stocks_select_all,
        "",
        market::MarketAction::ToggleAddStocksSelectAll
    );
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_commit_add_stocks(move || {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::CommitAddStocks)
            {
                persist(&strong.borrow());
                if strong.borrow().download.open {
                    let sync_wire = strong.borrow().download_watchlist_sync_wire();
                    dispatch(sync_wire);
                }
            }
            refresh(&ui, &strong);
        });
    }
    act_vp!(
        on_market_reset_view,
        "reset",
        market::MarketAction::ResetView
    );
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_hover_left(move || {
            let Some(ui) = weak.upgrade() else { return };
            strong
                .borrow_mut()
                .interact("", market::MarketAction::HoverLeft);
            refresh_hover(&ui, &strong);
        });
    }
    act_vp!(on_market_drag_end, "", market::MarketAction::DragEnd);
    act_vp!(
        on_market_price_drag_end,
        "",
        market::MarketAction::PriceDragEnd
    );
    act_vp!(on_market_price_reset, "", market::MarketAction::PriceReset);
    // Chart-settings picks from the INDICATORS popup CHART section (stable
    // row ids; labels are display-only and never matched). Geometry-affecting
    // picks refresh the viewport tier; pure visibility flags need no rebuild.
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let schedule = schedule_layout.clone();
        ui.on_market_chart_opt_picked(move |name: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            let name = name.to_string();
            let action = match name.as_str() {
                "scale" => market::MarketAction::CycleScaleMode,
                "cross" => market::MarketAction::ToggleCrosshair,
                _ => return,
            };
            strong
                .borrow_mut()
                .interact(&format!("chart-opt:{name}"), action);
            refresh_viewport(&ui, &strong);
            if name == "scale" {
                schedule(&strong.borrow());
            }
        });
    }
    act!(
        on_market_trade_prev,
        "trade:prev",
        market::MarketAction::TradePrev
    );
    act!(
        on_market_trade_next,
        "trade:next",
        market::MarketAction::TradeNext
    );
    act!(
        on_market_trade_open,
        "trade:open",
        market::MarketAction::TradeOpen
    );
    act_str!(on_market_filter_changed, |s| (
        String::new(),
        market::MarketAction::SetFilter(s)
    ));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        let persist = persist.clone();
        ui.on_market_select_watchlist(move |name: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            let name_str = name.to_string();
            if strong.borrow_mut().interact(
                &format!("watchlist:select:{name_str}"),
                market::MarketAction::SelectWatchlist(name_str),
            ) {
                persist(&strong.borrow());
            }
            if strong.borrow().download.open {
                let sync_wire = strong.borrow().download_watchlist_sync_wire();
                dispatch(sync_wire);
            }
            refresh(&ui, &strong);
        });
    }
    act_ind!(on_market_add_indicator, |s| (
        format!("indicator:add:{s}"),
        market::MarketAction::AddIndicator(s)
    ));
    act_ind!(on_market_toggle_indicator_visible, |s| (
        format!("indicator:vis:{s}"),
        market::MarketAction::ToggleIndicatorVisible(s)
    ));
    act_ind!(on_market_remove_indicator, |s| (
        format!("indicator:rm:{s}"),
        market::MarketAction::RemoveIndicator(s)
    ));
    act_str!(on_market_indicator_query, |s| (
        String::new(),
        market::MarketAction::IndicatorQuery(s)
    ));
    act_str!(on_market_indicator_category, |s| (
        String::new(),
        market::MarketAction::IndicatorCategory(s)
    ));
    act_bool!(on_market_indicator_popup, |open| (
        String::new(),
        market::MarketAction::IndicatorPopup(open)
    ));
    {
        // Pointer moves are the hottest path: crosshair scalars only, the
        // 4,800-node candle scene is never rebuilt for a hover.
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_hover_moved(move |x: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::HoverMoved(x, y))
            {
                refresh_hover(&ui, &strong);
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_hover_volume_moved(move |x: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::HoverVolumeMoved(x, y))
            {
                refresh_hover(&ui, &strong);
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_volume_resize(move |h: f32| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::ResizeVolumePane(h))
            {
                ui.set_market_volume_pane_height(strong.borrow().volume_pane_height());
            }
        });
    }
    {
        let strong = state.clone();
        let dispatch_ind = dispatch_indicator.clone();
        let persist = persist.clone();
        ui.on_market_volume_resize_end(move || {
            let h = strong.borrow().volume_pane_height();
            let wire = format!("indicator:params:Vol:{{\"pane_height\":{h}}}");
            if strong
                .borrow_mut()
                .interact(&wire, market::MarketAction::ResizeVolumePaneEnd)
            {
                persist(&strong.borrow());
                flush_indicator_wires(&strong, &dispatch_ind);
            }
        });
    }
    act_vp2_wheel!(on_market_wheel_zoom, |x, steps| (
        String::new(),
        market::MarketAction::WheelZoom(x, steps)
    ));
    act_vp2!(on_market_drag_start, |x, y| (
        String::new(),
        market::MarketAction::DragStart(x, y)
    ));
    macro_rules! act_vp2_drag {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let schedule = schedule_layout.clone();
            let schedule_vp = schedule_viewport.clone();
            let schedule_repaint = schedule_repaint.clone();
            ui.$cb(move |a: f32, b: f32| {
                let (wire, action) = $make(a, b);
                let (prev_first, prev_count, prev_manual) = {
                    let st = strong.borrow();
                    (st.first, st.count, st.price_manual)
                };
                if strong.borrow_mut().interact(&wire, action) {
                    let st = strong.borrow();
                    if st.first != prev_first
                        || st.count != prev_count
                        || st.price_manual != prev_manual
                    {
                        schedule(&st);
                        if st.first != prev_first || st.count != prev_count {
                            schedule_vp();
                        }
                        schedule_repaint();
                        market::chart_trace(format!(
                            "input cb={} a={a} b={b} before=({prev_first},{prev_count},{prev_manual:?}) \
                             after=({},{},{:?}) repaint=coalesced",
                            stringify!($cb), st.first, st.count, st.price_manual
                        ));
                    }
                }
            });
        }};
    }
    act_vp2_drag!(on_market_drag_move, |x, y| (
        String::new(),
        market::MarketAction::DragMove(x, y)
    ));
    // Symbol/timeframe go through the bridge (real bars), not just the
    // optimistic local apply — the snapshot overwrites consistently.
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch.clone();
        let persist = persist.clone();
        ui.on_market_symbol_selected(move |name: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            let timeframe = strong.borrow().timeframe.clone();
            // Old bars stay visible (real data, previous symbol) while the
            // worker loads; the snapshot swaps in atomically on arrival.
            // Full refresh (not viewport-only): the watchlist selection
            // highlight and the stale-series banner belong to the same click.
            strong.borrow_mut().interact(
                &format!("symbol:select:{name}"),
                market::MarketAction::SelectSymbol(name.to_string()),
            );
            strong.borrow_mut().ack_dispatched_nav();
            persist(&strong.borrow());
            apply_market_selection(&ui, &strong.borrow());
            fetch(Some(name.to_string()), Some(timeframe));
        });
    }
    // Arrow-key stepping runs the exact click selection flow above: the
    // domain picks the neighbor in the visible list (clamped), then the
    // same persist + full refresh + bridge fetch fire. Rapid taps stay
    // safe because every fetch is req-id multiplexed — only the newest
    // snapshot lands, stale responses are dropped in the bridge.
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch.clone();
        let persist = persist.clone();
        ui.on_market_symbol_prev(move || {
            let Some(ui) = weak.upgrade() else { return };
            let timeframe = strong.borrow().timeframe.clone();
            if strong
                .borrow_mut()
                .interact("symbol:prev", market::MarketAction::SelectPrevSymbol)
            {
                strong.borrow_mut().ack_dispatched_nav();
                persist(&strong.borrow());
                apply_market_selection(&ui, &strong.borrow());
                let name = strong.borrow().selected_symbol.clone();
                fetch(Some(name), Some(timeframe));
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch.clone();
        let persist = persist.clone();
        ui.on_market_symbol_next(move || {
            let Some(ui) = weak.upgrade() else { return };
            let timeframe = strong.borrow().timeframe.clone();
            if strong
                .borrow_mut()
                .interact("symbol:next", market::MarketAction::SelectNextSymbol)
            {
                strong.borrow_mut().ack_dispatched_nav();
                persist(&strong.borrow());
                apply_market_selection(&ui, &strong.borrow());
                let name = strong.borrow().selected_symbol.clone();
                fetch(Some(name), Some(timeframe));
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch.clone();
        let writer = writer.clone();
        ui.on_market_timeframe_picked(move |timeframe: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            let symbol = strong.borrow().selected_symbol.clone();
            strong.borrow_mut().interact(
                &format!("timeframe:select:{timeframe}"),
                market::MarketAction::SelectTimeframe(timeframe.to_string()),
            );
            strong.borrow_mut().ack_dispatched_nav();
            apply_market_selection(&ui, &strong.borrow());
            if let Some(valid) = ui_settings::UiSettings::validate_chart_timeframe(&timeframe) {
                let mut settings = writer.settings();
                settings.chart_timeframe = Some(valid);
                writer.store_async(settings);
            }
            fetch(Some(symbol), Some(timeframe.to_string()));
        });
    }
    {
        // No-op suppression: panning against the clamped edge changes
        // nothing — skip the scene rebuild entirely. Wheel pan is coalesced
        // like wheel zoom: state lands now, geometry repaint once per frame.
        let strong = state.clone();
        let schedule = schedule_layout.clone();
        let schedule_vp = schedule_viewport.clone();
        let schedule_repaint = schedule_repaint.clone();
        ui.on_market_wheel_pan(move |frac: f32| {
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::WheelPanX(frac))
            {
                schedule(&strong.borrow());
                schedule_vp();
                schedule_repaint();
            }
        });
    }
    {
        // Price-axis gestures change only the manual price range, never the
        // visible bar window. Paint immediately; no backend overlay recompile.
        let strong = state.clone();
        let weak = ui.as_weak();
        let geometry = price_axis_geometry.clone();
        ui.on_market_price_zoom(move |steps: f32, passed_y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            let fresh_y = cursor_in_window(&ui)
                .and_then(|cursor| geometry.borrow().clone().map(|g| (cursor, g)))
                .and_then(|(cursor, g)| geometry_fraction(cursor, g, true))
                .unwrap_or(passed_y);
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::PriceZoom(steps, fresh_y))
            {
                refresh_viewport(&ui, &strong);
                market::chart_trace(format!(
                    "price zoom passed_y={passed_y} anchor_y={fresh_y} steps={steps}"
                ));
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_price_drag(move |notches: f32, anchor: f32| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", market::MarketAction::PriceDrag(notches, anchor))
            {
                refresh_viewport(&ui, &strong);
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_settings_popup(move |open: bool, name: slint::SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            strong.borrow_mut().interact(
                "",
                market::MarketAction::SettingsPopup(open, name.to_string()),
            );
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_settings_edit(move |key: slint::SharedString, value: f32| {
            let Some(ui) = weak.upgrade() else { return };
            strong.borrow_mut().interact(
                "",
                market::MarketAction::SettingsEdit(key.to_string(), value as f64),
            );
            refresh(&ui, &strong);
        });
    }
    {
        // Manual decimal typing: update the Rust f64 buffer without rewriting
        // LineEdit.text on every keystroke so partial input ("0.", "2.55") stays smooth.
        let strong = state.clone();
        ui.on_market_settings_edit_text(
            move |key: slint::SharedString, text: slint::SharedString| {
                strong.borrow_mut().interact(
                    "",
                    market::MarketAction::SettingsEditText(key.to_string(), text.to_string()),
                );
            },
        );
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_settings_step(move |key: slint::SharedString, direction: i32| {
            let Some(ui) = weak.upgrade() else { return };
            strong.borrow_mut().interact(
                "",
                market::MarketAction::SettingsStep(key.to_string(), direction),
            );
            refresh(&ui, &strong);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch_ind = dispatch_indicator.clone();
        let persist = persist.clone();
        ui.on_market_settings_save(move || {
            let Some(ui) = weak.upgrade() else { return };
            let payload = strong.borrow().settings_payload();
            if let Some((name, json)) = payload {
                if strong.borrow_mut().interact(
                    &format!("indicator:params:{name}:{json}"),
                    market::MarketAction::ApplyIndicatorSettings(name, json),
                ) {
                    // Edited parameter values are already merged into the
                    // retained spec rows, so this save is complete now.
                    persist(&strong.borrow());
                }
                flush_indicator_wires(&strong, &dispatch_ind);
                refresh(&ui, &strong);
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch_ind = dispatch_indicator.clone();
        let persist = persist.clone();
        ui.on_market_settings_reset(move || {
            let name = strong.borrow().settings_name.clone();
            if name.is_empty() {
                return;
            }
            let Some(ui) = weak.upgrade() else { return };
            if strong.borrow_mut().interact(
                &format!("indicator:clear-params:{name}"),
                market::MarketAction::ResetIndicatorSettings(name),
            ) {
                // The action drops the retained overrides; persist defaults now
                // so a quick restart cannot resurrect the old inputs.
                persist(&strong.borrow());
            }
            flush_indicator_wires(&strong, &dispatch_ind);
            refresh(&ui, &strong);
        });
    }
    // Download console: optimistic local apply, then forward only the
    // backend-owned `dl:*` wires to the composition service.
    macro_rules! dl_act {
        ($cb:ident, $action:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let dispatch = dispatch_download.clone();
            ui.$cb(move || {
                let Some(ui) = weak.upgrade() else { return };
                strong.borrow_mut().interact_download($action);
                flush_download_wires(&strong, &dispatch);
                refresh(&ui, &strong);
            });
        }};
    }
    macro_rules! dl_str {
        ($cb:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            let dispatch = dispatch_download.clone();
            ui.$cb(move |v: slint::SharedString| {
                let Some(ui) = weak.upgrade() else { return };
                strong.borrow_mut().interact_download($make(v.to_string()));
                flush_download_wires(&strong, &dispatch);
                refresh(&ui, &strong);
            });
        }};
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        ui.on_market_dl_toggle(move || {
            let Some(ui) = weak.upgrade() else { return };
            let was_open = strong.borrow().download.open;
            strong
                .borrow_mut()
                .interact_download(mdownload::DownloadAction::Toggle);
            let now_open = strong.borrow().download.open;
            flush_download_wires(&strong, &dispatch);
            if !was_open && now_open {
                let sync_wire = strong.borrow().download_watchlist_sync_wire();
                dispatch(sync_wire);
                dispatch("dl:refresh".to_string());
            }
            refresh(&ui, &strong);
        });
    }
    dl_act!(
        on_market_dl_confirm_cancel_and_close,
        mdownload::DownloadAction::ConfirmCancelAndClose
    );
    dl_act!(
        on_market_dl_dismiss_close_confirm,
        mdownload::DownloadAction::DismissCloseConfirm
    );
    dl_str!(
        on_market_dl_select_watchlist,
        mdownload::DownloadAction::SelectWatchlist
    );
    dl_act!(
        on_market_dl_select_all,
        mdownload::DownloadAction::SelectAll
    );
    dl_act!(on_market_dl_clear_all, mdownload::DownloadAction::ClearAll);
    dl_act!(
        on_market_dl_select_filtered,
        mdownload::DownloadAction::SelectFiltered
    );
    dl_act!(
        on_market_dl_toggle_show_selected_only,
        mdownload::DownloadAction::ToggleShowSelectedOnly
    );
    dl_act!(
        on_market_dl_toggle_sort_alpha,
        mdownload::DownloadAction::ToggleSortAlpha
    );
    dl_act!(
        on_market_dl_toggle_focused,
        mdownload::DownloadAction::ToggleFocused
    );
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_market_dl_focus_move(move |delta: i32| {
            let Some(ui) = weak.upgrade() else { return };
            strong
                .borrow_mut()
                .interact_download(mdownload::DownloadAction::FocusMove(delta));
            refresh(&ui, &strong);
        });
    }
    dl_act!(on_market_dl_close_cal, mdownload::DownloadAction::CloseCal);
    dl_act!(
        on_market_dl_cal_prev,
        mdownload::DownloadAction::CalPrevMonth
    );
    dl_act!(
        on_market_dl_cal_prev_year,
        mdownload::DownloadAction::CalPrevYear
    );
    dl_act!(
        on_market_dl_cal_prev,
        mdownload::DownloadAction::CalPrevMonth
    );
    dl_act!(
        on_market_dl_cal_next,
        mdownload::DownloadAction::CalNextMonth
    );
    dl_act!(
        on_market_dl_cal_next_year,
        mdownload::DownloadAction::CalNextYear
    );
    dl_act!(on_market_dl_download, mdownload::DownloadAction::Download);
    dl_act!(on_market_dl_pause, mdownload::DownloadAction::Pause);
    dl_act!(on_market_dl_resume, mdownload::DownloadAction::Resume);
    dl_act!(on_market_dl_verify, mdownload::DownloadAction::Verify);
    dl_str!(
        on_market_dl_mode,
        mdownload::DownloadAction::SetDownloadMode
    );
    dl_str!(
        on_market_dl_stock_mode_picked,
        mdownload::DownloadAction::SetStockMode
    );
    dl_str!(
        on_market_dl_symbol_action,
        mdownload::DownloadAction::SymbolAction
    );
    dl_act!(
        on_market_dl_coverage,
        mdownload::DownloadAction::CheckCoverage
    );
    dl_act!(on_market_dl_cancel, mdownload::DownloadAction::Cancel);
    dl_act!(on_market_dl_retry, mdownload::DownloadAction::Retry);
    dl_act!(
        on_market_dl_view_coverage,
        mdownload::DownloadAction::ViewCoverage
    );
    dl_act!(
        on_market_dl_error_details,
        mdownload::DownloadAction::ToggleErrorDetails
    );
    dl_act!(
        on_market_dl_log_toggle,
        mdownload::DownloadAction::ToggleLog
    );
    dl_act!(
        on_market_dl_request_clear_log,
        mdownload::DownloadAction::RequestClearLog
    );
    dl_act!(
        on_market_dl_confirm_clear_log,
        mdownload::DownloadAction::ConfirmClearLog
    );
    dl_act!(
        on_market_dl_cancel_clear_log,
        mdownload::DownloadAction::CancelClearLog
    );
    dl_act!(on_market_dl_log_clear, mdownload::DownloadAction::ClearLog);
    dl_str!(on_market_dl_interval, mdownload::DownloadAction::Interval);
    dl_str!(
        on_market_dl_toggle_symbol,
        mdownload::DownloadAction::ToggleSymbol
    );
    dl_str!(
        on_market_dl_filter_changed,
        mdownload::DownloadAction::SetFilter
    );
    dl_str!(on_market_dl_open_cal, mdownload::DownloadAction::OpenCal);
    dl_str!(on_market_dl_quick, mdownload::DownloadAction::QuickRange);
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let dispatch = dispatch_download.clone();
        ui.on_market_dl_pick_day(move |d: i32| {
            let Some(ui) = weak.upgrade() else { return };
            strong
                .borrow_mut()
                .interact_download(mdownload::DownloadAction::PickDay(d));
            flush_download_wires(&strong, &dispatch);
            refresh(&ui, &strong);
        });
    }
}

/// Representative backend-fed connection workspace (FYERS selected, not
/// connected; Zerodha connected). Field shapes mirror the real venue
/// schemas — placeholders only, never values. Real wiring replaces this
/// with the manager snapshot.
pub fn demo_connection_workspace() -> BrokerWorkspace {
    let value = serde_json::json!({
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
        "configured": false,
        "can_login": false,
        "can_disconnect": false,
        "reason": "",
        "credential_fields": [
            {"key": "app_id", "label": "App ID",
             "placeholder": "Enter FYERS App ID",
             "secret": false, "required": true},
            {"key": "secret", "label": "Secret",
             "placeholder": "Enter FYERS Secret ID",
             "secret": true, "required": true},
            {"key": "client_id", "label": "Client ID",
             "placeholder": "Enter your Client ID",
             "secret": false, "required": false},
            {"key": "totp_secret", "label": "TOTP Secret",
             "placeholder": "Enter TOTP Secret",
             "secret": true, "required": false},
            {"key": "pin", "label": "PIN",
             "placeholder": "Enter 4-digit PIN",
             "secret": true, "required": false},
        ],
    });
    let mut workspace = BrokerWorkspace::from_json(&value);
    // Demo starts unconfigured: the CTA invites the one obvious action.
    workspace.configured = false;
    workspace
}

/// Switch the active screen (single shell state source).
pub fn select(ui: &AppWindow, screen: ShellScreen) {
    ui.set_active_screen(screen);
    ui.set_screen_title(screen_title(screen).into());
    ui.set_screen_pending(screen_pending(screen));
}

/// Register the navigation handler (call once per window).
pub fn wire(ui: &AppWindow) {
    let handle = ui.as_weak();
    ui.on_nav_selected(move |screen| {
        if let Some(ui) = handle.upgrade() {
            select(&ui, screen);
        }
    });
}

/// Navigation handler that also persists the last screen through the debounced
/// settings writer (reopening the app returns to the same surface).
pub fn wire_with_settings(ui: &AppWindow, writer: ui_settings::SettingsWriter) {
    wire_with_settings_and_hook(ui, writer, |_| {});
}

/// Navigation handler with settings persistence plus an optional hook invoked
/// whenever the user switches to a top-level screen (used to refresh live
/// slices such as `PORTFOLIO` without polling).
pub fn wire_with_settings_and_hook(
    ui: &AppWindow,
    writer: ui_settings::SettingsWriter,
    on_screen: impl Fn(ShellScreen) + 'static,
) {
    let handle = ui.as_weak();
    ui.on_nav_selected(move |screen| {
        if let Some(ui) = handle.upgrade() {
            select(&ui, screen);
            let mut settings = writer.settings();
            let chart = settings
                .market_chart
                .get_or_insert_with(ui_settings::MarketChartSettings::default);
            chart.last_screen = Some(screen_name(screen).to_string());
            writer.store(settings);
            on_screen(screen);
        }
    });
}

/// Bind the chart viewport zoom state to the UI properties.
pub fn apply_zoom(ui: &AppWindow, zoom: &ChartViewportZoom) {
    ui.set_chart_zoom_level(zoom.level() as f32);
    ui.set_chart_zoom_label(zoom.label().into());
}

/// Register the Reset Zoom action (call once per window). The user action
/// arrives from Slint; viewport state resets centrally in Rust.
pub fn wire_zoom(ui: &AppWindow, zoom: Rc<RefCell<ChartViewportZoom>>) {
    let handle = ui.as_weak();
    ui.on_reset_zoom(move || {
        zoom.borrow_mut().reset();
        if let Some(ui) = handle.upgrade() {
            apply_zoom(&ui, &zoom.borrow());
        }
    });
}

/// Project the Strategy Lab view-model onto the Slint screen. Every rendered
/// value comes from `LabState` (selection, mode, results) — the screen never
/// infers state, so a selected strategy can never coexist with a
/// "no strategy" workspace.
/// Ranking-band-only sync for the scroll path (`spec §8`).
///
/// A scroll notch moves the virtual window and nothing else: the library,
/// KPIs, presets, equity curve and inspector cannot change under a scroll,
/// so pushing their models per notch is pure Slint churn (re-instantiated
/// rows + full relayout on every wheel tick — the ranking lag). The window
/// prop refreshes every notch by design (scroll-px/thumb move); the row
/// model keeps the signature guard, so a within-band scroll repaints
/// without rebuilding a single row element.
///
/// Clone-based (`&LabView`): a full band is ~40 rows x 9 cells, i.e.
/// microseconds next to a frame — and one implementation serves both the
/// full sync below and the scroll fast path, so they cannot drift apart.
fn push_lab_rank_band(ui: &AppWindow, view: &lab::LabView) {
    // Signature of the band the UI currently shows — captured BEFORE the window
    // prop is overwritten, so the model-push guard below compares against what
    // is really on screen. Both halves are compared: hi alone collides.
    let rendered = {
        let w = ui.get_lab_rank_window();
        (w.signature_hi, w.signature_lo)
    };
    ui.set_lab_rank_window(RankWindow {
        total: view.rank_window.total,
        first: view.rank_window.first,
        count: view.rank_window.count,
        row_h: view.rank_window.row_h as f32,
        viewport_h: view.rank_window.viewport_h as f32,
        scroll_px: view.rank_window.scroll_px as f32,
        max_scroll_px: view.rank_window.max_scroll_px as f32,
        thumb_h: view.rank_window.thumb_h as f32,
        thumb_y: view.rank_window.thumb_y as f32,
        scrollable: view.rank_window.scrollable,
        signature_hi: view.rank_window.signature.0,
        signature_lo: view.rank_window.signature.1,
        overscan: view.rank_window.overscan,
    });
    // Zero full-table re-render (`spec §3`): the ranking band is a virtual
    // window, and an unrelated state change (a KPI, a code edit, a hover) must
    // not rebuild its model. The Rust side signs the band; an equal signature
    // means the rows on screen are already correct.
    if rendered != view.rank_window.signature {
        ui.set_lab_ranking(
            Rc::new(slint::VecModel::from(
                view.ranking
                    .iter()
                    .enumerate()
                    .map(|(i, r)| {
                        let ext = view.ranking_ext.get(i);
                        LabRankRow {
                            rank: r.rank.clone().into(),
                            symbol: r.symbol.clone().into(),
                            pnl: r.pnl.clone().into(),
                            ret: r.ret.clone().into(),
                            wl: ext.map(|e| e.wl.clone()).unwrap_or_default().into(),
                            trades: r.trades.clone().into(),
                            win: r.win.clone().into(),
                            pf: r.pf.clone().into(),
                            exp: ext.map(|e| e.exp.clone()).unwrap_or_default().into(),
                            exp_tone: ext.map(|e| e.exp_tone).unwrap_or(0),
                            dd: r.dd.clone().into(),
                            sharpe: r.sharpe.clone().into(),
                            max_ls: ext.map(|e| e.max_ls.clone()).unwrap_or_default().into(),
                            tested_days: ext
                                .map(|e| e.tested_days.clone())
                                .unwrap_or_default()
                                .into(),
                            pnl_tone: r.pnl_tone.cell(),
                            pf_tone: r.pf_tone.cell(),
                            unranked: r.unranked,
                        }
                    })
                    .collect::<Vec<_>>(),
            ))
            .into(),
        );
    }
}

/// Trade-band-only sync for the blotter scroll path (same contract as the
/// ranking band above: window prop always, row model only on signature
/// change).
fn push_lab_trade_band(ui: &AppWindow, view: &lab::LabView) {
    // Signature of the trade band the UI currently shows — captured BEFORE the
    // window prop is overwritten, so the guard below compares against the truth.
    let rendered = {
        let w = ui.get_lab_trade_window();
        (w.signature_hi, w.signature_lo)
    };
    ui.set_lab_trade_window(RankWindow {
        total: view.trade_window.total,
        first: view.trade_window.first,
        count: view.trade_window.count,
        row_h: view.trade_window.row_h as f32,
        viewport_h: view.trade_window.viewport_h as f32,
        scroll_px: view.trade_window.scroll_px as f32,
        max_scroll_px: view.trade_window.max_scroll_px as f32,
        thumb_h: view.trade_window.thumb_h as f32,
        thumb_y: view.trade_window.thumb_y as f32,
        scrollable: view.trade_window.scrollable,
        signature_hi: view.trade_window.signature.0,
        signature_lo: view.trade_window.signature.1,
        overscan: view.trade_window.overscan,
    });
    // Zero full-table re-render for the blotter (`spec §3`): same signature
    // guard as the ranking grid, so a KPI change or a code edit never rebuilds
    // the trade model.
    if rendered != view.trade_window.signature {
        ui.set_lab_trades(
            Rc::new(slint::VecModel::from(
                view.trades
                    .iter()
                    .map(|t| LabTradeRow {
                        no: t.no.clone().into(),
                        abs_index: t.abs_index,
                        symbol: t.symbol.clone().into(),
                        side: t.side.clone().into(),
                        entry: t.entry.clone().into(),
                        entry_px: t.entry_px.clone().into(),
                        exit: t.exit.clone().into(),
                        exit_px: t.exit_px.clone().into(),
                        pnl: t.pnl.clone().into(),
                        r: t.r.clone().into(),
                        bars: t.bars.clone().into(),
                        reason: t.reason.clone().into(),
                        pnl_tone: t.pnl_tone.cell(),
                        selected: t.selected,
                    })
                    .collect::<Vec<_>>(),
            ))
            .into(),
        );
    }
}

/// Scroll-only entry points: project (sub-millisecond) plus the one band
/// that moved. Everything else on screen is untouched by construction.
pub fn apply_lab_rank_scroll(ui: &AppWindow, state: &LabState) {
    let view = lab::project(state);
    push_lab_rank_band(ui, &view);
}

pub fn apply_lab_trade_scroll(ui: &AppWindow, state: &LabState) {
    let view = lab::project(state);
    push_lab_trade_band(ui, &view);
}

fn to_slint_stock_inspector(s: &lab::StockInspectorView) -> LabStockInspector {
    LabStockInspector {
        open: s.open,
        symbol: s.symbol.clone().into(),
        strategy_name: s.strategy_name.clone().into(),
        direction: s.direction.clone().into(),
        direction_is_long: s.direction_is_long,
        profit: s.profit.clone().into(),
        loss: s.loss.clone().into(),
        wl: s.wl.clone().into(),
        win_pct: s.win_pct.clone().into(),
        pf: s.pf.clone().into(),
        pf_tone: s.pf_tone,
        exp: s.exp.clone().into(),
        exp_tone: s.exp_tone,
        curr_ls: s.curr_ls.clone().into(),
        max_ls: s.max_ls.clone().into(),
        max_ls_tone: s.max_ls_tone,
        meta_line: s.meta_line.clone().into(),
        total_tested_days: s.total_tested_days.clone().into(),
        equity_title: s.equity_title.clone().into(),
        equity_path: s.equity_path.clone().into(),
        equity_fill_path: s.equity_fill_path.clone().into(),
        equity_positive: s.equity_positive,
        has_equity: s.has_equity,
    }
}

fn to_slint_forensic(f: &vayren_domain::TradeForensicView) -> LabTradeForensic {
    LabTradeForensic {
        open: f.open,
        loading: f.loading,
        has_bars: f.has_bars,
        empty_message: f.empty_message.clone().into(),
        symbol: f.symbol.clone().into(),
        trade_id: f.trade_id.clone().into(),
        side: f.side.clone().into(),
        is_long: f.is_long,
        is_win: f.is_win,
        pnl_text: f.pnl_text.clone().into(),
        context_line: f.context_line.clone().into(),
        display_index: f.display_index,
        filtered_total: f.filtered_total,
        prev_abs_index: f.prev_abs_index,
        next_abs_index: f.next_abs_index,
        has_prev: f.has_prev,
        has_next: f.has_next,
        mfe_pill: f.mfe_pill.clone().into(),
        mae_pill: f.mae_pill.clone().into(),
        sl_badge: f.sl_badge.clone().into(),
        has_mfe_mae: f.has_mfe_mae,
        mfe_bar_idx: f.mfe_bar_idx,
        mfe_price: f.mfe_price,
        mfe_tag: f.mfe_tag.clone().into(),
        mfe_y_offset: f.mfe_y_offset,
        mae_bar_idx: f.mae_bar_idx,
        mae_price: f.mae_price,
        mae_tag: f.mae_tag.clone().into(),
        mae_y_offset: f.mae_y_offset,
        entry_bar_idx: f.entry_bar_idx,
        exit_bar_idx: f.exit_bar_idx,
        entry_px: f.entry_px,
        exit_px: f.exit_px,
        entry_label: f.entry_label.clone().into(),
        exit_label: f.exit_label.clone().into(),
        entry_y_offset: f.entry_y_offset,
        exit_y_offset: f.exit_y_offset,
        qty: f.qty,
        has_qty: f.has_qty,
        risk_per_unit: f.risk_per_unit,
        has_risk: f.has_risk,
        price_min: f.price_min,
        price_max: f.price_max,
        vol_max: f.vol_max,
        vol_mid_label: f.vol_mid_label.clone().into(),
        vol_top_label: f.vol_top_label.clone().into(),
        candles: Rc::new(slint::VecModel::from(
            f.candles
                .iter()
                .map(|c| LabForensicCandle {
                    index: c.index,
                    ts: c.ts.clone().into(),
                    time_label: c.time_label.clone().into(),
                    is_date_boundary: c.is_date_boundary,
                    open: c.open,
                    high: c.high,
                    low: c.low,
                    close: c.close,
                    volume: c.volume,
                    o_str: c.o_str.clone().into(),
                    h_str: c.h_str.clone().into(),
                    l_str: c.l_str.clone().into(),
                    c_str: c.c_str.clone().into(),
                    v_str: c.v_str.clone().into(),
                    bullish: c.bullish,
                    in_trade: c.in_trade,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        levels: Rc::new(slint::VecModel::from(
            f.levels
                .iter()
                .map(|lv| LabForensicLevel {
                    label: lv.label.clone().into(),
                    price_label: lv.price_label.clone().into(),
                    price: lv.price,
                    role: lv.role.clone().into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        plot_segments: Rc::new(slint::VecModel::from(
            f.plot_segments
                .iter()
                .map(|s| LabForensicSeg {
                    x1: s.x1,
                    y1: s.y1,
                    x2: s.x2,
                    y2: s.y2,
                    color: s.color,
                    wide: s.wide,
                    thin: s.thin,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        markers: Rc::new(slint::VecModel::from(
            f.markers
                .iter()
                .map(|m| LabForensicMarker {
                    x: m.x,
                    y: m.y,
                    kind: m.kind,
                    color: m.color,
                    label: m.label.clone().into(),
                    pill: m.pill,
                    pill_solid: m.pill_solid,
                    tip: m.tip,
                    pill_w: m.pill_w,
                    trade_label: m.trade_label,
                    label_verb: m.label_verb.clone().into(),
                    label_price: m.label_price.clone().into(),
                    label_pnl: m.label_pnl.clone().into(),
                    pnl_tone: m.pnl_tone,
                    label_off: m.label_off,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        ray_levels: Rc::new(slint::VecModel::from(
            f.ray_levels
                .iter()
                .map(|r| LabForensicRayLevel {
                    pos: r.pos,
                    label: r.label.clone().into(),
                    color: r.color,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    }
}

pub fn apply_lab(ui: &AppWindow, state: &LabState) {
    let view = lab::project(state);
    // Bands first: the helpers borrow `view`, and the header below moves
    // most of its fields — a borrow after any move would not compile.
    // Slint applies every set in the same frame, so order is invisible.
    push_lab_rank_band(ui, &view);
    push_lab_trade_band(ui, &view);
    ui.set_lab(LabHeader {
        has_strategy: view.has_strategy,
        name: view.name.into(),
        description: view.description.into(),
        tags: view.tags.into(),
        version: view.version.into(),
        modified: view.modified.into(),
        last_backtest: view.last_backtest.into(),
        state_label: view.state_label.into(),
        state_tone: view.state_tone,
        mode: view.mode,
        outdated: view.outdated,
        run_enabled: view.run_enabled,
        run_hint: view.run_hint.into(),
        universe: view.universe.into(),
        timeframe: view.timeframe.into(),
        dates: view.dates.into(),
        capital: view.capital.into(),
        show_results: view.show_results,
        tab: view.tab as i32,
        summary_line: view.summary_line.into(),
        empty_reason: view.empty_reason.into(),
        equity_caption: view.equity_caption.into(),
        equity_path: view.equity_path.into(),
        drawdown_caption: view.drawdown_caption.into(),
        ranking_count: view.ranking_count.into(),
        run_stop: view.run_stop,
        verdict_label: view.verdict_label.into(),
        verdict_note: view.verdict_note.into(),
        verdict_tone: view.verdict_tone,
        progress_label: view.progress_label.into(),
        run_label: view.run_label.into(),
        code: view.code.into(),
        dirty: view.dirty,
        cfg_universe_csv: view.cfg_universe_csv.into(),
        timeframe_index: view.timeframe_index,
        cfg_dates_start: view.cfg_dates_start.into(),
        cfg_dates_end: view.cfg_dates_end.into(),
        cfg_capital: view.cfg_capital.into(),
        config_error: view.config_error.into(),
        rank_search: view.rank_search.into(),
        rank_desc: view.rank_desc,
        rankby_current: view.rankby_current,
        trade_symbol: view.trade_symbol.into(),
        trade_filters_active: view.trade_filters_active,
        selected_trade: view.selected_trade,
        compare_side: view.compare_side,
        is_compare: view.is_compare,
        detail_symbol: view
            .detail
            .as_ref()
            .map(|d| d.symbol.clone().into())
            .unwrap_or_default(),
        detail_title: view
            .detail
            .as_ref()
            .map(|d| d.title.clone().into())
            .unwrap_or_default(),
        detail_stats: view
            .detail
            .as_ref()
            .map(|d| d.stats.clone().into())
            .unwrap_or_default(),
        detail_caption: view
            .detail
            .as_ref()
            .map(|d| d.caption.clone().into())
            .unwrap_or_default(),
        cmp_verdict: view.compare.banner_verdict.into(),
        cmp_reason: view.compare.banner_reason.into(),
        cmp_tone: view.compare.banner_tone,
        cmp_trade_summary: view.compare.trade_summary.into(),
        cmp_stale: view.compare.stale_notice.into(),
        cmp_scope: view.compare.board_scope.into(),
        cmp_leader: view.compare.board_leader.into(),
        cmp_has_sides: view.compare.has_sides,
        sym_open: view.sym_open,
        sym_search: view.sym_search.into(),
        sym_button_line: view.sym_button_line.into(),
        sym_count_line: view.sym_count_line.into(),
        sym_selected_line: view.sym_selected_line.into(),
        sym_apply_label: view.sym_apply_label.into(),
        sym_source_mode: view.sym_source_mode,
        sym_source_strategy: view.sym_source_strategy.into(),
        sym_source_configured_count: view.sym_source_configured_count,
        sym_strategy_search: view.sym_strategy_search.into(),
        universe_chips: std::rc::Rc::new(slint::VecModel::from(
            view.universe_chips
                .iter()
                .map(|s| slint::SharedString::from(s.as_str()))
                .collect::<Vec<_>>(),
        ))
        .into(),
        saved_universe_chips: std::rc::Rc::new(slint::VecModel::from(
            view.saved_universe_chips
                .iter()
                .map(|s| slint::SharedString::from(s.as_str()))
                .collect::<Vec<_>>(),
        ))
        .into(),
        universe_count_line: view.universe_count_line.clone().into(),
        universe_state: view.universe_state.clone().into(),
        universe_error: view.universe_error.clone().into(),
        universe_exchange: view.universe_exchange.clone().into(),
        // Trade blotter: honest counters, filter/sort state and the ONE
        // selected trade's facts (`spec §2/§27`).
        trade_summary: view.trade_summary.into(),
        trade_needle: view.trade_needle.clone().into(),
        trade_side_filter: view.trade_side_filter,
        trade_result_filter: view.trade_result_filter,
        trade_sort: view.trade_sort,
        trade_sort_desc: view.trade_sort_desc,
        trade_sort_labels: Rc::new(slint::VecModel::from(
            view.trade_sort_labels
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
        trade_symbols: Rc::new(slint::VecModel::from(
            view.trade_symbols
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
        trade_total: view.trade_total,
        trade_detail_symbol: view.trade_detail.symbol.into(),
        trade_detail_side: view.trade_detail.side.into(),
        trade_detail_metrics: Rc::new(slint::VecModel::from(
            view.trade_detail
                .metrics
                .into_iter()
                .map(|m| LabTradeMetric {
                    label: m.label.into(),
                    value: m.value.into(),
                    tone: m.tone,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        run_id: view.run_id.into(),
        run_ts: view.run_ts.into(),
        cfg_hash: view.cfg_hash.into(),
        result_pnl: view.result_pnl.into(),
        result_return: view.result_return.into(),
        result_pnl_tone: view.result_pnl_tone,
        ending_capital: view.ending_capital.into(),
        run_capital_label: view.run_capital_label.into(),
        max_drawdown: view.max_drawdown.into(),
        max_drawdown_tone: view.max_drawdown_tone,
        equity_y_max: view.equity_y_max_label.into(),
        equity_y_min: view.equity_y_min_label.into(),
        drawdown_y_max: view.drawdown_y_max_label.into(),
        drawdown_y_min: view.drawdown_y_min_label.into(),
        code_dirty: view.code_dirty,
        editor_status: view.editor_status,
        editor_status_label: view.editor_status_label.into(),
        result_exec_line: view.result_exec_line.into(),
        stale_exec_line: view.stale_exec_line.into(),
        stale_cur_line: view.stale_cur_line.into(),
        range_line: view.range_line.into(),
        diag_show: view.diag_show,
        diag_title: view.diag_title.into(),
        diag_detail: view.diag_detail.into(),
        diag_stale: view.diag_stale,
        risk_gate_show: view.risk_gate_show,
        risk_gate_text: view.risk_gate_text.into(),
        lens: view.lens,
        strategy_count_line: view.strategy_count_line.into(),
        editing_hint: view.editing_hint.into(),
        studio_ref_pf: view.studio_ref_pf.into(),
        studio_source: view.studio_source.into(),
        equity_select: view.equity_select,
        dates_human: view.dates_human.into(),
        dates_error: view.dates_error.into(),
        today_days: view.today_days,
        dates_start_days: view.dates_start_days,
        dates_end_days: view.dates_end_days,
        date_bounds_hint: view.date_bounds_hint.into(),
        // §02 CONFIGURE — the three-row structured config card.
        tf_short_idx: view.tf_short_idx,
        range_preset_idx: view.range_preset_idx,
        range_from_human: view.range_from_human.into(),
        range_to_human: view.range_to_human.into(),
        range_to_live: view.range_to_live,
        range_span_line: view.range_span_line.into(),
        timeframe_label: view.timeframe_label.into(),
        capital_label: view.capital_label.into(),
        capital_ok: view.capital_ok,
        chips_more_line: view.chips_more_line.into(),
        cfg_checks: Rc::new(slint::VecModel::from(
            view.cfg_checks
                .into_iter()
                .map(|c| LabCheckData {
                    label: c.label.into(),
                    kind: c.kind,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        cov_pct: view.coverage.pct,
        cov_note: view.coverage.note.into(),
        cov_kind: view.coverage.kind,
        cov_on: view.coverage.on,
        cov_caption: view.cov_caption.into(),
        // Live run progress — formatted in Rust from the measured events.
        prog_active: view.prog_active,
        prog_headline: view.prog_headline.into(),
        prog_counts: view.prog_counts.into(),
        prog_current: view.prog_current.into(),
        prog_stage: view.prog_stage.into(),
        prog_stage_pct: view.prog_stage_pct,
        prog_elapsed: view.prog_elapsed.into(),
        prog_eta: view.prog_eta.into(),
        prog_speed: view.prog_speed.into(),
        prog_throughput: view.prog_throughput.into(),
        prog_failed_line: view.prog_failed_line.into(),
        prog_pct: view.prog_pct,
        prog_cancelled: view.prog_cancelled,
        prog_long: view.prog_long,
        prog_watchdog: view.prog_watchdog.into(),
        forensic: to_slint_forensic(&view.forensic),
        stock_unit: view.stock_unit,
        stock_inspector: to_slint_stock_inspector(&view.stock_inspector),
    });
    ui.set_lab_date_presets(
        Rc::new(slint::VecModel::from(
            view.date_presets
                .into_iter()
                .map(|p| LabPreset {
                    label: p.label.into(),
                    start_days: p.start_days,
                    end_days: p.end_days,
                    enabled: p.enabled,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    // §02 segmented rows: only labels cross into the screen — a preset click
    // reports its INDEX and Rust resolves the real range, so the two hosts can
    // never disagree about what a cell means.
    ui.set_lab_range_preset_labels(
        Rc::new(slint::VecModel::from(
            view.range_presets
                .into_iter()
                .map(|p| slint::SharedString::from(p.label))
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_library(
        Rc::new(slint::VecModel::from(
            view.library
                .into_iter()
                .map(|r| LabLibraryRow {
                    real_index: r.real_index,
                    name: r.name.into(),
                    description: r.description.into(),
                    state_label: r.state_label.into(),
                    favorite: r.favorite,
                    selected: r.selected,
                    stock_count: r.stock_count,
                    stock_source: r.stock_source.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_sym_strategy_options(
        Rc::new(slint::VecModel::from(
            view.sym_strategy_options
                .into_iter()
                .map(|r| LabLibraryRow {
                    real_index: r.real_index,
                    name: r.name.into(),
                    description: r.description.into(),
                    state_label: r.state_label.into(),
                    favorite: r.favorite,
                    selected: r.selected,
                    stock_count: r.stock_count,
                    stock_source: r.stock_source.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_kpis(
        Rc::new(slint::VecModel::from(
            view.kpis
                .into_iter()
                .map(|k| LabKpi {
                    label: k.label.into(),
                    value: k.value.into(),
                    tone: k.tone,
                    emphasized: k.emphasized,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    // Domain points are ALREADY normalized 0..1 and every Slint chart
    // plots them normalized. (This used to scale x1000/y300 for a fixed
    // chart box no consumer uses — series rendered ~1e6px off-plot,
    // i.e. the empty-chart defect.) Downsampling stays presentation-only
    // and always keeps the global min/max-Y indices (extrema survive).
    let to_points = |series: &Vec<(f32, f32)>| -> Vec<LabPoint> {
        let finite: Vec<(f32, f32)> = series
            .iter()
            .copied()
            .filter(|(x, y)| x.is_finite() && y.is_finite())
            .collect();
        let max_points = 300usize;
        if finite.len() <= max_points {
            return finite.into_iter().map(|(x, y)| LabPoint { x, y }).collect();
        }
        let n = finite.len();
        let step = (n - 1) as f32 / (max_points - 1) as f32;
        let mut idx: Vec<usize> = (0..max_points)
            .map(|i| ((i as f32 * step).round() as usize).min(n - 1))
            .collect();
        for pick in [
            finite
                .iter()
                .enumerate()
                .min_by(|a, b| {
                    a.1 .1
                        .partial_cmp(&b.1 .1)
                        .unwrap_or(std::cmp::Ordering::Equal)
                })
                .map(|(i, _)| i),
            finite
                .iter()
                .enumerate()
                .max_by(|a, b| {
                    a.1 .1
                        .partial_cmp(&b.1 .1)
                        .unwrap_or(std::cmp::Ordering::Equal)
                })
                .map(|(i, _)| i),
        ]
        .into_iter()
        .flatten()
        {
            if !idx.contains(&pick) {
                idx.push(pick);
            }
        }
        idx.sort_unstable();
        idx.into_iter()
            .map(|i| LabPoint {
                x: finite[i].0,
                y: finite[i].1,
            })
            .collect()
    };
    ui.set_lab_equity(Rc::new(slint::VecModel::from(to_points(&view.equity))).into());
    ui.set_lab_drawdown(Rc::new(slint::VecModel::from(to_points(&view.drawdown))).into());
    ui.set_lab_params(
        Rc::new(slint::VecModel::from(
            view.params
                .into_iter()
                .map(|p| LabParam {
                    key: p.key.into(),
                    label: p.label.into(),
                    value: p.value.into(),
                    minimum: p.minimum.into(),
                    maximum: p.maximum.into(),
                    decimals: p.decimals,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let strings = |items: Vec<String>| {
        Rc::new(slint::VecModel::from(
            items
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
    };
    ui.set_lab_timeframes(strings(view.timeframes).into());
    ui.set_lab_tf_short(strings(view.tf_short).into());
    ui.set_lab_rankby_labels(strings(view.rankby_labels).into());
    ui.set_lab_rank_heads(strings(view.rank_heads).into());
    ui.set_lab_trade_heads(strings(view.trade_heads).into());
    let detail = view.detail.unwrap_or_default();
    ui.set_lab_detail_metrics(
        Rc::new(slint::VecModel::from(
            detail
                .metrics
                .into_iter()
                .map(|m| LabDetailMetric {
                    label: m.label.into(),
                    value: m.value.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_detail_equity(Rc::new(slint::VecModel::from(to_points(&detail.equity))).into());
    ui.set_lab_board_labels(
        strings(view.compare.board.iter().map(|r| r.label.clone()).collect()).into(),
    );
    ui.set_lab_board_columns(strings(view.compare.board_symbols.clone()).into());
    ui.set_lab_board_trades(strings(view.compare.board_trades.clone()).into());
    ui.set_lab_board_cols(view.compare.board_symbols.len().max(1) as i32);
    ui.set_lab_board_cells(
        Rc::new(slint::VecModel::from(
            view.compare
                .board
                .iter()
                .flat_map(|r| r.cells.iter())
                .map(|c| LabBoardCell {
                    symbol: c.symbol.clone().into(),
                    text: c.text.clone().into(),
                    best: c.best,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_matrix(
        Rc::new(slint::VecModel::from(
            view.compare
                .matrix
                .into_iter()
                .map(|m| LabMatrixRow {
                    key: m.key.into(),
                    buy: m.buy.into(),
                    sell: m.sell.into(),
                    winner: m.winner,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let rank_row = |r: lab::RankRow| LabRankRow {
        rank: r.rank.into(),
        symbol: r.symbol.into(),
        pnl: r.pnl.into(),
        ret: r.ret.into(),
        wl: slint::SharedString::default(),
        trades: r.trades.into(),
        win: r.win.into(),
        pf: r.pf.into(),
        exp: slint::SharedString::default(),
        exp_tone: 0,
        dd: r.dd.into(),
        sharpe: r.sharpe.into(),
        max_ls: slint::SharedString::default(),
        tested_days: slint::SharedString::default(),
        pnl_tone: r.pnl_tone.cell(),
        pf_tone: r.pf_tone.cell(),
        unranked: r.unranked,
    };
    ui.set_lab_compare_ranking(
        Rc::new(slint::VecModel::from(
            view.compare
                .ranking
                .into_iter()
                .map(rank_row)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_equity_buy(
        Rc::new(slint::VecModel::from(to_points(&view.compare.equity_buy))).into(),
    );
    ui.set_lab_equity_sell(
        Rc::new(slint::VecModel::from(to_points(&view.compare.equity_sell))).into(),
    );
    ui.set_lab_drawdown_buy(
        Rc::new(slint::VecModel::from(to_points(&view.compare.drawdown_buy))).into(),
    );
    ui.set_lab_drawdown_sell(
        Rc::new(slint::VecModel::from(to_points(
            &view.compare.drawdown_sell,
        )))
        .into(),
    );
    ui.set_lab_sym_visible(
        Rc::new(slint::VecModel::from(
            view.sym_visible
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_sym_visible_on(Rc::new(slint::VecModel::from(view.sym_visible_on)).into());
    ui.set_lab_sym_visible_exchange(
        Rc::new(slint::VecModel::from(
            view.sym_visible_exchange
                .iter()
                .map(|s| slint::SharedString::from(s.as_str()))
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_universe_chips(
        Rc::new(slint::VecModel::from(
            view.universe_chips
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_lab_filter_active(filter_kind(state.filter));
}

/// Lightweight progress update for the Strategy Lab: updates scalar properties
/// on LabHeader without allocating or resetting the 12+ Slint VecModels.
pub fn apply_lab_progress(ui: &AppWindow, state: &LabState) {
    let mut header = ui.get_lab();
    let view = lab::project(state);
    header.state_label = view.state_label.into();
    header.state_tone = view.state_tone;
    header.prog_active = view.prog_active;
    header.prog_headline = view.prog_headline.into();
    header.prog_counts = view.prog_counts.into();
    header.prog_current = view.prog_current.into();
    header.prog_stage = view.prog_stage.into();
    header.prog_stage_pct = view.prog_stage_pct;
    header.prog_elapsed = view.prog_elapsed.into();
    header.prog_eta = view.prog_eta.into();
    header.prog_speed = view.prog_speed.into();
    header.prog_throughput = view.prog_throughput.into();
    header.prog_failed_line = view.prog_failed_line.into();
    header.prog_pct = view.prog_pct;
    header.prog_cancelled = view.prog_cancelled;
    header.prog_long = view.prog_long;
    header.prog_watchdog = view.prog_watchdog.into();
    header.run_stop = view.run_stop;
    header.run_label = view.run_label.into();
    ui.set_lab(header);
}

fn filter_kind(filter: LibFilter) -> i32 {
    match filter {
        LibFilter::All => 0,
        LibFilter::Favorites => 1,
        LibFilter::Recent => 2,
    }
}

/// Wire Strategy Lab interactions: the Slint surface only reports actions;
/// the Rust view-model mutates centrally and re-projects (single state
/// source). RUN stays inert until the engine bridge is wired.
/// One backtest request gathered from the Lab workspace state (the host
/// forwards it to the Python backend; all values are backend-owned echoes).
#[derive(Debug, Clone, PartialEq)]
pub struct LabRunRequest {
    pub strategy: String,
    pub symbols: Vec<String>,
    pub timeframe: String,
    pub start: String,
    pub end: String,
    pub capital: f64,
    pub mode: String,
    /// Param Socket values (key, parsed number) — the strategy-specific
    /// block that is the ONLY thing allowed to change on a switch.
    pub parameters: Vec<(String, f64)>,
}

impl LabRunRequest {
    /// Gather the current workspace request; `None` when no strategy is
    /// selected (RUN stays honestly disabled — never invents a request) or
    /// when the capital is unparseable. A missing/garbage capital used to
    /// become `0.0`, which is a fail-OPEN: the backend would happily run a
    /// backtest with zero capital, producing a 100%-shaped equity curve that
    /// looks like an enormous return. An unusable capital now yields no
    /// request at all, so RUN stays disabled until the value is real.
    pub fn gather(state: &LabState) -> Option<Self> {
        let name = state.selected_strategy()?.name.clone();
        // Only the backend-acknowledged selection may become a job. A draft,
        // a CSV echo or a stale snapshot is not a run request.
        if state.universe_apply_pending || !state.universe_stale_notice.is_empty() {
            return None;
        }
        let known = |s: &String| {
            let token = crate::lab::normalize_symbol_token(s);
            state
                .universe_symbols
                .iter()
                .any(|u| crate::lab::normalize_symbol_token(u) == token)
        };
        let symbols: Vec<String> = state
            .universe_selected
            .iter()
            .filter(|s| known(s))
            .cloned()
            .collect();
        if symbols.is_empty() {
            return None;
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
        // Zero, negative, non-finite or unparseable capital → no request.
        // A finite positive amount is the only honest starting equity.
        let capital = parse_capital(&state.cfg_capital)?;
        if !capital.is_finite() || capital <= 0.0 {
            return None;
        }
        let mode = match state.mode {
            LabMode::Long => "buy",
            LabMode::Short => "sell",
            LabMode::Compare => "compare",
        }
        .to_string();
        // Param Socket drafts ride every gather (RUN and SELECT): empty
        // values fall back to spec defaults backend-side; a non-empty
        // unparseable value blocks the request honestly (no silent default).
        let mut parameters = Vec::new();
        for p in &state.params {
            let text = p.value.trim();
            if text.is_empty() {
                continue;
            }
            match text.parse::<f64>() {
                Ok(v) if v.is_finite() => parameters.push((p.key.clone(), v)),
                _ => return None,
            }
        }
        Some(LabRunRequest {
            strategy: name,
            symbols,
            timeframe,
            start: state.cfg_dates_start.clone(),
            end: state.cfg_dates_end.clone(),
            capital,
            mode,
            parameters,
        })
    }
}

/// Data-completeness probe request. The host forwards the CURRENT selection
/// and window to the backend, which counts real rows; nothing here decides
/// what the answer means.
#[derive(Debug, Clone, PartialEq)]
pub struct LabCoverageRequest {
    pub symbols: Vec<String>,
    pub timeframe: String,
    pub start: String,
    pub end: String,
    pub full: bool,
}

impl LabCoverageRequest {
    /// `None` when there is nothing to measure (no selection, no committed
    /// range, or no real timeframe) — an unprobeable config must not ask the
    /// backend to count, and must not paint a percentage.
    pub fn gather(state: &LabState) -> Option<Self> {
        let symbols: Vec<String> = state.universe_selected.clone();
        if symbols.is_empty() {
            return None;
        }
        let start = state.cfg_dates_start.trim().to_string();
        let end = state.cfg_dates_end.trim().to_string();
        if start.is_empty() || end.is_empty() {
            return None;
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
            return None;
        }
        // Full verification of the whole selection (backend worker, seq-
        // guarded against stale replies): a bounded 24-symbol sample
        // forever misreported the remaining stocks as unverified-yet-
        // "missing". The probe walks store metadata per symbol off the
        // UI thread; the strip shows checked/total progress meanwhile.
        Some(Self {
            symbols,
            timeframe,
            start,
            end,
            full: true,
        })
    }
}

/// Strategy-switch request: the strategy name PLUS the current workspace
/// configuration. Sending name-only makes the backend echo an empty
/// selection back, silently wiping the user's universe/dates/capital — the
/// switch must carry what the user already configured.
pub struct LabSelectRequest {
    pub strategy: String,
    pub symbols: Vec<String>,
    pub timeframe: String,
    pub start: String,
    pub end: String,
    pub capital: f64,
    pub mode: String,
    pub parameters: Vec<(String, f64)>,
}

impl LabSelectRequest {
    /// Gather the select request. Shares [`LabRunRequest::gather`]'s
    /// validation, so an unusable capital blocks the strategy switch as well:
    /// the backend echoes the capital straight back into the workspace, and
    /// echoing `0.0` would wipe the user's real starting equity with a value
    /// they never typed.
    pub fn gather(state: &LabState) -> Option<Self> {
        let run = LabRunRequest::gather(state)?;
        Some(LabSelectRequest {
            strategy: run.strategy,
            symbols: run.symbols,
            timeframe: run.timeframe,
            start: run.start,
            end: run.end,
            capital: run.capital,
            mode: run.mode,
            parameters: run.parameters,
        })
    }
}

/// Parse a capital echo ("₹10,00,000", "1000000", "") into a number.
fn parse_capital(text: &str) -> Option<f64> {
    let cleaned: String = text
        .chars()
        .filter(|c| c.is_ascii_digit() || *c == '.' || *c == '-')
        .collect();
    if cleaned.is_empty() {
        return None;
    }
    cleaned.parse::<f64>().ok()
}

pub fn wire_lab(
    ui: &AppWindow,
    state: Rc<RefCell<LabState>>,
    fetch_workspace: Rc<dyn Fn(LabSelectRequest)>,
    fetch_run: Rc<dyn Fn(LabRunRequest)>,
    fetch_coverage: Rc<dyn Fn(LabCoverageRequest)>,
    fetch_cancel: Rc<dyn Fn()>,
    fetch_save: Rc<dyn Fn(String, String)>,
) {
    wire_lab_with_forensic(
        ui,
        state,
        fetch_workspace,
        fetch_run,
        fetch_coverage,
        fetch_cancel,
        fetch_save,
        Rc::new(|_| {}),
    );
}

#[allow(clippy::too_many_arguments)]
pub fn wire_lab_with_forensic(
    ui: &AppWindow,
    state: Rc<RefCell<LabState>>,
    fetch_workspace: Rc<dyn Fn(LabSelectRequest)>,
    fetch_run: Rc<dyn Fn(LabRunRequest)>,
    fetch_coverage: Rc<dyn Fn(LabCoverageRequest)>,
    fetch_cancel: Rc<dyn Fn()>,
    fetch_save: Rc<dyn Fn(String, String)>,
    fetch_trade_bars: Rc<dyn Fn(lab::TradeBarsRequest)>,
) {
    let bind = |ui: &AppWindow, state: &Rc<RefCell<LabState>>, handler: fn(&mut LabState, i32)| {
        let strong = state.clone();
        let handle = ui.as_weak();
        move |arg: i32| {
            strong.borrow_mut().tap(handler, arg);
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        }
    };
    let bind0 = |ui: &AppWindow, state: &Rc<RefCell<LabState>>, handler: fn(&mut LabState)| {
        let strong = state.clone();
        let handle = ui.as_weak();
        move || {
            handler(&mut strong.borrow_mut());
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        }
    };
    {
        // Library selection refreshes the workspace from the backend (code,
        // params, config echoes); the optimistic local select keeps the UI
        // instant, the snapshot makes it truthful.
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch_workspace.clone();
        ui.on_lab_library_picked(move |i: i32| {
            let Some(ui) = weak.upgrade() else { return };
            let request = {
                let mut guard = strong.borrow_mut();
                if !guard.interaction_select(i.max(0) as usize) {
                    return;
                }
                // Carry the current workspace config: the backend resolves
                // the workspace FROM this request, so a strategy switch must
                // not reset the user's universe/dates/capital/cost/mode.
                LabSelectRequest::gather(&guard)
            };
            if let Some(request) = request {
                if !request.strategy.is_empty() {
                    fetch(request);
                }
            }
            apply_lab(&ui, &strong.borrow());
        });
    }
    ui.on_lab_filter_picked(bind(ui, &state, |s, i| {
        s.interaction_filter(match i {
            1 => LibFilter::Favorites,
            2 => LibFilter::Recent,
            _ => LibFilter::All,
        });
    }));
    ui.on_lab_mode_picked(bind(ui, &state, |s, i| {
        s.interaction_mode(LabMode::from_kind(i))
    }));
    ui.on_lab_tab_picked(bind(ui, &state, |s, i| {
        s.interaction_tab(i.max(0) as usize)
    }));
    {
        // RUN executes a real backend backtest: optimistic Running state for
        // instant feedback, then the engine snapshot (results or an
        // actionable config_error — never fabricated numbers).
        let strong = state.clone();
        let handle = ui.as_weak();
        let fetch = fetch_run.clone();
        ui.on_lab_run_requested(move || {
            let Some(ui) = handle.upgrade() else { return };
            // Gather FIRST: an ungatherable workspace (bad capital, no
            // selection/timeframe) never queues "run" and never enters
            // Running — the control stays honestly disabled.
            let request = { LabRunRequest::gather(&strong.borrow()) };
            let Some(request) = request else {
                // Never return silently: the operator must see WHY no job was
                // queued (empty draft, pending Apply, stale/bad config…).
                strong.borrow_mut().note_run_blocked();
                apply_lab(&ui, &strong.borrow());
                return;
            };
            {
                let mut guard = strong.borrow_mut();
                if !guard.start_run() {
                    // A second click while a run owns the slot is also
                    // reported, not swallowed — and no duplicate action is
                    // queued because the slot check comes FIRST.
                    guard.note_run_blocked();
                    apply_lab(&ui, &strong.borrow());
                    return;
                }
                guard.interaction_run();
            }
            apply_lab(&ui, &strong.borrow());
            fetch(request);
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    // Debounced text bindings (Slint has no Timer element, so the 300ms
    // editor / 150ms search coalescing lives here, next to the bindings).
    // Keystrokes only stash the latest text; the single-shot timer applies it
    // to state + re-projects once the burst settles, so a paste never re-lays
    // the page per char. The timer handle is held by the closures (Rc), so it
    // lives as long as the UI.
    macro_rules! on_lab_text_debounced {
        ($on:ident, $act:expr, $ms:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            let timer = std::rc::Rc::new(slint::Timer::default());
            let stashed = std::rc::Rc::new(std::cell::RefCell::new(String::new()));
            ui.$on(move |text| {
                *stashed.borrow_mut() = text.to_string();
                let strong = strong.clone();
                let handle = handle.clone();
                let timer_handle = timer.clone();
                let stashed_handle = stashed.clone();
                timer_handle.start(
                    slint::TimerMode::SingleShot,
                    std::time::Duration::from_millis($ms),
                    move || {
                        {
                            let mut guard = strong.borrow_mut();
                            $act(&mut guard, stashed_handle.borrow().as_str());
                        }
                        if let Some(ui) = handle.upgrade() {
                            apply_lab(&ui, &strong.borrow());
                        }
                    },
                );
            });
        }};
    }
    on_lab_text_debounced!(on_lab_search_changed, LabState::set_search, 150);
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let fetch = fetch_save.clone();
        ui.on_lab_save_requested(move || {
            let (name, code, code_dirty) = {
                let mut guard = strong.borrow_mut();
                let code_dirty = guard.code != guard.synced_code;
                guard.interaction_save();
                let strat_name = guard
                    .selected_strategy()
                    .map(|s| s.name.clone())
                    .unwrap_or_default();
                let code = guard.code.clone();
                (strat_name, code, code_dirty)
            };
            if !name.is_empty() && code_dirty {
                fetch(name, code);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    ui.on_lab_compile_requested(bind0(ui, &state, |s| s.interaction_compile()));
    ui.on_lab_new_requested(bind0(ui, &state, |s| s.interaction_simple("new")));
    ui.on_lab_row_menu(bind(ui, &state, |s, i| {
        s.interaction_simple(&format!("menu:{}", i.max(0)));
    }));
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let fetch = fetch_trade_bars.clone();
        ui.on_lab_trade_picked(move |i: i32| {
            let req = {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_pick(i);
                guard.take_forensic_request()
            };
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
            if let Some(r) = req {
                fetch(r);
            }
        });
    }
    // Trade blotter surface. The scroll binding is the hot path, so it stays a
    // bare borrow + band-only sync — no allocation, no formatting (`spec §19`).
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_scrolled(move |px: f32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_scroll(px);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab_trade_scroll(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_viewport_reported(move |height: f32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_viewport(height);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab_trade_scroll(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_sort_picked(move |field: i32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_tradesort(field);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_sort_order_toggled(move || {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_sort_toggle();
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_symbol_picked(move |symbol| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_symbol(symbol.as_str());
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_side_picked(move |side: i32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_side(side);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_trade_result_picked(move |result: i32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_result(result);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    ui.on_lab_trade_detail_close(bind0(ui, &state, |s| {
        s.interaction_trade_detail_close();
    }));
    ui.on_lab_cmp_side_picked(bind(ui, &state, |s, i| {
        s.interaction_cmpside(i);
    }));
    ui.on_lab_rank_order_toggled(bind0(ui, &state, |s| s.interaction_ranktoggle()));
    ui.on_lab_stock_unit_picked(bind(ui, &state, |s, u| s.interaction_stock_unit(u)));
    ui.on_lab_rank_step(bind(ui, &state, |s, d| s.interaction_rank_step(d)));
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let fetch = fetch_coverage.clone();
        ui.on_lab_sym_remove(move |symbol| {
            let request = {
                let mut guard = strong.borrow_mut();
                guard.interaction_symremove(symbol.as_str());
                LabCoverageRequest::gather(&guard)
            };
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
            if let Some(request) = request {
                fetch(request);
            }
        });
    }
    ui.on_lab_sym_open(bind0(ui, &state, |s| s.interaction_symopen()));
    ui.on_lab_sym_close(bind0(ui, &state, |s| s.interaction_symclose()));
    ui.on_lab_sym_clear(bind0(ui, &state, |s| s.interaction_symclear()));
    {
        // Coverage MUST be re-probed after backend ACK commits the new
        // selection (never here, where `universe_selected` still holds the old
        // list — switching 523 -> 2 previously sent a 523-symbol coverage probe).
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_sym_apply(move || {
            strong.borrow_mut().interaction_symapply();
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    ui.on_lab_sym_all_visible(bind0(ui, &state, |s| s.interaction_symall()));
    ui.on_lab_run_buy_requested(bind0(ui, &state, |s| s.interaction_simple("runbuy")));
    ui.on_lab_run_sell_requested(bind0(ui, &state, |s| s.interaction_simple("runsell")));
    ui.on_lab_run_all_requested(bind0(ui, &state, |s| s.interaction_simple("runall")));
    ui.on_lab_export_trades_requested(bind0(ui, &state, |s| s.interaction_simple("exporttrades")));
    ui.on_lab_lens_picked(bind(ui, &state, |s, i| s.interaction_lens(i)));
    // CANCEL is a backend call, not a local flag: the backend owns the running
    // loop and polls the request between symbols, so the stop is graceful and
    // can never leave a half-written result.
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let cancel = fetch_cancel.clone();
        ui.on_lab_run_cancel_requested(move || {
            // Exact-once cancel gated on authoritative active lifecycle:
            // clicking Cancel on an already-terminal run never dispatches a
            // doomed backend cancel and clears any stray progress state.
            let should_send = strong.borrow_mut().interaction_run_cancel();
            if should_send {
                cancel();
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    ui.on_lab_equity_select_picked(bind(ui, &state, |s, i| s.interaction_equity_view(i)));
    ui.on_lab_inspector_close(bind0(ui, &state, |s| s.interaction_detail_close()));
    ui.on_lab_reset_requested(bind0(ui, &state, |s| s.interaction_reset()));
    ui.on_lab_diag_link_clicked(bind0(ui, &state, |s| s.interaction_lens(1)));
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_lab_rank_picked(move |symbol| {
        {
            let mut guard = strong.borrow_mut();
            guard.interaction_rank_picked(symbol.as_str());
        }
        if let Some(ui) = handle.upgrade() {
            apply_lab(&ui, &strong.borrow());
        }
    });
    // Ranking scroll surface: the whole virtual-window path. Each notch is O(1)
    // window arithmetic (`spec §8`), so a flick never blocks the frame.
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_rank_scrolled(move |px: f32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_rank_scroll(px);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab_rank_scroll(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_rank_scroll_to(move |px: f32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_rank_scroll_to(px);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab_rank_scroll(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_rank_viewport_reported(move |height: f32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_rank_viewport(height);
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab_rank_scroll(&ui, &strong.borrow());
            }
        });
    }
    macro_rules! on_lab_text {
        ($on:ident, $act:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            ui.$on(move |text| {
                {
                    let mut guard = strong.borrow_mut();
                    $act(&mut guard, text.as_str());
                }
                if let Some(ui) = handle.upgrade() {
                    apply_lab(&ui, &strong.borrow());
                }
            });
        }};
    }
    on_lab_text_debounced!(on_lab_code_changed, LabState::interaction_codeedit, 300);
    on_lab_text_debounced!(
        on_lab_sym_search_changed,
        LabState::interaction_symsearch,
        150
    );
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let fetch = fetch_coverage.clone();
        ui.on_lab_timeframe_picked(move |text| {
            let request = {
                let mut guard = strong.borrow_mut();
                guard.interaction_timeframe(text.as_str());
                LabCoverageRequest::gather(&guard)
            };
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
            if let Some(request) = request {
                fetch(request);
            }
        });
    }
    on_lab_text!(on_lab_capital_committed, LabState::interaction_capital);
    on_lab_text_debounced!(
        on_lab_rank_search_changed,
        LabState::interaction_ranksearch,
        150
    );
    on_lab_text!(on_lab_rankby_picked, LabState::interaction_rankby);
    on_lab_text_debounced!(
        on_lab_trade_filter_changed,
        LabState::interaction_tradefilter,
        150
    );
    // The blotter's own search box feeds the same filter path (it is the one
    // control the new page binds to).
    on_lab_text_debounced!(
        on_lab_trade_search_changed,
        LabState::interaction_tradefilter,
        150
    );
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let strong_src = strong.clone();
        let handle_src = handle.clone();
        ui.on_lab_sym_toggle(move |symbol| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_symtoggle(symbol.as_str());
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
        ui.on_lab_sym_source_picked(move |name| {
            {
                let mut guard = strong_src.borrow_mut();
                guard.interaction_symsource_strategy(name.as_str());
            }
            if let Some(ui) = handle_src.upgrade() {
                apply_lab(&ui, &strong_src.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_sym_strategy_search(move |text| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_sym_strategy_search(text.as_str());
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_lab_param_committed(move |key, text| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_param(key.as_str(), text.as_str());
            }
            if let Some(ui) = handle.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch_coverage.clone();
        let fetch_manual = fetch_coverage.clone();
        let strong_m = strong.clone();
        let weak_m = weak.clone();
        ui.on_lab_dates_committed(move |start, end| {
            let request = {
                let mut guard = strong.borrow_mut();
                guard.interaction_dates(start.as_str(), end.as_str());
                LabCoverageRequest::gather(&guard)
            };
            if let Some(ui) = weak.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
            if let Some(request) = request {
                fetch(request);
            }
        });
        ui.on_lab_dates_manual_picked(move |from, to| {
            let (request, applied) = {
                let mut guard = strong_m.borrow_mut();
                let before = (guard.cfg_dates_start.clone(), guard.cfg_dates_end.clone());
                guard.interaction_dates_manual(from.as_str(), to.as_str());
                let applied =
                    (guard.cfg_dates_start.clone(), guard.cfg_dates_end.clone()) != before;
                (LabCoverageRequest::gather(&guard), applied)
            };
            if let Some(ui) = weak_m.upgrade() {
                apply_lab(&ui, &strong_m.borrow());
            }
            if applied {
                if let Some(request) = request {
                    fetch_manual(request);
                }
            }
        });
    }
    {
        // A date-range preset is the SAME commit contract as the picker's
        // Apply: it rewrites the committed ISO bounds through
        // `interaction_dates`, so no new date plumbing exists.
        let strong = state.clone();
        let weak = ui.as_weak();
        let fetch = fetch_coverage.clone();
        ui.on_lab_range_preset_picked(move |index: i32| {
            let request = {
                let mut guard = strong.borrow_mut();
                guard.interaction_range_preset(index);
                LabCoverageRequest::gather(&guard)
            };
            if let Some(ui) = weak.upgrade() {
                apply_lab(&ui, &strong.borrow());
            }
            if let Some(request) = request {
                fetch(request);
            }
        });
    }
}

trait Tap {
    fn tap(&mut self, handler: fn(&mut LabState, i32), arg: i32);
}
impl Tap for LabState {
    fn tap(&mut self, handler: fn(&mut LabState, i32), arg: i32) {
        handler(self, arg);
    }
}

/// Representative lab state for the standalone shell binary: the real
/// workstation library (OBR record), no fabricated results — results
/// appear only via `LabState::apply_result` from the engine bridge.
pub fn demo_lab_state() -> LabState {
    LabState {
        strategies: vec![lab::LabStrategy {
            name: "OBR".into(),
            description: "Opening Range Breakout".into(),
            tags: vec!["BREAKOUT".into(), "INTRADAY".into()],
            version: "1.0".into(),
            modified: "11 Sep 26".into(),
            favorite: true,
            last_backtest: "—".into(),
            stocks: Vec::new(),
            stock_source: "none".into(),
        }],
        selected: Some(0),
        config: lab::LabConfig {
            universe: "RELIANCE".into(),
            timeframe: "15m".into(),
            dates: "02 Jan '26 → 11 Sep '26".into(),
            capital: "₹10,00,000".into(),
        },
        run: RunState::Ready,
        engine_wired: false,
        ..LabState::default()
    }
}

/// VISUAL-CHECK FIXTURE — only reachable via the explicit
/// `--visual-check=<state>` CLI flag for layout inspection; the normal run
/// path never produces results without the engine bridge. Values use the
/// unmistakable `99`-pattern and every chart/risk series is captioned
/// "DEMO", so a fixture screen can never be mistaken for real output.
pub fn visual_fixture(kind: &str) -> LabState {
    let mut state = demo_lab_state();
    match kind {
        "no-strategy" => {
            state.selected = None;
        }
        "ready" => {}
        "running" => {
            state.engine_wired = true;
            state.start_run();
        }
        "complete" | "outdated" | "failed" => {
            let kpi = |label: &str, tone: lab::Tone, emphasized: bool| lab::Kpi {
                label: label.into(),
                value: if label == "NET P&L" {
                    "+₹ 99,99,999".into()
                } else if label == "MAX DRAWDOWN" {
                    // Same canonical value the Overview/Analytics read-backs
                    // derive from max_drawdown_pct below (-99.99%).
                    "-99.99%".into()
                } else {
                    "99.99".into()
                },
                tone,
                emphasized,
            };
            let results = lab::LabResults {
                kpis: vec![
                    kpi("NET P&L", lab::Tone::Positive, true),
                    kpi("TRADES", lab::Tone::Neutral, false),
                    kpi("WIN RATE", lab::Tone::Neutral, false),
                    kpi("PROFIT FACTOR", lab::Tone::Neutral, false),
                    kpi("EXPECTANCY", lab::Tone::Negative, false),
                    kpi("MAX DRAWDOWN", lab::Tone::Negative, false),
                    kpi("SHARPE", lab::Tone::Neutral, false),
                    kpi("AVG TRADE", lab::Tone::Positive, false),
                ],
                // Numeric twins of the fixture's NET P&L / MAX DD KPIs so the
                // canonical ending-capital and drawdown read-backs have the
                // same values the KPI strip paints.
                net_pnl: Some(9_999_999.0),
                max_drawdown_pct: Some(99.99),
                ranking: (1..=12)
                    .map(|i| lab::RankRow {
                        rank: i.to_string(),
                        symbol: format!("DEMO{}", i),
                        pnl: if i % 3 == 0 {
                            "-99,999".into()
                        } else {
                            "+99,999".into()
                        },
                        ret: "+9.99".into(),
                        trades: "99".into(),
                        win: "99.9".into(),
                        pf: "9.99".into(),
                        dd: "-9.99".into(),
                        sharpe: "9.99".into(),
                        pnl_tone: if i % 3 == 0 {
                            lab::Tone::Negative
                        } else {
                            lab::Tone::Positive
                        },
                        pf_tone: lab::Tone::Positive,
                        unranked: false,
                        sort: [99_999.0, 9.99, 99.0, 99.9, 9.99, 9.99, 9.99],
                    })
                    .collect(),
                trades: (1..=14)
                    .map(|i| lab::TradeRow {
                        no: i.to_string(),
                        abs_index: (i - 1) as i32,
                        symbol: "DEMO1".into(),
                        side: if i % 2 == 0 {
                            "LONG".into()
                        } else {
                            "SHORT".into()
                        },
                        entry: "2,999.99".into(),
                        entry_px: "2,999.99".into(),
                        exit: "2,999.99".into(),
                        exit_px: "2,999.99".into(),
                        pnl: if i % 4 == 0 {
                            "-99.99".into()
                        } else {
                            "+99.99".into()
                        },
                        r: if i % 4 == 0 {
                            "-0.99".into()
                        } else {
                            "+0.99".into()
                        },
                        bars: "9".into(),
                        reason: if i % 4 == 0 {
                            "SL"
                        } else if i % 5 == 0 {
                            "EOD"
                        } else {
                            "SIGNAL"
                        }
                        .into(),
                        pnl_tone: if i % 4 == 0 {
                            lab::Tone::Negative
                        } else {
                            lab::Tone::Positive
                        },
                        selected: false,
                        sort: [
                            i as f64,
                            if i % 4 == 0 { -99.99 } else { 99.99 },
                            if i % 4 == 0 { -0.99 } else { 0.99 },
                            9.0,
                        ],
                    })
                    .collect(),
                equity: (0..=60)
                    .map(|i| {
                        let t = i as f32 / 60.0;
                        (t, 0.25 + 0.5 * t + 0.08 * (t * 18.0).sin())
                    })
                    .collect(),
                drawdown: (0..=60)
                    .map(|i| {
                        let t = i as f32 / 60.0;
                        (t, 0.15 + 0.12 * (t * 21.0).sin().abs())
                    })
                    .collect(),
                equity_y: Some((100_000.0, 11_000_000.0)),
                drawdown_y: Some((-99.99, 0.0)),
                equity_raw: Vec::new(),
                risk_notes: vec![
                    "DEMO · max drawdown -9.99% over the tested window".into(),
                    "DEMO · worst trade -0.99R · expectancy -99.99".into(),
                    "DEMO · concentration 9.9% largest position".into(),
                ],
                forensic_meta: Default::default(),
                stock_metrics: Default::default(),
            };
            state.engine_wired = true;
            state.apply_result(results);
            if kind == "failed" {
                state.run = RunState::Failed;
            }
            if kind == "outdated" {
                state.edit_config(|c| c.timeframe = "5m".into());
            }
        }
        _ => {}
    }
    state
}

/// Project the Portfolio view-model onto the Slint screen. Every rendered
/// value comes from `PortfolioState` (backend snapshot + tab/selection) —
/// the screen never infers numbers, so an unconfigured account can never
/// coexist with populated KPIs or tables.
pub fn apply_portfolio(ui: &AppWindow, state: &PortfolioState) {
    let view = portfolio::project(state);
    ui.set_portfolio_account_title(view.account_title.into());
    ui.set_portfolio_account_tone(view.account_tone.badge());
    ui.set_portfolio_account_info(view.account_info.into());
    ui.set_portfolio_account_detail(view.account_detail.into());
    ui.set_portfolio_updated(state.updated_label.clone().into());
    ui.set_portfolio_kpis_primary(
        Rc::new(slint::VecModel::from(
            view.kpis_primary
                .into_iter()
                .map(|k| PortfolioKpi {
                    label: k.label.into(),
                    value: k.value.into(),
                    tone: k.tone.badge(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_kpis_secondary(
        Rc::new(slint::VecModel::from(
            view.kpis_secondary
                .into_iter()
                .map(|k| PortfolioKpi {
                    label: k.label.into(),
                    value: k.value.into(),
                    tone: k.tone.badge(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_perf_has_data(view.perf_has_data);
    ui.set_portfolio_perf_trades(view.perf_trades.into());
    ui.set_portfolio_perf_wins(view.perf_wins.into());
    ui.set_portfolio_perf_losses(view.perf_losses.into());
    ui.set_portfolio_perf_winrate(view.perf_winrate.into());
    ui.set_portfolio_gates(
        Rc::new(slint::VecModel::from(
            view.gates
                .into_iter()
                .map(|g| PortfolioGate {
                    label: g.label.into(),
                    status: g.status.into(),
                    tone: g.tone.badge(),
                    detail: g.detail.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_positions_count(view.positions_count.into());
    ui.set_portfolio_has_positions(!view.positions.is_empty());
    ui.set_portfolio_positions(
        Rc::new(slint::VecModel::from(
            view.positions
                .into_iter()
                .map(|p| PortfolioPosition {
                    symbol: p.symbol.into(),
                    side: p.side.into(),
                    qty: p.qty.into(),
                    avg: p.avg.into(),
                    ltp: p.ltp.into(),
                    value: p.value.into(),
                    pnl: p.pnl.into(),
                    pnl_tone: p.pnl_tone.badge(),
                    alloc: p.alloc.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_positions_empty_title(view.positions_empty_title.into());
    ui.set_portfolio_positions_empty_detail(view.positions_empty_detail.into());
    ui.set_portfolio_selected_position(state.selected_position.map(|i| i as i32).unwrap_or(-1));
    ui.set_portfolio_allocation(
        Rc::new(slint::VecModel::from(
            view.allocation
                .into_iter()
                .map(|a| PortfolioAlloc {
                    symbol: a.symbol.into(),
                    pct_label: a.pct_label.into(),
                    pct: a.pct,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_alloc_has_data(view.alloc_has_data);
    ui.set_portfolio_detail_symbol(view.detail.symbol.into());
    ui.set_portfolio_detail_side_tone(if view.detail.side.is_empty() { 0 } else { 4 });
    ui.set_portfolio_detail_side(view.detail.side.into());
    ui.set_portfolio_detail_qty(view.detail.qty.into());
    ui.set_portfolio_detail_avg(view.detail.avg.into());
    ui.set_portfolio_detail_value(view.detail.value.into());
    ui.set_portfolio_detail_pnl(view.detail.pnl.into());
    ui.set_portfolio_detail_pnl_tone(view.detail.pnl_tone.badge());
    ui.set_portfolio_detail_alloc(view.detail.alloc.into());
    ui.set_portfolio_orders_tab(view.orders_tab as i32);
    ui.set_portfolio_orders(
        Rc::new(slint::VecModel::from(
            view.orders
                .into_iter()
                .map(|o| PortfolioOrder {
                    id: o.id.into(),
                    time: o.time.into(),
                    symbol: o.symbol.into(),
                    side: o.side.into(),
                    qty: o.qty.into(),
                    status: o.status.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_fills(
        Rc::new(slint::VecModel::from(
            view.fills
                .into_iter()
                .map(|f| PortfolioFill {
                    time: f.time.into(),
                    symbol: f.symbol.into(),
                    side: f.side.into(),
                    qty: f.qty.into(),
                    price: f.price.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_active_has_rows(view.active_has_rows);
    ui.set_portfolio_active_empty_title(view.active_empty_title.into());
    ui.set_portfolio_active_empty_detail(view.active_empty_detail.into());
    ui.set_portfolio_health_label(view.health_label.into());
    ui.set_portfolio_health_tone(view.health_tone.badge());
    ui.set_portfolio_health_note(view.health_note.into());
    ui.set_portfolio_risk_rows(
        Rc::new(slint::VecModel::from(
            view.risk_rows
                .into_iter()
                .map(|r| PortfolioRisk {
                    label: r.label.into(),
                    value: r.value.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_portfolio_risk_has_data(view.risk_has_data);
    ui.set_portfolio_risk_empty_detail(view.risk_empty_detail.into());
    apply_portfolio_afml(ui, state);
}

/// Project the AFML-guided Portfolio desk (`PortfolioDesk`) onto Slint.
/// Reuses `to_slint_forensic` directly so Trade→Chart opens the exact same
/// `TradeForensicPanel` pipeline with zero duplicated chart code.
pub fn apply_portfolio_afml(ui: &AppWindow, state: &PortfolioState) {
    let view = state.afml.project();
    let kpis = Rc::new(slint::VecModel::from(
        view.kpis
            .into_iter()
            .map(|k| AfmlKpi {
                label: k.label.into(),
                value: k.value.into(),
                sub: k.sub.into(),
                tone: k.tone,
                emphasized: k.emphasized,
            })
            .collect::<Vec<_>>(),
    ));
    let stocks = Rc::new(slint::VecModel::from(
        view.stocks
            .into_iter()
            .map(|s| AfmlStockItem {
                rank: s.rank.into(),
                symbol: s.symbol.into(),
                trades: s.trades.into(),
                risk_1r: s.risk_1r.into(),
                qty: s.qty.into(),
                sigma: s.sigma.into(),
                slippage: s.slippage.into(),
                slippage_tone: s.slippage_tone,
                drift: s.drift.into(),
                drift_tone: s.drift_tone,
                psr: s.psr.into(),
                psr_tone: s.psr_tone,
                pnl: s.pnl.into(),
                pnl_tone: s.pnl_tone,
                selected: s.selected,
            })
            .collect::<Vec<_>>(),
    ));
    let trades = Rc::new(slint::VecModel::from(
        view.trades
            .into_iter()
            .map(|t| AfmlTradeItem {
                trade_id: t.trade_id,
                sr: t.sr.into(),
                symbol: t.symbol.into(),
                side: t.side.into(),
                entry_ts: t.entry_ts.into(),
                exit_ts: t.exit_ts.into(),
                entry_px: t.entry_px.into(),
                exit_px: t.exit_px.into(),
                qty: t.qty.into(),
                slippage_bps: t.slippage_bps.into(),
                slippage_tone: t.slippage_tone,
                pnl: t.pnl.into(),
                pnl_tone: t.pnl_tone,
                r_mult: t.r_mult.into(),
                reason: t.reason.into(),
                selected: t.selected,
            })
            .collect::<Vec<_>>(),
    ));
    let slippage_rows = Rc::new(slint::VecModel::from(
        view.slippage_rows
            .into_iter()
            .map(|r| AfmlSlippageItem {
                symbol: r.symbol.into(),
                trades: r.trades.into(),
                slip_pts: r.slip_pts.into(),
                slip_bps: r.slip_bps.into(),
                slip_inr: r.slip_inr.into(),
                slip_tone: r.slip_tone,
                delay: r.delay.into(),
                commission: r.commission.into(),
                eff: r.eff.into(),
            })
            .collect::<Vec<_>>(),
    ));
    let sizing_rows = Rc::new(slint::VecModel::from(
        view.sizing_rows
            .into_iter()
            .map(|r| AfmlSizingItem {
                symbol: r.symbol.into(),
                sigma: r.sigma.into(),
                weight_label: r.weight_label.into(),
                weight_pct: r.weight_pct,
                risk_1r: r.risk_1r.into(),
                qty: r.qty.into(),
                max_dd: r.max_dd.into(),
                tuw: r.tuw.into(),
                pnl: r.pnl.into(),
                pnl_tone: r.pnl_tone,
            })
            .collect::<Vec<_>>(),
    ));
    let audit = AfmlAuditView {
        open: view.audit.open,
        symbol: view.audit.symbol.into(),
        subtitle: view.audit.subtitle.into(),
        rows: Rc::new(slint::VecModel::from(
            view.audit
                .rows
                .into_iter()
                .map(|r| AfmlKvRow {
                    label: r.label.into(),
                    value: r.value.into(),
                    tone: r.tone,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        drift_title: view.audit.drift_title.into(),
        drift_path: view.audit.drift_path.into(),
        drift_fill_path: view.audit.drift_fill_path.into(),
        drift_positive: view.audit.drift_positive,
        has_drift: view.audit.has_drift,
        drift_labels: Rc::new(slint::VecModel::from(
            view.audit
                .drift_labels
                .into_iter()
                .map(Into::into)
                .collect::<Vec<slint::SharedString>>(),
        ))
        .into(),
        cost_bars: Rc::new(slint::VecModel::from(
            view.audit
                .cost_bars
                .into_iter()
                .map(|b| AfmlCostBar {
                    label: b.label.into(),
                    value: b.value.into(),
                    pct: b.pct,
                    tone: b.tone,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        note: view.audit.note.into(),
    };
    let forensic = to_slint_forensic(&view.forensic);
    ui.set_portfolio_afml(PortfolioAfmlData {
        has_data: view.has_data,
        source_line: view.source_line.into(),
        date_range: view.date_range.into(),
        capital_label: view.capital_label.into(),
        status_pill: view.status_pill.into(),
        status_tone: view.status_tone,
        active_tab: view.active_tab,
        search: view.search.into(),
        sort_label: view.sort_label.into(),
        sort_desc: view.sort_desc,
        count_line: view.count_line.into(),
        trade_filter_symbol: view.trade_filter_symbol.into(),
        trade_summary: view.trade_summary.into(),
        selected_symbol: view.selected_symbol.into(),
        empty_title: view.empty_title.into(),
        empty_detail: view.empty_detail.into(),
        kpis: kpis.into(),
        stocks: stocks.into(),
        trades: trades.into(),
        slippage_rows: slippage_rows.into(),
        sizing_rows: sizing_rows.into(),
        audit,
        forensic,
        footer_note: view.footer_note.into(),
    });
}

/// Wire all AFML Portfolio Desk interactions + cross-screen navigation:
/// Re-Sync pulls fresh backend execution journals, Trade->Chart reuses the
/// existing `LoadTradeBars` + `TradeForensicPanel` pipeline, and Open in
/// MARKET switches straight to the live candlestick chart for that symbol.
pub fn wire_portfolio_afml(
    ui: &AppWindow,
    state: Rc<RefCell<PortfolioState>>,
    on_refresh: Rc<dyn Fn()>,
    fetch_trade_bars: Rc<dyn Fn(vayren_domain::portfolio_afml::AfmlForensicRequest)>,
    on_open_market: Rc<dyn Fn(String)>,
) {
    let refresh_cb = on_refresh;
    ui.on_portfolio_refresh_requested(move || {
        refresh_cb();
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_tab_picked(move |tab| {
        strong.borrow_mut().afml.set_tab(tab.max(0) as usize);
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_search_changed(move |text| {
        strong.borrow_mut().afml.set_search(text.as_str());
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_sort_cycled(move || {
        strong.borrow_mut().afml.cycle_sort();
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_sort_order_toggled(move || {
        strong.borrow_mut().afml.toggle_sort_order();
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_stock_picked(move |sym| {
        strong.borrow_mut().afml.pick_stock(sym.as_str());
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_trade_picked(move |trade_id| {
        let req = strong.borrow_mut().afml.pick_trade(trade_id);
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
        if let Some(r) = req {
            fetch_trade_bars(r);
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_trade_filter_cleared(move || {
        strong.borrow_mut().afml.clear_trade_filter();
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_trade_forensic_close(move || {
        strong.borrow_mut().afml.close_forensic();
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_afml_view_stock_trades(move |sym| {
        strong.borrow_mut().afml.view_stock_trades(sym.as_str());
        if let Some(ui) = handle.upgrade() {
            apply_portfolio_afml(&ui, &strong.borrow());
        }
    });
    ui.on_portfolio_afml_open_market(move |sym| {
        let trimmed = sym.trim().to_string();
        if !trimmed.is_empty() {
            on_open_market(trimmed);
        }
    });
}

/// Wire Portfolio interactions: the Slint surface only reports actions; the
/// Rust view-model mutates centrally and re-projects (single state source).
/// Refresh re-projects the current backend snapshot (the bridge sets the
/// stamp); tab/selection switch instantly without navigation.
pub fn wire_portfolio(ui: &AppWindow, state: Rc<RefCell<PortfolioState>>) {
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_refresh_requested(move || {
        if let Some(ui) = handle.upgrade() {
            apply_portfolio(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_orders_tab_picked(move |tab| {
        strong.borrow_mut().set_orders_tab(tab.max(0) as usize);
        if let Some(ui) = handle.upgrade() {
            apply_portfolio(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let handle = ui.as_weak();
    ui.on_portfolio_position_picked(move |index| {
        let _ = strong.borrow_mut().select_position((index.max(0)) as usize);
        if let Some(ui) = handle.upgrade() {
            apply_portfolio(&ui, &strong.borrow());
        }
    });
}

/// Project the Research view-model onto the Slint screen. Every rendered
/// value comes from `ResearchState` — the screen never infers state, so a
/// stored result can never present as current after its inputs changed.
#[allow(clippy::too_many_lines)]
pub fn apply_research(ui: &AppWindow, state: &ResearchState) {
    let view = research_state::project(state);
    ui.set_research_strategy_name(view.strategy_name.into());
    ui.set_research_strategy_version(view.strategy_version.into());
    ui.set_research_experiment_id(view.experiment_id.into());
    ui.set_research_context_line(view.context_line.into());
    ui.set_research_state_label(view.state_label.into());
    ui.set_research_state_tone(view.state_tone);
    ui.set_research_has_strategy(view.has_strategy);
    ui.set_research_show_results(view.show_results);
    ui.set_research_stale(view.stale);
    ui.set_research_run_enabled(view.run_enabled);
    ui.set_research_run_blocked_reason(view.run_blocked_reason.into());
    ui.set_research_cancel_visible(view.cancel_visible);
    ui.set_research_create_visible(view.create_visible);
    ui.set_research_create_error(view.create_error.into());
    ui.set_research_hypothesis(view.hypothesis.into());
    ui.set_research_question(view.question.into());
    ui.set_research_effect(view.effect.into());
    ui.set_research_signal_filter(view.signal_filter.into());
    ui.set_research_signal_count_line(view.signal_count_line.into());
    ui.set_research_trade_count_line(view.trade_count_line.into());
    ui.set_research_empty_title(view.empty_title.into());
    ui.set_research_empty_detail(view.empty_detail.into());
    ui.set_research_conclusion(view.conclusion.into());
    ui.set_research_validation_status(view.validation_status.into());
    ui.set_research_validation_summary(view.validation_summary.into());
    ui.set_research_fingerprint_line(view.fingerprint_line.into());
    ui.set_research_strategy_count(view.strategy_count.into());
    ui.set_research_experiment_count(view.experiment_count.into());
    ui.set_research_tab(view.tab as i32);
    ui.set_research_inspector_open(view.inspector_open);
    ui.set_research_narrow_view(view.narrow_view as i32);
    ui.set_research_log_expanded(view.log_expanded);
    ui.set_research_log_status(view.log_status.into());
    ui.set_research_strategies(
        Rc::new(slint::VecModel::from(
            view.strategies
                .into_iter()
                .map(|s| ResearchStrategyRow {
                    name: s.name.into(),
                    description: s.description.into(),
                    version: s.version.into(),
                    selected: s.selected,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_experiments(
        Rc::new(slint::VecModel::from(
            view.experiments
                .into_iter()
                .map(|e| ResearchExperimentRow {
                    id: e.id.into(),
                    strategy: e.strategy.into(),
                    status: e.status.into(),
                    status_tone: e.status_tone,
                    selected: e.selected,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_config_groups(
        Rc::new(slint::VecModel::from(
            view.config_groups
                .into_iter()
                .map(|g| ResearchConfigGroup {
                    title: g.title.into(),
                    hint: g.hint.into(),
                    fields: Rc::new(slint::VecModel::from(
                        g.fields
                            .into_iter()
                            .map(|f| ResearchField {
                                key: f.key.into(),
                                label: f.label.into(),
                                value: f.value.into(),
                                kind: f.kind,
                                options: Rc::new(slint::VecModel::from(
                                    f.options.into_iter().map(<_>::into).collect::<Vec<_>>(),
                                ))
                                .into(),
                                selected: f.selected as i32,
                            })
                            .collect::<Vec<_>>(),
                    ))
                    .into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_evidence_verdict(view.evidence_verdict.into());
    ui.set_research_evidence_tone(view.evidence_tone);
    ui.set_research_evidence_grade(view.evidence_grade.into());
    ui.set_research_evidence_why(
        Rc::new(slint::VecModel::from(
            view.evidence_why
                .into_iter()
                .map(|w| ResearchEvidenceWhy {
                    kind: w.kind.into(),
                    text: w.text.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_evidence_dims(
        Rc::new(slint::VecModel::from(
            view.evidence_dims
                .into_iter()
                .map(|d| ResearchEvidenceDim {
                    name: d.name.into(),
                    status: d.status.into(),
                    tone: d.tone,
                    detail: d.detail.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_hypothesis_open(view.hypothesis_open);
    ui.set_research_why_open(view.why_open);
    ui.set_research_technical_open(view.technical_open);
    ui.set_research_show_next_steps(view.show_next_steps);
    let results = state.results.clone().unwrap_or_default();
    ui.set_research_metrics(
        Rc::new(slint::VecModel::from(
            view.metrics
                .into_iter()
                .map(|m| ResearchMetric {
                    label: m.label.into(),
                    value: m.value.into(),
                    tone: m.tone,
                    emphasized: m.emphasized,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let shown_signals: Vec<research_state::SignalRow> = if view.show_results {
        state.filtered_signals()
    } else {
        Vec::new()
    };
    ui.set_research_signals(
        Rc::new(slint::VecModel::from(
            shown_signals
                .into_iter()
                .map(|s| ResearchSignalRow {
                    time: s.time.into(),
                    symbol: s.symbol.into(),
                    tf: s.tf.into(),
                    side: s.side.into(),
                    price: s.price.into(),
                    event: s.event.into(),
                    strategy: s.strategy.into(),
                    exp: s.exp.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_trades(
        Rc::new(slint::VecModel::from(
            results
                .trades
                .into_iter()
                .map(|t| ResearchTradeRow {
                    no: t.no.into(),
                    entry: t.entry.into(),
                    exit: t.exit.into(),
                    side: t.side.into(),
                    qty: t.qty.into(),
                    pnl: t.pnl.into(),
                    reason: t.reason.into(),
                    hold: t.hold.into(),
                    pnl_tone: t.pnl_tone.kind(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_robustness(
        Rc::new(slint::VecModel::from(
            results
                .robustness
                .into_iter()
                .map(|r| ResearchRobustRow {
                    test: r.test.into(),
                    input: r.input.into(),
                    stability: r.stability.into(),
                    stability_tone: r.stability_tone.badge(),
                    evidence: r.evidence.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let kv = |rows: Vec<research_state::KvRow>| {
        Rc::new(slint::VecModel::from(
            rows.into_iter()
                .map(|r| ResearchKv {
                    label: r.label.into(),
                    value: r.value.into(),
                })
                .collect::<Vec<_>>(),
        ))
    };
    let kv_view = |rows: Vec<research_state::KvView>| {
        Rc::new(slint::VecModel::from(
            rows.into_iter()
                .map(|r| ResearchKv {
                    label: r.label.into(),
                    value: r.value.into(),
                })
                .collect::<Vec<_>>(),
        ))
    };
    ui.set_research_validation_rows(kv(results.validation_rows).into());
    ui.set_research_quality_rows(kv(results.quality_rows).into());
    // No executed result yet: inspector still carries the real live-form
    // facts (identity, config, status) — never blank, never invented.
    let inspector_rows = if state.results.is_some() {
        results.inspector_rows
    } else {
        state.default_inspector_rows()
    };
    ui.set_research_inspector_rows(kv(inspector_rows).into());
    ui.set_research_report_sections(kv(results.report_sections).into());
    ui.set_research_compare_rows(
        Rc::new(slint::VecModel::from(
            results
                .compare_rows
                .into_iter()
                .map(|c| ResearchCompareRow {
                    exp: c.exp.into(),
                    strategy: c.strategy.into(),
                    status: c.status.into(),
                    detail: c.detail.into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_compare_verdict(results.compare_verdict.into());
    ui.set_research_stats_rows(kv_view(view.stats_rows).into());
    ui.set_research_montecarlo_rows(kv_view(view.montecarlo_rows).into());
    ui.set_research_benchmark_rows(kv_view(view.benchmark_rows).into());
    ui.set_research_inspector_groups(
        Rc::new(slint::VecModel::from(
            view.inspector_groups
                .into_iter()
                .map(|g| ResearchKvGroup {
                    title: g.title.into(),
                    rows: Rc::new(slint::VecModel::from(
                        g.rows
                            .into_iter()
                            .map(|r| ResearchKv {
                                label: r.label.into(),
                                value: r.value.into(),
                            })
                            .collect::<Vec<_>>(),
                    ))
                    .into(),
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_research_log_lines(
        Rc::new(slint::VecModel::from(
            view.log_lines
                .into_iter()
                .map(<_>::into)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
}

/// Re-project after one state mutation (single state source per screen).
fn refresh_research(handle: &slint::Weak<AppWindow>, state: &Rc<RefCell<ResearchState>>) {
    if let Some(ui) = handle.upgrade() {
        apply_research(&ui, &state.borrow());
    }
}

/// Wire Research interactions: the Slint surface only reports actions; the
/// Rust view-model mutates centrally and re-projects.
pub fn wire_research(ui: &AppWindow, state: Rc<RefCell<ResearchState>>) {
    macro_rules! wire_int {
        ($register:ident, $action:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            ui.$register(move |arg: i32| {
                $action(&mut strong.borrow_mut(), arg);
                refresh_research(&handle, &strong);
            });
        }};
    }
    macro_rules! wire_text {
        ($register:ident, $action:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            ui.$register(move |text: slint::SharedString| {
                $action(&mut strong.borrow_mut(), text.as_str());
                refresh_research(&handle, &strong);
            });
        }};
    }
    macro_rules! wire_unit {
        ($register:ident, $action:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            ui.$register(move || {
                $action(&mut strong.borrow_mut());
                refresh_research(&handle, &strong);
            });
        }};
    }
    wire_int!(
        on_research_strategy_picked,
        |s: &mut ResearchState, i: i32| {
            let _ = s.select_strategy(i.max(0) as usize);
        }
    );
    wire_int!(on_research_tab_picked, |s: &mut ResearchState, i: i32| {
        s.set_tab(i.max(0) as usize);
    });
    wire_int!(
        on_research_narrow_view_picked,
        |s: &mut ResearchState, i: i32| {
            s.set_narrow_view(i.max(0) as usize);
        }
    );
    wire_int!(
        on_research_experiment_picked,
        |s: &mut ResearchState, i: i32| {
            let _ = s.pick_experiment(i.max(0) as usize);
        }
    );
    wire_unit!(
        on_research_hypothesis_toggled,
        ResearchState::toggle_hypothesis
    );
    wire_unit!(on_research_why_toggled, ResearchState::toggle_why);
    wire_unit!(
        on_research_technical_toggled,
        ResearchState::toggle_technical
    );
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_research_config_edited(move |key: slint::SharedString, text: slint::SharedString| {
            let _ = strong.borrow_mut().edit_field(key.as_str(), text.as_str());
            refresh_research(&handle, &strong);
        });
    }
    {
        // ComboBox reports the selected value (not the index): resolve it
        // against the canonical option lists (unknown values are no-ops).
        let strong = state.clone();
        let handle = ui.as_weak();
        ui.on_research_config_option(
            move |key: slint::SharedString, value: slint::SharedString| {
                let mut state = strong.borrow_mut();
                let _ = match key.as_str() {
                    "timeframe" => research_state::TIMEFRAME_OPTIONS
                        .iter()
                        .position(|o| *o == value.as_str())
                        .map_or(false, |i| state.set_timeframe(i)),
                    "side" => research_state::SIDE_OPTIONS
                        .iter()
                        .position(|o| *o == value.as_str())
                        .map_or(false, |i| state.set_side(i)),
                    "direction" => research_state::DIRECTION_OPTIONS
                        .iter()
                        .position(|o| *o == value.as_str())
                        .map_or(false, |i| state.set_direction(i)),
                    _ => false,
                };
                drop(state);
                refresh_research(&handle, &strong);
            },
        );
    }
    wire_text!(on_research_hypothesis_edited, ResearchState::set_hypothesis);
    wire_text!(on_research_question_edited, ResearchState::set_question);
    wire_text!(on_research_effect_edited, ResearchState::set_effect);
    wire_text!(
        on_research_signal_filter_changed,
        ResearchState::set_signal_filter
    );
    wire_unit!(on_research_create_pressed, |s: &mut ResearchState| {
        let _ = s.create();
    });
    wire_unit!(on_research_run_pressed, |s: &mut ResearchState| {
        let _ = s.start_run();
    });
    wire_unit!(on_research_cancel_pressed, |s: &mut ResearchState| {
        let _ = s.cancel_run();
    });
    wire_unit!(
        on_research_inspector_toggled,
        ResearchState::toggle_inspector
    );
}

/// Honest disconnected portfolio state for the standalone shell binary: the
/// shape the bridge feeds before any account is configured — no numbers
/// invented. Real wiring replaces this with the live workspace snapshot.
pub fn demo_portfolio_state() -> PortfolioState {
    PortfolioState {
        snapshot: portfolio::demo_unconfigured_snapshot(),
        ..PortfolioState::default()
    }
}

/// Representative FUNDED portfolio state (paper account, one position, one
/// order + fill) for render-matrix verification — never product data.
pub fn demo_portfolio_configured() -> PortfolioState {
    PortfolioState {
        snapshot: portfolio::demo_configured_snapshot(),
        ..PortfolioState::default()
    }
}

/// Project the LIVE view-model onto the Slint workstation. Every rendered
/// value comes from `LiveState` facts (gates, session, blotters) — the
/// screen never infers connection, readiness or run state.
fn set_if_changed<T: PartialEq>(current: T, next: T, setter: impl FnOnce(T)) {
    if current != next {
        setter(next);
    }
}

fn model_items_equal<T: PartialEq>(a: &slint::ModelRc<T>, b: &slint::ModelRc<T>) -> bool {
    let count = a.row_count();
    if count != b.row_count() {
        return false;
    }
    (0..count).all(|i| match (a.row_data(i), b.row_data(i)) {
        (Some(x), Some(y)) => x == y,
        (None, None) => true,
        _ => false,
    })
}

fn sync_vec_model_with<T: Clone + 'static>(
    current: slint::ModelRc<T>,
    setter: impl FnOnce(slint::ModelRc<T>),
    next: Vec<T>,
    eq: impl Fn(&T, &T) -> bool,
) {
    if let Some(existing) = current.as_any().downcast_ref::<slint::VecModel<T>>() {
        let cur_len = existing.row_count();
        let next_len = next.len();
        let common = cur_len.min(next_len);
        if cur_len == next_len
            && (0..common).all(|i| {
                existing
                    .row_data(i)
                    .as_ref()
                    .is_some_and(|cur| eq(cur, &next[i]))
            })
        {
            return;
        }
        for i in (next_len..cur_len).rev() {
            existing.remove(i);
        }
        for (i, item) in next.iter().take(common).enumerate() {
            let same = existing
                .row_data(i)
                .as_ref()
                .is_some_and(|cur| eq(cur, item));
            if !same {
                existing.set_row_data(i, item.clone());
            }
        }
        for item in next.into_iter().skip(common) {
            existing.push(item);
        }
        return;
    }
    setter(Rc::new(slint::VecModel::from(next)).into());
}

fn sync_vec_model<T: Clone + PartialEq + 'static>(
    current: slint::ModelRc<T>,
    setter: impl FnOnce(slint::ModelRc<T>),
    next: Vec<T>,
) {
    sync_vec_model_with(current, setter, next, |a, b| a == b);
}

fn live_setup_eq(a: &LiveSetup, b: &LiveSetup) -> bool {
    a.quantity == b.quantity
        && a.session_label == b.session_label
        && a.session_tone == b.session_tone
        && a.can_start == b.can_start
        && a.start_clickable == b.start_clickable
        && a.can_stop == b.can_stop
        && a.needs_live_confirm == b.needs_live_confirm
        && a.confirmed_live == b.confirmed_live
        && a.confirm_dialog_open == b.confirm_dialog_open
        && a.symbol_total == b.symbol_total
        && a.universe_exchange == b.universe_exchange
        && a.pending_start == b.pending_start
        && a.pending_stop == b.pending_stop
        && a.lifecycle_stage == b.lifecycle_stage
        && a.lifecycle_detail == b.lifecycle_detail
        && a.lifecycle_done == b.lifecycle_done
        && a.lifecycle_total == b.lifecycle_total
        && model_items_equal(&a.stock_universe, &b.stock_universe)
}

fn live_order_eq(a: &LiveOrder, b: &LiveOrder) -> bool {
    a.order_id == b.order_id
        && a.strategy == b.strategy
        && a.symbol == b.symbol
        && a.side == b.side
        && a.side_tone == b.side_tone
        && a.qty == b.qty
        && a.order_type == b.order_type
        && a.price == b.price
        && a.status == b.status
        && a.time == b.time
        && a.broker == b.broker
        && a.status_tone == b.status_tone
        && a.reason == b.reason
        && a.plain_status == b.plain_status
        && a.plain_detail == b.plain_detail
        && a.bucket == b.bucket
        && a.record_time == b.record_time
        && a.filled_qty == b.filled_qty
        && a.remaining_qty == b.remaining_qty
        && a.broker_order_id == b.broker_order_id
        && a.limit_price == b.limit_price
        && a.intent_id == b.intent_id
        && a.session_date == b.session_date
        && model_items_equal(&a.timeline, &b.timeline)
        && model_items_equal(&a.details, &b.details)
}

fn live_selected_stock_eq(a: &LiveSelectedStock, b: &LiveSelectedStock) -> bool {
    a.symbol == b.symbol
        && a.ltp == b.ltp
        && a.change == b.change
        && a.change_tone == b.change_tone
        && a.ref_high == b.ref_high
        && a.ref_low == b.ref_low
        && a.break_low == b.break_low
        && a.entry_price == b.entry_price
        && a.stop_price == b.stop_price
        && a.risk_share == b.risk_share
        && a.calculated_qty == b.calculated_qty
        && a.planned_risk == b.planned_risk
        && a.risk_util == b.risk_util
        && a.signal == b.signal
        && a.order == b.order
        && a.current_position == b.current_position
        && a.avg_price == b.avg_price
        && a.qty == b.qty
        && a.unrealized_pnl == b.unrealized_pnl
        && a.realized_pnl == b.realized_pnl
        && a.recent_orders == b.recent_orders
        && a.risk_validated == b.risk_validated
        && a.risk_banner_text == b.risk_banner_text
        && a.order_reason == b.order_reason
        && a.current_open_risk == b.current_open_risk
        && a.pipeline_stage == b.pipeline_stage
        && a.broker_capital == b.broker_capital
        && a.effective_capital == b.effective_capital
        && a.max_allowed_risk == b.max_allowed_risk
        && a.capital_source == b.capital_source
        && model_items_equal(&a.pipeline, &b.pipeline)
}

/// Fast 1-second timer tick: updates only wall-clock and running duration so
/// idle ticks never rebuild watchlist/orders/events VecModels or disturb hover/scroll.
pub fn apply_live_clock_tick(ui: &AppWindow, state: &LiveState) {
    let (clock, running) = live::project_clock_tick(state);
    let mut footer = ui.get_live_footer();
    if footer.clock.as_str() != clock {
        footer.clock = clock.into();
        ui.set_live_footer(footer);
    }
    if let Some((duration, engine_clock)) = running {
        let mut strat = ui.get_live_active_strat();
        if strat.duration.as_str() != duration || strat.engine_clock.as_str() != engine_clock {
            strat.duration = duration.into();
            strat.engine_clock = engine_clock.into();
            ui.set_live_active_strat(strat);
        }
    }
}

pub fn apply_live(ui: &AppWindow, state: &LiveState) {
    let view = live::project(state);
    set_if_changed(
        ui.get_live_bar(),
        LiveBar {
            mode: view.bar.mode,
            broker_label: view.bar.broker_label.into(),
            broker_tone: view.bar.broker_tone,
            conn_label: view.bar.conn_label.into(),
            conn_tone: view.bar.conn_tone,
            strategy_label: view.bar.strategy_label.into(),
            strategy_tone: view.bar.strategy_tone,
            strategy_sub: view.bar.strategy_sub.into(),
            risk_label: view.bar.risk_label.into(),
            risk_tone: view.bar.risk_tone,
            risk_sub: view.bar.risk_sub.into(),
            recon_label: view.bar.recon_label.into(),
            recon_tone: view.bar.recon_tone,
            recon_sub: view.bar.recon_sub.into(),
            exec_label: view.bar.exec_label.into(),
            exec_tone: view.bar.exec_tone,
            inspector_open: view.bar.inspector_open,
            note: view.bar.note.into(),
            note_tone: view.bar.note_tone,
            capital_broker_name: view.bar.capital_broker_name.into(),
            capital_value: view.bar.capital_value.into(),
            capital_sub: view.bar.capital_sub.into(),
            capital_status: view.bar.capital_status.into(),
            capital_tone: view.bar.capital_tone,
            capital_last_updated: view.bar.capital_last_updated.into(),
        },
        |v| ui.set_live_bar(v),
    );
    set_if_changed(ui.get_live_inspector_open(), view.bar.inspector_open, |v| {
        ui.set_live_inspector_open(v)
    });
    let next_setup = LiveSetup {
        quantity: view.setup.quantity.into(),
        session_label: view.setup.session_label.into(),
        session_tone: view.setup.session_tone,
        can_start: view.setup.can_start,
        start_clickable: view.setup.start_clickable,
        can_stop: view.setup.can_stop,
        needs_live_confirm: view.setup.needs_live_confirm,
        confirmed_live: view.setup.confirmed_live,
        confirm_dialog_open: view.setup.confirm_dialog_open,
        symbol_total: view.setup.symbol_total.into(),
        stock_universe: Rc::new(slint::VecModel::from(
            view.setup
                .stock_universe
                .into_iter()
                .map(<_>::into)
                .collect::<Vec<_>>(),
        ))
        .into(),
        universe_exchange: view.setup.universe_exchange.into(),
        pending_start: view.setup.pending_start,
        pending_stop: view.setup.pending_stop,
        daily_auto_status: view.setup.daily_auto_status,
        daily_auto_enabled: view.setup.daily_auto_enabled,
        lifecycle_stage: view.setup.lifecycle_stage.into(),
        lifecycle_detail: view.setup.lifecycle_detail.into(),
        lifecycle_done: view.setup.lifecycle_done,
        lifecycle_total: view.setup.lifecycle_total,
    };
    if !live_setup_eq(&ui.get_live_setup(), &next_setup) {
        ui.set_live_setup(next_setup);
    }
    let mut combo_names: Vec<slint::SharedString> =
        Vec::with_capacity(view.setup.strategy_names.len() + 1);
    combo_names.push("— Select Strategy —".into());
    combo_names.extend(
        view.setup
            .strategy_names
            .into_iter()
            .map(slint::SharedString::from),
    );
    sync_vec_model(
        ui.get_live_strategy_names(),
        |m| ui.set_live_strategy_names(m),
        combo_names,
    );
    let next_strat_selected = if view.setup.strategy_selected < 0 {
        0
    } else {
        view.setup.strategy_selected + 1
    };
    set_if_changed(ui.get_live_strategy_selected(), next_strat_selected, |v| {
        ui.set_live_strategy_selected(v)
    });
    let tf_names = view
        .setup
        .timeframe_names
        .into_iter()
        .map(slint::SharedString::from)
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_timeframe_names(),
        |m| ui.set_live_timeframe_names(m),
        tf_names,
    );
    set_if_changed(
        ui.get_live_timeframe_selected(),
        view.setup.timeframe_selected,
        |v| ui.set_live_timeframe_selected(v),
    );
    set_if_changed(
        ui.get_live_market(),
        LiveMarket {
            has_data: view.market.has_data,
            state_label: view.market.state_label.into(),
            tone: view.market.tone,
            title: view.market.title.into(),
            detail: view.market.detail.into(),
            header: view.market.header.into(),
            feed_label: view.market.feed_label.into(),
            feed_tone: view.market.feed_tone,
            updated_label: view.market.updated_label.into(),
        },
        |v| ui.set_live_market(v),
    );
    let next_symbols = view
        .symbols
        .into_iter()
        .map(|s| LiveSymbolRow {
            real_index: s.real_index,
            name: s.name.into(),
            checked: s.checked,
            ltp: s.ltp.into(),
            change: s.change.into(),
            change_tone: s.change_tone,
            status: s.status.into(),
            status_tone: s.status_tone,
        })
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_symbols(),
        |m| ui.set_live_symbols(m),
        next_symbols,
    );
    let next_sym_filter: slint::SharedString = view.symbol_filter.into();
    set_if_changed(ui.get_live_symbol_filter(), next_sym_filter, |v| {
        ui.set_live_symbol_filter(v)
    });
    let next_gates = view
        .gates
        .into_iter()
        .map(|g| LiveGate {
            name: g.name.into(),
            status: g.status.into(),
            tone: g.tone,
            reason: g.reason.into(),
        })
        .collect::<Vec<_>>();
    sync_vec_model(ui.get_live_gates(), |m| ui.set_live_gates(m), next_gates);
    let next_blockers = view
        .setup
        .blockers
        .into_iter()
        .map(slint::SharedString::from)
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_blockers(),
        |m| ui.set_live_blockers(m),
        next_blockers,
    );
    let next_venue_blockers = view
        .setup
        .venue_blockers
        .into_iter()
        .map(slint::SharedString::from)
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_venue_blockers(),
        |m| ui.set_live_venue_blockers(m),
        next_venue_blockers,
    );
    ui.set_live_blockers_line(view.setup.blockers_line.clone().into());
    let kv_rows = |rows: Vec<live::KvRow>| -> Vec<LiveKv> {
        rows.into_iter()
            .map(|r| LiveKv {
                key: r.key.into(),
                value: r.value.into(),
                tone: r.tone,
            })
            .collect()
    };
    sync_vec_model(
        ui.get_live_strategy_rows(),
        |m| ui.set_live_strategy_rows(m),
        kv_rows(view.strategy_rows),
    );
    sync_vec_model(
        ui.get_live_position_rows(),
        |m| ui.set_live_position_rows(m),
        kv_rows(view.position_rows),
    );
    sync_vec_model(
        ui.get_live_risk_rows(),
        |m| ui.set_live_risk_rows(m),
        kv_rows(view.risk_rows),
    );
    sync_vec_model(
        ui.get_live_broker_rows(),
        |m| ui.set_live_broker_rows(m),
        kv_rows(view.broker_rows),
    );
    sync_vec_model(
        ui.get_live_recon_rows(),
        |m| ui.set_live_recon_rows(m),
        kv_rows(view.recon_rows),
    );
    sync_vec_model(
        ui.get_live_account_rows(),
        |m| ui.set_live_account_rows(m),
        kv_rows(view.account_rows),
    );
    let next_positions = view
        .positions
        .into_iter()
        .map(|p| LivePosition {
            symbol: p.symbol.into(),
            side: p.side.into(),
            side_tone: p.side_tone,
            qty: p.qty.into(),
            entry: p.entry.into(),
            current: p.current.into(),
            pnl: p.pnl.into(),
            pnl_tone: p.pnl_tone,
            pnl_pct: p.pnl_pct.into(),
            status: p.status.into(),
        })
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_positions(),
        |m| ui.set_live_positions(m),
        next_positions,
    );
    let live_order = |o: vayren_domain::live::OrderRowView| LiveOrder {
        order_id: o.order_id.into(),
        strategy: o.strategy.into(),
        symbol: o.symbol.into(),
        side: o.side.into(),
        side_tone: o.side_tone,
        qty: o.qty.into(),
        order_type: o.order_type.into(),
        price: o.price.into(),
        status: o.status.into(),
        time: o.time.into(),
        broker: o.broker.into(),
        status_tone: o.status_tone,
        reason: o.reason.into(),
        plain_status: o.plain_status.into(),
        plain_detail: o.plain_detail.into(),
        bucket: o.bucket,
        record_time: o.record_time.into(),
        filled_qty: o.filled_qty.into(),
        remaining_qty: o.remaining_qty.into(),
        broker_order_id: o.broker_order_id.into(),
        limit_price: o.limit_price.into(),
        intent_id: o.intent_id.into(),
        session_date: o.session_date.into(),
        timeline: Rc::new(slint::VecModel::from(
            o.timeline
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
        details: Rc::new(slint::VecModel::from(
            o.details
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    };
    let next_orders = view.orders.into_iter().map(&live_order).collect::<Vec<_>>();
    sync_vec_model_with(
        ui.get_live_orders(),
        |m| ui.set_live_orders(m),
        next_orders,
        live_order_eq,
    );
    let next_orders_today = view
        .orders_today_rows
        .into_iter()
        .map(&live_order)
        .collect::<Vec<_>>();
    sync_vec_model_with(
        ui.get_live_orders_today(),
        |m| ui.set_live_orders_today(m),
        next_orders_today,
        live_order_eq,
    );
    let next_orders_attention = view
        .orders_attention_rows
        .into_iter()
        .map(&live_order)
        .collect::<Vec<_>>();
    sync_vec_model_with(
        ui.get_live_orders_attention(),
        |m| ui.set_live_orders_attention(m),
        next_orders_attention,
        live_order_eq,
    );
    let next_orders_history = view
        .orders_history_rows
        .into_iter()
        .map(&live_order)
        .collect::<Vec<_>>();
    sync_vec_model_with(
        ui.get_live_orders_history(),
        |m| ui.set_live_orders_history(m),
        next_orders_history,
        live_order_eq,
    );
    set_if_changed(
        ui.get_live_orders_today_count(),
        view.orders_today_count.into(),
        |v| ui.set_live_orders_today_count(v),
    );
    set_if_changed(
        ui.get_live_orders_attention_count(),
        view.orders_attention_count.into(),
        |v| ui.set_live_orders_attention_count(v),
    );
    set_if_changed(
        ui.get_live_orders_history_count(),
        view.orders_history_count.into(),
        |v| ui.set_live_orders_history_count(v),
    );
    set_if_changed(
        ui.get_live_open_positions_count(),
        view.open_positions_count.into(),
        |v| ui.set_live_open_positions_count(v),
    );
    set_if_changed(
        ui.get_live_orders_summary(),
        view.orders_summary.into(),
        |v| ui.set_live_orders_summary(v),
    );
    let next_fills = view
        .fills
        .into_iter()
        .map(|f| LiveFill {
            time: f.time.into(),
            symbol: f.symbol.into(),
            side: f.side.into(),
            qty: f.qty.into(),
            price: f.price.into(),
            order_id: f.order_id.into(),
            strategy: f.strategy.into(),
            side_tone: f.side_tone,
        })
        .collect::<Vec<_>>();
    sync_vec_model(ui.get_live_fills(), |m| ui.set_live_fills(m), next_fills);
    let next_stats = view
        .stats
        .into_iter()
        .map(|s| LiveStat {
            label: s.label.into(),
            value: s.value.into(),
            tone: s.tone,
        })
        .collect::<Vec<_>>();
    sync_vec_model(ui.get_live_stats(), |m| ui.set_live_stats(m), next_stats);
    let next_events = view
        .events
        .into_iter()
        .map(|e| LiveEventRow {
            timestamp: e.timestamp.into(),
            time: e.time.into(),
            strategy: e.strategy.into(),
            symbol: e.symbol.into(),
            event: e.event.into(),
            status: e.status.into(),
            status_tone: e.status_tone,
            level: e.level.into(),
            category: e.category.into(),
        })
        .collect::<Vec<_>>();
    sync_vec_model(ui.get_live_events(), |m| ui.set_live_events(m), next_events);
    let next_event_types = view
        .event_types
        .into_iter()
        .map(slint::SharedString::from)
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_event_types(),
        |m| ui.set_live_event_types(m),
        next_event_types,
    );
    set_if_changed(ui.get_live_event_type_index(), view.event_type_index, |v| {
        ui.set_live_event_type_index(v)
    });
    set_if_changed(ui.get_live_event_filter(), view.event_filter.into(), |v| {
        ui.set_live_event_filter(v)
    });
    set_if_changed(
        ui.get_live_ws(),
        LiveWebSocket {
            status: view.ws.status.into(),
            tone: view.ws.tone,
            latency: view.ws.latency.into(),
            sub: view.ws.sub.into(),
            last_tick: view.ws.last_tick.into(),
            last_error: view.ws.last_error.into(),
        },
        |v| ui.set_live_ws(v),
    );
    set_if_changed(
        ui.get_live_md(),
        LiveMarketData {
            status: view.md.status.into(),
            tone: view.md.tone,
            sub: view.md.sub.into(),
            last_tick: view.md.last_tick.into(),
            freshness: view.md.freshness.into(),
        },
        |v| ui.set_live_md(v),
    );
    set_if_changed(
        ui.get_live_gateway(),
        LiveRemoteGateway {
            status: view.gateway.status.into(),
            tone: view.gateway.tone,
            conn_state: view.gateway.conn_state.into(),
            rtt: view.gateway.rtt.into(),
            last_heartbeat: view.gateway.last_heartbeat.into(),
            detail: view.gateway.detail.into(),
        },
        |v| ui.set_live_gateway(v),
    );
    set_if_changed(
        ui.get_live_active_strat(),
        LiveActiveStrategy {
            name: view.active_strat.name.into(),
            status: view.active_strat.status.into(),
            status_tone: view.active_strat.status_tone,
            mode: view.active_strat.mode.into(),
            mode_tone: view.active_strat.mode_tone,
            started_at: view.active_strat.started_at.into(),
            stopped_at: view.active_strat.stopped_at.into(),
            duration: view.active_strat.duration.into(),
            engine_running: view.active_strat.engine_running,
            engine_clock: view.active_strat.engine_clock.into(),
            symbols_count: view.active_strat.symbols_count.into(),
            today_signals: view.active_strat.today_signals.into(),
            current_position: view.active_strat.current_position.into(),
            orders_today: view.active_strat.orders_today.into(),
            orders_detail: view.active_strat.orders_detail.into(),
            strategy_logic: view.active_strat.strategy_logic.into(),
        },
        |v| ui.set_live_active_strat(v),
    );
    let next_watchlist = view
        .watchlist
        .into_iter()
        .map(|r| LiveWatchlistRow {
            index: r.index,
            symbol: r.symbol.into(),
            full_symbol: r.full_symbol.into(),
            ltp: r.ltp.into(),
            change: r.change.into(),
            change_tone: r.change_tone,
            tick_trigger: r.tick_trigger,
            ref_high: r.ref_high.into(),
            ref_low: r.ref_low.into(),
            break_low: r.break_low.into(),
            entry: r.entry.into(),
            risk_share: r.risk_share.into(),
            qty: r.qty.into(),
            max_allowed_risk: r.max_allowed_risk.into(),
            planned_risk: r.planned_risk.into(),
            risk_util: r.risk_util.into(),
            risk_util_tone: r.risk_util_tone,
            position: r.position.into(),
            status: r.status.into(),
            status_tone: r.status_tone,
            signal: r.signal.into(),
            signal_tone: r.signal_tone,
            order: r.order.into(),
            order_tone: r.order_tone,
            pnl: r.pnl.into(),
            pnl_tone: r.pnl_tone,
            last_update: r.last_update.into(),
            selected: r.selected,
            eligibility: r.eligibility.into(),
            eligibility_tone: r.eligibility_tone,
        })
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_watchlist(),
        |m| ui.set_live_watchlist(m),
        next_watchlist,
    );
    set_if_changed(
        ui.get_live_eligibility(),
        LiveEligibility {
            reported: view.eligibility.reported,
            final_label: view.eligibility.final_label.into(),
            final_tone: view.eligibility.final_tone,
            reason: view.eligibility.reason.into(),
            market: view.eligibility.market.into(),
            execution: view.eligibility.execution.into(),
            risk: view.eligibility.risk.into(),
            strategy_counts: view.eligibility.strategy_counts.into(),
            enforcement: view.eligibility.enforcement,
        },
        |v| ui.set_live_eligibility(v),
    );
    let next_elig_rows = view
        .eligibility
        .rows
        .into_iter()
        .map(|r| LiveEligibilityRow {
            symbol: r.symbol.into(),
            level: r.level.into(),
            level_tone: r.level_tone,
            allowed: r.allowed,
            reasons: r.reasons.into(),
        })
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_eligibility_rows(),
        |m| ui.set_live_eligibility_rows(m),
        next_elig_rows,
    );
    let next_selected_stock = LiveSelectedStock {
        symbol: view.selected_stock.symbol.into(),
        ltp: view.selected_stock.ltp.into(),
        change: view.selected_stock.change.into(),
        change_tone: view.selected_stock.change_tone,
        ref_high: view.selected_stock.ref_high.into(),
        ref_low: view.selected_stock.ref_low.into(),
        break_low: view.selected_stock.break_low.into(),
        entry_price: view.selected_stock.entry_price.into(),
        stop_price: view.selected_stock.stop_price.into(),
        risk_share: view.selected_stock.risk_share.into(),
        calculated_qty: view.selected_stock.calculated_qty.into(),
        planned_risk: view.selected_stock.planned_risk.into(),
        risk_util: view.selected_stock.risk_util.into(),
        signal: view.selected_stock.signal.into(),
        order: view.selected_stock.order.into(),
        current_position: view.selected_stock.current_position.into(),
        avg_price: view.selected_stock.avg_price.into(),
        qty: view.selected_stock.qty.into(),
        unrealized_pnl: view.selected_stock.unrealized_pnl.into(),
        realized_pnl: view.selected_stock.realized_pnl.into(),
        recent_orders: view.selected_stock.recent_orders.into(),
        risk_validated: view.selected_stock.risk_validated,
        risk_banner_text: view.selected_stock.risk_banner_text.into(),
        // The engine-derived pipeline is rebuilt as a Slint model so each step
        // keeps its own reached/current/failed flags (a joined string could not
        // carry per-step state).
        pipeline: Rc::new(slint::VecModel::from(
            view.selected_stock
                .pipeline
                .iter()
                .map(|s| LivePipelineStep {
                    label: s.label.into(),
                    reached: s.reached,
                    current: s.current,
                    failed: s.failed,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
        order_reason: view.selected_stock.order_reason.into(),
        // STEP 29: absent stays absent — the panel shows an em-dash rather
        // than a number the backend never computed.
        current_open_risk: view
            .selected_stock
            .current_open_risk
            .map(|v| format!("₹{v:.2}"))
            .unwrap_or_default()
            .into(),
        pipeline_stage: view.selected_stock.pipeline_stage.into(),
        broker_capital: view.selected_stock.broker_capital.into(),
        effective_capital: view.selected_stock.effective_capital.into(),
        max_allowed_risk: view.selected_stock.max_allowed_risk.into(),
        capital_source: view.selected_stock.capital_source.into(),
    };
    if !live_selected_stock_eq(&ui.get_live_selected_stock(), &next_selected_stock) {
        ui.set_live_selected_stock(next_selected_stock);
    }
    let next_server_code: slint::SharedString = view.footer.server_code_status.clone().into();
    set_if_changed(
        ui.get_live_footer(),
        LiveFooter {
            broker: view.footer.broker.into(),
            websocket: view.footer.websocket.into(),
            market_data: view.footer.market_data.into(),
            strategy: view.footer.strategy.into(),
            risk: view.footer.risk.into(),
            reconciliation: view.footer.reconciliation.into(),
            clock: view.footer.clock.into(),
            snapshot_time: view.footer.snapshot_time.into(),
            server_code_status: next_server_code.clone(),
        },
        |v| ui.set_live_footer(v),
    );
    set_if_changed(ui.get_server_code_status(), next_server_code, |v| {
        ui.set_server_code_status(v)
    });
    set_if_changed(
        ui.get_live_filter_chip_selected(),
        view.filter_chip_selected,
        |v| ui.set_live_filter_chip_selected(v),
    );
    set_if_changed(
        ui.get_live_filter_chip_counts(),
        view.filter_chip_counts.into(),
        |v| ui.set_live_filter_chip_counts(v),
    );
    let next_chips = view
        .filter_chips
        .into_iter()
        .map(slint::SharedString::from)
        .collect::<Vec<_>>();
    sync_vec_model(
        ui.get_live_filter_chips(),
        |m| ui.set_live_filter_chips(m),
        next_chips,
    );
}

fn refresh_live(handle: &slint::Weak<AppWindow>, state: &Rc<RefCell<LiveState>>) {
    if let Some(ui) = handle.upgrade() {
        apply_live(&ui, &state.borrow());
    }
}

/// Wire LIVE interactions: the Slint surface only reports actions; the
/// view-model validates centrally (fail-closed) and re-projects.
pub fn wire_live(ui: &AppWindow, state: Rc<RefCell<LiveState>>) {
    wire_live_with_dispatcher(ui, state, |_| {});
}

/// Wire LIVE interactions with an instant action dispatcher: the Slint surface reports
/// actions; the view-model updates, any pending command is dispatched immediately, and
/// the UI re-projects.
pub fn wire_live_with_dispatcher<F>(ui: &AppWindow, state: Rc<RefCell<LiveState>>, on_action: F)
where
    F: FnMut(&mut LiveState) + 'static,
{
    let on_action = Rc::new(RefCell::new(on_action));
    macro_rules! wire_int {
        ($register:ident, $action:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            let cb = on_action.clone();
            ui.$register(move |arg: i32| {
                $action(&mut strong.borrow_mut(), arg);
                (cb.borrow_mut())(&mut strong.borrow_mut());
                refresh_live(&handle, &strong);
            });
        }};
    }
    macro_rules! wire_text {
        ($register:ident, $action:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            let cb = on_action.clone();
            ui.$register(move |text: slint::SharedString| {
                $action(&mut strong.borrow_mut(), text.as_str());
                (cb.borrow_mut())(&mut strong.borrow_mut());
                refresh_live(&handle, &strong);
            });
        }};
    }
    macro_rules! wire_unit {
        ($register:ident, $action:expr) => {{
            let strong = state.clone();
            let handle = ui.as_weak();
            let cb = on_action.clone();
            ui.$register(move || {
                $action(&mut strong.borrow_mut());
                (cb.borrow_mut())(&mut strong.borrow_mut());
                refresh_live(&handle, &strong);
            });
        }};
    }
    wire_int!(on_live_mode_picked, |s: &mut LiveState, i: i32| {
        s.set_mode(ExecMode::from_kind(i));
    });
    // ComboBox reports values (Slint `selected`): resolve centrally against
    // the canonical option lists (unknown values are honest no-ops).
    wire_text!(on_live_strategy_picked, LiveState::select_strategy_value);
    wire_int!(on_live_symbol_toggled, |s: &mut LiveState, i: i32| {
        s.toggle_symbol(i.max(0) as usize);
    });
    wire_unit!(on_live_universe_save, LiveState::save_universe);
    wire_unit!(on_live_refresh_stocks, LiveState::refresh_universe);
    wire_unit!(on_broker_capital_refresh, LiveState::refresh_broker_capital);
    wire_text!(on_live_timeframe_picked, LiveState::select_timeframe_value);
    wire_text!(on_live_event_type_picked, LiveState::apply_event_category);
    wire_text!(on_live_symbol_filter_changed, LiveState::set_symbol_filter);
    wire_text!(on_live_event_filter_changed, LiveState::set_event_filter);
    {
        let strong = state.clone();
        let handle = ui.as_weak();
        let cb = on_action.clone();
        ui.on_live_quantity_edited(move |text: slint::SharedString| {
            strong.borrow_mut().set_quantity(text.as_str());
            (cb.borrow_mut())(&mut strong.borrow_mut());
            refresh_live(&handle, &strong);
        });
    }
    wire_unit!(on_live_start_requested, LiveState::start);
    wire_unit!(on_live_stop_requested, LiveState::stop);
    wire_unit!(on_live_confirm_requested, LiveState::confirm_live);
    wire_unit!(
        on_live_daily_auto_toggle_requested,
        LiveState::toggle_daily_auto_start
    );
    wire_unit!(
        on_live_confirm_cancel_requested,
        LiveState::close_confirm_dialog
    );
    wire_unit!(on_live_inspector_toggled, LiveState::toggle_inspector);
    {
        // CLEAR EVENTS is UI-hygiene only: it drops the rendered event
        // history and never queues a host action — backend trading state
        // (sessions, positions, journal) is untouched.
        let strong = state.clone();
        let handle = ui.as_weak();
        let cb = on_action.clone();
        ui.on_live_clear_events(move || {
            strong.borrow_mut().clear_events();
            (cb.borrow_mut())(&mut strong.borrow_mut());
            refresh_live(&handle, &strong);
        });
    }
    {
        // CONFIGURE BROKER is navigation intent — the shell owns the
        // screen switch; no broker logic lives in the LIVE surface.
        let handle = ui.as_weak();
        ui.on_live_configure_broker(move || {
            if let Some(ui) = handle.upgrade() {
                select(&ui, ShellScreen::Broker);
            }
        });
    }
    wire_text!(on_live_watchlist_selected, |s: &mut LiveState, symbol| {
        s.select_watchlist_symbol(symbol);
    });
    wire_int!(on_live_filter_chip_picked, |s: &mut LiveState, idx: i32| {
        s.set_filter_chip(idx.max(0) as usize);
    });
    wire_text!(on_live_watchlist_search_changed, |s: &mut LiveState, q| {
        s.set_watchlist_search(q);
        s.set_symbol_filter(q);
    });
}

/// Representative LIVE state for the standalone shell binary — the exact
/// static readiness of this workstation (`--check-live` facts): no live
/// venue adapter, PAPER default, empty execution tables. Nothing is
/// fabricated: the watchlist starts EMPTY (each strategy's universe arrives
/// with the first backend snapshot — a stale built-in list would pose as
/// the strategy's universe), no strategy is pre-selected (Phase 1
/// strategy-first flow: the backend confirms the selection, never a
/// default), while the strategy option names the registry-known candidate.
pub fn demo_live_state() -> LiveState {
    let gate = |name: &str, reason: &str| Gate {
        name: name.into(),
        status: GateStatus::Ready,
        reason: reason.into(),
    };
    let blocked = |name: &str, reason: &str| Gate {
        name: name.into(),
        status: GateStatus::NotReady,
        reason: reason.into(),
    };
    LiveState {
        mode: ExecMode::Backtest,
        broker: live::BrokerFacts {
            name: "NOT CONFIGURED".into(),
            status: String::new(),
            connected: None,
            reason: "no live venue adapter is registered".into(),
            environment: "paper".into(),
            capabilities: vec!["historical_data.candles".into()],
            latency_ms: None,
            last_heartbeat: String::new(),
            account_id: String::new(),
        },
        gates: vec![
            blocked(
                "BROKER_ADAPTER_READY",
                "live gate off: LIVE_TRADING_ENABLED; live gate off: BROKER_LIVE_ENABLED",
            ),
            blocked(
                "CREDENTIALS_READY",
                "missing account_id; secret not resolvable: API_KEY; secret not resolvable: API_SECRET",
            ),
            blocked("ACCOUNT_CONFIRMED", "no adapter to confirm against"),
            gate("RISK_CONFIGURATION_VALID", ""),
            gate("EXECUTION_SAFETY_ENABLED", ""),
            gate("STRATEGY", ""),
            gate("MARKET DATA", ""),
            gate("CLOCK", "local clock only"),
            blocked("ENVIRONMENT", "requested=live configured=none"),
            blocked("ARMING", "DISARMED — no live session exists to arm"),
        ],
        risk_status: live::RiskStatus::Ready,
        reconciliation: live::ReconciliationFacts {
            status: "NOT CONFIGURED".into(),
            reason: String::new(),
            positions: "N/A".into(),
            orders: "N/A".into(),
            last_check: String::new(),
            mismatches: String::new(),
            blocks_live: true,
        },
        strategies: vec!["OBR".into(), "OBR C1C4".into()],
        store_total: None,
        timeframes: [
            "1m", "3m", "5m", "15m", "30m", "45m", "1h", "2h", "4h", "1D", "1W",
        ]
        .into_iter()
        .map(String::from)
        .collect(),
        timeframe_index: Some(4),
        market_timeframe: "30m".into(),
        market_symbol: String::new(),
        ..LiveState::default()
    }
}

/// Representative RUNNING paper-session shape for render-matrix
/// verification ONLY — the snapshot layout a wired bridge would feed
/// (position/order/fill rows follow the service snapshot schema). Never
/// product data; never reachable from the normal startup path.
pub fn demo_live_state_running() -> LiveState {
    LiveState {
        session: live::SessionStatus::Running,
        lifecycle: "RUNNING".into(),
        bridge_wired: true,
        strategy_index: Some(0),
        symbols: [
            "RELIANCE",
            "TCS",
            "INFY",
            "HDFCBANK",
            "ICICIBANK",
            "SBIN",
            "ITC",
            "LT",
        ]
        .into_iter()
        .map(|symbol| SymbolPick {
            symbol: symbol.into(),
            checked: matches!(symbol, "RELIANCE" | "TCS"),
            ltp: None,
            change_pct: None,
            in_store: true,
        })
        .collect(),
        store_total: Some(527),
        timeframe_index: Some(3),
        quantity: 10.0,
        positions: vec![live::PositionRow {
            symbol: "RELIANCE".into(),
            side: "LONG".into(),
            quantity: "10".into(),
            entry: "2801.10".into(),
            current: "2812.40".into(),
            pnl: "+113.00".into(),
            status: "OPEN".into(),
            pnl_pct: Some(0.40),
        }],
        position_facts: Some(live::PositionFacts {
            instrument: "RELIANCE".into(),
            side: "LONG".into(),
            quantity: "10".into(),
            avg_price: "2801.10".into(),
            current_price: "2812.40".into(),
            unrealized: "+113.00".into(),
            realized: "+0.00".into(),
            exposure: "28124.00".into(),
            risk_utilization: "—".into(),
        }),
        orders: vec![live::OrderRow {
            order_id: "cid-7f3a1".into(),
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
            history: vec![
                "CREATED".into(),
                "VALIDATED".into(),
                "SUBMITTED".into(),
                "ACKNOWLEDGED".into(),
                "FILLED".into(),
            ],
            broker_order_id: "broker-7f3a1".into(),
            session_date: "2026-11-24".into(),
            submitted_at: "13:00:02".into(),
            updated_at: "13:00:02".into(),
            timeline: vec!["13:00:02 — FILLED".into()],
            limit_price: "2801.10".into(),
            intent_id: "intent-7f3a1".into(),
            remaining_qty: "0".into(),
        }],
        fills: vec![live::FillRow {
            time: "13:00:04".into(),
            symbol: "RELIANCE".into(),
            side: "BUY".into(),
            quantity: "10".into(),
            price: "2801.10".into(),
            order_id: "cid-7f3a1".into(),
            strategy: "OBR".into(),
        }],
        strategy_facts: Some(live::StrategyFacts {
            id: "OBR".into(),
            version: "1.0".into(),
            status: "RUNNING".into(),
            mode: "PAPER".into(),
            instrument: "RELIANCE, TCS".into(),
            timeframe: "15m".into(),
            live_supported: Some(true),
            warmup: Some(60),
            state: "RELIANCE: no signal yet; TCS: no signal yet".into(),
            params: vec!["range_minutes=15".into(), "target_atr=2.0".into()],
            direction: String::new(),
            runtime_state: String::new(),
            reference_window: String::new(),
            universe: None,
        }),
        pnl: live::Pnl {
            realized: Some(0.0),
            unrealized: Some(113.0),
            exposure: Some(28124.0),
            orders: Some(1),
            fills: Some(1),
            wins: Some(1),
            losses: Some(0),
        },
        events: vec![
            live::LiveEvent {
                timestamp: "13:00:02".into(),
                strategy: "OBR".into(),
                symbol: "RELIANCE".into(),
                event: "ORDER_SUBMITTED".into(),
                status: "ok".into(),
                category: "ORDERS".into(),
            },
            live::LiveEvent {
                timestamp: "13:00:04".into(),
                strategy: "OBR".into(),
                symbol: "RELIANCE".into(),
                event: "ORDER_FILL".into(),
                status: "ok".into(),
                category: "ORDERS".into(),
            },
        ],
        market_state: live::DataState::Ready,
        market_symbol: "RELIANCE".into(),
        market_timeframe: "15m".into(),
        market_last_price: Some(2812.4),
        market_bar_count: 480,
        websocket: live::WebSocketFacts {
            status: "CONNECTED".into(),
            latency_ms: Some(42.0),
            channel: "NSE LIVE".into(),
            timeframe: "1s".into(),
            subscribed_symbols: 52,
            last_tick_time: "09:42:15".into(),
            reconnect_count: 0,
            last_error: String::new(),
            session_desc: String::new(),
        },
        market_data: live::MarketDataFacts {
            status: "STREAMING".into(),
            exchange: "NSE".into(),
            timeframe: "1s".into(),
            subscribed_symbols: 52,
            last_tick_time: "09:42:15".into(),
            freshness_age_s: Some(0.4),
        },
        selected_symbol: "NSE:KAYNES".into(),
        watchlist_rows: vec![
            live::WatchlistStockRow {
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
            live::WatchlistStockRow {
                symbol: "NSE:DREDGECORP".into(),
                clean_symbol: "DREDGECORP".into(),
                ltp: Some(985.40),
                change_pct: Some(0.85),
                ref_high: Some(992.0),
                ref_low: Some(975.0),
                break_low: Some(974.80),
                entry_price: Some(974.80),
                stop_price: Some(992.0),
                risk_per_share: Some(17.20),
                qty: Some(116),
                planned_risk: Some(1995.2),
                risk_util: Some(99.76),
                position: "FLAT".into(),
                status: "READY".into(),
                signal: "--".into(),
                order: None,
                pnl: None,
                last_update: "09:42:10".into(),
                tick_trigger: 0,
            },
        ],
        risk_engine: live::CapitalRiskEngine {
            raw_capital: 100_000.0,
            leverage: 4.0,
            per_trade_risk_pct: 0.005,
        },
        capital: live::CapitalFacts {
            source: "broker".into(),
            broker_capital: Some(100_000.0),
            available_margin: Some(100_000.0),
            used_margin: Some(0.0),
            configured_capital: Some(100_000.0),
            ..Default::default()
        },
        bars: (0..48)
            .map(|i| {
                let base = 2790.0 + (i as f64) * 0.6 + ((i * i) as f64 % 7.0);
                live::Candle {
                    open: base,
                    high: base + 3.4,
                    low: base - 2.1,
                    close: if i % 3 == 0 { base - 1.2 } else { base + 1.8 },
                }
            })
            .collect(),
        ..demo_live_state()
    }
}

/// Representative backend-fed snapshot (paper venue, healthy, gates not
/// green). Real wiring replaces this with the live BrokerPanel.
pub fn demo_snapshot() -> BrokerPanel {
    BrokerPanel {
        broker_id: "paper".into(),
        display_name: "Paper".into(),
        environment: Environment::Live,
        capabilities: vec![
            crate::view_model::CapabilityRow {
                id: "orders.market".into(),
                status: CapabilityStatus::Supported,
            },
            crate::view_model::CapabilityRow {
                id: "account.funds".into(),
                status: CapabilityStatus::Supported,
            },
            crate::view_model::CapabilityRow {
                id: "orders.modify".into(),
                status: CapabilityStatus::NotSupported,
            },
        ],
        health: crate::view_model::HealthState::Connected,
        live_gates_ready: false,
        blockers: vec!["LIVE broker is not configured".into()],
        // Representative parity facts matching the CONNECTED claim above
        // (real wiring replaces this with the manager snapshot).
        status_raw: "CONNECTED".to_string(),
        checks_raw: [
            "connection",
            "account",
            "funds",
            "positions",
            "orders",
            "market_data",
        ]
        .into_iter()
        .map(|id| (id.to_string(), "READY".to_string()))
        .collect(),
        configured: true,
        can_login: true,
        can_disconnect: true,
        can_refresh: true,
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Once;

    fn init_backend() {
        static ONCE: Once = Once::new();
        ONCE.call_once(i_slint_backend_testing::init_no_event_loop);
    }

    fn row(model: &slint::ModelRc<BrokerCheckRow>, index: usize) -> BrokerCheckRow {
        model
            .row_data(index)
            .unwrap_or_else(|| panic!("missing row {index}"))
    }

    #[test]
    fn wheel_anchor_uses_live_cursor_geometry_not_cached_mouse() {
        // Plot starts at x=800, width=400. A wheel at cursor x=900 must anchor
        // at 0.25 even if Slint's cached mouse-x was somewhere else entirely.
        let geometry: ChartGeometry = (800.0, 200.0, 400.0, 500.0);
        assert_eq!(
            geometry_fraction((900.0, 500.0), geometry, false),
            Some(0.25)
        );
        // Out-of-window cursors fall back to the value Slint supplied.
        assert_eq!(geometry_fraction((100.0, 500.0), geometry, false), None);
        // Price axis uses the vertical fraction of its own geometry.
        let axis: ChartGeometry = (1200.0, 200.0, 64.0, 500.0);
        assert_eq!(geometry_fraction((1210.0, 350.0), axis, true), Some(0.3));
        assert_eq!(geometry_fraction((1210.0, 900.0), axis, true), None);
    }

    #[test]
    fn capability_projection_maps_status_kinds() {
        let panel = demo_snapshot();
        let rows = capability_rows(&panel);
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0].id, "orders.market");
        assert_eq!(rows[0].label, "SUPPORTED");
        assert_eq!(rows[0].kind, 0);
        assert_eq!(rows[2].label, "NOT_SUPPORTED");
        assert_eq!(rows[2].kind, 1);
    }

    #[test]
    fn initial_screen_parses_cli_flag() {
        let args = |items: &[&str]| items.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert_eq!(initial_screen(&[]), ShellScreen::Lab);
        assert_eq!(
            initial_screen(&args(&["--screen", "portfolio"])),
            ShellScreen::Portfolio
        );
        assert_eq!(initial_screen(&args(&["--screen=live"])), ShellScreen::Live);
        assert_eq!(
            initial_screen(&args(&["--screen", "bogus"])),
            ShellScreen::Lab
        );
        assert_eq!(initial_screen(&args(&["--screen"])), ShellScreen::Lab);
        // First known screen wins; unknown values never invent a screen.
        assert_eq!(
            initial_screen(&args(&["--screen", "bogus", "--screen", "research"])),
            ShellScreen::Research
        );
        for (name, screen) in [
            ("chart", ShellScreen::Chart),
            ("lab", ShellScreen::Lab),
            ("research", ShellScreen::Research),
            ("portfolio", ShellScreen::Portfolio),
            ("live", ShellScreen::Live),
            ("broker", ShellScreen::Broker),
            ("data", ShellScreen::Data),
        ] {
            assert_eq!(screen_from_name(name), Some(screen));
        }
        assert_eq!(screen_from_name("PORTFOLIO"), None);
    }

    #[test]
    fn ui_bindings_and_navigation() {
        // Slint's testing backend owns process-global platform/event-loop
        // state: all window-instantiation assertions run in this one test,
        // sequentially.
        init_backend();

        let ui = AppWindow::new().unwrap();
        apply(&ui, &demo_snapshot());
        assert_eq!(ui.get_broker_name(), "Paper");
        assert_eq!(ui.get_broker_id(), "paper");
        assert_eq!(ui.get_env_label(), "LIVE");
        assert_eq!(ui.get_env_kind(), 2);
        assert_eq!(ui.get_health_label(), "CONNECTED");
        assert!(ui.get_health_connected());
        // paper venue is never live-ready, regardless of gate state
        assert!(!ui.get_live_ready());
        assert_eq!(ui.get_status_label(), "CONNECTED");
        assert_eq!(ui.get_conn_label(), "Healthy");
        assert_eq!(ui.get_health_summary(), "✓ HEALTHY");
        let checks = ui.get_check_rows();
        assert_eq!(checks.row_count(), 6);
        assert_eq!(row(&checks, 0).label, "CONNECTION");
        assert_eq!(row(&checks, 0).value, "✓ Ready");
        assert_eq!(ui.get_login_label(), "RE-AUTHENTICATE");
        assert!(ui.get_login_enabled());
        assert_eq!(ui.get_configure_label(), "SETTINGS");
        assert!(ui.get_refresh_visible() && ui.get_refresh_enabled());
        assert!(ui.get_disconnect_visible() && ui.get_disconnect_enabled());
        assert!(ui.get_remove_visible());
        let blockers = ui.get_blockers();
        assert_eq!(blockers.row_count(), 1);
        assert_eq!(
            blockers.row_data(0).unwrap(),
            "LIVE broker is not configured"
        );

        // ── CONNECTION: stale-credential fields are fully rebuilt on switch ──
        let saved = BrokerWorkspace::from_json(&serde_json::json!({
            "selected_id": "fyers",
            "panel_id": "fyers",
            "status_raw": "LOGIN_REQUIRED",
            "configured": true,
            "can_login": true,
            "credential_fields": [
                {"key": "api_key", "label": "API Key", "saved": true},
                {"key": "secret", "label": "Secret", "saved": false},
            ],
        }));
        apply_connection(&ui, &saved);
        assert_eq!(ui.get_broker_field_v0(), SAVED_CREDENTIAL_SENTINEL);
        assert_eq!(ui.get_broker_field_v1(), "");

        let other = BrokerWorkspace::from_json(&serde_json::json!({
            "selected_id": "zerodha",
            "panel_id": "zerodha",
            "status_raw": "LOGIN_REQUIRED",
            "configured": true,
            "can_login": true,
            "credential_fields": [
                {"key": "app_id", "label": "App ID", "saved": false},
                {"key": "secret", "label": "Secret", "saved": false},
            ],
        }));
        apply_connection(&ui, &other);
        assert_eq!(ui.get_broker_field_v0(), "");
        assert_eq!(ui.get_broker_field_v1(), "");

        // ── CONNECTION: the selected row carries the session verdict ──
        let failed = BrokerWorkspace::from_json(&serde_json::json!({
            "brokers": [
                {"id": "fyers", "display_name": "Fyers",
                 "venue_subtitle": "FYERS API v3",
                 "status": "CONNECTED", "connected": true, "selected": true}
            ],
            "selected_id": "fyers",
            "panel_id": "fyers",
            "status_raw": "ERROR",
            "configured": true,
            "credential_fields": [],
        }));
        apply_connection(&ui, &failed);
        let rows = ui.get_conn_brokers();
        let row = rows.row_data(0).expect("selected broker row must exist");
        assert_eq!(row.status_label, "Connection Failed");
        assert_eq!(row.status_tone, 3);
        assert!(!row.connected);

        select(&ui, ShellScreen::Broker);
        assert_eq!(ui.get_active_screen(), ShellScreen::Broker);
        assert_eq!(ui.get_screen_title(), "BROKER");
        assert!(!ui.get_screen_pending());
        select(&ui, ShellScreen::Lab);
        assert_eq!(ui.get_active_screen(), ShellScreen::Lab);
        assert_eq!(ui.get_screen_title(), "STRATEGY LAB");
        // Strategy Lab has a native surface now (this migration slice).
        assert!(!ui.get_screen_pending());
        select(&ui, ShellScreen::Broker);
        assert!(!ui.get_screen_pending());
        select(&ui, ShellScreen::Research);
        // Research has a native surface now (this migration slice).
        assert!(!ui.get_screen_pending());
        select(&ui, ShellScreen::Broker);
        assert!(!ui.get_screen_pending());

        // ── Research: Rust view-model drives the screen ──
        let research_state = Rc::new(RefCell::new(research_state::demo_research_state()));
        apply_research(&ui, &research_state.borrow());
        assert_eq!(ui.get_research_strategy_name(), "OBR");
        assert_eq!(ui.get_research_state_label(), "○ NO EXPERIMENT");
        assert!(!ui.get_research_show_results());
        // Bridge unwired: RUN stays inert, creation still works on real input.
        assert!(!ui.get_research_run_enabled());
        assert!(!ui.get_research_run_blocked_reason().is_empty());
        assert_eq!(ui.get_research_strategies().row_count(), 1);
        assert_eq!(ui.get_research_config_groups().row_count(), 5);
        assert_eq!(
            ui.get_research_config_groups()
                .row_data(0)
                .unwrap()
                .fields
                .row_count(),
            2
        );
        // Unexecuted state: the inspector still carries live-form facts.
        assert!(ui.get_research_inspector_rows().row_count() >= 11);
        assert_eq!(ui.get_research_metrics().row_count(), 10);
        assert_eq!(ui.get_research_metrics().row_data(0).unwrap().value, "—");

        wire_research(&ui, research_state.clone());
        ui.invoke_research_hypothesis_edited("opening momentum persists".into());
        assert!(research_state.borrow().hypothesis.contains("momentum"));
        ui.invoke_research_create_pressed();
        assert_eq!(
            research_state.borrow().run,
            research_state::ResearchRun::Draft
        );
        assert_eq!(ui.get_research_state_label(), "○ DRAFT");
        ui.invoke_research_tab_picked(3);
        assert_eq!(ui.get_research_tab(), 3);
        assert_eq!(research_state.borrow().tab, 3);
        ui.invoke_research_config_option("timeframe".into(), "5m".into());
        assert_eq!(research_state.borrow().timeframe_idx, 2);
        ui.invoke_research_config_edited("symbols".into(), "RELIANCE".into());
        assert!(ui.get_research_context_line().contains("RELIANCE"));
        ui.invoke_research_strategy_picked(0);
        assert_eq!(ui.get_research_strategy_name(), "OBR");

        // ── Strategy Lab: Rust view-model drives the screen ──
        let lab_state = Rc::new(RefCell::new(demo_lab_state()));
        apply_lab(&ui, &lab_state.borrow());
        let header = ui.get_lab();
        assert!(header.has_strategy);
        assert_eq!(header.name, "OBR");
        // Selection is reflected immediately — no "no strategy" mismatch.
        assert_eq!(header.state_label, "● READY");
        assert!(!header.show_results);
        assert!(!header.run_enabled); // engine bridge not wired yet: no fake run
        assert_eq!(ui.get_lab_library().row_count(), 1);
        assert!(ui.get_lab_library().row_data(0).unwrap().selected);

        let no_fetch: Rc<dyn Fn(LabSelectRequest)> = Rc::new(|_| ());
        let no_run: Rc<dyn Fn(LabRunRequest)> = Rc::new(|_| ());
        let no_coverage: Rc<dyn Fn(LabCoverageRequest)> = Rc::new(|_| ());
        let no_cancel: Rc<dyn Fn()> = Rc::new(|| ());
        let no_save: Rc<dyn Fn(String, String)> = Rc::new(|_, _| ());
        wire_lab(
            &ui,
            lab_state.clone(),
            no_fetch,
            no_run,
            no_coverage,
            no_cancel,
            no_save,
        );
        ui.invoke_lab_library_picked(0);
        assert_eq!(ui.get_lab().name, "OBR");
        assert!(ui.get_lab_library().row_data(0).unwrap().selected);

        ui.invoke_lab_mode_picked(1);
        assert_eq!(ui.get_lab().mode, 1);
        assert_eq!(lab_state.borrow().mode, LabMode::Short);

        ui.invoke_lab_search_changed("ob".into());
        // Search is DEBOUNCED (150ms, so a paste never re-lays the page per
        // keystroke). The filter therefore lands on the debounce tick, not on
        // the keystroke: advance the test backend's MOCK clock past the window
        // and assert the RESULT, which is the contract that matters — the row
        // filter still applies.
        i_slint_backend_testing::mock_elapsed_time(std::time::Duration::from_millis(250));
        slint::platform::update_timers_and_animations();
        assert_eq!(ui.get_lab_library().row_count(), 1);
        // A burst of keystrokes coalesces: only the LAST value is applied, so
        // the filter must end on "ob", never on an intermediate prefix.
        ui.invoke_lab_search_changed("o".into());
        ui.invoke_lab_search_changed("ob".into());
        i_slint_backend_testing::mock_elapsed_time(std::time::Duration::from_millis(250));
        slint::platform::update_timers_and_animations();
        assert_eq!(ui.get_lab_library().row_count(), 1);
        ui.invoke_lab_search_changed("".into());
        i_slint_backend_testing::mock_elapsed_time(std::time::Duration::from_millis(250));
        slint::platform::update_timers_and_animations();
        assert_eq!(ui.get_lab_library().row_count(), 1);

        // KPI placeholders use the legacy tile vocabulary ("--", 8 tiles —
        // no SORTINO tile ever existed), never fabricated numbers.
        let kpis = ui.get_lab_kpis();
        assert_eq!(kpis.row_count(), 8);
        assert!(kpis.row_data(0).unwrap().emphasized);
        assert_eq!(kpis.row_data(0).unwrap().value, "--");

        wire(&ui);
        ui.invoke_nav_selected(ShellScreen::Research);
        assert_eq!(ui.get_active_screen(), ShellScreen::Research);
        assert_eq!(ui.get_screen_title(), "RESEARCH");
        assert!(!ui.get_screen_pending());
        ui.invoke_nav_selected(ShellScreen::Broker);
        assert_eq!(ui.get_active_screen(), ShellScreen::Broker);
        assert!(!ui.get_screen_pending());

        // Reset Zoom action: UI trigger resets centrally-owned Rust state.
        let zoom = Rc::new(RefCell::new(ChartViewportZoom::default()));
        zoom.borrow_mut().set_level(2.5);
        apply_zoom(&ui, &zoom.borrow());
        assert_eq!(ui.get_chart_zoom_label(), "250%");
        wire_zoom(&ui, zoom.clone());
        ui.invoke_reset_zoom();
        assert!(zoom.borrow().is_default());
        assert_eq!(ui.get_chart_zoom_level(), 1.0);
        assert_eq!(ui.get_chart_zoom_label(), "100%");
        // Resetting an already-default viewport is a no-op, still consistent.
        ui.invoke_reset_zoom();
        assert!(zoom.borrow().is_default());
        assert_eq!(ui.get_chart_zoom_label(), "100%");

        // ── Portfolio: Rust view-model drives the responsive screen ──
        // Unconfigured account: truthful empty states, never zero-filled.
        let portfolio_state = Rc::new(RefCell::new(demo_portfolio_state()));
        apply_portfolio(&ui, &portfolio_state.borrow());
        assert_eq!(ui.get_portfolio_account_title(), "ACCOUNT NOT CONFIGURED");
        assert_eq!(ui.get_portfolio_kpis_primary().row_count(), 4);
        assert_eq!(
            ui.get_portfolio_kpis_primary().row_data(0).unwrap().value,
            "Unavailable"
        );
        assert!(!ui.get_portfolio_perf_has_data());
        assert!(!ui.get_portfolio_has_positions());
        assert_eq!(
            ui.get_portfolio_positions_empty_title(),
            "ACCOUNT NOT CONFIGURED"
        );
        assert!(!ui.get_portfolio_alloc_has_data());
        assert_eq!(ui.get_portfolio_active_empty_title(), "ORDERS UNAVAILABLE");
        assert!(!ui.get_portfolio_active_has_rows());
        assert_eq!(ui.get_portfolio_health_label(), "NOT CONFIGURED");
        assert!(!ui.get_portfolio_risk_has_data());
        assert!(ui.get_portfolio_gates().row_count() == 4);

        // Portfolio has a native surface now (this migration slice).
        select(&ui, ShellScreen::Portfolio);
        assert_eq!(ui.get_active_screen(), ShellScreen::Portfolio);
        assert_eq!(ui.get_screen_title(), "PORTFOLIO");
        assert!(!ui.get_screen_pending());

        // Funded account: hierarchy renders in order, one projection pass.
        portfolio_state.replace(demo_portfolio_configured());
        apply_portfolio(&ui, &portfolio_state.borrow());
        assert_eq!(ui.get_portfolio_account_title(), "ACCOUNT CONNECTED");
        assert!(ui
            .get_portfolio_kpis_primary()
            .row_data(0)
            .unwrap()
            .value
            .contains("100,000"));
        assert!(ui.get_portfolio_perf_has_data());
        assert_eq!(ui.get_portfolio_perf_winrate(), "100.0%");
        assert!(ui.get_portfolio_has_positions());
        assert_eq!(ui.get_portfolio_positions().row_count(), 1);
        assert_eq!(
            ui.get_portfolio_positions().row_data(0).unwrap().alloc,
            "1.1%"
        );
        assert_eq!(ui.get_portfolio_positions_count(), "1 open position");
        assert!(ui.get_portfolio_alloc_has_data());
        assert_eq!(
            ui.get_portfolio_allocation().row_data(0).unwrap().symbol,
            "TEST"
        );
        assert_eq!(ui.get_portfolio_health_label(), "HEALTHY");
        assert!(ui.get_portfolio_risk_has_data());
        assert!(ui.get_portfolio_active_has_rows());
        assert_eq!(ui.get_portfolio_orders().row_count(), 1);

        // Interactions mutate Rust state centrally and re-project.
        wire_portfolio(&ui, portfolio_state.clone());
        ui.invoke_portfolio_orders_tab_picked(1);
        assert_eq!(ui.get_portfolio_orders_tab(), 1);
        assert_eq!(portfolio_state.borrow().orders_tab, 1);
        assert!(ui.get_portfolio_active_has_rows());
        ui.invoke_portfolio_orders_tab_picked(0);
        assert_eq!(ui.get_portfolio_orders_tab(), 0);
        ui.invoke_portfolio_position_picked(0);
        assert_eq!(ui.get_portfolio_selected_position(), 0);
        assert_eq!(ui.get_portfolio_detail_symbol(), "TEST");
        assert_eq!(ui.get_portfolio_detail_qty(), "10.00");
        ui.invoke_portfolio_refresh_requested();
        assert_eq!(ui.get_portfolio_detail_symbol(), "TEST");
        // Out-of-range selection is a no-op, never a broken layout.
        ui.invoke_portfolio_position_picked(99);
        assert_eq!(ui.get_portfolio_selected_position(), 0);

        // ── Research breakpoints derive from the content width ──
        ui.window().set_size(slint::PhysicalSize::new(1920, 1080));
        assert!(ui.get_research_wide());
        assert!(ui.get_research_medium());
        // Without a 104px vertical navigation rail, content width equals
        // window width; 1176px is just below the 1180px wide threshold.
        ui.window().set_size(slint::PhysicalSize::new(1176, 800));
        assert!(!ui.get_research_wide());
        assert!(ui.get_research_medium());
        ui.window().set_size(slint::PhysicalSize::new(1024, 640));
        assert!(!ui.get_research_wide());
        assert!(ui.get_research_medium());

        // ── Research viewport matrix (same thread, sequentially: the
        // testing backend owns process-global platform state, so all
        // window assertions live in this one test) ──
        use crate::research_harness_ui::{
            ResearchHarness, ResearchMetric, ResearchSignalRow, ResearchTradeRow,
        };
        let harness = ResearchHarness::new().unwrap();
        // Populated completed shape — content must survive every recomposition.
        harness.set_show_results(true);
        harness.set_state_label("✓ COMPLETED".into());
        harness.set_metrics(
            Rc::new(slint::VecModel::from(vec![
                ResearchMetric {
                    label: "NET P&L".into(),
                    value: "+₹12.00".into(),
                    tone: 2,
                    emphasized: true,
                },
                ResearchMetric {
                    label: "TRADES".into(),
                    value: "4".into(),
                    tone: 1,
                    emphasized: false,
                },
                ResearchMetric {
                    label: "WIN RATE".into(),
                    value: "75.0%".into(),
                    tone: 1,
                    emphasized: false,
                },
            ]))
            .into(),
        );
        harness.set_signals(
            Rc::new(slint::VecModel::from(vec![ResearchSignalRow {
                time: "2024-01-02 09:15:00".into(),
                symbol: "AAA".into(),
                tf: "5m".into(),
                side: "BUY".into(),
                price: "100.00".into(),
                event: "BUY".into(),
                strategy: "OBR".into(),
                exp: "EXP-T1".into(),
            }]))
            .into(),
        );
        harness.set_trades(
            Rc::new(slint::VecModel::from(vec![ResearchTradeRow {
                no: "1".into(),
                entry: "2024-01-02 09:15:00".into(),
                exit: "2024-01-02 10:15:00".into(),
                side: "LONG".into(),
                qty: "10.00".into(),
                pnl: "+120.50".into(),
                reason: "SIGNAL".into(),
                hold: "12".into(),
                pnl_tone: 2,
            }]))
            .into(),
        );
        harness.set_tab(0);
        // Harness widths are CONTENT widths (the shell subtracts the 104px
        // rail first); labels name the corresponding window size.
        // (content-width, height, layout, form-cols, metric-cols, inspector)
        let matrix = [
            (1816, 1080, "wide", 3, 5, true),             // 1920x1080
            (1496, 900, "wide", 3, 5, true),              // 1600x900
            (1336, 900, "wide", 3, 5, true),              // 1440x900
            (1262, 768, "wide", 3, 5, true),              // 1366x768
            (1176, 720, "medium-navigator", 2, 3, false), // 1280x720
            (996, 700, "medium-navigator", 2, 3, false),  // ~1100 window
            (796, 700, "medium-navigator", 2, 3, false),
            (596, 600, "narrow-workspace", 1, 2, false),
            (396, 700, "narrow-workspace", 1, 2, false),
            (256, 640, "narrow-workspace", 1, 2, false), // 360 window
        ];
        for (width, height, layout, form, metric, inspector) in matrix {
            harness.set_wide(width >= 1180);
            harness.set_medium(width >= 760);
            harness.set_inspector_open(false);
            harness.set_narrow_view(0);
            harness
                .window()
                .set_size(slint::PhysicalSize::new(width, height));
            assert_eq!(harness.get_layout_id().as_str(), layout, "{width}x{height}");
            assert_eq!(harness.get_form_cols(), form, "{width}x{height}");
            assert_eq!(harness.get_metric_cols(), metric, "{width}x{height}");
            assert_eq!(harness.get_inspector_shown(), inspector, "{width}x{height}");
            // Populated content survives every recomposition, unclipped by
            // construction (scroll regions own overflow, never fixed heights).
            assert_eq!(harness.get_metrics().row_count(), 3);
            assert_eq!(harness.get_signals().row_count(), 1);
            assert_eq!(harness.get_trades().row_count(), 1);
        }
        // Medium drawer and narrow tabs recompose on demand — never squeeze.
        harness.set_wide(false);
        harness.set_medium(true);
        harness.set_inspector_open(true);
        assert!(harness.get_inspector_shown());
        harness.set_medium(false);
        harness.set_narrow_view(2);
        assert_eq!(harness.get_layout_id().as_str(), "narrow-inspector");
        assert!(harness.get_inspector_shown());
        harness.set_narrow_view(1);
        assert_eq!(harness.get_layout_id().as_str(), "narrow-navigator");
        assert!(!harness.get_inspector_shown());

        // ── LIVE: backend facts drive every displayed verdict ──
        // Production tier derivation (LiveTiers at window level): with
        // top navigation (0 px rail), content width equals window width.
        ui.window().set_size(slint::PhysicalSize::new(1920, 1080));
        assert!(ui.get_live_dock_inspector());
        assert!(ui.get_live_bar_extended());
        assert!(ui.get_live_bar_secondary());
        assert!(ui.get_live_blotter_side());
        assert!(ui.get_live_tall_inspector());
        // The inspector CLIPS its content, so its width tracks the content
        // minimum (440 px floor / 520 px cap) rather than a tighter visual
        // preference — at 1920x1080 @150% a 400 px cap cut the right-hand
        // VALUE column off-frame.
        assert!((ui.get_live_inspector_w() - 520.0).abs() < 1.0); // capped
                                                                  // 1176 fits the CORE cards only. The old thresholds (1120/1040) let
                                                                  // five then seven cards render here, and every one of them elided
                                                                  // ("NOT CONF…", "MARKET D…", "CONNECT…") because the bar cannot hold
                                                                  // seven 150px cards plus the mode selector, the transport group and
                                                                  // the chrome in 1176px. The thresholds are now computed from those
                                                                  // widths in LiveTiers, so the honest answer here is core-only.
                                                                  //
                                                                  // The size is also read back: the testing backend applies `set_size`
                                                                  // lazily, so a binding can still be evaluating against the PREVIOUS
                                                                  // width unless something forces the resize to settle. Reading it here
                                                                  // is what makes every tier assertion below deterministic instead of
                                                                  // order-dependent — without it these assertions pass or fail based on
                                                                  // which size was set first.
        ui.window().set_size(slint::PhysicalSize::new(1176, 720));
        assert_eq!(ui.window().size().width, 1176);
        assert!(ui.get_live_dock_inspector()); // 1176 ≥ 440 + 440 + 30
        assert!(ui.get_live_bar_core());
        assert!(!ui.get_live_bar_secondary()); // needs 1286
        assert!(!ui.get_live_bar_extended()); // needs 1602
        assert!(!ui.get_live_blotter_side()); // workspace 696 < 780
        assert!(!ui.get_live_tall_inspector()); // 720 − 50 − 24 < 720
        ui.window().set_size(slint::PhysicalSize::new(1024, 640));
        assert_eq!(ui.window().size().width, 1024);
        assert!(ui.get_live_dock_inspector()); // 1024 ≥ 440 + 440 + 30
        assert!(!ui.get_live_bar_secondary()); // 1024 < 1286 — cards fold away
        assert!(!ui.get_live_bar_extended());
        assert!(ui.get_live_bar_core()); // HALT spine + mode stay
                                         // The watchlist header cannot hold nine chips plus the search box in
                                         // the 564px workspace a docked 440px inspector leaves at 1024, so the
                                         // chips must take their own scrollable strip — never a clipped row.
        assert!(!ui.get_live_chips_inline());
        assert!(
            (ui.get_live_inspector_w() - 440.0).abs() < 1.0,
            "inspector holds its usable floor"
        );
        let live_state = Rc::new(RefCell::new(demo_live_state()));
        apply_live(&ui, &live_state.borrow());
        select(&ui, ShellScreen::Live);
        // LIVE has a native surface now (this migration slice).
        assert!(!ui.get_screen_pending());
        assert_eq!(ui.get_active_screen(), ShellScreen::Live);
        let bar = ui.get_live_bar();
        assert_eq!(bar.exec_label, "● ENABLED");
        assert_eq!(bar.broker_label, "NOT CONFIGURED");
        assert_eq!(bar.conn_label, "Connection: N/A");
        let setup = ui.get_live_setup();
        assert_eq!(setup.session_label, "● STOPPED");
        assert!(!setup.can_start); // bridge not wired: no fake run affordance
        assert!(!setup.can_stop);
        let gates = ui.get_live_gates();
        assert_eq!(gates.row_count(), 10);
        assert_eq!(
            gates.row_data(0).unwrap().reason,
            "live gate off: LIVE_TRADING_ENABLED; live gate off: BROKER_LIVE_ENABLED"
        );
        // Start blockers are visible lines, not hidden behind a dead button.
        let blockers = ui.get_live_blockers();
        assert!(blockers.row_count() >= 3);
        // Empty tables stay empty — never invented rows or zero-filled P&L.
        assert_eq!(ui.get_live_positions().row_count(), 0);
        assert_eq!(ui.get_live_orders().row_count(), 0);
        assert!(ui.get_live_stats().row_data(0).unwrap().value == "N/A");
        assert_eq!(ui.get_live_market().state_label, "NO DATA");

        wire_live(&ui, live_state.clone());
        // Boot carries no universe (registry-owned, backend-fed) — the
        // watchlist fills when the first backend snapshot lands.
        assert_eq!(ui.get_live_symbols().row_count(), 0);
        live_state.borrow_mut().apply_snapshot(&serde_json::json!({
            "strategy": {"id": "OBR C1C4"},
            "available_strategies": ["OBR C1C4"],
            "available_symbols": ["NSE:KAYNES", "NSE:TCS"],
            "selected_symbols": [],
            "quotes": [
                {"symbol": "NSE:KAYNES", "ltp": 7234.8, "change_pct": 1.25,
                 "status": "AVAILABLE"},
                {"symbol": "NSE:TCS", "ltp": null, "change_pct": null,
                 "status": "NO MARKET DATA"},
            ],
        }));
        refresh_live(&ui.as_weak(), &live_state);
        // Watchlist filter keeps real indices; toggling selects the store row.
        ui.invoke_live_symbol_filter_changed("kaynes".into());
        let symbols = ui.get_live_symbols();
        assert_eq!(symbols.row_count(), 1);
        let kaynes = symbols.row_data(0).unwrap();
        assert_eq!(kaynes.name, "NSE:KAYNES");
        assert_eq!(kaynes.ltp, "7,234.80");
        assert_eq!(kaynes.change, "+1.25%");
        assert_eq!(kaynes.status, "AVAILABLE");
        ui.invoke_live_symbol_toggled(kaynes.real_index);
        assert!(ui.get_live_symbols().row_data(0).unwrap().checked);
        assert_eq!(live_state.borrow().checked_symbols(), vec!["NSE:KAYNES"]);
        ui.invoke_live_symbol_filter_changed("".into());
        // Category chips filter the real stream; Clear drops UI history only.
        ui.invoke_live_event_type_picked("ORDERS".into());
        assert_eq!(live_state.borrow().event_category, "ORDERS");
        ui.invoke_live_clear_events();
        assert!(live_state.borrow().events.is_empty());

        // WS CONNECTION status indicator reflects true WebSocket facts
        let mut ws_live = demo_live_state();
        ws_live.websocket.status = "CONNECTED".into();
        ws_live.websocket.latency_ms = Some(24.0);
        ws_live.websocket.last_tick_time = "14:22:10".into();
        apply_live(&ui, &ws_live);
        let ws_card = ui.get_live_ws();
        assert_eq!(ws_card.status, "CONNECTED");
        assert_eq!(ws_card.tone, 1);
        assert_eq!(ws_card.latency, "24 ms");
        assert_eq!(ws_card.last_tick, "14:22:10");

        // Reconnecting state with error message
        ws_live.websocket.status = "RECONNECTING".into();
        ws_live.websocket.last_error = "link lost - retrying in 2s".into();
        apply_live(&ui, &ws_live);
        let ws_card = ui.get_live_ws();
        assert_eq!(ws_card.status, "RECONNECTING");
        assert_eq!(ws_card.tone, 2);
        assert_eq!(ws_card.last_error, "link lost - retrying in 2s");

        // Disconnected state
        ws_live.websocket.status = "DISCONNECTED".into();
        apply_live(&ui, &ws_live);
        let ws_card = ui.get_live_ws();
        assert_eq!(ws_card.status, "DISCONNECTED");
        assert_eq!(ws_card.tone, 3);

        // Engine uptime timer: the clock derives ONLY from the backend's
        // authoritative start epoch — a new run ships a new epoch and the
        // clock re-derives from it; no epoch, no invented time.
        let mut timed = demo_live_state_running();
        let wall_now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        timed.start_epoch_secs = Some(wall_now - 755.0);
        apply_live(&ui, &timed);
        let strat = ui.get_live_active_strat();
        assert!(strat.engine_running);
        assert!(
            strat.engine_clock == "00:12:35" || strat.engine_clock == "00:12:36",
            "uptime must be HH:MM:SS from the backend epoch, got {}",
            strat.engine_clock
        );
        // Stop drops the lamp and the clock in ONE projection.
        timed.session = live::SessionStatus::Stopped;
        timed.start_epoch_secs = None;
        apply_live(&ui, &timed);
        let strat = ui.get_live_active_strat();
        assert!(!strat.engine_running);
        assert_eq!(strat.engine_clock, "", "a stopped engine carries no clock");

        // LIVE mode intent is fail-closed while venue gates block (non-host
        // path says so outright; the host path asks the backend instead).
        let mut local = demo_live_state();
        local.set_mode(live::ExecMode::Live);
        assert_eq!(local.mode, live::ExecMode::Backtest);
        assert!(local.action_note.unwrap().contains("LIVE refused"));
        ui.invoke_live_mode_picked(2);
        assert_eq!(live_state.borrow().mode, live::ExecMode::Backtest); // backend decides
        assert!(ui.get_live_bar().note.contains("awaiting backend"));

        // Quantity edits validate centrally; garbage keeps the old value.
        ui.invoke_live_quantity_edited("25".into());
        assert_eq!(live_state.borrow().quantity, 25.0);
        ui.invoke_live_quantity_edited("abc".into());
        assert_eq!(live_state.borrow().quantity, 25.0);
        assert!(ui.get_live_bar().note.contains("invalid quantity"));

        // CONFIGURE BROKER is navigation intent — shell switches screens.
        ui.invoke_live_configure_broker();
        assert_eq!(ui.get_active_screen(), ShellScreen::Broker);
        select(&ui, ShellScreen::Live);
        use crate::live_harness_ui::{LiveBar, LiveHarness, LiveMarket, LiveSetup};
        init_backend();
        let harness = LiveHarness::new().unwrap();
        // Representative NOT-CONFIGURED desktop (empty tables): the honest
        // idle shape — content must survive every recomposition tier.
        harness.set_bar(LiveBar {
            mode: 0,
            broker_label: "NOT CONFIGURED".into(),
            broker_tone: 0,
            conn_label: "Connection: N/A".into(),
            conn_tone: 0,
            strategy_label: "—".into(),
            strategy_tone: 0,
            strategy_sub: "".into(),
            risk_label: "READY".into(),
            risk_tone: 1,
            risk_sub: "".into(),
            recon_label: "NOT CONFIGURED".into(),
            recon_tone: 0,
            recon_sub: "Positions: N/A | Orders: N/A".into(),
            exec_label: "● ENABLED".into(),
            exec_tone: 1,
            inspector_open: false,
            note: String::default().into(),
            note_tone: 0,
            capital_broker_name: "BROKER".into(),
            capital_value: "Unavailable".into(),
            capital_sub: "Not configured".into(),
            capital_status: "NOT CONFIGURED".into(),
            capital_tone: 0,
            capital_last_updated: "--:--:--".into(),
        });
        harness.set_setup(LiveSetup {
            quantity: "0.00".into(),
            session_label: "● STOPPED".into(),
            session_tone: 0,
            can_start: false,
            start_clickable: false,
            can_stop: false,
            needs_live_confirm: false,
            confirmed_live: false,
            confirm_dialog_open: false,
            symbol_total: "527 symbols (OBR C1C4)".into(),
            stock_universe: Rc::new(slint::VecModel::from(Vec::<slint::SharedString>::new()))
                .into(),
            universe_exchange: "NSE".into(),
            pending_start: false,
            pending_stop: false,
            daily_auto_status: 0,
            daily_auto_enabled: false,
            lifecycle_stage: "".into(),
            lifecycle_detail: "".into(),
            lifecycle_done: 0,
            lifecycle_total: 0,
        });
        harness.set_market(LiveMarket {
            has_data: false,
            state_label: "NO DATA".into(),
            tone: 0,
            title: "NO MARKET DATA".into(),
            detail: "Symbol: — · Timeframe: 15m".into(),
            header: "— 15m".into(),
            feed_label: "".into(),
            feed_tone: 0,
            updated_label: "".into(),
        });
        harness.set_inspector_open(true);

        // The desktop size ladder, smallest shell window through 4K, ASCENDING so
        // the monotonicity assertion below means what it says. NO tier is
        // written here: each row is DRIVEN with the tiers the harness
        // derives from LiveTiers itself (`derived-*`), so the test can never
        // disagree with production the way the old hardcoded 760/1040/1120/
        // 1240 table did.
        let matrix: [(u32, u32); 19] = [
            (360, 640),
            (480, 640),
            (640, 700),
            (800, 640),
            (860, 640),
            (900, 680),
            (960, 640),
            (980, 680),
            (1024, 640),
            (1024, 700),
            (1150, 800),
            (1280, 720),
            (1280, 1024),
            (1366, 768),
            (1440, 900),
            (1600, 900),
            (1920, 1080),
            (2560, 1440),
            (3840, 2160),
        ];
        let mut previous_workspace: Option<f64> = None;
        for (width, height) in matrix {
            harness
                .window()
                .set_size(slint::PhysicalSize::new(width, height));
            // Slint windows have a platform minimum; only assert sizes the
            // platform honored.
            let applied = harness.window().size();
            if applied.width < width {
                continue;
            }
            // Production's decisions for this exact width, read from LiveTiers.
            let docked = harness.get_derived_dock();
            let inspector_w = harness.get_derived_inspector_w() as f64;
            let workspace_w = harness.get_derived_workspace_w() as f64;
            harness.set_tier_dock(docked);
            harness.set_tier_core(harness.get_derived_core());
            harness.set_tier_secondary(harness.get_derived_secondary());
            harness.set_tier_extended(harness.get_derived_extended());
            harness.set_tier_blotter(harness.get_derived_blotter());
            harness.set_tier_chips_inline(harness.get_derived_chips_inline());
            harness.set_tier_tall(applied.height as f64 >= 720.0);
            harness.set_tier_inspector_w(inspector_w as f32);

            // THE invariant, at every single size: whenever the inspector is
            // shown docked, the workspace still receives its declared 440px
            // floor. This is the assertion that makes clipping structurally
            // impossible instead of a visual accident.
            assert!(harness.get_show_inspector(), "{width}x{height}");
            assert_eq!(harness.get_drawer_open(), !docked, "{width}x{height}");
            if docked {
                assert!(
                    workspace_w >= 440.0,
                    "{width}x{height}: docked workspace {workspace_w} below its 440px floor"
                );
                // Monotonic in width: a wider viewport never starves the
                // workspace, so growing the window can only reveal more.
                if let Some(previous) = previous_workspace {
                    assert!(
                        workspace_w >= previous,
                        "{width}x{height}: workspace shrank as the viewport grew"
                    );
                }
                previous_workspace = Some(workspace_w);
            }
            // The two adaptive workspace regions must agree with the tier they
            // were driven with (a stale binding is how the chips and the tab
            // bar stayed in their clipped wide form).
            assert_eq!(
                harness.get_blotters_compact(),
                !harness.get_derived_blotter(),
                "{width}x{height}: blotter compaction must follow its tier"
            );
            assert_eq!(
                harness.get_chips_inline(),
                harness.get_derived_chips_inline(),
                "{width}x{height}: chip row must follow its tier"
            );
            // Every bar tier is monotone in width: a wider viewport can add a
            // card group but must never remove one.
            if width > 1024 {
                assert!(harness.get_derived_core(), "{width}x{height}: core bar");
                assert!(
                    harness.get_derived_secondary() <= harness.get_derived_core(),
                    "{width}x{height}: secondary must imply core"
                );
                assert!(
                    harness.get_derived_extended() <= harness.get_derived_secondary(),
                    "{width}x{height}: extended must imply secondary"
                );
            }
        }

        // Collapse, never squeeze: closing the inspector returns the full
        // width to the workspace at ANY tier.
        harness.set_inspector_open(false);
        assert!(!harness.get_show_inspector());
        assert!(!harness.get_drawer_open());
        harness.set_inspector_open(true);
        assert!(harness.get_show_inspector());

        // With real bars the blotter keeps its tall tier (§8) —
        // the same screen, data-driven, no mode switch. The tiers are harness
        // INPUTS (app.slint drives them from the window), so they must be
        // re-driven for the size under assertion — the matrix above left them
        // at its last (360x640) row.
        harness.set_market(LiveMarket {
            has_data: true,
            state_label: "READY".into(),
            tone: 1,
            title: "RELIANCE · 15m".into(),
            detail: "500 bars · source: market store (SQLite)".into(),
            header: "RELIANCE 15m".into(),
            feed_label: "FEED: LOCAL TAIL".into(),
            feed_tone: 2,
            updated_label: "13:00:05".into(),
        });
        // The LIVE chart is gone, so there is no `chart-h` to assert any
        // more — that out-property was dead. What must still hold at BOTH a
        // tall and a short viewport is the structural one: the workspace keeps
        // its floor and the adaptive regions follow their tier, so no region
        // can void or clip because the page got shorter.
        for (w, h) in [(1600u32, 900u32), (1600, 620), (1280, 560)] {
            harness.window().set_size(slint::PhysicalSize::new(w, h));
            harness.set_tier_dock(harness.get_derived_dock());
            harness.set_tier_core(harness.get_derived_core());
            harness.set_tier_secondary(harness.get_derived_secondary());
            harness.set_tier_extended(harness.get_derived_extended());
            harness.set_tier_blotter(harness.get_derived_blotter());
            harness.set_tier_chips_inline(harness.get_derived_chips_inline());
            harness.set_tier_tall(harness.window().size().height as f64 >= 720.0);
            harness.set_tier_inspector_w(harness.get_derived_inspector_w() as f32);
            assert!(harness.get_show_inspector(), "{w}x{h}");
            if harness.get_derived_dock() {
                assert!(
                    harness.get_derived_workspace_w() >= 440.0,
                    "{w}x{h}: workspace floor must hold with market data present"
                );
            }
            assert_eq!(
                harness.get_chips_inline(),
                harness.get_derived_chips_inline(),
                "{w}x{h}: chip tier must track the size with data present"
            );
        }

        select(&ui, ShellScreen::Broker);
        assert!(!ui.get_screen_pending());

        // Chart interaction fast path (same single window: Slint's testing
        // backend owns one process-global clock/platform). A vertical drag
        // paints locally without an overlay recompile; a horizontal pan still
        // requests one; a wheel burst changes state synchronously without
        // per-notch geometry churn.
        {
            let mut chart_state = market::MarketState::default();
            let bars: Vec<market::MarketBar> = (0..400)
                .map(|i| market::MarketBar {
                    time: format!("2024-01-02T09:{:02}:00", i % 60),
                    open: 100.0 + i as f64 * 0.01,
                    high: 101.0 + i as f64 * 0.01,
                    low: 99.0 + i as f64 * 0.01,
                    close: 100.5 + i as f64 * 0.01,
                    volume: 1000.0,
                })
                .collect();
            chart_state.set_bars("TEST", "15m", "NSE", bars);
            let chart_state = Rc::new(RefCell::new(chart_state));
            let noop_fetch = Rc::new(|_: Option<String>, _: Option<String>| {})
                as Rc<dyn Fn(Option<String>, Option<String>)>;
            let noop_string = Rc::new(|_: String| {}) as Rc<dyn Fn(String)>;
            let writer = ui_settings::SettingsWriter::new(
                std::env::temp_dir().join("vayren-chart-interaction-test.json"),
            );
            wire_market_with_settings(
                &ui,
                chart_state.clone(),
                noop_fetch,
                noop_string.clone(),
                noop_string,
                Rc::new(|_: usize, _: usize| {}) as Rc<dyn Fn(usize, usize)>,
                writer,
            );

            chart_counters::reset();
            ui.invoke_market_drag_start(0.5, 0.5);
            ui.invoke_market_drag_move(0.5, 0.3);
            ui.invoke_market_drag_end();
            assert!(chart_state.borrow().price_manual.is_some());
            // DragMove is frame-coalesced (leading-edge repaint timer); DragEnd flushes once synchronously.
            assert_eq!(chart_counters::refreshes(), 1);
            assert_eq!(
                chart_counters::dispatches(),
                0,
                "vertical-only drag must not recompile overlays"
            );

            chart_counters::reset();
            ui.invoke_market_drag_start(0.5, 0.3);
            ui.invoke_market_drag_move(0.65, 0.3);
            ui.invoke_market_drag_end();
            assert_ne!(chart_state.borrow().first, 0.0);
            assert!(
                chart_counters::dispatches() >= 1,
                "horizontal pan must refresh backend overlays"
            );

            chart_counters::reset();
            let before_count = chart_state.borrow().count;
            let before_first = chart_state.borrow().first;
            // Six alternating notches: every input lands, and the round trip
            // restores the exact anchor/window (no lost or doubled delta).
            for steps in [1.0f32, -1.0, 1.0, -1.0, 1.0, -1.0] {
                ui.invoke_market_wheel_zoom(0.5, steps);
            }
            assert_eq!(chart_state.borrow().count, before_count);
            assert!((chart_state.borrow().first - before_first).abs() < 1e-6);
            assert_eq!(
                chart_counters::refreshes(),
                0,
                "wheel state lands without synchronous geometry churn"
            );
            assert!(
                chart_counters::dispatches() >= 1,
                "a wheel burst still schedules one debounced overlay recompile"
            );
        }
    }
    #[test]
    fn lab_run_request_gathers_backend_echoes() {
        let mut state = demo_lab_state();
        // No selection → honestly no request (RUN stays disabled).
        state.selected = None;
        assert!(LabRunRequest::gather(&state).is_none());
        // Selection + backend echoes → a complete request.
        state.selected = Some(0);
        state.engine_wired = true;
        state.universe_symbols = vec!["RELIANCE".into(), "TCS".into()];
        state.universe_selected = vec!["TCS".into()];
        state.timeframes = vec!["15m".into(), "1h".into()];
        state.timeframe_index = 1;
        state.cfg_dates_start = "2026-01-01".into();
        state.cfg_dates_end = "2026-06-10".into();
        state.cfg_capital = "₹10,00,000".into();
        let request = LabRunRequest::gather(&state).expect("request");
        assert_eq!(request.strategy, "OBR");
        assert_eq!(request.symbols, vec!["TCS".to_string()]);
        assert_eq!(request.timeframe, "1h");
        assert_eq!(request.start, "2026-01-01");
        assert_eq!(request.end, "2026-06-10");
        assert_eq!(request.capital, 1000000.0);
        assert_eq!(request.mode, "buy");
        // Unknown symbols in the applied echo can never be queued, and a CSV
        // echo is NOT a fallback source for a run request.
        state.universe_selected = vec!["BOGUS".into()];
        state.cfg_universe_csv = "RELIANCE, BOGUS".into();
        assert!(LabRunRequest::gather(&state).is_none());
    }

    #[test]
    fn lab_run_uses_only_the_two_acknowledged_symbols_out_of_523() {
        let mut state = demo_lab_state();
        state.engine_wired = true;
        state.selected = Some(0);
        state.universe_symbols = (0..523).map(|i| format!("NSE:S{i:03}")).collect();
        // Only two are applied; the other 521 are merely AVAILABLE.
        state.universe_selected = vec!["NSE:S000".into(), "NSE:S001".into()];
        state.timeframes = vec!["30m".into()];
        state.timeframe_index = 0;
        state.cfg_dates_start = "2026-08-03".into();
        state.cfg_dates_end = "2026-08-17".into();
        state.cfg_capital = "10000".into();
        let request = LabRunRequest::gather(&state).expect("request");
        assert_eq!(request.symbols.len(), 2);
        assert_eq!(request.symbols, vec!["NSE:S000", "NSE:S001"]);
    }

    #[test]
    fn lab_capital_parses_display_echoes() {
        assert_eq!(parse_capital("₹10,00,000"), Some(1000000.0));
        assert_eq!(parse_capital("1000000"), Some(1000000.0));
        assert_eq!(parse_capital(""), None);
        assert_eq!(parse_capital("—"), None);
    }

    #[test]
    fn an_unusable_capital_keeps_run_disabled_instead_of_sending_zero() {
        // Fail-OPEN that was: an unparseable capital became 0.0 and the
        // backend ran a backtest on zero starting equity, producing a
        // 100%-shaped equity curve that reads as an enormous return.
        let mut state = demo_lab_state();
        state.engine_wired = true;
        state.selected = Some(0);
        state.universe_symbols = vec!["RELIANCE".into()];
        state.universe_selected = vec!["RELIANCE".into()];
        state.timeframes = vec!["15m".into()];
        state.timeframe_index = 0;
        state.cfg_dates_start = "2026-01-01".into();
        state.cfg_dates_end = "2026-06-10".into();

        for bad in ["", "—", "abc", "0", "-5000"] {
            state.cfg_capital = bad.to_string();
            assert!(
                LabRunRequest::gather(&state).is_none(),
                "capital {bad:?} must not produce a run request"
            );
        }

        // A real positive amount works.
        state.cfg_capital = "₹10,00,000".into();
        let request = LabRunRequest::gather(&state).expect("valid capital runs");
        assert_eq!(request.capital, 1000000.0);

        // The select request carries the same validation, so a bad capital
        // cannot echo 0.0 back into the workspace and wipe the real value.
        state.cfg_capital = "—".into();
        assert!(LabSelectRequest::gather(&state).is_none());
    }

    #[test]
    fn lab_select_request_preserves_workspace_config() {
        // End-to-end user flow proof (Rust side): open Lab → pick strategy →
        // universe search/select/apply → timeframe → dates → capital →
        // direction → the select AND run requests carry exactly that config,
        // so neither a strategy switch nor the run can use stale values.
        let mut state = demo_lab_state();
        state.engine_wired = true;
        state.universe_symbols = vec!["RELIANCE".into(), "TCS".into(), "INFY".into()];
        state.universe_selected = vec!["RELIANCE".into()];
        state.timeframes = vec!["5m".into(), "15m".into(), "1h".into()];
        state.timeframe_index = 1;
        assert!(state.interaction_select(0));
        state.interaction_symopen();
        state.interaction_symsearch("tcs");
        state.interaction_symtoggle("TCS");
        state.interaction_symsearch("");
        state.interaction_symapply();
        // Apply does not become applied until the backend acknowledges it.
        state.apply_universe_ack(&["RELIANCE".into(), "TCS".into()], "OBR", true, "", Some(1));
        state.interaction_timeframe("1h");
        state.interaction_dates("2024-01-01", "2024-03-31");
        state.interaction_capital("500000");
        state.interaction_mode(LabMode::Short);
        let select = LabSelectRequest::gather(&state).expect("select request");
        assert_eq!(select.strategy, "OBR");
        assert_eq!(
            select.symbols,
            vec!["NSE:RELIANCE".to_string(), "NSE:TCS".to_string()]
        );
        assert_eq!(select.timeframe, "1h");
        assert_eq!(select.start, "2024-01-01");
        assert_eq!(select.end, "2024-03-31");
        assert_eq!(select.capital, 500000.0);
        assert_eq!(select.mode, "sell");
        let run = LabRunRequest::gather(&state).expect("run request");
        assert_eq!(run.symbols, select.symbols);
        assert_eq!(run.timeframe, select.timeframe);
        assert_eq!(run.start, select.start);
        assert_eq!(run.end, select.end);
        assert_eq!(run.capital, select.capital);
        assert_eq!(run.mode, select.mode);
    }

    #[test]
    fn apply_live_reuses_vecmodels_and_clock_tick_preserves_watchlist() {
        init_test_backend();
        let ui = AppWindow::new().expect("window");
        let mut state = demo_live_state_running();
        state.apply_snapshot(&serde_json::json!({
            "quotes": [{
                "symbol": "NSE:RELIANCE",
                "clean_symbol": "RELIANCE",
                "ltp": 2500.0,
                "change_pct": 1.2,
                "status": "READY"
            }]
        }));
        state.test_clock = Some("10:00:00 IST".into());

        apply_live(&ui, &state);
        assert_eq!(ui.get_live_watchlist().row_count(), 1);
        assert_eq!(ui.get_live_footer().clock.as_str(), "10:00:00 IST");

        // Second apply_live with a price change mutates the existing VecModel
        // in place instead of replacing it, keeping row widgets & animations intact.
        let model_before = ui.get_live_watchlist();
        let ptr_before = model_before
            .as_any()
            .downcast_ref::<slint::VecModel<LiveWatchlistRow>>()
            .unwrap() as *const slint::VecModel<LiveWatchlistRow>;
        state.apply_snapshot(&serde_json::json!({
            "quotes": [{
                "symbol": "NSE:RELIANCE",
                "clean_symbol": "RELIANCE",
                "ltp": 2505.0,
                "change_pct": 1.4,
                "status": "READY"
            }]
        }));
        apply_live(&ui, &state);
        let model_after = ui.get_live_watchlist();
        let ptr_after = model_after
            .as_any()
            .downcast_ref::<slint::VecModel<LiveWatchlistRow>>()
            .unwrap() as *const slint::VecModel<LiveWatchlistRow>;
        assert_eq!(ptr_before, ptr_after);
        let after_row = model_after.row_data(0).unwrap();
        assert_eq!(after_row.ltp.as_str(), "2505.00");
        assert!(after_row.tick_trigger > 0);

        // Clock tick updates clock without touching watchlist rows.
        state.test_clock = Some("10:00:01 IST".into());
        apply_live_clock_tick(&ui, &state);
        assert_eq!(ui.get_live_footer().clock.as_str(), "10:00:01 IST");
        assert_eq!(
            ui.get_live_watchlist().row_data(0).unwrap().ltp.as_str(),
            "2505.00"
        );

        // Startup banner & Retry recovery bindings: error banner is visible and
        // interactive on timeout/failure, Retry clears error back to loading,
        // and Ready hides the banner cleanly.
        let mut banner = crate::startup::StartupBannerState::loading(1, "Starting…");
        crate::startup::apply_startup_banner(&ui, &banner);
        assert!(ui.get_startup_banner_visible());
        assert!(!ui.get_startup_banner_error());
        assert!(!ui.get_startup_retry_enabled());

        assert!(banner.apply_error(1, "backend produced no response within 120s"));
        crate::startup::apply_startup_banner(&ui, &banner);
        assert!(ui.get_startup_banner_visible());
        assert!(ui.get_startup_banner_error());
        assert!(ui.get_startup_retry_enabled());
        assert!(ui.get_startup_banner_message().as_str().contains("120s"));

        let retried = Rc::new(RefCell::new(false));
        let retried_cb = retried.clone();
        ui.on_startup_retry_requested(move || {
            *retried_cb.borrow_mut() = true;
        });
        ui.invoke_startup_retry_requested();
        assert!(*retried.borrow());

        assert!(banner.apply_ready(1));
        crate::startup::apply_startup_banner(&ui, &banner);
        assert!(!ui.get_startup_banner_visible());
        assert!(!ui.get_startup_retry_enabled());
    }

    #[test]
    fn market_incremental_selection_watchlist_tick_and_countdown_preserve_models() {
        i_slint_backend_testing::init_no_event_loop();
        let ui = AppWindow::new().expect("AppWindow");
        let mut state = market::MarketState::default();
        state.symbols = vec![
            market::WatchEntry {
                symbol: "AAA".to_string(),
                price: Some(100.0),
                change_pct: Some(1.0),
                trend: vec![99.0, 100.0],
            },
            market::WatchEntry {
                symbol: "BBB".to_string(),
                price: Some(200.0),
                change_pct: Some(-0.5),
                trend: vec![201.0, 200.0],
            },
        ];
        state.set_bars("AAA", "15m", "NSE", Vec::new());
        apply_market(&ui, &state);

        use slint::Model;
        let ptr_before = ui
            .get_market_watch_rows()
            .as_any()
            .downcast_ref::<slint::VecModel<MarketWatchRow>>()
            .unwrap() as *const slint::VecModel<MarketWatchRow>;

        state.apply(market::MarketAction::SelectSymbol("BBB".into()));
        apply_market_selection(&ui, &state);

        let ptr_after = ui
            .get_market_watch_rows()
            .as_any()
            .downcast_ref::<slint::VecModel<MarketWatchRow>>()
            .unwrap() as *const slint::VecModel<MarketWatchRow>;
        assert_eq!(ptr_before, ptr_after, "selection reuses VecModel in place");
        assert!(!ui.get_market_watch_rows().row_data(0).unwrap().selected);
        assert!(ui.get_market_watch_rows().row_data(1).unwrap().selected);

        state.symbols[1].price = Some(212.5);
        state.symbols[1].change_pct = Some(6.25);
        apply_market_watchlist_tick(&ui, &state, "BBB");
        assert_eq!(
            ui.get_market_watch_rows()
                .row_data(1)
                .unwrap()
                .change
                .as_str(),
            "+6.25%"
        );

        state.set_bars(
            "BBB",
            "15m",
            "NSE",
            vec![market::MarketBar {
                time: "2026-12-07 09:15:00".to_string(),
                open: 210.0,
                high: 213.0,
                low: 209.0,
                close: 212.5,
                volume: 1000.0,
            }],
        );
        state.live_market_open = false;
        state.live_conn_state = "CLOSED".to_string();
        apply_market_countdown(&ui, &state);
        assert!(ui.get_market_countdown_visible());
        assert_eq!(ui.get_market_countdown_text().as_str(), "CLOSED");
    }

    #[test]
    fn volume_subpane_slint_wiring_resize_hide_remove_and_unverified() {
        i_slint_backend_testing::init_no_event_loop();
        let ui = AppWindow::new().expect("AppWindow");
        let state = std::rc::Rc::new(std::cell::RefCell::new(market::MarketState::default()));
        {
            let mut st = state.borrow_mut();
            st.ensure_default_volume();
            st.set_bars(
                "SAGILITY",
                "15m",
                "BSE",
                vec![
                    market::MarketBar {
                        time: "2026-12-07 09:15:00".to_string(),
                        open: 45.0,
                        high: 46.0,
                        low: 44.5,
                        close: 45.8,
                        volume: 24150.0,
                    },
                    market::MarketBar {
                        time: "2026-12-07 09:30:00".to_string(),
                        open: 45.8,
                        high: 46.5,
                        low: 45.2,
                        close: 45.4,
                        volume: 6600.0,
                    },
                ],
            );
            st.apply(market::MarketAction::AddIndicator("OBR C1C4".to_string()));
        }

        let dispatches = std::rc::Rc::new(std::cell::RefCell::new(Vec::<String>::new()));
        let d_cb = dispatches.clone();
        let settings_path =
            std::env::temp_dir().join("vayren_vol_subpane_slint_test_settings.json");
        let _ = std::fs::remove_file(&settings_path);
        let writer = ui_settings::SettingsWriter::new(settings_path.clone());
        wire_market_with_settings(
            &ui,
            state.clone(),
            Rc::new(|_, _| {}),
            Rc::new(|_| {}),
            Rc::new(move |wire| d_cb.borrow_mut().push(wire)),
            Rc::new(|_, _| {}),
            writer,
        );
        apply_market(&ui, &state.borrow());

        assert!(ui.get_market_volume_attached());
        assert!(ui.get_market_volume_visible());
        assert_eq!(ui.get_market_volume_pane_height(), 92.0);
        // Top-left Price overlay bar lists only non-Volume indicators (no duplicate Volume row).
        use slint::Model;
        assert_eq!(ui.get_market_overlay_indicator_rows().row_count(), 1);
        assert_eq!(
            ui.get_market_overlay_indicator_rows()
                .row_data(0)
                .unwrap()
                .name
                .as_str(),
            "OBR C1C4"
        );
        assert_eq!(ui.get_market_indicator_rows().row_count(), 2);

        // Drag splitter resize + end queues pane_height override.
        ui.invoke_market_volume_resize(144.0);
        assert_eq!(ui.get_market_volume_pane_height(), 144.0);
        ui.invoke_market_volume_resize_end();
        assert!(dispatches
            .borrow()
            .iter()
            .any(|w| w == "indicator:params:Vol:{\"pane_height\":144}"));

        // Crosshair over Volume pane syncs X without fake price badge.
        ui.invoke_market_hover_volume_moved(0.15, 0.5);
        assert!(ui.get_market_has_hover());
        assert!(ui.get_market_hover_in_volume());
        assert!(ui.get_market_hover_price().as_str().is_empty());

        // Hide -> visible=false while attached=true; Remove -> attached=false.
        ui.invoke_market_toggle_indicator_visible("Vol".into());
        assert!(ui.get_market_volume_attached());
        assert!(!ui.get_market_volume_visible());
        ui.invoke_market_remove_indicator("Vol".into());
        assert!(!ui.get_market_volume_attached());
        assert!(!ui.get_market_volume_visible());
        let _ = std::fs::remove_file(&settings_path);
    }

    #[test]
    fn renderer_fallback_recovers_once_without_loop() {
        // 1. Hardware renderer succeeds on first try without fallback.
        let mut switched = false;
        let (win, rep) = init_renderer_with_fallback(|| Ok("hw"), || switched = true).unwrap();
        assert_eq!(win, "hw");
        assert!(!switched);
        assert!(!rep.used_fallback);
        assert_eq!(rep.attempts, 1);

        // 2. Hardware init failure triggers exactly ONE software fallback retry.
        let mut calls = 0u32;
        let mut fallback_calls = 0u32;
        let (win2, rep2) = init_renderer_with_fallback(
            || {
                calls += 1;
                if calls == 1 {
                    Err("wglCreateContext failed".to_string())
                } else {
                    Ok("sw")
                }
            },
            || fallback_calls += 1,
        )
        .unwrap();
        assert_eq!(win2, "sw");
        assert_eq!(calls, 2);
        assert_eq!(fallback_calls, 1);
        assert!(rep2.used_fallback);
        assert_eq!(rep2.backend_used, "winit-software");
        assert!(rep2.primary_error.contains("wglCreateContext"));

        // 3. Both fail -> returns clean error after 2 attempts (zero infinite loop).
        let mut fail_calls = 0u32;
        let err = init_renderer_with_fallback::<&str, _, _>(
            || {
                fail_calls += 1;
                Err(format!("err-{fail_calls}"))
            },
            || {},
        )
        .unwrap_err();
        assert_eq!(fail_calls, 2);
        assert!(err.contains("err-1") && err.contains("err-2"));
    }
}
