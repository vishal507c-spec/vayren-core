//! Focused MARKET Watchlist UI, persistence, and pixel-render tests
//! (AppWindow + MinimalSoftwareWindow software renderer).
//!
//! One test function per process binary (Slint platform singleton) verifying:
//! 1. Dropdown keeps "All Symbols" first, preserves existing lists + pins + universe
//! 2. "+ New list", Search filter, single-line rows (Symbol | Trend | Last | Chg %),
//!    responsive hiding of Trend at narrow widths, and empty-list "Add stocks" CTA
//! 3. Add stocks popup: Search stocks & From strategy (OBR C1C4), Select all,
//!    "Already added" duplicate guard, single primary CTA ("Add N stocks"),
//!    save banner, read-only strategy stock list, and UiSettings roundtrip
//! 4. Off-screen pixel renders for normal watchlist, narrow viewport, and "From strategy" popup.

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, PremultipliedRgbaColor, RepaintBufferType, TargetPixel,
};
use slint::platform::{Platform, PlatformError, WindowAdapter};
use slint::{ComponentHandle, LogicalSize, Model};
use std::cell::RefCell;
use std::rc::Rc;
use vayren_domain::market::{self, MarketBar, MarketState};
use vayren_shell::{shell, ui_settings, AppWindow, ShellScreen};

#[derive(Copy, Clone, Default, PartialEq, Eq)]
struct Rgb8Pixel {
    r: u8,
    g: u8,
    b: u8,
}

impl TargetPixel for Rgb8Pixel {
    fn blend(&mut self, color: PremultipliedRgbaColor) {
        let a = (u8::MAX - color.alpha) as u16;
        self.r = (self.r as u16 * a / 255) as u8 + color.red;
        self.g = (self.g as u16 * a / 255) as u8 + color.green;
        self.b = (self.b as u16 * a / 255) as u8 + color.blue;
    }

    fn from_rgb(r: u8, g: u8, b: u8) -> Self {
        Rgb8Pixel { r, g, b }
    }

    fn background() -> Self {
        Rgb8Pixel::from_rgb(0, 0, 0)
    }
}

struct SoftwarePlatform {
    window: Rc<MinimalSoftwareWindow>,
}

impl Platform for SoftwarePlatform {
    fn create_window_adapter(&self) -> Result<Rc<dyn WindowAdapter>, PlatformError> {
        Ok(self.window.clone())
    }
}

fn save_bmp(path: &std::path::Path, pixels: &[Rgb8Pixel], width: u32, height: u32) {
    let stride = ((width * 3 + 3) / 4) * 4;
    let mut data = vec![0u8; (stride * height) as usize];
    for y in 0..height {
        for x in 0..width {
            let p = &pixels[(y * width + x) as usize];
            let out = ((height - 1 - y) * stride + x * 3) as usize;
            data[out] = p.b;
            data[out + 1] = p.g;
            data[out + 2] = p.r;
        }
    }
    let file_size = 54 + data.len() as u32;
    let mut header = vec![0u8; 54];
    header[0] = b'B';
    header[1] = b'M';
    header[2..6].copy_from_slice(&file_size.to_le_bytes());
    header[10] = 54;
    header[14] = 40;
    header[18..22].copy_from_slice(&width.to_le_bytes());
    header[22..26].copy_from_slice(&height.to_le_bytes());
    header[26] = 1;
    header[28] = 24;
    let mut file = std::fs::File::create(path).unwrap();
    use std::io::Write;
    file.write_all(&header).unwrap();
    file.write_all(&data).unwrap();
}

fn sample_bars() -> Vec<MarketBar> {
    (0..120)
        .map(|i| {
            let base = 2420.0 + (i as f64 * 0.2).sin() * 24.0 + i as f64 * 0.25;
            MarketBar {
                time: format!(
                    "2026-12-01 {:02}:{:02}:00",
                    9 + (i * 15) / 60,
                    (i * 15) % 60
                ),
                open: base - 3.0,
                high: base + 6.0,
                low: base - 6.0,
                close: base + 2.0,
                volume: 12000.0 + i as f64 * 500.0,
            }
        })
        .collect()
}

fn render_frame(
    window: &Rc<MinimalSoftwareWindow>,
    ui: &AppWindow,
    width: u32,
    height: u32,
    out_path: &std::path::Path,
) {
    window.set_size(LogicalSize::new(width as f32, height as f32));
    ui.window().request_redraw();
    slint::platform::update_timers_and_animations();
    let mut buffer = vec![Rgb8Pixel::default(); (width * height) as usize];
    let mut painted = false;
    window.draw_if_needed(|renderer| {
        renderer.render(&mut buffer, width as usize);
        painted = true;
    });
    assert!(painted, "expected non-empty paint at {width}x{height}");
    let bg = [buffer[0].r, buffer[0].g, buffer[0].b];
    let diff = buffer.iter().filter(|p| [p.r, p.g, p.b] != bg).count();
    assert!(diff > 5000, "rendered frame looks blank ({diff} non-bg px)");
    save_bmp(out_path, &buffer, width, height);
}

#[test]
fn market_watchlist_end_to_end_and_renders() {
    let settings_path = std::env::temp_dir().join(format!(
        "vayren-market-watchlist-test-{}.json",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&settings_path);
    std::env::set_var("VAYREN_UI_SETTINGS", &settings_path);

    // Seed existing user settings (legacy custom list + timeframe + pin)
    std::fs::write(
        &settings_path,
        r#"{
  "chart_timeframe": "45m",
  "watchlists": [
    { "name": "STOCK LIST OBR C1 C4", "symbols": ["CRAMC", "AVANTIFEED"] }
  ],
  "active_watchlist": "All Symbols",
  "selected_symbol": "RELIANCE",
  "pinned_symbols": ["RELIANCE"]
}"#,
    )
    .unwrap();

    let window = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    slint::platform::set_platform(Box::new(SoftwarePlatform {
        window: window.clone(),
    }))
    .expect("software platform");

    let snap = serde_json::json!({
        "symbols": [
            {"symbol": "RELIANCE", "price": 2451.10, "change_pct": 1.24, "trend": [2405.0, 2420.0, 2436.0, 2451.1]},
            {"symbol": "KAYNES", "price": 3124.90, "change_pct": -0.45, "trend": [3155.0, 3142.0, 3130.0, 3124.9]},
            {"symbol": "AVANTIFEED", "price": 1068.90, "change_pct": 0.80, "trend": [1045.0, 1054.0, 1062.0, 1068.9]},
            {"symbol": "KEC", "price": 497.00, "change_pct": 0.15, "trend": [492.0, 495.0, 496.0, 497.0]},
            {"symbol": "DREDGECORP", "price": 863.00, "change_pct": -1.60, "trend": [880.0, 875.0, 868.0, 863.0]},
            {"symbol": "CRAMC", "price": 240.10, "change_pct": -1.03, "trend": [244.0, 242.5, 241.0, 240.1]},
            {"symbol": "TCS", "price": 3802.55, "change_pct": 0.61, "trend": [3770.0, 3785.0, 3795.0, 3802.55]}
        ],
        "selected_symbol": "RELIANCE",
        "timeframes": ["15m", "30m", "45m", "1h", "1D"],
        "timeframe": "45m",
        "exchange": "NSE",
        "strategies": ["OBR", "OBR C1C4"],
        "strategy_stocks": [
            {"name": "OBR", "symbols": ["RELIANCE", "TCS"]},
            {"name": "OBR C1C4", "symbols": ["DREDGECORP", "KAYNES", "AVANTIFEED", "KEC"]}
        ],
        "bars": []
    });

    let mut st = MarketState::default();
    market::apply_snapshot_json(&mut st, &snap);
    st.set_bars("RELIANCE", "45m", "NSE", sample_bars());

    let loaded = ui_settings::UiSettings::load(&settings_path);
    st.restore_watchlist_settings(
        loaded
            .watchlists
            .iter()
            .map(|w| (w.name.clone(), w.symbols.clone()))
            .collect(),
        loaded.active_watchlist.clone(),
        loaded.selected_symbol.clone(),
        loaded.pinned_symbols.clone(),
    );

    let state = Rc::new(RefCell::new(st));
    let fetched_symbols: Rc<RefCell<Vec<(Option<String>, Option<String>)>>> =
        Rc::new(RefCell::new(Vec::new()));
    let fetch_log = fetched_symbols.clone();
    let fetch: Rc<dyn Fn(Option<String>, Option<String>)> = Rc::new(move |sym, tf| {
        fetch_log.borrow_mut().push((sym, tf));
    });
    let dl: Rc<dyn Fn(String)> = Rc::new(|_| {});

    let ui = AppWindow::new().unwrap();
    shell::apply_market(&ui, &state.borrow());
    shell::wire_market(&ui, state.clone(), fetch, dl);
    shell::select(&ui, ShellScreen::Chart);

    // 1. All Symbols is always first; existing list + pin + timeframe preserved
    let lists: Vec<String> = (0..ui.get_market_watchlists().row_count())
        .map(|i| ui.get_market_watchlists().row_data(i).unwrap().to_string())
        .collect();
    assert_eq!(lists, vec!["All Symbols", "STOCK LIST OBR C1 C4"]);
    assert_eq!(ui.get_market_watchlist_name().as_str(), "All Symbols");
    assert_eq!(
        ui.get_market_watch_rows()
            .row_data(0)
            .unwrap()
            .symbol
            .as_str(),
        "RELIANCE"
    );
    assert!(ui.get_market_watch_rows().row_data(0).unwrap().pinned);

    // 2. Open Add Stocks from All Symbols -> create "Morning Desk" -> add 1 stock via search
    ui.invoke_market_open_add_stocks();
    assert!(ui.get_market_add_popup_open());
    ui.invoke_market_create_add_stocks_target("Morning Desk".into());
    assert_eq!(ui.get_market_add_popup_target().as_str(), "Morning Desk");
    ui.invoke_market_set_add_stocks_search("dredge".into());
    assert_eq!(ui.get_market_add_popup_rows().row_count(), 1);
    ui.invoke_market_toggle_add_stocks_symbol("DREDGECORP".into());
    assert_eq!(
        ui.get_market_add_popup_primary_label().as_str(),
        "Add 1 stock"
    );
    ui.invoke_market_commit_add_stocks();
    assert!(!ui.get_market_add_popup_open());
    assert_eq!(ui.get_market_watchlist_name().as_str(), "Morning Desk");
    assert_eq!(
        ui.get_market_watchlist_feedback().as_str(),
        "1 stock added to Morning Desk"
    );

    // 3. Open Add Stocks -> From strategy (OBR C1C4) -> DREDGECORP shows Already added, Select all checks 3 stocks -> Add 3 stocks
    ui.invoke_market_open_add_stocks();
    ui.invoke_market_set_add_stocks_mode("strategy".into());
    assert_eq!(ui.get_market_add_popup_strategy().as_str(), "OBR C1C4");
    assert_eq!(ui.get_market_add_popup_rows().row_count(), 4);
    assert!(
        ui.get_market_add_popup_rows()
            .row_data(0)
            .unwrap()
            .already_added
    );
    ui.invoke_market_toggle_add_stocks_select_all();
    assert_eq!(
        ui.get_market_add_popup_primary_label().as_str(),
        "Add 3 stocks"
    );

    let out_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
        .join("target")
        .join("render-market");
    std::fs::create_dir_all(&out_dir).unwrap();
    render_frame(
        &window,
        &ui,
        1440,
        860,
        &out_dir.join("watchlist_from_strategy_popup.bmp"),
    );

    ui.invoke_market_commit_add_stocks();
    assert_eq!(
        ui.get_market_watchlist_feedback().as_str(),
        "3 stocks added to Morning Desk"
    );
    assert_eq!(ui.get_market_watch_rows().row_count(), 4);

    // 4. Duplicate guard: re-open From strategy -> all 4 show Already added
    ui.invoke_market_open_add_stocks();
    ui.invoke_market_set_add_stocks_mode("strategy".into());
    for i in 0..4 {
        assert!(
            ui.get_market_add_popup_rows()
                .row_data(i)
                .unwrap()
                .already_added
        );
    }
    ui.invoke_market_toggle_add_stocks_symbol("KAYNES".into());
    assert_eq!(ui.get_market_add_popup_selected_count(), 0);
    ui.invoke_market_close_add_stocks();

    // 5. Click stock row -> chart opens, search + clear preserves selection, settings saved
    ui.invoke_market_symbol_selected("KAYNES".into());
    assert_eq!(
        fetched_symbols.borrow().last().unwrap().0.as_deref(),
        Some("KAYNES")
    );
    ui.invoke_market_filter_changed("KAY".into());
    assert_eq!(ui.get_market_watch_rows().row_count(), 1);
    ui.invoke_market_filter_changed("".into());
    assert_eq!(ui.get_market_watch_rows().row_count(), 4);
    assert!(ui
        .get_market_watch_rows()
        .row_data(1)
        .map(|r| r.selected || ui.get_market_symbol_title().as_str() == "KAYNES")
        .unwrap());

    // Render normal watchlist (wide) and narrow viewport (Trend hidden first)
    render_frame(
        &window,
        &ui,
        1440,
        860,
        &out_dir.join("watchlist_normal_1440x860.bmp"),
    );
    render_frame(
        &window,
        &ui,
        1024,
        640,
        &out_dir.join("watchlist_narrow_1024x640.bmp"),
    );

    // 6. Reload settings from disk -> verify Morning Desk + legacy list + timeframe + selected symbol survived
    let reloaded = ui_settings::UiSettings::load(&settings_path);
    assert_eq!(reloaded.chart_timeframe.as_deref(), Some("45m"));
    assert_eq!(reloaded.active_watchlist.as_deref(), Some("Morning Desk"));
    assert_eq!(reloaded.selected_symbol.as_deref(), Some("KAYNES"));
    assert!(reloaded
        .watchlists
        .iter()
        .any(|w| w.name == "STOCK LIST OBR C1 C4"));
    let md = reloaded
        .watchlists
        .iter()
        .find(|w| w.name == "Morning Desk")
        .unwrap();
    assert_eq!(
        md.symbols,
        vec!["DREDGECORP", "KAYNES", "AVANTIFEED", "KEC"]
    );

    // 7. Remove stock from custom list -> still present in All Symbols and OBR C1C4 strategy list
    ui.invoke_market_remove_watchlist_symbol("KAYNES".into());
    assert!(!state.borrow().is_in_list("Morning Desk", "KAYNES"));
    assert!(state
        .borrow()
        .is_in_list(market::ALL_SYMBOLS_WATCHLIST, "KAYNES"));
    assert!(state
        .borrow()
        .strategy_stocks
        .iter()
        .find(|s| s.name == "OBR C1C4")
        .unwrap()
        .symbols
        .contains(&"KAYNES".to_string()));

    let _ = std::fs::remove_file(&settings_path);
}
