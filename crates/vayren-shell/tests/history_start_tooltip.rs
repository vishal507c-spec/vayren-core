//! Real Slint pixel + pointer hover test for the Start of History badge tooltip.

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, PremultipliedRgbaColor, RepaintBufferType, TargetPixel,
};
use slint::platform::{Platform, PlatformError, WindowAdapter, WindowEvent};
use slint::ComponentHandle;
use std::rc::Rc;
use vayren_domain::market;
use vayren_shell::{AppWindow, ShellScreen};

#[derive(Copy, Clone, Default, PartialEq, Eq)]
struct Rgb {
    r: u8,
    g: u8,
    b: u8,
}

impl TargetPixel for Rgb {
    fn blend(&mut self, c: PremultipliedRgbaColor) {
        let a = (u8::MAX - c.alpha) as u16;
        self.r = (self.r as u16 * a / 255) as u8 + c.red;
        self.g = (self.g as u16 * a / 255) as u8 + c.green;
        self.b = (self.b as u16 * a / 255) as u8 + c.blue;
    }
    fn from_rgb(r: u8, g: u8, b: u8) -> Self {
        Self { r, g, b }
    }
    fn background() -> Self {
        Self::from_rgb(0, 0, 0)
    }
}

struct SwPlatform(Rc<MinimalSoftwareWindow>);

impl Platform for SwPlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, PlatformError> {
        Ok(self.0.clone())
    }
}

fn save_bmp(path: &std::path::Path, pixels: &[Rgb], w: u32, h: u32) {
    let stride = ((w * 3 + 3) / 4) * 4;
    let mut data = vec![0u8; (stride * h) as usize];
    for y in 0..h {
        for x in 0..w {
            let p = pixels[(y * w + x) as usize];
            let o = ((h - 1 - y) * stride + x * 3) as usize;
            data[o] = p.b;
            data[o + 1] = p.g;
            data[o + 2] = p.r;
        }
    }
    let mut hdr = vec![0u8; 54];
    let fsize = 54 + data.len() as u32;
    hdr[0] = b'B';
    hdr[1] = b'M';
    hdr[2..6].copy_from_slice(&fsize.to_le_bytes());
    hdr[10] = 54;
    hdr[14] = 40;
    hdr[18..22].copy_from_slice(&w.to_le_bytes());
    hdr[22..26].copy_from_slice(&h.to_le_bytes());
    hdr[26] = 1;
    hdr[28] = 24;
    let mut f = std::fs::File::create(path).unwrap();
    use std::io::Write;
    f.write_all(&hdr).unwrap();
    f.write_all(&data).unwrap();
}

fn render(win: &MinimalSoftwareWindow, ui: &AppWindow, w: u32, h: u32) -> Vec<Rgb> {
    ui.window().request_redraw();
    slint::platform::update_timers_and_animations();
    let mut buf = vec![Rgb::default(); (w * h) as usize];
    win.draw_if_needed(|r| {
        r.render(&mut buf, w as usize);
    });
    buf
}

fn find_flag_center(buf: &[Rgb], w: u32, h: u32) -> Option<(u32, u32)> {
    let mut sx = 0u64;
    let mut sy = 0u64;
    let mut n = 0u64;
    // Flag badge sits near the bottom of the candle plot (up to ~97% height when volume is collapsed).
    for y in (h * 45 / 100)..(h * 98 / 100) {
        for x in (w * 28 / 100)..(w * 90 / 100) {
            let p = buf[(y * w + x) as usize];
            if (20..=50).contains(&p.r)
                && (145..=190).contains(&p.g)
                && (135..=175).contains(&p.b)
                && (p.g as i16 - p.b as i16).abs() <= 20
            {
                sx += x as u64;
                sy += y as u64;
                n += 1;
            }
        }
    }
    if n < 30 {
        None
    } else {
        Some(((sx / n) as u32, (sy / n) as u32))
    }
}

fn count_diff_pixels(a: &[Rgb], b: &[Rgb], x0: u32, y0: u32, x1: u32, y1: u32, w: u32) -> usize {
    let mut diffs = 0usize;
    for y in y0..y1 {
        for x in x0..x1 {
            let i = (y * w + x) as usize;
            let pa = a[i];
            let pb = b[i];
            if pa.r.abs_diff(pb.r) > 25 || pa.g.abs_diff(pb.g) > 25 || pa.b.abs_diff(pb.b) > 25 {
                diffs += 1;
            }
        }
    }
    diffs
}

#[test]
fn history_start_flag_tooltip_shows_on_hover_and_hides_on_leave() {
    let w = 1440u32;
    let h = 900u32;
    let window = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    let _ = slint::platform::set_platform(Box::new(SwPlatform(window.clone())));
    window.set_size(slint::LogicalSize::new(w as f32, h as f32));

    let mut bars = Vec::with_capacity(120);
    for i in 0..120 {
        let base = 600.0 + (i as f64) * 0.8;
        bars.push(market::MarketBar {
            time: format!("2022-11-{:02} 09:15:00", 22 + (i / 16).min(8)),
            open: base,
            high: base + 12.0,
            low: base - 8.0,
            close: base + 4.0,
            volume: 10_000.0 + i as f64 * 100.0,
        });
    }
    let mut state = market::MarketState::default();
    state.set_plot_width(1080.0);
    state.set_bars("KAYNES", "4h", "NSE", bars);
    state.history_start_verified = true;
    state.bars_has_older = false;
    state.history_start_time = "2022-11-22 09:15:00".to_string();
    state.follow_latest = false;
    state.count = 120;
    state.zoom_count_f64 = 120.0;
    state.first = -60.0; // centered near middle of chart

    let ui = AppWindow::new().unwrap();
    vayren_shell::shell::select(&ui, ShellScreen::Chart);
    vayren_shell::shell::apply_market(&ui, &state);

    // 1) Initial frame without hover
    let idle = render(&window, &ui, w, h);
    eprintln!(
        "FLAG_PROPS visible={} x={} y={} label='{}'",
        ui.get_market_history_start_visible(),
        ui.get_market_history_start_x(),
        ui.get_market_history_start_y(),
        ui.get_market_history_start_label()
    );
    if let Ok(dir) = std::env::var("VAYREN_SAVE_TOOLTIP_SHOTS") {
        let p = std::path::PathBuf::from(&dir);
        let _ = std::fs::create_dir_all(&p);
        save_bmp(&p.join("slint_flag_no_hover.bmp"), &idle, w, h);
    }
    let (fx, fy) = find_flag_center(&idle, w, h).unwrap_or_else(|| {
        // Fallback: compute exact logical center from flag property when anti-aliasing dims teal.
        let mut best: Vec<(u32, u32)> = Vec::new();
        for y in (h * 40 / 100)..(h * 90 / 100) {
            for x in (w * 25 / 100)..(w * 92 / 100) {
                let p = idle[(y * w + x) as usize];
                if p.r < 60 && p.g > 110 && p.b > 100 && (p.g as i16 - p.b as i16).abs() <= 22 {
                    best.push((x, y));
                }
            }
        }
        eprintln!("FLAG_TEAL_FALLBACK_COUNT={}", best.len());
        assert!(!best.is_empty(), "teal Start of History flag must render");
        let sx: u64 = best.iter().map(|t| t.0 as u64).sum();
        let sy: u64 = best.iter().map(|t| t.1 as u64).sum();
        (
            (sx / best.len() as u64) as u32,
            (sy / best.len() as u64) as u32,
        )
    });
    eprintln!("FLAG_CENTER=({fx},{fy})");

    // 2) Move pointer directly onto the teal flag badge
    window.dispatch_event(WindowEvent::PointerMoved {
        position: slint::LogicalPosition::new(fx as f32, fy as f32),
    });
    let hovered = render(&window, &ui, w, h);

    // 3) Move pointer far away from the flag badge
    window.dispatch_event(WindowEvent::PointerMoved {
        position: slint::LogicalPosition::new(fx as f32 + 260.0, fy as f32 - 220.0),
    });
    let left = render(&window, &ui, w, h);

    if let Ok(dir) = std::env::var("VAYREN_SAVE_TOOLTIP_SHOTS") {
        let p = std::path::PathBuf::from(dir);
        let _ = std::fs::create_dir_all(&p);
        save_bmp(&p.join("slint_flag_no_hover.bmp"), &idle, w, h);
        save_bmp(&p.join("slint_flag_with_tooltip.bmp"), &hovered, w, h);
        save_bmp(&p.join("slint_flag_after_leave.bmp"), &left, w, h);
    }

    // Tooltip box renders right next to flag (~178x44px) and must change > 200 pixels.
    let tip_x0 = (fx + 18).min(w - 1);
    let tip_x1 = (fx + 220).min(w);
    let tip_y0 = fy.saturating_sub(30);
    let tip_y1 = (fy + 40).min(h);
    let hover_diff = count_diff_pixels(&idle, &hovered, tip_x0, tip_y0, tip_x1, tip_y1, w);
    let leave_diff = count_diff_pixels(&idle, &left, tip_x0, tip_y0, tip_x1, tip_y1, w);
    assert!(
        hover_diff > 250,
        "expected visible hover tooltip right of flag ({fx},{fy}), got diff={hover_diff}px (leave_diff={leave_diff}px)"
    );
    assert!(
        leave_diff < hover_diff / 4,
        "expected tooltip to hide on leave: hover_diff={hover_diff} leave_diff={leave_diff}"
    );
}
