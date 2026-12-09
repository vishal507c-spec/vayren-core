//! Crosshair/cursor contract over the real software-rendered Market view
//! (C ABI, host-identical path):
//!
//! 1. ALIGNMENT - the vertical and horizontal crosshair lines are drawn at
//!    exactly the pointer's window pixel (the `+` centre sits on the cursor
//!    tip), at any pointer position.
//! 2. HIDE-ON-LEAVE - moving the pointer off the plot (price axis) or out of
//!    the window clears the crosshair lines and both axis tags: the frame
//!    returns byte-identical to the no-hover frame.

use std::ffi::CString;
use vayren_market_view::*;

const W: u32 = 1280;
const H: u32 = 720;

fn snapshot(bars: usize) -> String {
    let mut rows = String::new();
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
    format!(
        "{{\"symbols\":[{{\"symbol\":\"TEST\",\"price\":112.4,\"change_pct\":2.31}}],\
         \"selected_symbol\":\"TEST\",\"watchlists\":[\"All Stocks\"],\
         \"active_watchlist\":\"All Stocks\",\"timeframes\":[\"15m\",\"1h\",\"1D\"],\
         \"timeframe\":\"15m\",\"exchange\":\"NSE\",\"strategies\":[\"OBR\"],\
         \"status\":\"ready\",\"indicators\":{{}},\
         \"bars\":[{}]}}",
        rows.trim_end_matches(',')
    )
}

struct Frame(Vec<u8>);

impl Frame {
    fn render(view: *mut MarketView) -> Frame {
        assert_eq!(vayren_market_view_tick(view), 0);
        let mut out = vec![0u8; (W * H * 3) as usize];
        assert_eq!(
            vayren_market_view_render(view, out.as_mut_ptr(), out.len()),
            1
        );
        Frame(out)
    }

    fn rgb(&self, x: u32, y: u32) -> (u8, u8, u8) {
        let i = ((y * W + x) * 3) as usize;
        (self.0[i], self.0[i + 1], self.0[i + 2])
    }

    fn changed(&self, other: &Frame) -> Vec<(u32, u32)> {
        let mut out = Vec::new();
        for y in 0..H {
            for x in 0..W {
                if self.rgb(x, y) != other.rgb(x, y) {
                    out.push((x, y));
                }
            }
        }
        out
    }
}

#[test]
fn crosshair_sits_under_the_pointer_and_hides_on_leave() {
    let view = vayren_market_view_create(W, H, 1.0);
    assert!(!view.is_null());
    let json = CString::new(snapshot(400)).unwrap();
    assert_eq!(vayren_market_view_set_snapshot(view, json.as_ptr()), 0);

    // Neutral off-plot parking spot (price axis, away from the bottom-right
    // scale toggle so its hover highlight cannot pollute the base frame).
    assert_eq!(
        vayren_market_view_pointer_move(view, (W - 10) as f32, 300.0),
        0
    );
    let base = Frame::render(view);

    for (px, py) in [(640.0f32, 300.0f32), (900.0, 520.0)] {
        assert_eq!(vayren_market_view_pointer_move(view, px, py), 0);
        let hovered = Frame::render(view);
        let changed = hovered.changed(&base);
        assert!(
            changed.len() > 1000,
            "crosshair must be drawn at ({px},{py}) (changed {} px)",
            changed.len()
        );
        // The lines own by far the most changed pixels in their column/row.
        let mut col_hits = vec![0usize; W as usize];
        let mut row_hits = vec![0usize; H as usize];
        for (x, y) in &changed {
            col_hits[*x as usize] += 1;
            row_hits[*y as usize] += 1;
        }
        let col = (0..W).max_by_key(|x| col_hits[*x as usize]).unwrap();
        let row = (0..H).max_by_key(|y| row_hits[*y as usize]).unwrap();
        assert!(
            (col as i32 - px as i32).abs() <= 1,
            "vertical line at {col} must sit on the pointer x {px}"
        );
        assert!(
            (row as i32 - py as i32).abs() <= 1,
            "horizontal line at {row} must sit on the pointer y {py}"
        );
    }

    // Leave the plot in-window (onto the price axis): everything clears.
    assert_eq!(
        vayren_market_view_pointer_move(view, (W - 10) as f32, 300.0),
        0
    );
    let on_axis = Frame::render(view);
    assert_eq!(
        on_axis.changed(&base).len(),
        0,
        "crosshair must vanish when the pointer leaves the plot"
    );

    // Leave the window entirely: everything clears.
    assert_eq!(vayren_market_view_pointer_move(view, 640.0, 300.0), 0);
    let _ = Frame::render(view);
    assert_eq!(vayren_market_view_pointer_leave(view), 0);
    let left = Frame::render(view);
    assert_eq!(
        left.changed(&base).len(),
        0,
        "crosshair must vanish when the pointer leaves the window"
    );

    vayren_market_view_destroy(view);
}
