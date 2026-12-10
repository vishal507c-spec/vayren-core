//! Watchlist keyboard navigation over the real C ABI (host-identical path),
//! exercised end-to-end in ONE test on one thread (offscreen windows share
//! no focus state safely across parallel tests):
//!
//! 1. Up/Down arrows step the selected symbol through the visible list,
//!    clamped at both ends, through the same flow as a mouse click.
//! 2. Arrows never fire while the watchlist search input owns focus.
//! 3. The list auto-scrolls so the selected row stays in view.
//!
//! Arrow key texts are Slint's private-use codes: Up = U+F700, Down = U+F701.

use std::ffi::CString;
use vayren_market_view::*;

const W: u32 = 1280;
const H: u32 = 720;
const KEY_UP: &str = "\u{F700}";
const KEY_DOWN: &str = "\u{F701}";

fn snapshot(symbols: &[String], selected: &str) -> String {
    let mut syms = String::new();
    for s in symbols {
        syms.push_str(&format!(
            "{{\"symbol\":\"{s}\",\"price\":100.0,\"change_pct\":0.5}},"
        ));
    }
    let mut rows = String::new();
    for i in 0..60 {
        let close = 100.0 + (i as f64 * 0.3).sin() * 2.0;
        rows.push_str(&format!(
            "{{\"time\":\"2024-01-02T09:{:02}:00\",\"open\":{:.2},\"high\":{:.2},\
             \"low\":{:.2},\"close\":{:.2},\"volume\":500000}},",
            i % 60,
            close - 1.0,
            close + 2.0,
            close - 2.0,
            close
        ));
    }
    format!(
        "{{\"symbols\":[{}],\"selected_symbol\":\"{selected}\",\
         \"watchlists\":[\"All Stocks\"],\"active_watchlist\":\"All Stocks\",\
         \"timeframes\":[\"15m\"],\"timeframe\":\"15m\",\"exchange\":\"NSE\",\
         \"status\":\"ready\",\"indicators\":{{}},\"bars\":[{}]}}",
        syms.trim_end_matches(','),
        rows.trim_end_matches(',')
    )
}

fn tick(view: *mut MarketView) {
    assert_eq!(vayren_market_view_tick(view), 0);
}

fn render(view: *mut MarketView) -> Vec<u8> {
    tick(view);
    let mut out = vec![0u8; (W * H * 3) as usize];
    let mut rc = vayren_market_view_render(view, out.as_mut_ptr(), out.len());
    if rc == 0 {
        // The tick already presented the dirty frame; nudge the pointer
        // over the chart to force a fresh paint for this capture.
        assert_eq!(vayren_market_view_pointer_move(view, 800.0, 400.0), 0);
        tick(view);
        rc = vayren_market_view_render(view, out.as_mut_ptr(), out.len());
    }
    assert_eq!(rc, 1);
    out
}

fn click(view: *mut MarketView, x: f32, y: f32) {
    assert_eq!(vayren_market_view_pointer_move(view, x, y), 0);
    assert_eq!(vayren_market_view_pointer_press(view, x, y, 0), 0);
    tick(view);
    assert_eq!(vayren_market_view_pointer_release(view, x, y, 0), 0);
    tick(view);
}

fn key(view: *mut MarketView, text: &str) {
    let c = CString::new(text).unwrap();
    assert_eq!(vayren_market_view_key(view, c.as_ptr(), 1), 0);
    tick(view);
}

fn drain(view: *mut MarketView) -> Vec<String> {
    let mut out = Vec::new();
    loop {
        let mut buf = [0u8; 256];
        let n = vayren_market_view_next_action(view, buf.as_mut_ptr(), buf.len());
        if n <= 0 {
            break;
        }
        out.push(String::from_utf8_lossy(&buf[..n as usize]).into_owned());
    }
    out
}

/// Y centre of the FIRST selected-row background (`#18212C`) band inside
/// the watchlist panel, if any row matches.
fn selected_row_y(frame: &[u8]) -> Option<u32> {
    let mut ys: Vec<u32> = Vec::new();
    for y in 90..700 {
        let mut count = 0u32;
        for x in 45..320u32 {
            let i = ((y * W + x) * 3) as usize;
            let (r, g, b) = (frame[i] as i32, frame[i + 1] as i32, frame[i + 2] as i32);
            if (r - 24).abs() <= 10 && (g - 33).abs() <= 10 && (b - 44).abs() <= 10 {
                count += 1;
            }
        }
        if count >= 200 {
            ys.push(y);
        }
    }
    let mut bands: Vec<(u32, u32)> = Vec::new();
    for &y in &ys {
        match bands.last_mut() {
            Some((_, end)) if y <= *end + 2 => *end = y,
            _ => bands.push((y, y)),
        }
    }
    // Row separators share the row palette within tolerance but are 1 px
    // high; the selected row band is a full row (clipped at the viewport
    // edge). Keep the first TALL band only.
    bands
        .into_iter()
        .find(|(top, end)| end - top >= 5)
        .map(|(top, end)| (top + end) / 2)
}

fn setup(symbols: &[String], selected: &str) -> *mut MarketView {
    let view = vayren_market_view_create(W, H, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot(symbols, selected)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);
    tick(view);
    let _ = render(view);
    // Offscreen windows start unfocused: the very first pointer press is
    // consumed by window activation and resets item focus (Slint forwards
    // focus back to the nav scope). Activate once here so later clicks
    // behave like a real, already-focused app window.
    click(view, 800.0, 400.0);
    let _ = drain(view);
    view
}

#[test]
fn watchlist_keyboard_navigation_end_to_end() {
    // Phase 1: stepping, rapid taps, and end clamping.
    let symbols: Vec<String> = (0..6).map(|i| format!("SYM{i:02}")).collect();
    let view = setup(&symbols, "SYM02");
    // Chart click focuses the nav scope (no watchlist click needed).
    click(view, 800.0, 400.0);
    assert!(drain(view).is_empty());

    key(view, KEY_DOWN);
    assert_eq!(drain(view), vec!["symbol:next".to_string()]);
    key(view, KEY_DOWN);
    assert_eq!(drain(view), vec!["symbol:next".to_string()]);
    key(view, KEY_UP);
    assert_eq!(drain(view), vec!["symbol:prev".to_string()]);

    // Rapid taps: from SYM03, three Downs reach the last symbol — the
    // third tap clamps (no-op), so exactly two steps are queued.
    for _ in 0..3 {
        key(view, KEY_DOWN);
    }
    assert_eq!(
        drain(view),
        vec!["symbol:next".to_string(), "symbol:next".to_string()]
    );
    key(view, KEY_DOWN);
    assert!(drain(view).is_empty(), "Down at last row must be a no-op");

    // Ten Ups from the last row: five effective steps, then clamp.
    for _ in 0..10 {
        key(view, KEY_UP);
    }
    let ups = drain(view);
    assert_eq!(ups.len(), 5, "expected 5 effective Ups, got {ups:?}");
    assert!(ups.iter().all(|a| a == "symbol:prev"));
    key(view, KEY_UP);
    assert!(drain(view).is_empty(), "Up at first row must be a no-op");
    vayren_market_view_destroy(view);

    // Phase 2: arrows never steal focus from the watchlist search input.
    let symbols: Vec<String> = ["BBB", "BBC", "BBD", "CCC"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    let view = setup(&symbols, "BBB");
    // Click into the watchlist search field (centre of the box) and type.
    click(view, 140.0, 52.0);
    key(view, "B");
    let _ = drain(view);
    key(view, KEY_DOWN);
    let actions = drain(view);
    assert!(
        !actions.iter().any(|a| a == "symbol:next"),
        "Down while search owns focus must not switch symbols, got {actions:?}"
    );
    // Clicking the chart returns focus to the nav scope; arrows work again.
    click(view, 800.0, 400.0);
    let _ = drain(view);
    key(view, KEY_DOWN);
    let actions = drain(view);
    assert!(
        actions.iter().any(|a| a == "symbol:next"),
        "Down after chart click must step to the next symbol, got {actions:?}"
    );
    vayren_market_view_destroy(view);

    // Phase 3: the watchlist auto-scrolls to keep the selection visible.
    let symbols: Vec<String> = (0..30).map(|i| format!("SYM{i:02}")).collect();
    let view = setup(&symbols, "SYM00");
    let before = render(view);
    let y0 = selected_row_y(&before).expect("selected row must paint initially");
    assert!(y0 < 340, "first row starts near the top, got y={y0}");

    click(view, 800.0, 400.0);
    let _ = drain(view);
    for _ in 0..20 {
        key(view, KEY_DOWN);
    }
    let after = render(view);
    let y1 = selected_row_y(&after).expect("selected row must stay visible after scrolling");
    assert!(
        y1 > 480,
        "selected row must be scrolled into the lower viewport, got y={y1}"
    );
    assert_eq!(drain(view).len(), 20, "20 effective Downs expected");
    vayren_market_view_destroy(view);
}
