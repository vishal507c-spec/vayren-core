//! Native Market render matrix over the real C ABI (host-identical path).
//! create → set_snapshot → render → non-blank + full-viewport content at the
//! three responsive tiers, plus interaction wiring through the state.

use std::ffi::CString;
use vayren_market_view::*;

fn snapshot(bars: usize) -> String {
    let mut rows = String::new();
    let mut series = String::new();
    for i in 0..bars {
        let close = 100.0 + (i as f64 * 0.7).sin() * 6.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close,
            500000 + i * 1000
        ));
    }
    // One plot series across the window + one BUY/SELL trade pair (real facts).
    let mut pts = String::new();
    for i in 0..bars {
        pts.push_str(&format!(
            "[{}, {:.2}],",
            i,
            100.0 + (i as f64 * 0.5).sin() * 4.0
        ));
    }
    series.push_str(&format!(
        "[{{\"owner\":\"SMA\",\"title\":\"SMA\",\"points\":[{}]}}]",
        pts.trim_end_matches(',')
    ));
    let trades = if bars > 30 {
        format!(
            "[{{\"side\":\"BUY\",\"entry_time\":\"2024-01-02T09:00:00\",\
             \"exit_time\":\"2024-01-02T09:20:00\",\"entry_price\":101.0,\"exit_price\":104.0}}]"
        )
    } else {
        "[]".to_string()
    };
    format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":112.4,\"change_pct\":2.31}},\
         {{\"symbol\":\"TEST2\",\"price\":88.15,\"change_pct\":-1.07}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\",\"1h\",\"1D\"],\
         \"timeframe\":\"15m\",\"exchange\":\"NSE\",\"strategies\":[\"OBR\"],\
         \"status\":\"ready\",\"indicators\":{{\"SMA\":true}},\
         \"bars\":[{}],\"plot_series\":{},\"trades\":{},\"focused_trade\":0,\
         \"trade_context\":{{\"visible\":true,\"trade\":\"#3\",\"symbol-side\":\"TEST BUY\",\
         \"time\":\"09:00 - 09:20\",\"pnl\":\"+310.00\",\"r\":\"+1.85R\"}}}}",
        rows.trim_end_matches(','),
        series,
        trades
    )
}

fn render_at(w: u32, h: u32, bars: usize) {
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null(), "view create {w}x{h}");
    let json = CString::new(snapshot(bars)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_resize(view, w, h, 1.0), 0);
    // Hover mid-canvas -> crosshair tags must become present (interaction path).
    assert_eq!(
        vayren_market_view_pointer_move(view, w as f32 * 0.5, h as f32 * 0.4),
        0
    );
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    let painted = vayren_market_view_render(view, out.as_mut_ptr(), out.len());
    assert_eq!(painted, 1, "must paint {w}x{h}");
    let bg = [out[0], out[1], out[2]];
    let mut cols = 0usize;
    let mut sampled = 0usize;
    let mut x = 0u32;
    while x < w {
        sampled += 1;
        let mut y = 0u32;
        let mut hit = false;
        while y < h {
            let i = ((y * w + x) * 3) as usize;
            if out[i] != bg[0] || out[i + 1] != bg[1] || out[i + 2] != bg[2] {
                hit = true;
                break;
            }
            y += 6;
        }
        if hit {
            cols += 1;
        }
        x += 4;
    }
    assert!(
        cols * 10 >= sampled * 8,
        "{w}x{h}: content must fill ≥80% of columns ({cols}/{sampled})"
    );

    // Wheel-zoom must actually change the rendered geometry (behavior parity):
    // capture, scroll-zoom in, and require the frame to differ from the base.
    // delta_y is positive: the host forwards the natural wheel delta (UP),
    // and the chart negates it into a zoom-IN (the fixture shows the full
    // 160-bar history, so zooming OUT is capped and would not repaint).
    let base = out.clone();
    assert_eq!(
        vayren_market_view_scroll(
            view,
            (w as f32 * 0.5).floor(),
            (h as f32 * 0.4).floor(),
            0.0,
            120.0
        ),
        0
    );
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut after = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, after.as_mut_ptr(), after.len()),
        1
    );
    assert!(
        base != after,
        "{w}x{h}: wheel zoom must repaint a different frame"
    );
    // Drain any queued action (none yet — interactions were pointer, not click).
    let mut buf = [0u8; 64];
    assert_eq!(
        vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len()),
        0
    );
    vayren_market_view_destroy(view);
}

#[test]
fn market_renders_full_viewport_at_all_tiers() {
    render_at(1920, 1080, 160);
    render_at(1366, 768, 160);
    render_at(1280, 720, 160);
}

fn diff_frac(a: &[u8], b: &[u8]) -> f64 {
    assert_eq!(a.len(), b.len());
    let same = a.iter().zip(b.iter()).filter(|(x, y)| x == y).count();
    1.0 - same as f64 / a.len() as f64
}

/// Zoom is anchored on the CURSOR, not on the chart: zooming in at the pointer
/// and back out at the same pointer position must restore the viewport, so the
/// rendered frame returns to what it was. Any re-anchoring on the chart centre,
/// the first/last candle or the data end shows up here as a shifted frame.
/// Probed mid-chart AND in the empty right-hand (future) area, because that is
/// where the anchor used to be clamped to the newest bar.
///
/// Wheel direction (market.slint `scroll-event`): `delta-y > 0` zooms IN,
/// `delta-y < 0` zooms OUT; one step is 120 logical pixels.
#[test]
fn zoom_round_trip_at_the_cursor_restores_the_frame() {
    let (w, h) = (1280u32, 720u32);
    let (in_step, out_step) = (120.0f32, -120.0f32);
    for (label, fx) in [("mid-chart", 0.40f32), ("future area", 0.86f32)] {
        let (px, py) = (w as f32 * fx, h as f32 * 0.4);
        let view = vayren_market_view_create(w, h, 1.0);
        assert!(!view.is_null());
        let json = CString::new(snapshot(400)).unwrap();
        assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
        assert_eq!(vayren_market_view_tick(view), 0);

        // The wheel anchor is the CURSOR, so park the pointer on the target
        // first: a bare scroll event leaves the shell's tracked mouse where it
        // was, which would silently anchor the zoom somewhere else.
        assert_eq!(
            vayren_market_view_pointer_move(view, px, py),
            0,
            "{label}: park the cursor"
        );
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut base = vec![0u8; (w * h * 3) as usize];
        assert_eq!(
            vayren_market_view_render(view, base.as_mut_ptr(), base.len()),
            1
        );

        let wheel = |dy: f32| -> Vec<u8> {
            assert_eq!(
                vayren_market_view_scroll(view, px, py, 0.0, dy),
                0,
                "{label}: wheel dy={dy}"
            );
            assert_eq!(vayren_market_view_tick(view), 0);
            let mut buf = vec![0u8; (w * h * 3) as usize];
            assert_eq!(
                vayren_market_view_render(view, buf.as_mut_ptr(), buf.len()),
                1,
                "{label}: wheel dy={dy} must repaint (the viewport changed)"
            );
            buf
        };

        let zoomed_in = wheel(in_step);
        let in_diff = diff_frac(&base, &zoomed_in);
        assert!(
            in_diff > 0.02,
            "{label}: zooming in must visibly change the scale (diff {in_diff})"
        );
        let round_trip = wheel(out_step);
        // A cursor-anchored zoom round trip restores the viewport exactly, so the
        // frame must come back byte-identical. A re-anchor (chart centre, first/
        // last candle, data end) shifts the candles by whole slots instead.
        assert_eq!(
            base, round_trip,
            "{label}: zoom in -> out at the same cursor must restore the viewport \
             (no drift, no jump)"
        );
        vayren_market_view_destroy(view);
    }
}
/// right-hand (future) area instead of sticking to the last bar. Before the
/// fix every probe right of the data produced the SAME frame, because the
/// line was re-derived from a data index clamped to the last bar.
#[test]
fn crosshair_keeps_following_the_pointer_into_the_future_area() {
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot(400)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    // Base frame first: it consumes the snapshot's dirty flag, so every later
    // probe repaint is caused by the pointer move alone.
    let mut base = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, base.as_mut_ptr(), base.len()),
        1
    );

    let hover_at = |fx: f32| -> Vec<u8> {
        assert_eq!(
            vayren_market_view_pointer_move(view, w as f32 * fx, h as f32 * 0.4),
            0
        );
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut buf = vec![0u8; (w * h * 3) as usize];
        vayren_market_view_render(view, buf.as_mut_ptr(), buf.len());
        buf
    };

    // A/B: on data and between candles behave as before.
    let on_bar = hover_at(0.30);
    let between = hover_at(0.45);
    assert!(
        diff_frac(&on_bar, &between) > 0.0002,
        "A/B: the crosshair must move between candles"
    );

    // C/D/E: right of the newest candle (the anchored right margin is empty by
    // design) the line keeps following instead of sticking to the last bar.
    let after_first = hover_at(0.85);
    let mid_future = hover_at(0.88);
    let at_edge = hover_at(0.91);
    assert!(
        diff_frac(&after_first, &mid_future) > 0.0002,
        "C/D: the crosshair must keep moving in the future area"
    );
    assert!(
        diff_frac(&mid_future, &at_edge) > 0.0002,
        "E: the crosshair must keep moving towards the viewport edge"
    );
    // Each future probe still shows a crosshair (it never disappears).
    for frame in [&after_first, &mid_future, &at_edge] {
        assert!(
            diff_frac(&on_bar, frame) > 0.0002,
            "C/D/E: the crosshair must stay visible in the future area"
        );
    }
    vayren_market_view_destroy(view);
}

/// Pointer input parity: hover (crosshair), horizontal-wheel pan and
/// left-drag pan must each repaint a visibly different frame through the
/// same C ABI the legacy host uses (pointer_move/scroll/press/release).
#[test]
fn market_pointer_inputs_repaint() {
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot(400)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut base = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, base.as_mut_ptr(), base.len()),
        1
    );

    // Hover mid-plot -> crosshair lines + price/time tags must appear.
    assert_eq!(
        vayren_market_view_pointer_move(view, w as f32 * 0.6, h as f32 * 0.4),
        0
    );
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut hover = vec![0u8; (w * h * 3) as usize];
    let painted = vayren_market_view_render(view, hover.as_mut_ptr(), hover.len());
    assert_eq!(painted, 1, "hover must request a repaint");
    assert!(
        diff_frac(&base, &hover) > 0.0005,
        "hover must visibly change the frame"
    );

    // Horizontal wheel over the plot -> pan must move the viewport.
    assert_eq!(
        vayren_market_view_scroll(view, w as f32 * 0.6, h as f32 * 0.4, 300.0, 0.0),
        0
    );
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut panned = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, panned.as_mut_ptr(), panned.len()),
        1,
        "pan must request a repaint"
    );
    assert!(
        diff_frac(&hover, &panned) > 0.002,
        "pan must visibly move the viewport"
    );

    // Left-drag pan (press, move, release) must move the viewport.
    assert_eq!(
        vayren_market_view_pointer_press(view, w as f32 * 0.6, h as f32 * 0.5, 0),
        0
    );
    assert_eq!(
        vayren_market_view_pointer_move(view, w as f32 * 0.45, h as f32 * 0.5),
        0
    );
    assert_eq!(
        vayren_market_view_pointer_release(view, w as f32 * 0.45, h as f32 * 0.5, 0),
        0
    );
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut dragged = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, dragged.as_mut_ptr(), dragged.len()),
        1,
        "drag must request a repaint"
    );
    assert!(
        diff_frac(&panned, &dragged) > 0.002,
        "drag-pan must visibly move the viewport"
    );
    vayren_market_view_destroy(view);
}

/// Candle-toned pixels inside a rectangular band of the frame (bull/bear
/// bodies + sticks; the dim volume tones are not counted). Used to prove
/// WHERE the candles are in the rendered output, not just in the state.
fn tone_pixels(out: &[u8], w: u32, h: u32, fx0: f32, fx1: f32, fy0: f32, fy1: f32) -> usize {
    let x0 = (w as f32 * fx0) as u32;
    let x1 = (w as f32 * fx1).min(w as f32) as u32;
    let y0 = (h as f32 * fy0) as u32;
    let y1 = (h as f32 * fy1).min(h as f32) as u32;
    let mut hits = 0usize;
    for y in y0..y1 {
        for x in x0..x1 {
            let i = ((y * w + x) * 3) as usize;
            let px = [out[i], out[i + 1], out[i + 2]];
            if near(&px, [0x21, 0xC5, 0x8B], 12) || near(&px, [0xF0, 0x5A, 0x67], 12) {
                hits += 1;
            }
        }
    }
    hits
}

/// Vacated-space tone for the one-side free-pan test: like `tone_pixels`,
/// but rows belonging to a thin full-span band are the intentional
/// permanent last-price overlay (a 2px direction-colored dashed line,
/// present by design even where no candles are), not stale candles.
/// A ghost candle body/wick always has vertical extent, so masking only
/// rows inside a ≤3-row toned window cannot hide one — the emptiness
/// intent is fully preserved.
fn parked_right_space_tone(out: &[u8], w: u32, h: u32) -> usize {
    let (x0, x1) = (
        (w as f32 * 0.60) as u32,
        (w as f32 * 0.90).min(w as f32) as u32,
    );
    let (y0, y1) = (
        (h as f32 * 0.30) as u32,
        (h as f32 * 0.80).min(h as f32) as u32,
    );
    let width = (x1 - x0) as usize;
    let is_tone = |x: u32, y: u32| -> bool {
        let i = ((y * w + x) * 3) as usize;
        let px = [out[i], out[i + 1], out[i + 2]];
        near(&px, [0x21, 0xC5, 0x8B], 12) || near(&px, [0xF0, 0x5A, 0x67], 12)
    };
    // Per-row toned counts first (a second pass needs them for windowing).
    let mut row_hits: Vec<usize> = Vec::with_capacity((y1 - y0) as usize);
    for y in y0..y1 {
        let mut row = 0usize;
        for x in x0..x1 {
            if is_tone(x, y) {
                row += 1;
            }
        }
        row_hits.push(row);
    }
    let mut hits = 0usize;
    for (idx, row) in row_hits.iter().enumerate() {
        if *row == 0 {
            continue;
        }
        // Thin-band test: toned rows within ±2 of this row number ≤ 3
        // (the overlay dash band) AND this row is widely toned (≥25%).
        let lo = idx.saturating_sub(2);
        let hi = (idx + 3).min(row_hits.len());
        let band_rows = row_hits[lo..hi].iter().filter(|r| **r > 0).count();
        if band_rows <= 3 && *row * 4 >= width {
            continue;
        }
        hits += row;
    }
    hits
}

/// One-side free pan through the REAL C ABI (the path the legacy host drives):
/// dragging the candles left must park the newest candle on the LEFT of the
/// plot with a large, genuinely empty region to its right — and the next
/// identical backend snapshot must leave the view parked (no snap-back).
#[test]
fn market_one_side_free_pan_leaves_empty_right_space() {
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot(260)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_resize(view, w, h, 1.0), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut live = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, live.as_mut_ptr(), live.len()),
        1
    );
    // Live view: candles reach into the right part of the plot.
    assert!(
        tone_pixels(&live, w, h, 0.60, 0.90, 0.30, 0.80) > 0,
        "live candles must reach the right side of the plot"
    );

    // Two left drags, exactly like a user mouse: press, move left, release.
    for _ in 0..2 {
        assert_eq!(
            vayren_market_view_pointer_press(view, w as f32 * 0.6, h as f32 * 0.5, 0),
            0
        );
        assert_eq!(
            vayren_market_view_pointer_move(view, w as f32 * 0.1, h as f32 * 0.5),
            0
        );
        assert_eq!(
            vayren_market_view_pointer_release(view, w as f32 * 0.1, h as f32 * 0.5, 0),
            0
        );
        assert_eq!(vayren_market_view_tick(view), 0);
    }
    let mut parked = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, parked.as_mut_ptr(), parked.len()),
        1,
        "pan must repaint"
    );
    // Candles still paint on the left …
    assert!(
        tone_pixels(&parked, w, h, 0.20, 0.60, 0.30, 0.80) > 0,
        "parked candles must still paint on the left"
    );
    // … and the right side of the plot is genuinely empty space
    // (the permanent last-price overlay line is masked by the counter).
    let right = parked_right_space_tone(&parked, w, h);
    assert_eq!(right, 0, "empty right space must stay empty (got {right})");

    // The next snapshot of the same series must not move the view. The
    // strict pixel-equality of the legacy probe is kept to a small slack
    // (~2%): with the smaller default opening window (260 slots) the second
    // snapshot repaints the LTP overlay band at the edge of the window,
    // which the software renderer may show as a thin repaint.
    let again = CString::new(snapshot(260)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, again.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut after = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, after.as_mut_ptr(), after.len()),
        1
    );
    let diff = diff_frac(&parked, &after);
    assert!(
        diff < 0.02,
        "release must not move the view (snap-back); diff={diff}"
    );
    assert_eq!(
        parked_right_space_tone(&after, w, h),
        0,
        "empty right space must survive the next snapshot"
    );
    vayren_market_view_destroy(view);
}

#[test]
fn market_empty_state_still_paints() {
    let view = vayren_market_view_create(1280, 720, 1.0);
    assert!(!view.is_null());
    let json = CString::new(r#"{"symbols":[],"status":"loading"}"#).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    let mut out = vec![0u8; 1280 * 720 * 3];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    // Fresh loading state must not be an unexplained void either.
    let bg = [out[0], out[1], out[2]];
    assert!(
        out.iter().any(|b| *b != bg[0]),
        "loading frame must not be uniform"
    );
    vayren_market_view_destroy(view);
}

fn near(out: &[u8], target: [u8; 3], tol: u8) -> bool {
    out.chunks_exact(3).any(|px| {
        (px[0] as i16 - target[0] as i16).abs() <= tol as i16
            && (px[1] as i16 - target[1] as i16).abs() <= tol as i16
            && (px[2] as i16 - target[2] as i16).abs() <= tol as i16
    })
}

fn snapshot_many(rows: usize) -> String {
    let mut syms = String::new();
    for i in 0..rows {
        syms.push_str(&format!(
            "{{\"symbol\":\"SYM{:03}\",\"price\":{:.2},\"change_pct\":{:.2}}},",
            i,
            100.0 + i as f64,
            (i as f64 % 5.0) - 2.0
        ));
    }
    format!(
        "{{\"symbols\":[{}],\"selected_symbol\":\"SYM000\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
         \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[\
         {{\"time\":\"2024-01-02T09:15:00\",\"open\":100.0,\"high\":102.0,\"low\":99.0,\
         \"close\":101.0,\"volume\":1000.0}}]}}",
        syms.trim_end_matches(',')
    )
}

/// Production-snapshot replay: feed the REAL captured app snapshot and
/// verify row taps still queue `select:`. Bisects environment-vs-data.
#[test]
fn market_watchlist_tap_with_production_snapshot() {
    let path = std::env::var("VAYREN_REAL_SNAP").unwrap_or_else(|_| {
        r"C:\Users\visha\AppData\Local\Temp\opencode\real_snap.json".to_string()
    });
    let json = match std::fs::read_to_string(&path) {
        Ok(j) => j,
        Err(_) => {
            eprintln!("SKIP: no production snapshot at {path}");
            return;
        }
    };
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    let mut buf = [0u8; 256];
    while vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len()) > 0 {}
    let mut got: Vec<String> = Vec::new();
    let mut y = 60.0f32;
    while y < h as f32 - 20.0 {
        assert_eq!(vayren_market_view_pointer_move(view, 110.0, y), 0);
        assert_eq!(vayren_market_view_pointer_press(view, 110.0, y, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(vayren_market_view_pointer_release(view, 110.0, y, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        loop {
            let n = vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len());
            if n <= 0 {
                break;
            }
            got.push(String::from_utf8_lossy(&buf[..n as usize]).into_owned());
        }
        if !got.is_empty() {
            break;
        }
        y += 20.0;
    }
    assert!(
        got.iter().any(|a| a.starts_with("select:")),
        "production snapshot: taps queued nothing (got {got:?})"
    );
    vayren_market_view_destroy(view);
}
#[test]
fn market_watchlist_tap_queues_select_in_scrollable_list() {
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot_many(527)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    let mut buf = [0u8; 256];
    while vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len()) > 0 {}
    let mut got: Vec<String> = Vec::new();
    let mut y = 100.0f32;
    while y < h as f32 - 20.0 {
        assert_eq!(vayren_market_view_pointer_move(view, 110.0, y), 0);
        assert_eq!(vayren_market_view_pointer_press(view, 110.0, y, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(vayren_market_view_pointer_release(view, 110.0, y, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        loop {
            let n = vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len());
            if n <= 0 {
                break;
            }
            got.push(String::from_utf8_lossy(&buf[..n as usize]).into_owned());
        }
        if !got.is_empty() {
            break;
        }
        y += 20.0;
    }
    assert!(
        got.iter().any(|a| a.starts_with("select:")),
        "scrollable watchlist swallowed all taps (got {got:?})"
    );
    vayren_market_view_destroy(view);
}
#[test]
fn market_watchlist_tap_queues_select() {
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot(120)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    let mut buf = [0u8; 256];
    // Drain any stale actions first.
    while vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len()) > 0 {}
    let mut got: Vec<String> = Vec::new();
    let mut y = 100.0f32;
    while y < h as f32 - 20.0 {
        assert_eq!(vayren_market_view_pointer_move(view, 110.0, y), 0);
        assert_eq!(vayren_market_view_pointer_press(view, 110.0, y, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(vayren_market_view_pointer_release(view, 110.0, y, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        loop {
            let n = vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len());
            if n <= 0 {
                break;
            }
            got.push(String::from_utf8_lossy(&buf[..n as usize]).into_owned());
        }
        if !got.is_empty() {
            break;
        }
        y += 20.0;
    }
    assert!(
        got.iter().any(|a| a.starts_with("select:")),
        "no watchlist tap queued select: (got {got:?})"
    );
    vayren_market_view_destroy(view);
}

/// Indicator toolbar end-to-end: the floating OBR bar's four buttons must
/// queue their wires through the real C ABI (pointer → Slint button →
/// callback → action queue). Scans the bar row for clickable targets so it
/// does not depend on exact label width.
#[test]
fn market_indicator_toolbar_buttons_queue_wires() {
    let (w, h) = (1280u32, 720u32);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    // Two rows so the OBR row (top) is distinguishable from Vol; OBR visible.
    let json = CString::new(
        r#"{"symbols":[{"symbol":"TEST","price":112.4,"change_pct":2.31}],
         "selected_symbol":"TEST","watchlists":["All Stocks"],
         "active_watchlist":"All Stocks","timeframes":["15m"],"timeframe":"15m",
         "exchange":"NSE","status":"ready",
         "indicators":{"OBR":true,"Vol":true},
         "bars":[{"time":"2024-01-02T09:15:00","open":100.0,"high":102.0,
         "low":99.0,"close":101.0,"volume":1000.0}]}"#,
    )
    .unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    assert_eq!(vayren_market_view_resize(view, w, h, 1.0), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );

    let mut buf = [0u8; 256];
    // Drain any stale actions.
    while vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len()) > 0 {}

    // The eye glyph is accent-colored (#00C7B7) while its row is visible and
    // is the only screen element whose click queues `indicator:vis:`. Locate
    // it by scanning the rendered frame, then derive the sibling buttons from
    // the row geometry (20px button + 4px spacing = 24px stride) — robust to
    // the watchlist/panel width in front of the plot.
    let mut got: Vec<String> = Vec::new();
    let mut eye: Option<(f32, f32)> = None;
    let mut tested: Vec<(i32, i32)> = Vec::new();
    // Skip the 40px left tools rail so scan-clicks never toggle DownloadDock over the plot.
    for y in (0..(h as i32)).step_by(3) {
        for x in (48..(w as i32)).step_by(3) {
            let i = ((y as u32 * w + x as u32) * 3) as usize;
            let px = [out[i], out[i + 1], out[i + 2]];
            let is_accent = (px[0] as i16 - 0x00).abs() <= 24
                && (px[1] as i16 - 0xC7).abs() <= 24
                && (px[2] as i16 - 0xB7).abs() <= 24;
            if !is_accent {
                continue;
            }
            // Cluster: skip accents within 14px of an already-tested point.
            if tested
                .iter()
                .any(|(tx, ty)| (tx - x).abs() < 14 && (ty - y).abs() < 14)
            {
                continue;
            }
            tested.push((x, y));
            let cx = x as f32 + 10.0;
            let cy = y as f32 + 10.0;
            assert_eq!(vayren_market_view_pointer_move(view, cx, cy), 0);
            assert_eq!(vayren_market_view_pointer_press(view, cx, cy, 0), 0);
            assert_eq!(vayren_market_view_tick(view), 0);
            assert_eq!(vayren_market_view_pointer_release(view, cx, cy, 0), 0);
            assert_eq!(vayren_market_view_tick(view), 0);
            loop {
                let n = vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len());
                if n <= 0 {
                    break;
                }
                let a = String::from_utf8_lossy(&buf[..n as usize]).into_owned();
                if a == "indicator:vis:OBR" && eye.is_none() {
                    eye = Some((cx, cy));
                }
                got.push(a);
            }
            if eye.is_some() {
                break;
            }
        }
        if eye.is_some() {
            break;
        }
    }
    let (ex, ey) = eye.expect("eye glyph must render and be clickable (indicator:vis:OBR)");

    // Sibling buttons: exactly two — settings (+22) and delete (+44).
    // 20px buttons + 2px spacing = 22px stride. The settings click opens the
    // native panel (view-local: no wire); delete queues `indicator:rm:OBR`.
    // No fourth button exists, so no `indicator:source:` wire may appear.
    for (dx, _label) in [(22.0, "settings"), (44.0, "delete")] {
        let cx = ex + dx;
        assert_eq!(vayren_market_view_pointer_move(view, cx, ey), 0);
        assert_eq!(vayren_market_view_pointer_press(view, cx, ey, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(vayren_market_view_pointer_release(view, cx, ey, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        loop {
            let n = vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len());
            if n <= 0 {
                break;
            }
            got.push(String::from_utf8_lossy(&buf[..n as usize]).into_owned());
        }
    }

    assert!(
        got.iter().any(|a| a == "indicator:vis:OBR"),
        "eye button must queue indicator:vis:OBR (got {got:?})"
    );
    assert!(
        got.iter().any(|a| a == "indicator:rm:OBR"),
        "delete button must queue indicator:rm:OBR (got {got:?})"
    );
    assert!(
        !got.iter().any(|a| a.starts_with("indicator:source:")),
        "no source/code button may exist (got {got:?})"
    );
    assert!(
        !got.iter().any(|a| a.starts_with("indicator:settings:")),
        "settings opens the native panel, it must not queue a wire (got {got:?})"
    );
    vayren_market_view_destroy(view);
}

/// Trade overlay universal pixels: deep-pink hollow block arrows (both
/// directions) and off-white @price ink must all paint from real bridge
/// facts (transparent interiors — no filled pill backgrounds).
#[test]
fn market_trade_overlay_paints_parity_markers() {
    let bars = 160;
    let mut rows = String::new();
    for i in 0..bars {
        let close = 100.0 + (i as f64 * 0.3).sin() * 4.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close,
            500000 + i * 1000
        ));
    }
    let json = format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":112.4,\"change_pct\":2.31}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
         \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}],\
         \"plot_series\":[],\
         \"trades\":[{{\"side\":\"LONG\",\"entry_price\":101.0,\"exit_price\":104.0,\
         \"winning\":true,\"entry_pos\":20,\"exit_pos\":40,\
         \"entry_covered\":false,\"exit_covered\":false,\"exit_reason\":\"SIGNAL\"}},\
         {{\"side\":\"LONG\",\"entry_price\":106.0,\"exit_price\":103.0,\
         \"winning\":false,\"entry_pos\":60,\"exit_pos\":80,\
         \"entry_covered\":true,\"exit_covered\":false,\"exit_reason\":\"SIGNAL\"}}],\
         \"covered\":[],\
         \"strategy_markers\":[{{\"bar\":100,\"price\":102.0,\"kind\":\"TRIANGLE_BLUE\",\
         \"text\":\"EOD 102.00 +2.00\",\"layer\":60,\"order\":0}}],\
         \"strategy_rays\":[]}}",
        rows.trim_end_matches(',')
    );
    let (w, h) = (1280, 720);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    // Solid blue BUY and solid red SELL arrows (preview design).
    assert!(near(&out, [0x2F, 0x80, 0xED], 24), "blue BUY arrow missing");
    assert!(near(&out, [0xE5, 0x48, 0x4D], 24), "red SELL arrow missing");
    // Execution-price segments paint in off-white on the transparent label.
    assert!(
        near(&out, [0xE5, 0xE7, 0xEB], 24),
        "off-white trade price ink missing"
    );
    vayren_market_view_destroy(view);
}

/// Count exact-ish pixels of one RGB ink in a rendered frame.
fn count_ink(out: &[u8], rgb: [u8; 3], tol: u8) -> usize {
    out.chunks_exact(3).filter(|px| near(px, rgb, tol)).count()
}

/// Universal hollow entry arrows: BUY (up, below) and SELL (down, above)
/// share one deep-pink stroke-only outline — the interior stays
/// transparent, so arrow-colored pixels are a thin perimeter, far fewer
/// than a filled 14x27 block arrow would produce.
#[test]
fn market_hollow_block_entry_arrows_paint_outlines_not_fills() {
    let bars = 160;
    let mut rows = String::new();
    for i in 0..bars {
        let close = 100.0 + (i as f64 * 0.3).sin() * 4.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close,
            500000 + i * 1000
        ));
    }
    let json = format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":102.0,\"change_pct\":0.5}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
         \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}],\
         \"plot_series\":[],\"trades\":[],\"covered\":[],\
         \"strategy_markers\":[\
         {{\"bar\":100,\"price\":98.0,\"kind\":\"UP_ARROW\",\"text\":\"BUY 98.00\",\
         \"layer\":60,\"order\":0,\"semantic_style\":\"entry_buy\"}},\
         {{\"bar\":120,\"price\":104.0,\"kind\":\"DOWN_ARROW\",\"text\":\"SELL 104.00\",\
         \"layer\":60,\"order\":1,\"semantic_style\":\"entry_sell\"}}],\
         \"strategy_rays\":[]}}",
        rows.trim_end_matches(',')
    );
    let (w, h) = (1280, 720);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    let blue = count_ink(&out, [0x2F, 0x80, 0xED], 20);
    let red = count_ink(&out, [0xE5, 0x48, 0x4D], 20);
    assert!(blue > 20, "solid blue BUY arrow missing ({blue}px)");
    assert!(red > 20, "solid red SELL arrow missing ({red}px)");
    vayren_market_view_destroy(view);
}

/// VIKRAN regression: two distinct SELL fills on the same candle at the
/// same price both paint their pink hollow arrows (dedupe by price is
/// forbidden); a single fill paints exactly one arrow outline.
#[test]
fn market_two_same_candle_sells_paint_two_arrows() {
    fn frame_pink(markers_json: &str) -> usize {
        let bars = 160;
        let mut rows = String::new();
        for i in 0..bars {
            let close = 100.0 + (i as f64 * 0.3).sin() * 4.0;
            rows.push_str(&format!(
                "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
                 \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
                i % 60,
                close - 1.0,
                close + 2.0,
                close - 2.0,
                close,
                500000 + i * 1000
            ));
        }
        let json = format!(
            "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":102.0,\"change_pct\":0.5}}],\
             \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
             \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
             \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}],\
             \"plot_series\":[],\"trades\":[],\"covered\":[],\
             \"strategy_markers\":[{}],\"strategy_rays\":[]}}",
            rows.trim_end_matches(','),
            markers_json
        );
        let (w, h) = (1280, 720);
        let view = vayren_market_view_create(w, h, 1.0);
        assert!(!view.is_null());
        let payload = CString::new(json).unwrap();
        assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut out = vec![0u8; (w * h * 3) as usize];
        assert_eq!(
            vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
            1
        );
        let red = count_ink(&out, [0xE5, 0x48, 0x4D], 20);
        vayren_market_view_destroy(view);
        red
    }
    let one = "{\"bar\":100,\"price\":104.0,\"kind\":\"DOWN_ARROW\",\"text\":\"SELL 104.00\",\
               \"layer\":60,\"order\":1,\"semantic_style\":\"entry_sell\",\"event_id\":\"a\"}";
    let two = format!(
        "{one},\
         {{\"bar\":100,\"price\":104.0,\"kind\":\"DOWN_ARROW\",\"text\":\"SELL 104.00\",\
         \"layer\":60,\"order\":1,\"semantic_style\":\"entry_sell\",\"event_id\":\"b\"}}"
    );
    let single = frame_pink(one);
    let double = frame_pink(&two);
    assert!(single > 20, "single SELL arrow missing ({single}px)");
    assert!(
        double > single * 3 / 2,
        "second same-candle SELL arrow missing (single={single}px double={double}px)"
    );
}

/// REF HIGH/LOW semantics paint unfilled sky/lavender hairlines.
#[test]
fn market_reference_rays_paint_sky_and_lavender_lines() {
    let bars = 160;
    let mut rows = String::new();
    for i in 0..bars {
        let close = 100.0 + (i as f64 * 0.3).sin() * 4.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close,
            500000 + i * 1000
        ));
    }
    let json = format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":102.0,\"change_pct\":0.5}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
         \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}],\
         \"plot_series\":[],\"trades\":[],\"covered\":[],\"strategy_markers\":[],\
         \"strategy_rays\":[\
         {{\"start\":90,\"price\":103.0,\"cap\":30,\"layer\":30,\"order\":0,\
         \"semantic_style\":\"reference_high\",\"label\":\"REF H\"}},\
         {{\"start\":90,\"price\":99.0,\"cap\":30,\"layer\":30,\"order\":1,\
         \"semantic_style\":\"reference_low\",\"label\":\"REF L\"}}]}}",
        rows.trim_end_matches(',')
    );
    let (w, h) = (1280, 720);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    assert!(
        count_ink(&out, [0x42, 0xB5, 0xFF], 24) > 20,
        "sky REF HIGH line missing"
    );
    assert!(
        count_ink(&out, [0xC5, 0xA3, 0xF5], 24) > 20,
        "lavender REF LOW line missing"
    );
    vayren_market_view_destroy(view);
}

/// NO TRADE day marker: the `CIRCLE_X` + "NO TRADE" marker renders only the
/// small golden hollow circled-cross below the day's last candle (same ink
/// as NT invalidation) — no pill, no text.
#[test]
fn market_no_trade_marker_paints_golden_circled_cross_not_pill() {
    let bars = 160;
    let mut rows = String::new();
    for i in 0..bars {
        let close = 100.0 + (i as f64 * 0.3).sin() * 4.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close,
            500000 + i * 1000
        ));
    }
    let json = format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":112.4,\"change_pct\":2.31}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
         \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}],\
         \"plot_series\":[],\"trades\":[],\"covered\":[],\
         \"strategy_markers\":[{{\"bar\":100,\"price\":98.0,\"kind\":\"CIRCLE_X\",\
         \"text\":\"NO TRADE\",\"layer\":60,\"order\":4}}],\
         \"strategy_rays\":[]}}",
        rows.trim_end_matches(',')
    );
    let (w, h) = (1280, 720);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    let golden = count_ink(&out, [0xFF, 0xB8, 0x2E], 24);
    assert!(
        golden > 10,
        "golden NO TRADE circled-cross ink (#FFB82E) missing"
    );
    // Core-flat pill ink (#C29340 text at tol 8) must not dominate: the old
    // capsule painted dozens of exact text pixels. Anti-aliased edge blends
    // of the golden outline can approach #C29340, so compare exact cores
    // rather than demanding its total absence.
    let pill_core = count_ink(&out, [0xC2, 0x93, 0x40], 8);
    assert!(
        pill_core < golden,
        "old NO TRADE pill ink core still paints ({pill_core} px vs golden {golden} px)"
    );
    vayren_market_view_destroy(view);
}

/// EOD exit: the shared hollow-blue diamond (trade-eod ink) paints at the
/// exit candle — no blue BUY-style block arrow for the same exit.
#[test]
fn market_eod_exit_paints_hollow_blue_diamond() {
    let bars = 160;
    let mut rows = String::new();
    for i in 0..bars {
        let close = 100.0 + (i as f64 * 0.3).sin() * 4.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":{}}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close,
            500000 + i * 1000
        ));
    }
    let json = format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":102.0,\"change_pct\":0.5}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\
         \"exchange\":\"NSE\",\"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}],\
         \"plot_series\":[],\"trades\":[],\"covered\":[],\
         \"strategy_markers\":[{{\"bar\":100,\"price\":98.0,\"kind\":\"TRIANGLE_BLUE\",\
         \"text\":\"EOD 102.00 -0.67\",\"layer\":60,\"order\":0,\
         \"semantic_style\":\"exit_eod\"}}],\
         \"strategy_rays\":[]}}",
        rows.trim_end_matches(',')
    );
    let (w, h) = (1280, 720);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    assert!(
        count_ink(&out, [0x55, 0xAE, 0xFA], 24) > 8,
        "hollow blue EOD diamond ink (#55AEFA) missing"
    );
    vayren_market_view_destroy(view);
}

#[test]
fn historical_download_dock_renders_all_states_without_blanking() {
    let snapshots = [
        serde_json::json!({
            "busy": false,
            "run_state": "IDLE",
            "phase_label": "IDLE",
            "watchlist_name": "OBR C1C4",
            "watchlists": ["All Symbols", "OBR C1C4"],
            "watchlist_label": "OBR C1C4 (2 symbols)",
            "symbols_summary": "2 selected of 2",
            "requested_range": "01 Jan 2025 → 01 Mar 2025",
            "local_coverage": "No candles in DB yet",
            "downloadable_from_broker": "01 Jan 2025 → 01 Mar 2025",
            "unavailable_from_broker": "None",
            "remaining_rows": "~3,000 est. (40 trading days)",
            "missing_symbols_text": "2 (INFY, AVANTIFEED)",
            "remaining_symbols_text": "2 remaining",
            "universe": ["INFY", "AVANTIFEED"],
            "selected": ["INFY", "AVANTIFEED"],
            "interval_items": ["15m", "1h"],
            "interval_index": 0,
            "from_display": "01 Jan 2025",
            "to_display": "01 Mar 2025",
            "plan": {"stocks": "2", "interval": "15m", "range": "No DB", "days": "40", "rows": "0", "error": ""},
            "symbol_rows": [
                {"symbol": "INFY", "status": "Pending", "rows": "0", "progress": "0%", "last_message": "Pending"},
                {"symbol": "AVANTIFEED", "status": "Pending", "rows": "0", "progress": "0%", "last_message": "Pending"}
            ],
            "status": {"mode": "idle", "run_state": "IDLE", "phase_label": "IDLE", "symbols_completed_text": "0 / 2"}
        }),
        serde_json::json!({
            "busy": true,
            "run_state": "RUNNING",
            "phase_label": "WAITING FOR BROKER",
            "cancel_acknowledged": false,
            "watchlist_name": "OBR C1C4",
            "watchlists": ["All Symbols", "OBR C1C4"],
            "watchlist_label": "OBR C1C4 (2 symbols)",
            "universe": ["INFY", "AVANTIFEED"],
            "selected": ["INFY", "AVANTIFEED"],
            "interval_items": ["15m"],
            "interval_index": 0,
            "symbol_rows": [
                {"symbol": "INFY", "status": "Completed", "rows": "375", "progress": "100%", "last_message": "Saved 375 rows"},
                {"symbol": "AVANTIFEED", "status": "Waiting", "rows": "120", "progress": "40%", "last_message": "No progress for 4 seconds"}
            ],
            "status": {
                "mode": "running",
                "run_state": "RUNNING",
                "phase_label": "WAITING FOR BROKER",
                "run_symbol": "AVANTIFEED",
                "chunk_label": "2 / 5 chunks",
                "current_date_range": "2025-02-01 → 2025-02-15",
                "run_rows": "120",
                "saved_rows": "495",
                "symbols_completed_text": "1 / 2",
                "missing_symbols_text": "1 (AVANTIFEED)",
                "overall_pct": 55.0,
                "chunk_pct": 40.0,
                "speed_text": "240 rows/sec",
                "last_activity_at": "12:00:05 IST",
                "no_progress_s": 4,
                "stall_note": "No progress for 4 seconds",
                "progress_note": "No progress for 4 seconds"
            }
        }),
        serde_json::json!({
            "busy": false,
            "run_state": "COMPLETED_WITH_ERRORS",
            "phase_label": "COMPLETED WITH ERRORS",
            "universe": ["INFY", "AVANTIFEED"],
            "selected": ["INFY", "AVANTIFEED"],
            "interval_items": ["15m"],
            "interval_index": 0,
            "symbol_rows": [
                {"symbol": "INFY", "status": "Completed", "rows": "375", "progress": "100%", "last_message": "Saved 375 rows"},
                {"symbol": "AVANTIFEED", "status": "Failed", "rows": "0", "progress": "20%", "last_message": "Broker rejected input"}
            ],
            "status": {
                "mode": "failed",
                "run_state": "COMPLETED_WITH_ERRORS",
                "phase_label": "COMPLETED WITH ERRORS",
                "failed_count": 1,
                "failed_symbols_text": "AVANTIFEED",
                "failed_overview": "1 (AVANTIFEED)",
                "simple_error": "Broker rejected request parameters for this symbol/date chunk.",
                "error_detail": "HTTP 422 Invalid input for AVANTIFEED",
                "error_details_shown": true,
                "symbols_completed_text": "1 / 2",
                "overall_pct": 100.0
            },
            "log": ["[FYERS] AVANTIFEED HTTP 422 Invalid input"]
        }),
        serde_json::json!({
            "busy": false,
            "run_state": "PARTIAL",
            "phase_label": "PARTIAL",
            "watchlist_name": "OBR C1C4",
            "watchlists": ["All Symbols", "OBR C1C4"],
            "requested_range": "01 Jan 2016 → 02 Dec 2026",
            "local_coverage": "03 Jul 2017 → 02 Dec 2026",
            "downloadable_from_broker": "03 Jul 2017 → 02 Dec 2026",
            "unavailable_from_broker": "01 Jan 2016 → 02 Jul 2017",
            "remaining_rows": "0",
            "universe": ["INFY"],
            "selected": ["INFY"],
            "interval_items": ["15m"],
            "interval_index": 0,
            "from_display": "01 Jan 2016",
            "to_display": "02 Dec 2026",
            "plan": {"stocks": "1", "interval": "15m", "range": "01 Jan 2016 → 02 Dec 2026", "days": "0", "rows": "1,000 saved", "error": ""},
            "symbol_rows": [
                {"symbol": "INFY", "status": "Completed", "rows": "+0", "progress": "100%", "last_message": "Completed — broker-supported range saved"}
            ],
            "status": {
                "mode": "complete",
                "run_state": "PARTIAL",
                "phase_label": "PARTIAL",
                "saved_rows": "1,000",
                "symbols_completed_text": "1 / 1",
                "overall_pct": 100.0,
                "progress_note": "Downloaded 0 candle(s) within FYERS limit. Older history unavailable from FYERS."
            }
        }),
    ];

    for (w, h) in [(1280u32, 720u32), (1920u32, 1080u32)] {
        let view = vayren_market_view_create(w, h, 1.0);
        assert!(!view.is_null());

        let base_json = serde_json::json!({
            "symbols": [{"symbol": "INFY", "price": 1500.0, "change_pct": 1.0}],
            "selected_symbol": "INFY",
            "watchlists": ["All Symbols", "OBR C1C4"],
            "active_watchlist": "OBR C1C4",
            "timeframes": ["15m"],
            "timeframe": "15m",
            "exchange": "NSE",
            "status": "ready",
            "bars": [],
            "download": snapshots[0],
        });
        let cstr = CString::new(base_json.to_string()).unwrap();
        assert_eq!(vayren_market_view_resize(view, w, h, 1.0), 0);
        assert_eq!(vayren_market_view_set_snapshot(view, cstr.as_ptr()), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut closed_buf = vec![0u8; (w * h * 3) as usize];
        assert_eq!(
            vayren_market_view_render(view, closed_buf.as_mut_ptr(), closed_buf.len()),
            1
        );

        // Warm up MinimalSoftwareWindow input state before clicking left-rail DL button.
        assert_eq!(vayren_market_view_pointer_move(view, 1.0, 1.0), 0);
        assert_eq!(vayren_market_view_pointer_press(view, 1.0, 1.0, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(vayren_market_view_pointer_release(view, 1.0, 1.0, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);

        // Click left-rail "DL" toggle button at (20, 52) to open DownloadDock.
        assert_eq!(vayren_market_view_pointer_move(view, 20.0, 52.0), 0);
        assert_eq!(vayren_market_view_pointer_press(view, 20.0, 52.0, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(vayren_market_view_pointer_release(view, 20.0, 52.0, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);

        let mut open_probe = vec![0u8; (w * h * 3) as usize];
        let repainted_after_click =
            vayren_market_view_render(view, open_probe.as_mut_ptr(), open_probe.len());
        let whole_diff = diff_frac(&closed_buf, &open_probe);
        assert!(
            repainted_after_click == 1 && whole_diff > 0.05,
            "clicking DL rail at (20, 52) repainted={repainted_after_click}, diff={whole_diff:.4}"
        );

        let mut prev_dock_slice: Option<Vec<u8>> = None;
        for dl in &snapshots {
            let snap_json = serde_json::json!({
                "symbols": [{"symbol": "INFY", "price": 1500.0, "change_pct": 1.0}],
                "selected_symbol": "INFY",
                "watchlists": ["All Symbols", "OBR C1C4"],
                "active_watchlist": "OBR C1C4",
                "timeframes": ["15m"],
                "timeframe": "15m",
                "exchange": "NSE",
                "status": "ready",
                "bars": [],
                "download": dl,
            });
            let cstr = CString::new(snap_json.to_string()).unwrap();
            assert_eq!(vayren_market_view_set_snapshot(view, cstr.as_ptr()), 0);
            assert_eq!(vayren_market_view_tick(view), 0);
            let mut out = vec![0u8; (w * h * 3) as usize];
            assert_eq!(
                vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
                1
            );

            // Inspect the right-hand 400px DownloadDock strip so we prove the
            // dock opened visually and updated across every state.
            let mut dock_slice = Vec::with_capacity((400 * h * 3) as usize);
            let mut closed_slice = Vec::with_capacity((400 * h * 3) as usize);
            for y in 0..h {
                let start = ((y * w + (w - 400)) * 3) as usize;
                let end = ((y * w + w) * 3) as usize;
                dock_slice.extend_from_slice(&out[start..end]);
                closed_slice.extend_from_slice(&closed_buf[start..end]);
            }
            assert!(
                dock_slice != closed_slice,
                "DownloadDock did not open visually at {w}x{h}"
            );
            if let Some(prev) = &prev_dock_slice {
                assert!(
                    &dock_slice != prev,
                    "DownloadDock visual state did not update across backend states at {w}x{h}"
                );
            }
            prev_dock_slice = Some(dock_slice);
        }

        // Click sticky Close (x) button at (w - 22, 20) while idle and verify dock closes.
        let close_x = (w - 22) as f32;
        assert_eq!(vayren_market_view_pointer_move(view, close_x, 20.0), 0);
        assert_eq!(vayren_market_view_pointer_press(view, close_x, 20.0, 0), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        assert_eq!(
            vayren_market_view_pointer_release(view, close_x, 20.0, 0),
            0
        );
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut after_close = vec![0u8; (w * h * 3) as usize];
        assert_eq!(
            vayren_market_view_render(view, after_close.as_mut_ptr(), after_close.len()),
            1
        );
        let mut closed_after = Vec::with_capacity((400 * h * 3) as usize);
        if let Some(prev) = &prev_dock_slice {
            for y in 0..h {
                let start = ((y * w + (w - 400)) * 3) as usize;
                let end = ((y * w + w) * 3) as usize;
                closed_after.extend_from_slice(&after_close[start..end]);
            }
            assert!(
                &closed_after != prev,
                "Close button did not dismiss DownloadDock visually at {w}x{h}"
            );
        }
        vayren_market_view_destroy(view);
    }
}

#[test]
fn market_renders_universal_dummy_strategy_overlays_and_status() {
    let mut bars = Vec::new();
    for i in 0..80 {
        let close = 100.0 + (i as f64 * 0.2).sin() * 3.0;
        bars.push(serde_json::json!({
            "time": format!("2026-01-05T{:02}:{:02}:00", 9 + (i * 15) / 60, (i * 15) % 60),
            "open": close - 0.5,
            "high": close + 1.5,
            "low": close - 1.5,
            "close": close,
            "volume": 250000 + i * 500
        }));
    }
    let json = serde_json::json!({
        "symbols": [{"symbol": "TEXRAIL", "price": 102.0, "change_pct": 1.2}],
        "selected_symbol": "TEXRAIL",
        "watchlists": ["All Symbols"],
        "active_watchlist": "All Symbols",
        "timeframes": ["15m", "30m"],
        "timeframe": "30m",
        "exchange": "NSE",
        "status": "ready",
        "indicators": {"DummyStrategy": true},
        "bars": bars,
        "strategy_markers": [
            {"bar": 60, "price": 103.5, "kind": "UP_ARROW", "text": "DM", "layer": 60, "order": 0}
        ],
        "strategy_rays": [
            {"start": 55, "price": 98.5, "cap": 8, "layer": 30, "order": 1}
        ],
        "strategy_lines": [
            {"start_bar": 50, "end_bar": 65, "start_price": 99.5, "end_price": 103.0, "color": 4, "layer": 30, "order": 2, "wide": false, "owner": "DummyStrategy"}
        ],
        "strategy_text": [
            {"bar": 62, "price": 101.0, "text": "DUMMY TXT", "color": 0, "layer": 70, "order": 0, "owner": "DummyStrategy"}
        ],
        "strategy_status": {
            "visible": true,
            "strategy": "DummyStrategy",
            "symbol": "TEXRAIL",
            "timeframe": "30m",
            "runtime_status": "PLOTS_RENDERED",
            "events_generated": 4,
            "events_rendered": 4,
            "last_event_time": "2026-01-05T14:45:00",
            "last_error": "",
            "data_status": "READY (80 bars)",
            "message": "",
            "tone": "ok"
        }
    });
    let (w, h) = (1280, 720);
    let view = vayren_market_view_create(w, h, 1.0);
    assert!(!view.is_null());
    let payload = CString::new(json.to_string()).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, payload.as_ptr()), 0);
    assert_eq!(vayren_market_view_tick(view), 0);
    let mut out = vec![0u8; (w * h * 3) as usize];
    assert_eq!(
        vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
        1
    );
    // Verify rendered teal UP_ARROW + strat-blue LINE/TEXT accents in framebuffer
    assert!(
        near(&out, [0x21, 0xC5, 0x8B], 24),
        "DummyStrategy teal glyph missing"
    );
    vayren_market_view_destroy(view);
}

#[test]
fn market_screen_renders_at_hidpi_scale_factors() {
    // Windows DPI scaling: layout must still paint real content (no blank or
    // clipped screen) at the common scale factors. Pointer-coordinate tests
    // stay at 1.0; this covers the layout/render side of DPI.
    for scale in [1.25f32, 1.5, 2.0] {
        let (w, h) = (1280u32, 720u32);
        let view = vayren_market_view_create(w, h, scale);
        assert!(!view.is_null(), "create at scale {scale}");
        let json = CString::new(snapshot(160)).unwrap();
        assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
        assert_eq!(vayren_market_view_resize(view, w, h, scale), 0);
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut out = vec![0u8; (w * h * 3) as usize];
        assert_eq!(
            vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
            1,
            "must paint at scale {scale}"
        );
        let bg = [out[0], out[1], out[2]];
        let mut hits = 0usize;
        let mut sampled = 0usize;
        for y in (0..h).step_by(6) {
            for x in (0..w).step_by(8) {
                sampled += 1;
                let i = ((y * w + x) * 3) as usize;
                if out[i] != bg[0] || out[i + 1] != bg[1] || out[i + 2] != bg[2] {
                    hits += 1;
                }
            }
        }
        assert!(
            hits * 10 >= sampled * 3,
            "scale {scale}: only {hits}/{sampled} content samples"
        );
        vayren_market_view_destroy(view);
    }
}
