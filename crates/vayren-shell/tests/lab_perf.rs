//! Strategy Lab performance measurements (software renderer, debug profile).
//!
//! Measures event-to-present work on the REAL AppWindow + Slint lab screen
//! with a 100,000-row synthetic dataset: render frame time, tab switch
//! (apply + render), search (Rust interaction + apply + render) and virtual
//! scroll (fast-path band push + render). Prints p50/p95; asserts only
//! generous sanity bounds so the numbers stay informative on slow machines.
//! Delegate counts are read from the pushed window models (viewport-bounded
//! band size), not from synthetic counters.

use std::rc::Rc;
use std::time::{Duration, Instant};

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, RepaintBufferType, SoftwareRenderer,
};
use slint::platform::{Platform, PlatformError, WindowAdapter};
use slint::{ComponentHandle, Model, PhysicalSize, Rgb8Pixel, SharedPixelBuffer};
use vayren_shell::lab::{Kpi, LabResults, LabState, RankRow, Tone, TradeRow};
use vayren_shell::{shell, ShellScreen};

struct MiniPlatform {
    window: Rc<MinimalSoftwareWindow>,
}

impl Platform for MiniPlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, PlatformError> {
        Ok(self.window.clone())
    }
    fn duration_since_start(&self) -> Duration {
        Duration::from_millis(10)
    }
}

fn render_timed(
    ui: &vayren_shell::AppWindow,
    win: &Rc<MinimalSoftwareWindow>,
    width: u32,
    height: u32,
) -> (Duration, SharedPixelBuffer<Rgb8Pixel>) {
    win.set_size(PhysicalSize::new(width, height));
    ui.window().request_redraw();
    let mut buffer = SharedPixelBuffer::<Rgb8Pixel>::new(width, height);
    let slice = buffer.make_mut_slice();
    let t0 = Instant::now();
    win.draw_if_needed(|renderer: &SoftwareRenderer| {
        renderer.render(slice, width as usize);
    });
    (t0.elapsed(), buffer)
}

fn pct(mut samples: Vec<f64>, p: f64) -> f64 {
    samples.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let idx = ((samples.len().saturating_sub(1)) as f64 * p).round() as usize;
    samples[idx.min(samples.len() - 1)]
}

fn big_state(rows: usize) -> LabState {
    let mut state = shell::demo_lab_state();
    let kpis = vec![
        Kpi {
            label: "NET P&L".into(),
            value: "+₹1,000.00".into(),
            tone: Tone::Positive,
            emphasized: true,
        },
        Kpi {
            label: "TRADES".into(),
            value: rows.to_string(),
            tone: Tone::Neutral,
            emphasized: false,
        },
        Kpi {
            label: "MAX DRAWDOWN".into(),
            value: "-1.00%".into(),
            tone: Tone::Negative,
            emphasized: false,
        },
    ];
    let ranking: Vec<RankRow> = (0..rows)
        .map(|i| RankRow {
            rank: (i + 1).to_string(),
            symbol: format!("SYM{i:06}"),
            pnl: format!("₹{}", rows - i),
            ret: "+1.00%".into(),
            trades: "1".into(),
            win: "50.0%".into(),
            pf: "1.00".into(),
            dd: "-1.00%".into(),
            sharpe: "0.00".into(),
            pnl_tone: Tone::Positive,
            pf_tone: Tone::Neutral,
            unranked: false,
            sort: [(rows - i) as f64, 1.0, 1.0, 50.0, 1.0, 1.0, 0.0],
        })
        .collect();
    let trades: Vec<TradeRow> = (0..rows)
        .map(|i| TradeRow {
            no: (i + 1).to_string(),
            abs_index: i as i32,
            symbol: format!("SYM{i:06}"),
            side: "LONG".into(),
            entry: "1.00".into(),
            entry_px: "1.00".into(),
            exit: "2.00".into(),
            exit_px: "2.00".into(),
            pnl: "+1.00".into(),
            r: "+1.00".into(),
            bars: "1".into(),
            reason: "PERF".into(),
            pnl_tone: Tone::Positive,
            selected: false,
            sort: [i as f64, 1.0, 1.0, 1.0],
        })
        .collect();
    state.apply_result(LabResults {
        kpis,
        net_pnl: Some(1000.0),
        max_drawdown_pct: Some(1.00),
        ranking,
        trades,
        equity: (0..60)
            .map(|i| (i as f32 / 59.0, i as f32 / 59.0))
            .collect(),
        drawdown: (0..60)
            .map(|i| (i as f32 / 59.0, 1.0 - i as f32 / 59.0))
            .collect(),
        equity_y: Some((9_000.0, 11_000.0)),
        drawdown_y: Some((-1.0, 0.0)),
        equity_raw: Vec::new(),
        risk_notes: Vec::new(),
        forensic_meta: Default::default(),
        stock_metrics: Default::default(),
    });
    state
}

#[test]
fn lab_perf_measurements_report() {
    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }))
    .expect("software platform installs once per test binary");
    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());
    let mut state = big_state(100_000);
    state.cfg_capital = "10000".into();
    shell::apply_lab(&ui, &state);
    shell::select(&ui, ShellScreen::Lab);
    let (w, h) = (1920u32, 1080u32);
    let _ = render_timed(&ui, &win, w, h); // warm-up: viewport settle

    let rank_count = ui.get_lab_ranking().row_count();
    let trade_count = ui.get_lab_trades().row_count();
    let rank_window_count = ui.get_lab_rank_window().count;
    let trade_window_count = ui.get_lab_trade_window().count;
    eprintln!(
        "PERF delegates: ranking model={rank_count} window_count={rank_window_count} trades model={trade_count} window_count={trade_window_count} (dataset 100000)"
    );
    assert!(
        rank_window_count < 200,
        "rank band must stay viewport-bounded"
    );
    assert!(
        trade_window_count < 200,
        "trade band must stay viewport-bounded"
    );

    // Frame render samples (steady state).
    let mut frames = Vec::new();
    for _ in 0..30 {
        let (dt, _) = render_timed(&ui, &win, w, h);
        frames.push(dt.as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF render_ms p50={:.2} p95={:.2} n={}",
        pct(frames.clone(), 0.5),
        pct(frames, 0.95),
        30
    );

    // Tab switch: lens change through the Rust mapping + apply + render.
    let mut tabs = Vec::new();
    for i in 0..30 {
        state.lens = if i % 2 == 0 { 1 } else { 0 };
        let t0 = Instant::now();
        shell::apply_lab(&ui, &state);
        let (_dt, _) = render_timed(&ui, &win, w, h);
        tabs.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF tab_switch_ms p50={:.2} p95={:.2} n=30",
        pct(tabs.clone(), 0.5),
        pct(tabs, 0.95)
    );

    // Search: interaction + full apply + render (the real search path cost).
    let mut searches = Vec::new();
    for i in 0..30 {
        state.interaction_ranksearch(&format!("SYM{:05}", i * 977 % 100000));
        let t0 = Instant::now();
        shell::apply_lab(&ui, &state);
        let (_dt, _) = render_timed(&ui, &win, w, h);
        searches.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF search_ms p50={:.2} p95={:.2} n=30",
        pct(searches.clone(), 0.5),
        pct(searches, 0.95)
    );
    state.interaction_ranksearch("");
    state.lens = 0;
    shell::apply_lab(&ui, &state);
    let _ = render_timed(&ui, &win, w, h);

    // Scroll: fast-path band push + render, alternating offsets.
    let mut scrolls = Vec::new();
    for i in 0..30 {
        let target = ((i * 37_000) % 90_000) as f32 * 40.0;
        state.interaction_rank_scroll_to(target);
        let t0 = Instant::now();
        shell::apply_lab_rank_scroll(&ui, &state);
        let (_dt, _) = render_timed(&ui, &win, w, h);
        scrolls.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF scroll_ms p50={:.2} p95={:.2} n=30",
        pct(scrolls.clone(), 0.5),
        pct(scrolls, 0.95)
    );

    // Decomposition (apply/project costs WITHOUT rendering) so optimization
    // targets the real bottleneck instead of the software rasterizer.
    let mut applys = Vec::new();
    for _ in 0..30 {
        let t0 = Instant::now();
        shell::apply_lab(&ui, &state);
        applys.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF apply_only_ms p50={:.2} p95={:.2} n=30",
        pct(applys.clone(), 0.5),
        pct(applys, 0.95)
    );
    let mut projects = Vec::new();
    for _ in 0..30 {
        let t0 = Instant::now();
        let _view = vayren_shell::lab::project(&state);
        projects.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF project_only_ms p50={:.2} p95={:.2} n=30",
        pct(projects.clone(), 0.5),
        pct(projects, 0.95)
    );
    let mut bands = Vec::new();
    for i in 0..30 {
        let target = ((i * 37_000) % 90_000) as f32 * 40.0;
        state.interaction_rank_scroll_to(target);
        let t0 = Instant::now();
        shell::apply_lab_rank_scroll(&ui, &state);
        bands.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    eprintln!(
        "PERF band_only_ms p50={:.2} p95={:.2} n=30",
        pct(bands.clone(), 0.5),
        pct(bands, 0.95)
    );
}
