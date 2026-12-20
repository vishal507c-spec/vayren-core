"""End-to-end tests for cancellation reliability, instant stock switching,
and targeted historical NSE series-transition discovery (offline mocks + temp DBs).
"""

from __future__ import annotations

import io
import sqlite3
import statistics
import threading
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import app.headless as headless
import data.historical_download_engine as engine_module
from app.services.historical_download_service import HistoricalDownloadService
from broker.common.api_governance import APIGovernor
from broker.common.nse_symbol_history import (
    SeriesTransitionCache,
    bhavcopy_url_for_date,
    discover_series_transitions,
    parse_bhavcopy_zip,
)
from broker.interfaces.historical import AbortController, is_current_aborted
from data.download_broker_adapter import (
    BrokerInvalidSymbolError,
    BrokerRateLimitError,
    BrokerValidationError,
    SelectedBrokerKite,
)


def _seed_15m_db(path: Path, days: list[date], *, price: float = 100.0) -> int:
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
            rows.append((ts, price, price + 1.0, price - 1.0, price + 0.5, 1000))
    con.executemany(
        "INSERT OR IGNORE INTO ohlcv (candle_time, open, high, low, close, volume) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()
    return len(rows)


def _make_day_candles(d: date, *, price: float = 100.0) -> list[dict[str, Any]]:
    cur = datetime(d.year, d.month, d.day, 9, 15)
    return [
        {
            "date": cur + timedelta(minutes=15 * i),
            "open": price,
            "high": price + 1.0,
            "low": price - 1.0,
            "close": price + 0.5,
            "volume": 500,
        }
        for i in range(25)
    ]


def _make_zip_csv(filename: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, text)
    return buf.getvalue()


class _FakeManager:
    def __init__(self, adapter: Any, broker_id: str = "fyers") -> None:
        self._adapter = adapter
        self._broker_id = broker_id

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": self._broker_id}

    def is_connected(self, broker_id: str) -> bool:
        return broker_id == self._broker_id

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
        return self._adapter if broker_id == self._broker_id else None


@pytest.fixture(autouse=True)
def _fast_engine_timing(monkeypatch: pytest.MonkeyPatch) -> None:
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


# ── Part 1: Cancellation reliability across every phase ───────────────────────


def test_discard_continuity_guarded_when_busy_and_safe_ack_state(tmp_path: Path) -> None:
    _seed_15m_db(tmp_path / "ZYDUSLIFE.db", [date(2026, 6, 5)])
    emitted: list[dict[str, Any]] = []

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 7929} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeManager(_Adapter()))
    svc.set_progress_emitter(emitted.append)
    svc._from_date = date(2026, 11, 20)
    svc._to_date = date(2026, 12, 20)
    svc._selected = ["ZYDUSLIFE"]

    out = svc.start(symbols_override=["ZYDUSLIFE"])
    assert out["awaiting_approval"] is True
    assert svc.snapshot()["run_state"] == "AWAITING_APPROVAL"

    disc = svc.discard_continuity()
    assert disc["ok"] is True
    snap = svc.snapshot()
    assert snap["run_state"] == "IDLE"
    assert snap["cancel_acknowledged"] is False
    assert snap["busy"] is False
    assert emitted and emitted[-1]["run_state"] == "IDLE"

    # Subsequent start on same service must NOT carry stale cancellation state.
    out2 = svc.start(symbols_override=["ZYDUSLIFE"])
    assert out2["awaiting_approval"] is True

    # Simulate active run: discard_continuity MUST refuse while busy or starting.
    svc._busy = True
    assert svc.discard_continuity()["ok"] is False
    svc._busy = False
    svc._starting = True
    assert svc.discard_continuity()["ok"] is False
    svc._starting = False


def test_cancel_during_symbol_master_and_network_and_cooldown_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Cancel during symbol master resolution
    entered_inst = threading.Event()
    saw_abort_inst = threading.Event()

    class _SlowMasterAdapter:
        def resolve_nse_symbols(self, _symbols: list[str]) -> list[dict[str, Any]]:
            entered_inst.set()
            for _ in range(200):
                if is_current_aborted():
                    saw_abort_inst.set()
                    raise InterruptedError("cancelled")
                time.sleep(0.01)
            return []

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    svc = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_FakeManager(_SlowMasterAdapter())
    )
    svc._from_date = date(2026, 12, 14)
    svc._to_date = date(2026, 12, 18)
    svc._selected = ["INFY"]
    assert svc.start(symbols_override=["INFY"])["ok"] is True
    assert entered_inst.wait(timeout=2.0)
    t0 = time.perf_counter()
    res = svc.cancel()
    ack_ms = (time.perf_counter() - t0) * 1000.0
    assert res["ok"] is True and res["cancel_acknowledged"] is True
    assert ack_ms < 250.0
    assert saw_abort_inst.wait(timeout=1.0)
    done = _wait_idle(svc)
    assert done["run_state"] == "CANCELLED"

    # 2. Cancel during API cooldown (local governor wait)
    gov = APIGovernor()
    gov._record_data_429(30.0, "test_cooldown", retry_after_source="header")
    wait_seen = threading.Event()

    class _CooldownAdapter:
        governor = gov

        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 1001} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    svc2 = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_FakeManager(_CooldownAdapter())
    )
    svc2.set_progress_emitter(
        lambda ev: wait_seen.set() if ev.get("phase_label") == "WAITING FOR BROKER" else None
    )
    svc2._from_date = date(2026, 12, 14)
    svc2._to_date = date(2026, 12, 18)
    svc2._selected = ["TCS"]
    assert svc2.start(symbols_override=["TCS"])["ok"] is True
    assert wait_seen.wait(timeout=2.0)
    t0 = time.perf_counter()
    res2 = svc2.cancel()
    cool_ms = (time.perf_counter() - t0) * 1000.0
    assert res2["ok"] is True and res2["cancel_acknowledged"] is True
    assert cool_ms < 250.0
    done2 = _wait_idle(svc2)
    assert done2["run_state"] == "CANCELLED"

    # 3. Cancel during in-flight network request (after partial chunk already committed!)
    monkeypatch.setattr(engine_module, "RETRY_DELAY_S", 15)
    chunk_calls = 0
    in_flight = threading.Event()
    saw_abort_net = threading.Event()

    class _PartialThenHangAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 2002} for s in symbols]

        def fetch_candles(
            self, _v: str, _iv: str, _f: datetime, _t: datetime
        ) -> list[dict[str, Any]]:
            nonlocal chunk_calls
            chunk_calls += 1
            if chunk_calls == 1:
                return _make_day_candles(date(2026, 12, 14))
            in_flight.set()
            for _ in range(200):
                if is_current_aborted():
                    saw_abort_net.set()
                    raise InterruptedError("cancelled")
                time.sleep(0.01)
            return []

    svc3 = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_FakeManager(_PartialThenHangAdapter())
    )
    svc3._from_date = date(2026, 12, 14)
    svc3._to_date = date(2026, 12, 18)
    svc3._selected = ["SBIN"]
    # Force 1-day chunks so chunk 1 commits before chunk 2 hangs.
    orig_chunk = SelectedBrokerKite.chunk_days_for
    monkeypatch.setattr(SelectedBrokerKite, "chunk_days_for", lambda _self, _iv: 1)
    assert svc3.start(symbols_override=["SBIN"])["ok"] is True
    assert in_flight.wait(timeout=2.0)
    assert svc3.cancel()["cancel_acknowledged"] is True
    assert saw_abort_net.wait(timeout=1.0)
    done3 = _wait_idle(svc3)
    monkeypatch.setattr(SelectedBrokerKite, "chunk_days_for", orig_chunk)
    assert done3["run_state"] == "CANCELLED"
    con = sqlite3.connect(str(tmp_path / "SBIN.db"))
    saved_cnt = con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
    con.close()
    assert saved_cnt == 25

    # 4. Cancel during retry backoff wait
    retry_seen = threading.Event()

    class _RetryAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 3003} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            retry_seen.set()
            raise BrokerRateLimitError("429", retry_after_s=30.0)

    svc4 = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_FakeManager(_RetryAdapter())
    )
    svc4._from_date = date(2026, 12, 14)
    svc4._to_date = date(2026, 12, 18)
    svc4._selected = ["WIPRO"]
    assert svc4.start(symbols_override=["WIPRO"])["ok"] is True
    assert retry_seen.wait(timeout=2.0)
    time.sleep(0.05)
    assert svc4.cancel()["cancel_acknowledged"] is True
    assert _wait_idle(svc4)["run_state"] == "CANCELLED"


def test_cancel_during_paused_state_and_broker_capability_probe(tmp_path: Path) -> None:
    # Paused state cancel clears checkpoint
    class _IdleAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 4004} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    svc = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_FakeManager(_IdleAdapter())
    )
    svc._run_state = "PAUSED"
    svc._has_resumable_checkpoint = True
    svc._remaining_symbols = ["INFY"]
    c_res = svc.cancel()
    assert c_res == {"ok": True, "cancel_acknowledged": True}
    assert svc.snapshot()["run_state"] == "CANCELLED"
    assert svc._has_resumable_checkpoint is False

    # Slow capability probe exits promptly on cancel
    probe_entered = threading.Event()

    class _SlowProbeMgr(_FakeManager):
        def get_session_snapshot(self, broker_id: str) -> dict[str, Any]:
            return {"state": "CONNECTED", "auth_valid": True, "broker_id": broker_id}

    class _SlowProbeAdapter:
        def history_capability(self, *_a: Any, should_abort: Any = None, **_kw: Any) -> Any:
            probe_entered.set()
            for _ in range(200):
                if (should_abort and should_abort()) or is_current_aborted():
                    raise InterruptedError("cancelled")
                time.sleep(0.01)
            return None

        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 4005} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    svc2 = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_SlowProbeMgr(_SlowProbeAdapter())
    )
    svc2._from_date = date(2024, 1, 1)
    svc2._to_date = date(2024, 1, 10)
    svc2._selected = ["AXISBANK"]
    assert svc2.start(symbols_override=["AXISBANK"])["ok"] is True
    assert probe_entered.wait(timeout=2.0)
    assert svc2.cancel()["cancel_acknowledged"] is True
    assert _wait_idle(svc2)["run_state"] == "CANCELLED"


def test_headless_cancel_control_bypasses_download_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubSvc:
        def __init__(self) -> None:
            self.cancel_called = threading.Event()

        def cancel(self) -> dict[str, Any]:
            self.cancel_called.set()
            return {"ok": True, "cancel_acknowledged": True}

        def handle_wire(self, wire: str) -> dict[str, Any]:
            if wire == "dl:cancel":
                return self.cancel()
            return {"ok": False, "reason": wire}

        def refresh_broker_state(self, *, allow_remote: bool = True) -> None:
            _ = allow_remote

        def snapshot(self, *, fast: bool = False) -> dict[str, Any]:
            _ = fast
            return {"busy": False, "run_state": "CANCELLED", "cancel_acknowledged": True}

    stub = _StubSvc()

    def _handle_wire_stub(wire: str) -> dict[str, Any]:
        if wire == "dl:cancel":
            return stub.cancel()
        if wire == "dl:discard-continuity":
            return {"ok": True}
        return {"ok": False, "reason": wire}

    stub.handle_wire = _handle_wire_stub  # type: ignore[attr-defined]
    monkeypatch.setattr(headless, "_ensure_download_service", lambda: stub)
    # Hold the normal wire lock to simulate a blocked non-control action.
    assert headless._DOWNLOAD_WIRE_LOCK.acquire(timeout=1.0)
    try:
        t0 = time.perf_counter()
        resp = headless._download_action({"action": "dl:cancel"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        resp_disc = headless._download_action({"action": "dl:discard-continuity"})
    finally:
        headless._DOWNLOAD_WIRE_LOCK.release()
    assert stub.cancel_called.is_set()
    assert resp["outcome"]["cancel_acknowledged"] is True
    assert resp_disc["outcome"]["ok"] is True
    assert elapsed_ms < 100.0


# ── Part 2: Instant stock switching + stale-generation isolation + 100 cycles ──


def test_stale_checking_thread_cannot_clobber_switched_stock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_15m_db(tmp_path / "ZYDUSLIFE.db", [date(2026, 6, 5)])

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 7929} for s in symbols]

        def fetch_candles(
            self, _v: str, _iv: str, _f: datetime, _t: datetime
        ) -> list[dict[str, Any]]:
            return _make_day_candles(date(2026, 12, 18))

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeManager(_Adapter()))
    svc._from_date = date(2026, 11, 20)
    svc._to_date = date(2026, 12, 20)
    svc._selected = ["ZYDUSLIFE"]

    t1_entered = threading.Event()
    t1_release = threading.Event()
    orig_prop = svc._continuity_proposal

    def _patched_prop(syms: Any) -> dict[str, Any] | None:
        if "ZYDUSLIFE" in syms:
            t1_entered.set()
            t1_release.wait(timeout=2.0)
        return orig_prop(syms)

    monkeypatch.setattr(svc, "_continuity_proposal", _patched_prop)

    box1: dict[str, Any] = {}
    t1 = threading.Thread(
        target=lambda: box1.update(svc.start(symbols_override=["ZYDUSLIFE"])), daemon=True
    )
    t1.start()
    assert t1_entered.wait(timeout=2.0)

    # Cancel ZYDUSLIFE, immediately switch to INFY (no gap!), start INFY.
    assert svc.cancel()["cancel_acknowledged"] is True
    svc._selected = ["INFY"]
    svc._from_date = date(2026, 12, 18)
    svc._to_date = date(2026, 12, 18)
    res_infy = svc.start(symbols_override=["INFY"])
    assert res_infy["ok"] is True

    # Release delayed ZYDUSLIFE thread while INFY is active; INFY must stay intact!
    t1_release.set()
    t1.join(timeout=2.0)
    assert box1.get("cancelled") is True
    # Late stale event / log from old job_id=0 must be ignored.
    svc._on_engine_event(
        {"_job_id": 0, "type": "symbol_failed", "symbol": "ZYDUSLIFE", "message": "stale"}
    )
    svc._on_engine_log("ERROR stale token expired [ZYDUSLIFE]", job_id=0)
    done = _wait_idle(svc)
    assert done["run_state"] == "COMPLETED"
    assert done["status"]["run_symbol"] == "INFY"
    assert done["status"]["last_error"] == "None"


def test_100_cycle_start_cancel_switch_start_stress(tmp_path: Path) -> None:
    _seed_15m_db(tmp_path / "ZYDUSLIFE.db", [date(2026, 6, 5)])
    run_symbols = ["INFY", "TCS", "SBIN", "WIPRO"]
    for sym in run_symbols:
        _seed_15m_db(tmp_path / f"{sym}.db", [date(2026, 12, 17)])

    class _Adapter:
        def resolve_nse_symbols(self, syms: list[str]) -> list[dict[str, Any]]:
            return [
                {"tradingsymbol": s, "instrument_token": abs(hash(s)) % 90000 + 1} for s in syms
            ]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            time.sleep(0.02)
            return []

    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=_FakeManager(_Adapter()))
    cancel_ms: list[float] = []
    ready_ms: list[float] = []
    worker_term_ms: list[float] = []
    import tracemalloc

    tracemalloc.start()
    active_threads_before = threading.active_count()

    for i in range(100):
        nxt = run_symbols[i % len(run_symbols)]
        svc._selected = ["ZYDUSLIFE"]
        svc._from_date = date(2026, 11, 20)
        svc._to_date = date(2026, 12, 20)
        out = svc.start(symbols_override=["ZYDUSLIFE"])
        assert out["awaiting_approval"] is True

        # Rapid repeated cancel clicks must remain harmless and fast.
        t0 = time.perf_counter()
        c1 = svc.cancel()
        c_lat = (time.perf_counter() - t0) * 1000.0
        assert c1["ok"] is True and c1["cancel_acknowledged"] is True
        c2 = svc.cancel()
        assert c2["ok"] is False

        t1 = time.perf_counter()
        svc._selected = [nxt]
        svc._from_date = date(2026, 12, 18)
        svc._to_date = date(2026, 12, 18)
        nxt_out = svc.start(symbols_override=[nxt])
        assert nxt_out["ok"] is True
        r_lat = (time.perf_counter() - t1) * 1000.0
        tw0 = time.perf_counter()
        assert svc.cancel()["cancel_acknowledged"] is True
        _wait_idle(svc)
        worker_term_ms.append((time.perf_counter() - tw0) * 1000.0)

        cancel_ms.append(c_lat)
        ready_ms.append(r_lat)

    cur_mem, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    time.sleep(0.05)
    orphan_delta = max(0, threading.active_count() - active_threads_before)
    cancel_sorted = sorted(cancel_ms)
    term_sorted = sorted(worker_term_ms)
    p95 = cancel_sorted[int(0.95 * len(cancel_sorted)) - 1]
    term_p95 = term_sorted[int(0.95 * len(term_sorted)) - 1]
    print(
        f"\n[100-cycle] cancel_ack median={statistics.median(cancel_ms):.3f}ms "
        f"p95={p95:.3f}ms max={max(cancel_ms):.3f}ms | "
        f"worker_term median={statistics.median(worker_term_ms):.3f}ms "
        f"p95={term_p95:.3f}ms max={max(worker_term_ms):.3f}ms | "
        f"next_ready median={statistics.median(ready_ms):.3f}ms max={max(ready_ms):.3f}ms | "
        f"mem_cur={cur_mem / 1024:.1f}KB mem_peak={peak_mem / 1024:.1f}KB "
        f"orphan_threads={orphan_delta}"
    )
    assert p95 < 100.0
    assert svc.snapshot()["busy"] is False


# ── Part 3 & 4: Historical NSE series transition discovery & BLISSGVS ─────────


def test_parse_modern_udiff_and_legacy_bhavcopy_filters_bl_and_conflicts() -> None:
    modern_csv = (
        "TradDt,TckrSymb,SctySrs,ISIN,ClsPric\n"
        "2026-06-29,BLISSGVS,BL,INE416D01022,490.00\n"
        "2026-06-29,BLISSGVS,EQ,INE416D01022,529.90\n"
        "2026-06-29,CONF,EQ,INE999A01001,10.00\n"
        "2026-06-29,CONF2,EQ,INE999A01001,11.00\n"
    )
    snap = parse_bhavcopy_zip(_make_zip_csv("BhavCopy.csv", modern_csv))
    assert snap == {"INE416D01022": ("BLISSGVS", "EQ")}

    legacy_csv = (
        "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,\n"
        "BLISSGVS,EQ,79.8,83.05,79.5,81.1,81.15,79.85,719275,58650958.1,15-JUN-2023,6380,INE416D01022,\n"
    )
    leg_snap = parse_bhavcopy_zip(_make_zip_csv("cm15JUN2023bhav.csv", legacy_csv))
    assert leg_snap == {"INE416D01022": ("BLISSGVS", "EQ")}
    assert "BhavCopy_NSE_CM_0_0_0_20260703_F_0000.csv.zip" in bhavcopy_url_for_date(
        date(2026, 7, 3)
    )
    assert "cm15JUN2023bhav.csv.zip" in bhavcopy_url_for_date(date(2023, 6, 15))


def test_discover_transitions_binary_search_multi_and_rename_and_cache(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache.json"
    cache = SeriesTransitionCache(cache_file)
    fetches = 0

    def _tdays(s: date, e: date) -> list[date]:
        out: list[date] = []
        c = s
        while c <= e:
            if c.weekday() < 5:
                out.append(c)
            c += timedelta(days=1)
        return out

    def _fetch(d: date) -> dict[str, tuple[str, str]]:
        nonlocal fetches
        fetches += 1
        # BLISSGVS EQ -> BE effective 2026-07-03
        bliss = ("BLISSGVS", "EQ") if d < date(2026, 7, 3) else ("BLISSGVS", "BE")
        # Multi-transition stock EQ -> BE -> EQ
        if d < date(2026, 7, 1):
            multi = ("MULTICO", "EQ")
        elif d < date(2026, 8, 1):
            multi = ("MULTICO", "BE")
        else:
            multi = ("MULTICO", "EQ")
        # Renamed stock OLDNAME -> NEWNAME (same ISIN)
        ren = ("OLDNAME", "EQ") if d < date(2026, 7, 15) else ("NEWNAME", "EQ")
        return {"INE416D01022": bliss, "INE111A01011": multi, "INE222A01022": ren}

    trans, reason = discover_series_transitions(
        "BLISSGVS",
        "INE416D01022",
        date(2026, 6, 10),
        date(2026, 9, 8),
        cache=cache,
        fetch_day=_fetch,
        trading_days_fn=_tdays,
    )
    assert reason == "transition_discovered"
    assert len(trans) == 2
    assert trans[0]["venue_symbol"] == "NSE:BLISSGVS-EQ"
    assert trans[0]["to_date"] == "2026-07-02"
    assert trans[1]["venue_symbol"] == "NSE:BLISSGVS-BE"
    assert trans[1]["from_date"] == "2026-07-03"
    assert fetches <= 10  # O(log N), never scans all 65 trading days!

    # Second stock / reload from disk reuses cached dates.
    reloaded = SeriesTransitionCache(cache_file)
    fetches_before = fetches
    trans_ren, r_ren = discover_series_transitions(
        "NEWNAME",
        "INE222A01022",
        date(2026, 6, 10),
        date(2026, 9, 8),
        cache=reloaded,
        fetch_day=_fetch,
        trading_days_fn=_tdays,
    )
    assert r_ren == "transition_discovered"
    assert [t["venue_symbol"] for t in trans_ren] == ["NSE:OLDNAME-EQ", "NSE:NEWNAME-EQ"]
    assert fetches < fetches_before + 10

    # Multi-transition EQ -> BE -> EQ via interior anchor date.
    trans_m, r_m = discover_series_transitions(
        "MULTICO",
        "INE111A01011",
        date(2026, 6, 10),
        date(2026, 9, 8),
        cache=reloaded,
        fetch_day=_fetch,
        trading_days_fn=_tdays,
        anchor_dates=[date(2026, 7, 15)],
    )
    assert r_m == "transition_discovered"
    assert [t["venue_symbol"] for t in trans_m] == [
        "NSE:MULTICO-EQ",
        "NSE:MULTICO-BE",
        "NSE:MULTICO-EQ",
    ]

    # Cancel during discovery aborts cleanly via InterruptedError.
    ctrl = AbortController()
    ctrl.abort()
    with ctrl.bind(), pytest.raises(InterruptedError):
        discover_series_transitions(
            "BLISSGVS",
            "INE416D01022",
            date(2026, 1, 1),
            date(2026, 3, 1),
            cache=SeriesTransitionCache(tmp_path / "empty.json"),
            fetch_day=_fetch,
            trading_days_fn=_tdays,
        )


def test_blissgvs_continuity_full_be_vs_split_merge_vs_unavailable_eq(tmp_path: Path) -> None:
    calls: list[tuple[str, date, date]] = []
    discover_calls = 0

    def _discover(
        _sym: str, _isin: str, _s: date, _e: date, **_kw: Any
    ) -> tuple[list[dict[str, str]], str]:
        nonlocal discover_calls
        discover_calls += 1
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
                    "to_date": "2026-09-08",
                },
            ],
            "transition_discovered",
        )

    class _FullBEAdapter:
        def resolve_nse_symbols(self, _s: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "tradingsymbol": "BLISSGVS",
                    "exchange": "NSE",
                    "series": "BE",
                    "instrument_token": 101,
                    "venue_symbol": "NSE:BLISSGVS-BE",
                    "isin": "INE416D01022",
                }
            ]

        def fetch_candles(
            self, venue: str, _iv: str, f_dt: datetime, t_dt: datetime
        ) -> list[dict[str, Any]]:
            calls.append((venue, f_dt.date(), t_dt.date()))
            out: list[dict[str, Any]] = []
            cur = f_dt.date()
            while cur <= t_dt.date():
                if cur.weekday() < 5:
                    out.extend(_make_day_candles(cur))
                cur += timedelta(days=1)
            return out

    # Case 1: Current BE serves complete leading coverage -> 0 archive discovery calls!
    kite1 = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "symbols.csv"),
        provider=_FullBEAdapter(),
        symbols=["BLISSGVS"],
        transition_discoverer=_discover,
    )
    rows_inst = kite1.instruments()
    out1 = kite1.historical_data(
        rows_inst[0]["instrument_token"], datetime(2026, 6, 10), datetime(2026, 9, 8), "15minute"
    )
    assert len(out1) >= 50
    assert discover_calls == 0

    # Case 2: BE truncated at 2026-07-03, EQ serves 2026-06-10..2026-07-02 -> seamless merge!
    calls.clear()

    class _SplitAdapter(_FullBEAdapter):
        def fetch_candles(
            self, venue: str, _iv: str, f_dt: datetime, t_dt: datetime
        ) -> list[dict[str, Any]]:
            calls.append((venue, f_dt.date(), t_dt.date()))
            out: list[dict[str, Any]] = []
            cur = f_dt.date()
            while cur <= t_dt.date():
                if cur.weekday() < 5 and (
                    (venue == "NSE:BLISSGVS-BE" and cur >= date(2026, 7, 3))
                    or (venue == "NSE:BLISSGVS-EQ" and cur <= date(2026, 7, 2))
                ):
                    out.extend(_make_day_candles(cur))
                cur += timedelta(days=1)
            return out

    kite2 = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "symbols.csv"),
        provider=_SplitAdapter(),
        symbols=["BLISSGVS"],
        transition_discoverer=_discover,
    )
    tok2 = kite2.instruments()[0]["instrument_token"]
    out2 = kite2.historical_data(tok2, datetime(2026, 6, 10), datetime(2026, 9, 8), "15minute")
    assert discover_calls == 1
    assert [c[0] for c in calls] == ["NSE:BLISSGVS-BE", "NSE:BLISSGVS-EQ"]
    assert out2[0]["date"].date() == date(2026, 6, 10)
    assert out2[-1]["date"].date() == date(2026, 9, 8)

    # Case 3: BE truncated at 2026-07-03, EQ unsupported -> MUST block disconnected rows!
    class _BrokenEQAdapter(_FullBEAdapter):
        def fetch_candles(
            self, venue: str, _iv: str, f_dt: datetime, t_dt: datetime
        ) -> list[dict[str, Any]]:
            _ = (f_dt, t_dt)
            if venue == "NSE:BLISSGVS-BE":
                return _make_day_candles(date(2026, 7, 3))
            raise BrokerInvalidSymbolError("Invalid symbol provided", http_status=422)

    kite3 = SelectedBrokerKite(
        "fyers",
        str(tmp_path / "symbols.csv"),
        provider=_BrokenEQAdapter(),
        symbols=["BLISSGVS"],
        transition_discoverer=_discover,
    )
    tok3 = kite3.instruments()[0]["instrument_token"]
    with pytest.raises(BrokerValidationError) as exc_info:
        kite3.historical_data(tok3, datetime(2026, 6, 10), datetime(2026, 9, 8), "15minute")
    assert "NSE:BLISSGVS-EQ" in str(exc_info.value)
    assert "2026-06-10" in str(exc_info.value)
    assert "2026-07-02" in str(exc_info.value)


def test_blissgvs_failure_preserves_db_and_continues_other_stock(tmp_path: Path) -> None:
    _seed_15m_db(tmp_path / "BLISSGVS.db", [date(2026, 6, 9)], price=420.0)
    _seed_15m_db(tmp_path / "INFY.db", [date(2026, 12, 17)], price=1500.0)

    class _MixedAdapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            for idx, s in enumerate(symbols, start=1):
                rows.append(
                    {
                        "tradingsymbol": s,
                        "exchange": "NSE",
                        "series": "BE" if s == "BLISSGVS" else "EQ",
                        "instrument_token": idx * 100,
                        "venue_symbol": f"NSE:{s}-BE" if s == "BLISSGVS" else f"NSE:{s}-EQ",
                        "isin": "INE416D01022" if s == "BLISSGVS" else "INE009A01021",
                    }
                )
            return rows

        def fetch_candles(
            self, venue: str, _iv: str, _f_dt: datetime, _t_dt: datetime
        ) -> list[dict[str, Any]]:
            if "BLISSGVS" in venue:
                raise BrokerInvalidSymbolError("Invalid symbol provided", http_status=422)
            return _make_day_candles(date(2026, 12, 18), price=1510.0)

    # Ensure no live network archive fetch during unit test.
    orig_discover = __import__(
        "broker.common.nse_symbol_history", fromlist=["discover_series_transitions"]
    ).discover_series_transitions
    monkeypatch_mod = __import__("broker.common.nse_symbol_history", fromlist=["*"])
    monkeypatch_mod.discover_series_transitions = lambda *_a, **_kw: ([], "not_found_in_archives")
    try:
        svc = HistoricalDownloadService(
            data_dir=str(tmp_path), broker_manager=_FakeManager(_MixedAdapter())
        )
        svc._from_date = date(2026, 6, 10)
        svc._to_date = date(2026, 12, 18)
        svc._selected = ["BLISSGVS", "INFY"]
        # Verify BLISSGVS DB stays untouched at 2026-06-09 while INFY advances.
        svc._from_date = date(2026, 12, 18)
        svc._to_date = date(2026, 12, 18)
        out = svc.start(symbols_override=["BLISSGVS", "INFY"])
        # BLISSGVS triggers continuity approval because DB stops 2026-06-09.
        assert out["awaiting_approval"] is True
        inc = svc.include_missing()
        assert inc["ok"] is True
        done = _wait_idle(svc, timeout_s=5.0)
        assert done["run_state"] in ("COMPLETED_WITH_ERRORS", "PARTIAL")
    finally:
        monkeypatch_mod.discover_series_transitions = orig_discover

    con_b = sqlite3.connect(str(tmp_path / "BLISSGVS.db"))
    b_cnt, b_max = con_b.execute("SELECT COUNT(*), MAX(candle_time) FROM ohlcv").fetchone()
    con_b.close()
    assert b_cnt == 25
    assert b_max == "2026-06-09 15:15:00"

    con_i = sqlite3.connect(str(tmp_path / "INFY.db"))
    i_max = con_i.execute("SELECT MAX(candle_time) FROM ohlcv").fetchone()[0]
    con_i.close()
    assert i_max == "2026-12-18 15:15:00"
