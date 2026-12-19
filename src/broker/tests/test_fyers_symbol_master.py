"""FYERS symbol master: parsing, integrity, atomic cache, conditional fetch."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from broker.providers.fyers.symbol_master import (
    MIN_PLAUSIBLE_ROWS,
    cache_is_stale,
    load_tick_master,
    parse_symbol_master,
    refresh_symbol_master,
)


def _row(symbol: str, tick: str = "0.05", series: str = "EQ", day: str = "2026-12-18") -> str:
    # Verified positional layout: tick at index 4, ticker at index 9.
    return (
        f"101000000000001,{symbol} LTD,0,1,{tick},INE000A01001,0915-1530:,{day},,"
        f"NSE:{symbol}-{series},10,10,1,{symbol},1,-1.0,XX,101000000000001,None,1,2.9"
    )


def _payload(extra: list[str] | None = None, count: int = MIN_PLAUSIBLE_ROWS + 5) -> str:
    rows = [_row(f"SYM{i:05d}", "0.01") for i in range(count)]
    return "\n".join(rows + list(extra or [])) + "\n"


def test_parse_keeps_tick_and_identity() -> None:
    instruments, rejected, conflicts = parse_symbol_master(
        _payload([_row("KEC", "0.05"), _row("RELIANCE", "0.1")])
    )
    assert rejected == 0 and conflicts == ()
    assert instruments["KEC"].tick_size == 0.05
    assert instruments["KEC"].ticker == "NSE:KEC-EQ"
    assert instruments["KEC"].series == "EQ"
    assert instruments["KEC"].trading_status == "TRADING"
    assert instruments["RELIANCE"].tick_size == 0.1


def test_invalid_rows_rejected_never_defaulted() -> None:
    instruments, rejected, _ = parse_symbol_master(
        _payload(
            [
                _row("BADTICK", "abc"),
                _row("ZEROTICK", "0"),
                "short,row",
            ]
        )
    )
    assert "BADTICK" not in instruments
    assert "ZEROTICK" not in instruments
    assert rejected >= 3


def test_conflicting_duplicate_eq_rows_excluded() -> None:
    """Same bare symbol, two EQ rows, different ticks -> conflict, excluded."""
    instruments, _rejected, conflicts = parse_symbol_master(
        _payload([_row("DUPE", "0.01"), _row("DUPE", "0.05")])
    )
    assert "DUPE" not in instruments
    assert "DUPE" in conflicts


def test_eq_series_preferred_over_trade_to_trade() -> None:
    instruments, _rejected, _conflicts = parse_symbol_master(
        _payload([_row("KEC", "0.05", series="BE"), _row("KEC", "0.05", series="EQ")])
    )
    assert instruments["KEC"].series == "EQ"
    be_only, _r, _c = parse_symbol_master(_payload([_row("XYZ", "0.05", series="BE")]))
    assert be_only["XYZ"].trading_status == "TRADE_TO_TRADE"


def test_literal_none_last_update_never_becomes_instrument_date(tmp_path: Path) -> None:
    """Regression (EC2 post-deploy): rows with the literal text ``None`` in
    the date column must not win the string sort and poison the cache date."""
    text = _payload(
        [
            _row("KEC", "0.05"),  # carries today's date (helper default)
            "9,NODATE LTD,0,1,0.01,INE999A01001,0915-1530:,None,,"
            "NSE:NODATE-EQ,10,10,1,NODATE,1,-1.0,XX,9,None,1,0.0",
        ]
    )
    instruments, _rej, _conf = parse_symbol_master(text)
    assert instruments["NODATE"].last_update == ""
    cache = tmp_path / "master.json"
    report = refresh_symbol_master(cache, fetch=lambda *_a, **_k: (text, {}))
    assert report["ok"] is True
    data = load_tick_master(cache)
    assert data is not None
    assert data["instrument_date"] != "None"
    assert data["instrument_date"] >= "2026-01-01"


def test_partial_payload_refused_not_cached(tmp_path: Path) -> None:
    cache = tmp_path / "master.json"
    report = refresh_symbol_master(cache, fetch=lambda *_a, **_k: ("only,one,row\n", {}))
    assert report["ok"] is False
    assert "validation failed" in report["error"]
    assert not cache.exists()


def test_refresh_writes_verified_cache_and_304_keeps_it(tmp_path: Path) -> None:
    cache = tmp_path / "master.json"
    report = refresh_symbol_master(
        cache, fetch=lambda *_a, **_k: (_payload([_row("KEC", "0.05")]), {"etag": "E1"})
    )
    assert report["ok"] is True and report["downloaded"] is True
    data = load_tick_master(cache)
    assert data is not None
    assert data["instruments"]["KEC"]["tick_size"] == 0.05
    assert data["source_etag"] == "E1"

    seen: dict[str, Any] = {}

    def _fetch(_url: str, *, etag: str = "", last_modified: str = ""):  # noqa: ARG001
        seen["etag"] = etag
        return None, {}

    report2 = refresh_symbol_master(cache, fetch=_fetch)
    assert seen["etag"] == "E1", "conditional request must send the stored validator"
    assert report2["ok"] is True and report2["skipped_reason"] == "not_modified"
    revalidated = load_tick_master(cache)
    assert revalidated["instruments"]["KEC"]["tick_size"] == 0.05  # type: ignore[index]
    assert revalidated.get("revalidated_at"), "304 must record revalidation evidence"  # type: ignore[union-attr]

    # A 304 with a corrupted cache is NOT a valid revalidation.
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["instruments"]["KEC"]["tick_size"] = 0.5
    cache.write_text(json.dumps(data), encoding="utf-8")
    report3 = refresh_symbol_master(cache, fetch=_fetch)
    assert report3["ok"] is False
    assert "integrity" in report3["error"]


def test_download_failure_keeps_previous_cache(tmp_path: Path) -> None:
    cache = tmp_path / "master.json"
    refresh_symbol_master(cache, fetch=lambda *_a, **_k: (_payload(), {}))
    before = cache.read_bytes()

    def _boom(*_a: Any, **_k: Any):
        raise OSError("network down")

    report = refresh_symbol_master(cache, fetch=_boom)
    assert report["ok"] is False
    assert "download failed" in report["error"]
    assert cache.read_bytes() == before, "failed refresh must never touch the cache"


def test_corrupt_cache_rejected_and_staleness_reported(tmp_path: Path) -> None:
    cache = tmp_path / "master.json"
    refresh_symbol_master(cache, fetch=lambda *_a, **_k: (_payload(), {}))
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["instruments"]["KEC"] = {"tick_size": 0.01}  # hand-edit -> checksum mismatch
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert load_tick_master(cache) is None
    assert cache_is_stale(None) is True
    good = {"instrument_date": datetime.now(UTC).date().isoformat()}
    assert cache_is_stale(good) is False
    # 4-day policy (weekend + one holiday + slack), never the old 7-day one.
    three_days = {"instrument_date": (datetime.now(UTC) - timedelta(days=3)).date().isoformat()}
    assert cache_is_stale(three_days) is False
    five_days = {"instrument_date": (datetime.now(UTC) - timedelta(days=5)).date().isoformat()}
    assert cache_is_stale(five_days) is True, "a week-old style cache must not be trusted"
    old = {"instrument_date": (datetime.now(UTC) - timedelta(days=30)).date().isoformat()}
    assert cache_is_stale(old) is True
