"""Canonical market-data adapter tests (tmp SQLite fixtures, real schema)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.services.market_data_service import (  # noqa: E402
    MarketDataError,
    MarketDataService,
    Quote,
    resolve_data_dir,
)


def _write_db(path: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL,"
        " high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.execute("CREATE TABLE non_trading(date_str TEXT, interval TEXT)")
    con.execute("CREATE TABLE history_boundaries(boundary_type TEXT)")
    con.executemany(
        "INSERT INTO ohlcv(candle_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


def _bars_15m(day: str, closes: list[float]) -> list[tuple]:
    rows = []
    for index, close in enumerate(closes):
        hour = 9 + (15 * (index + 1)) // 60
        minute = (15 * (index + 1)) % 60
        stamp = f"{day} {hour:02d}:{minute:02d}:00"
        rows.append((stamp, close - 1.0, close + 1.0, close - 2.0, close, 1000 + index))
    return rows


@pytest.fixture()
def store(tmp_path: Path) -> Path:
    _write_db(
        tmp_path / "AAA.db",
        _bars_15m("2026-01-05", [10.0, 11.0, 12.0, 13.0]),
    )
    _write_db(
        tmp_path / "BBB.db",
        _bars_15m("2026-01-05", [20.0, 21.0]),
    )
    (tmp_path / "notes.txt").write_text("not a database", encoding="utf-8")
    broken = tmp_path / "BROKEN.db"
    broken.write_text("not sqlite", encoding="utf-8")
    return tmp_path


def test_resolve_prefers_env_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VAYREN_DATA_DIR", str(tmp_path))
    assert resolve_data_dir() == tmp_path
    assert resolve_data_dir(tmp_path) == tmp_path
    # A missing EXPLICIT dir fails closed: silently serving a different store's
    # candles (env/legacy/home) is the worse bug — a typo'd --data-dir must
    # never answer with someone else's data.
    monkeypatch.delenv("VAYREN_DATA_DIR")
    with pytest.raises(MarketDataError):
        resolve_data_dir(tmp_path / "missing-dir-xyz")
    # With no explicit dir the fallback chain still resolves.
    assert resolve_data_dir() != (tmp_path / "missing-dir-xyz")


def test_discovery_lists_real_symbols_and_skips_invalid(store: Path) -> None:
    service = MarketDataService(store)
    assert service.list_symbols() == ["AAA", "BBB"]
    report = service.discovery_report()
    assert report.valid_sources == 2
    assert any(name == "BROKEN.db" for name, _ in report.skipped)


def test_base_bars_normalize_to_canonical_shape(store: Path) -> None:
    service = MarketDataService(store)
    bars = service.get_bars("AAA")
    assert len(bars) == 4
    assert [b.timestamp for b in bars] == sorted(b.timestamp for b in bars)
    first = bars[0]
    assert first.symbol == "AAA"
    assert first.open == 9.0
    assert first.close == 10.0
    assert first.volume == 1000


def test_invalid_rows_are_skipped_not_fatal(tmp_path: Path) -> None:
    _write_db(
        tmp_path / "AAA.db",
        [
            ("2026-01-05 09:30:00", 10.0, 11.0, 9.0, 10.5, 100),
            ("bad-stamp", 10.0, 11.0, 9.0, 10.5, 100),
            ("2026-01-05 09:45:00", -1.0, 11.0, 9.0, 10.5, 100),
            ("2026-01-05 10:00:00", 10.0, 9.0, 11.0, 10.5, 100),
            ("2026-01-05 10:15:00", 10.0, 11.0, 9.0, 10.5, None),
        ],
    )
    service = MarketDataService(tmp_path)
    bars = service.get_bars("AAA")
    assert [b.timestamp for b in bars] == [
        "2026-01-05 09:30:00",
        "2026-01-05 10:15:00",
    ]
    assert bars[1].volume == 0


def test_timeframe_aggregation_uses_kernel(store: Path) -> None:
    service = MarketDataService(store)
    assert service.base_timeframe("AAA") == "15m"
    assert "30m" in service.available_timeframes("AAA")
    bars = service.get_bars("AAA", "30m")
    assert len(bars) == 2
    assert bars[0].open == 9.0
    assert bars[0].close == 11.0
    assert bars[0].high == 12.0
    assert bars[0].low == 8.0
    assert bars[0].volume == 2001


def test_unsupported_timeframe_is_actionable(store: Path) -> None:
    service = MarketDataService(store)
    with pytest.raises(MarketDataError, match="Unsupported timeframe"):
        service.get_bars("AAA", "9x")


def test_unknown_symbol_is_actionable(store: Path) -> None:
    service = MarketDataService(store)
    with pytest.raises(MarketDataError, match="No database found"):
        service.get_bars("ZZZ")


def test_date_filtering(store: Path) -> None:
    service = MarketDataService(store)
    bars = service.get_bars("AAA", start="2026-01-05", end="2026-01-05")
    assert len(bars) == 4
    assert service.get_bars("AAA", start="2026-01-06", end="2026-01-07") == ()
    with pytest.raises(MarketDataError, match="after"):
        service.get_bars("AAA", start="2026-01-07", end="2026-01-06")


def test_quotes_and_ranges(store: Path) -> None:
    service = MarketDataService(store)
    quotes = {q.symbol: q for q in service.get_quotes(["AAA", "BBB", "ZZZ"])}
    assert quotes["AAA"].price == 13.0
    assert quotes["AAA"].change_pct == pytest.approx(100.0 * (13.0 - 12.0) / 12.0)
    assert quotes["AAA"].trend == (10.0, 11.0, 12.0, 13.0)
    assert isinstance(quotes["ZZZ"], Quote)
    assert quotes["ZZZ"].price is None
    assert quotes["ZZZ"].trend == ()
    assert service.date_range("AAA") == ("2026-01-05", "2026-01-05")


def test_wal_revision_invalidates_get_bars_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "WALSYM.db"
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA wal_autocheckpoint=0;")
    con.execute(
        "CREATE TABLE ohlcv "
        "(candle_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.execute("INSERT INTO ohlcv VALUES ('2026-12-07 09:15:00', 100.0, 102.0, 99.0, 101.0, 500)")
    con.execute("INSERT INTO ohlcv VALUES ('2026-12-07 09:30:00', 101.0, 103.0, 100.0, 102.0, 600)")
    con.commit()
    con.close()

    service = MarketDataService(tmp_path)
    bars1 = service.get_bars("WALSYM", "15m", limit=10)
    assert len(bars1) == 2
    assert bars1[-1].close == 102.0

    # Commit another row inside WAL without checkpointing: cache MUST see the new WAL rev.
    wcon = sqlite3.connect(db_path)
    wcon.execute("PRAGMA wal_autocheckpoint=0;")
    wcon.execute(
        "INSERT INTO ohlcv VALUES ('2026-12-07 09:45:00', 102.0, 105.0, 101.5, 104.5, 900)"
    )
    wcon.commit()
    wcon.close()

    bars2 = service.get_bars("WALSYM", "15m", limit=10)
    assert len(bars2) == 3
    assert bars2[-1].close == 104.5
    assert bars2[-1].volume == 900


def test_bar_from_trusted_matches_validated_bar() -> None:
    """Fast-path construction is field-identical to validated Bar (loader-trusted)."""
    from market import Bar

    kwargs = {
        "symbol": "AAA",
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "volume": 1000,
        "timestamp": "2026-01-05 09:15:00",
        "bar_size": "30m",
        "source": "zerodha-sqlite",
    }
    assert Bar.from_trusted(**kwargs) == Bar(**kwargs)
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):  # frozen contract still holds
        Bar.from_trusted(**kwargs).close = 1.0  # type: ignore[misc]


def test_disk_bars_cache_survives_new_instance(store: Path) -> None:
    """A fresh service instance serves the persisted window without re-reading SQL."""
    first = MarketDataService(store).get_bars("AAA", "15m")
    assert len(first) == 4
    assert list((store / ".bars_cache").glob("*.pkl"))

    second = MarketDataService(store).get_bars("AAA", "15m")
    assert second == first

    # DB change (size+mtime rev) must bust the persisted entry too.
    con = sqlite3.connect(str(store / "AAA.db"))
    con.execute("INSERT INTO ohlcv VALUES ('2026-01-05 10:30:00', 13.0, 14.0, 12.0, 13.5, 700)")
    con.commit()
    con.close()
    third = MarketDataService(store).get_bars("AAA", "15m")
    assert len(third) == 5
    assert third[-1].close == pytest.approx(13.5)
