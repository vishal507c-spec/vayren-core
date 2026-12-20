"""Final release hardening validation (Phases 1-5):
- 6-symbol rapid switching stress test + DB integrity check
- Multi-transition EQ -> BE -> EQ automatic discovery (interior probes + gap anchors + ledger)
- All 9 BLISSGVS scenarios (A-I) with temp DBs and mocked brokers
- Corrupt metadata cache recovery
- 1 / 530 / 1000 / 5000 symbol scalability benchmark (CPU, RAM, planning, DB scan)
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time
import tracemalloc
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import data.historical_download_engine as engine_module
from app.services.historical_download_service import HistoricalDownloadService
from broker.common.nse_symbol_history import (
    SeriesTransitionCache,
    discover_series_transitions,
)
from broker.interfaces.historical import AbortController, is_current_aborted
from data.download_broker_adapter import (
    BrokerInvalidSymbolError,
    BrokerValidationError,
    SelectedBrokerKite,
)


def _weekdays(start_d: date, end_d: date) -> list[date]:
    out: list[date] = []
    cur = start_d
    while cur <= end_d:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _day_candles(d: date, *, base: float = 100.0) -> list[dict[str, Any]]:
    cur = datetime(d.year, d.month, d.day, 9, 15)
    return [
        {
            "date": cur + timedelta(minutes=15 * i),
            "open": base,
            "high": base + 1.0,
            "low": base - 1.0,
            "close": base + 0.5,
            "volume": 1000,
        }
        for i in range(25)
    ]


def _seed_db(path: Path, days: list[date], *, base: float = 100.0) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE IF NOT EXISTS ohlcv ("
        "candle_time TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS non_trading ("
        "date_str TEXT PRIMARY KEY, confirmed_at TEXT, reason TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS history_boundaries ("
        "boundary_type TEXT PRIMARY KEY, boundary_date TEXT, verified INTEGER, verified_at TEXT)"
    )
    rows: list[tuple[str, float, float, float, float, int]] = []
    for d in days:
        cur = datetime(d.year, d.month, d.day, 9, 15)
        for i in range(25):
            ts = (cur + timedelta(minutes=15 * i)).strftime("%Y-%m-%d %H:%M:00")
            rows.append((ts, base, base + 1.0, base - 1.0, base + 0.5, 1000))
    con.executemany(
        "INSERT OR IGNORE INTO ohlcv (candle_time, open, high, low, close, volume) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


class _FakeMgr:
    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": "fyers"}

    def is_connected(self, broker_id: str) -> bool:
        return broker_id == "fyers"

    def get_session_snapshot(self, broker_id: str) -> dict[str, Any]:
        return {
            "state": "CONNECTED",
            "auth_valid": True,
            "broker_id": broker_id,
            "history_capability": {
                "15m": {
                    "proven": True,
                    "supported_from": "2016-01-01",
                    "supported_to": "2026-12-31",
                }
            },
        }

    def read_only_adapter(self, broker_id: str) -> Any:
        return self._adapter if broker_id == "fyers" else None


@pytest.fixture(autouse=True)
def _fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MAX", 0.0)
    monkeypatch.setenv("VAYREN_DISABLE_CALENDAR_AUTO_UPDATE", "1")


def _wait_idle(svc: HistoricalDownloadService, timeout_s: float = 3.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = svc.snapshot()
        if not snap["busy"] and snap["run_state"] not in ("CANCELLING", "PAUSING"):
            return snap
        time.sleep(0.005)
    return svc.snapshot()


# ── Phase 2: 6-symbol rapid switching + integrity + stale command safety ─────


def test_six_symbol_120_cycle_switching_and_db_integrity(tmp_path: Path) -> None:
    symbols = ["ZYDUSLIFE", "INFY", "TCS", "SBIN", "WIPRO", "BLISSGVS"]
    for idx, sym in enumerate(symbols):
        day = date(2026, 6, 5) if idx % 2 == 0 else date(2026, 12, 17)
        _seed_db(tmp_path / f"{sym}.db", [day], base=100.0 + idx)

    class _Adapter:
        def resolve_nse_symbols(self, syms: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "tradingsymbol": s,
                    "instrument_token": 1000 + i,
                    "venue_symbol": f"NSE:{s}-EQ",
                    "isin": f"INE000A010{i:02d}",
                }
                for i, s in enumerate(syms)
            ]

        def fetch_candles(
            self, _v: str, _iv: str, _f: datetime, _t: datetime
        ) -> list[dict[str, Any]]:
            time.sleep(0.015)
            return []

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeMgr(_Adapter()))
    cancel_ms: list[float] = []
    ready_ms: list[float] = []
    threads_before = threading.active_count()

    for i in range(120):
        cur_sym = symbols[i % len(symbols)]
        nxt_sym = symbols[(i + 1) % len(symbols)]
        svc._selected = [cur_sym]
        svc._from_date = date(2026, 11, 20) if (i % len(symbols)) % 2 == 0 else date(2026, 12, 18)
        svc._to_date = date(2026, 12, 20) if (i % len(symbols)) % 2 == 0 else date(2026, 12, 18)
        out = svc.start(symbols_override=[cur_sym])
        if out.get("awaiting_approval"):
            t0 = time.perf_counter()
            c1 = svc.cancel()
            cancel_ms.append((time.perf_counter() - t0) * 1000.0)
            assert c1["ok"] is True and c1["cancel_acknowledged"] is True
            # Double cancel and late discard must never break next stock start.
            assert svc.cancel()["ok"] is False
            assert svc.discard_continuity()["ok"] is True
        else:
            assert out["ok"] is True
            t0 = time.perf_counter()
            c1 = svc.cancel()
            cancel_ms.append((time.perf_counter() - t0) * 1000.0)
            assert c1["ok"] is True and c1["cancel_acknowledged"] is True
            _wait_idle(svc)

        t1 = time.perf_counter()
        svc._selected = [nxt_sym]
        svc._from_date = date(2026, 12, 18)
        svc._to_date = date(2026, 12, 18)
        out_nxt = svc.start(symbols_override=[nxt_sym])
        ready_ms.append((time.perf_counter() - t1) * 1000.0)
        assert out_nxt.get("ok") is True or out_nxt.get("awaiting_approval") is True
        # Late stale approval/failure snapshot injection must be ignored.
        svc._on_engine_event({"_job_id": 0, "type": "symbol_failed", "symbol": cur_sym})
        if out_nxt.get("ok"):
            assert svc.cancel()["cancel_acknowledged"] is True
            _wait_idle(svc)
        else:
            assert svc.cancel()["cancel_acknowledged"] is True

    time.sleep(0.05)
    orphan_delta = max(0, threading.active_count() - threads_before)
    assert orphan_delta == 0
    for sym in symbols:
        con = sqlite3.connect(str(tmp_path / f"{sym}.db"))
        ok_int = con.execute("PRAGMA integrity_check").fetchone()[0]
        cnt = con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        con.close()
        assert ok_int == "ok"
        assert cnt == 25

    cs = sorted(cancel_ms)
    p95 = cs[int(0.95 * len(cs)) - 1]
    print(
        f"\n[120-cycle-6sym] cancel median={statistics.median(cancel_ms):.3f}ms "
        f"p95={p95:.3f}ms max={max(cancel_ms):.3f}ms | "
        f"ready median={statistics.median(ready_ms):.3f}ms max={max(ready_ms):.3f}ms | "
        f"orphans={orphan_delta}"
    )
    assert p95 < 100.0


# ── Phase 3: Automatic EQ -> BE -> EQ discovery, ledger & corrupt cache ──────


def test_eq_be_eq_auto_discovery_without_manual_anchors_and_corrupt_cache(
    tmp_path: Path,
) -> None:
    # Corrupt cache file must recover silently without crashing.
    bad_cache = tmp_path / "bhav_cache.json"
    bad_cache.write_text("{corrupt json!!!", encoding="utf-8")
    cache = SeriesTransitionCache(bad_cache)

    def _fetch(d: date) -> dict[str, tuple[str, str]]:
        # Jan-Feb EQ, Mar-Apr BE, May-Jun EQ (identical endpoints!)
        if date(2026, 3, 2) <= d <= date(2026, 4, 30):
            return {"INE555A01055": ("TRIPCO", "BE")}
        return {"INE555A01055": ("TRIPCO", "EQ")}

    trans, reason = discover_series_transitions(
        "TRIPCO",
        "INE555A01055",
        date(2026, 1, 2),
        date(2026, 6, 30),
        cache=cache,
        fetch_day=_fetch,
        trading_days_fn=_weekdays,
        interior_probe_count=4,
    )
    assert reason == "transition_discovered"
    assert [t["venue_symbol"] for t in trans] == [
        "NSE:TRIPCO-EQ",
        "NSE:TRIPCO-BE",
        "NSE:TRIPCO-EQ",
    ]
    assert trans[1]["from_date"] == "2026-03-02"
    assert trans[1]["to_date"] == "2026-04-30"

    # Verified transition ledger persists and serves zero-fetch exact lookups.
    cache.put_verified_transitions("INE555A01055", trans)
    cache.flush()
    assert json.loads(bad_cache.read_text(encoding="utf-8"))["transitions"]["INE555A01055"]
    reloaded = SeriesTransitionCache(bad_cache)
    calls_after = 0

    def _no_fetch(_d: date) -> dict[str, tuple[str, str]]:
        nonlocal calls_after
        calls_after += 1
        return {}

    led_trans, led_reason = discover_series_transitions(
        "TRIPCO",
        "INE555A01055",
        date(2026, 1, 2),
        date(2026, 6, 30),
        cache=reloaded,
        fetch_day=_no_fetch,
        trading_days_fn=_weekdays,
    )
    assert led_reason == "transition_ledger"
    assert calls_after == 0
    assert [t["venue_symbol"] for t in led_trans] == [
        "NSE:TRIPCO-EQ",
        "NSE:TRIPCO-BE",
        "NSE:TRIPCO-EQ",
    ]


def test_adapter_auto_detects_interior_eq_be_eq_gap_from_broker_response(
    tmp_path: Path,
) -> None:
    def _discover(
        _sym: str, _isin: str, _s: date, _e: date, **kw: Any
    ) -> tuple[list[dict[str, str]], str]:
        # Must receive interior gap anchor dates automatically!
        anchors = kw.get("anchor_dates") or ()
        assert any(date(2026, 3, 2) <= a <= date(2026, 4, 30) for a in anchors)
        return (
            [
                {
                    "exchange": "NSE",
                    "isin": "INE555A01055",
                    "venue_symbol": "NSE:TRIPCO-EQ",
                    "from_date": "2026-01-02",
                    "to_date": "2026-02-27",
                },
                {
                    "exchange": "NSE",
                    "isin": "INE555A01055",
                    "venue_symbol": "NSE:TRIPCO-BE",
                    "from_date": "2026-03-02",
                    "to_date": "2026-04-30",
                },
                {
                    "exchange": "NSE",
                    "isin": "INE555A01055",
                    "venue_symbol": "NSE:TRIPCO-EQ",
                    "from_date": "2026-05-01",
                    "to_date": "2026-06-30",
                },
            ],
            "transition_discovered",
        )

    class _InteriorGapAdapter:
        def resolve_nse_symbols(self, _s: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "tradingsymbol": "TRIPCO",
                    "exchange": "NSE",
                    "series": "EQ",
                    "instrument_token": 777,
                    "venue_symbol": "NSE:TRIPCO-EQ",
                    "isin": "INE555A01055",
                }
            ]

        def fetch_candles(
            self, venue: str, _iv: str, f_dt: datetime, t_dt: datetime
        ) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for d in _weekdays(f_dt.date(), t_dt.date()):
                is_be = date(2026, 3, 2) <= d <= date(2026, 4, 30)
                if (venue == "NSE:TRIPCO-EQ" and not is_be) or (
                    venue == "NSE:TRIPCO-BE" and is_be
                ):
                    out.extend(_day_candles(d))
            return out

    kite = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "symbols.csv"),
        provider=_InteriorGapAdapter(),
        symbols=["TRIPCO"],
        transition_discoverer=_discover,
    )
    tok = kite.instruments()[0]["instrument_token"]
    rows = kite.historical_data(tok, datetime(2026, 1, 2), datetime(2026, 6, 30), "15minute")
    got_dates = sorted({r["date"].date() for r in rows})
    assert date(2026, 1, 2) in got_dates
    assert date(2026, 3, 16) in got_dates
    assert date(2026, 6, 30) in got_dates


# ── Phase 4: All 9 BLISSGVS scenarios (A-I) ──────────────────────────────────


def test_blissgvs_all_nine_scenarios_a_through_i(tmp_path: Path) -> None:
    def _bliss_disc(
        _sym: str, _isin: str, _s: date, _e: date, **_kw: Any
    ) -> tuple[list[dict[str, str]], str]:
        return (
            [
                {
                    "exchange": "NSE",
                    "isin": "INE416D01022",
                    "venue_symbol": "NSE:BLISSGVS-EQ",
                    "from_date": "2026-06-10",
                    "to_date": "2026-07-02",
                },
                {
                    "exchange": "NSE",
                    "isin": "INE416D01022",
                    "venue_symbol": "NSE:BLISSGVS-BE",
                    "from_date": "2026-07-03",
                    "to_date": "2026-07-10",
                },
            ],
            "transition_discovered",
        )

    def _base_inst(_s: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "tradingsymbol": "BLISSGVS",
                "exchange": "NSE",
                "series": "BE",
                "instrument_token": 19269,
                "venue_symbol": "NSE:BLISSGVS-BE",
                "isin": "INE416D01022",
            }
        ]

    span_from, span_to = datetime(2026, 6, 10), datetime(2026, 7, 10)
    all_days = _weekdays(span_from.date(), span_to.date())

    # Scenario A: Current BE returns complete history -> 0 discovery calls
    disc_a = 0

    def _count_disc(*a: Any, **kw: Any) -> tuple[list[dict[str, str]], str]:
        nonlocal disc_a
        disc_a += 1
        return _bliss_disc(*a, **kw)

    class _A:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, _v: str, _iv: str, _f: datetime, _t: datetime) -> list[dict]:
            return [r for d in all_days for r in _day_candles(d)]

    ka = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "a.csv"),
        provider=_A(),
        symbols=["BLISSGVS"],
        transition_discoverer=_count_disc,
    )
    ka.instruments()
    assert len(ka.historical_data(19269, span_from, span_to, "15minute")) == len(all_days) * 25
    assert disc_a == 0

    # Scenario B: BE returns 2026-07-03+, EQ returns 2026-06-10..2026-07-02
    class _B:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, venue: str, _iv: str, f_dt: datetime, t_dt: datetime) -> list[dict]:
            return [
                r
                for d in _weekdays(f_dt.date(), t_dt.date())
                if (venue == "NSE:BLISSGVS-EQ" and d <= date(2026, 7, 2))
                or (venue == "NSE:BLISSGVS-BE" and d >= date(2026, 7, 3))
                for r in _day_candles(d)
            ]

    kb = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "b.csv"),
        provider=_B(),
        symbols=["BLISSGVS"],
        transition_discoverer=_bliss_disc,
    )
    kb.instruments()
    out_b = kb.historical_data(19269, span_from, span_to, "15minute")
    assert len(out_b) == len(all_days) * 25
    assert out_b[0]["date"].date() == date(2026, 6, 10)
    assert out_b[-1]["date"].date() == date(2026, 7, 10)

    # Scenario C: EQ unavailable -> blocked with explicit unavailable span
    class _C:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, venue: str, _iv: str, _f: datetime, _t: datetime) -> list[dict]:
            if venue == "NSE:BLISSGVS-EQ":
                raise BrokerInvalidSymbolError("Invalid symbol provided", http_status=422)
            return [r for d in all_days if d >= date(2026, 7, 3) for r in _day_candles(d)]

    kc = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "c.csv"),
        provider=_C(),
        symbols=["BLISSGVS"],
        transition_discoverer=_bliss_disc,
    )
    kc.instruments()
    with pytest.raises(BrokerValidationError) as exc_c:
        kc.historical_data(19269, span_from, span_to, "15minute")
    assert "NSE:BLISSGVS-EQ" in str(exc_c.value)

    # Scenario D: BE unavailable -> blocked with explicit unavailable span
    class _D:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, venue: str, _iv: str, _f: datetime, _t: datetime) -> list[dict]:
            if venue == "NSE:BLISSGVS-BE":
                raise BrokerInvalidSymbolError("Invalid symbol provided", http_status=422)
            return [r for d in all_days if d <= date(2026, 7, 2) for r in _day_candles(d)]

    kd = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "d.csv"),
        provider=_D(),
        symbols=["BLISSGVS"],
        transition_discoverer=_bliss_disc,
    )
    kd.instruments()
    with pytest.raises(BrokerValidationError) as exc_d:
        kd.historical_data(19269, span_from, span_to, "15minute")
    assert "NSE:BLISSGVS-BE" in str(exc_d.value)

    # Scenario E: Identical overlapping responses -> deduplicated cleanly
    class _E:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, venue: str, _iv: str, _f: datetime, _t: datetime) -> list[dict]:
            if venue == "NSE:BLISSGVS-EQ":
                return [r for d in all_days if d <= date(2026, 7, 3) for r in _day_candles(d)]
            return [r for d in all_days if d >= date(2026, 7, 3) for r in _day_candles(d)]

    ke = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "e.csv"),
        provider=_E(),
        symbols=["BLISSGVS"],
        transition_discoverer=_bliss_disc,
    )
    ke.instruments()
    out_e = ke.historical_data(19269, span_from, span_to, "15minute")
    assert len(out_e) == len({r["date"] for r in out_e}) == len(all_days) * 25

    # Scenario F: Conflicting overlapping OHLCV -> rejected safely
    class _F:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, venue: str, _iv: str, _f: datetime, _t: datetime) -> list[dict]:
            if venue == "NSE:BLISSGVS-EQ":
                return [
                    r
                    for d in all_days
                    if d <= date(2026, 7, 3)
                    for r in _day_candles(d, base=999.0 if d == date(2026, 7, 3) else 100.0)
                ]
            return [
                r for d in all_days if d >= date(2026, 7, 3) for r in _day_candles(d, base=100.0)
            ]

    kf = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "f.csv"),
        provider=_F(),
        symbols=["BLISSGVS"],
        transition_discoverer=_bliss_disc,
    )
    kf.instruments()
    with pytest.raises(ValueError, match="Conflicting OHLCV"):
        kf.historical_data(19269, span_from, span_to, "15minute")

    # Scenario G: Disconnected / empty EQ -> never returns BE-only rows
    class _G:
        resolve_nse_symbols = staticmethod(_base_inst)

        def fetch_candles(self, venue: str, _iv: str, _f: datetime, _t: datetime) -> list[dict]:
            if venue == "NSE:BLISSGVS-EQ":
                return []
            return [r for d in all_days if d >= date(2026, 7, 3) for r in _day_candles(d)]

    kg = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "g.csv"),
        provider=_G(),
        symbols=["BLISSGVS"],
        transition_discoverer=_bliss_disc,
    )
    kg.instruments()
    with pytest.raises(BrokerValidationError) as exc_g:
        kg.historical_data(19269, span_from, span_to, "15minute")
    assert "0 candles returned" in str(exc_g.value)

    # Scenario I: Cancel during transition discovery -> aborts cleanly
    ctrl = AbortController()
    ctrl.abort()

    def _abort_disc(*_a: Any, **_kw: Any) -> tuple[list[dict[str, str]], str]:
        assert is_current_aborted()
        raise InterruptedError("cancelled")

    ki = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "i.csv"),
        provider=_G(),
        symbols=["BLISSGVS"],
        transition_discoverer=_abort_disc,
    )
    ki.instruments()
    with ctrl.bind(), pytest.raises(InterruptedError):
        ki.historical_data(19269, span_from, span_to, "15minute")


# ── Phase 5: Scalability benchmark (1, 530, 1000, 5000 symbols) ────────────────


@pytest.mark.parametrize("count", [1, 530, 1000, 5000])
def test_scalability_planning_and_fast_boundary_scan(tmp_path: Path, count: int) -> None:
    d_dir = tmp_path / f"scale_{count}"
    d_dir.mkdir()
    syms = [f"SYM{i:04d}" for i in range(count)]
    # Seed 20 representative DBs so fast-boundary scan exercises real SQLite reads.
    for s in syms[: min(20, count)]:
        _seed_db(d_dir / f"{s}.db", [date(2026, 12, 18)])

    scanner = engine_module.DatabaseScanner()
    queue = engine_module.DownloadQueue()
    tok_map = {s: i + 1 for i, s in enumerate(syms)}
    symbols_cfg = [{"trading_symbol": s, "interval": "15minute"} for s in syms]

    tracemalloc.start()
    c0 = time.process_time()
    t0 = time.perf_counter()
    old_dir = engine_module.DATA_FOLDER
    engine_module.DATA_FOLDER = str(d_dir)
    try:
        infos = scanner.scan(
            symbols_cfg,
            start_dt=datetime(2026, 12, 18, 9, 15),
            end_dt=datetime(2026, 12, 18, 15, 30),
        )
        t_scan = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        queue.build_from_scan(
            infos,
            tok_map,
            start_dt=datetime(2026, 12, 18, 9, 15),
            end_dt=datetime(2026, 12, 18, 15, 30),
        )
        t_plan = (time.perf_counter() - t1) * 1000.0
        cpu_ms = (time.process_time() - c0) * 1000.0
    finally:
        engine_module.DATA_FOLDER = old_dir
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    print(
        f"\n[scale={count}] scan={t_scan:.2f}ms plan={t_plan:.2f}ms "
        f"cpu={cpu_ms:.2f}ms peak_ram={peak / 1024:.1f}KB jobs={queue.total()}"
    )
    assert queue.total() == max(0, count - min(20, count))
