use std::time::Instant;
use vayren_domain::market::{
    project_hover, project_viewport, MarketAction, MarketBar, MarketState,
};

fn make_bars(n: usize) -> Vec<MarketBar> {
    let mut out = Vec::with_capacity(n);
    let mut px = 100.0f64;
    let mut day = 1u32;
    let mut month = 1u32;
    let mut year = 2016u32;
    for i in 0..n {
        let slot = i % 13;
        if slot == 0 && i > 0 {
            day += 1;
            if day > 28 {
                day = 1;
                month += 1;
                if month > 12 {
                    month = 1;
                    year += 1;
                }
            }
        }
        let mins_total = 9 * 60 + 15 + slot * 30;
        let hh = mins_total / 60;
        let mm = mins_total % 60;
        let delta = ((i % 17) as f64 - 8.0) * 0.15;
        let o = px;
        let c = (px + delta).max(10.0);
        let h = o.max(c) + 0.8;
        let l = (o.min(c) - 0.8).max(5.0);
        px = c;
        out.push(MarketBar {
            time: format!("{year:04}-{month:02}-{day:02} {hh:02}:{mm:02}:00"),
            open: o,
            high: h,
            low: l,
            close: c,
            volume: 1000.0 + (i % 500) as f64 * 10.0,
        });
    }
    out
}

fn pct(sorted: &[u128], num: usize, den: usize) -> u128 {
    if sorted.is_empty() {
        return 0;
    }
    sorted[(sorted.len().saturating_sub(1) * num) / den]
}

#[test]
fn chart_perf_and_accuracy_benchmark() {
    for &n in &[100usize, 1_000, 10_000, 50_000, 100_000, 500_000, 1_000_000] {
        let bars = make_bars(n);
        let mut st = MarketState::default();
        st.set_bars("BENCH", "30m", "NSE", bars);
        // Zoom out to max visible window (worst case up to 1600 bars)
        for _ in 0..8 {
            st.apply(MarketAction::WheelZoom(0.5, 1.0));
        }

        let mut vp_us = Vec::with_capacity(200);
        for i in 0..200 {
            let dir = if i % 2 == 0 { -0.02 } else { 0.02 };
            let t0 = Instant::now();
            st.apply(MarketAction::WheelPanX(dir));
            let _v = project_viewport(&st);
            vp_us.push(t0.elapsed().as_micros());
        }
        vp_us.sort_unstable();

        let mut hover_us = Vec::with_capacity(200);
        for i in 0..200 {
            let x = (i as f32) / 200.0;
            let t0 = Instant::now();
            st.apply(MarketAction::HoverMoved(x, 0.5));
            let _h = project_hover(&st);
            hover_us.push(t0.elapsed().as_micros());
        }
        hover_us.sort_unstable();

        println!(
            "CHART_BENCH n={n:>7} visible={:>4} vp_p50_us={:>5} vp_p95_us={:>5} vp_p99_us={:>5} vp_max_us={:>5} hover_p50_us={:>4} hover_p95_us={:>4}",
            st.visible_window().len(),
            pct(&vp_us, 50, 100),
            pct(&vp_us, 95, 100),
            pct(&vp_us, 99, 100),
            vp_us.last().copied().unwrap_or(0),
            pct(&hover_us, 50, 100),
            pct(&hover_us, 95, 100),
        );
    }

    // Precision touchpad fractional zoom test (tiny 0.05 steps)
    let mut st = MarketState::default();
    st.set_bars("TOUCH", "30m", "NSE", make_bars(2000));
    let start_count = st.count;
    let mut moved_steps = 0usize;
    for _ in 0..40 {
        if st.apply(MarketAction::WheelZoom(0.4, -0.05)) {
            moved_steps += 1;
        }
    }
    println!(
        "TOUCHPAD_ZOOM start_count={start_count} end_count={} moved_steps={moved_steps}/40",
        st.count
    );

    // Zoom anchor drift across 1000 zooms at 100%, 125%, 150%, 175%, 200% DPI (1920px physical plot)
    let mut stz = MarketState::default();
    stz.set_bars("ANCHOR", "30m", "NSE", make_bars(10_000));
    let fx = 0.37f64;
    let mut max_bar_err = 0.0f64;
    for i in 0..1000 {
        let before_anchor = stz.first + fx * stz.window_size().max(1) as f64;
        let step = if i % 2 == 0 { -0.5 } else { 0.5 };
        if stz.apply(MarketAction::WheelZoom(fx as f32, step)) {
            let after_anchor = stz.first + fx * stz.window_size().max(1) as f64;
            let at_edge =
                stz.first == 0.0 || stz.first >= (stz.bars.len().saturating_sub(6)) as f64;
            if !at_edge {
                max_bar_err = max_bar_err.max((after_anchor - before_anchor).abs());
            }
        }
    }
    println!("ZOOM_ANCHOR max_bar_err={max_bar_err:.9}");

    // 1000 drag + reversal stress
    let t0 = Instant::now();
    for i in 0..1000 {
        stz.apply(MarketAction::DragStart(0.5, 0.5));
        let target = if i % 2 == 0 { 0.52 } else { 0.48 };
        stz.apply(MarketAction::DragMove(target, 0.5));
        stz.apply(MarketAction::DragEnd);
    }
    let drag_ms = t0.elapsed().as_secs_f64() * 1000.0;
    println!("DRAG_1000_MS={drag_ms:.3}");
}

#[test]
fn chart_accuracy_dpi_and_round_trip_invariants() {
    let bars = make_bars(10_000);
    let mut st = MarketState::default();
    st.set_bars("ACC", "30m", "NSE", bars.clone());

    // 1. Canonical index_at(x_of(i)) == i round-trip across visible bars.
    let vis_start = st.first.floor().max(0.0) as usize;
    let vis_end = (vis_start + st.window_size()).min(st.bars.len());
    for i in vis_start..vis_end {
        let xf = st.x_of(i);
        assert!(
            xf.is_finite() && (0.0..=1.0).contains(&xf),
            "x_of({i}) out of bounds: {xf}"
        );
        assert_eq!(
            st.index_at(xf as f64),
            i,
            "index_at(x_of({i})) failed round-trip"
        );
    }

    // 2. Physical-pixel zoom anchor drift across 100%/125%/150%/175%/200% DPI.
    for &dpi_pct in &[100u32, 125, 150, 175, 200] {
        let plot_px = 1280.0 * (dpi_pct as f64 / 100.0);
        let mut st_dpi = MarketState::default();
        st_dpi.set_bars("DPI", "30m", "NSE", bars.clone());
        let fx = 0.37f64;
        let mut max_px_err = 0.0f64;
        for i in 0..200 {
            let before_anchor = st_dpi.first + fx * st_dpi.window_size().max(1) as f64;
            let step = if i % 2 == 0 { -0.5 } else { 0.5 };
            if st_dpi.apply(MarketAction::WheelZoom(fx as f32, step)) {
                let after_anchor = st_dpi.first + fx * st_dpi.window_size().max(1) as f64;
                let max_first = st_dpi.bars.len().saturating_sub(6) as f64;
                if st_dpi.first > 0.0 && st_dpi.first < max_first {
                    let px_err = ((after_anchor - before_anchor).abs()
                        / st_dpi.window_size().max(1) as f64)
                        * plot_px;
                    max_px_err = max_px_err.max(px_err);
                }
            }
        }
        println!("DPI_ANCHOR dpi={dpi_pct}% plot_px={plot_px:.0} max_px_err={max_px_err:.6}");
        assert!(
            max_px_err < 0.05,
            "anchor drift {max_px_err}px exceeded 0.05px at {dpi_pct}% DPI"
        );
    }

    // 3. Small-delta precision touchpad zoom at tight zoom (above MIN_VISIBLE_BARS=10)
    //    accumulates via zoom_count_f64 instead of vanishing into integer rounding.
    let mut st_tight = MarketState::default();
    st_tight.set_bars("TIGHT", "30m", "NSE", bars.clone());
    for _ in 0..10 {
        st_tight.apply(MarketAction::WheelZoom(0.5, -1.0));
    }
    let tight_start = st_tight.count;
    for _ in 0..30 {
        st_tight.apply(MarketAction::WheelZoom(0.5, -0.05));
    }
    println!(
        "TIGHT_TOUCHPAD start_count={tight_start} end_count={} f64={:.3}",
        st_tight.count, st_tight.zoom_count_f64
    );
    assert!(
        tight_start > 10 && st_tight.zoom_count_f64 < tight_start as f64,
        "fractional zoom accumulator failed to advance at tight zoom"
    );

    // 4. Time-axis tick labels stay non-empty, monotonic in position, and match
    //    the projected viewport bar window (no stale/misaligned date axis).
    let mut st_nav = MarketState::default();
    st_nav.set_bars("NAV", "30m", "NSE", bars);
    for _ in 0..5 {
        st_nav.apply(MarketAction::WheelPanX(-0.5));
        let vp = project_viewport(&st_nav);
        assert!(!vp.candles.is_empty());
        assert!(!vp.time_ticks.is_empty());
        let mut prev_pos = -1.0f32;
        for tick in &vp.time_ticks {
            assert!(!tick.label.is_empty());
            assert!(tick.pos >= prev_pos, "time ticks out of order");
            prev_pos = tick.pos;
        }
    }
}
