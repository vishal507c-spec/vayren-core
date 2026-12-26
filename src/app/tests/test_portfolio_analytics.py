"""Unit tests for the AFML-guided read-only portfolio analytics service."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.services.portfolio_analytics_service import (  # noqa: E402
    build_portfolio_afml_report,
    compute_dsr,
    compute_psr,
)


def _write_journal(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _write_market_db(path: Path, rows: list[tuple[str, float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL, high REAL,"
        " low REAL, close REAL, volume INTEGER)"
    )
    con.executemany(
        "INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?)",
        [(ts, c, c + 1.0, c - 1.0, c, 1000) for ts, c in rows],
    )
    con.commit()
    con.close()


def test_empty_portfolio_returns_honest_na_state(tmp_path: Path) -> None:
    report = build_portfolio_afml_report(tmp_path, starting_capital=100_000.0)
    assert report["has_data"] is False
    assert report["total_trades"] == 0
    assert report["symbols_tracked"] == 0
    assert report["summary"]["net_realized_pnl"] is None
    assert report["summary"]["psr_confidence"] is None
    assert report["summary"]["dsr_confidence"] is None
    assert report["summary"]["impl_shortfall_bps"] is None
    assert report["stocks"] == []
    assert report["trades"] == []


def test_psr_and_dsr_require_minimum_samples_and_rank_edge() -> None:
    sr, psr = compute_psr([0.01, 0.02, -0.01, 0.01])
    assert sr is None and psr is None

    strong = [0.020, 0.018, 0.025, 0.015, 0.022, 0.019, 0.024, 0.017, 0.021, 0.023]
    weak = [0.005, -0.004, 0.003, -0.002, 0.004, -0.003, 0.002, -0.001, 0.003, -0.002]
    sr_s, psr_s = compute_psr(strong)
    sr_w, psr_w = compute_psr(weak)
    assert sr_s is not None and psr_s is not None and psr_s > 0.99
    assert sr_w is not None and psr_w is not None and psr_w < psr_s

    assert compute_dsr(strong, num_trials=1) is None
    dsr_s = compute_dsr(strong, num_trials=5, trial_sr_std=0.25)
    assert dsr_s is not None and 0.0 <= dsr_s <= 1.0


def test_journal_fifo_slippage_1r_inv_vol_and_post_fill_drift(tmp_path: Path) -> None:
    # Real bars for AAA (low vol) and BBB (higher vol) enabling sigma + post-fill drift.
    aaa_bars = [(f"2026-11-{d:02d} 09:15:00", 100.0 + d * 0.2) for d in range(1, 25)]
    aaa_bars.extend(
        [
            ("2026-11-25 10:15:00", 100.0),
            ("2026-11-25 10:45:00", 99.0),
            ("2026-11-25 11:15:00", 98.0),
            ("2026-11-25 11:45:00", 97.5),
            ("2026-11-25 12:15:00", 97.0),
            ("2026-11-25 12:45:00", 96.0),
            ("2026-11-25 13:15:00", 95.5),
            ("2026-11-25 13:45:00", 95.0),
            ("2026-11-25 14:15:00", 94.5),
            ("2026-11-25 14:45:00", 94.0),
        ]
    )
    bbb_bars = [
        (f"2026-11-{d:02d} 09:15:00", 200.0 + (12.0 if d % 2 == 0 else -12.0)) for d in range(1, 25)
    ]
    _write_market_db(tmp_path / "market" / "AAA.db", aaa_bars)
    _write_market_db(tmp_path / "market" / "BBB.db", bbb_bars)

    _write_journal(
        tmp_path / "live" / "AAA" / "journal.jsonl",
        [
            {"kind": "SIGNAL_GENERATED", "ts": "2026-11-25T10:14:00+05:30", "strategy_id": "OBR"},
            {
                "kind": "ORDER_PLANNED",
                "ts": "2026-11-25T10:14:59+05:30",
                "intent_id": "i1",
                "client_order_id": "c1",
                "symbol": "NSE:AAA",
                "side": "SELL",
                "quantity": 100,
                "order_type": "SLM",
                "trigger_price": 100.0,
                "expected_sl": 102.0,
            },
            {
                "kind": "ORDER_SUBMITTED",
                "ts": "2026-11-25T10:15:00+05:30",
                "client_order_id": "c1",
                "symbol": "NSE:AAA",
                "side": "SELL",
                "trigger_price": 100.0,
            },
            {
                "kind": "FILL",
                "ts": "2026-11-25T10:15:02+05:30",
                "fill_id": "f1",
                "intent_id": "i1",
                "client_order_id": "c1",
                "symbol": "NSE:AAA",
                "side": "SELL",
                "fill_qty": 100,
                "fill_price": 99.8,
                "commission": 5.0,
            },
            {
                "kind": "FILL",
                "ts": "2026-11-25T11:15:00+05:30",
                "fill_id": "f2",
                "intent_id": "exit1",
                "client_order_id": "c2",
                "symbol": "NSE:AAA",
                "side": "BUY",
                "fill_qty": 100,
                "fill_price": 97.8,
                "commission": 5.0,
            },
            # Malformed line must be ignored safely.
        ],
    )
    # Append malformed line + BBB losing SL trade.
    with (tmp_path / "live" / "AAA" / "journal.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{not-valid-json\n")

    _write_journal(
        tmp_path / "live" / "BBB" / "journal.jsonl",
        [
            {
                "kind": "ORDER_PLANNED",
                "ts": "2026-11-25T10:30:00+05:30",
                "intent_id": "bi1",
                "client_order_id": "bc1",
                "symbol": "NSE:BBB",
                "side": "BUY",
                "quantity": 10,
                "trigger_price": 200.0,
                "expected_sl": 195.0,
            },
            {
                "kind": "FILL",
                "ts": "2026-11-25T10:30:01+05:30",
                "fill_id": "bf1",
                "intent_id": "bi1",
                "client_order_id": "bc1",
                "symbol": "NSE:BBB",
                "side": "BUY",
                "fill_qty": 10,
                "fill_price": 200.5,
            },
            {
                "kind": "FILL",
                "ts": "2026-11-25T11:00:00+05:30",
                "fill_id": "bf2",
                "intent_id": "sl:bc1",
                "client_order_id": "bc2",
                "symbol": "NSE:BBB",
                "side": "SELL",
                "fill_qty": 10,
                "fill_price": 195.0,
            },
        ],
    )

    # Duplicate fill f1 passed via extra_fills must be deduplicated cleanly.
    report = build_portfolio_afml_report(
        tmp_path,
        starting_capital=50_000.0,
        extra_fills=[
            {
                "fill_id": "f1",
                "symbol": "AAA",
                "side": "SELL",
                "quantity": 100,
                "price": 99.8,
                "time": "2026-11-25T10:15:02+05:30",
            }
        ],
    )
    assert report["has_data"] is True
    assert report["total_trades"] == 2
    assert report["total_fills"] == 4
    assert report["symbols_tracked"] == 2

    aaa = next(s for s in report["stocks"] if s["symbol"] == "AAA")
    bbb = next(s for s in report["stocks"] if s["symbol"] == "BBB")
    # AAA SHORT planned @ 100.0 filled @ 99.8 -> adverse slippage -0.20 pts = -20 bps (-₹20)
    assert aaa["slippage_pts"] == pytest.approx(-0.2)
    assert aaa["slippage_bps"] == pytest.approx(-20.0)
    assert aaa["slippage_inr"] == pytest.approx(-20.0)
    assert aaa["avg_delay_ms"] == pytest.approx(2000.0)
    # Gross (99.8 - 97.8) * 100 = +200, minus 10 commission = +190
    assert aaa["net_realized_pnl"] == pytest.approx(190.0)
    # 1R = |99.8 - 102.0| * 100 = 220
    assert aaa["avg_risk_1r_inr"] == pytest.approx(220.0)
    assert aaa["drift_bps"] is not None and aaa["drift_bps"] > 0.0
    # Lower vol AAA must receive higher inverse-volatility weight than high vol BBB.
    assert aaa["inv_vol_weight_pct"] is not None and bbb["inv_vol_weight_pct"] is not None
    assert aaa["inv_vol_weight_pct"] > bbb["inv_vol_weight_pct"]
    assert aaa["inv_vol_weight_pct"] + bbb["inv_vol_weight_pct"] == pytest.approx(100.0)

    # BBB SL exit tagged "SL".
    bbb_tr = next(t for t in report["trades"] if t["symbol"] == "BBB")
    assert bbb_tr["reason"] == "SL"
    assert bbb_tr["net_pnl"] == pytest.approx(-55.0)
