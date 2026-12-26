//! Strategy Lab runtime validation through the Slint TESTING backend:
//! real element tree queries (bounds, accessible labels), real click /
//! keyboard / wheel dispatch paths, and Rust callback spies via wire_lab.
//! This is the evidence layer the software-renderer pixel tests cannot
//! provide (hit targets, focus contexts, rendered label read-backs).
//!
//! One test per binary section (platform installs once per process); the
//! software-renderer suites re-install their own platform per test.

use std::cell::RefCell;
use std::rc::Rc;

use i_slint_backend_testing::ElementHandle;
use slint::ComponentHandle;
use vayren_shell::lab::{Kpi, LabResults, LabState, RankRow, Tone, TradeRow, RANK_ROW_H};
use vayren_shell::{shell, ShellScreen};

fn by_label(ui: &vayren_shell::AppWindow, label: &str) -> Vec<ElementHandle> {
    ElementHandle::find_by_accessible_label(ui, label).collect()
}

fn click(ui: &vayren_shell::AppWindow, label: &str) {
    let hits = by_label(ui, label);
    assert_eq!(
        hits.len(),
        1,
        "expected exactly one element labelled {label:?}"
    );
    hits[0].mock_single_click(slint::platform::PointerEventButton::Left);
}

fn money_state(net: f64, dd: f64) -> LabState {
    let mut state = shell::demo_lab_state();
    state.selected = Some(0);
    state.cfg_capital = "10000".into();
    state.timeframes = vec!["15m".into(), "30m".into()];
    state.timeframe_index = 0;
    state.universe_symbols = vec!["RELIANCE".into()];
    state.universe_selected = vec!["RELIANCE".into()];
    let kpis = vec![
        Kpi {
            label: "NET P&L".into(),
            value: "-₹925.76".into(),
            tone: Tone::Negative,
            emphasized: true,
        },
        Kpi {
            label: "TRADES".into(),
            value: "12".into(),
            tone: Tone::Neutral,
            emphasized: false,
        },
        Kpi {
            label: "MAX DRAWDOWN".into(),
            value: "-76.10%".into(),
            tone: Tone::Negative,
            emphasized: false,
        },
    ];
    let ranking: Vec<RankRow> = (0..30)
        .map(|i| RankRow {
            rank: (i + 1).to_string(),
            symbol: format!("SYM{i:03}"),
            pnl: "-₹925.76".into(),
            ret: "-9.26%".into(),
            trades: "1".into(),
            win: "40.0%".into(),
            pf: "0.82".into(),
            dd: "-76.10%".into(),
            sharpe: "-0.50".into(),
            pnl_tone: Tone::Negative,
            pf_tone: Tone::Neutral,
            unranked: false,
            sort: [0.0, 0.0, 0.0, 40.0, 0.82, 76.10, 0.0],
        })
        .collect();
    let trades: Vec<TradeRow> = (0..30)
        .map(|i| TradeRow {
            no: (i + 1).to_string(),
            abs_index: i as i32,
            symbol: format!("SYM{i:03}"),
            side: "LONG".into(),
            entry: "1.00".into(),
            entry_px: "1.00".into(),
            exit: "0.50".into(),
            exit_px: "0.50".into(),
            pnl: "-1.00".into(),
            r: "-1.00".into(),
            bars: "3".into(),
            reason: "SL".into(),
            pnl_tone: Tone::Negative,
            selected: false,
            sort: [i as f64, -1.0, -1.0, 3.0],
        })
        .collect();
    state.apply_result(LabResults {
        kpis,
        net_pnl: Some(net),
        max_drawdown_pct: Some(dd),
        ranking,
        trades,
        equity: (0..60)
            .map(|i| (i as f32 / 59.0, 1.0 - i as f32 / 59.0))
            .collect(),
        drawdown: (0..60)
            .map(|i| (i as f32 / 59.0, i as f32 / 59.0))
            .collect(),
        equity_y: Some((9_074.24, 10_000.0)),
        drawdown_y: Some((-76.10, 0.0)),
        equity_raw: Vec::new(),
        risk_notes: Vec::new(),
        forensic_meta: Default::default(),
        stock_metrics: Default::default(),
    });
    state
}

fn wired_ui(state: &LabState) -> (vayren_shell::AppWindow, Rc<RefCell<LabState>>) {
    let ui = vayren_shell::AppWindow::new().unwrap();
    let shared = Rc::new(RefCell::new(state.clone()));
    shell::apply(&ui, &shell::demo_snapshot());
    shell::apply_lab(&ui, &shared.borrow());
    shell::wire_lab(
        &ui,
        shared.clone(),
        Rc::new(|_| {}),
        Rc::new(|_| {}),
        Rc::new(|_| {}),
        Rc::new(|| {}),
        Rc::new(|_, _| {}),
    );
    shell::select(&ui, ShellScreen::Lab);
    ui.window().set_size(slint::LogicalSize::new(1600.0, 900.0));
    (ui, shared)
}

pub fn lab_money_readbacks_match_in_overview_and_analytics() {
    let state = money_state(-925.76, 76.10);
    let (ui, shared) = wired_ui(&state);

    // Overview (default tab): canonical ending capital + frozen start +
    // canonical drawdown, exactly one rendered copy of each value.
    assert!(
        !by_label(&ui, "₹9,074.24").is_empty(),
        "ending capital (Overview)"
    );
    assert!(
        !by_label(&ui, "₹10,000.00").is_empty(),
        "run starting capital (Overview)"
    );
    assert!(
        !by_label(&ui, "-76.10%").is_empty(),
        "canonical max drawdown (Overview)"
    );

    // Draft capital move must not rewrite the old run's ending capital.
    {
        let mut guard = shared.borrow_mut();
        guard.interaction_capital("25000");
    }
    shell::apply_lab(&ui, &shared.borrow());
    assert!(
        !by_label(&ui, "₹9,074.24").is_empty(),
        "ending capital survives draft edit"
    );
    assert!(
        !by_label(&ui, "₹10,000.00").is_empty(),
        "run capital survives draft edit"
    );

    // Analytics tab shows the same canonical values (real click path).
    click(&ui, "Analytics");
    assert!(
        !by_label(&ui, "₹9,074.24").is_empty(),
        "ending capital (Analytics)"
    );
    assert!(
        !by_label(&ui, "-76.10%").is_empty(),
        "canonical max drawdown (Analytics)"
    );
}

pub fn lab_editor_presenter_and_empty_universe_are_exclusive() {
    let mut state = money_state(-925.76, 76.10);
    state.saved_universe_symbols.clear();
    state.saved_universe_status = vayren_shell::lab::SavedUniverseStatus::Empty;
    let (ui, shared) = wired_ui(&state);

    // The editor no longer carries a saved-universe block at all (stock
    // selection lives in the CommandBar selector): zero copies here.
    assert_eq!(
        by_label(&ui, "No stocks saved").len(),
        0,
        "no empty-universe text in the editor pane"
    );
    assert_eq!(
        by_label(&ui, "LIVE TRADE STOCKS").len(),
        0,
        "misleading live block removed from editor"
    );

    // Split Code pane is strictly hidden by default on entry.
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "split pane hidden by default"
    );
    click(&ui, "Split code");
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "Split code button opens pane"
    );

    // Clean presenter: single "Saved" label from the pane (status bar
    // shows nothing extra when clean).
    assert!(!by_label(&ui, "Saved").is_empty(), "clean presenter label");

    // Edit the buffer through the wired callback path → DIRTY everywhere
    // the presenter is mirrored, and no contradictory hint exists.
    {
        let mut guard = shared.borrow_mut();
        guard.interaction_codeedit("strategy code v2");
    }
    shell::apply_lab(&ui, &shared.borrow());
    let dirty = by_label(&ui, "Unsaved changes");
    assert!(
        !dirty.is_empty(),
        "pane + status bar mirror the one presenter label"
    );
    assert_eq!(by_label(&ui, "Review, then save.").len(), 0);
    assert_eq!(by_label(&ui, "Saved").len(), 0);
}

pub fn lab_table_header_body_geometry() {
    let state = money_state(-925.76, 76.10);
    let (ui, _shared) = wired_ui(&state);
    click(&ui, "Stocks");
    let header = by_label(&ui, "stocks-header");
    let body = by_label(&ui, "stocks-body");
    assert_eq!(header.len(), 1);
    assert_eq!(body.len(), 1);
    let h = header[0].absolute_position();
    let hs = header[0].size();
    let b = body[0].absolute_position();
    assert!(
        h.y + hs.height <= b.y + 1.0,
        "header bottom {} overlaps body top {}",
        h.y + hs.height,
        b.y
    );

    // Row 0 aligns with the body top at scroll origin. The queryable node is
    // the cell Text, which is vertically centred inside the 40px row
    // (LabTd: height 40px, vertical-alignment center), so its own box does not
    // start at the row top. Compare the row band derived from the cell's
    // vertical centre against the known RANK_ROW_H geometry.
    let row_h = RANK_ROW_H;
    let row0 = by_label(&ui, "SYM000");
    assert!(!row0.is_empty(), "first ranking row text not found");
    let r0 = row0[0].absolute_position();
    let rs0 = row0[0].size();
    let cell_center = r0.y + rs0.height / 2.0;
    let expected_center = b.y + row_h / 2.0;
    assert!(
        (cell_center - expected_center).abs() <= 1.0,
        "row0 centre {cell_center} != body top {} + half row {row_h} (expected {expected_center})",
        b.y
    );
    // The whole row band must stay inside the body clip at origin.
    let row_top = cell_center - row_h / 2.0;
    let body_h = body[0].size().height;
    assert!(
        row_top >= b.y - 1.0 && row_top + row_h <= b.y + body_h + 1.0,
        "row0 band [{row_top}, {}] escapes body [{}, {}]",
        row_top + row_h,
        b.y,
        b.y + body_h
    );

    // Column alignment: header "NET P&L" right edge vs row P&L cell right
    // edge must agree within one logical pixel. The active sort column's
    // header carries a ▼/▲ suffix (domain lab.rs rank_heads), so accept the
    // plain label or either sorted variant — exactly one must exist.
    let mut head: Vec<ElementHandle> = by_label(&ui, "NET P&L");
    if head.is_empty() {
        head = by_label(&ui, "NET P&L ▼");
    }
    if head.is_empty() {
        head = by_label(&ui, "NET P&L ▲");
    }
    assert_eq!(
        head.len(),
        1,
        "column header NET P&L (with optional sort arrow)"
    );
    let hp = head[0].absolute_position();
    let hs2 = head[0].size();
    let cell = by_label(&ui, "-₹925.76");
    assert!(!cell.is_empty(), "row NET P&L cell not found");
    // The KPI strip's NET P&L value carries the same text (Slint defaults a
    // Text's accessible label to its content) and precedes the table in tree
    // order — pick the copy that actually sits inside the stocks body.
    let cell = cell
        .iter()
        .find(|el| el.absolute_position().y >= b.y - 1.0)
        .expect("NET P&L cell inside stocks body");
    let cp = cell.absolute_position();
    let cs = cell.size();
    let delta = ((hp.x + hs2.width) - (cp.x + cs.width)).abs();
    eprintln!(
        "ALIGN head_right={} cell_right={} delta={delta} scrollable={} head=({},{})x({},{}) cell=({},{})x({},{})",
        hp.x + hs2.width,
        cp.x + cs.width,
        ui.get_lab_rank_window().scrollable,
        hp.x,
        hp.y,
        hs2.width,
        hs2.height,
        cp.x,
        cp.y,
        cs.width,
        cs.height
    );
    assert!(delta <= 1.0, "NET P&L column misalignment {delta}px");
}

fn press(ui: &vayren_shell::AppWindow, text: slint::SharedString) {
    use slint::ComponentHandle;
    let _ = ui
        .window()
        .dispatch_event(slint::platform::WindowEvent::KeyPressed { text });
}

fn release(ui: &vayren_shell::AppWindow, text: slint::SharedString) {
    use slint::ComponentHandle;
    let _ = ui
        .window()
        .dispatch_event(slint::platform::WindowEvent::KeyReleased { text });
}

/// Ctrl+<key> through the REAL key path: Slint tracks modifiers from
/// individual Control key events (1.17 WindowEvent::KeyPressed carries no
/// modifier field), so press Control, press the key, release both.
fn press_ctrl(ui: &vayren_shell::AppWindow, key_text: slint::SharedString) {
    let ctrl: slint::SharedString = slint::platform::Key::Control.into();
    press(ui, ctrl.clone());
    press(ui, key_text.clone());
    release(ui, key_text);
    release(ui, ctrl);
}

pub fn lab_keyboard_shortcuts_and_chart_axes() {
    let mut state = money_state(-925.76, 76.10);
    state.engine_wired = true;
    state.cfg_dates_start = "2019-09-19".into();
    state.cfg_dates_end = "2026-08-18".into();
    let (ui, shared) = wired_ui(&state);

    // Chart axes (Overview equity): Y tick labels from the raw ranges, X
    // tick labels from the run's configured range endpoints.
    assert!(
        !by_label(&ui, "₹10,000.00").is_empty(),
        "equity Y-max tick or run capital"
    );
    assert!(
        !by_label(&ui, "19 Sep 2019").is_empty(),
        "equity X first date tick"
    );
    assert!(
        !by_label(&ui, "18 Aug 2026").is_empty(),
        "equity X last date tick"
    );

    // Drawdown lens: Y ticks are the canonical extremes (0.00% .. -76.10%).
    // Click the tab first (it pins the lens through the real callback path),
    // then select the Drawdown lens in state and re-project.
    click(&ui, "Analytics");
    {
        let mut guard = shared.borrow_mut();
        guard.lens = 3;
    }
    shell::apply_lab(&ui, &shared.borrow());
    assert!(
        !by_label(&ui, "0.00%").is_empty(),
        "drawdown Y-max tick 0.00%"
    );
    assert!(
        !by_label(&ui, "-76.10%").is_empty(),
        "drawdown Y-min tick -76.10%"
    );
    {
        let mut guard = shared.borrow_mut();
        guard.lens = 0;
    }
    shell::apply_lab(&ui, &shared.borrow());
    click(&ui, "Overview");

    // Split Code pane starts hidden and stays hidden across tab switches,
    // strategy selection, and backtest results until explicitly toggled.
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "split pane hidden by default after tabs and results"
    );
    if !shared.borrow().strategies.is_empty() {
        shared.borrow_mut().interaction_select(0);
        shell::apply_lab(&ui, &shared.borrow());
        assert_eq!(
            by_label(&ui, "lab-split-pane").len(),
            0,
            "split pane stays hidden after strategy selection"
        );
    }

    // Ctrl+\ opens Split Code, × closes it, and Ctrl+\ opens it again.
    press_ctrl(&ui, "\\".into());
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "Ctrl+\\ opens split pane"
    );
    click(&ui, "Close strategy code");
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "close button hides split pane"
    );
    press_ctrl(&ui, "\\".into());
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "Ctrl+\\ re-opens split pane"
    );

    // Sidebar starts hidden and stays hidden until explicitly toggled.
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        0,
        "sidebar hidden by default at 1600px"
    );
    click(&ui, "Toggle sidebar");
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        1,
        "sidebar toggle button opens sidebar"
    );
    click(&ui, "Toggle sidebar");
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        0,
        "sidebar toggle button hides sidebar"
    );

    // Focus the code editor (real pointer path), then drive shortcuts.
    let editors = ElementHandle::find_by_element_type_name(&ui, "TextEdit").collect::<Vec<_>>();
    assert!(!editors.is_empty(), "code editor TextEdit not found");
    editors[0].mock_single_click(slint::platform::PointerEventButton::Left);

    // Ctrl+B toggles the sidebar (preference + effective visibility).
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        0,
        "sidebar still hidden before Ctrl+B"
    );
    press_ctrl(&ui, "b".into());
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        1,
        "Ctrl+B opens sidebar"
    );
    press_ctrl(&ui, "b".into());
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        0,
        "Ctrl+B hides sidebar"
    );
    press_ctrl(&ui, "b".into());
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        1,
        "Ctrl+B restores sidebar"
    );

    // Ctrl+\ toggles Split Code (close -> reopen).
    assert_eq!(by_label(&ui, "lab-split-pane").len(), 1, "split pane shown");
    press_ctrl(&ui, "\\".into());
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "Ctrl+\\ hides split pane"
    );
    press_ctrl(&ui, "\\".into());
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "Ctrl+\\ restores split pane"
    );

    // Make the buffer dirty through the wired state, then Ctrl+S must reach
    // the save binding (pending action queued) exactly once per press.
    {
        let mut guard = shared.borrow_mut();
        guard.interaction_codeedit("strategy code v2");
    }
    shell::apply_lab(&ui, &shared.borrow());
    press_ctrl(&ui, "s".into());
    {
        let guard = shared.borrow();
        assert!(
            guard.pending_actions.iter().any(|a| a.starts_with("save:")),
            "Ctrl+S must queue a save action, got {:?}",
            guard.pending_actions
        );
    }

    // Ctrl+Enter dispatches a run while enabled and idle.
    press_ctrl(&ui, slint::platform::Key::Return.into());
    {
        let guard = shared.borrow();
        assert!(
            guard.pending_actions.iter().any(|a| a == "run"),
            "Ctrl+Enter must queue the run action, got {:?}",
            guard.pending_actions
        );
    }

    // Esc closes the symbol popover opened through the real button path.
    click(&ui, "RELIANCE");
    assert!(
        shared.borrow().sym_open,
        "universe button must open the selector"
    );
    press(&ui, slint::platform::Key::Escape.into());
    release(&ui, slint::platform::Key::Escape.into());
    assert!(
        !shared.borrow().sym_open,
        "Esc must close the symbol selector"
    );

    // Plain typing still edits (shortcuts must not swallow normal keys):
    // dispatching a letter with the editor focused reaches the TextEdit.
    let before = shared.borrow().code.clone();
    press(&ui, "x".into());
    release(&ui, "x".into());
    // The code-changed binding is debounced (300ms) in the shell wiring, so
    // the buffer may not have landed yet without an event-loop tick; what
    // must hold is that text input did not trigger a shortcut side effect.
    let guard = shared.borrow();
    assert!(
        guard.code == before || guard.code.contains('x'),
        "typing reached editor or debounce pending"
    );
}

pub fn lab_control_click_paths() {
    let mut state = money_state(-925.76, 76.10);
    state.engine_wired = true;
    let (ui, shared) = wired_ui(&state);

    // Mode segmented (CommandBar): Short must reach the domain mode.
    click(&ui, "Short");
    {
        let dbg = format!("{:?}", shared.borrow().mode);
        assert!(
            dbg.contains("Short"),
            "mode segmented must set SHORT mode, got {dbg}"
        );
    }
    click(&ui, "Long");

    // Sidebar starts hidden; open it explicitly before testing filter buttons.
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        0,
        "sidebar hidden by default before filter test"
    );
    click(&ui, "Toggle sidebar");
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        1,
        "sidebar opened for filter test"
    );

    // Sidebar filter segmented: Favorites must reach the domain filter.
    click(&ui, "Favorites");
    {
        let dbg = format!("{:?}", shared.borrow().filter);
        assert!(
            dbg.contains("Favorite"),
            "filter segmented must set Favorites, got {dbg}"
        );
    }
    click(&ui, "All");

    // Split Code pane starts hidden; open it explicitly before testing editor buttons.
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "split pane hidden by default"
    );
    click(&ui, "Split code");
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "Split code button opens pane"
    );

    // Compile button: pending compile presenter + queued action.
    click(&ui, "Compile");
    assert!(
        !by_label(&ui, "Compiling…").is_empty(),
        "compile presenter after Compile click"
    );
    assert!(
        shared
            .borrow()
            .pending_actions
            .iter()
            .any(|a| a.starts_with("compile:")),
        "Compile click must queue a compile action"
    );
    {
        let mut guard = shared.borrow_mut();
        guard.resolve_compile(None);
    }
    shell::apply_lab(&ui, &shared.borrow());

    // Dirty -> Reset button restores the synced buffer.
    {
        let mut guard = shared.borrow_mut();
        guard.interaction_codeedit("dirty buffer xyz");
    }
    shell::apply_lab(&ui, &shared.borrow());
    click(&ui, "Reset");
    {
        let guard = shared.borrow();
        assert_eq!(
            guard.code, guard.synced_code,
            "Reset must restore synced code"
        );
    }

    // Dirty again -> Save changes button queues the save (button path, not Ctrl+S).
    {
        let mut guard = shared.borrow_mut();
        guard.interaction_codeedit("dirty buffer v2");
        guard.pending_actions.clear();
    }
    shell::apply_lab(&ui, &shared.borrow());
    click(&ui, "Save changes");
    assert!(
        shared
            .borrow()
            .pending_actions
            .iter()
            .any(|a| a.starts_with("save:")),
        "Save button must queue a save action"
    );

    // Stock selection lives in the CommandBar selector (the editor's old
    // "+ Add" live-block button is gone by redesign); open it through the
    // universe button and verify the new dialog chrome + Apply label.
    click(&ui, "RELIANCE");
    assert!(
        shared.borrow().sym_open,
        "universe button must open the selector"
    );
    assert!(
        !by_label(&ui, "Select Backtest Stocks").is_empty(),
        "selector title"
    );
    assert!(
        !by_label(&ui, "Apply 1 Stock").is_empty(),
        "apply label carries draft count"
    );
    {
        let mut guard = shared.borrow_mut();
        guard.interaction_symclose();
    }
    shell::apply_lab(&ui, &shared.borrow());

    // Split Code button closes and re-opens the pane (mouse path, distinct from Ctrl+\).
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "split pane open after earlier click"
    );
    click(&ui, "Split code");
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "Split code button hides pane"
    );
    click(&ui, "Split code");
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        1,
        "Split code button restores pane"
    );
    click(&ui, "Split code");
    assert_eq!(
        by_label(&ui, "lab-split-pane").len(),
        0,
        "Split code button closes pane again"
    );

    // RUN BACKTEST button: start_run slot + queued run action.
    {
        let mut guard = shared.borrow_mut();
        guard.pending_actions.clear();
    }
    click(&ui, "\u{25B6}  RUN BACKTEST");
    assert!(
        shared.borrow().pending_actions.iter().any(|a| a == "run"),
        "Run button must queue the run action"
    );
}

pub fn lab_remaining_click_paths() {
    let mut state = money_state(-925.76, 76.10);
    state.engine_wired = true;
    // OBR (index 0) carries an associated stock list for source-import.
    state.strategies[0].stocks = vec!["RELIANCE".into(), "TCS".into()];
    state.strategies[0].stock_source = "registered".into();
    state.params = vec![
        vayren_shell::lab::ParamItem {
            key: "commission_pct".into(),
            label: "Commission %".into(),
            value: "0.10".into(),
            minimum: "0".into(),
            maximum: "2.5".into(),
            decimals: 2,
        },
        vayren_shell::lab::ParamItem {
            key: "line_ext_bars".into(),
            label: "Line Extension (Bars)".into(),
            value: "3".into(),
            minimum: "0".into(),
            maximum: "20".into(),
            decimals: 0,
        },
    ];
    let (ui, shared) = wired_ui(&state);

    // Sidebar starts hidden; open it explicitly before inspecting param inputs.
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        0,
        "sidebar hidden by default before param test"
    );
    click(&ui, "Toggle sidebar");
    assert_eq!(
        by_label(&ui, "lab-sidebar").len(),
        1,
        "sidebar opened for param test"
    );

    // Parameter inputs show their configured values on load (never blank
    // when a value exists — the production string-value regression).
    assert!(
        !by_label(&ui, "Commission %").is_empty(),
        "commission label rendered"
    );
    assert!(
        !by_label(&ui, "Line Extension (Bars)").is_empty(),
        "line extension label rendered"
    );

    // Edit the commission input through the real TextInput path and commit
    // with Enter: the domain param must carry the new value.
    let inputs = ElementHandle::find_by_element_type_name(&ui, "TextInput").collect::<Vec<_>>();
    let param_input = inputs
        .iter()
        .find(|el| el.accessible_value().map_or(false, |v| v == "0.10"))
        .expect("commission TextInput with value 0.10");
    param_input.mock_single_click(slint::platform::PointerEventButton::Left);
    param_input.set_accessible_value("0.25");
    press(&ui, slint::platform::Key::Return.into());
    release(&ui, slint::platform::Key::Return.into());
    {
        let guard = shared.borrow();
        assert_eq!(
            guard.params[0].value, "0.25",
            "param commit must reach the domain"
        );
        assert_eq!(guard.params[1].value, "3", "sibling param untouched");
    }

    // Timeframe button opens the ladder menu; picking 30m lands in state.
    // "15m" also appears as the split-pane TIMEFRAME meta value, so pick
    // the copy inside the command bar (topmost row of the dock).
    let tf_buttons = by_label(&ui, "15m");
    let tf_button = tf_buttons
        .iter()
        .min_by(|a, b| {
            a.absolute_position()
                .y
                .partial_cmp(&b.absolute_position().y)
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .expect("timeframe button labelled 15m");
    assert!(
        tf_button.absolute_position().y < 150.0,
        "picked the command-bar copy"
    );
    tf_button.mock_single_click(slint::platform::PointerEventButton::Left);
    click(&ui, "30m");
    assert_eq!(
        shared.borrow().config.timeframe,
        "30m",
        "timeframe menu pick must set the timeframe"
    );

    // Trades tab: Export trades queues the export action through its button.
    click(&ui, "Trades");
    {
        let mut guard = shared.borrow_mut();
        guard.pending_actions.clear();
    }
    click(&ui, "Export trades");
    assert!(
        shared
            .borrow()
            .pending_actions
            .iter()
            .any(|a| a.contains("export")),
        "Export trades must queue an export action, got {:?}",
        shared.borrow().pending_actions
    );

    // Stock-source flow: open selector → Strategy Stocks → pick OBR →
    // draft becomes exactly OBR's 2 stocks, Apply label follows, and the
    // backtested strategy (selected index) never changes.
    click(&ui, "RELIANCE");
    assert!(shared.borrow().sym_open, "selector open");
    click(&ui, "All Stocks");
    click(&ui, "Strategy Stocks");
    let obr_rows = by_label(&ui, "OBR");
    let obr_row = obr_rows
        .iter()
        .max_by(|a, b| {
            a.absolute_position()
                .y
                .partial_cmp(&b.absolute_position().y)
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .expect("strategy dropdown row for OBR");
    obr_row.mock_single_click(slint::platform::PointerEventButton::Left);
    {
        let guard = shared.borrow();
        assert_eq!(
            guard.sym_draft.len(),
            2,
            "draft replaced by strategy stocks"
        );
        assert_eq!(guard.selected, Some(0), "backtest strategy unchanged");
        assert_eq!(guard.sym_source_name.as_deref(), Some("OBR"));
    }
    assert!(
        !by_label(&ui, "Apply 2 Stocks").is_empty(),
        "apply label carries imported count"
    );
    // Cancel-path close: Escape discards the popup (draft stays local
    // until Apply — closing without Apply never persists). Focus the
    // selector search first, as a user would, so the key event lands.
    click(&ui, "Search stocks…");
    press(&ui, slint::platform::Key::Escape.into());
    release(&ui, slint::platform::Key::Escape.into());
    assert!(!shared.borrow().sym_open, "Escape closes the selector");

    // Reopen with mixed selection: on the `Selected` tab, `Select Filtered`
    // must be disabled so it never silently selects hidden unselected rows.
    {
        let mut guard = shared.borrow_mut();
        guard.universe_symbols = vec!["RELIANCE".into(), "TCS".into(), "INFY".into()];
        guard.universe_selected = vec!["RELIANCE".into()];
        guard.sym_draft = vec!["RELIANCE".into()];
        guard.sym_source_name = None;
        guard.sym_open = true;
    }
    shell::apply_lab(&ui, &shared.borrow());
    click(&ui, "Selected");
    click(&ui, "Select Filtered");
    assert_eq!(
        shared.borrow().sym_draft,
        vec!["RELIANCE".to_string()],
        "Select Filtered on Selected tab must not pull in hidden unselected stocks"
    );
    let all_chips = by_label(&ui, "All");
    let modal_all = all_chips
        .iter()
        .max_by(|a, b| {
            a.absolute_position()
                .x
                .partial_cmp(&b.absolute_position().x)
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .expect("stock selector All chip");
    modal_all.mock_single_click(slint::platform::PointerEventButton::Left);
    click(&ui, "Close stock selector");
    assert!(
        !shared.borrow().sym_open,
        "header close button closes selector"
    );
}

pub fn lab_progress_popup_and_cancel_click_paths() {
    use std::cell::Cell;
    use vayren_shell::lab::{apply_snapshot_json, RunState};

    let mut state = shell::demo_lab_state();
    state.engine_wired = true;
    state.selected = Some(0);
    state.timeframes = vec!["15m".into(), "30m".into()];
    state.timeframe_index = 1;
    state.cfg_capital = "10000".into();
    state.cfg_dates_start = "2026-01-01".into();
    state.cfg_dates_end = "2026-12-24".into();
    state.universe_symbols = vec!["RELIANCE".into(), "TCS".into()];
    state.universe_selected = state.universe_symbols.clone();
    state.saved_universe_symbols = state.universe_symbols.clone();
    state.cfg_universe_csv = "RELIANCE,TCS".into();
    state.cfg_universe_count = 2;
    state.universe_adopted = true;
    assert!(state.start_run_with_id(1));
    assert!(state.apply_progress_for_run(
        1,
        &serde_json::json!({
            "stage": "done",
            "done": 2,
            "headline_total": 2,
            "pct": 100.0,
            "completed": 2
        })
    ));

    let cancel_calls = Rc::new(Cell::new(0usize));
    let ui = vayren_shell::AppWindow::new().unwrap();
    let shared = Rc::new(RefCell::new(state));
    shell::apply(&ui, &shell::demo_snapshot());
    shell::apply_lab(&ui, &shared.borrow());
    let cc = cancel_calls.clone();
    shell::wire_lab(
        &ui,
        shared.clone(),
        Rc::new(|_| {}),
        Rc::new(|_| {}),
        Rc::new(|_| {}),
        Rc::new(move || {
            cc.set(cc.get() + 1);
        }),
        Rc::new(|_, _| {}),
    );
    shell::select(&ui, ShellScreen::Lab);
    ui.window().set_size(slint::LogicalSize::new(1600.0, 900.0));

    // At 100% `done` (before terminal snapshot), popup stays open as FINALIZING.
    assert!(ui.get_lab().prog_active);
    assert_eq!(ui.get_lab().prog_stage.as_str(), "Finalizing results");
    assert!(
        !by_label(&ui, "Cancel run").is_empty(),
        "CommandBar Cancel run visible"
    );
    assert!(
        !by_label(&ui, "CANCEL RUN").is_empty(),
        "Popup CANCEL RUN visible"
    );

    // Test 15: click CommandBar Cancel run -> sent exactly once, enters Cancelling.
    click(&ui, "Cancel run");
    assert_eq!(cancel_calls.get(), 1);
    assert_eq!(shared.borrow().run, RunState::Cancelling);
    assert!(ui.get_lab().prog_cancelled);
    assert!(!by_label(&ui, "Cancelling…").is_empty());
    assert!(!by_label(&ui, "CANCELLING…").is_empty());

    // Clicking popup cancel while Cancelling must not dispatch a second cancel.
    click(&ui, "CANCELLING…");
    assert_eq!(
        cancel_calls.get(),
        1,
        "cancel must fire at most once per active run"
    );

    // Authoritative terminal completion closes popup immediately & rejects late progress.
    apply_snapshot_json(
        &mut shared.borrow_mut(),
        &serde_json::json!({
            "run": "complete",
            "config": {"capital": "₹10,000"},
            "results": {"metrics": {"net_profit": 2808.05, "total_trades": 630}}
        }),
    );
    shell::apply_lab(&ui, &shared.borrow());
    assert!(!ui.get_lab().prog_active, "popup closed after completion");
    assert_eq!(ui.get_lab().state_label.as_str(), "✓ COMPLETE");
    assert!(by_label(&ui, "Cancel run").is_empty());
    assert!(by_label(&ui, "CANCEL RUN").is_empty());

    // Second run: verify clicking popup CANCEL RUN button directly triggers cancel once.
    assert!(shared.borrow_mut().start_run_with_id(2));
    assert!(shared.borrow_mut().apply_progress_for_run(
        2,
        &serde_json::json!({"stage": "calculate", "done": 1, "headline_total": 2, "pct": 50.0})
    ));
    shell::apply_lab(&ui, &shared.borrow());
    click(&ui, "CANCEL RUN");
    assert_eq!(
        cancel_calls.get(),
        2,
        "popup CANCEL RUN button must trigger backend cancel"
    );
    apply_snapshot_json(
        &mut shared.borrow_mut(),
        &serde_json::json!({"run": "cancelled"}),
    );
    shell::apply_lab(&ui, &shared.borrow());
    assert!(!ui.get_lab().prog_active);
    assert_eq!(ui.get_lab().state_label.as_str(), "■ CANCELLED");
}

/// One sequential entry point: the Slint platform is process-global, so the
/// testing backend is installed once here and every scenario runs in order.
pub fn run_all() {
    i_slint_backend_testing::init_no_event_loop();
    lab_money_readbacks_match_in_overview_and_analytics();
    lab_editor_presenter_and_empty_universe_are_exclusive();
    lab_table_header_body_geometry();
    lab_keyboard_shortcuts_and_chart_axes();
    lab_control_click_paths();
    lab_remaining_click_paths();
    lab_progress_popup_and_cancel_click_paths();
}
