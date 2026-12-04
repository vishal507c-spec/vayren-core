"""Checkpoint ownership at the live-service boundary.

An idle/read-only reconciliation session is execution-only: it may refresh
orders/fills/positions but must never persist empty candle windows, seen
progress, or strategy attribution over the strategy-owning checkpoint.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.services.live_trading_service import LiveTradingService

DAY = "2026-12-04"
SYMBOL = "NSE:KAYNES"


def _service(tmp_path: Path) -> LiveTradingService:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return LiveTradingService(data_dir)


def _authoritative_checkpoint() -> dict[str, Any]:
    bars = [
        {
            "symbol": SYMBOL,
            "open": 100.0,
            "high": 110.0,
            "low": 100.0,
            "close": 109.0,
            "volume": 1000,
            "timestamp": f"{DAY} 10:15:00",
            "bar_size": "30m",
        }
    ]
    return {
        "mode": "live",
        "checkpoint_seq": 7,
        "checkpoint_authoritative": True,
        "recovery": {"entry_block_reason": "", "rebuild_pending": False},
        "session_date": DAY,
        "windows": {"obr-c1c4:1.0": bars},
        "seen_candle_stamps": {SYMBOL: f"{DAY} 10:45:00"},
        "seen_candle_keys": [[SYMBOL, "30m", f"{DAY} 10:15:00"]],
        "strategy_positions": {SYMBOL: {"obr-c1c4": {"quantity": -1.0}}},
        "pending_strategy_attributions": {},
        "positions": [{"symbol": SYMBOL, "quantity": -1.0, "avg_price": 109.0}],
        "engine": {"orders": []},
    }


def test_execution_only_checkpoint_preserves_strategy_state(tmp_path: Path) -> None:
    service = _service(tmp_path)
    existing = _authoritative_checkpoint()
    service._save_symbol_checkpoint(SYMBOL, existing, authoritative=True)

    inspection = {
        "mode": "live",
        "checkpoint_seq": 8,  # recovered inspection session's next revision
        "session_date": DAY,
        "windows": {},  # context-less inspection session
        "seen_candle_stamps": {},
        "seen_candle_keys": [],
        "strategy_positions": {},
        "pending_strategy_attributions": {},
        "positions": [],
        "engine": {"orders": [{"client_order_id": "reconciled"}]},
    }
    service._save_symbol_checkpoint(SYMBOL, inspection, authoritative=False)

    stored = service._store.load()["checkpoints"][SYMBOL]
    assert stored["windows"] == existing["windows"]
    assert stored["seen_candle_stamps"] == existing["seen_candle_stamps"]
    assert stored["seen_candle_keys"] == existing["seen_candle_keys"]
    assert stored["strategy_positions"] == existing["strategy_positions"]
    assert stored["session_date"] == DAY
    assert stored["recovery"] == existing["recovery"]
    # Execution-owned data from reconciliation is allowed to update.
    assert stored["engine"] == inspection["engine"]
    assert stored["positions"] == []


def test_stale_inspection_snapshot_is_discarded(tmp_path: Path) -> None:
    service = _service(tmp_path)
    existing = _authoritative_checkpoint()
    service._save_symbol_checkpoint(SYMBOL, existing, authoritative=True)

    stale = dict(existing)
    stale["checkpoint_seq"] = 2
    stale["windows"] = {}
    stale["positions"] = [{"symbol": "NSE:STALE", "quantity": 1.0, "avg_price": 1.0}]

    service._save_symbol_checkpoint(SYMBOL, stale, authoritative=False)
    stored = service._store.load()["checkpoints"][SYMBOL]
    assert stored["checkpoint_seq"] == 7
    assert stored["windows"] == existing["windows"]
    assert stored["positions"] == existing["positions"]


def test_stale_authoritative_snapshot_is_also_discarded(tmp_path: Path) -> None:
    service = _service(tmp_path)
    current = _authoritative_checkpoint()
    current["checkpoint_seq"] = 9
    service._save_symbol_checkpoint(SYMBOL, current, authoritative=True)

    stale = _authoritative_checkpoint()  # seq 7
    stale["windows"] = {}
    service._save_symbol_checkpoint(SYMBOL, stale, authoritative=True)

    stored = service._store.load()["checkpoints"][SYMBOL]
    assert stored["checkpoint_seq"] == 9
    assert stored["windows"] == current["windows"]


def test_authoritative_live_write_still_replaces_execution_snapshot(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service._save_symbol_checkpoint(SYMBOL, _authoritative_checkpoint(), authoritative=True)

    live = _authoritative_checkpoint()
    live["checkpoint_seq"] = 8
    live["windows"] = {"obr-c1c4:1.0": []}
    live["seen_candle_keys"] = []
    service._save_symbol_checkpoint(SYMBOL, live, authoritative=True)

    stored = service._store.load()["checkpoints"][SYMBOL]
    assert stored["checkpoint_seq"] == 8
    assert stored["windows"] == {"obr-c1c4:1.0": []}


def test_execution_only_writes_do_not_ratchet_revision(tmp_path: Path) -> None:
    """Idle reconciles must not starve the strategy's next checkpoint."""
    service = _service(tmp_path)
    service._save_symbol_checkpoint(SYMBOL, _authoritative_checkpoint(), authoritative=True)

    inspection = {
        "mode": "live",
        "checkpoint_seq": 8,
        "session_date": DAY,
        "windows": {},
        "seen_candle_stamps": {},
        "seen_candle_keys": [],
        "positions": [],
        "engine": {"orders": []},
    }
    for seq in range(8, 13):  # recurring idle reconciliation
        inspection["checkpoint_seq"] = seq
        service._save_symbol_checkpoint(SYMBOL, inspection, authoritative=False)

    stored = service._store.load()["checkpoints"][SYMBOL]
    assert stored["checkpoint_seq"] == 7
    assert stored["windows"]

    live = _authoritative_checkpoint()
    live["checkpoint_seq"] = 8
    live["windows"] = {"obr-c1c4:1.0": []}
    service._save_symbol_checkpoint(SYMBOL, live, authoritative=True)
    stored = service._store.load()["checkpoints"][SYMBOL]
    assert stored["checkpoint_seq"] == 8
    assert stored["windows"] == {"obr-c1c4:1.0": []}


def test_visible_reference_has_no_extra_bar_delay() -> None:
    from datetime import date

    from app.services.live_trading_service import _visible_reference_levels

    class _Engine:
        def __init__(self) -> None:
            self.refSet = True
            self.refHigh = 2817.0
            self.refLow = 2790.0
            self.candleCount = 2
            self.prev_date_key = date.fromisoformat(DAY)

    engine = _Engine()
    assert _visible_reference_levels(engine, date.fromisoformat(DAY)) == (2817.0, 2790.0)

    engine.candleCount = 1  # reference candle not closed yet
    assert _visible_reference_levels(engine, date.fromisoformat(DAY)) == (None, None)

    engine.candleCount = 2
    engine.prev_date_key = date.fromisoformat("2026-12-03")
    assert _visible_reference_levels(engine, date.fromisoformat(DAY)) == (None, None)
