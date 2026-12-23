use vayren_domain::market::{
    apply_snapshot_json, project_viewport, MarketAction, MarketBar, MarketState, StrategyMarker,
    StrategyRay, TradeMarker,
};

fn mk_bars(start_day: u32, count: usize) -> Vec<MarketBar> {
    let mut out = Vec::with_capacity(count);
    let mut day = start_day;
    let mut month = 1u32;
    let mut year = 2024u32;
    for i in 0..count {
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
        let mins = 9 * 60 + 15 + slot * 30;
        let base = 100.0 + i as f64 * 0.1;
        out.push(MarketBar {
            time: format!(
                "{year:04}-{month:02}-{day:02} {:02}:{:02}:00",
                mins / 60,
                mins % 60
            ),
            open: base,
            high: base + 1.0,
            low: base - 1.0,
            close: base + 0.5,
            volume: 1000.0 + i as f64,
        });
    }
    out
}

#[test]
fn prepend_older_bars_zero_jump_shifts_overlays_and_deduplicates() {
    let all = mk_bars(1, 3000);
    let recent = all[1500..].to_vec();
    let older_with_overlap = all[0..1505].to_vec();

    let mut st = MarketState::default();
    st.set_bars("AVANTIFEED", "30m", "NSE", recent);
    st.bars_has_older = true;
    st.follow_latest = false;
    st.first = 25.375;
    st.count = 200;
    st.zoom_count_f64 = 200.0;
    st.strategy_markers.push(StrategyMarker {
        bar: 10,
        price: 100.0,
        kind: "UP_ARROW".into(),
        text: "BUY".into(),
        layer: 0,
        order: 0,
        semantic: "entry_buy".into(),
    });
    st.strategy_rays.push(StrategyRay {
        start: 5,
        price: 102.0,
        cap: 10,
        layer: 0,
        order: 0,
        semantic: "reference_high".into(),
    });
    st.trade_markers.push(TradeMarker {
        side: "BUY".into(),
        entry_price: 100.0,
        exit_price: 105.0,
        winning: true,
        entry_pos: 10,
        exit_pos: 20,
        entry_covered: true,
        exit_covered: true,
        exit_reason: "TP".into(),
    });

    let anchor_ts = st.bars[25].time.clone();
    let anchor_frac = st.first - 25.0;
    let first_before_ts = all[0].time.clone();

    assert!(st.prepend_older_bars(
        "AVANTIFEED",
        "30m",
        older_with_overlap,
        false,
        true,
        first_before_ts.clone(),
    ));

    // Exact bar count: zero duplicates, zero dropped bars.
    assert_eq!(st.bars.len(), 3000);
    assert_eq!(st.bars[0].time, first_before_ts);
    // Exact timestamp + sub-bar offset preserved: 0.000 bar drift!
    let new_anchor_idx = st.bars.iter().position(|b| b.time == anchor_ts).unwrap();
    assert!((st.first - (new_anchor_idx as f64 + anchor_frac)).abs() < 1e-12);
    // Overlays shifted by exact 1500 prepended bars.
    assert_eq!(st.strategy_markers[0].bar, 1510);
    assert_eq!(st.strategy_rays[0].start, 1505);
    assert_eq!(st.trade_markers[0].entry_pos, 1510);
    assert_eq!(st.trade_markers[0].exit_pos, 1520);
    assert!(st.history_start_verified);
    assert!(!st.bars_has_older);
}

#[test]
fn marker_visibility_and_left_centering_respect_strict_boundary_rules() {
    let mut st = MarketState::default();
    let bars = mk_bars(1, 300);

    // 1. Unverified buffer end MUST NOT show flag or allow negative overscroll.
    apply_snapshot_json(
        &mut st,
        &serde_json::json!({
            "selected_symbol": "DREDGECORP",
            "timeframe": "30m",
            "bars": bars.iter().map(|b| serde_json::json!({
                "time": b.time, "open": b.open, "high": b.high,
                "low": b.low, "close": b.close, "volume": b.volume
            })).collect::<Vec<_>>(),
            "has_more_bars": false,
            "history_start_verified": false,
            "history_start_time": ""
        }),
    );
    st.follow_latest = false;
    st.first = 0.0;
    st.apply(MarketAction::WheelPanX(0.5));
    assert_eq!(
        st.first, 0.0,
        "unverified boundary must not pan into empty left void"
    );
    assert!(!project_viewport(&st).history_start_visible);

    // 2. Mismatched history_start_time MUST NOT show flag.
    apply_snapshot_json(
        &mut st,
        &serde_json::json!({
            "selected_symbol": "KAYNES",
            "timeframe": "30m",
            "bars": bars.iter().map(|b| serde_json::json!({
                "time": b.time, "open": b.open, "high": b.high,
                "low": b.low, "close": b.close, "volume": b.volume
            })).collect::<Vec<_>>(),
            "has_more_bars": false,
            "history_start_verified": true,
            "history_start_time": "2022-11-22 09:15:00"
        }),
    );
    assert!(!st.history_start_verified);
    assert!(!project_viewport(&st).history_start_visible);

    // 3. Verified matching boundary shows flag AND allows centering first candle.
    let true_start = bars[0].time.clone();
    apply_snapshot_json(
        &mut st,
        &serde_json::json!({
            "selected_symbol": "KAYNES",
            "timeframe": "30m",
            "bars": bars.iter().map(|b| serde_json::json!({
                "time": b.time, "open": b.open, "high": b.high,
                "low": b.low, "close": b.close, "volume": b.volume
            })).collect::<Vec<_>>(),
            "has_more_bars": false,
            "history_start_verified": true,
            "history_start_time": true_start
        }),
    );
    st.follow_latest = false;
    st.count = 200;
    st.first = 0.0;
    st.apply(MarketAction::WheelPanX(0.5));
    assert!(
        st.first < -50.0,
        "verified boundary must allow centering first candle"
    );
    let vp = project_viewport(&st);
    assert!(vp.history_start_visible);
    assert!((vp.history_start_x - 0.5).abs() < 0.02);
    assert_eq!(vp.history_start_label, "1 Jan 2024 · 09:15 IST");

    // 4. Stock switch immediately clears the marker.
    assert!(st.apply(MarketAction::SelectSymbol("IFCI".into())));
    assert!(!st.history_start_verified);
    assert!(!project_viewport(&st).history_start_visible);
}

#[test]
fn stale_symbol_prepend_and_empty_db_never_create_false_marker() {
    let mut st = MarketState::default();
    st.set_bars("IFCI", "30m", "NSE", mk_bars(1, 50));
    st.bars_has_older = true;
    // Stale reply for another stock is rejected.
    assert!(!st.prepend_older_bars(
        "AVANTIFEED",
        "30m",
        mk_bars(1, 10),
        false,
        true,
        "2024-01-01 09:15:00".into(),
    ));
    assert!(st.bars_has_older);
    assert!(!st.history_start_verified);
    assert!(!project_viewport(&st).history_start_visible);

    // Empty DB never shows marker even if backend flags verified.
    let mut empty = MarketState::default();
    apply_snapshot_json(
        &mut empty,
        &serde_json::json!({
            "selected_symbol": "EMPTY",
            "timeframe": "15m",
            "bars": [],
            "has_more_bars": false,
            "history_start_verified": true,
            "history_start_time": "2024-01-01 09:15:00"
        }),
    );
    assert!(!empty.history_start_verified);
    assert!(!project_viewport(&empty).history_start_visible);
}
