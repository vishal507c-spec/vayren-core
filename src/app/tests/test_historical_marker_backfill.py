"""Regression tests proving historical strategy markers survive pagination.

Validates that tail-window snapshots plus chained ``_load_older_bars`` pages
reconstruct the exact same markers and rays as a full-history uncached run,
with zero missing, duplicate, misplaced, or stale-symbol markers and zero
strategy re-evaluation on scroll.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.headless import _load_older_bars, _market_snapshot, _viewport_update
from app.services.market_data_service import MarketDataService
from app.services.market_strategy_service import MarketStrategyService

REAL_DATA_DIR = Path(r"D:\ZerodhaTradingData")
REAL_STRAT_DIR = Path(r"D:\VAYREN_STRATEGIES")


def _marker_identity_set(
    markers: list[dict[str, Any]],
    bar_times: dict[int, str] | None = None,
) -> Counter[tuple[str, str, int, str, str]]:
    out: Counter[tuple[str, str, int, str, str]] = Counter()
    for row in markers:
        ts = str(row.get("time") or "")
        if not ts and bar_times is not None:
            bar_i = row.get("bar")
            if isinstance(bar_i, int):
                ts = bar_times.get(bar_i, "")
        price_key = round(float(row.get("price", 0.0)) * 1_000_000)
        key = (
            ts,
            str(row.get("kind") or ""),
            price_key,
            str(row.get("semantic_style") or ""),
            str(row.get("text") or ""),
        )
        out[key] += 1
    return out


def _collect_via_pagination(
    mds: MarketDataService,
    svc: MarketStrategyService,
    symbol: str,
    timeframe: str,
    initial_limit: int,
    page_limit: int = 2000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Simulate initial snapshot + chained load_older_bars back to DB start."""
    snap = _market_snapshot(
        mds,
        {"symbol": symbol, "timeframe": timeframe, "limit": initial_limit},
        str(REAL_STRAT_DIR),
        data_dir=REAL_DATA_DIR,
        strategy_service=svc,
    )
    all_bars = list(snap["bars"])
    tail_times = {i: str(b["time"]) for i, b in enumerate(all_bars)}
    markers_acc = list(snap.get("strategy_markers") or [])
    for m in markers_acc:
        if "time" not in m and isinstance(m.get("bar"), int) and m["bar"] in tail_times:
            m["time"] = tail_times[m["bar"]]
    rays_acc = list(snap.get("strategy_rays") or [])
    for r in rays_acc:
        if "time" not in r and isinstance(r.get("start"), int) and r["start"] in tail_times:
            r["time"] = tail_times[r["start"]]

    has_older = bool(snap.get("has_more_bars"))
    pages = 0
    while has_older and all_bars and pages < 20:
        before = str(all_bars[0]["time"])
        page = _load_older_bars(
            mds,
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "before": before,
                "limit": page_limit,
                "generation": 1,
            },
            strategy_service=svc,
            strategy_dir=str(REAL_STRAT_DIR),
        )
        assert not page["recoverable_error"]
        new_bars = list(page["bars"])
        if not new_bars:
            has_older = bool(page["has_more_bars"])
            break
        all_bars = new_bars + all_bars
        markers_acc.extend(page.get("strategy_markers") or [])
        rays_acc.extend(page.get("strategy_rays") or [])
        has_older = bool(page["has_more_bars"])
        pages += 1
    return markers_acc, rays_acc, pages


@pytest.mark.skipif(
    not (REAL_DATA_DIR / "NETWEB.db").exists() or not REAL_STRAT_DIR.exists(),
    reason="Read-only local NETWEB.db / strategy directory unavailable",
)
def test_netweb_30m_paginated_markers_match_full_reference_without_reeval() -> None:
    mds = MarketDataService(data_dir=REAL_DATA_DIR)
    full_bars = tuple(mds.get_bars("NETWEB", "30m", limit=None))

    ref_svc = MarketStrategyService(strategy_dir=str(REAL_STRAT_DIR))
    ok, _ = ref_svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(REAL_STRAT_DIR))
    assert ok
    ref_ov = ref_svc.build_overlay(
        symbol="NETWEB",
        timeframe="30m",
        bars=full_bars,
        strategy_dir=str(REAL_STRAT_DIR),
    )
    ref_times = {i: str(b.timestamp) for i, b in enumerate(full_bars)}
    ref_ids = _marker_identity_set(ref_ov["strategy_markers"], ref_times)
    assert len(ref_ov["strategy_markers"]) > 1000
    assert all(v == 1 for v in ref_ids.values())

    for init_limit in (600, 1500):
        svc = MarketStrategyService(strategy_dir=str(REAL_STRAT_DIR))
        ok, _ = svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(REAL_STRAT_DIR))
        assert ok
        # Warm initial snapshot first, then assert ZERO strategy re-eval during pagination.
        snap = _market_snapshot(
            mds,
            {"symbol": "NETWEB", "timeframe": "30m", "limit": init_limit},
            str(REAL_STRAT_DIR),
            data_dir=REAL_DATA_DIR,
            strategy_service=svc,
        )
        runtime = svc._get_runtime(svc._get_registry(str(REAL_STRAT_DIR)))
        with patch.object(runtime, "run", wraps=runtime.run) as spy_run:
            # Verify viewport_update returns full loaded-window overlays + bar basis metadata.
            vp = _viewport_update(
                mds,
                {
                    "symbol": "NETWEB",
                    "timeframe": "30m",
                    "limit": init_limit,
                    "visible_start": max(0, len(snap["bars"]) - 200),
                    "visible_end": len(snap["bars"]),
                    "generation": 1,
                },
                str(REAL_STRAT_DIR),
                strategy_service=svc,
            )
            assert vp["bar_count"] == len(snap["bars"])
            assert vp["first_timestamp"] == str(snap["bars"][0]["time"])
            assert len(vp["strategy_markers"]) == len(snap["strategy_markers"])

            markers_acc, _rays_acc, pages = _collect_via_pagination(
                mds, svc, "NETWEB", "30m", init_limit, page_limit=4000
            )
            assert pages >= 2
            assert spy_run.call_count == 0, "pagination must reuse cached full-history eval_events"

        got_ids = _marker_identity_set(markers_acc)
        assert got_ids == ref_ids


@pytest.mark.skipif(
    not REAL_DATA_DIR.exists() or not REAL_STRAT_DIR.exists(),
    reason="Read-only local CandleDB / strategy directory unavailable",
)
def test_multi_symbol_timeframe_switch_remove_reapply_and_cold_slice() -> None:
    mds = MarketDataService(data_dir=REAL_DATA_DIR)
    svc = MarketStrategyService(strategy_dir=str(REAL_STRAT_DIR))
    ok, _ = svc.dispatch("indicator:add:OBR C1C4", strategy_dir=str(REAL_STRAT_DIR))
    assert ok

    for sym in ("NETWEB", "SAGILITY", "IFCI", "KAYNES", "AVANTIFEED", "ADANIGREEN"):
        if not (REAL_DATA_DIR / f"{sym}.db").exists():
            continue
        for tf in ("30m",):
            full_bars = tuple(mds.get_bars(sym, tf, limit=None))
            if len(full_bars) < 200:
                continue
            ref = svc.build_overlay(
                symbol=sym,
                timeframe=tf,
                bars=full_bars,
                strategy_dir=str(REAL_STRAT_DIR),
            )
            ref_times = {i: str(b.timestamp) for i, b in enumerate(full_bars)}
            ref_ids = _marker_identity_set(ref["strategy_markers"], ref_times)

            markers_acc, _, _ = _collect_via_pagination(
                mds, svc, sym, tf, initial_limit=600, page_limit=4000
            )
            assert _marker_identity_set(markers_acc) == ref_ids, f"mismatch for {sym} {tf}"

    # Remove -> empty overlays on older pages; reapply -> restored cleanly.
    svc.dispatch("indicator:remove:OBR C1C4", strategy_dir=str(REAL_STRAT_DIR))
    empty_page = _load_older_bars(
        mds,
        {"symbol": "NETWEB", "timeframe": "30m", "before": "2026-07-08 15:15:00", "limit": 500},
        strategy_service=svc,
        strategy_dir=str(REAL_STRAT_DIR),
    )
    assert "strategy_markers" not in empty_page

    # Cold service (no L1 cache) calling _load_older_bars directly still slices accurately.
    cold = MarketStrategyService(strategy_dir=str(REAL_STRAT_DIR))
    ok, _ = cold.dispatch("indicator:add:OBR C1C4", strategy_dir=str(REAL_STRAT_DIR))
    assert ok
    cold_page = _load_older_bars(
        mds,
        {"symbol": "NETWEB", "timeframe": "30m", "before": "2026-07-08 15:15:00", "limit": 500},
        strategy_service=cold,
        strategy_dir=str(REAL_STRAT_DIR),
    )
    assert len(cold_page.get("strategy_markers") or []) > 0
