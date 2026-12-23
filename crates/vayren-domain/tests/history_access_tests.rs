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

#[test]
fn rapid_switching_100_and_1000_no_drops_preserves_arrows_and_non_nav_wires() {
    let mut st = MarketState::default();
    let syms: Vec<String> = (0..10).map(|i| format!("SYM{i}")).collect();
    apply_snapshot_json(
        &mut st,
        &serde_json::json!({
            "selected_symbol": "SYM0",
            "timeframe": "15m",
            "symbols": syms.iter().map(|s| serde_json::json!({"symbol": s, "price": 100.0})).collect::<Vec<_>>(),
            "bars": []
        }),
    );

    // Queue critical non-navigation actions that must NEVER be coalesced/dropped.
    assert!(st.interact("dl:start", MarketAction::ResetView));
    assert!(st.interact(
        "indicator:add:OBR",
        MarketAction::AddIndicator("OBR".into())
    ));

    // 1) 100 rapid mouse selections + A->B->A + timeframe switches (native shell path).
    for i in 0..100 {
        let target = if i % 3 == 0 {
            "SYM0"
        } else if i % 3 == 1 {
            "SYM1"
        } else {
            &syms[i % syms.len()]
        };
        assert!(st.interact(
            &format!("symbol:select:{target}"),
            MarketAction::SelectSymbol(target.to_string()),
        ));
        st.ack_dispatched_nav();
    }
    assert_eq!(st.selected_symbol, "SYM0");
    assert_eq!(st.dropped_pending_actions, 0);
    assert_eq!(st.consumed_nav_actions, 100);
    assert_eq!(st.pending_actions.len(), 2);

    // 2) 1000 rapid mixed arrow + direct selections (native shell path).
    for i in 0..1000 {
        if i % 2 == 0 {
            st.interact("symbol:next", MarketAction::SelectNextSymbol);
        } else {
            let s = &syms[(i / 2) % syms.len()];
            st.interact(
                &format!("symbol:select:{s}"),
                MarketAction::SelectSymbol(s.to_string()),
            );
        }
        st.ack_dispatched_nav();
        assert!(st.pending_actions.len() <= 2);
    }
    assert_eq!(st.dropped_pending_actions, 0);
    assert_eq!(st.selected_symbol, syms[499 % syms.len()]);
    assert!(st.pending_actions.contains(&"dl:start".to_string()));
    assert!(st
        .pending_actions
        .contains(&"indicator:add:OBR".to_string()));

    // 3) Legacy non-draining caller: direct symbol:select:* coalesces (latest wins),
    //    while cumulative arrows and dl:/indicator: remain intact.
    for i in 0..100 {
        let s = &syms[i % syms.len()];
        st.interact(
            &format!("symbol:select:{s}"),
            MarketAction::SelectSymbol(s.to_string()),
        );
    }
    assert_eq!(st.coalesced_nav_actions, 99);
    assert_eq!(st.dropped_pending_actions, 0);
    assert_eq!(
        st.pending_actions
            .iter()
            .filter(|w| w.starts_with("symbol:select:"))
            .count(),
        1
    );
    assert!(st
        .pending_actions
        .contains(&"symbol:select:SYM9".to_string()));
    assert!(st.pending_actions.contains(&"dl:start".to_string()));
    assert!(st
        .pending_actions
        .contains(&"indicator:add:OBR".to_string()));

    // 4) Repeated double-click "reset" coalesces to 1 entry (never saturates queue).
    for _ in 0..150 {
        assert!(st.interact("reset", MarketAction::ResetView));
    }
    assert_eq!(st.dropped_pending_actions, 0);
    assert_eq!(
        st.pending_actions.iter().filter(|w| *w == "reset").count(),
        1
    );
}

#[test]
fn time_axis_labels_never_overlap_across_timeframes_widths_and_edges() {
    let all = mk_bars(1, 2000);
    for tf in ["15m", "30m", "45m", "1h", "2h", "4h", "1D", "1W"] {
        for plot_w in [380.0_f32, 1000.0_f32, 1460.0_f32] {
            for mode in ["latest", "edge_zero", "centered_start"] {
                let mut st = MarketState::default();
                st.set_plot_width(plot_w);
                st.set_bars("AVANTIFEED", tf, "NSE", all.clone());
                st.history_start_verified = true;
                st.bars_has_older = false;
                st.history_start_time = all[0].time.clone();
                if mode == "edge_zero" {
                    st.follow_latest = false;
                    st.first = 0.0;
                    st.count = 400;
                    st.zoom_count_f64 = 400.0;
                } else if mode == "centered_start" {
                    st.follow_latest = false;
                    st.count = 200;
                    st.zoom_count_f64 = 200.0;
                    st.first = -100.0;
                }
                let view = project_viewport(&st);
                let max_left = (plot_w - 64.0).max(0.0);
                let lefts: Vec<f32> = view
                    .time_ticks
                    .iter()
                    .map(|t| (t.pos * plot_w - 32.0).clamp(0.0, max_left))
                    .collect();
                for i in 1..lefts.len() {
                    let gap = (lefts[i] - lefts[i - 1]).abs();
                    assert!(
                        gap >= 67.5,
                        "label collision tf={tf} w={plot_w} mode={mode}: {:?} gap={gap}",
                        view.time_ticks
                            .iter()
                            .map(|t| (&t.label, t.pos))
                            .collect::<Vec<_>>()
                    );
                }
            }
        }
    }
}

#[test]
fn right_pan_preserves_intentional_future_margin_and_left_centering() {
    let all = mk_bars(1, 1000);
    let mut st = MarketState::default();
    st.set_bars("DREDGECORP", "30m", "NSE", all.clone());
    st.history_start_verified = true;
    st.bars_has_older = false;
    st.history_start_time = all[0].time.clone();
    st.follow_latest = false;
    st.count = 300;
    st.zoom_count_f64 = 300.0;

    // Aggressive pan past the right edge keeps >= 6 newest bars visible (never blank)
    // while preserving the intentional TradingView-style future margin contract.
    for _ in 0..80 {
        st.apply(MarketAction::WheelPanX(-0.5));
    }
    let visible_right_bars = st.bars.len() as f64 - st.first;
    assert_eq!(visible_right_bars, 6.0);

    // Approved left-side centering of the verified first candle remains intact.
    for _ in 0..80 {
        st.apply(MarketAction::WheelPanX(0.5));
    }
    assert!(
        st.first <= -140.0,
        "left-side first-candle centering broken: first={}",
        st.first
    );
    let vp = project_viewport(&st);
    assert!(vp.history_start_visible);
    assert!((vp.history_start_x - 0.5).abs() < 0.02);
}

#[test]
fn merge_older_overlays_deduplicates_replaces_clipped_ray_and_rejects_stale() {
    let all = mk_bars(1, 200);
    let tail = all[100..].to_vec();
    let older = all[0..105].to_vec(); // 5-bar overlap seam

    let mut st = MarketState::default();
    st.set_bars("NETWEB", "30m", "NSE", tail);
    st.bars_has_older = true;
    st.strategy_markers.push(StrategyMarker {
        bar: 0,
        price: 110.0,
        kind: "UP_ARROW".into(),
        text: "BUY 110.0".into(),
        layer: 60,
        order: 0,
        semantic: "entry_buy".into(),
    });
    // Tail ray originally started at bar 95 (5 bars before tail[0]) and was clipped to 0.
    st.strategy_rays.push(StrategyRay {
        start: 0,
        price: 112.5,
        cap: 8,
        layer: 60,
        order: 0,
        semantic: "reference_high".into(),
    });

    let shift = st
        .prepend_older_bars_with_shift("NETWEB", "30m", older, false, true, all[0].time.clone())
        .expect("prepend succeeds");
    assert_eq!(shift, 100);

    let older_payload = serde_json::json!({
        "strategy_markers": [
            {
                "bar": 10,
                "time": all[10].time,
                "price": 101.0,
                "kind": "UP_ARROW",
                "text": "BUY 101.0",
                "layer": 60,
                "order": 0,
                "semantic_style": "entry_buy"
            },
            // Intentional duplicate on overlap bar 100: must be ignored.
            {
                "bar": 100,
                "time": all[100].time,
                "price": 110.0,
                "kind": "UP_ARROW",
                "text": "BUY 110.0",
                "layer": 60,
                "order": 0,
                "semantic_style": "entry_buy"
            },
            // Out-of-order / index-shifted row carrying exact time: resolves to bar 50.
            {
                "bar": 999,
                "time": all[50].time,
                "price": 105.0,
                "kind": "CIRCLE_X",
                "text": "NT",
                "layer": 60,
                "order": 0,
                "semantic_style": "invalidation"
            }
        ],
        "strategy_rays": [
            {
                "start": 95,
                "time": all[95].time,
                "price": 112.5,
                "cap": 13,
                "layer": 60,
                "order": 0,
                "semantic_style": "reference_high"
            }
        ],
        "strategy_lines": [
            {
                "start_bar": 20,
                "end_bar": 25,
                "start_time": all[20].time,
                "end_time": all[25].time,
                "start_price": 102.0,
                "end_price": 102.0,
                "layer": 30,
                "order": 0,
                "color": 1,
                "wide": false,
                "owner": "OBR C1C4"
            }
        ],
        "strategy_text": [
            {
                "bar": 30,
                "time": all[30].time,
                "price": 103.0,
                "text": "REF",
                "layer": 70,
                "order": 0,
                "color": 1,
                "owner": "OBR C1C4"
            }
        ]
    });

    // Stale symbol must be rejected completely.
    assert_eq!(
        st.merge_older_overlays("IFCI", "30m", shift, &older_payload),
        0
    );
    // Valid merge brings in bars 10, 50, replaces clipped ray at 100 -> 95 (cap 13), adds line+text.
    assert!(st.merge_older_overlays("NETWEB", "30m", shift, &older_payload) >= 4);
    assert_eq!(st.strategy_markers.len(), 3);
    assert_eq!(st.strategy_markers[0].bar, 10);
    assert_eq!(st.strategy_markers[1].bar, 50);
    assert_eq!(st.strategy_markers[2].bar, 100);
    assert_eq!(st.strategy_rays.len(), 1);
    assert_eq!(st.strategy_rays[0].start, 95);
    assert_eq!(st.strategy_rays[0].cap, 13);
    assert_eq!(st.strategy_lines.len(), 1);
    assert_eq!(st.strategy_text.len(), 1);

    // Re-merging the same payload creates zero duplicates.
    assert_eq!(
        st.merge_older_overlays("NETWEB", "30m", shift, &older_payload),
        0
    );
    assert_eq!(st.strategy_markers.len(), 3);
    assert_eq!(st.strategy_rays.len(), 1);
    assert_eq!(st.strategy_lines.len(), 1);
    assert_eq!(st.strategy_text.len(), 1);

    // Pan/zoom viewport projection shows only visible markers and keeps memory bounded.
    st.follow_latest = false;
    st.count = 30;
    st.zoom_count_f64 = 30.0;
    st.first = 0.0;
    let vp_early = project_viewport(&st);
    assert_eq!(
        vp_early
            .markers
            .iter()
            .filter(|m| m.label_verb == "BUY")
            .count(),
        1
    );
}
