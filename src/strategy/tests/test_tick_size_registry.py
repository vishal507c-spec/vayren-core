"""Dynamic tick sizes from the official symbol master (no hardcoded 0.01)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from strategy.instrument_master import (  # noqa: E402
    MIN_PLAUSIBLE_EQUITIES,
    TickSizeRegistry,
    load_tick_sizes,
    parse_instrument_rows,
    refresh_catalog,
)

HEADER = (
    "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
    "tick_size,lot_size,instrument_type,segment,exchange"
)


def _payload(extra: list[str], count: int = MIN_PLAUSIBLE_EQUITIES + 5) -> str:
    rows = [f"{i},{i},EQ{i:05d},NAME {i},0,,0,0.05,1,EQ,NSE,NSE" for i in range(count)]
    return "\n".join([HEADER, *rows, *extra]) + "\n"


def test_parse_reads_tick_sizes_from_master():
    symbols, ticks, _rejected = parse_instrument_rows(
        _payload(["1,1,KEC,KEC LTD,0,,0,0.01,1,EQ,NSE,NSE"])
    )
    assert "KEC" in symbols
    assert ticks["KEC"] == 0.01
    assert ticks["EQ00000"] == 0.05


def test_missing_or_invalid_tick_is_absent_never_defaulted():
    text = _payload(
        [
            "1,1,BADTICK,BAD,0,,0,abc,1,EQ,NSE,NSE",
            "2,2,NOTICK,NOT,0,,0,,1,EQ,NSE,NSE",
            "3,3,ZEROTICK,ZERO,0,,0,0,1,EQ,NSE,NSE",
        ]
    )
    _symbols, ticks, _ = parse_instrument_rows(text)
    assert "BADTICK" not in ticks
    assert "NOTICK" not in ticks
    assert "ZEROTICK" not in ticks


def test_refresh_persists_ticks_and_registry_serves_them(tmp_path: Path) -> None:
    cache = tmp_path / "nse_equity_master.json"
    refresh_catalog(cache, fetch=lambda: _payload(["1,1,KEC,KEC LTD,0,,0,0.01,1,EQ,NSE,NSE"]))
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["ticks"]["KEC"] == 0.01

    ticks, fetched_at = load_tick_sizes(cache)
    assert ticks["KEC"] == 0.01
    assert fetched_at

    registry = TickSizeRegistry(cache)
    assert registry.refresh() >= MIN_PLAUSIBLE_EQUITIES
    assert registry.tick_size("KEC") == 0.01
    assert registry.tick_size("NSE:KEC-EQ") == 0.01
    assert registry.tick_size("UNKNOWN") is None


def test_registry_atomic_replacement_on_tick_change(tmp_path: Path) -> None:
    cache = tmp_path / "nse_equity_master.json"
    refresh_catalog(cache, fetch=lambda: _payload(["1,1,KEC,KEC LTD,0,,0,0.01,1,EQ,NSE,NSE"]))
    registry = TickSizeRegistry(cache)
    registry.refresh()
    assert registry.tick_size("KEC") == 0.01
    # Exchange changes KEC tick size; a refresh swaps the whole mapping.
    refresh_catalog(cache, fetch=lambda: _payload(["1,1,KEC,KEC LTD,0,,0,0.05,1,EQ,NSE,NSE"]))
    registry.refresh()
    assert registry.tick_size("KEC") == 0.05
    assert registry.status()["version"] == 2


def test_legacy_cache_without_ticks_yields_empty_map(tmp_path: Path) -> None:
    cache = tmp_path / "nse_equity_master.json"
    cache.write_text(
        json.dumps(
            {
                "kind": "vayren.nse_equity_master",
                "version": 1,
                "source": "kite-instruments-nse",
                "fetched_at": "2026-12-01T00:00:00+00:00",
                "symbols": [f"EQ{i:05d}" for i in range(MIN_PLAUSIBLE_EQUITIES + 1)],
            }
        ),
        encoding="utf-8",
    )
    ticks, fetched_at = load_tick_sizes(cache)
    assert ticks == {}
    assert fetched_at == "2026-12-01T00:00:00+00:00"
    registry = TickSizeRegistry(cache)
    registry.refresh()
    assert registry.tick_size("EQ00001") is None  # fail-closed, no 0.01 default


def test_tick_lookup_is_fast(tmp_path: Path) -> None:
    import time

    cache = tmp_path / "nse_equity_master.json"
    refresh_catalog(cache, fetch=_payload_of_rows)
    registry = TickSizeRegistry(cache)
    registry.refresh()
    t0 = time.perf_counter()
    for _ in range(10_000):
        registry.tick_size("EQ00500")
    per_lookup_ms = (time.perf_counter() - t0) / 10_000 * 1000
    assert per_lookup_ms < 0.01, f"tick lookup too slow: {per_lookup_ms:.5f} ms"


def _payload_of_rows() -> str:
    return _payload([])
