"""Contract tests for execution.native_execution (gates, modes, multipliers, intent IDs)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from execution import native_execution as ne  # noqa: E402
from execution.models.order import Fill  # noqa: E402
from execution.portfolio.ledger import PositionLedger  # noqa: E402


def test_gates_mask_and_missing() -> None:
    # All 5 gates ON ("true")
    all_true = ["true", "true", "true", "true", "true"]
    mask = ne.native_gates_mask(all_true)
    assert mask == 31

    # When all 5 gates are satisfied, missing_gates is empty
    missing = ne.native_missing_gates(mask)
    assert missing == ()

    # When all gates are OFF ("false")
    all_false = ["false", "false", "false", "false", "false"]
    mask0 = ne.native_gates_mask(all_false)
    assert mask0 == 0
    missing0 = ne.native_missing_gates(mask0)
    assert len(missing0) == 5
    assert "LIVE_TRADING_ENABLED" in missing0
    assert "KILL_SWITCH_OFF" in missing0


def test_intent_id_format() -> None:
    intent = ne.native_intent_id(
        strategy_id="strat-1",
        strategy_version="1.0.0",
        event_seq=10,
        intent_seq=1,
    )
    assert intent == "strat-1:1.0.0:10:1"


def test_native_default_quantity_supports_uncapped_and_optional_ceiling() -> None:
    assert ne.native_default_quantity(100_000.0, 50.0, None) == 2_000.0
    assert ne.native_default_quantity(100_000.0, 250.0, 200.0) == 200.0
    assert ne.native_default_quantity(1_000.0, 250.0, None) == 4.0
    assert ne.native_default_quantity(1_000.0, 0.0, None) == 0.0


def _fill(side: str, qty: float, price: float) -> Fill:
    return Fill(
        client_order_id="c1",
        broker_order_id=None,
        symbol="TEST",
        side=side,
        fill_qty=qty,
        fill_price=price,
        commission=0.0,
        timestamp="2026-01-01T00:00:00Z",
    )


def test_partial_close_preserves_long_entry_basis() -> None:
    ledger = PositionLedger(100_000.0)
    ledger.apply_fill(_fill("BUY", 10.0, 100.0))
    pos = ledger.apply_fill(_fill("SELL", 4.0, 110.0))
    assert (pos.quantity, pos.avg_price) == (6.0, 100.0)
    assert pos.realized_pnl == pytest.approx(40.0)
    assert pos.unrealized(120.0) == pytest.approx(120.0)


def test_partial_cover_preserves_short_entry_basis() -> None:
    ledger = PositionLedger(100_000.0)
    ledger.apply_fill(_fill("SELL", 10.0, 100.0))
    pos = ledger.apply_fill(_fill("BUY", 4.0, 90.0))
    assert (pos.quantity, pos.avg_price) == (-6.0, 100.0)
    assert pos.realized_pnl == pytest.approx(40.0)
    assert pos.unrealized(95.0) == pytest.approx(30.0)


def test_full_close_zeroes_basis() -> None:
    ledger = PositionLedger(100_000.0)
    ledger.apply_fill(_fill("BUY", 10.0, 100.0))
    pos = ledger.apply_fill(_fill("SELL", 10.0, 110.0))
    assert (pos.quantity, pos.avg_price) == (0.0, 0.0)
    assert pos.realized_pnl == pytest.approx(100.0)
    assert pos.flat


def test_reversal_sets_new_side_entry_price() -> None:
    ledger = PositionLedger(100_000.0)
    ledger.apply_fill(_fill("BUY", 10.0, 100.0))
    pos = ledger.apply_fill(_fill("SELL", 15.0, 110.0))
    assert (pos.quantity, pos.avg_price) == (-5.0, 110.0)
    assert pos.realized_pnl == pytest.approx(100.0)


def test_same_side_addition_keeps_weighted_average() -> None:
    ledger = PositionLedger(100_000.0)
    ledger.apply_fill(_fill("BUY", 10.0, 100.0))
    pos = ledger.apply_fill(_fill("BUY", 10.0, 120.0))
    assert (pos.quantity, pos.avg_price) == (20.0, 110.0)


def test_native_library_is_freshly_built() -> None:
    loaded = Path(ne._lib._name).resolve()
    override = os.environ.get("VAYREN_NATIVE_LIB", "").strip()
    if override:
        assert loaded == Path(override).expanduser().resolve()
    source = ROOT / "crates" / "vayren-core" / "src" / "lib.rs"
    assert loaded.stat().st_mtime >= source.stat().st_mtime, (
        "loaded native library is older than its Rust source; rebuild with "
        "`python tools/build_rust.py`"
    )
