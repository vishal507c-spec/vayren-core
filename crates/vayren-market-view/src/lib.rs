//! Embeddable native Market view — offscreen Slint host for the legacy shell.
//!
//! Architecture (AI_ENTRY.md §1) mirrors `vayren-strategy-lab-view` 1:1: the
//! legacy main window owns a `SlintMarketHost` viewport that blits this crate's
//! frames; all view-model state lives in `vayren_domain::market`, and
//! `ui/market_host.slint` is a pure pass-through of the verified
//! `vayren-shell/ui/market.slint`. Interactions route through
//! `MarketState::interact` (optimistic local apply; backend-affecting actions
//! also queue a wire string the legacy host drains and replays through the SAME
//! signals a user click emits).
//!
//! Threading: every C ABI function must run on the creating thread; violations
//! return `-6`, never UB. Error codes: -1 null view · -2 null pointer ·
//! -3 invalid UTF-8 · -4 invalid JSON · -5 bad argument · -6 wrong thread ·
//! -7 platform setup failed · -9 internal panic.

// The C ABI below dereferences its `*mut` arguments. These entry points
// are `pub extern "C" fn` on purpose: the safety contract is carried by
// the C signature and by the documented per-function error codes (null and
// length checks before every dereference, thread affinity checked on
// entry), not by an `unsafe` obligation on the caller. Marking them
// `unsafe fn` would push that obligation onto every caller — including
// this crate's own tests — without making the boundary any safer.
#![allow(clippy::not_unsafe_ptr_arg_deref)]

slint::include_modules!();

use std::cell::RefCell;
use std::ffi::{c_char, c_float, c_int, c_uchar, c_uint};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::rc::Rc;

use slint::platform::{
    software_renderer::{MinimalSoftwareWindow, RepaintBufferType},
    Platform, PointerEventButton, WindowAdapter, WindowEvent,
};
use slint::{ComponentHandle, LogicalPosition, PhysicalSize, Rgb8Pixel, SharedString, VecModel};
use vayren_domain::market::{self, MarketAction, MarketLayoutMode, MarketState};
use vayren_domain::market_download::{self as mdownload, DownloadAction};

pub const ABI_VERSION: u32 = 1;
const MIN_SCALE: f32 = 0.25;
const MAX_SCALE: f32 = 8.0;

thread_local! {
    static PENDING_WINDOW: RefCell<Option<Rc<MinimalSoftwareWindow>>> = const { RefCell::new(None) };
}

struct EmbedPlatform;

impl Platform for EmbedPlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, slint::PlatformError> {
        let window: Rc<MinimalSoftwareWindow> = PENDING_WINDOW
            .with(|slot| slot.borrow_mut().take())
            .expect("embed view created without a pending window");
        Ok(window as Rc<dyn WindowAdapter>)
    }
}

fn ensure_platform() -> Result<(), i32> {
    // Slint may already be initialized by another native host in this process;
    // the platforms are interchangeable, so proceed either way.
    let _ = slint::platform::set_platform(Box::new(EmbedPlatform));
    Ok(())
}

pub struct MarketView {
    window: Rc<MinimalSoftwareWindow>,
    _ui: MarketHostWindow,
    state: Rc<RefCell<MarketState>>,
    width_px: u32,
    height_px: u32,
    scale_factor: f32,
    thread: std::thread::ThreadId,
}

fn model<T: Clone + 'static>(rows: Vec<T>) -> slint::ModelRc<T> {
    Rc::new(VecModel::from(rows)).into()
}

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

fn segments_model(rows: Vec<market::PlotSegment>) -> slint::ModelRc<MarketPlotSeg> {
    model(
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

fn to_indicator_row(i: &market::IndicatorRow) -> MarketIndicator {
    MarketIndicator {
        id: i.id.clone().into(),
        name: i.name.clone().into(),
        visible: i.visible,
        order: i.order,
        available: i.available,
        error: i.error.clone().into(),
    }
}

fn apply_volume_view_props(ui: &MarketHostWindow, view: &market::MarketView) {
    ui.set_volume_attached(view.volume_attached);
    ui.set_volume_visible(view.volume_visible);
    ui.set_volume_pane_height(view.volume_pane_height);
    ui.set_volume_bar_opacity(view.volume_bar_opacity);
    ui.set_volume_ma_length(view.volume_ma_length);
    ui.set_last_vol_ma(view.last_vol_ma.clone().into());
    ui.set_volume_segments(segments_model(view.volume_segments.clone()));
    ui.set_volume_max_label(view.volume_max_label.clone().into());
    ui.set_last_volume(view.last_volume.clone().into());
    ui.set_last_volume_pos(view.last_volume_pos);
    ui.set_last_volume_up(view.last_volume_up);
    ui.set_has_last_volume(view.has_last_volume);
    ui.set_last_volume_unverified(view.last_volume_unverified);
}

/// Mirror of the render-test `apply_view` — same view-model, different bind
/// target. If one changes shape, so must the other.
fn apply_state(ui: &MarketHostWindow, state: &MarketState) {
    let view = market::project(state);
    apply_volume_view_props(ui, &view);
    ui.set_panel_visible(view.panel_visible);
    ui.set_symbol_title(view.symbol_title.into());
    ui.set_timeframe_label(view.timeframe_label.into());
    ui.set_exchange_label(view.exchange_label.into());
    ui.set_status_message(view.status_message.into());
    ui.set_has_data(view.has_data);
    ui.set_header_ohlc(view.header_ohlc.into());
    ui.set_live_badge_label(view.live_badge_label.into());
    ui.set_live_badge_tone(view.live_badge_tone);
    ui.set_live_detail_message(view.live_detail_message.into());
    ui.set_watch_rows(model(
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
    ui.set_watch_selected_index(view.watch_selected_index);
    ui.set_watchlists(model(
        view.watchlists
            .into_iter()
            .map(SharedString::from)
            .collect::<Vec<_>>(),
    ));
    ui.set_custom_watchlists(model(
        view.custom_watchlists
            .into_iter()
            .map(SharedString::from)
            .collect::<Vec<_>>(),
    ));
    ui.set_watchlist_name(view.watchlist_name.into());
    ui.set_is_all_symbols(view.is_all_symbols);
    ui.set_new_list_open(view.new_list_open);
    ui.set_new_list_name(view.new_list_name.into());
    ui.set_watchlist_feedback(view.watchlist_feedback.into());
    ui.set_add_popup_open(view.add_popup_open);
    ui.set_add_popup_mode(view.add_popup_mode.into());
    ui.set_add_popup_target(view.add_popup_target.into());
    ui.set_add_popup_creating_list(view.add_popup_creating_list);
    ui.set_add_popup_new_list_name(view.add_popup_new_list_name.into());
    ui.set_add_popup_search(view.add_popup_search.into());
    ui.set_add_popup_strategies(model(
        view.add_popup_strategies
            .into_iter()
            .map(SharedString::from)
            .collect::<Vec<_>>(),
    ));
    ui.set_add_popup_strategy(view.add_popup_strategy.into());
    ui.set_add_popup_rows(model(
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
    ui.set_add_popup_selected_count(view.add_popup_selected_count);
    ui.set_add_popup_all_selected(view.add_popup_all_selected);
    ui.set_add_popup_selectable_count(view.add_popup_selectable_count);
    ui.set_add_popup_primary_label(view.add_popup_primary_label.into());
    ui.set_add_popup_can_submit(view.add_popup_can_submit);
    ui.set_filter(view.filter.into());
    ui.set_sort_ascending(view.sort_ascending);
    let tf = |rows: Vec<market::TimeframeRow>| {
        model(
            rows.into_iter()
                .map(|t| MarketTimeframe {
                    label: t.label.into(),
                    selected: t.selected,
                })
                .collect(),
        )
    };
    ui.set_timeframes_visible(tf(view.timeframes_visible));
    ui.set_timeframes_overflow(tf(view.timeframes_overflow));
    ui.set_plot_slots(view.plot_slots);
    ui.set_candles(model(
        view.candles.iter().cloned().map(to_market_candle).collect(),
    ));
    let ticks = |rows: Vec<market::AxisTick>| {
        model(
            rows.into_iter()
                .map(|t| MarketTick {
                    pos: t.pos,
                    label: t.label.into(),
                    hidden: t.hidden,
                })
                .collect(),
        )
    };
    ui.set_price_ticks(ticks(view.price_ticks));
    ui.set_price_axis_w(view.price_axis_w);
    ui.set_time_ticks(ticks(view.time_ticks));
    ui.set_ray_levels(model(
        view.ray_levels
            .into_iter()
            .map(|r| MarketRayLevel {
                pos: r.pos,
                label: r.label.into(),
                color: r.color,
            })
            .collect(),
    ));
    ui.set_plot_segments(segments_model(view.plot_segments.clone()));
    ui.set_markers(model(
        view.markers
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
            .collect(),
    ));
    ui.set_hover_x(view.hover_x);
    ui.set_hover_y(view.hover_y);
    ui.set_hover_tag_pos(view.hover_tag_pos);
    ui.set_countdown_text(view.countdown_text.clone().into());
    ui.set_countdown_visible(view.countdown_visible);
    ui.set_countdown_live(view.countdown_live);
    ui.set_countdown_pos(view.countdown_pos);
    ui.set_hover_price(view.hover_price.clone().into());
    ui.set_hover_time(view.hover_time.clone().into());
    ui.set_hover_volume(view.hover_volume.clone().into());
    ui.set_hover_volume_axis(view.hover_volume_axis.clone().into());
    ui.set_hover_vol_ma(view.hover_vol_ma.clone().into());
    ui.set_hover_vol_pos(view.hover_vol_pos);
    ui.set_hover_bull(view.hover_bull);
    ui.set_hover_in_volume(view.hover_in_volume);
    ui.set_hover_volume_unverified(view.hover_volume_unverified);
    ui.set_has_hover(view.has_hover);
    ui.set_last_price(view.last_price.clone().into());
    ui.set_last_price_pos(view.last_price_pos);
    ui.set_last_price_up(view.last_price_up);
    ui.set_has_last_price(view.has_last_price);
    ui.set_scale_mode(view.scale_mode);
    ui.set_scale_label(view.scale_label.into());
    ui.set_cross_visible(view.cross_visible);
    ui.set_countdown_text(view.countdown_text.clone().into());
    ui.set_countdown_visible(view.countdown_visible);
    ui.set_countdown_live(view.countdown_live);
    ui.set_volume_unverified(view.volume_unverified);
    ui.set_hover_details(view.hover_details.into());
    ui.set_overlay_indicator_rows(model(
        view.indicator_rows
            .iter()
            .filter(|i| {
                !i.id.eq_ignore_ascii_case("volume")
                    && !i.name.eq_ignore_ascii_case("vol")
                    && !i.name.eq_ignore_ascii_case("volume")
            })
            .map(to_indicator_row)
            .collect(),
    ));
    ui.set_indicator_rows(model(
        view.indicator_rows.iter().map(to_indicator_row).collect(),
    ));
    ui.set_popup_open(view.popup_open);
    ui.set_popup_query(view.popup_query.into());
    ui.set_popup_category(view.popup_category.into());
    ui.set_popup_rows(model(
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
    ui.set_settings_open(view.settings_open);
    ui.set_settings_name(view.settings_name.into());
    ui.set_settings_rows(model(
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
    ui.set_active_label(view.active_label.into());
    ui.set_trade_context(MarketTradeContext {
        visible: view.trade_context.visible,
        trade: view.trade_context.trade.into(),
        symbol_side: view.trade_context.symbol_side.into(),
        time: view.trade_context.time.into(),
        pnl: view.trade_context.pnl.into(),
        r: view.trade_context.r.into(),
    });
    set_dl(ui, &view.download);
    set_recovery_health(ui, &view.recovery_health);
}

fn set_recovery_health(ui: &MarketHostWindow, rh: &market::RecoveryHealthState) {
    ui.set_recovery_health(MarketRecoveryHealth {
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
        stages: model(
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

/// Bind the Historical-Download console view (flat → host pass-through props).
fn set_dl(ui: &MarketHostWindow, d: &mdownload::DownloadView) {
    ui.set_dl_open(d.open);
    ui.set_dl_busy(d.busy);
    ui.set_dl_is_active(d.is_active);
    ui.set_dl_run_state(d.run_state.clone().into());
    ui.set_dl_phase_label(d.phase_label.clone().into());
    ui.set_dl_interval_index(d.interval_index as i32);
    ui.set_dl_interval_label(d.interval_label.clone().into());
    ui.set_dl_interval_items(model(
        d.interval_items
            .iter()
            .map(|s| SharedString::from(s.clone()))
            .collect(),
    ));
    ui.set_dl_selected_count(d.selected_count as i32);
    ui.set_dl_selected_text(d.selected_text.clone().into());
    ui.set_dl_progress_text(d.progress_text.clone().into());
    ui.set_dl_overall_pct(d.overall_pct as f32);
    ui.set_dl_chunk_pct(d.chunk_pct as f32);
    ui.set_dl_overall_progress_text(d.overall_progress_text.clone().into());
    ui.set_dl_chunk_progress_text(d.chunk_progress_text.clone().into());
    ui.set_dl_can_download(d.can_download);
    ui.set_dl_can_cancel(d.can_cancel);
    ui.set_dl_cancel_button_text(d.cancel_button_text.clone().into());
    ui.set_dl_cancel_button_enabled(d.cancel_button_enabled);
    ui.set_dl_can_retry_failed(d.can_retry_failed);
    ui.set_dl_retry_button_text(d.retry_button_text.clone().into());
    ui.set_dl_close_confirm_open(d.close_confirm_open);
    ui.set_dl_clear_log_confirm_open(d.clear_log_confirm_open);
    ui.set_dl_stock_rows(model(
        d.stock_rows
            .iter()
            .map(|s| DlStock {
                symbol: s.symbol.clone().into(),
                selected: s.selected,
                has_candles: s.has_candles,
            })
            .collect(),
    ));
    ui.set_dl_symbol_rows(model(
        d.symbol_rows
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
    ui.set_dl_chips(model(
        d.chips
            .iter()
            .map(|s| SharedString::from(s.clone()))
            .collect(),
    ));
    ui.set_dl_chips_note(d.chips_note.clone().into());
    ui.set_dl_filter(d.filter.clone().into());
    ui.set_dl_from_display(d.from_display.clone().into());
    ui.set_dl_to_display(d.to_display.clone().into());
    ui.set_dl_plan(DlPlan {
        stocks: d.plan.stocks.clone().into(),
        universe: d.plan.universe.clone().into(),
        interval: d.plan.interval.clone().into(),
        range: d.plan.range.clone().into(),
        days: d.plan.days.clone().into(),
        rows: d.plan.rows.clone().into(),
        error: d.plan.error.clone().into(),
    });
    let s = &d.status;
    ui.set_dl_status(DlStatus {
        mode: s.mode.clone().into(),
        run_state: s.run_state.clone().into(),
        phase_label: s.phase_label.clone().into(),
        cancel_acknowledged: s.cancel_acknowledged,
        broker: s.broker.clone().into(),
        status: s.status.clone().into(),
        symbol: s.symbol.clone().into(),
        interval: s.interval.clone().into(),
        range: s.range.clone().into(),
        chunk: s.chunk.clone().into(),
        chunk_label: s.chunk_label.clone().into(),
        current_date_range: s.current_date_range.clone().into(),
        rows: s.rows.clone().into(),
        coverage: s.coverage.clone().into(),
        watchlist_label: s.watchlist_label.clone().into(),
        symbols_progress: s.symbols_progress.clone().into(),
        symbols_completed_text: s.symbols_completed_text.clone().into(),
        missing_symbols_text: s.missing_symbols_text.clone().into(),
        local_coverage: s.local_coverage.clone().into(),
        missing_range: s.missing_range.clone().into(),
        saved_rows: s.saved_rows.clone().into(),
        rate_limit_status: s.rate_limit_status.clone().into(),
        last_error: s.last_error.clone().into(),
        simple_error: s.simple_error.clone().into(),
        failed_count: s.failed_count,
        failed_symbols_text: s.failed_symbols_text.clone().into(),
        failed_overview: s.failed_overview.clone().into(),
        // Slint's `float` is f32; the view-model keeps the full f64 so the
        // narrowing happens exactly at this UI boundary.
        progress_pct: s.progress_pct as f32,
        overall_pct: s.overall_pct as f32,
        chunk_pct: s.chunk_pct as f32,
        speed_text: s.speed_text.clone().into(),
        last_activity_at: s.last_activity_at.clone().into(),
        no_progress_s: s.no_progress_s,
        stall_note: s.stall_note.clone().into(),
        progress_note: s.progress_note.clone().into(),
        perf_rows: s.perf_rows.clone().into(),
        perf_elapsed: s.perf_elapsed.clone().into(),
        perf_eta: s.perf_eta.clone().into(),
        perf_size: s.perf_size.clone().into(),
        complete_status: s.complete_status.clone().into(),
        complete_rows: s.complete_rows.clone().into(),
        complete_coverage: s.complete_coverage.clone().into(),
        complete_duration: s.complete_duration.clone().into(),
        complete_size: s.complete_size.clone().into(),
        error_line: s.error_line.clone().into(),
        error_detail: s.error_detail.clone().into(),
        error_details_shown: s.error_details_shown,
        cov_symbol: s.cov_symbol.clone().into(),
        cov_interval: s.cov_interval.clone().into(),
        cov_range: s.cov_range.clone().into(),
        cov_coverage: s.cov_coverage.clone().into(),
        cov_rows: s.cov_rows.clone().into(),
        broker_known: s.broker_known,
        broker_action: s.broker_action.clone().into(),
        next_action: s.next_action.clone().into(),
        coverage_verified: s.coverage_verified,
        verification_note: s.verification_note.clone().into(),
        range_rows: s.range_rows.clone().into(),
        db_total_rows: s.db_total_rows.clone().into(),
        exclusion_notice: s.exclusion_notice.clone().into(),
    });
    ui.set_dl_log(model(
        d.log
            .iter()
            .map(|s| SharedString::from(s.clone()))
            .collect(),
    ));
    ui.set_dl_log_expanded(d.log_expanded);
    ui.set_dl_cal_open(d.cal_open);
    ui.set_dl_cal_title(d.cal_title.clone().into());
    ui.set_dl_cal_days(model(
        d.cal_days
            .iter()
            .map(|c| DlCalDay {
                day: c.day,
                label: c.label.clone().into(),
                x: c.x,
                y: c.y,
            })
            .collect(),
    ));
    ui.set_dl_weekdays(model(
        d.weekday_labels
            .iter()
            .map(|s| SharedString::from(s.clone()))
            .collect(),
    ));
    let wl_idx = d
        .watchlists
        .iter()
        .position(|w| w == &d.watchlist_name)
        .unwrap_or(0) as i32;
    ui.set_dl_watchlist_name(d.watchlist_name.clone().into());
    ui.set_dl_watchlist_index(wl_idx);
    ui.set_dl_watchlists(model(
        d.watchlists
            .iter()
            .map(|s| SharedString::from(s.clone()))
            .collect(),
    ));
    ui.set_dl_watchlist_label(d.watchlist_label.clone().into());
    ui.set_dl_active_source_display(d.active_source_display.clone().into());
    ui.set_dl_active_source_kind(d.active_source_kind.clone().into());
    ui.set_dl_universe_loading(d.universe_loading);
    ui.set_dl_source_options(model(
        d.source_options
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
    ui.set_dl_symbols_summary(d.symbols_summary.clone().into());
    ui.set_dl_requested_range(d.requested_range.clone().into());
    ui.set_dl_local_coverage(d.local_coverage.clone().into());
    ui.set_dl_downloadable_from_broker(d.downloadable_from_broker.clone().into());
    ui.set_dl_unavailable_from_broker(d.unavailable_from_broker.clone().into());
    ui.set_dl_remaining_rows(d.remaining_rows.clone().into());
    ui.set_dl_missing_range(d.missing_range.clone().into());
    ui.set_dl_missing_rows(d.missing_rows.clone().into());
    ui.set_dl_remaining_symbols(d.remaining_symbols_text.clone().into());
    ui.set_dl_missing_symbols_text(d.missing_symbols_text.clone().into());
    ui.set_dl_symbols_completed_text(d.symbols_completed_text.clone().into());
    ui.set_dl_download_mode(d.download_mode.clone().into());
    ui.set_dl_stock_mode(d.stock_mode.clone().into());
    ui.set_dl_broker_connected(d.broker_connected);
    ui.set_dl_broker_label(d.broker_label.clone().into());
    ui.set_dl_last_successful_update(d.last_successful_update.clone().into());
    ui.set_dl_requested_count(d.requested_count);
    ui.set_dl_downloaded_rows(d.downloaded_rows as i32);
    ui.set_dl_saved_rows_count(d.saved_rows_count as i32);
    ui.set_dl_verified_count(d.verified_count);
    ui.set_dl_remaining_count(d.remaining_count);
    ui.set_dl_failed_count(d.failed_count);
    ui.set_dl_eta_text(d.eta_text.clone().into());
    ui.set_dl_can_pause(d.can_pause);
    ui.set_dl_can_resume(d.can_resume);
    ui.set_dl_can_verify(d.can_verify);
    ui.set_dl_has_resumable_checkpoint(d.has_resumable_checkpoint);
    ui.set_dl_counters_summary(d.counters_summary.clone().into());
    ui.set_dl_total_available_text(d.total_available_text.clone().into());
    ui.set_dl_selected_count_text(d.selected_count_text.clone().into());
    ui.set_dl_showing_count_text(d.showing_count_text.clone().into());
    ui.set_dl_show_selected_only(d.show_selected_only);
    ui.set_dl_sort_asc(d.sort_asc);
    ui.set_dl_focused_index(d.focused_index);
    ui.set_dl_start_disabled_reason(d.start_disabled_reason.clone().into());
}

/// Report a Slint interaction into the central state, then re-bind the view.
fn report(
    ui: &MarketHostWindow,
    state: &Rc<RefCell<MarketState>>,
    wire: &str,
    action: MarketAction,
) {
    {
        let mut guard = state.borrow_mut();
        guard.interact(wire, action);
    }
    if let Some(ui) = ui.as_weak().upgrade() {
        apply_state(&ui, &state.borrow());
    }
}

fn apply_hover_state(ui: &MarketHostWindow, state: &MarketState) {
    let hover = market::project_hover(state);
    ui.set_hover_x(hover.hover_x);
    ui.set_hover_y(hover.hover_y);
    ui.set_hover_price(hover.hover_price.into());
    ui.set_hover_time(hover.hover_time.into());
    ui.set_hover_volume(hover.hover_volume.into());
    ui.set_hover_volume_axis(hover.hover_volume_axis.into());
    ui.set_hover_vol_ma(hover.hover_vol_ma.into());
    ui.set_hover_vol_pos(hover.hover_vol_pos);
    ui.set_hover_bull(hover.hover_bull);
    ui.set_hover_in_volume(hover.hover_in_volume);
    ui.set_hover_volume_unverified(hover.hover_volume_unverified);
    ui.set_has_hover(hover.has_hover);
    ui.set_header_ohlc(hover.header_ohlc.into());
    ui.set_hover_details(hover.hover_details.into());
}

fn apply_viewport_state(ui: &MarketHostWindow, state: &MarketState) {
    let view = market::project_viewport(state);
    apply_volume_view_props(ui, &view);
    ui.set_plot_slots(view.plot_slots);
    ui.set_candles(model(
        view.candles.iter().cloned().map(to_market_candle).collect(),
    ));
    let ticks = |rows: Vec<market::AxisTick>| {
        model(
            rows.into_iter()
                .map(|t| MarketTick {
                    pos: t.pos,
                    label: t.label.into(),
                    hidden: t.hidden,
                })
                .collect(),
        )
    };
    ui.set_price_ticks(ticks(view.price_ticks));
    ui.set_price_axis_w(view.price_axis_w);
    ui.set_time_ticks(ticks(view.time_ticks));
    ui.set_ray_levels(model(
        view.ray_levels
            .into_iter()
            .map(|r| MarketRayLevel {
                pos: r.pos,
                label: r.label.into(),
                color: r.color,
            })
            .collect(),
    ));
    ui.set_plot_segments(segments_model(view.plot_segments.clone()));
    ui.set_markers(model(
        view.markers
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
            .collect(),
    ));
    ui.set_status_message(view.status_message.clone().into());
    ui.set_has_data(view.has_data);
    ui.set_last_price(view.last_price.clone().into());
    ui.set_last_price_pos(view.last_price_pos);
    ui.set_last_price_up(view.last_price_up);
    ui.set_has_last_price(view.has_last_price);
    ui.set_scale_mode(view.scale_mode);
    ui.set_scale_label(view.scale_label.into());
    ui.set_cross_visible(view.cross_visible);
    ui.set_countdown_text(view.countdown_text.clone().into());
    ui.set_countdown_visible(view.countdown_visible);
    ui.set_countdown_live(view.countdown_live);
    ui.set_volume_unverified(view.volume_unverified);
    apply_hover_state(ui, state);
}

fn report_hover(ui: &MarketHostWindow, state: &Rc<RefCell<MarketState>>, action: MarketAction) {
    if state.borrow_mut().interact("", action) {
        if let Some(ui) = ui.as_weak().upgrade() {
            apply_hover_state(&ui, &state.borrow());
        }
    }
}

fn report_viewport(
    ui: &MarketHostWindow,
    state: &Rc<RefCell<MarketState>>,
    wire: &str,
    action: MarketAction,
) {
    if state.borrow_mut().interact(wire, action) {
        if let Some(ui) = ui.as_weak().upgrade() {
            apply_viewport_state(&ui, &state.borrow());
        }
    }
}

/// Report a download-console interaction and re-bind the view.
fn dl_refresh(ui: &MarketHostWindow, state: &Rc<RefCell<MarketState>>, action: DownloadAction) {
    state.borrow_mut().interact_download(action);
    apply_state(ui, &state.borrow());
}

fn wire_dl(ui: &MarketHostWindow, state: &Rc<RefCell<MarketState>>) {
    macro_rules! dl_unit {
        ($set:ident, $action:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$set(move || {
                if let Some(ui) = weak.upgrade() {
                    dl_refresh(&ui, &strong, $action);
                }
            });
        }};
    }
    macro_rules! dl_str {
        ($set:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$set(move |v: SharedString| {
                if let Some(ui) = weak.upgrade() {
                    dl_refresh(&ui, &strong, $make(v.to_string()));
                }
            });
        }};
    }
    dl_unit!(on_dl_toggle, DownloadAction::Toggle);
    dl_unit!(
        on_dl_confirm_cancel_and_close,
        DownloadAction::ConfirmCancelAndClose
    );
    dl_unit!(
        on_dl_dismiss_close_confirm,
        DownloadAction::DismissCloseConfirm
    );
    dl_unit!(on_dl_select_all, DownloadAction::SelectAll);
    dl_unit!(on_dl_clear_all, DownloadAction::ClearAll);
    dl_unit!(on_dl_select_filtered, DownloadAction::SelectFiltered);
    dl_unit!(
        on_dl_toggle_show_selected_only,
        DownloadAction::ToggleShowSelectedOnly
    );
    dl_unit!(on_dl_toggle_sort_alpha, DownloadAction::ToggleSortAlpha);
    dl_unit!(on_dl_toggle_focused, DownloadAction::ToggleFocused);
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_dl_focus_move(move |delta: i32| {
            let Some(ui) = weak.upgrade() else { return };
            dl_refresh(&ui, &strong, DownloadAction::FocusMove(delta));
        });
    }
    dl_unit!(on_dl_close_cal, DownloadAction::CloseCal);
    dl_unit!(on_dl_cal_prev_year, DownloadAction::CalPrevYear);
    dl_unit!(on_dl_cal_prev, DownloadAction::CalPrevMonth);
    dl_unit!(on_dl_cal_next, DownloadAction::CalNextMonth);
    dl_unit!(on_dl_cal_next_year, DownloadAction::CalNextYear);
    dl_unit!(on_dl_download, DownloadAction::Download);
    dl_unit!(on_dl_pause, DownloadAction::Pause);
    dl_unit!(on_dl_resume, DownloadAction::Resume);
    dl_unit!(on_dl_verify, DownloadAction::Verify);
    dl_str!(on_dl_mode, |v| DownloadAction::SetDownloadMode(v));
    dl_str!(on_dl_stock_mode_picked, |v| DownloadAction::SetStockMode(v));
    dl_str!(on_dl_symbol_action, |v| DownloadAction::SymbolAction(v));
    dl_unit!(on_dl_coverage, DownloadAction::CheckCoverage);
    dl_unit!(on_dl_cancel, DownloadAction::Cancel);
    dl_unit!(on_dl_retry, DownloadAction::Retry);
    dl_unit!(on_dl_view_coverage, DownloadAction::ViewCoverage);
    dl_unit!(on_dl_error_details, DownloadAction::ToggleErrorDetails);
    dl_unit!(on_dl_log_toggle, DownloadAction::ToggleLog);
    dl_unit!(on_dl_request_clear_log, DownloadAction::RequestClearLog);
    dl_unit!(on_dl_confirm_clear_log, DownloadAction::ConfirmClearLog);
    dl_unit!(on_dl_cancel_clear_log, DownloadAction::CancelClearLog);
    dl_unit!(on_dl_log_clear, DownloadAction::ClearLog);
    dl_str!(on_dl_select_watchlist, |v| DownloadAction::SelectWatchlist(
        v
    ));
    dl_str!(on_dl_interval, |v| DownloadAction::Interval(v));
    dl_str!(on_dl_toggle_symbol, |v| DownloadAction::ToggleSymbol(v));
    dl_str!(on_dl_filter_changed, |v| DownloadAction::SetFilter(v));
    dl_str!(on_dl_open_cal, |v| DownloadAction::OpenCal(v));
    dl_str!(on_dl_quick, |v| DownloadAction::QuickRange(v));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_dl_pick_day(move |d: i32| {
            if let Some(ui) = weak.upgrade() {
                dl_refresh(&ui, &strong, DownloadAction::PickDay(d));
            }
        });
    }
}

fn wire_view(ui: &MarketHostWindow, state: Rc<RefCell<MarketState>>) {
    wire_dl(ui, &state);
    macro_rules! bind {
        ($set:ident, $wire:expr, $action:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$set(move || {
                let Some(ui) = weak.upgrade() else { return };
                report(&ui, &strong, $wire, $action);
            });
        }};
    }
    bind!(on_panel_toggle, "panel", MarketAction::PanelToggle);
    bind!(on_sort_asc, "sort", MarketAction::SortAsc);
    bind!(on_sort_desc, "sort", MarketAction::SortDesc);
    bind!(
        on_add_watchlist,
        "watchlist:add",
        MarketAction::AddWatchlist
    );
    bind!(
        on_remove_watchlist,
        "watchlist:remove",
        MarketAction::RemoveWatchlist
    );
    bind!(on_reset_view, "reset", MarketAction::ResetView);
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_hover_left(move || {
            let Some(ui) = weak.upgrade() else { return };
            report_hover(&ui, &strong, MarketAction::HoverLeft);
        });
    }
    bind!(on_drag_end, "", MarketAction::DragEnd);
    bind!(on_price_drag_end, "", MarketAction::PriceDragEnd);
    bind!(on_price_reset, "", MarketAction::PriceReset);
    bind!(on_trade_prev, "trade:prev", MarketAction::TradePrev);
    bind!(on_trade_next, "trade:next", MarketAction::TradeNext);
    bind!(on_trade_open, "trade:open", MarketAction::TradeOpen);
    bind!(
        on_symbol_prev,
        "symbol:prev",
        MarketAction::SelectPrevSymbol
    );
    bind!(
        on_symbol_next,
        "symbol:next",
        MarketAction::SelectNextSymbol
    );
    macro_rules! bind_str {
        ($set:ident, $make:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$set(move |text: SharedString| {
                let Some(ui) = weak.upgrade() else { return };
                let (wire, action) = $make(text.to_string());
                report(&ui, &strong, &wire, action);
            });
        }};
    }
    bind_str!(on_symbol_selected, |s| {
        (format!("select:{s}"), MarketAction::SelectSymbol(s))
    });
    bind_str!(on_timeframe_picked, |s| (
        format!("timeframe:{s}"),
        MarketAction::SelectTimeframe(s)
    ));
    bind_str!(on_filter_changed, |s| (
        String::new(),
        MarketAction::SetFilter(s)
    ));
    bind_str!(on_select_watchlist, |s| (
        format!("watchlist:select:{s}"),
        MarketAction::SelectWatchlist(s)
    ));
    bind!(on_open_new_watchlist, "", MarketAction::OpenNewWatchlist);
    bind!(
        on_cancel_new_watchlist,
        "",
        MarketAction::CancelNewWatchlist
    );
    bind_str!(on_new_list_name_changed, |s| (
        String::new(),
        MarketAction::SetNewWatchlistName(s)
    ));
    bind_str!(on_create_watchlist, |s| (
        String::new(),
        MarketAction::CreateWatchlist(s)
    ));
    bind_str!(on_toggle_pin_symbol, |s| (
        String::new(),
        MarketAction::TogglePinSymbol(s)
    ));
    bind_str!(on_remove_watchlist_symbol, |s| (
        String::new(),
        MarketAction::RemoveSymbolFromWatchlist(s)
    ));
    bind!(
        on_clear_watchlist_feedback,
        "",
        MarketAction::ClearWatchlistFeedback
    );
    bind!(on_open_add_stocks, "", MarketAction::OpenAddStocks);
    bind!(on_close_add_stocks, "", MarketAction::CloseAddStocks);
    bind_str!(on_set_add_stocks_mode, |s| (
        String::new(),
        MarketAction::SetAddStocksMode(s)
    ));
    bind_str!(on_set_add_stocks_target, |s| (
        String::new(),
        MarketAction::SetAddStocksTarget(s)
    ));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_set_add_stocks_creating_list(move |creating: bool| {
            let Some(ui) = weak.upgrade() else { return };
            report(
                &ui,
                &strong,
                "",
                MarketAction::SetAddStocksCreatingList(creating),
            );
        });
    }
    bind_str!(on_set_add_stocks_new_list_name, |s| (
        String::new(),
        MarketAction::SetAddStocksNewListName(s)
    ));
    bind_str!(on_create_add_stocks_target, |s| (
        String::new(),
        MarketAction::CreateAddStocksTarget(s)
    ));
    bind_str!(on_set_add_stocks_search, |s| (
        String::new(),
        MarketAction::SetAddStocksSearch(s)
    ));
    bind_str!(on_select_add_stocks_strategy, |s| (
        String::new(),
        MarketAction::SelectAddStocksStrategy(s)
    ));
    bind_str!(on_toggle_add_stocks_symbol, |s| (
        String::new(),
        MarketAction::ToggleAddStocksSymbol(s)
    ));
    bind!(
        on_toggle_add_stocks_select_all,
        "",
        MarketAction::ToggleAddStocksSelectAll
    );
    bind!(on_commit_add_stocks, "", MarketAction::CommitAddStocks);
    bind_str!(on_add_indicator, |s| (
        format!("indicator:add:{s}"),
        MarketAction::AddIndicator(s)
    ));
    bind_str!(on_toggle_indicator_visible, |s| (
        format!("indicator:vis:{s}"),
        MarketAction::ToggleIndicatorVisible(s)
    ));
    bind_str!(on_remove_indicator, |s| (
        format!("indicator:rm:{s}"),
        MarketAction::RemoveIndicator(s)
    ));
    // ⚙ action — the native settings panel: open/close is view-local state,
    // SAVE/RESET commit to the backend through the same wire namespace the
    // retained legacy toolbar reaches.
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_settings_popup(move |open: bool, name: SharedString| {
            let Some(ui) = weak.upgrade() else { return };
            report(
                &ui,
                &strong,
                "",
                MarketAction::SettingsPopup(open, name.to_string()),
            );
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_settings_edit(move |key: SharedString, value: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report(
                &ui,
                &strong,
                "",
                MarketAction::SettingsEdit(key.to_string(), value as f64),
            );
        });
    }
    {
        let strong = state.clone();
        ui.on_settings_edit_text(move |key: SharedString, text: SharedString| {
            strong.borrow_mut().interact(
                "",
                MarketAction::SettingsEditText(key.to_string(), text.to_string()),
            );
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_settings_step(move |key: SharedString, direction: i32| {
            let Some(ui) = weak.upgrade() else { return };
            report(
                &ui,
                &strong,
                "",
                MarketAction::SettingsStep(key.to_string(), direction),
            );
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_settings_save(move || {
            let Some(ui) = weak.upgrade() else { return };
            let payload = strong.borrow().settings_payload();
            if let Some((name, json)) = payload {
                report(
                    &ui,
                    &strong,
                    &format!("indicator:params:{name}:{json}"),
                    MarketAction::ApplyIndicatorSettings(name, json),
                );
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_settings_reset(move || {
            let name = strong.borrow().settings_name.clone();
            if name.is_empty() {
                return;
            }
            let Some(ui) = weak.upgrade() else { return };
            report(
                &ui,
                &strong,
                &format!("indicator:clear-params:{name}"),
                MarketAction::ResetIndicatorSettings(name),
            );
        });
    }
    bind_str!(on_indicator_query, |s| (
        String::new(),
        MarketAction::IndicatorQuery(s)
    ));
    bind_str!(on_indicator_category, |s| (
        String::new(),
        MarketAction::IndicatorCategory(s)
    ));

    // bool / float / 2-float callbacks.
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_indicator_popup(move |open: bool| {
            let Some(ui) = weak.upgrade() else { return };
            report(&ui, &strong, "", MarketAction::IndicatorPopup(open));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_hover_moved(move |x: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_hover(&ui, &strong, MarketAction::HoverMoved(x, y));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_hover_volume_moved(move |x: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_hover(&ui, &strong, MarketAction::HoverVolumeMoved(x, y));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_volume_resize(move |h: f32| {
            let Some(ui) = weak.upgrade() else { return };
            if strong
                .borrow_mut()
                .interact("", MarketAction::ResizeVolumePane(h))
            {
                ui.set_volume_pane_height(strong.borrow().volume_pane_height());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_volume_resize_end(move || {
            let Some(ui) = weak.upgrade() else { return };
            let h = strong.borrow().volume_pane_height();
            let wire = format!("indicator:params:Vol:{{\"pane_height\":{h}}}");
            report(&ui, &strong, &wire, MarketAction::ResizeVolumePaneEnd);
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_wheel_zoom(move |x: f32, steps: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_viewport(&ui, &strong, "", MarketAction::WheelZoom(x, steps));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_wheel_pan(move |frac: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_viewport(&ui, &strong, "", MarketAction::WheelPanX(frac));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_drag_start(move |x: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_viewport(&ui, &strong, "", MarketAction::DragStart(x, y));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_drag_move(move |x: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_viewport(&ui, &strong, "", MarketAction::DragMove(x, y));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_price_zoom(move |steps: f32, y: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_viewport(&ui, &strong, "", MarketAction::PriceZoom(steps, y));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_price_drag(move |notches: f32, anchor: f32| {
            let Some(ui) = weak.upgrade() else { return };
            report_viewport(&ui, &strong, "", MarketAction::PriceDrag(notches, anchor));
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_recovery_toggle(move |open: bool| {
            let Some(ui) = weak.upgrade() else { return };
            report(&ui, &strong, "", MarketAction::ToggleRecoveryHealth(open));
        });
    }
    bind!(
        on_recovery_refresh,
        "recovery:refresh",
        MarketAction::ResetView
    );
    bind!(on_recovery_run, "recovery:run", MarketAction::ResetView);
}

fn view_of<'a>(ptr: *mut MarketView) -> Result<&'a mut MarketView, i32> {
    if ptr.is_null() {
        return Err(-1);
    }
    // SAFETY: non-null handles come only from `create`, live until `destroy`,
    // and every entry point checks thread affinity first.
    Ok(unsafe { &mut *ptr })
}

fn cstr(ptr: *const c_char) -> Result<&'static str, i32> {
    if ptr.is_null() {
        return Err(-2);
    }
    // SAFETY: contract requires valid NUL-terminated UTF-8 for the call.
    unsafe { std::ffi::CStr::from_ptr(ptr) }
        .to_str()
        .map_err(|_| -3)
}

fn guard<F>(action: F) -> i32
where
    F: FnOnce() -> Result<i32, i32>,
{
    match catch_unwind(AssertUnwindSafe(action)) {
        Ok(result) => result.unwrap_or_else(|code| code),
        Err(_) => -9,
    }
}

#[no_mangle]
pub extern "C" fn vayren_market_abi_version() -> c_uint {
    ABI_VERSION
}

#[no_mangle]
pub extern "C" fn vayren_market_view_create(
    width_px: c_uint,
    height_px: c_uint,
    scale_factor: c_float,
) -> *mut MarketView {
    match catch_unwind(AssertUnwindSafe(|| {
        MarketView::create(width_px, height_px, scale_factor)
    })) {
        Ok(Ok(view)) => Box::into_raw(view),
        _ => std::ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn vayren_market_view_destroy(view: *mut MarketView) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !view.is_null() {
            // SAFETY: inverse of `Box::into_raw` in `create`.
            unsafe { drop(Box::from_raw(view)) };
        }
    }));
}

#[no_mangle]
pub extern "C" fn vayren_market_view_resize(
    view: *mut MarketView,
    width_px: c_uint,
    height_px: c_uint,
    scale_factor: c_float,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        if width_px == 0 || height_px == 0 {
            return Err(-5);
        }
        view.width_px = width_px;
        view.height_px = height_px;
        view.scale_factor = scale_factor.clamp(MIN_SCALE, MAX_SCALE);
        view.apply_geometry();
        Ok(0)
    })
}

/// Replace backend-owned state from the bridge JSON (see
/// `market_snapshot_dict` on the Python side; parsed defensively by
/// `market::apply_snapshot_json`). Returns 0 on success, -4 on invalid JSON.
#[no_mangle]
pub extern "C" fn vayren_market_view_set_snapshot(
    view: *mut MarketView,
    json_utf8: *const c_char,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        let text = cstr(json_utf8)?;
        let value: serde_json::Value = serde_json::from_str(text).map_err(|_| -4)?;
        {
            let mut state = view.state.borrow_mut();
            market::apply_snapshot_json(&mut state, &value);
        }
        apply_state(&view._ui, &view.state.borrow());
        view.window.request_redraw();
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn vayren_market_view_tick(view: *mut MarketView) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        slint::platform::update_timers_and_animations();
        Ok(0)
    })
}

/// Pop the oldest queued user action into `out_utf8` (`out_len` bytes).
/// Returns bytes written (>0), 0 when the queue is empty, -5 when the buffer
/// is too small (the action stays queued; the host retries with room).
#[no_mangle]
pub extern "C" fn vayren_market_view_next_action(
    view: *mut MarketView,
    out_utf8: *mut c_uchar,
    out_len: usize,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        if out_utf8.is_null() {
            return Err(-2);
        }
        let action = { view.state.borrow().pending_actions.first().cloned() };
        let Some(action) = action else { return Ok(0) };
        let bytes = action.as_bytes();
        if bytes.len() > out_len {
            return Err(-5);
        }
        // SAFETY: contract guarantees a writable `out_len`-byte buffer and we
        // checked `bytes.len() <= out_len`.
        let out = unsafe { std::slice::from_raw_parts_mut(out_utf8, bytes.len()) };
        out.copy_from_slice(bytes);
        view.state.borrow_mut().pending_actions.remove(0);
        Ok(bytes.len() as i32)
    })
}

#[no_mangle]
pub extern "C" fn vayren_market_view_render(
    view: *mut MarketView,
    out_rgb: *mut c_uchar,
    out_len: usize,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        if out_rgb.is_null() {
            return Err(-2);
        }
        // SAFETY: contract guarantees a writable `out_len`-byte buffer.
        let out = unsafe { std::slice::from_raw_parts_mut(out_rgb, out_len) };
        Ok(if view.render_into(out)? { 1 } else { 0 })
    })
}

fn pointer_event(
    view: *mut MarketView,
    make: impl FnOnce(LogicalPosition) -> WindowEvent + std::panic::UnwindSafe,
    x: c_float,
    y: c_float,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        if !x.is_finite() || !y.is_finite() {
            return Err(-5);
        }
        view.window.dispatch_event(make(LogicalPosition::new(x, y)));
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn vayren_market_view_pointer_move(
    view: *mut MarketView,
    x: c_float,
    y: c_float,
) -> c_int {
    pointer_event(
        view,
        |position| WindowEvent::PointerMoved { position },
        x,
        y,
    )
}

fn pointer_button(button: c_int) -> Result<PointerEventButton, i32> {
    match button {
        0 => Ok(PointerEventButton::Left),
        1 => Ok(PointerEventButton::Right),
        2 => Ok(PointerEventButton::Middle),
        _ => Err(-5),
    }
}

fn pointer_button_event(
    view: *mut MarketView,
    pressed: bool,
    x: c_float,
    y: c_float,
    button: c_int,
) -> c_int {
    let resolved = match pointer_button(button) {
        Ok(b) => b,
        Err(code) => return code,
    };
    pointer_event(
        view,
        |position| {
            if pressed {
                WindowEvent::PointerPressed {
                    position,
                    button: resolved,
                }
            } else {
                WindowEvent::PointerReleased {
                    position,
                    button: resolved,
                }
            }
        },
        x,
        y,
    )
}

#[no_mangle]
pub extern "C" fn vayren_market_view_pointer_press(
    view: *mut MarketView,
    x: c_float,
    y: c_float,
    button: c_int,
) -> c_int {
    pointer_button_event(view, true, x, y, button)
}

#[no_mangle]
pub extern "C" fn vayren_market_view_pointer_release(
    view: *mut MarketView,
    x: c_float,
    y: c_float,
    button: c_int,
) -> c_int {
    pointer_button_event(view, false, x, y, button)
}

#[no_mangle]
pub extern "C" fn vayren_market_view_pointer_leave(view: *mut MarketView) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        view.window.dispatch_event(WindowEvent::PointerExited);
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn vayren_market_view_scroll(
    view: *mut MarketView,
    x: c_float,
    y: c_float,
    delta_x: c_float,
    delta_y: c_float,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        if !delta_x.is_finite() || !delta_y.is_finite() {
            return Err(-5);
        }
        view.window.dispatch_event(WindowEvent::PointerScrolled {
            position: LogicalPosition::new(x, y),
            delta_x,
            delta_y,
        });
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn vayren_market_view_key(
    view: *mut MarketView,
    text_utf8: *const c_char,
    pressed: c_int,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        let text: SharedString = cstr(text_utf8)?.into();
        if pressed != 0 {
            view.window.dispatch_event(WindowEvent::KeyPressed { text });
        } else {
            view.window
                .dispatch_event(WindowEvent::KeyReleased { text });
        }
        Ok(0)
    })
}

impl MarketView {
    fn create(width_px: u32, height_px: u32, scale_factor: f32) -> Result<Box<Self>, i32> {
        if width_px == 0 || height_px == 0 {
            return Err(-5);
        }
        ensure_platform()?;
        let scale = scale_factor.clamp(MIN_SCALE, MAX_SCALE);
        let window = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
        PENDING_WINDOW.with(|slot| slot.borrow_mut().replace(window.clone()));
        let ui = MarketHostWindow::new().map_err(|_| -7)?;
        PENDING_WINDOW.with(|slot| {
            slot.borrow_mut().take();
        });
        let state = Rc::new(RefCell::new(MarketState::default()));
        wire_view(&ui, state.clone());
        apply_state(&ui, &state.borrow());
        let mut view = Box::new(MarketView {
            window,
            _ui: ui,
            state,
            width_px,
            height_px,
            scale_factor: scale,
            thread: std::thread::current().id(),
        });
        view.apply_geometry();
        Ok(view)
    }

    fn check_thread(&self) -> Result<(), i32> {
        if std::thread::current().id() == self.thread {
            Ok(())
        } else {
            Err(-6)
        }
    }

    fn apply_geometry(&mut self) {
        self.window
            .set_size(PhysicalSize::new(self.width_px, self.height_px));
        self.window.dispatch_event(WindowEvent::ScaleFactorChanged {
            scale_factor: self.scale_factor,
        });
        let logical = self.width_px as f32 / self.scale_factor.max(MIN_SCALE);
        let mode = market::layout_mode(logical);
        self._ui.set_wide(mode == MarketLayoutMode::Wide);
        self._ui.set_medium(mode != MarketLayoutMode::Narrow);
        self.window.request_redraw();
    }

    fn render_into(&self, out: &mut [u8]) -> Result<bool, i32> {
        let need = self.width_px as usize * self.height_px as usize * 3;
        if out.len() < need {
            return Err(-5);
        }
        // SAFETY: Rgb8Pixel is three contiguous bytes (r, g, b); the caller
        // guarantees `out` outlives this call and is exclusively borrowed.
        let pixels =
            unsafe { std::slice::from_raw_parts_mut(out.as_mut_ptr() as *mut Rgb8Pixel, need / 3) };
        let stride = self.width_px as usize;
        let painted = self.window.draw_if_needed(|renderer| {
            let _ = renderer.render(pixels, stride);
        });
        Ok(painted)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshot_feeds_canonical_state_end_to_end() {
        let mut state = MarketState::default();
        let value: serde_json::Value = serde_json::from_str(
            r#"{"symbols":[{"symbol":"RELIANCE","price":2451.10,"change_pct":1.24}],
               "selected_symbol":"RELIANCE","timeframes":["15m","1h"],
               "timeframe":"15m","exchange":"NSE",
               "bars":[{"time":"2024-01-02T09:15:00","open":2440.0,"high":2455.5,
               "low":2438.0,"close":2451.10,"volume":1200400.0}],
               "indicators":{"SMA":true}}"#,
        )
        .unwrap();
        market::apply_snapshot_json(&mut state, &value);
        assert_eq!(state.symbols.len(), 1);
        let view = market::project(&state);
        assert!(view.has_data);
        assert!(view.header_ohlc.contains("2,451.10"));
        assert!(view
            .indicator_rows
            .iter()
            .any(|i| i.name == "SMA" && i.visible));
    }

    #[test]
    fn empty_snapshot_stays_loading() {
        let mut state = MarketState::default();
        let value: serde_json::Value =
            serde_json::from_str(r#"{"symbols":[],"status":"loading"}"#).unwrap();
        market::apply_snapshot_json(&mut state, &value);
        assert_eq!(state.status, market::MarketStatus::Loading);
        assert!(!market::project(&state).has_data);
    }

    #[test]
    fn download_dock_ui_interactive_buttons_and_states() {
        let view = MarketView::create(1280, 720, 1.0).unwrap();
        let snap = serde_json::json!({
            "symbols": [{"symbol": "INFY", "price": 1500.0, "change_pct": 1.0}],
            "selected_symbol": "INFY",
            "watchlists": ["All Symbols", "OBR C1C4"],
            "active_watchlist": "OBR C1C4",
            "strategy_stocks": [{"name": "OBR C1C4", "symbols": ["INFY", "AVANTIFEED"]}],
            "timeframes": ["15m"],
            "timeframe": "15m",
            "exchange": "NSE",
            "status": "ready",
            "bars": [],
            "download": {
                "busy": false,
                "run_state": "IDLE",
                "phase_label": "IDLE",
                "watchlist_name": "OBR C1C4",
                "watchlists": ["All Symbols", "OBR C1C4"],
                "universe": ["INFY", "AVANTIFEED"],
                "selected": ["INFY", "AVANTIFEED"],
                "interval_items": ["15m"],
                "interval_index": 0,
                "status": {"mode": "idle", "run_state": "IDLE", "phase_label": "IDLE", "failed_count": 0},
                "log": ["[Init] Ready"]
            }
        });
        {
            let mut st = view.state.borrow_mut();
            market::apply_snapshot_json(&mut st, &snap);
        }
        apply_state(&view._ui, &view.state.borrow());
        view.window.request_redraw();
        let mut buf = vec![0u8; 1280 * 720 * 3];
        let _ = view.render_into(&mut buf);

        // Warm up window focus/input state on empty padding before clicking DL rail.
        let pad = LogicalPosition::new(1.0, 1.0);
        view.window
            .dispatch_event(WindowEvent::PointerMoved { position: pad });
        view.window.dispatch_event(WindowEvent::PointerPressed {
            position: pad,
            button: PointerEventButton::Left,
        });
        slint::platform::update_timers_and_animations();
        view.window.dispatch_event(WindowEvent::PointerReleased {
            position: pad,
            button: PointerEventButton::Left,
        });
        slint::platform::update_timers_and_animations();

        // Click DL rail button at (20, 52) to open DownloadDock.
        let pos = LogicalPosition::new(20.0, 52.0);
        view.window
            .dispatch_event(WindowEvent::PointerMoved { position: pos });
        view.window.dispatch_event(WindowEvent::PointerPressed {
            position: pos,
            button: PointerEventButton::Left,
        });
        slint::platform::update_timers_and_animations();
        view.window.dispatch_event(WindowEvent::PointerReleased {
            position: pos,
            button: PointerEventButton::Left,
        });
        slint::platform::update_timers_and_animations();
        assert!(
            view.state.borrow().download.open,
            "DL rail click must set download.open"
        );
        assert!(view._ui.get_dl_open());
        assert!(view._ui.get_dl_can_download());
        assert!(!view._ui.get_dl_can_cancel());
        assert!(!view._ui.get_dl_can_retry_failed());

        // Select stocks from active watchlist via Select All button.
        view._ui.invoke_dl_select_all();
        assert_eq!(view._ui.get_dl_selected_count(), 2);
        assert!(view
            .state
            .borrow()
            .pending_actions
            .iter()
            .any(|w| w == "dl:select-all"));

        // Check Coverage is read-only and never flips active state.
        view._ui.invoke_dl_coverage();
        assert!(!view._ui.get_dl_is_active());
        assert!(view
            .state
            .borrow()
            .pending_actions
            .iter()
            .any(|w| w == "dl:coverage"));

        // Clicking Download Data starts single active run immediately without fake 1% progress.
        view._ui.invoke_dl_download();
        assert!(!view._ui.get_dl_can_download());
        assert!(view._ui.get_dl_can_cancel());
        assert_eq!(view._ui.get_dl_overall_pct(), 0.0);
        let dl_count_1 = view
            .state
            .borrow()
            .pending_actions
            .iter()
            .filter(|w| *w == "dl:download")
            .count();
        assert_eq!(dl_count_1, 1);
        view._ui.invoke_dl_download(); // second click ignored while active
        let dl_count_2 = view
            .state
            .borrow()
            .pending_actions
            .iter()
            .filter(|w| *w == "dl:download")
            .count();
        assert_eq!(dl_count_2, 1);

        // Apply stalled RUNNING snapshot (WAITING FOR BROKER + chunk bar).
        {
            let mut st = view.state.borrow_mut();
            mdownload::apply_download_snapshot(
                &mut st.download,
                &serde_json::json!({
                    "busy": true,
                    "run_state": "RUNNING",
                    "phase_label": "WAITING FOR BROKER",
                    "cancel_acknowledged": false,
                    "status": {
                        "mode": "running",
                        "run_state": "RUNNING",
                        "phase_label": "WAITING FOR BROKER",
                        "run_symbol": "INFY",
                        "chunk_label": "1 / 3 chunks",
                        "overall_pct": 18.0,
                        "chunk_pct": 40.0,
                        "no_progress_s": 5,
                        "stall_note": "No progress for 5 seconds",
                        "progress_note": "No progress for 5 seconds"
                    },
                    "log": ["[Broker] Waiting"]
                }),
            );
        }
        apply_state(&view._ui, &view.state.borrow());
        assert_eq!(view._ui.get_dl_phase_label().as_str(), "WAITING FOR BROKER");
        assert_eq!(
            view._ui.get_dl_status().stall_note.as_str(),
            "No progress for 5 seconds"
        );
        assert!((view._ui.get_dl_chunk_pct() - 40.0).abs() < 0.01);

        // Closing while active asks confirmation instead of killing worker.
        view._ui.invoke_dl_toggle();
        assert!(view._ui.get_dl_close_confirm_open());
        assert!(view._ui.get_dl_open());
        view._ui.invoke_dl_dismiss_close_confirm();
        assert!(!view._ui.get_dl_close_confirm_open());

        // Cancel sets "Cancelling..." immediately without claiming ack before backend.
        view._ui.invoke_dl_cancel();
        assert_eq!(view._ui.get_dl_cancel_button_text().as_str(), "Cancelling…");
        assert!(!view._ui.get_dl_cancel_button_enabled());
        assert!(!view._ui.get_dl_status().cancel_acknowledged);
        assert!(view
            .state
            .borrow()
            .pending_actions
            .iter()
            .any(|w| w == "dl:cancel"));

        // Clear Log asks confirmation first, then clears log only.
        view._ui.invoke_dl_error_details();
        assert!(view._ui.get_dl_status().error_details_shown);
        view._ui.invoke_dl_request_clear_log();
        assert!(view._ui.get_dl_clear_log_confirm_open());
        view._ui.invoke_dl_cancel_clear_log();
        assert!(!view._ui.get_dl_clear_log_confirm_open());
        assert!(!view.state.borrow().download.log.is_empty());
        view._ui.invoke_dl_request_clear_log();
        view._ui.invoke_dl_confirm_clear_log();
        assert!(view.state.borrow().download.log.is_empty());
        assert!(view
            .state
            .borrow()
            .pending_actions
            .iter()
            .any(|w| w == "dl:log-clear"));

        // COMPLETED_WITH_ERRORS enables Retry Failed (1) -> sends dl:retry-failed.
        {
            let mut st = view.state.borrow_mut();
            mdownload::apply_download_snapshot(
                &mut st.download,
                &serde_json::json!({
                    "busy": false,
                    "run_state": "COMPLETED_WITH_ERRORS",
                    "phase_label": "COMPLETED WITH ERRORS",
                    "status": {"mode": "failed", "run_state": "COMPLETED_WITH_ERRORS", "failed_count": 1}
                }),
            );
        }
        apply_state(&view._ui, &view.state.borrow());
        assert!(view._ui.get_dl_can_retry_failed());
        assert_eq!(
            view._ui.get_dl_retry_button_text().as_str(),
            "Retry Failed (1)"
        );
        view._ui.invoke_dl_retry();
        assert!(view
            .state
            .borrow()
            .pending_actions
            .iter()
            .any(|w| w == "dl:retry-failed"));

        // Idle close dismisses dock cleanly.
        {
            let mut st = view.state.borrow_mut();
            mdownload::apply_download_snapshot(
                &mut st.download,
                &serde_json::json!({
                    "busy": false,
                    "run_state": "COMPLETED",
                    "phase_label": "COMPLETED",
                    "status": {"mode": "complete", "run_state": "COMPLETED", "failed_count": 0}
                }),
            );
        }
        apply_state(&view._ui, &view.state.borrow());
        assert!(view._ui.get_dl_can_download());
        assert!(!view._ui.get_dl_can_retry_failed());
        view._ui.invoke_dl_toggle();
        assert!(!view._ui.get_dl_open());
        let _ = view.render_into(&mut buf);
    }

    #[test]
    fn chart_opens_on_latest_preserves_scroll_and_has_no_live_button_hitbox() {
        let view = MarketView::create(1280, 720, 1.0).unwrap();
        let bars_json: Vec<serde_json::Value> = (0..400)
            .map(|i| {
                let day = 1 + (i / 25);
                let slot = i % 25;
                let total_mins = 9 * 60 + 15 + slot * 15;
                let close = 100.0 + (i as f64) * 0.25;
                serde_json::json!({
                    "time": format!("2026-11-{day:02} {:02}:{:02}:00", total_mins / 60, total_mins % 60),
                    "open": close - 0.5,
                    "high": close + 1.0,
                    "low": close - 1.0,
                    "close": close,
                    "volume": 10000 + i * 50,
                })
            })
            .collect();
        let snap = serde_json::json!({
            "symbols": [{"symbol": "INFY", "price": 200.0, "change_pct": 1.0}],
            "selected_symbol": "INFY",
            "watchlists": ["All Symbols"],
            "active_watchlist": "All Symbols",
            "timeframes": ["15m"],
            "timeframe": "15m",
            "exchange": "NSE",
            "status": "ready",
            "bars": bars_json,
        });
        {
            let mut st = view.state.borrow_mut();
            market::apply_snapshot_json(&mut st, &snap);
            st.live_market_open = false;
            st.live_conn_state = "CLOSED".to_string();
            st.live_timeframe_sec = 900;
            assert!(
                st.follow_latest,
                "chart must open following the latest candle"
            );
            assert!(
                st.visible_window()
                    .iter()
                    .any(|b| b.time == st.bars.last().unwrap().time),
                "opening viewport must include the latest candle"
            );
        }
        apply_state(&view._ui, &view.state.borrow());
        assert!(view._ui.get_countdown_visible());
        assert_eq!(view._ui.get_countdown_text().as_str(), "CLOSED");
        view.window.request_redraw();
        let mut buf = vec![0u8; 1280 * 720 * 3];
        let _ = view.render_into(&mut buf);

        // Scroll back: user's chosen position is preserved, even across a live candle delta.
        {
            let mut st = view.state.borrow_mut();
            assert!(st.apply(MarketAction::WheelPanX(0.35)));
            assert!(!st.follow_latest);
        }
        let scrolled_first = view.state.borrow().first;
        {
            let mut st = view.state.borrow_mut();
            let outcome = st.apply_live_delta(&serde_json::json!({
                "ok": true,
                "symbol": "INFY",
                "timeframe": "15m",
                "series_generation": 1,
                "connection_state": "LIVE",
                "market_open": true,
                "session_label": "OPEN",
                "candle_state": "PROVISIONAL",
                "closed_bars": [],
                "provisional_bar": {
                    "time": "2026-11-17 09:15:00",
                    "open": 199.75,
                    "high": 202.0,
                    "low": 199.5,
                    "close": 201.25,
                    "volume": 2500.0
                }
            }));
            assert!(outcome.bars_changed);
            assert_eq!(st.first, scrolled_first);
            assert!(!st.follow_latest);
        }
        apply_state(&view._ui, &view.state.borrow());
        view.window.request_redraw();
        let _ = view.render_into(&mut buf);

        // Click where the floating "Live" pill used to sit (bottom-right of plot):
        // no floating button or invisible TouchArea remains, so viewport stays scrolled.
        let price_axis_w = view._ui.get_price_axis_w();
        let old_live_btn = LogicalPosition::new(1280.0 - price_axis_w - 60.0, 720.0 - 24.0 - 20.0);
        view.window.dispatch_event(WindowEvent::PointerMoved {
            position: old_live_btn,
        });
        view.window.dispatch_event(WindowEvent::PointerPressed {
            position: old_live_btn,
            button: PointerEventButton::Left,
        });
        slint::platform::update_timers_and_animations();
        view.window.dispatch_event(WindowEvent::PointerReleased {
            position: old_live_btn,
            button: PointerEventButton::Left,
        });
        slint::platform::update_timers_and_animations();

        assert_eq!(view.state.borrow().first, scrolled_first);
        assert!(!view.state.borrow().follow_latest);
        assert!(view.state.borrow().pending_actions.is_empty());
    }
}
