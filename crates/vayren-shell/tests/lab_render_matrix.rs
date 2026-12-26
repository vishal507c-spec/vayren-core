//! Strategy Lab 4x4 render matrix (software renderer): 1280x720, 1536x864,
//! 1920x1080, 1097x617 x Overview/Stocks/Trades/Analytics. Saves one PNG
//! per case plus metrics.json under CARGO_TARGET_TMPDIR/lab-matrix.

use std::collections::HashSet;
use std::rc::Rc;
use std::time::Duration;

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, RepaintBufferType, SoftwareRenderer,
};
use slint::platform::{Platform, PlatformError, WindowAdapter};
use slint::{ComponentHandle, PhysicalSize, Rgb8Pixel, SharedPixelBuffer};
use vayren_shell::{shell, ShellScreen};

struct MiniPlatform {
    window: Rc<MinimalSoftwareWindow>,
}

impl Platform for MiniPlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, PlatformError> {
        Ok(self.window.clone())
    }
    fn duration_since_start(&self) -> Duration {
        static START: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();
        START.get_or_init(std::time::Instant::now).elapsed()
    }
}

fn render(
    ui: &vayren_shell::AppWindow,
    win: &Rc<MinimalSoftwareWindow>,
    width: u32,
    height: u32,
) -> SharedPixelBuffer<Rgb8Pixel> {
    win.set_size(PhysicalSize::new(width, height));
    ui.window().request_redraw();
    let mut buffer = SharedPixelBuffer::<Rgb8Pixel>::new(width, height);
    let slice = buffer.make_mut_slice();
    win.draw_if_needed(|renderer: &SoftwareRenderer| {
        renderer.render(slice, width as usize);
    });
    buffer
}

fn crc32(data: &[u8]) -> u32 {
    let mut crc: u32 = 0xFFFF_FFFF;
    for &b in data {
        crc ^= b as u32;
        for _ in 0..8 {
            crc = (crc >> 1) ^ (0xEDB8_8320 & (0u32.wrapping_sub(crc & 1)));
        }
    }
    crc ^ 0xFFFF_FFFF
}

fn png_chunk(out: &mut Vec<u8>, kind: &[u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    let start = out.len();
    out.extend_from_slice(kind);
    out.extend_from_slice(data);
    let crc = crc32(&out[start..]);
    out.extend_from_slice(&crc.to_be_bytes());
}

/// Minimal valid PNG encoder (stored zlib blocks, no compression) so the
/// matrix evidence is a real PNG without adding an image dependency.
fn save_png(dir: &std::path::Path, name: &str, buffer: &SharedPixelBuffer<Rgb8Pixel>) {
    let size = buffer.size();
    let (w, h) = (size.width as usize, size.height as usize);
    // Scanlines: filter byte 0 + RGB triplets.
    let mut raw = Vec::with_capacity(h * (1 + w * 3));
    for y in 0..h {
        raw.push(0u8);
        for x in 0..w {
            let p = &buffer.as_slice()[y * w + x];
            raw.extend_from_slice(&[p.r, p.g, p.b]);
        }
    }
    // zlib stream: 0x78 0x01 header, stored blocks, Adler-32 (big-endian).
    let mut zlib = Vec::with_capacity(raw.len() + 64);
    zlib.extend_from_slice(&[0x78, 0x01]);
    let mut off = 0usize;
    loop {
        let take = (raw.len() - off).min(65_535);
        let last = off + take >= raw.len();
        zlib.push(if last { 0x01 } else { 0x00 });
        let len = take as u16;
        zlib.extend_from_slice(&len.to_le_bytes());
        zlib.extend_from_slice(&(!len).to_le_bytes());
        zlib.extend_from_slice(&raw[off..off + take]);
        off += take;
        if last {
            break;
        }
    }
    let mut a: u32 = 1;
    let mut b: u32 = 0;
    for &byte in &raw {
        a = (a + byte as u32) % 65_521;
        b = (b + a) % 65_521;
    }
    zlib.extend_from_slice(&((b << 16) | a).to_be_bytes());

    let mut png = Vec::with_capacity(zlib.len() + 64);
    png.extend_from_slice(&[137, 80, 78, 71, 13, 10, 26, 10]);
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&(size.width).to_be_bytes());
    ihdr.extend_from_slice(&(size.height).to_be_bytes());
    ihdr.extend_from_slice(&[8, 2, 0, 0, 0]); // 8-bit RGB, deflate, no interlace
    png_chunk(&mut png, b"IHDR", &ihdr);
    png_chunk(&mut png, b"IDAT", &zlib);
    png_chunk(&mut png, b"IEND", &[]);
    assert_eq!(
        &png[..8],
        &[137, 80, 78, 71, 13, 10, 26, 10],
        "PNG signature"
    );
    std::fs::write(dir.join(format!("{name}.png")), png).unwrap();
}

fn px(buffer: &SharedPixelBuffer<Rgb8Pixel>, x: u32, y: u32) -> [u8; 3] {
    let p = &buffer.as_slice()[y as usize * buffer.size().width as usize + x as usize];
    [p.r, p.g, p.b]
}

fn elevated_count(
    buffer: &SharedPixelBuffer<Rgb8Pixel>,
    x0: u32,
    x1: u32,
    y0: u32,
    y1: u32,
) -> usize {
    let mut n = 0;
    for y in y0..y1 {
        for x in (x0..x1).step_by(3) {
            let p = px(buffer, x, y);
            if p[0].abs_diff(21) <= 4 && p[1].abs_diff(29) <= 4 && p[2].abs_diff(40) <= 4 {
                n += 1;
            }
        }
    }
    n
}

fn run_green_count(buffer: &SharedPixelBuffer<Rgb8Pixel>, _w: u32) -> usize {
    // The RUN button sits at the right end of the command-bar row, but its
    // exact x depends on which optional cells are present (capital label,
    // hints, split toggle states). Scan the whole command-bar row band and
    // require a solid green fill block rather than a fixed x window.
    let mut n = 0;
    for y in 54..92 {
        for x in 0..buffer.size().width {
            let p = px(buffer, x, y);
            if p[1] > 170 && p[0] < 110 && p[2] < 170 {
                n += 1;
            }
        }
    }
    if n == 0 {
        // Diagnostics for a miss: dump the most common colours in the band so
        // the failure names what was actually painted instead of just "0px".
        let mut seen: std::collections::HashMap<[u8; 3], usize> = Default::default();
        for y in 54..92 {
            for x in 0..buffer.size().width {
                *seen.entry(px(buffer, x, y)).or_default() += 1;
            }
        }
        let mut top: Vec<_> = seen.into_iter().collect();
        top.sort_by(|a, b| b.1.cmp(&a.1));
        top.truncate(5);
        eprintln!("RUN-band colours: {top:?}");
    }
    n
}

fn distinct_colors(buffer: &SharedPixelBuffer<Rgb8Pixel>) -> usize {
    let mut set = HashSet::new();
    for p in buffer.as_slice().iter().step_by(37) {
        set.insert((p.r, p.g, p.b));
    }
    set.len()
}

fn configured() -> vayren_shell::lab::LabState {
    use vayren_domain::lab::{CoverageMeasurement, RankRow, StockMetrics, Tone, UnitMetrics};

    let mut state = shell::visual_fixture("complete");
    state.cfg_capital = "10000".into();
    state.mode = vayren_domain::lab::LabMode::Short;
    state.timeframes = vec![
        "15m".into(),
        "30m".into(),
        "45m".into(),
        "1h".into(),
        "1D".into(),
    ];
    state.timeframe_index = 1;
    let demo_rows: [(&str, f64, i32, i32, f64, f64, f64, i32, i32, i32); 10] = [
        ("MOIL", 38.32, 373, 301, 1.52, 0.08, 14.20, 0, 7, 2613),
        ("VIKRAN", 28.20, 48, 36, 1.45, 0.14, 8.15, 1, 4, 1480),
        ("NETWEB", 24.50, 146, 124, 1.37, 0.07, 12.40, 0, 6, 1120),
        ("TEXRAIL", 18.40, 419, 401, 1.29, 0.04, 18.90, 2, 9, 2613),
        ("ZEEL", 14.20, 373, 339, 1.35, 0.05, 21.40, 1, 8, 2613),
        ("IFCI", 11.10, 459, 489, 1.15, 0.02, 24.80, 0, 11, 2613),
        ("NOCIL", 9.80, 432, 363, 1.31, 0.03, 16.50, 1, 8, 2613),
        ("LXCHEM", 6.40, 233, 200, 1.19, 0.02, 15.10, 0, 9, 1840),
        ("DCW", 3.20, 38, 33, 1.06, 0.01, 19.60, 2, 10, 2613),
        ("SAGILITY", 1.40, 74, 78, 1.06, 0.01, 9.80, 3, 12, 680),
    ];
    let syms: Vec<String> = demo_rows.iter().map(|r| r.0.to_string()).collect();
    state.universe_symbols = syms.clone();
    state.universe_selected = syms;
    state.cfg_universe_csv = state.universe_selected.join(",");
    state.cfg_universe_count = state.universe_selected.len();
    state.cfg_dates_start = "2016-06-09".into();
    state.cfg_dates_end = "2026-12-24".into();
    state.apply_coverage(CoverageMeasurement {
        symbols_total: 10,
        symbols_covering: 10,
        symbols_probed: 10,
        bars_present: 32_846,
        gaps: 0,
        start_days: 16_961,
        end_days: 20_811,
        tf_secs: 1800,
        sampled: false,
        anchor: "MOIL".into(),
        resolution_errors: 0,
        read_errors: 0,
    });
    if let Some(res) = state.results.as_mut() {
        res.ranking.clear();
        res.stock_metrics.clear();
        for (i, &(sym, net_pct, w, l, pf, exp_r, dd_pct, curr_ls, max_ls, days)) in
            demo_rows.iter().enumerate()
        {
            let trades = w + l;
            let win_rate = (w as f64 / trades as f64) * 100.0;
            let curve_pct: Vec<f64> = (0..28)
                .map(|k| {
                    let t = k as f64 / 27.0;
                    let wobble = ((k as f64) * 0.85).sin() * 2.1 - ((k as f64) * 0.35).cos() * 0.9;
                    (net_pct * t + wobble * t * (1.0 - 0.15 * t)).max(-2.0)
                })
                .collect();
            let curve_pts: Vec<f64> = curve_pct.iter().map(|v| v * 12.9).collect();
            let curve_r: Vec<f64> = curve_pct.iter().map(|v| v * 0.55).collect();
            res.ranking.push(RankRow {
                rank: (i + 1).to_string(),
                symbol: sym.into(),
                pnl: format!("{net_pct:+.2}%"),
                ret: format!("{net_pct:+.2}%"),
                trades: trades.to_string(),
                win: format!("{win_rate:.1}%"),
                pf: format!("{pf:.2}"),
                dd: format!("-{dd_pct:.2}%"),
                sharpe: "1.32".into(),
                pnl_tone: Tone::Positive,
                pf_tone: Tone::Positive,
                unranked: false,
                sort: [
                    net_pct,
                    trades as f64,
                    win_rate,
                    pf,
                    exp_r,
                    dd_pct,
                    max_ls as f64,
                ],
            });
            res.stock_metrics.insert(
                sym.into(),
                StockMetrics {
                    direction: "SELL".into(),
                    wins: w,
                    losses: l,
                    total_trades: trades,
                    win_rate: Some(win_rate),
                    curr_ls,
                    max_ls,
                    active_days: (days as f64 * 0.45) as i32,
                    no_trade_days: (days as f64 * 0.11) as i32,
                    total_tested_days: days,
                    sharpe_ratio: Some(1.32),
                    has_r: true,
                    pct: UnitMetrics {
                        net: Some(net_pct),
                        gross_profit: 148.08,
                        gross_loss: -116.86,
                        profit_factor: Some(pf),
                        exp_per_trade: Some(net_pct / trades as f64),
                        max_dd: Some(dd_pct),
                        equity: curve_pct,
                    },
                    pts: UnitMetrics {
                        net: Some(net_pct * 12.9),
                        gross_profit: 961.66,
                        gross_loss: -465.02,
                        profit_factor: Some(pf),
                        exp_per_trade: Some((net_pct * 12.9) / trades as f64),
                        max_dd: Some(dd_pct * 2.4),
                        equity: curve_pts,
                    },
                    r: UnitMetrics {
                        net: Some(exp_r * trades as f64),
                        gross_profit: 62.4,
                        gross_loss: -41.0,
                        profit_factor: Some(pf),
                        exp_per_trade: Some(exp_r),
                        max_dd: Some(dd_pct * 0.35),
                        equity: curve_r,
                    },
                },
            );
        }
    }
    state.rankby_current = 0;
    state.rank_desc = true;
    state.rebuild_rank_view();
    state.interaction_rank_picked("MOIL");
    state
}

#[test]
fn lab_render_matrix_16_cases() {
    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }))
    .expect("software platform installs once per test binary");
    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());
    shell::apply_lab(&ui, &configured());
    shell::select(&ui, ShellScreen::Lab);

    let dir = std::path::PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("lab-matrix");
    std::fs::create_dir_all(&dir).unwrap();

    let sizes: [(u32, u32); 4] = [(1280, 720), (1536, 864), (1920, 1080), (1097, 617)];
    let views = ["overview", "stocks", "trades", "analytics"];
    let mut rows: Vec<String> = Vec::new();

    for (w, h) in sizes {
        for (view_idx, view) in views.iter().enumerate() {
            ui.set_lab_ws_tab(view_idx as i32);
            let _ = render(&ui, &win, w, h);
            let frame = render(&ui, &win, w, h);
            let name = format!("{view}_{w}x{h}");
            save_png(&dir, &name, &frame);

            let colors = distinct_colors(&frame);
            // Left sidebar is hidden by default across every view and width
            // until explicitly toggled via `|||` or Ctrl+B.
            let sidebar_expected = false;
            let edge = px(&frame, 6, 320);
            let sidebar_found =
                edge[0].abs_diff(15) <= 4 && edge[1].abs_diff(21) <= 4 && edge[2].abs_diff(29) <= 4;
            let elevated = elevated_count(&frame, 8, 150, 300, 380);
            let green = run_green_count(&frame, w);
            assert_eq!(frame.size().width, w, "{name}: width");
            assert_eq!(frame.size().height, h, "{name}: height");
            assert!(colors > 40, "{name}: frame looks blank ({colors} colors)");
            assert_eq!(
                sidebar_found, sidebar_expected,
                "{name}: computed sidebar rule (elevated={elevated})"
            );
            assert!(
                green > 100,
                "{name}: RUN button green not found ({green}px)"
            );

            rows.push(format!(
                "{{\"view\":\"{view}\",\"width\":{w},\"height\":{h},\"scale\":\"software-1.0\",\"colors\":{colors},\"sidebar_visible\":{sidebar_found},\"run_green_px\":{green},\"png\":\"{name}.png\"}}"
            ));
            eprintln!("MATRIX {name} colors={colors} sidebar={sidebar_found} green={green}");
        }
    }
    std::fs::write(
        dir.join("metrics.json"),
        format!("[\n{}\n]", rows.join(",\n")),
    )
    .unwrap();
    eprintln!("MATRIX evidence dir: {}", dir.display());
}

#[test]
fn lab_selector_and_calendar_visuals() {
    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    let _ = slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }));
    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());
    let mut state = configured();
    state.sym_open = true;
    state.universe_symbols = vec![
        "RELIANCE".into(),
        "TCS".into(),
        "INFY".into(),
        "SBIN".into(),
    ];
    state.universe_selected = vec![
        "RELIANCE".into(),
        "TCS".into(),
        "INFY".into(),
        "SBIN".into(),
    ];
    state.sym_draft = state.universe_selected.clone();
    if let Some(first) = state.strategies.first_mut() {
        first.stocks = vec!["RELIANCE".into(), "TCS".into()];
        first.stock_source = "registered".into();
    }
    shell::apply_lab(&ui, &state);
    shell::select(&ui, ShellScreen::Lab);
    let dir = std::path::PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("lab-matrix");
    std::fs::create_dir_all(&dir).unwrap();
    let _ = render(&ui, &win, 1536, 864);
    let frame = render(&ui, &win, 1536, 864);
    save_png(&dir, "selector_1536x864", &frame);
    eprintln!("SELECTOR shot saved");

    // Strategy Stocks mode: reopened with a loaded source strategy → table
    // is scoped to that strategy's 2 stocks, source label + Apply 2 Stocks.
    let src_name = state.strategies[0].name.clone();
    state.sym_open = false;
    shell::apply_lab(&ui, &state);
    state.sym_open = true;
    state.sym_source_name = Some(src_name);
    state.sym_draft = state.strategies[0].stocks.clone();
    shell::apply_lab(&ui, &state);
    let _ = render(&ui, &win, 1536, 864);
    let frame = render(&ui, &win, 1536, 864);
    save_png(&dir, "selector_strategy_1536x864", &frame);
    eprintln!("SELECTOR strategy shot saved");

    // Date-range picker with staggered union (2016–2026) vs common (2022–2026)
    // bounds: open once at 1280x720, assert it actually appeared, and capture
    // across all three DPI widths.
    state.sym_open = false;
    state.cfg_dates_start = "2016-06-10".into();
    state.cfg_dates_end = "2026-12-24".into();
    vayren_shell::lab::apply_date_bounds(
        &mut state,
        &serde_json::json!({
            "union_start_date": "2016-06-10",
            "union_end_date": "2026-12-24",
            "common_start_date": "2022-11-22",
            "common_end_date": "2026-12-24",
            "limiting_start_symbol": "KAYNES",
            "has_common_overlap": true,
            "has_staggered_starts": true,
        }),
    );
    shell::apply_lab(&ui, &state);
    let _ = render(&ui, &win, 1280, 720);
    let base = render(&ui, &win, 1280, 720);
    let date_btn = slint::LogicalPosition::new(760.0, 72.0);
    let _ = win.dispatch_event(slint::platform::WindowEvent::PointerMoved { position: date_btn });
    let _ = win.dispatch_event(slint::platform::WindowEvent::PointerPressed {
        position: date_btn,
        button: slint::platform::PointerEventButton::Left,
    });
    let _ = win.dispatch_event(slint::platform::WindowEvent::PointerReleased {
        position: date_btn,
        button: slint::platform::PointerEventButton::Left,
    });
    for (w, h) in [(1280u32, 720u32), (1536u32, 864u32), (1920u32, 1080u32)] {
        let _ = render(&ui, &win, w, h);
        let dp = render(&ui, &win, w, h);
        if w == 1280 {
            let diff = base
                .as_slice()
                .iter()
                .zip(dp.as_slice())
                .filter(|(a, b)| {
                    a.r.abs_diff(b.r) > 2 || a.g.abs_diff(b.g) > 2 || a.b.abs_diff(b.b) > 2
                })
                .count();
            assert!(
                diff > 10_000,
                "date picker popup did not open (diff={diff})"
            );
        }
        save_png(&dir, &format!("datepicker_{w}x{h}"), &dp);
        eprintln!("DATEPICKER {w}x{h} saved");
    }
}

#[test]
fn lab_responsive_breakpoints_both_directions() {
    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    let _ = slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }));
    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());
    shell::apply_lab(&ui, &configured());
    shell::select(&ui, ShellScreen::Lab);
    ui.set_lab_ws_tab(0);

    // Default state: left sidebar starts hidden even at 1600px.
    let _ = render(&ui, &win, 1600, 720);
    let initial = render(&ui, &win, 1600, 720);
    let initial_edge = px(&initial, 6, 320);
    let initial_found = initial_edge[0].abs_diff(15) <= 4
        && initial_edge[1].abs_diff(21) <= 4
        && initial_edge[2].abs_diff(29) <= 4;
    assert!(
        !initial_found,
        "sidebar must be hidden by default at 1600px"
    );

    // Toggle sidebar open via Ctrl+B, then verify responsive breakpoints.
    let ctrl: slint::SharedString = slint::platform::Key::Control.into();
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyPressed { text: ctrl.clone() });
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyPressed { text: "b".into() });
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyReleased { text: "b".into() });
    let _ = win.dispatch_event(slint::platform::WindowEvent::KeyReleased { text: ctrl });

    let widths = [1219u32, 1220, 1279, 1280, 1281, 1600, 1601];
    let expected = [false, true, true, true, true, true, true];
    for pass in 0..2 {
        let iter: Vec<(u32, bool)> = if pass == 0 {
            widths
                .iter()
                .zip(expected.iter())
                .map(|(w, e)| (*w, *e))
                .collect()
        } else {
            widths
                .iter()
                .zip(expected.iter())
                .rev()
                .map(|(w, e)| (*w, *e))
                .collect()
        };
        for (w, want_visible) in iter {
            let _ = render(&ui, &win, w, 720);
            let frame = render(&ui, &win, w, 720);
            let edge = px(&frame, 6, 320);
            let found =
                edge[0].abs_diff(15) <= 4 && edge[1].abs_diff(21) <= 4 && edge[2].abs_diff(29) <= 4;
            assert_eq!(
                found, want_visible,
                "width {w} pass {pass}: sidebar={found} want {want_visible}"
            );
        }
    }
}

#[test]
fn lab_forensic_3dpi_matrix() {
    use vayren_domain::trade_forensic::{ForensicBar, ForensicSliceKey, PriceLevel};
    use vayren_shell::lab::{LabResults, TradeForensicMeta, TradeRow};

    let win = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    let _ = slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }));
    let ui = vayren_shell::AppWindow::new().unwrap();
    shell::apply(&ui, &shell::demo_snapshot());

    // Build a realistic 100-bar dataset around AEGISLOG #4016 SHORT trade.
    let mut bars: Vec<ForensicBar> = Vec::with_capacity(90);
    let mut px_cur = 125.80_f64;
    let mut day = 12_u32;
    let mut mins = 9 * 60 + 15;
    for i in 0..80 {
        let h = mins / 60;
        let m = mins % 60;
        let drift = match i {
            0..=39 => ((i as f64) * 0.4).sin() * 0.25 + 0.03,
            40..=44 => -0.05 + ((i as f64) * 1.1).sin() * 0.25,
            45..=47 => 0.35,
            _ => -0.04 + ((i as f64) * 0.7).cos() * 0.18,
        };
        let open = px_cur;
        let close = (open + drift).max(124.5);
        let mut high = open.max(close) + 0.22;
        let mut low = open.min(close) - 0.18;
        if i == 41 {
            low = 126.85; // MFE for SHORT
        }
        if i == 46 {
            high = 129.10; // MAE for SHORT
        }
        bars.push(ForensicBar {
            ts: format!("2026-06-{day:02} {h:02}:{m:02}:00"),
            open,
            high,
            low,
            close,
            volume: if i == 40 || i == 47 {
                38_000_000.0
            } else {
                12_000_000.0 + ((i * 7) % 15) as f64 * 1_100_000.0
            },
        });
        px_cur = close;
        mins += 30;
        if mins > 15 * 60 + 15 {
            day += 1;
            mins = 9 * 60 + 15;
        }
    }

    let entry_ts = bars[40].ts.clone();
    let exit_ts = bars[47].ts.clone();
    let mut state = configured();
    state.config.timeframe = "30m".into();
    let mut trades = Vec::new();
    let mut forensic_meta = std::collections::HashMap::new();
    for i in 0..12 {
        let sym = match i {
            0 => "ADANIENSOL",
            1 => "AEGISLOG",
            2 => "APOLLOHOSP",
            3 => "ADANIPORTS",
            _ => "ADANIENT",
        };
        let pnl = if i == 1 {
            -156.47
        } else {
            25.87 * ((i % 3) as f64 - 0.5)
        };
        let r = if i == 1 { -0.76 } else { pnl / 100.0 };
        trades.push(TradeRow {
            no: (4015 + i).to_string(),
            abs_index: i as i32,
            symbol: sym.into(),
            side: if i % 4 == 0 {
                "LONG".into()
            } else {
                "SHORT".into()
            },
            entry: entry_ts[..16].to_string(),
            entry_px: if i == 1 {
                "127.02".into()
            } else {
                "125.42".into()
            },
            exit: exit_ts[..16].to_string(),
            exit_px: if i == 1 {
                "128.23".into()
            } else {
                "124.02".into()
            },
            pnl: format!("{pnl:+.2}"),
            r: format!("{r:+.2}"),
            bars: "8".into(),
            reason: if i == 2 { "SL".into() } else { "SIGNAL".into() },
            pnl_tone: if pnl >= 0.0 {
                vayren_domain::Tone::Positive
            } else {
                vayren_domain::Tone::Negative
            },
            selected: i == 1,
            sort: [1000.0 + i as f64, pnl, r, 8.0],
        });
        forensic_meta.insert(
            i as i32,
            TradeForensicMeta {
                entry_ts: entry_ts.clone(),
                exit_ts: exit_ts.clone(),
                entry_px: Some(if i == 1 { 127.02 } else { 125.42 }),
                exit_px: Some(if i == 1 { 128.23 } else { 124.02 }),
                pnl: Some(pnl),
                r_multiple: Some(r),
                bars_held: Some(8),
                qty: Some(129.3),
                overlay_levels: if i == 1 {
                    vec![PriceLevel {
                        label: "SL".into(),
                        price: 129.20,
                        role: "sl".into(),
                    }]
                } else {
                    vec![]
                },
            },
        );
    }
    state.apply_result(LabResults {
        trades,
        forensic_meta,
        net_pnl: Some(307.94),
        max_drawdown_pct: Some(63.14),
        ..LabResults::default()
    });
    // Pre-populate LRU cache with bars + exact MARKET-schema indicator overlays.
    let strat_name = state
        .selected
        .and_then(|i| state.strategies.get(i))
        .map(|s| s.name.clone())
        .unwrap_or_default();
    let mut param_pairs: Vec<(String, f64)> = state
        .params
        .iter()
        .filter_map(|p| {
            let k = p.key.trim();
            let v = p.value.trim().parse::<f64>().ok()?;
            (!k.is_empty() && v.is_finite()).then_some((k.to_string(), v))
        })
        .collect();
    param_pairs.sort_by(|a, b| a.0.cmp(&b.0));
    let params_sig = param_pairs
        .iter()
        .map(|(k, v)| format!("{k}={v}"))
        .collect::<Vec<_>>()
        .join("|");
    let key = ForensicSliceKey::new_with_strategy(
        "AEGISLOG",
        "30m",
        &entry_ts,
        &exit_ts,
        &strat_name,
        &params_sig,
    );
    let overlays = vayren_domain::trade_forensic::ForensicOverlayPayload {
        strategy_rays: vec![
            vayren_domain::market::StrategyRay {
                start: 38,
                price: bars[38].high + 0.85,
                cap: 12,
                layer: 30,
                order: 0,
                semantic: "reference_high".into(),
            },
            vayren_domain::market::StrategyRay {
                start: 38,
                price: bars[38].low - 0.15,
                cap: 12,
                layer: 30,
                order: 1,
                semantic: "reference_low".into(),
            },
        ],
        strategy_markers: vec![
            vayren_domain::market::StrategyMarker {
                bar: 40,
                price: bars[40].high,
                kind: "DOWN_ARROW".into(),
                text: "SELL 127.02".into(),
                layer: 60,
                order: 1,
                semantic: "entry_sell".into(),
            },
            vayren_domain::market::StrategyMarker {
                bar: 47,
                price: bars[47].high,
                kind: "CIRCLE_X".into(),
                text: String::new(),
                layer: 60,
                order: 6,
                semantic: "exit_sl".into(),
            },
            vayren_domain::market::StrategyMarker {
                bar: 58,
                price: bars[58].low,
                kind: "TRIANGLE_BLUE".into(),
                text: "EOD 126.40".into(),
                layer: 60,
                order: 3,
                semantic: "exit_eod".into(),
            },
        ],
        ..Default::default()
    };
    state
        .forensic_cache
        .insert_with_overlays(key.clone(), bars, overlays);
    let t0 = std::time::Instant::now();
    state.interaction_trade_pick(1);
    let pick_us = t0.elapsed().as_micros();
    assert!(
        !state.forensic_loading,
        "LRU cache hit must not trigger async load"
    );
    assert!(state.take_forensic_request().is_none());

    let t1 = std::time::Instant::now();
    shell::apply_lab(&ui, &state);
    let apply_us = t1.elapsed().as_micros();
    shell::select(&ui, ShellScreen::Lab);
    ui.set_lab_ws_tab(2);

    let dir = std::path::PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("lab-matrix");
    std::fs::create_dir_all(&dir).unwrap();
    for (w, h) in [(1280u32, 720u32), (1536u32, 864u32), (1920u32, 1080u32)] {
        let _ = render(&ui, &win, w, h);
        let tr = std::time::Instant::now();
        let frame = render(&ui, &win, w, h);
        let render_ms = tr.elapsed().as_secs_f64() * 1000.0;
        let name = format!("forensic_{w}x{h}");
        save_png(&dir, &name, &frame);
        let colors = distinct_colors(&frame);
        assert_eq!(frame.size().width, w);
        assert_eq!(frame.size().height, h);
        assert!(
            colors > 60,
            "{name}: expected rich forensic chart ({colors} colors)"
        );
        eprintln!(
            "FORENSIC {name} colors={colors} lru_pick_us={pick_us} apply_us={apply_us} render_ms={render_ms:.2}"
        );
    }
    eprintln!("FORENSIC evidence dir: {}", dir.display());
}

#[test]
fn portfolio_afml_render_matrix() {
    use vayren_domain::trade_forensic::{ForensicBar, ForensicOverlayPayload};
    use vayren_shell::portfolio;

    let win = MinimalSoftwareWindow::new(RepaintBufferType::ReusedBuffer);
    let _ = slint::platform::set_platform(Box::new(MiniPlatform {
        window: win.clone(),
    }));
    let out_dir = std::path::PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("portfolio-matrix");
    let _ = std::fs::remove_dir_all(&out_dir);
    std::fs::create_dir_all(&out_dir).expect("create out dir");

    let ui = vayren_shell::AppWindow::new().expect("create AppWindow");
    shell::select(&ui, ShellScreen::Portfolio);

    // 1. Empty honest N/A state (default runtime state when no journals exist)
    let mut state = portfolio::PortfolioState::default();
    shell::apply_portfolio(&ui, &state);
    assert!(!ui.get_portfolio_afml().has_data);
    let empty_buf = render(&ui, &win, 1280, 720);
    save_png(&out_dir, "portfolio_empty_1280x720", &empty_buf);
    assert!(distinct_colors(&empty_buf) > 10);

    // 2. Populated synthetic fixture (test-only, never used at runtime) across 3 DPIs
    let fixture = serde_json::json!({
        "has_data": true,
        "starting_capital": 250000.0,
        "date_from": "2026-11-01",
        "date_to": "2026-12-24",
        "total_trades": 6,
        "total_fills": 12,
        "symbols_tracked": 4,
        "summary": {
            "net_realized_pnl": 18420.50,
            "impl_shortfall_bps": -1.82,
            "impl_shortfall_inr": -1845.30,
            "psr_sharpe": 1.62,
            "psr_confidence": 0.943,
            "dsr_confidence": 0.815,
            "information_ratio": 1.18,
            "avg_risk_1r_inr": 2500.0,
            "post_fill_drift_bps": 3.42,
            "execution_efficiency_pct": 98.1,
            "max_drawdown_pct": 2.45,
            "max_tuw_trades": 2,
            "avg_delay_ms": 420.0,
            "total_commission": 612.40,
            "wins": 4,
            "losses": 2,
            "win_rate_pct": 66.7,
            "slippage_trades": 6,
            "drift_labels": ["+1b", "+2b", "+4b", "+8b"],
            "drift_curve": [0.8, 1.9, 2.7, 3.42]
        },
        "stocks": [
            {
                "symbol": "NSE:MOIL",
                "trades": 2, "wins": 2, "losses": 0, "win_rate_pct": 100.0,
                "avg_risk_1r_inr": 2500.0, "avg_qty": 120.0,
                "sigma_vol_pct": 28.4, "inv_vol_weight_pct": 31.2,
                "slippage_pts": -0.15, "slippage_bps": -1.10, "slippage_inr": -360.0,
                "avg_delay_ms": 380.0, "commission_inr": 152.0, "drift_bps": 4.10,
                "drift_map": { "+1b": 1.1, "+2b": 2.4, "+4b": 3.2, "+8b": 4.1 },
                "sharpe": 2.15, "psr_prob": 0.964, "information_ratio": 1.84,
                "exec_efficiency_pct": 98.9, "max_drawdown_pct": 0.40, "max_tuw_trades": 0,
                "net_realized_pnl": 9850.00, "equity_curve": [0.0, 4200.0, 9850.0]
            },
            {
                "symbol": "NSE:ROUTE",
                "trades": 2, "wins": 1, "losses": 1, "win_rate_pct": 50.0,
                "avg_risk_1r_inr": 2400.0, "avg_qty": 65.0,
                "sigma_vol_pct": 34.1, "inv_vol_weight_pct": 26.0,
                "slippage_pts": -0.42, "slippage_bps": -2.35, "slippage_inr": -785.30,
                "avg_delay_ms": 490.0, "commission_inr": 190.40, "drift_bps": 1.85,
                "drift_map": { "+1b": -0.4, "+2b": 0.6, "+4b": 1.1, "+8b": 1.85 },
                "sharpe": 1.24, "psr_prob": null, "information_ratio": 0.92,
                "exec_efficiency_pct": 97.6, "max_drawdown_pct": 1.12, "max_tuw_trades": 1,
                "net_realized_pnl": 5920.50, "equity_curve": [0.0, -900.0, 5920.50]
            },
            {
                "symbol": "NSE:SCI",
                "trades": 1, "wins": 1, "losses": 0, "win_rate_pct": 100.0,
                "avg_risk_1r_inr": 2600.0, "avg_qty": 200.0,
                "sigma_vol_pct": 38.9, "inv_vol_weight_pct": 22.8,
                "slippage_pts": 0.05, "slippage_bps": 0.38, "slippage_inr": 120.0,
                "avg_delay_ms": 340.0, "commission_inr": 130.0, "drift_bps": 2.90,
                "drift_map": { "+1b": 0.9, "+2b": 1.5, "+4b": 2.2, "+8b": 2.9 },
                "sharpe": null, "psr_prob": null, "information_ratio": null,
                "exec_efficiency_pct": 99.6, "max_drawdown_pct": 0.0, "max_tuw_trades": 0,
                "net_realized_pnl": 4100.00, "equity_curve": [0.0, 4100.0]
            },
            {
                "symbol": "NSE:DCW",
                "trades": 1, "wins": 0, "losses": 1, "win_rate_pct": 0.0,
                "avg_risk_1r_inr": 2200.0, "avg_qty": 500.0,
                "sigma_vol_pct": 44.2, "inv_vol_weight_pct": 20.0,
                "slippage_pts": -0.30, "slippage_bps": -3.10, "slippage_inr": -820.0,
                "avg_delay_ms": 510.0, "commission_inr": 140.0, "drift_bps": -1.45,
                "drift_map": { "+1b": -0.5, "+2b": -0.9, "+4b": -1.2, "+8b": -1.45 },
                "sharpe": null, "psr_prob": null, "information_ratio": null,
                "exec_efficiency_pct": 96.2, "max_drawdown_pct": 2.45, "max_tuw_trades": 2,
                "net_realized_pnl": -1450.00, "equity_curve": [0.0, -1450.0]
            }
        ],
        "trades": [
            {
                "trade_id": 101, "symbol": "NSE:MOIL", "side": "SHORT", "qty": 120.0,
                "entry_ts": "2026-12-22 11:15", "exit_ts": "2026-12-22 14:15",
                "entry_px": 342.50, "exit_px": 334.20, "planned_entry_px": 342.65,
                "expected_sl": 348.00, "entry_slippage_pts": -0.15,
                "entry_slippage_bps": -1.10, "entry_slippage_inr": -180.0,
                "entry_delay_ms": 380.0, "commission": 76.0, "net_pnl": 4925.00,
                "risk_1r_inr": 2500.0, "r_multiple": 1.97, "reason": "SIGNAL",
                "strategy": "OBR C1C4"
            },
            {
                "trade_id": 102, "symbol": "NSE:DCW", "side": "SHORT", "qty": 500.0,
                "entry_ts": "2026-12-24 11:15", "exit_ts": "2026-12-24 12:45",
                "entry_px": 46.10, "exit_px": 49.00, "planned_entry_px": 46.25,
                "expected_sl": 49.00, "entry_slippage_pts": -0.15,
                "entry_slippage_bps": -3.10, "entry_slippage_inr": -820.0,
                "entry_delay_ms": 510.0, "commission": 140.0, "net_pnl": -1450.00,
                "risk_1r_inr": 2200.0, "r_multiple": -0.66, "reason": "SL",
                "strategy": "OBR C1C4"
            }
        ],
        "sizing_rows": [
            { "symbol": "NSE:MOIL", "sigma_vol_pct": 28.4, "inv_vol_weight_pct": 31.2, "avg_risk_1r_inr": 2500.0, "avg_qty": 120.0, "max_drawdown_pct": 0.40, "max_tuw_trades": 0, "net_realized_pnl": 9850.00 },
            { "symbol": "NSE:ROUTE", "sigma_vol_pct": 34.1, "inv_vol_weight_pct": 26.0, "avg_risk_1r_inr": 2400.0, "avg_qty": 65.0, "max_drawdown_pct": 1.12, "max_tuw_trades": 1, "net_realized_pnl": 5920.50 },
            { "symbol": "NSE:SCI", "sigma_vol_pct": 38.9, "inv_vol_weight_pct": 22.8, "avg_risk_1r_inr": 2600.0, "avg_qty": 200.0, "max_drawdown_pct": 0.0, "max_tuw_trades": 0, "net_realized_pnl": 4100.00 },
            { "symbol": "NSE:DCW", "sigma_vol_pct": 44.2, "inv_vol_weight_pct": 20.0, "avg_risk_1r_inr": 2200.0, "avg_qty": 500.0, "max_drawdown_pct": 2.45, "max_tuw_trades": 2, "net_realized_pnl": -1450.00 }
        ],
        "notes": ["SYNTHETIC TEST FIXTURE — runtime reads real execution journals only."]
    });
    state.afml.apply_json(&fixture);
    shell::apply_portfolio_afml(&ui, &state);
    assert!(ui.get_portfolio_afml().has_data);
    for (w, h, name) in [
        (1280u32, 720u32, "portfolio_alpha_1280x720"),
        (1536u32, 864u32, "portfolio_alpha_1536x864"),
        (1920u32, 1080u32, "portfolio_alpha_1920x1080"),
    ] {
        let buf = render(&ui, &win, w, h);
        save_png(&out_dir, name, &buf);
        let c = distinct_colors(&buf);
        assert!(c > 30, "{name}: expected rich portfolio UI ({c} colors)");
        eprintln!("PORTFOLIO {name} colors={c}");
    }

    // 3. Tab 1: Executed Trades + reused TradeForensicPanel (with sky-blue band)
    let bars: Vec<ForensicBar> = [
        ("2026-12-22 09:15", 344.0, 346.2, 343.1, 345.0, 12000.0),
        ("2026-12-22 09:45", 345.0, 347.1, 344.5, 346.8, 9500.0),
        ("2026-12-22 10:15", 346.8, 348.0, 343.8, 344.2, 15000.0),
        ("2026-12-22 10:45", 344.2, 345.1, 342.4, 342.8, 18500.0),
        ("2026-12-22 11:15", 342.8, 343.6, 340.9, 341.2, 22000.0),
        ("2026-12-22 11:45", 341.2, 342.0, 339.4, 339.9, 17400.0),
        ("2026-12-22 12:15", 339.9, 340.8, 338.2, 338.8, 14100.0),
        ("2026-12-22 12:45", 338.8, 339.5, 336.9, 337.4, 16300.0),
        ("2026-12-22 13:15", 337.4, 338.1, 335.6, 336.1, 13200.0),
        ("2026-12-22 13:45", 336.1, 336.8, 334.4, 335.2, 12800.0),
        ("2026-12-22 14:15", 335.2, 335.9, 333.5, 334.2, 19800.0),
        ("2026-12-22 14:45", 334.2, 335.4, 333.8, 335.0, 10200.0),
        ("2026-12-22 15:15", 335.0, 336.2, 334.7, 335.8, 11400.0),
    ]
    .into_iter()
    .map(|(ts, o, h, l, c, v)| ForensicBar {
        ts: ts.into(),
        open: o,
        high: h,
        low: l,
        close: c,
        volume: v,
    })
    .collect();
    state.afml.set_tab(1);
    if let Some(req) = state.afml.pick_trade(101) {
        state.afml.apply_trade_bars(
            req.request_id,
            req.key,
            bars,
            ForensicOverlayPayload::default(),
            None,
        );
    }
    shell::apply_portfolio_afml(&ui, &state);
    assert!(ui.get_portfolio_afml().forensic.open);
    let tr_buf = render(&ui, &win, 1280, 720);
    save_png(&out_dir, "portfolio_trades_forensic_1280x720", &tr_buf);
    assert!(distinct_colors(&tr_buf) > 50);

    // 4. Tab 2: Slippage & Timing
    state.afml.set_tab(2);
    shell::apply_portfolio_afml(&ui, &state);
    save_png(
        &out_dir,
        "portfolio_slippage_1280x720",
        &render(&ui, &win, 1280, 720),
    );

    // 5. Tab 3: Sizing & Risk
    state.afml.set_tab(3);
    shell::apply_portfolio_afml(&ui, &state);
    save_png(
        &out_dir,
        "portfolio_sizing_1280x720",
        &render(&ui, &win, 1280, 720),
    );

    eprintln!("PORTFOLIO MATRIX SAVED TO: {}", out_dir.display());
}
