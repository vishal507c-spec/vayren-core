"""Lab venue -> local store identity mapping (in-place fix verification).

The Lab receives canonical display identities (``NSE:AARTIIND``) from the
shared Universe, while the candle store is keyed on the bare ticker. These
tests pin that the CANONICAL resolver — not a blind ``split(":")`` — owns the
conversion, and that a resolution/read failure is never reported as "0 bars".
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.headless import _lab_coverage, _lab_store_symbol  # noqa: E402
from app.services.market_data_service import (  # noqa: E402
    MarketDataError,
    MarketDataService,
)
from strategy.instrument_registry import get_instrument_registry  # noqa: E402


def _store(tmp_path: Path, name: str) -> MarketDataService:
    registry = get_instrument_registry()
    registry.register_display(f"NSE:{name}")
    con = sqlite3.connect(str(tmp_path / f"{name}.db"))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL,"
        " high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.executemany(
        "INSERT INTO ohlcv(candle_time, open, high, low, close, volume)"
        " VALUES (?, 100.0, 101.0, 99.0, 100.5, 1000)",
        [
            ("2026-08-03 09:15:00",),
            ("2026-08-03 09:30:00",),
            ("2026-08-04 09:15:00",),
        ],
    )
    con.commit()
    con.close()
    return MarketDataService(tmp_path)


def test_prefixed_and_plain_identity_resolve_to_the_same_store_bars(tmp_path: Path) -> None:
    store = _store(tmp_path, "AARTIIND")
    prefixed, err1 = _lab_store_symbol("NSE:AARTIIND", tmp_path)
    plain, err2 = _lab_store_symbol("AARTIIND", tmp_path)
    assert err1 == err2 == ""
    assert prefixed == plain == "AARTIIND"
    # The old path sent the display identity straight into the reader and got
    # a hard MarketDataError; the mapped identity really returns the bars.
    try:
        store.get_bars("NSE:AARTIIND", "15m", start="2026-08-03", end="2026-08-04")
    except MarketDataError:
        pass
    else:
        raise AssertionError("raw display identity must not reach the SQLite reader")
    bars = store.get_bars(prefixed, "15m", start="2026-08-03", end="2026-08-04")
    assert len(bars) >= 3


def test_foreign_exchange_segment_and_unknown_are_explicit_errors(tmp_path: Path) -> None:
    _store(tmp_path, "AARTIIND")
    for raw in ("BSE:AARTIIND", "NSE:FNO:AARTIIND", "NSE:NOTREALXYZ", "AARTIINDWITHOUTDB"):
        bare, error = _lab_store_symbol(raw, tmp_path)
        assert bare == "", raw
        assert error, raw


def test_coverage_counts_real_bars_when_data_is_present(tmp_path: Path) -> None:
    store = _store(tmp_path, "AARTIIND")
    result = _lab_coverage(
        store,
        ["NSE:AARTIIND"],
        "2026-08-03",
        "2026-08-04",
        "15m",
        data_dir=tmp_path,
    )
    assert result is not None
    assert result["anchor"] == "AARTIIND"
    assert result["bars_present"] >= 3
    assert result["resolution_errors"] == []
    assert result["read_errors"] == []


def test_unresolved_identity_is_not_reported_as_zero_bars(tmp_path: Path) -> None:
    store = _store(tmp_path, "AARTIIND")
    result = _lab_coverage(
        store,
        ["NSE:NOTREALXYZ"],
        "2026-08-03",
        "2026-08-04",
        "15m",
        data_dir=tmp_path,
    )
    assert result is not None
    assert result["symbols_probed"] == 0
    assert result["resolution_errors"], "unresolved identity must be an explicit error"
    assert result["bars_present"] == 0


def test_read_error_is_separate_from_a_genuine_zero_bar_result(tmp_path: Path) -> None:
    registry = get_instrument_registry()
    registry.register_display("NSE:CORRUPTDB")
    (tmp_path / "CORRUPTDB.db").write_bytes(b"not a sqlite database")
    store = MarketDataService(tmp_path)
    result = _lab_coverage(
        store,
        ["NSE:CORRUPTDB"],
        "2026-08-03",
        "2026-08-04",
        "15m",
        data_dir=tmp_path,
    )
    assert result is not None
    assert result["resolution_errors"] == []
    assert result["read_errors"], "a broken store must report a read error"
