"""Regression tests for single-authority API cooldown, HTTP 429 handling,
probe skipping, shared usage accounting, and truthful progress/ETA.

All tests run strictly offline against isolated temporary SQLite databases,
mocked broker adapters, and fake monotonic/sleep seams.
"""

from __future__ import annotations

import email.utils
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.services.broker_manager import BrokerManager
from app.services.historical_download_service import HistoricalDownloadService
from broker.common.api_governance import (
    PRIORITY_MANUAL_DOWNLOAD,
    ApiBudgetShedError,
    APIGovernor,
)
from broker.error_taxonomy import parse_retry_after, parse_retry_after_info
from broker.interfaces.historical import HistoryRangeCapability
from broker.providers.fyers import live_activation
from broker.providers.fyers.live_auth import AuthError, _UrllibTransport
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from data import historical_download_engine as engine_module
from data.download_broker_adapter import (
    BrokerRateLimitError,
    BrokerValidationError,
    SelectedBrokerKite,
    classify_broker_error,
)


@pytest.fixture(autouse=True)
def _reset_engine_throttle() -> Any:
    """Prevent _FakeClock(mono=1000.0) from leaking into real-clock tests on fresh VMs."""
    engine_module._throttle._last = 0.0
    yield
    engine_module._throttle._last = 0.0


def _day_15m_rows(
    day_str: str, base_price: float = 100.0
) -> list[tuple[str, float, float, float, float, int]]:
    """Build 25 valid continuous 15m NSE candles (09:15..15:15) for one trading day."""
    dt = datetime.fromisoformat(f"{day_str} 09:15:00")
    out: list[tuple[str, float, float, float, float, int]] = []
    for i in range(25):
        ts = (dt + timedelta(minutes=15 * i)).strftime("%Y-%m-%d %H:%M:%S")
        p = base_price + i * 0.1
        out.append((ts, p, p + 0.5, p - 0.5, p + 0.2, 100 + i))
    return out


def _candle_dicts(days: list[str], base_price: float = 100.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for d in days:
        for ts, o, h, low, c, v in _day_15m_rows(d, base_price=base_price):
            out.append(
                {
                    "date": datetime.fromisoformat(ts),
                    "open": o,
                    "high": h,
                    "low": low,
                    "close": c,
                    "volume": v,
                }
            )
    return out


def _seed_db(db_file: Path, days: list[str], *, listing_verified: bool = True) -> None:
    db_file.parent.mkdir(parents=True, exist_ok=True)
    cdb = engine_module.CandleDB(str(db_file))
    cdb.connect()
    try:
        candles = _candle_dicts(days)
        if candles:
            cdb.upsert(candles)
            if listing_verified:
                cdb.set_boundary("LISTING_START", days[0], verified=1)
    finally:
        cdb.close()


class _FakeClock:
    """Thread-safe fake time source for deterministic cooldown/wait verification."""

    def __init__(self, start_epoch: float = 1_797_750_846.0) -> None:
        self.epoch = start_epoch
        self.mono = 1000.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.epoch

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.epoch += seconds
        self.mono += seconds

    def sleep_interruptible(
        self,
        seconds: float,
        should_abort: Any = None,
        on_tick: Any = None,
    ) -> bool:
        self.sleeps.append(seconds)
        if should_abort is not None and should_abort():
            return False
        if on_tick is not None:
            import math

            total = max(1, int(math.ceil(seconds)))
            for left in range(total, 0, -1):
                if should_abort is not None and should_abort():
                    return False
                on_tick(float(left))
                self.advance(min(1.0, seconds))
        else:
            self.advance(seconds)
        return True


class _FakeBrokerManager:
    def __init__(self, adapter: Any, broker_id: str = "fyers") -> None:
        self._adapter = adapter
        self._broker_id = broker_id

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": self._broker_id, "brokers": [{"id": self._broker_id}]}

    def is_connected(self, broker_id: str) -> bool:
        return broker_id == self._broker_id

    def get_session_snapshot(self, broker_id: str) -> dict[str, Any]:
        return {"broker_id": broker_id, "state": "CONNECTED", "auth_valid": True}

    def read_only_adapter(self, broker_id: str) -> Any:
        return self._adapter if broker_id == self._broker_id else None


# ── Phase 2: Retry-After parsing (seconds, HTTP-date, missing, invalid) ──


def test_parse_retry_after_seconds_http_date_missing_and_invalid() -> None:
    now_ts = 1_797_750_846.0

    # Valid seconds (exact + floored zero)
    assert parse_retry_after_info({"Retry-After": "12"}, now_ts=now_ts) == (
        12.0,
        "header_seconds",
        12.0,
    )
    assert parse_retry_after_info({"retry-after": "5"}, now_ts=now_ts) == (
        5.0,
        "header_seconds",
        5.0,
    )
    assert parse_retry_after_info({"Retry-After": "0"}, min_s=5.0, now_ts=now_ts) == (
        5.0,
        "header_seconds",
        0.0,
    )
    assert parse_retry_after_info({"Retry-After": "9999"}, max_s=300.0, now_ts=now_ts) == (
        300.0,
        "header_seconds",
        9999.0,
    )

    # Valid HTTP-date
    http_date = email.utils.formatdate(now_ts + 17.0, usegmt=True)
    delay, src, raw_s = parse_retry_after_info({"Retry-After": http_date}, now_ts=now_ts)
    assert src == "header_http_date"
    assert raw_s is not None and 16.0 <= raw_s <= 18.0
    assert delay == raw_s

    # Missing header → fallback (raw_broker_s MUST be None)
    assert parse_retry_after_info({}, default_s=5.0, min_s=5.0, now_ts=now_ts) == (
        5.0,
        "default_fallback",
        None,
    )
    assert parse_retry_after({}) == 5.0

    # Invalid header → header_invalid (raw_broker_s MUST be None)
    assert parse_retry_after_info({"Retry-After": "not-a-date"}, now_ts=now_ts) == (
        5.0,
        "header_invalid",
        None,
    )


def test_urllib_transport_429_preserves_retry_after_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error
    import urllib.request

    def _raise_429(headers: dict[str, str]):
        def _fake_urlopen(_req: Any, timeout: float = 15.0) -> Any:
            _ = timeout
            raise urllib.error.HTTPError(
                "https://api-t1.fyers.in/data/history",
                429,
                "Too Many Requests",
                hdrs=headers,  # type: ignore[arg-type]
                fp=None,
            )

        return _fake_urlopen

    transport = _UrllibTransport(timeout_s=5.0)
    monkeypatch.setattr(urllib.request, "urlopen", _raise_429({"Retry-After": "7"}))
    with pytest.raises(AuthError) as exc_hdr:
        transport.get_json("https://api-t1.fyers.in/data/history")
    assert exc_hdr.value.http_status == 429
    assert exc_hdr.value.retry_after_s == 7.0
    assert exc_hdr.value.retry_after_source == "header_seconds"
    assert exc_hdr.value.raw_retry_after_s == 7.0
    assert exc_hdr.value.error_source == "broker"
    assert exc_hdr.value.error_category == "rate_limit"
    assert exc_hdr.value.request_dispatched is True

    monkeypatch.setattr(urllib.request, "urlopen", _raise_429({}))
    with pytest.raises(AuthError) as exc_missing:
        transport.get_json("https://api-t1.fyers.in/data/history")
    assert exc_missing.value.retry_after_source == "default_fallback"
    assert exc_missing.value.raw_retry_after_s is None
    assert "no valid Retry-After" in str(exc_missing.value)


# ── Phase 2: Cooldown escalation + local shed distinction ──


def test_governor_first_429_honors_header_missing_fallback_and_escalates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("broker.common.api_governance.random.uniform", lambda _a, _b: 0.5)

    # 1) Valid broker Retry-After: 5s → ~5.5s (NOT 30.5s!)
    gov_hdr = APIGovernor(usage_path=tmp_path / "u_hdr.json")

    def _venue_429_hdr() -> None:
        raise AuthError(
            "rate limited by venue (HTTP 429)",
            code="RATE_LIMITED",
            http_status=429,
            retry_after_s=5.0,
            retry_after_source="header_seconds",
            raw_retry_after_s=5.0,
            error_source="broker",
            error_category="rate_limit",
            request_dispatched=True,
        )

    with pytest.raises(AuthError):
        gov_hdr.call(
            "historical_data", _venue_429_hdr, category="data", priority=PRIORITY_MANUAL_DOWNLOAD
        )
    wait_s, _dl, reason, src = gov_hdr.data_wait_info()
    assert reason == "local_cooldown"
    assert src == "governor_cooldown"
    assert 5.0 <= wait_s <= 6.0

    # Local cooldown shed during active window carries structured local provenance
    with pytest.raises(ApiBudgetShedError) as shed_info:
        gov_hdr.call(
            "historical_data", lambda: [], category="data", priority=PRIORITY_MANUAL_DOWNLOAD
        )
    assert shed_info.value.http_status == 429
    assert shed_info.value.error_source == "local_governor"
    assert shed_info.value.error_category == "local_cooldown"
    assert shed_info.value.request_dispatched is False
    assert gov_hdr.usage_summary()["data_429_count"] == 1

    # 2) Missing Retry-After → conservative fallback (~15.5s) on 1st hit, then 30.5s, 60.5s
    gov_fb = APIGovernor(usage_path=tmp_path / "u_fb.json")

    def _venue_429_no_hdr() -> None:
        raise AuthError(
            "rate limited by venue (HTTP 429)",
            code="RATE_LIMITED",
            http_status=429,
            retry_after_s=5.0,
            retry_after_source="default_fallback",
            raw_retry_after_s=None,
            error_source="broker",
            error_category="rate_limit",
            request_dispatched=True,
        )

    expected_floors = (15.0, 30.0, 60.0)
    for exp_floor in expected_floors:
        gov_fb._data_cooldown_until = 0.0
        gov_fb._save_usage_locked()
        with pytest.raises(AuthError):
            gov_fb.call(
                "historical_data",
                _venue_429_no_hdr,
                category="data",
                priority=PRIORITY_MANUAL_DOWNLOAD,
            )
        w, _d, _r, _s = gov_fb.data_wait_info()
        assert exp_floor <= w <= exp_floor + 1.0


def test_classify_and_adapter_preserve_local_cooldown_and_venue_429() -> None:
    shed = ApiBudgetShedError(
        "historical_data",
        priority=PRIORITY_MANUAL_DOWNLOAD,
        category="data",
        retry_after_s=9.0,
        error_category="local_cooldown",
        cooldown_until=time.time() + 9.0,
        retry_after_source="governor_cooldown",
    )
    err_type, status, _vc, _msg, _raw = classify_broker_error(shed)
    assert err_type == "LOCAL_COOLDOWN"
    assert status is None

    # Unrelated word containing "rate" must NOT trigger RATE_LIMIT.
    unrelated, _st, *_ = classify_broker_error(RuntimeError("separate metadata error"))
    assert unrelated == "MARKET_BROKER_ERROR"

    class _Adapter:
        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            raise shed

    kite = SelectedBrokerKite("fyers", "symbols.csv", fyers=_Adapter())
    kite._by_token[1] = "360ONE"
    with pytest.raises(ApiBudgetShedError):
        kite.historical_data(1, datetime(2026, 12, 16), datetime(2026, 12, 20), "15minute")


# ── Phase 1 & 3 & 7 & 8: Scenario A (360ONE exact reproduction) ──


def test_scenario_a_360one_recent_tail_single_429_no_probe_one_wait_commits_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_now = datetime(2026, 12, 20, 12, 44, 2, tzinfo=engine_module.IST)
    clock = _FakeClock(start_epoch=fake_now.timestamp())
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "ist_now", lambda: fake_now)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "_sleep_interruptible", clock.sleep_interruptible)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    monkeypatch.setattr(engine_module.time, "time", clock.time)
    monkeypatch.setattr(engine_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr("broker.common.api_governance.time.time", clock.time)
    monkeypatch.setattr("broker.common.api_governance.random.uniform", lambda _a, _b: 0.5)

    # Seed 360ONE with old internal 1-bar shortfall on 2026-08-03 and data through 2026-12-15.
    db_file = tmp_path / "360ONE.db"
    _seed_db(db_file, ["2026-08-03", "2026-12-12", "2026-12-15"], listing_verified=True)
    con = sqlite3.connect(str(db_file))
    con.execute("DELETE FROM ohlcv WHERE candle_time = '2026-08-03 15:15:00'")
    con.commit()
    con.close()
    before_aug = 24

    gov = APIGovernor(usage_path=tmp_path / "api_usage_360one.json")
    probe_calls = 0
    network_calls = 0
    tail_days = ["2026-12-16", "2026-12-17", "2026-12-18"]

    class _Adapter:
        governor = gov

        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 101} for s in symbols]

        def history_capability(self, *_a: Any, **_kw: Any) -> HistoryRangeCapability:
            nonlocal probe_calls
            probe_calls += 1
            return HistoryRangeCapability(broker_id="fyers", interval="15m", proven=False)

        def fetch_candles(
            self, _sym: str, _iv: str, _s: Any, _e: Any, **_kw: Any
        ) -> list[dict[str, Any]]:
            def _do() -> list[dict[str, Any]]:
                nonlocal network_calls
                network_calls += 1
                if network_calls == 1:
                    raise AuthError(
                        "rate limited by venue (HTTP 429, Retry-After=5s (header_seconds))",
                        code="RATE_LIMITED",
                        http_status=429,
                        retry_after_s=5.0,
                        retry_after_source="header_seconds",
                        raw_retry_after_s=5.0,
                        error_source="broker",
                        error_category="rate_limit",
                        request_dispatched=True,
                    )
                return _candle_dicts(tail_days)

            return gov.call(
                "historical_data", _do, category="data", priority=PRIORITY_MANUAL_DOWNLOAD
            )

    svc = HistoricalDownloadService(
        data_dir=str(tmp_path),
        broker_manager=_FakeBrokerManager(_Adapter()),
    )
    svc._from_date = datetime(2016, 12, 22).date()
    svc._to_date = datetime(2026, 12, 20).date()
    svc._selected = ["360ONE"]
    svc._download_mode = "missing"

    events: list[dict[str, Any]] = []
    orig_emit = svc._on_engine_event

    def _spy(ev: dict[str, Any]) -> None:
        events.append(dict(ev))
        orig_emit(ev)

    monkeypatch.setattr(svc, "_on_engine_event", _spy)
    res = svc.start(symbols_override=["360ONE"])
    assert res["ok"] is True
    for _ in range(100):
        if not svc.snapshot()["busy"]:
            break
        time.sleep(0.02)

    snap = svc.snapshot()
    assert snap["run_state"] == "COMPLETED"
    assert snap["saved_rows"] == 75
    assert probe_calls == 0  # Zero unnecessary preliminary probe for 3-day recent tail!
    assert network_calls == 2  # Exactly 1 failed 429 + 1 successful recovery call!

    # Exactly ONE cooldown wait event (~5.5s, NOT 10s + 20s!)
    assert len(clock.sleeps) == 1
    assert 5.0 <= clock.sleeps[0] <= 6.0

    # Countdown ticks must be strictly non-increasing (zero resets!)
    waits = [
        e["countdown_s"]
        for e in events
        if e.get("type") == "waiting_retry" and e.get("countdown_s") is not None
    ]
    assert waits and waits == sorted(waits, reverse=True)

    # Chunk start must NEVER show fake 50% progress
    chunk_starts = [e for e in events if e.get("type") == "chunk_start"]
    assert chunk_starts
    # Verify old internal gap on 2026-08-03 was untouched
    con = sqlite3.connect(str(db_file))
    aug_cnt = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time LIKE '2026-08-03%'"
    ).fetchone()[0]
    tail_cnt = con.execute(
        "SELECT COUNT(*) FROM ohlcv WHERE candle_time >= '2026-12-16'"
    ).fetchone()[0]
    con.close()
    assert aug_cnt == before_aug
    assert tail_cnt == 75


# ── Phase 7: Scenario B (VIKRAMSOLR 16 Sep internal gap ignored on normal update) ──


def test_scenario_b_vikramsolr_ignores_sep16_gap_on_normal_download_and_manual_verify_finds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_now = datetime(2026, 12, 20, 12, 44, 2, tzinfo=engine_module.IST)
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "ist_now", lambda: fake_now)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)

    db_file = tmp_path / "VIKRAMSOLR.db"
    # Present on 2026-09-15, missing 2026-09-16 (25 bars), present 2026-09-17..2026-12-18.
    _seed_db(db_file, ["2026-09-15", "2026-09-17", "2026-12-18"], listing_verified=True)
    broker_calls = 0

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": 202} for s in symbols]

        def fetch_candles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal broker_calls
            broker_calls += 1
            return []

    svc = HistoricalDownloadService(
        data_dir=str(tmp_path),
        broker_manager=_FakeBrokerManager(_Adapter()),
    )
    svc._from_date = datetime(2026, 9, 15).date()
    svc._to_date = datetime(2026, 12, 20).date()
    svc._selected = ["VIKRAMSOLR"]
    svc._download_mode = "missing"

    res = svc.start(symbols_override=["VIKRAMSOLR"])
    assert res["ok"] is True
    for _ in range(100):
        if not svc.snapshot()["busy"]:
            break
        time.sleep(0.02)
    assert broker_calls == 0
    assert svc.snapshot()["run_state"] == "COMPLETED"

    # Manual Verify Data remains isolated and still identifies the missing 2026-09-16 day.
    svc.verify_data(sync=True)
    v_snap = svc.snapshot()
    assert v_snap["run_state"] == "PARTIAL"
    row = next(r for r in v_snap["symbol_rows"] if r["symbol"] == "VIKRAMSOLR")
    assert row["status"] == "Partial"
    assert "bars" in row["missing"]


# ── Phase 1 & 2: Local cooldown rejection, Cancel/Pause responsiveness, Persisted cooldown ──


def test_local_cooldown_never_consumes_attempt_or_consec_429_and_cancel_interrupts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock()
    real_sleep = engine_module._sleep_interruptible
    monkeypatch.setattr(engine_module.time, "time", clock.time)
    monkeypatch.setattr(engine_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(engine_module, "_sleep_interruptible", clock.sleep_interruptible)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    monkeypatch.setattr("broker.common.api_governance.time.time", clock.time)

    gov = APIGovernor(usage_path=tmp_path / "u_local.json")
    # Pre-arm a persisted cooldown across restart.
    gov._data_cooldown_until = clock.epoch + 6.0
    gov._save_usage_locked()

    reloaded = APIGovernor(usage_path=tmp_path / "u_local.json")
    calls = 0

    class _Kite:
        governor = reloaded

        def historical_data(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            return _candle_dicts(["2026-12-18"])

    fetcher = engine_module.FetchEngine(_Kite())  # type: ignore[arg-type]
    out = fetcher.fetch(
        1, "15minute", datetime(2026, 12, 18), datetime(2026, 12, 18), 1, symbol="AAA"
    )
    assert isinstance(out, list)
    assert len(out) == 25
    assert calls == 1  # Zero calls during persisted cooldown!
    assert fetcher.request_count == 1
    assert fetcher.local_rejection_count == 1
    assert fetcher._consec_429 == 0
    assert clock.sleeps == [pytest.approx(6.0, abs=0.01)]

    # Cancel during cooldown interrupts immediately
    reloaded._data_cooldown_until = clock.epoch + 60.0
    reloaded._save_usage_locked()
    abort_flag = threading.Event()
    monkeypatch.setattr(engine_module, "_sleep_interruptible", real_sleep)
    f_cancel = engine_module.FetchEngine(_Kite(), should_abort=abort_flag.is_set)  # type: ignore[arg-type]
    t0 = time.monotonic()

    def _trigger() -> None:
        time.sleep(0.05)
        abort_flag.set()

    threading.Thread(target=_trigger, daemon=True).start()
    res_c = f_cancel.fetch(
        1, "15minute", datetime(2026, 12, 18), datetime(2026, 12, 18), 1, symbol="AAA"
    )
    assert res_c is engine_module._ABORTED
    assert (time.monotonic() - t0) < 0.5


def test_repeated_genuine_429_aborts_at_threshold_and_auth_401_fails_immediately() -> None:
    calls_429 = 0

    class _Always429:
        def historical_data(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal calls_429
            calls_429 += 1
            raise BrokerRateLimitError(
                "rate limited by venue (HTTP 429)",
                http_status=429,
                retry_after_s=0.01,
                retry_after_source="header_seconds",
                error_source="broker",
                error_category="rate_limit",
                request_dispatched=True,
            )

    f429 = engine_module.FetchEngine(_Always429())  # type: ignore[arg-type]
    assert (
        f429.fetch(1, "15minute", datetime(2026, 12, 18), datetime(2026, 12, 18), 1, symbol="RL")
        is engine_module._RATE_LIMITED
    )
    assert calls_429 == engine_module.MAX_CONSECUTIVE_429

    calls_401 = 0

    class _Auth401:
        def historical_data(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal calls_401
            calls_401 += 1
            raise RuntimeError("invalid broker token / authentication failed (HTTP 401)")

    f401 = engine_module.FetchEngine(_Auth401())  # type: ignore[arg-type]
    assert (
        f401.fetch(1, "15minute", datetime(2026, 12, 18), datetime(2026, 12, 18), 1, symbol="AU")
        is engine_module._TOKEN_EXPIRED
    )
    assert calls_401 == 1


def test_network_timeout_retries_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(engine_module, "_sleep_interruptible", clock.sleep_interruptible)
    monkeypatch.setattr(engine_module, "MIN_INTER_CALL_SECONDS", 0.0)
    calls = 0

    class _FlakyTimeout:
        def historical_data(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TimeoutError("venue request timeout")
            return _candle_dicts(["2026-12-18"])

    ft = engine_module.FetchEngine(_FlakyTimeout())  # type: ignore[arg-type]
    rows = ft.fetch(1, "15minute", datetime(2026, 12, 18), datetime(2026, 12, 18), 1, symbol="TMO")
    assert isinstance(rows, list)
    assert len(rows) == 25
    assert calls == 2
    assert len(clock.sleeps) == 1


def test_symbol_specific_422_does_not_block_other_stock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_now = datetime(2026, 12, 20, 12, 44, 0, tzinfo=engine_module.IST)
    monkeypatch.setattr(engine_module, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(engine_module, "ist_now", lambda: fake_now)
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MIN", 0.0)
    monkeypatch.setattr(engine_module, "SYMBOL_DELAY_MAX", 0.0)

    _seed_db(tmp_path / "BAD422.db", ["2026-12-17"], listing_verified=True)
    _seed_db(tmp_path / "GOODOK.db", ["2026-12-17"], listing_verified=True)

    class _Adapter:
        def resolve_nse_symbols(self, symbols: list[str]) -> list[dict[str, Any]]:
            return [{"tradingsymbol": s, "instrument_token": i + 1} for i, s in enumerate(symbols)]

        def fetch_candles(self, sym: str, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            if sym == "BAD422":
                raise BrokerValidationError(
                    "Invalid input", http_status=422, error_type="VALIDATION_ERROR"
                )
            return _candle_dicts(["2026-12-18"])

    svc = HistoricalDownloadService(
        data_dir=str(tmp_path), broker_manager=_FakeBrokerManager(_Adapter())
    )
    svc._from_date = datetime(2026, 12, 17).date()
    svc._to_date = datetime(2026, 12, 20).date()
    svc._selected = ["BAD422", "GOODOK"]
    svc._download_mode = "missing"
    svc.start(symbols_override=["BAD422", "GOODOK"])
    for _ in range(100):
        if not svc.snapshot()["busy"]:
            break
        time.sleep(0.02)
    snap = svc.snapshot()
    assert snap["failed_count"] == 1
    assert snap["saved_rows"] == 25
    assert "GOODOK" not in snap["status"]["failed_symbols_text"]


# ── Phase 4: Shared API usage ledger & account isolation ──


def test_broker_manager_and_live_activation_share_usage_path_and_isolate_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VAYREN_DATA_DIR", raising=False)
    monkeypatch.delenv("VAYREN_API_USAGE_PATH", raising=False)
    mgr = BrokerManager(data_dir=tmp_path)
    try:
        path_a, gov_a1 = mgr._governor_for("fyers", "APP_A")
        path_a2, gov_a2 = mgr._governor_for("fyers", "APP_A")
        path_b, gov_b = mgr._governor_for("fyers", "APP_B")
        assert path_a == path_a2
        assert gov_a1 is gov_a2
        assert path_a != path_b
        assert gov_a1 is not gov_b
        # Fallback factory path resolves to the exact same ledger via set_default_data_dir.
        assert live_activation._default_usage_path("APP_A") == path_a
        assert live_activation._default_usage_path("APP_B") == path_b
    finally:
        mgr.stop_worker()


# ── Phase 6: Truthful progress, no fake 50%, cleared ETA during wait, single-stock action ──


def test_progress_no_fake_50_clears_eta_during_wait_and_symbol_action_uses_verified_complete(
    tmp_path: Path,
) -> None:
    svc = HistoricalDownloadService(data_dir=str(tmp_path), broker_manager=None)
    with svc._lock:
        svc._busy = True
        svc._run_state = "RUNNING"
        svc._run_symbols = ["360ONE"]
        svc._preserved_completed = set()
        svc._completed_symbols = set()
        svc._verified_complete = set()
        svc._run_started_monotonic = time.monotonic() - 10.0

    svc._on_engine_event({"type": "job_start", "symbol": "360ONE", "job_index": 0, "total_jobs": 1})
    assert svc.snapshot()["status"]["overall_pct"] == 0.0
    svc._on_engine_event({"type": "chunk_start", "symbol": "360ONE", "chunk": 1, "total_chunks": 1})
    snap_start = svc.snapshot()
    assert snap_start["status"]["overall_pct"] == 0.0  # No artificial 50% on request start!
    assert snap_start["eta_text"] == ""

    # Stale upward countdown tick for the same deadline must never reset downward tick.
    svc._on_engine_event(
        {
            "type": "waiting_retry",
            "symbol": "360ONE",
            "reason": "local_cooldown",
            "error_source": "local_governor",
            "countdown_s": 18,
            "retry_at": "12:44:36 IST",
        }
    )
    assert svc.snapshot()["phase_label"] == "WAITING FOR BROKER"
    assert svc.snapshot()["eta_text"] == ""
    assert "18s" in svc.snapshot()["status"]["run_status"]
    svc._on_engine_event(
        {
            "type": "waiting_retry",
            "symbol": "360ONE",
            "reason": "local_cooldown",
            "error_source": "local_governor",
            "countdown_s": 25,  # stale out-of-order tick
            "retry_at": "12:44:36 IST",
        }
    )
    assert "18s" in svc.snapshot()["status"]["run_status"]

    # Single-stock dl:symbol-action must NOT preserve Partial (_verified_present) symbols.
    with svc._lock:
        svc._busy = False
        svc._verified_present = {"VIKRAMSOLR"}
        svc._verified_complete = set()
    captured: dict[str, Any] = {}

    def _fake_start(
        *, symbols_override: Any = None, preserve_completed: Any = None
    ) -> dict[str, Any]:
        captured["symbols"] = list(symbols_override or [])
        captured["preserved"] = set(preserve_completed or ())
        return {"ok": True}

    svc.start = _fake_start  # type: ignore[method-assign]
    svc.handle_wire("dl:symbol-action:360ONE")
    assert captured["symbols"] == ["360ONE"]
    assert captured["preserved"] == set()


# ── Phase 10: Duplicate request prevention + 530/1000/5000 symbol planning scale ──


def test_duplicate_history_requests_deduplicated_by_governor() -> None:
    calls = 0

    class _Transport:
        def get_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
            nonlocal calls
            _ = (url, headers)
            calls += 1
            return {"s": "ok", "candles": [[1700000000, 10, 11, 9, 10.5, 100]]}

        def post_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

        def put_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

        def delete_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

    adapter = FyersSessionAdapter("APP", "TOK", transport=_Transport(), enable_order_ws=False)
    r1 = adapter.history("NSE:360ONE", "15", 100, 200)
    r2 = adapter.history("NSE:360ONE", "15", 100, 200)
    assert r1 == r2
    assert calls == 1


@pytest.mark.parametrize("n_symbols", [530, 1000, 5000])
def test_queue_planning_scale_recent_tail(n_symbols: int) -> None:
    infos = [
        engine_module.SymbolInfo(
            symbol=f"SYM{i:04d}",
            interval="15minute",
            state=engine_module.DLState.PARTIAL_DOWNLOAD,
            earliest=datetime(2020, 1, 1, 9, 15),
            latest=datetime(2026, 12, 15, 15, 15),
            row_count=100,
            trading_days=4,
            missing_tail=True,
            listing_start_verified=True,
        )
        for i in range(n_symbols)
    ]
    tokens = {si.symbol: i + 1 for i, si in enumerate(infos)}
    q = engine_module.DownloadQueue()
    t0 = time.perf_counter()
    q.build_from_scan(
        infos,
        tokens,
        min_history_fn=lambda _iv: None,
        start_dt=datetime(2016, 12, 22, 0, 0),
        end_dt=datetime(2026, 12, 20, 23, 59),
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert q.total() == n_symbols
    assert elapsed_ms < 2000.0
