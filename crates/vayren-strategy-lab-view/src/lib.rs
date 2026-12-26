//! Embeddable native Strategy Lab view — offscreen Slint host for the legacy shell.
//!
//! Architecture (AI_ENTRY.md §1: Rust+Slint owns ALL native UI state and
//! presentation) mirrors `vayren-portfolio-view` 1:1:
//!
//! ```text
//! legacy main window (SAME process, legacy GUI thread only)
//!   │  SlintStrategyLabHost (dumb viewport: blits pixels, forwards events)
//!   │  C ABI below (plain integers, UTF-8 JSON, RGB bytes — no objects)
//!   ▼
//! THIS crate (Rust view-model, reused from vayren-domain — single owner)
//!   │  lab::LabState / lab::project / lab::apply_snapshot_json
//!   │  LabHostWindow (hosts the EXISTING verified StrategyLabScreen;
//!   │    ui/lab_host.slint is pure pass-through, zero visual delta)
//!   │  MinimalSoftwareWindow (documented Slint offscreen path, no event loop)
//! ```
//!
//! Interaction: Slint callbacks route through `LabState::interaction_*` (the
//! view reacts optimistically) and queue a pending action; the legacy host drains
//! actions via `vayren_strategy_lab_view_next_action` and forwards them to the
//! Python backend, whose next snapshot echoes the authoritative result.
//!
//! Threading: every C ABI function must be called on the SAME thread that
//! created the view. Violations return `-6`, never UB.
//!
//! Error codes: `-1` null view · `-2` null pointer · `-3` invalid UTF-8 ·
//! `-4` invalid JSON · `-5` bad argument · `-6` wrong thread ·
//! `-7` platform setup failed · `-9` internal panic.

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
use slint::{ComponentHandle, LogicalPosition, PhysicalSize, Rgb8Pixel, VecModel};
use vayren_domain::lab::{self, LabState};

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
        candles: Rc::new(VecModel::from(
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
        levels: Rc::new(VecModel::from(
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
        plot_segments: Rc::new(VecModel::from(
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
        markers: Rc::new(VecModel::from(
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
        ray_levels: Rc::new(VecModel::from(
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
    match slint::platform::set_platform(Box::new(EmbedPlatform)) {
        Ok(()) => Ok(()),
        // Slint already initialized in this process (other native hosts):
        // this platform is interchangeable, proceed.
        Err(_) => Ok(()),
    }
}

pub struct LabView {
    window: Rc<MinimalSoftwareWindow>,
    _ui: LabHostWindow,
    state: Rc<RefCell<LabState>>,
    width_px: u32,
    height_px: u32,
    scale_factor: f32,
    thread: std::thread::ThreadId,
}

/// Mirror of `shell::apply_lab` on the standalone shell — same view-model,
/// different bind target. If one changes shape, so must the other.
fn apply_state(ui: &LabHostWindow, state: &LabState) {
    let view = lab::project(state);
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
        trade_needle: view.trade_needle.clone().into(),
        trade_symbol: view.trade_symbol.into(),
        // Trade blotter: counters, filter/sort state and the selected trade.
        trade_summary: view.trade_summary.into(),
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
        universe_chips: Rc::new(slint::VecModel::from(
            view.universe_chips
                .iter()
                .cloned()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
        saved_universe_chips: Rc::new(slint::VecModel::from(
            view.saved_universe_chips
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
        universe_count_line: view.universe_count_line.into(),
        universe_state: view.universe_state.into(),
        universe_error: view.universe_error.into(),
        universe_exchange: view.universe_exchange.into(),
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
        // §02 CONFIGURE — same fields the shell pushes, so the standalone
        // view and the embedded screen render identically.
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
        // Live run progress — same fields the shell pushes.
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
    // Ranking virtual-window geometry: the host is a pass-through, so the same
    // Rust-derived window the shell pushes must land here too.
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
    // Trade blotter window: same Rust-derived geometry as the shell pushes, so
    // the host stays a faithful pass-through of the screen.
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
    ui.set_date_presets(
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
    ui.set_range_preset_labels(
        Rc::new(slint::VecModel::from(
            view.range_presets
                .into_iter()
                .map(|p| slint::SharedString::from(p.label))
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_tf_short(
        Rc::new(slint::VecModel::from(
            view.tf_short
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_library(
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
    ui.set_sym_strategy_options(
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
    ui.set_kpis(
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
    ui.set_ranking(
        Rc::new(slint::VecModel::from(
            view.ranking
                .into_iter()
                .enumerate()
                .map(|(i, r)| {
                    let ext = view.ranking_ext.get(i);
                    LabRankRow {
                        rank: r.rank.into(),
                        symbol: r.symbol.into(),
                        pnl: r.pnl.into(),
                        ret: r.ret.into(),
                        wl: ext.map(|e| e.wl.clone()).unwrap_or_default().into(),
                        trades: r.trades.into(),
                        win: r.win.into(),
                        pf: r.pf.into(),
                        exp: ext.map(|e| e.exp.clone()).unwrap_or_default().into(),
                        exp_tone: ext.map(|e| e.exp_tone).unwrap_or(0),
                        dd: r.dd.into(),
                        sharpe: r.sharpe.into(),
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
    ui.set_trades(
        Rc::new(slint::VecModel::from(
            view.trades
                .into_iter()
                .map(|t| LabTradeRow {
                    no: t.no.into(),
                    abs_index: t.abs_index,
                    symbol: t.symbol.into(),
                    side: t.side.into(),
                    entry: t.entry.into(),
                    entry_px: t.entry_px.into(),
                    exit: t.exit.into(),
                    exit_px: t.exit_px.into(),
                    pnl: t.pnl.into(),
                    r: t.r.into(),
                    bars: t.bars.into(),
                    reason: t.reason.into(),
                    pnl_tone: t.pnl_tone.cell(),
                    selected: t.selected,
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    // Domain points are already normalized 0..1 and Slint plots them
    // normalized (the old x1000/y300 scaling rendered series off-plot).
    let to_points = |series: &[(f32, f32)]| -> Vec<LabPoint> {
        series
            .iter()
            .filter(|(x, y)| x.is_finite() && y.is_finite())
            .map(|(x, y)| LabPoint { x: *x, y: *y })
            .filter(|p| p.x.is_finite() && p.y.is_finite())
            .collect()
    };
    ui.set_equity(Rc::new(slint::VecModel::from(to_points(&view.equity))).into());
    ui.set_drawdown(Rc::new(slint::VecModel::from(to_points(&view.drawdown))).into());
    ui.set_params(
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
    ui.set_timeframes(
        Rc::new(slint::VecModel::from(
            view.timeframes
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_rankby_labels(
        Rc::new(slint::VecModel::from(
            view.rankby_labels
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_rank_heads(
        Rc::new(slint::VecModel::from(
            view.rank_heads
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_trade_heads(
        Rc::new(slint::VecModel::from(
            view.trade_heads
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let detail = view.detail.unwrap_or_default();
    ui.set_detail_metrics(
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
    ui.set_detail_equity(Rc::new(slint::VecModel::from(to_points(&detail.equity))).into());
    ui.set_board_labels(
        Rc::new(slint::VecModel::from(
            view.compare
                .board
                .iter()
                .map(|r| slint::SharedString::from(r.label.clone()))
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_board_columns(
        Rc::new(slint::VecModel::from(
            view.compare
                .board_symbols
                .iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_board_trades(
        Rc::new(slint::VecModel::from(
            view.compare
                .board_trades
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    let cols = view.compare.board_symbols.len().max(1) as i32;
    ui.set_board_cols(cols);
    ui.set_board_cells(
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
    ui.set_matrix(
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
    ui.set_compare_ranking(
        Rc::new(slint::VecModel::from(
            view.compare
                .ranking
                .into_iter()
                .map(|r| LabRankRow {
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
                })
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_equity_buy(Rc::new(slint::VecModel::from(to_points(&view.compare.equity_buy))).into());
    ui.set_equity_sell(Rc::new(slint::VecModel::from(to_points(&view.compare.equity_sell))).into());
    ui.set_drawdown_buy(
        Rc::new(slint::VecModel::from(to_points(&view.compare.drawdown_buy))).into(),
    );
    ui.set_drawdown_sell(
        Rc::new(slint::VecModel::from(to_points(
            &view.compare.drawdown_sell,
        )))
        .into(),
    );
    ui.set_sym_visible(
        Rc::new(slint::VecModel::from(
            view.sym_visible
                .into_iter()
                .map(slint::SharedString::from)
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_sym_visible_on(Rc::new(slint::VecModel::from(view.sym_visible_on)).into());
    ui.set_sym_visible_exchange(
        Rc::new(slint::VecModel::from(
            view.sym_visible_exchange
                .iter()
                .map(|s| slint::SharedString::from(s.as_str()))
                .collect::<Vec<_>>(),
        ))
        .into(),
    );
    ui.set_filter_active(lab::filter_kind(state.filter));
}

fn wire_view(ui: &LabHostWindow, state: Rc<RefCell<LabState>>) {
    // Slint reports, Rust mutates centrally (optimistic local + queued action).
    let bind =
        |ui: &LabHostWindow, state: &Rc<RefCell<LabState>>, handler: fn(&mut LabState, i32)| {
            let strong = state.clone();
            let weak = ui.as_weak();
            move |arg: i32| {
                {
                    let mut guard = strong.borrow_mut();
                    handler(&mut guard, arg);
                }
                if let Some(ui) = weak.upgrade() {
                    apply_state(&ui, &strong.borrow());
                }
            }
        };
    ui.on_library_picked(bind(ui, &state, |s, i| {
        if i < 0 {
            return;
        }
        s.interaction_select(i as usize);
    }));
    ui.on_filter_picked(bind(ui, &state, |s, i| {
        s.interaction_filter(match i {
            1 => lab::LibFilter::Favorites,
            2 => lab::LibFilter::Recent,
            _ => lab::LibFilter::All,
        });
    }));
    ui.on_mode_picked(bind(ui, &state, |s, i| {
        s.interaction_mode(lab::LabMode::from_kind(i));
    }));
    ui.on_tab_picked(bind(ui, &state, |s, i| {
        if i < 0 {
            return;
        }
        s.interaction_tab(i as usize)
    }));
    let strong = state.clone();
    let weak = ui.as_weak();
    ui.on_run_requested(move || {
        strong.borrow_mut().interaction_run();
        if let Some(ui) = weak.upgrade() {
            apply_state(&ui, &strong.borrow());
        }
    });
    let strong = state.clone();
    let weak = ui.as_weak();
    ui.on_search_changed(move |text| {
        strong.borrow_mut().interaction_search(text.as_str());
        if let Some(ui) = weak.upgrade() {
            apply_state(&ui, &strong.borrow());
        }
    });
    let bind0 = |ui: &LabHostWindow, state: &Rc<RefCell<LabState>>, handler: fn(&mut LabState)| {
        let strong = state.clone();
        let weak = ui.as_weak();
        move || {
            {
                let mut guard = strong.borrow_mut();
                handler(&mut guard);
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        }
    };
    ui.on_save_requested(bind0(ui, &state, |s| s.interaction_save()));
    ui.on_compile_requested(bind0(ui, &state, |s| s.interaction_compile()));
    ui.on_new_requested(bind0(ui, &state, |s| s.interaction_simple("new")));
    ui.on_row_menu(bind(ui, &state, |s, i| {
        if i < 0 {
            return;
        }
        s.interaction_simple(&format!("menu:{i}"));
    }));
    ui.on_trade_picked(bind(ui, &state, |s, i| {
        s.interaction_trade_pick(i);
    }));
    ui.on_run_buy_requested(bind0(ui, &state, |s| s.interaction_simple("runbuy")));
    ui.on_run_sell_requested(bind0(ui, &state, |s| s.interaction_simple("runsell")));
    ui.on_run_all_requested(bind0(ui, &state, |s| s.interaction_simple("runall")));
    ui.on_cmp_side_picked(bind(ui, &state, |s, i| {
        s.interaction_cmpside(i);
    }));
    ui.on_sym_open(bind0(ui, &state, |s| s.interaction_symopen()));
    ui.on_sym_close(bind0(ui, &state, |s| s.interaction_symclose()));
    ui.on_sym_clear(bind0(ui, &state, |s| s.interaction_symclear()));
    ui.on_sym_apply(bind0(ui, &state, |s| s.interaction_symapply()));
    ui.on_sym_all_visible(bind0(ui, &state, |s| s.interaction_symall()));
    ui.on_rank_order_toggled(bind0(ui, &state, |s| s.interaction_ranktoggle()));
    ui.on_stock_unit_picked(bind(ui, &state, |s, u| s.interaction_stock_unit(u)));
    ui.on_rank_step(bind(ui, &state, |s, d| s.interaction_rank_step(d)));
    ui.on_lens_picked(bind(ui, &state, |s, i| s.interaction_lens(i)));
    ui.on_equity_select_picked(bind(ui, &state, |s, i| s.interaction_equity_view(i)));
    ui.on_inspector_close(bind0(ui, &state, |s| s.interaction_detail_close()));
    ui.on_reset_requested(bind0(ui, &state, |s| s.interaction_reset()));
    ui.on_diag_link_clicked(bind0(ui, &state, |s| s.interaction_lens(1)));
    ui.on_export_trades_requested(bind0(ui, &state, |s| {
        s.interaction_simple("exporttrades");
    }));
    let strong = state.clone();
    let weak = ui.as_weak();
    ui.on_rank_picked(move |symbol| {
        {
            let mut guard = strong.borrow_mut();
            guard.interaction_rank_picked(symbol.as_str());
        }
        if let Some(ui) = weak.upgrade() {
            apply_state(&ui, &strong.borrow());
        }
    });
    // String-carrying editors: local mirror + queued backend commit.
    macro_rules! on_text {
        ($on:ident, $act:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$on(move |text| {
                {
                    let mut guard = strong.borrow_mut();
                    $act(&mut guard, text.as_str());
                }
                if let Some(ui) = weak.upgrade() {
                    apply_state(&ui, &strong.borrow());
                }
            });
        }};
    }
    on_text!(on_code_changed, LabState::interaction_codeedit);
    on_text!(on_timeframe_picked, LabState::interaction_timeframe);
    on_text!(on_capital_committed, LabState::interaction_capital);
    on_text!(on_rank_search_changed, LabState::interaction_ranksearch);
    on_text!(on_rankby_picked, LabState::interaction_rankby);
    on_text!(on_trade_filter_changed, LabState::interaction_tradefilter);
    on_text!(on_sym_search_changed, LabState::interaction_symsearch);
    on_text!(on_trade_search_changed, LabState::interaction_tradefilter);
    // Numeric callbacks (scroll / viewport px): same commit + re-project contract.
    macro_rules! on_num {
        ($on:ident, $act:expr) => {{
            let strong = state.clone();
            let weak = ui.as_weak();
            ui.$on(move |value| {
                {
                    let mut guard = strong.borrow_mut();
                    $act(&mut guard, value);
                }
                if let Some(ui) = weak.upgrade() {
                    apply_state(&ui, &strong.borrow());
                }
            });
        }};
    }
    on_num!(on_rank_scrolled, LabState::interaction_rank_scroll);
    on_num!(on_rank_scroll_to, LabState::interaction_rank_scroll_to);
    on_num!(
        on_rank_viewport_reported,
        LabState::interaction_rank_viewport
    );
    on_num!(on_trade_scrolled, LabState::interaction_trade_scroll);
    on_num!(
        on_trade_viewport_reported,
        LabState::interaction_trade_viewport
    );
    ui.on_trade_sort_picked(bind(ui, &state, |s, i| s.interaction_tradesort(i)));
    ui.on_trade_sort_order_toggled(bind0(ui, &state, |s| s.interaction_trade_sort_toggle()));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_trade_symbol_picked(move |symbol| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_trade_symbol(symbol.as_str());
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
    }
    ui.on_trade_side_picked(bind(ui, &state, |s, i| s.interaction_trade_side(i)));
    ui.on_trade_result_picked(bind(ui, &state, |s, i| s.interaction_trade_result(i)));
    ui.on_trade_detail_close(bind0(ui, &state, |s| s.interaction_trade_detail_close()));
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_sym_remove(move |symbol| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_symremove(symbol.as_str());
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let strong_src = strong.clone();
        let weak_src = weak.clone();
        ui.on_sym_toggle(move |symbol| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_symtoggle(symbol.as_str());
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
        ui.on_sym_source_picked(move |name| {
            {
                let mut guard = strong_src.borrow_mut();
                guard.interaction_symsource_strategy(name.as_str());
            }
            if let Some(ui) = weak_src.upgrade() {
                apply_state(&ui, &strong_src.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_sym_strategy_search(move |text| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_sym_strategy_search(text.as_str());
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_param_committed(move |key, text| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_param(key.as_str(), text.as_str());
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
    }
    {
        let strong = state.clone();
        let weak = ui.as_weak();
        let strong_m = strong.clone();
        let weak_m = weak.clone();
        ui.on_dates_committed(move |start, end| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_dates(start.as_str(), end.as_str());
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
        ui.on_dates_manual_picked(move |from, to| {
            {
                let mut guard = strong_m.borrow_mut();
                guard.interaction_dates_manual(from.as_str(), to.as_str());
            }
            if let Some(ui) = weak_m.upgrade() {
                apply_state(&ui, &strong_m.borrow());
            }
        });
    }
    {
        // A range preset is the same commit contract as the picker's Apply.
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_range_preset_picked(move |index: i32| {
            {
                let mut guard = strong.borrow_mut();
                guard.interaction_range_preset(index);
            }
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
    }
    {
        // Progress events arrive through the same JSON the snapshot uses.
        let strong = state.clone();
        let weak = ui.as_weak();
        ui.on_run_cancel_requested(move || {
            strong.borrow_mut().interaction_run_cancel();
            if let Some(ui) = weak.upgrade() {
                apply_state(&ui, &strong.borrow());
            }
        });
    }
}

/// Adopt a measured progress event (shared by every host that renders the Lab).
pub fn apply_progress_json(state: &mut LabState, value: &serde_json::Value) {
    state.apply_progress(value);
}

fn view_of<'a>(ptr: *mut LabView) -> Result<&'a mut LabView, i32> {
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
pub extern "C" fn vayren_strategy_lab_abi_version() -> c_uint {
    ABI_VERSION
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_create(
    width_px: c_uint,
    height_px: c_uint,
    scale_factor: c_float,
) -> *mut LabView {
    match catch_unwind(AssertUnwindSafe(|| {
        LabView::create(width_px, height_px, scale_factor)
    })) {
        Ok(Ok(view)) => Box::into_raw(view),
        _ => std::ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_destroy(view: *mut LabView) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if !view.is_null() {
            // SAFETY: inverse of `Box::into_raw` in `create`.
            unsafe { drop(Box::from_raw(view)) };
        }
    }));
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_resize(
    view: *mut LabView,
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
/// `strategy_lab_snapshot_dict` on the Python side; parsed defensively by
/// `lab::apply_snapshot_json`). Returns 0 on success, -4 on invalid JSON.
#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_set_snapshot(
    view: *mut LabView,
    json_utf8: *const c_char,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        let text = cstr(json_utf8)?;
        let value: serde_json::Value = serde_json::from_str(text).map_err(|_| -4)?;
        {
            let mut state = view.state.borrow_mut();
            lab::apply_snapshot_json(&mut state, &value);
        }
        apply_state(&view._ui, &view.state.borrow());
        view.window.request_redraw();
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_tick(view: *mut LabView) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        slint::platform::update_timers_and_animations();
        Ok(0)
    })
}

/// Pop the oldest queued user action into `out_utf8` (`out_len` bytes).
/// Returns bytes written (>0), 0 when the queue is empty, -5 when the buffer
/// is too small (the action stays queued; the host must retry with room).
#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_next_action(
    view: *mut LabView,
    out_utf8: *mut c_uchar,
    out_len: usize,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        if out_utf8.is_null() {
            return Err(-2);
        }
        let action = {
            let state = view.state.borrow_mut();
            state.pending_actions.first().cloned()
        };
        let Some(action) = action else { return Ok(0) };
        let bytes = action.as_bytes();
        if bytes.len() > out_len {
            return Err(-5);
        }
        // SAFETY: contract guarantees a writable `out_len`-byte buffer and we
        // checked `bytes.len() <= out_len`.
        let out = unsafe { std::slice::from_raw_parts_mut(out_utf8, bytes.len()) };
        out.copy_from_slice(bytes);
        let mut state = view.state.borrow_mut();
        state.pending_actions.remove(0);
        Ok(bytes.len() as i32)
    })
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_render(
    view: *mut LabView,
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
    view: *mut LabView,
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
pub extern "C" fn vayren_strategy_lab_view_pointer_move(
    view: *mut LabView,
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
    view: *mut LabView,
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
pub extern "C" fn vayren_strategy_lab_view_pointer_press(
    view: *mut LabView,
    x: c_float,
    y: c_float,
    button: c_int,
) -> c_int {
    pointer_button_event(view, true, x, y, button)
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_pointer_release(
    view: *mut LabView,
    x: c_float,
    y: c_float,
    button: c_int,
) -> c_int {
    pointer_button_event(view, false, x, y, button)
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_pointer_leave(view: *mut LabView) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        view.window.dispatch_event(WindowEvent::PointerExited);
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_scroll(
    view: *mut LabView,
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

/// Control-key grammar from the legacy host (`KEY+<legacy code>`, `CTRL+<legacy code>`).
/// Arrows step the real blotter selection, Enter re-focuses it, Ctrl+S saves
/// with the working buffer, Ctrl+Return runs — the legacy `eventFilter`/
/// shortcut semantics, executed on the backend via the action queue.
fn handle_control_key(view: &LabView, payload: &str) -> bool {
    let (action, save_with_buffer) = match payload {
        // legacy.Key_Up / Key_Down / Key_Return+Enter (blotter eventFilter codes).
        "KEY+16777235" => ("tradeup".to_string(), false),
        "KEY+16777237" => ("tradedown".to_string(), false),
        "KEY+16777220" | "KEY+16777221" => ("tradeenter".to_string(), false),
        "CTRL+83" => (String::new(), true),
        "CTRL+16777220" | "CTRL+16777221" => ("run".to_string(), false),
        _ => return false,
    };
    {
        let mut state = view.state.borrow_mut();
        if save_with_buffer {
            state.interaction_save();
        } else if action == "run" {
            state.interaction_run();
        } else {
            state.interaction_simple(&action);
        }
    }
    apply_state(&view._ui, &view.state.borrow());
    view.window.request_redraw();
    true
}

#[no_mangle]
pub extern "C" fn vayren_strategy_lab_view_key(
    view: *mut LabView,
    text_utf8: *const c_char,
    pressed: c_int,
) -> c_int {
    guard(|| {
        let view = view_of(view)?;
        view.check_thread()?;
        let text: slint::SharedString = cstr(text_utf8)?.into();
        if pressed != 0 {
            let owned = text.as_str().to_string();
            if (owned.starts_with("KEY+") || owned.starts_with("CTRL+"))
                && handle_control_key(view, &owned)
            {
                return Ok(0);
            }
            view.window.dispatch_event(WindowEvent::KeyPressed { text });
        } else {
            view.window
                .dispatch_event(WindowEvent::KeyReleased { text });
        }
        Ok(0)
    })
}

impl LabView {
    fn create(width_px: u32, height_px: u32, scale_factor: f32) -> Result<Box<Self>, i32> {
        if width_px == 0 || height_px == 0 {
            return Err(-5);
        }
        ensure_platform()?;
        let scale = scale_factor.clamp(MIN_SCALE, MAX_SCALE);
        let window = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
        PENDING_WINDOW.with(|slot| slot.borrow_mut().replace(window.clone()));
        let ui = LabHostWindow::new().map_err(|_| -7)?;
        PENDING_WINDOW.with(|slot| slot.borrow_mut().take());
        let state = Rc::new(RefCell::new(LabState::default()));
        wire_view(&ui, state.clone());
        apply_state(&ui, &state.borrow());
        let mut view = Box::new(LabView {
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
            renderer.render(pixels, stride);
        });
        Ok(painted)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshot_feeds_canonical_state_end_to_end() {
        // No window/platform needed: bridge parsing is pure.
        let mut state = LabState::default();
        let value: serde_json::Value = serde_json::from_str(
            r#"{"strategies":[{"name":"OBR","description":"","tags":[],"version":"1.0",
               "modified":"11 Sep 26","last_backtest":"—","favorite":true}],
               "selected_name":"OBR","mode":"buy","run":"ready","engine_wired":false,
                "config":{"universe":"RELIANCE","timeframe":"15m","dates":"02 Jan → 11 Sep",
                "capital":"₹10,00,000"}}"#,
        )
        .unwrap();
        lab::apply_snapshot_json(&mut state, &value);
        assert_eq!(state.strategies.len(), 1);
        assert_eq!(state.selected, Some(0));
        let view = lab::project(&state);
        assert_eq!(view.name, "OBR");
        assert!(!view.run_enabled); // engine not wired yet: honest RUN state
    }
}
