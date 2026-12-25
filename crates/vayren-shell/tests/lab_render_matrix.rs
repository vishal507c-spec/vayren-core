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
    let mut state = shell::visual_fixture("complete");
    state.cfg_capital = "10000".into();
    state.timeframes = vec![
        "15m".into(),
        "30m".into(),
        "45m".into(),
        "1h".into(),
        "1D".into(),
    ];
    state.timeframe_index = 1;
    state.universe_symbols = vec!["RELIANCE".into(), "TCS".into()];
    state.universe_selected = vec!["RELIANCE".into(), "TCS".into()];
    state.cfg_dates_start = "2019-09-19".into();
    state.cfg_dates_end = "2026-08-18".into();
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
            // Split Code is hidden by default: only the compact tier (<1220)
            // hides the sidebar. Detect it from the deterministic left-edge
            // surface (sidebar panel #0f151d when shown, workspace base #090d12
            // when hidden).
            let sidebar_expected = w >= 1220;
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
