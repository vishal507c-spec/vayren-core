"""Phase 4 MARKET live provisional candle, guarded persistence, and reconciliation tests.

Uses temporary SQLite stores and fake stream/history sources only (zero production DB,
zero live broker network connections, zero LIVE trading changes, zero EC2 changes).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.services.live_market_candle_service import (  # noqa: E402
    LiveMarketCandleService,
    MarketLiveCoordinator,
    _to_epoch_rows,
)
from app.services.market_data_service import MarketDataService  # noqa: E402
from broker.providers.fyers.live_market_data import FyersLiveMarketData  # noqa: E402
from data.candle_store import write_candles  # noqa: E402


def _seed_closed_15m(
    data_dir: Path, symbol: str, rows: list[tuple[str, float, float, float, float, int]]
) -> None:
    rep = write_candles(data_dir, symbol, _to_epoch_rows(rows), interval="15m")
    assert rep.rejected == 0


def _read_db_rows(data_dir: Path, symbol: str) -> list[tuple[str, float, float, float, float, int]]:
    con = sqlite3.connect(str(data_dir / f"{symbol}.db"))
    try:
        return con.execute(
            "SELECT candle_time, open, high, low, close, volume FROM ohlcv ORDER BY candle_time"
        ).fetchall()
    finally:
        con.close()


def test_fyers_normalize_tick_labels_volume_kind_and_ltp_flag() -> None:
    md = FyersLiveMarketData("app", "tok")
    (cum,) = md.normalize_tick(
        {"symbol": "NSE:ZEEL-EQ", "ltp": 120.5, "vol_traded_today": 10500, "last_traded_qty": 25}
    )
    assert cum["volume_kind"] == "cumulative_day"
    assert cum["volume"] == 10500.0
    assert cum["raw_ltp_present"] is True

    (delta,) = md.normalize_tick({"symbol": "NSE:ZEEL-EQ", "ltp": 120.5, "last_traded_qty": 40})
    assert delta["volume_kind"] == "trade_delta"
    assert delta["volume"] == 40.0
    assert delta["raw_ltp_present"] is True

    (unv,) = md.normalize_tick({"symbol": "NSE:ZEEL-EQ", "ltp": 120.5})
    assert unv["volume_kind"] == "unverified"
    assert unv["raw_ltp_present"] is True

    (bid_only,) = md.normalize_tick(
        {"symbol": "NSE:ZEEL-EQ", "bid_price": 120.0, "ask_price": 120.2}
    )
    assert bid_only["raw_ltp_present"] is False
    assert bid_only["volume_kind"] == "unverified"


def test_provisional_lifecycle_boundary_and_lab_isolation(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "ZEEL",
        [
            ("2026-12-03 15:00:00", 98.5, 99.5, 98.0, 99.0, 700),
            ("2026-12-03 15:15:00", 99.0, 100.5, 98.5, 100.0, 800),
            ("2026-12-04 09:15:00", 100.0, 102.0, 99.5, 101.0, 1000),
        ],
    )
    svc = LiveMarketCandleService(tmp_path)
    mds = MarketDataService(tmp_path)
    svc.select_series("ZEEL", "15m", now_ist=datetime(2026, 12, 4, 9, 30, 5))

    # Ticks in [09:30, 09:45): open/high/low/close + cumulative day volume delta.
    # Baseline cumulative tick seeds day volume; subsequent deltas accumulate accurately.
    res = svc.ingest_ticks(
        [
            {
                "symbol": "NSE:ZEEL-EQ",
                "price": 101.5,
                "timestamp": "2026-12-04T09:30:02+05:30",
                "volume": 1000.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
            {
                "symbol": "NSE:ZEEL-EQ",
                "price": 104.0,
                "timestamp": "2026-12-04T09:35:00+05:30",
                "volume": 1350.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
            {
                "symbol": "NSE:ZEEL-EQ",
                "price": 103.2,
                "timestamp": "2026-12-04T09:44:59+05:30",
                "volume": 1500.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
        ],
        now_ist=datetime(2026, 12, 4, 9, 44, 59),
        mono_now=10.0,
    )
    assert res["accepted"] == 3

    delta = svc.build_market_delta(
        "ZEEL", "15m", now_ist=datetime(2026, 12, 4, 9, 44, 59), mono_now=11.0
    )
    assert delta["candle_state"] == "PROVISIONAL"
    assert delta["connection_state"] == "LIVE"
    assert delta["provisional_bar"] == {
        "time": "2026-12-04 09:30:00",
        "open": 101.5,
        "high": 104.0,
        "low": 101.5,
        "close": 103.2,
        "volume": 500,
        "provisional": True,
        "volume_unverified": False,
    }
    assert delta["closed_bars"] == []

    # Provisional bar must NEVER be saved to SQLite or exposed to MarketDataService (Lab/Backtest).
    assert len(_read_db_rows(tmp_path, "ZEEL")) == 3
    assert len(mds.get_bars("ZEEL", "15m")) == 3

    # Boundary rollover at 09:45:00 closes 09:30:00 cleanly, persists to SQLite, opens 09:45:00.
    svc.ingest_ticks(
        [
            {
                "symbol": "ZEEL",
                "price": 103.8,
                "timestamp": "2026-12-04T09:45:00+05:30",
                "volume": 1700.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            }
        ],
        now_ist=datetime(2026, 12, 4, 9, 45, 0),
        mono_now=12.0,
    )
    delta2 = svc.build_market_delta(
        "ZEEL", "15m", now_ist=datetime(2026, 12, 4, 9, 45, 1), mono_now=13.0
    )
    assert len(delta2["closed_bars"]) == 1
    assert delta2["closed_bars"][0]["time"] == "2026-12-04 09:30:00"
    assert delta2["closed_bars"][0]["volume"] == 500
    assert delta2["closed_bars"][0]["provisional"] is False
    assert delta2["provisional_bar"]["time"] == "2026-12-04 09:45:00"
    assert delta2["provisional_bar"]["volume"] == 200

    db_rows = _read_db_rows(tmp_path, "ZEEL")
    assert [r[0] for r in db_rows] == [
        "2026-12-03 15:00:00",
        "2026-12-03 15:15:00",
        "2026-12-04 09:15:00",
        "2026-12-04 09:30:00",
    ]
    assert db_rows[3] == ("2026-12-04 09:30:00", 101.5, 104.0, 101.5, 103.2, 500)
    assert len(mds.get_bars("ZEEL", "15m")) == 4


def test_duplicate_out_of_order_future_drift_and_stale_generation(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "KEC",
        [("2026-12-04 09:15:00", 500.0, 505.0, 498.0, 502.0, 400)],
    )
    svc = LiveMarketCandleService(tmp_path)
    sel1 = svc.select_series("KEC", "15m", now_ist=datetime(2026, 12, 4, 9, 32, 0))
    gen1 = sel1["series_generation"]

    # Valid tick + exact duplicate + intra-bucket out-of-order + future skew + quote + late slot
    svc.ingest_ticks(
        [
            {
                "symbol": "KEC",
                "price": 503.0,
                "timestamp": "2026-12-04 09:31:00",
                "volume": 20.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
            {
                "symbol": "KEC",
                "price": 503.0,
                "timestamp": "2026-12-04 09:31:00",
                "volume": 20.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
            {
                # Older timestamp within active bucket updates high/low only, NOT close.
                "symbol": "KEC",
                "price": 510.0,
                "timestamp": "2026-12-04 09:30:30",
                "volume": 99.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
            {
                # Clock skew (> 5s in future) rejected.
                "symbol": "KEC",
                "price": 599.0,
                "timestamp": "2026-12-04 09:33:00",
                "volume": 50.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
            {
                # Bid/ask quote without LTP rejected.
                "symbol": "KEC",
                "price": 504.0,
                "timestamp": "2026-12-04 09:31:10",
                "raw_ltp_present": False,
            },
            {
                # Already-closed 09:15 slot tick rejected.
                "symbol": "KEC",
                "price": 490.0,
                "timestamp": "2026-12-04 09:20:00",
                "volume": 10.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            },
        ],
        now_ist=datetime(2026, 12, 4, 9, 32, 0),
        mono_now=5.0,
        series_generation=gen1,
    )
    delta = svc.build_market_delta(
        "KEC", "15m", now_ist=datetime(2026, 12, 4, 9, 32, 0), mono_now=6.0
    )
    pb = delta["provisional_bar"]
    assert pb["open"] == 503.0
    assert pb["high"] == 510.0
    assert pb["low"] == 503.0
    assert pb["close"] == 503.0
    assert pb["volume"] == 20  # duplicate suppressed, out-of-order not added blindly

    # Switch to another symbol bumps series_generation; late batch from old generation dropped.
    sel2 = svc.select_series("RAILTEL", "15m", now_ist=datetime(2026, 12, 4, 9, 32, 5))
    assert sel2["series_generation"] > gen1
    stale_res = svc.ingest_ticks(
        [
            {
                "symbol": "RAILTEL",
                "price": 300.0,
                "timestamp": "2026-12-04 09:32:04",
                "volume": 10.0,
                "volume_kind": "trade_delta",
            }
        ],
        now_ist=datetime(2026, 12, 4, 9, 32, 5),
        series_generation=gen1,
    )
    assert stale_res["stale_generation"] is True
    assert stale_res["accepted"] == 0


def test_nse_calendar_special_session_exclusion_and_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = LiveMarketCandleService(tmp_path)

    # Regular Saturday rejected; pre-open & post-close rejected.
    svc.select_series("ZEEL", "15m", now_ist=datetime(2026, 12, 6, 10, 0, 0))
    sat_res = svc.ingest_ticks(
        [
            {"symbol": "ZEEL", "price": 120.0, "timestamp": "2026-12-06 10:00:00", "volume": 10},
        ],
        now_ist=datetime(2026, 12, 6, 10, 0, 0),
    )
    assert sat_res["accepted"] == 0

    # Exact excluded 2026-12-05 rejected.
    ex_res = svc.ingest_ticks(
        [{"symbol": "ZEEL", "price": 120.0, "timestamp": "2026-12-05 10:00:00", "volume": 10}],
        now_ist=datetime(2026, 12, 5, 10, 0, 0),
    )
    assert ex_res["accepted"] == 0

    # Pre-open 09:14:59 and post-close 15:30:00 on normal weekday rejected.
    edge_res = svc.ingest_ticks(
        [
            {"symbol": "ZEEL", "price": 120.0, "timestamp": "2026-12-04 09:14:59", "volume": 10},
            {"symbol": "ZEEL", "price": 120.0, "timestamp": "2026-12-04 15:30:00", "volume": 10},
        ],
        now_ist=datetime(2026, 12, 4, 15, 31, 0),
    )
    assert edge_res["accepted"] == 0

    # Verified Muhurat session 2026-11-08: 14:20..15:30 allowed; 18:00 rejected.
    svc.select_series("ZEEL", "15m", now_ist=datetime(2026, 11, 8, 14, 25, 0))
    muh_res = svc.ingest_ticks(
        [
            {
                "symbol": "ZEEL",
                "price": 125.0,
                "timestamp": "2026-11-08 14:22:00",
                "volume": 50,
                "volume_kind": "trade_delta",
            },
            {
                "symbol": "ZEEL",
                "price": 126.0,
                "timestamp": "2026-11-08 18:10:00",
                "volume": 50,
                "volume_kind": "trade_delta",
            },
        ],
        now_ist=datetime(2026, 11, 8, 18, 10, 0),
    )
    # 14:22 closes into 14:15:00 bucket cleanly once 18:10 is evaluated (18:10 rejected)
    assert muh_res["accepted"] == 1
    assert [r[0] for r in _read_db_rows(tmp_path, "ZEEL")] == ["2026-11-08 14:15:00"]

    # UNVERIFIED special session refuses provisional bar and labels UNVERIFIED_SESSION.
    monkeypatch.setattr(
        "app.services.live_market_candle_service.special_session_status",
        lambda _day: ("UNVERIFIED", "Special session 2026-11-09 unverified"),
    )
    svc.select_series("ZEEL", "15m", now_ist=datetime(2026, 11, 9, 10, 0, 0))
    unv_res = svc.ingest_ticks(
        [{"symbol": "ZEEL", "price": 127.0, "timestamp": "2026-11-09 10:00:00", "volume": 10}],
        now_ist=datetime(2026, 11, 9, 10, 0, 0),
    )
    assert unv_res["accepted"] == 0
    unv_delta = svc.build_market_delta("ZEEL", "15m", now_ist=datetime(2026, 11, 9, 10, 0, 0))
    assert unv_delta["session_label"] == "UNVERIFIED_SESSION"
    assert unv_delta["market_open"] is False


def test_reconnect_volume_reset_gap_and_revision_audit(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "SCI",
        [
            ("2026-12-04 09:15:00", 200.0, 202.0, 199.0, 201.0, 1000),
            # Pre-existing DB row different from broker history -> audited, not silently rewritten.
            ("2026-12-04 09:30:00", 201.0, 203.0, 200.0, 202.0, 1100),
        ],
    )

    def _history_fn(sym: str, interval: str, _s: datetime, _e: datetime) -> list[dict[str, Any]]:
        assert sym == "SCI" and interval == "15m"
        return [
            {
                "date": datetime(2026, 12, 4, 9, 30, 0),
                "open": 201.0,
                "high": 203.0,
                "low": 200.0,
                "close": 202.5,  # Mismatch vs pre-existing DB row 202.0
                "volume": 1150,
            },
            {
                "date": datetime(2026, 12, 4, 9, 45, 0),  # Missing interrupted interval!
                "open": 202.5,
                "high": 205.0,
                "low": 202.0,
                "close": 204.5,
                "volume": 1800,
            },
            {
                "date": datetime(2026, 12, 4, 10, 0, 0),  # Official close vs live-written 203.5!
                "open": 204.5,
                "high": 206.0,
                "low": 203.0,
                "close": 205.25,
                "volume": 950,
            },
        ]

    svc = LiveMarketCandleService(tmp_path, history_fn=_history_fn)
    svc.select_series("SCI", "15m", now_ist=datetime(2026, 12, 4, 9, 46, 0))

    # Cumulative day volume drops mid-session (5000 -> 1200) -> flagged UNVERIFIED, no fake delta!
    svc.ingest_ticks(
        [
            {
                "symbol": "SCI",
                "price": 202.6,
                "timestamp": "2026-12-04 09:46:00",
                "volume": 5000.0,
                "volume_kind": "cumulative_day",
            },
            {
                "symbol": "SCI",
                "price": 203.1,
                "timestamp": "2026-12-04 09:47:00",
                "volume": 1200.0,
                "volume_kind": "cumulative_day",
            },
        ],
        now_ist=datetime(2026, 12, 4, 9, 47, 0),
    )
    # Disconnect mid-interval -> marks open_bucket interrupted -> refused direct DB write at 10:00!
    svc.note_stream_status(
        "SCI", connected=False, reason="socket reconnect", now_ist=datetime(2026, 12, 4, 9, 48, 0)
    )
    svc.note_stream_status(
        "SCI", connected=True, reason="reconnected", now_ist=datetime(2026, 12, 4, 9, 49, 0)
    )

    delta_mid = svc.build_market_delta("SCI", "15m", now_ist=datetime(2026, 12, 4, 10, 0, 5))
    assert delta_mid["volume_unverified"] is True or delta_mid["closed_bars"] == []
    # Because 09:45:00 was interrupted/volume_unverified, it MUST NOT certify directly to SQLite!
    assert [r[0] for r in _read_db_rows(tmp_path, "SCI")] == [
        "2026-12-04 09:15:00",
        "2026-12-04 09:30:00",
    ]

    # Clean uninterrupted 10:00:00 live bar persists via guarded writer first, then gets revised
    # when broker historical reconciliation reports official close 205.25 vs 203.5.
    svc.ingest_ticks(
        [
            {
                "symbol": "SCI",
                "price": 204.5,
                "timestamp": "2026-12-04 10:00:05",
                "volume": 400.0,
                "volume_kind": "trade_delta",
            },
            {
                "symbol": "SCI",
                "price": 203.5,
                "timestamp": "2026-12-04 10:14:50",
                "volume": 500.0,
                "volume_kind": "trade_delta",
            },
        ],
        now_ist=datetime(2026, 12, 4, 10, 15, 5),
    )
    svc.build_market_delta("SCI", "15m", now_ist=datetime(2026, 12, 4, 10, 15, 5))
    assert "2026-12-04 10:00:00" in [r[0] for r in _read_db_rows(tmp_path, "SCI")]

    # Reconcile fills 09:45:00, updates live-written 10:00:00, & audits mismatch on 09:30:00!
    rec = svc.reconcile_history("SCI", now_ist=datetime(2026, 12, 4, 10, 15, 10), lookback_days=0)
    assert rec["written_new"] == 1
    assert rec["revisions_detected"] == 2
    assert rec["missing_count"] == 0

    audit_path = tmp_path / "live" / "candle_revisions" / "SCI.jsonl"
    assert audit_path.is_file()
    entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    by_ts = {e["candle_time"]: e for e in entries}
    assert by_ts["2026-12-04 09:30:00"]["action"] == "REVISION_MISMATCH_KEPT"
    assert by_ts["2026-12-04 09:30:00"]["local"]["c"] == 202.0
    assert by_ts["2026-12-04 09:30:00"]["broker"]["c"] == 202.5
    assert by_ts["2026-12-04 10:00:00"]["action"] == "REVISED_TO_BROKER_15M"
    assert by_ts["2026-12-04 10:00:00"]["local"]["c"] == 203.5
    assert by_ts["2026-12-04 10:00:00"]["broker"]["c"] == 205.25

    db_rows = {r[0]: r for r in _read_db_rows(tmp_path, "SCI")}
    assert sorted(db_rows) == [
        "2026-12-04 09:15:00",
        "2026-12-04 09:30:00",
        "2026-12-04 09:45:00",
        "2026-12-04 10:00:00",
    ]
    assert db_rows["2026-12-04 09:30:00"][4] == 202.0
    assert db_rows["2026-12-04 09:45:00"][4] == 204.5
    assert db_rows["2026-12-04 10:00:00"][4] == 205.25


def test_missing_history_shows_visible_gap_never_synthetic(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "MOIL",
        [("2026-12-04 09:15:00", 300.0, 305.0, 298.0, 302.0, 500)],
    )
    svc = LiveMarketCandleService(tmp_path, history_fn=None)
    svc.select_series("MOIL", "15m", now_ist=datetime(2026, 12, 4, 10, 5, 0))
    rec = svc.reconcile_history("MOIL", now_ist=datetime(2026, 12, 4, 10, 5, 0), lookback_days=0)
    assert rec["ok"] is False
    assert rec["missing_count"] == 2  # 09:30 and 09:45 missing
    assert "2026-12-04 09:30:00" in rec["missing_slots"]
    delta = svc.build_market_delta("MOIL", "15m", now_ist=datetime(2026, 12, 4, 10, 5, 0))
    assert delta["missing_count"] >= 2
    assert "GAP:" in delta["gap_status"]
    # DB untouched — zero synthetic bars created.
    assert [r[0] for r in _read_db_rows(tmp_path, "MOIL")] == ["2026-12-04 09:15:00"]


def test_derived_30m_and_1h_match_ohlcv_never_persist(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "ROUTE",
        [
            ("2026-12-04 09:15:00", 100.0, 105.0, 99.0, 104.0, 1000),
            ("2026-12-04 09:30:00", 104.0, 106.0, 102.0, 103.0, 800),
        ],
    )
    svc = LiveMarketCandleService(tmp_path)
    mds = MarketDataService(tmp_path)
    svc.select_series("ROUTE", "30m", now_ist=datetime(2026, 12, 4, 9, 46, 0))

    # 09:45:00 provisional 15m tick starts the second 30m bucket (09:45:00).
    svc.ingest_ticks(
        [
            {
                "symbol": "ROUTE",
                "price": 103.5,
                "timestamp": "2026-12-04 09:45:10",
                "volume": 200.0,
                "volume_kind": "trade_delta",
            },
            {
                "symbol": "ROUTE",
                "price": 107.5,
                "timestamp": "2026-12-04 09:48:00",
                "volume": 350.0,
                "volume_kind": "trade_delta",
            },
        ],
        now_ist=datetime(2026, 12, 4, 9, 48, 0),
    )

    d30 = svc.build_market_delta("ROUTE", "30m", now_ist=datetime(2026, 12, 4, 9, 48, 0))
    assert d30["provisional_bar"]["time"] == "2026-12-04 09:45:00"
    assert d30["provisional_bar"]["open"] == 103.5
    assert d30["provisional_bar"]["high"] == 107.5
    assert d30["provisional_bar"]["low"] == 103.5
    assert d30["provisional_bar"]["close"] == 107.5
    assert d30["provisional_bar"]["volume"] == 550
    assert d30["provisional_bar"]["provisional"] is True

    # On 1h timeframe, 09:15 + 09:30 (closed) + 09:45 (provisional) merge into 09:15:00!
    d1h = svc.build_market_delta(
        "ROUTE", "1h", now_ist=datetime(2026, 12, 4, 9, 48, 0), drain_closed=False
    )
    assert d1h["provisional_bar"]["time"] == "2026-12-04 09:15:00"
    assert d1h["provisional_bar"]["open"] == 100.0
    assert d1h["provisional_bar"]["high"] == 107.5
    assert d1h["provisional_bar"]["low"] == 99.0
    assert d1h["provisional_bar"]["close"] == 107.5
    assert d1h["provisional_bar"]["volume"] == 2350
    assert d1h["provisional_bar"]["provisional"] is True

    # Never save 30m/1h DB files; MarketDataService still only sees 2 closed rows (1800 vol).
    assert not (tmp_path / "ROUTE_30m.db").exists()
    assert not (tmp_path / "ROUTE_1h.db").exists()
    assert mds.available_timeframes("ROUTE")[0] == "15m"
    assert len(mds.get_bars("ROUTE", "15m")) == 2
    bars_30m = mds.get_bars("ROUTE", "30m")
    assert len(bars_30m) == 1
    assert bars_30m[0].volume == 1800


def test_coordinator_non_stealing_poll_and_headless_command_roundtrip(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "ZEEL",
        [("2026-12-04 09:15:00", 120.0, 121.0, 119.0, 120.5, 900)],
    )

    class _FakeFace:
        def __init__(self) -> None:
            self.consumers: set[str] = {"default"}
            self.queues: dict[str, list[dict[str, Any]]] = {"default": []}
            self.subscribed: list[tuple[str, ...]] = []
            self.data_age_s = 0.1

        def health(self) -> tuple[bool, str]:
            return True, "connected"

        def register_consumer(self, cid: str) -> None:
            self.consumers.add(cid)
            self.queues.setdefault(cid, [])

        def unregister_consumer(self, cid: str) -> None:
            self.consumers.discard(cid)
            self.queues.pop(cid, None)

        def subscribe(self, syms: tuple[str, ...]) -> None:
            self.subscribed.append(syms)

        def push(self, tick: dict[str, Any]) -> None:
            for cid in list(self.consumers):
                self.queues.setdefault(cid, []).append(dict(tick))

        def poll(self, consumer_id: str = "default") -> tuple[dict[str, Any], ...]:
            items = tuple(self.queues.get(consumer_id, []))
            self.queues[consumer_id] = []
            return items

    face = _FakeFace()

    class _FakeMgr:
        def snapshot(self) -> dict[str, Any]:
            return {"active_broker": "fyers"}

        def is_connected(self, bid: str) -> bool:
            return bid == "fyers"

        def market_data_face(self, _bid: str) -> _FakeFace:
            return face

    coord = MarketLiveCoordinator(tmp_path, _FakeMgr(), enable_background=False)
    try:
        init = coord.select_series("ZEEL", "15m")
        assert init["series_generation"] == 1
        assert "default" in face.consumers

        # Simulate one poll cycle on the fake local face.
        coord._poll_local_face(face, "ZEEL", init["series_generation"])
        assert "market_chart" in face.consumers
        assert face.subscribed == [("NSE:ZEEL-EQ",)]

        # Push tick using current valid NSE session timestamp inside historical date test via ingest
        face.push(
            {
                "symbol": "NSE:ZEEL-EQ",
                "price": 122.0,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "volume": 50.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            }
        )
        coord._poll_local_face(face, "ZEEL", init["series_generation"])
        # LIVE "default" consumer queue MUST NOT be stolen by Market chart polling!
        assert len(face.poll(consumer_id="default")) == 1
    finally:
        coord.close()
        assert "market_chart" not in face.consumers


def test_headless_backend_get_market_snapshot_and_delta_ipc(tmp_path: Path) -> None:
    import subprocess

    _seed_closed_15m(
        tmp_path,
        "ZEEL",
        [("2026-12-04 09:15:00", 120.0, 121.0, 119.0, 120.5, 900)],
    )
    strat_dir = tmp_path / "strats"
    strat_dir.mkdir()
    cmds = (
        json.dumps({"type": "get_market_snapshot", "symbol": "ZEEL", "timeframe": "15m"})
        + "\n"
        + json.dumps({"type": "get_market_delta", "symbol": "ZEEL", "timeframe": "15m"})
        + "\n"
        + json.dumps({"type": "shutdown"})
        + "\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.headless",
            "--data-dir",
            str(tmp_path),
            "--strategy-dir",
            str(strat_dir),
        ],
        input=cmds,
        text=True,
        capture_output=True,
        timeout=20,
        cwd=str(ROOT),
        env={**dict(os.environ), "PYTHONPATH": str(ROOT / "src")},
    )
    assert proc.returncode == 0, proc.stderr
    msgs = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_type = {m["type"]: m["data"] for m in msgs}
    assert "ready" in by_type
    snap = by_type["market_snapshot"]
    assert snap["selected_symbol"] == "ZEEL"
    assert snap["live_candle"]["ok"] is True
    assert snap["live_candle"]["symbol"] == "ZEEL"
    assert snap["live_candle"]["series_generation"] == 1
    delta = by_type["market_delta"]
    assert delta["ok"] is True
    assert delta["symbol"] == "ZEEL"
    assert delta["timeframe"] == "15m"


def test_mid_interval_cumulative_subscribe_does_not_persist_partial_bar(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "KEC",
        [("2026-12-04 15:15:00", 283.55, 284.2, 283.0, 283.6, 154575)],
    )
    svc = LiveMarketCandleService(tmp_path)
    svc.select_series("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 16, 3))

    # Subscribing at 09:16:03 with cumulative volume 29370 misses opening interval ticks:
    # must display live provisional bar on MARKET, never persist partial OHLCV on close.
    svc.ingest_ticks(
        [
            {
                "symbol": "NSE:KEC-EQ",
                "price": 285.9,
                "timestamp": "2026-12-07T09:16:03+05:30",
                "volume": 29370.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
            {
                "symbol": "NSE:KEC-EQ",
                "price": 286.4,
                "timestamp": "2026-12-07T09:29:50+05:30",
                "volume": 206986.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            },
        ],
        now_ist=datetime(2026, 12, 7, 9, 29, 50),
    )
    mid_delta = svc.build_market_delta("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 29, 50))
    assert mid_delta["provisional_bar"] is not None
    assert mid_delta["provisional_bar"]["time"] == "2026-12-07 09:15:00"

    # Roll into 09:30:00: 09:15:00 partial bucket must NOT be persisted; waits for reconcile.
    svc.ingest_ticks(
        [
            {
                "symbol": "NSE:KEC-EQ",
                "price": 286.5,
                "timestamp": "2026-12-07T09:30:02+05:30",
                "volume": 207500.0,
                "volume_kind": "cumulative_day",
                "raw_ltp_present": True,
            }
        ],
        now_ist=datetime(2026, 12, 7, 9, 30, 2),
    )
    assert [r[0] for r in _read_db_rows(tmp_path, "KEC")] == ["2026-12-04 15:15:00"]
    after_delta = svc.build_market_delta("KEC", "15m", now_ist=datetime(2026, 12, 7, 9, 30, 2))
    assert "2026-12-07 09:15:00" in after_delta.get("missing_slots", []) or (
        svc._runtimes["KEC"].pending_reconcile_slots
    )


def test_muhurat_2026_11_08_and_countdown_epoch_fields(tmp_path: Path) -> None:
    from datetime import date

    from app.services.live_market_candle_service import session_windows_for_day

    windows = session_windows_for_day(date(2026, 11, 8))
    assert len(windows) >= 1, "Muhurat trading date must yield an open session window"

    _seed_closed_15m(
        tmp_path,
        "ZEEL",
        [("2026-12-04 15:15:00", 120.0, 121.0, 119.0, 120.5, 900)],
    )
    svc = LiveMarketCandleService(tmp_path)
    svc.select_series("ZEEL", "15m", now_ist=datetime(2026, 12, 7, 9, 20, 0))
    svc.ingest_ticks(
        [
            {
                "symbol": "NSE:ZEEL-EQ",
                "price": 122.75,
                "prev_close": 120.5,
                "timestamp": "2026-12-07T09:20:05+05:30",
                "volume": 100.0,
                "volume_kind": "trade_delta",
                "raw_ltp_present": True,
            }
        ],
        now_ist=datetime(2026, 12, 7, 9, 20, 5),
    )
    delta = svc.build_market_delta("ZEEL", "15m", now_ist=datetime(2026, 12, 7, 9, 20, 6))
    assert delta["last_ltp"] == 122.75
    assert delta["quote_price"] == 122.75
    assert delta["tick_seq"] >= 1
    assert delta["timeframe_seconds"] == 900
    assert delta["bucket_end_epoch_ms"] > delta["server_now_epoch_ms"]
    assert delta["session_close_epoch_ms"] >= delta["bucket_end_epoch_ms"]


def test_stream_interrupted_and_volume_reset_propagate_volume_unverified(tmp_path: Path) -> None:
    _seed_closed_15m(
        tmp_path,
        "SBIN",
        [("2026-12-07 09:15:00", 800.0, 805.0, 798.0, 802.0, 10000)],
    )
    svc = LiveMarketCandleService(tmp_path)
    svc.select_series("SBIN", "15m", now_ist=datetime(2026, 12, 7, 9, 32, 0))
    svc.ingest_ticks(
        [
            {
                "symbol": "NSE:SBIN-EQ",
                "price": 803.0,
                "prev_close": 802.0,
                "timestamp": "2026-12-07T09:32:05+05:30",
                "volume": 50000.0,
                "volume_kind": "cumulative",
                "raw_ltp_present": True,
            },
            {
                "symbol": "NSE:SBIN-EQ",
                "price": 804.0,
                "prev_close": 802.0,
                "timestamp": "2026-12-07T09:33:05+05:30",
                "volume": 10000.0,  # cumulative volume dropped -> volume_reset_detected
                "volume_kind": "cumulative",
                "raw_ltp_present": True,
            },
        ],
        now_ist=datetime(2026, 12, 7, 9, 33, 6),
    )
    delta = svc.build_market_delta("SBIN", "15m", now_ist=datetime(2026, 12, 7, 9, 33, 10))
    assert delta["volume_unverified"] is True
    assert delta["provisional_bar"] is not None
    assert delta["provisional_bar"]["volume_unverified"] is True
