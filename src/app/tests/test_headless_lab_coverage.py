"""Lab coverage probe tests: the counts are real, and unmeasured is None.

The §02 `DATA COMPLETENESS` strip exists only when this command returned
counts. These tests pin that contract: the probe reads the store, reports what
it actually saw, and refuses to answer at all when there is nothing to
measure — because an empty answer is what keeps a fake `0%` bar off screen.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.headless import _lab_coverage  # noqa: E402
from app.services.market_data_service import MarketDataService  # noqa: E402


def _write_db(path: Path, stamps: list[str]) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL,"
        " high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.execute("CREATE TABLE non_trading(date_str TEXT, interval TEXT)")
    con.execute("CREATE TABLE history_boundaries(boundary_type TEXT)")
    con.executemany(
        "INSERT INTO ohlcv(candle_time, open, high, low, close, volume)"
        " VALUES (?, 10.0, 11.0, 9.0, 10.5, 100)",
        [(stamp,) for stamp in stamps],
    )
    con.commit()
    con.close()


@pytest.fixture()
def store(tmp_path: Path) -> MarketDataService:
    from strategy.instrument_registry import get_instrument_registry

    # Synthetic but KNOWN identities: the probe must resolve them through the
    # real registry, then report their real (possibly empty) bar counts. An
    # unresolved identity is a different, explicit failure — never "0 bars".
    registry = get_instrument_registry()
    for name in ("AAA", "BBB", "NOPE", *(f"S{index:03d}" for index in range(30))):
        registry.register_display(f"NSE:{name}")
    _write_db(
        tmp_path / "AAA.db",
        ["2019-09-19 09:15:00", "2019-09-19 09:30:00", "2026-08-18 09:15:00"],
    )
    # A second symbol that only starts in 2024 — it cannot cover a 2019 window.
    _write_db(tmp_path / "BBB.db", ["2024-01-02 09:15:00", "2024-01-02 09:30:00"])
    return MarketDataService(tmp_path)


def test_the_probe_reports_the_window_and_the_counts_it_measured(
    store: MarketDataService,
) -> None:
    result = _lab_coverage(
        store,
        ["AAA", "BBB"],
        "2019-09-19",
        "2026-08-18",
        "15m",
    )
    assert result is not None
    # The window travels with the counts: the Rust kernel derives the expected
    # bar count from it, so the two can never describe different ranges.
    assert result["start"] == "2019-09-19"
    assert result["end"] == "2026-08-18"
    assert result["timeframe"] == "15m"
    # The bar count belongs to ONE symbol, so the payload must name it — the
    # screen can never print it as a total for the whole selection.
    assert result["anchor"] == "AAA"
    assert result["symbols_total"] == 2
    # BBB starts in 2024: it still has bars inside a 2019–2026 window, so it
    # COVERS the window. A later listing is not a data defect.
    assert result["symbols_covering"] == 2
    # AAA really holds three bars in that window.
    assert result["bars_present"] == 3
    assert result["sampled"] is False


def test_a_symbol_outside_the_window_does_not_cover_it(store: MarketDataService) -> None:
    # BBB's only bars are in 2024, so a 2020 window excludes it entirely.
    result = _lab_coverage(store, ["AAA", "BBB"], "2019-09-19", "2020-01-01", "15m")
    assert result is not None
    assert result["symbols_covering"] == 1, "BBB has no bars before 2024"


def test_a_bounded_probe_says_so(store: MarketDataService) -> None:
    symbols = [f"S{index:03d}" for index in range(30)]
    result = _lab_coverage(store, symbols, "2019-09-19", "2026-08-18", "15m")
    assert result is not None
    # The selection is 30, the probe read 24 — and the answer must SAY that
    # rather than passing a partial count off as a complete one.
    assert result["symbols_total"] == 30
    assert result["symbols_probed"] == 24
    assert result["sampled"] is True


def test_an_explicit_full_scan_is_unbounded(store: MarketDataService) -> None:
    symbols = [f"S{index:03d}" for index in range(30)]
    result = _lab_coverage(store, symbols, "2019-09-19", "2026-08-18", "15m", full=True)
    assert result is not None
    assert result["symbols_probed"] == 30
    assert result["sampled"] is False


@pytest.mark.parametrize(
    ("symbols", "start", "end"),
    [
        ([], "2019-09-19", "2026-08-18"),
        (["AAA"], "", "2026-08-18"),
        (["AAA"], "2019-09-19", ""),
    ],
)
def test_nothing_to_measure_returns_nothing(
    store: MarketDataService, symbols: list[str], start: str, end: str
) -> None:
    assert _lab_coverage(store, symbols, start, end, "15m") is None


def test_no_repository_means_no_measurement() -> None:
    assert _lab_coverage(None, ["AAA"], "2019-09-19", "2026-08-18", "15m") is None


def test_a_symbol_with_no_database_is_skipped_not_counted(store: MarketDataService) -> None:
    result = _lab_coverage(store, ["AAA", "NOPE"], "2019-09-19", "2026-08-18", "15m")
    assert result is not None
    # The selection still counts as two; only AAA is known to cover the window.
    assert result["symbols_total"] == 2
    assert result["symbols_covering"] == 1


def test_union_and_common_date_bounds_ignore_missing_and_empty_stocks(tmp_path: Path) -> None:
    from strategy.instrument_registry import get_instrument_registry

    registry = get_instrument_registry()
    for name in ("OLDCO", "NEWIPO", "EMPTYDB", "UNIFORM1", "UNIFORM2"):
        registry.register_display(f"NSE:{name}")
    _write_db(
        tmp_path / "OLDCO.db",
        ["2016-06-10 09:15:00", "2026-12-24 15:15:00"],
    )
    _write_db(
        tmp_path / "NEWIPO.db",
        ["2022-11-22 09:15:00", "2026-12-24 15:15:00"],
    )
    _write_db(tmp_path / "EMPTYDB.db", [])
    _write_db(tmp_path / "UNIFORM1.db", ["2020-01-02 09:15:00", "2026-12-24 15:15:00"])
    _write_db(tmp_path / "UNIFORM2.db", ["2020-01-02 09:15:00", "2026-12-24 15:15:00"])
    svc = MarketDataService(tmp_path)

    mixed = _lab_coverage(svc, ["NEWIPO", "OLDCO", "EMPTYDB"], "2016-06-10", "2026-12-24", "30m")
    assert mixed is not None
    bounds = mixed["date_bounds"]
    assert bounds["union_start_date"] == "2016-06-10"
    assert bounds["union_end_date"] == "2026-12-24"
    assert bounds["common_start_date"] == "2022-11-22"
    assert bounds["common_end_date"] == "2026-12-24"
    assert bounds["limiting_start_symbol"] == "NEWIPO"
    assert bounds["has_common_overlap"] is True
    assert bounds["has_staggered_starts"] is True

    uniform = _lab_coverage(svc, ["UNIFORM1", "UNIFORM2"], "2020-01-02", "2026-12-24", "30m")
    assert uniform is not None
    ub = uniform["date_bounds"]
    assert ub["union_start_date"] == "2020-01-02"
    assert ub["common_start_date"] == "2020-01-02"
    assert ub["has_staggered_starts"] is False


def test_staggered_start_backtest_runs_full_union_without_fabricating_bars(
    tmp_path: Path,
) -> None:
    from datetime import date, timedelta

    from app.services.backtest_service import run_backtest
    from strategy.instrument_registry import get_instrument_registry

    data_dir = tmp_path / "data"
    strat_dir = tmp_path / "strats"
    data_dir.mkdir()
    strat_dir.mkdir()
    registry = get_instrument_registry()
    for name in ("STAGOLD", "STAGNEW"):
        registry.register_display(f"NSE:{name}")

    slots = [
        "09:15",
        "09:45",
        "10:15",
        "10:45",
        "11:15",
        "11:45",
        "12:15",
        "12:45",
        "13:15",
        "13:45",
        "14:15",
        "14:45",
        "15:15",
    ]

    def _write_obr_db(path: Path, start_d: date, num_days: int = 10) -> None:
        con = sqlite3.connect(str(path))
        con.execute(
            "CREATE TABLE ohlcv(candle_time TEXT PRIMARY KEY, open REAL NOT NULL,"
            " high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,"
            " volume INTEGER NOT NULL)"
        )
        rows = []
        d = start_d
        added = 0
        while added < num_days:
            if d.weekday() < 5:
                base = 100.0 + added * 0.1
                day_label = d.isoformat()
                for hm in slots:
                    if hm == "09:15":
                        o, h, lo, c = base, base + 1.0, base - 1.0, base
                    elif hm == "09:45":
                        o, h, lo, c = base, base + 0.5, base - 0.5, base
                    elif hm == "10:15":
                        o, h, lo, c = base, base + 0.8, base - 0.8, base
                    elif hm == "10:45":
                        o, h, lo, c = base, base + 0.6, base - 1.5, base - 1.0
                    elif hm == "11:15":
                        o, h, lo, c = base - 1.0, base + 0.7, base - 1.6, base - 1.55
                    elif hm == "11:45":
                        o, h, lo, c = base - 1.55, base + 0.9, base - 1.6, base + 0.85
                    else:
                        o, h, lo, c = base, base + 0.2, base - 0.2, base
                    rows.append((f"{day_label} {hm}:00", o, h, lo, c, 5000))
                added += 1
            d += timedelta(days=1)
        con.executemany(
            "INSERT INTO ohlcv(candle_time, open, high, low, close, volume)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
        con.close()

    _write_obr_db(data_dir / "STAGOLD.db", date(2016, 6, 10), 10)
    _write_obr_db(data_dir / "STAGNEW.db", date(2022, 11, 22), 10)

    combined = run_backtest(
        "OBR C1C4",
        ["STAGOLD", "STAGNEW"],
        "30m",
        "2016-06-10",
        "2026-12-24",
        1_000_000.0,
        "sell",
        data_dir,
        strat_dir,
    )
    old_only = run_backtest(
        "OBR C1C4",
        ["STAGOLD"],
        "30m",
        "2016-06-10",
        "2016-06-30",
        1_000_000.0,
        "sell",
        data_dir,
        strat_dir,
    )
    new_only = run_backtest(
        "OBR C1C4",
        ["STAGNEW"],
        "30m",
        "2022-11-22",
        "2022-12-15",
        1_000_000.0,
        "sell",
        data_dir,
        strat_dir,
    )

    def _sig(trades: list[dict]) -> list[tuple]:
        return [(t["entry_time"], t["entry_px"], t["exit_time"], t["exit_px"]) for t in trades]

    old_trades = [t for t in combined["trades"] if t["symbol"] == "STAGOLD"]
    new_trades = [t for t in combined["trades"] if t["symbol"] == "STAGNEW"]
    assert old_trades and new_trades
    assert all(t["entry_time"].startswith("2016-") for t in old_trades)
    assert all(t["entry_time"].startswith("2022-") for t in new_trades)
    assert _sig(old_trades) == _sig(old_only["trades"])
    assert _sig(new_trades) == _sig(new_only["trades"])
    assert len(combined["ranking"]) == 2
    assert combined["metrics"]["total_trades"] == len(old_trades) + len(new_trades)
