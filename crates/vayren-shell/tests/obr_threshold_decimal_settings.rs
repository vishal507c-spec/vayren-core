//! Regression + visual render tests proving OBR C1C4 decimal thresholds (0.35 / 0.45)
//! and slippage/commission fields never truncate to 0 in the native Settings popup.

use slint::platform::software_renderer::{
    MinimalSoftwareWindow, PremultipliedRgbaColor, RepaintBufferType, TargetPixel,
};
use slint::platform::{Platform, PlatformError, WindowAdapter};
use slint::{ComponentHandle, Model};
use std::rc::Rc;
use vayren_domain::market::{
    format_setting_value, parse_and_clamp_setting, step_setting_value, IndicatorEntry,
    MarketAction, MarketState, SettingsRow,
};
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

fn obr_rows() -> Vec<SettingsRow> {
    let dec = |k: &str, l: &str, v: f64| SettingsRow {
        key: k.into(),
        label: l.into(),
        value: v,
        min: 0.0,
        max: 5.0,
        step: 0.001,
        decimals: 3,
    };
    let int_r = |k: &str, l: &str, v: f64, lo: f64, hi: f64| SettingsRow {
        key: k.into(),
        label: l.into(),
        value: v,
        min: lo,
        max: hi,
        step: 1.0,
        decimals: 0,
    };
    vec![
        int_r("refIndex", "REF Candle Index", 3.0, 1.0, 10.0),
        dec("c1ThresholdPct", "C1 Threshold %", 0.35),
        dec("c4ThresholdPct", "C4 Threshold %", 0.45),
        int_r("exitHour", "Exit Hour (IST)", 15.0, 9.0, 15.0),
        int_r("exitMinute", "Exit Minute", 15.0, 0.0, 59.0),
        dec("buySlippagePct", "Buy Slippage %", 0.0),
        dec("sellSlippagePct", "Sell Slippage %", 0.0),
        dec("slSlippagePct", "SL Slippage %", 0.0),
        dec("commissionPct", "Commission %", 0.0),
        int_r("extendBars", "Line Extension (Bars)", 5.0, 1.0, 20.0),
    ]
}

#[test]
fn obr_decimal_settings_preserve_precision_roundtrip_and_render() {
    // 1) All requested values round-trip cleanly with zero integer truncation.
    let c1_spec = obr_rows().remove(1);
    for (raw, expected, expected_text) in [
        ("0", 0.0, "0"),
        ("0.01", 0.01, "0.01"),
        ("0.05", 0.05, "0.05"),
        ("0.10", 0.1, "0.1"),
        ("0.35", 0.35, "0.35"),
        ("0.45", 0.45, "0.45"),
        ("0.75", 0.75, "0.75"),
        ("1.25", 1.25, "1.25"),
        ("2.555", 2.555, "2.555"),
        ("5.00", 5.0, "5"),
    ] {
        let parsed = parse_and_clamp_setting(raw, &c1_spec).expect(raw);
        assert!((parsed - expected).abs() < 1e-12, "raw={raw} got={parsed}");
        assert_eq!(
            format_setting_value(parsed, c1_spec.decimals),
            expected_text
        );
    }
    // Partial / empty / invalid strings never overwrite prior valid threshold with 0.
    for bad in ["", "   ", "abc", "NaN", "inf"] {
        assert!(parse_and_clamp_setting(bad, &c1_spec).is_none());
    }
    // Step up/down by exact 0.001 precision (zero float drift).
    assert!((step_setting_value(&c1_spec, 1) - 0.351).abs() < 1e-12);
    assert!((step_setting_value(&c1_spec, -1) - 0.349).abs() < 1e-12);

    // 2) Full popup lifecycle: open -> check 0.35/0.45 -> cancel -> reopen -> edit -> save JSON.
    let mut st = MarketState::default();
    st.indicators.push(IndicatorEntry {
        id: "obr-c1c4".into(),
        name: "OBR C1C4".into(),
        visible: true,
        order: 0,
        available: true,
        error: String::new(),
    });
    st.indicator_params.insert("OBR C1C4".into(), obr_rows());

    assert!(st.interact("", MarketAction::SettingsPopup(true, "OBR C1C4".into())));
    // Pressing SAVE immediately without edits preserves exact 0.35 and 0.45!
    let (_name, payload_json) = st.settings_payload().unwrap();
    let parsed: serde_json::Value = serde_json::from_str(&payload_json).unwrap();
    assert!((parsed["c1ThresholdPct"].as_f64().unwrap() - 0.35).abs() < 1e-12);
    assert!((parsed["c4ThresholdPct"].as_f64().unwrap() - 0.45).abs() < 1e-12);

    // Partial invalid typing leaves 0.35 untouched.
    assert!(!st.interact(
        "",
        MarketAction::SettingsEditText("c1ThresholdPct".into(), "".into())
    ));
    assert!((st.settings_rows[1].value - 0.35).abs() < 1e-12);

    // Explicit legitimate 0.0 is preserved on edit, and Cancel discards it!
    assert!(st.interact(
        "",
        MarketAction::SettingsEditText("c1ThresholdPct".into(), "0".into())
    ));
    assert_eq!(st.settings_rows[1].value, 0.0);
    assert!(st.interact("", MarketAction::SettingsPopup(false, "".into())));
    assert!(st.interact("", MarketAction::SettingsPopup(true, "OBR C1C4".into())));
    assert!((st.settings_rows[1].value - 0.35).abs() < 1e-12);

    // Slippage & commission decimal edits + Save keep exact f64 values.
    assert!(st.interact(
        "",
        MarketAction::SettingsEditText("c1ThresholdPct".into(), "0.75".into())
    ));
    assert!(st.interact(
        "",
        MarketAction::SettingsEditText("c4ThresholdPct".into(), "1.25".into())
    ));
    assert!(st.interact(
        "",
        MarketAction::SettingsEditText("buySlippagePct".into(), "0.05".into())
    ));
    assert!(st.interact(
        "",
        MarketAction::SettingsEditText("commissionPct".into(), "0.025".into())
    ));
    assert!(st.interact("", MarketAction::SettingsStep("refIndex".into(), 1)));
    let (sname, sjson) = st.settings_payload().unwrap();
    assert!(st.interact(
        &format!("indicator:params:{sname}:{sjson}"),
        MarketAction::ApplyIndicatorSettings(sname, sjson),
    ));
    let retained = st.indicator_params.get("OBR C1C4").unwrap();
    assert_eq!(retained[0].value, 4.0);
    assert!((retained[1].value - 0.75).abs() < 1e-12);
    assert!((retained[2].value - 1.25).abs() < 1e-12);
    assert!((retained[5].value - 0.05).abs() < 1e-12);
    assert!((retained[8].value - 0.025).abs() < 1e-12);

    // 3) Render actual Slint popup with 0.35 & 0.45 and assert exact model value_text strings.
    let w = 1280u32;
    let h = 800u32;
    let window = MinimalSoftwareWindow::new(RepaintBufferType::NewBuffer);
    let _ = slint::platform::set_platform(Box::new(SwPlatform(window.clone())));
    window.set_size(slint::LogicalSize::new(w as f32, h as f32));
    st.indicator_params.insert("OBR C1C4".into(), obr_rows());
    st.interact("", MarketAction::SettingsPopup(true, "OBR C1C4".into()));

    let ui = AppWindow::new().unwrap();
    vayren_shell::shell::select(&ui, ShellScreen::Chart);
    vayren_shell::shell::apply_market(&ui, &st);
    let rows = ui.get_market_settings_rows();
    assert_eq!(rows.row_data(0).unwrap().value_text.as_str(), "3");
    assert_eq!(rows.row_data(1).unwrap().value_text.as_str(), "0.35");
    assert_eq!(rows.row_data(2).unwrap().value_text.as_str(), "0.45");
    assert_eq!(rows.row_data(5).unwrap().value_text.as_str(), "0");

    ui.window().request_redraw();
    slint::platform::update_timers_and_animations();
    let mut buf = vec![Rgb::default(); (w * h) as usize];
    window.draw_if_needed(|r| {
        r.render(&mut buf, w as usize);
    });
    if let Ok(dir) = std::env::var("VAYREN_SAVE_OBR_SHOTS") {
        let p = std::path::PathBuf::from(dir);
        let _ = std::fs::create_dir_all(&p);
        save_bmp(&p.join("after_obr_settings_popup.bmp"), &buf, w, h);
    }
}
