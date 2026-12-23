"""Mode 1 historical engine & verified-session broker seam integration tests."""

from __future__ import annotations

import pathlib
from datetime import datetime, timedelta
from typing import Any, cast

import pytest

from broker.common.api_governance import CallClass, CircuitOpenError
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from broker.providers.zerodha.live_trading import ZerodhaTradingAdapter
from data import download_broker_adapter, historical_download_engine


class _Manager:
    def __init__(
        self,
        broker_id: str = "",
        connected: bool = False,
        state: str = "CONNECTED",
        auth_valid: bool | None = None,
    ):
        self.broker_id = broker_id
        self.connected = connected
        self.state = state
        self.auth_valid = auth_valid
        self.adapter: Any = None

    def snapshot(self) -> dict:
        return {"active_broker": self.broker_id, "brokers": [{"id": self.broker_id}]}

    def is_connected(self, broker_id: str) -> bool:
        return self.connected and broker_id == self.broker_id

    def get_session_snapshot(self, _broker_id: str) -> dict:
        out: dict[str, Any] = {"state": self.state}
        if self.auth_valid is not None:
            out["auth_valid"] = self.auth_valid
        return out

    def read_only_adapter(self, _broker_id: str) -> Any:
        return self.adapter


def test_no_embedded_credentials_or_selenium_auth_in_app() -> None:
    for mod in (historical_download_engine, download_broker_adapter):
        assert mod.__file__ is not None
        source = pathlib.Path(mod.__file__).read_text(encoding="utf-8")
        for secret in (
            "mw629g78m1xqp2n4",
            "7esv0j10ovkvu0yx5nfc9k2u6y3ncuht",
            "MBS239",
            "vipvipvip",
        ):
            assert secret not in source
        for module in (
            "import selenium",
            "import pyotp",
            "from kiteconnect import",
            "chromedriver",
            "build_provider",
        ):
            assert module not in source


@pytest.mark.parametrize(
    ("manager", "message"),
    [
        (_Manager(), "No broker CONNECTED"),
        (_Manager("fyers", False), "not CONNECTED"),
        (_Manager("fyers", True, "DEGRADED"), "not CONNECTED"),
        (_Manager("fyers", True, "DEGRADED", auth_valid=False), "authentication failed"),
    ],
)
def test_no_download_without_a_connected_broker(
    manager: _Manager, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from broker.common import remote_history

    monkeypatch.setattr(remote_history, "_SYNCED_SESSION", None)
    monkeypatch.setattr(remote_history, "_SYNCED_AT", 0.0)
    monkeypatch.setattr(remote_history, "_REMOTE_STATUS_CACHE", None)
    monkeypatch.setattr(download_broker_adapter, "remote_broker_status", lambda **_kw: ("", ""))
    with pytest.raises(RuntimeError, match=message):
        download_broker_adapter.build_selected_broker_shim(manager, "/tmp")


def test_degraded_order_ws_with_valid_auth_allows_historical_download() -> None:
    class FakeFyers:
        def resolve_nse_symbols(self, symbols):
            return [
                {
                    "tradingsymbol": sym,
                    "instrument_token": 101001,
                    "exchange": "NSE",
                    "segment": "NSE",
                    "venue_symbol": f"NSE:{sym}-EQ",
                }
                for sym in symbols
            ]

        def fetch_candles(self, _symbol, _interval, _start, _end):
            return []

    manager = _Manager("fyers", True, "DEGRADED", auth_valid=True)
    manager.adapter = FakeFyers()
    shim = download_broker_adapter.build_selected_broker_shim(manager, symbols=["AAATECH"])
    rows = shim.instruments("NSE")
    assert [r["tradingsymbol"] for r in rows] == ["AAATECH"]
    assert shim.chunk_days_for("15minute") == 90
    # No universal 2017 floor: broker capability is resolved dynamically.
    assert shim.min_history_date("15minute") is None


def test_fyers_routes_symbols_and_candles_via_active_fyers_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeHttp:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def get_json(self, url: str, headers=None) -> dict[str, Any]:
            _ = headers
            self.urls.append(url)
            if "/quotes?" in url:
                return {
                    "s": "ok",
                    "d": [
                        {
                            "n": "NSE:AAATECH-EQ",
                            "v": {"fyToken": "101000000010599", "lp": 95.5},
                        }
                    ],
                }
            if "/history?" in url:
                return {
                    "s": "ok",
                    "candles": [[1764493500, 95.0, 96.0, 94.5, 95.5, 1200]],
                }
            raise AssertionError(f"Unexpected FYERS url: {url}")

    fake_http = FakeHttp()
    adapter = FyersSessionAdapter(app_id="APP", access_token="TOK", transport=cast(Any, fake_http))
    monkeypatch.setattr(
        download_broker_adapter,
        "_universe_symbol_rows",
        lambda _csv: (_ for _ in ()).throw(AssertionError("Must not read local symbols.csv")),
    )
    manager = _Manager("fyers", True, "CONNECTED", auth_valid=True)
    manager.adapter = adapter
    shim = download_broker_adapter.build_selected_broker_shim(manager, symbols=["AAATECH"])
    instruments = shim.instruments("NSE")
    assert len(instruments) == 1
    assert instruments[0]["tradingsymbol"] == "AAATECH"
    assert instruments[0]["instrument_token"] == 101000000010599
    candles = shim.historical_data(
        101000000010599,
        datetime(2025, 11, 1, 9, 15),
        datetime(2025, 11, 30, 15, 30),
        "15minute",
    )
    assert len(candles) == 1
    assert any("/quotes?" in u for u in fake_http.urls)
    assert any("/history?" in u for u in fake_http.urls)

    # FYERS s="no_data" must return [] cleanly instead of tripping the circuit breaker.
    def _no_data_json(url: str, headers=None) -> dict[str, Any]:
        _ = (url, headers)
        return {"s": "no_data", "candles": []}

    monkeypatch.setattr(fake_http, "get_json", _no_data_json)
    for _ in range(6):
        assert (
            shim.historical_data(
                101000000010599,
                datetime(2018, 1, 1),
                datetime(2018, 3, 1),
                "15minute",
            )
            == []
        )


def test_zerodha_routes_symbols_and_candles_via_active_kite_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    class FakeKite:
        def profile(self):
            return {"user_id": "ZK001", "user_name": "Test", "email": "t@example.com"}

        def instruments(self, exchange: str):
            calls.append(("instruments", exchange))
            return [
                {
                    "tradingsymbol": "AAATECH",
                    "instrument_token": 777123,
                    "exchange": "NSE",
                    "instrument_type": "EQ",
                }
            ]

        def historical_data(
            self,
            instrument_token: int,
            from_date: datetime,
            to_date: datetime,
            interval: str,
            continuous: bool = False,
            oi: bool = False,
        ):
            _ = to_date
            calls.append(("historical_data", (instrument_token, interval, continuous, oi)))
            return [
                {
                    "date": from_date,
                    "open": 100.0,
                    "high": 102.0,
                    "low": 99.0,
                    "close": 101.0,
                    "volume": 500,
                }
            ]

    adapter = ZerodhaTradingAdapter(api_key="K", access_token="T", kite=FakeKite())
    adapter.connect()
    monkeypatch.setattr(
        download_broker_adapter,
        "_universe_symbol_rows",
        lambda _csv: (_ for _ in ()).throw(AssertionError("Must not read local symbols.csv")),
    )
    manager = _Manager("zerodha", True, "CONNECTED", auth_valid=True)
    manager.adapter = adapter
    shim = download_broker_adapter.build_selected_broker_shim(manager, symbols=["AAATECH"])
    assert shim.chunk_days_for("minute") == 60
    assert shim.chunk_days_for("5minute") == 100
    assert shim.chunk_days_for("15minute") == 200
    assert shim.chunk_days_for("60minute") == 400
    assert shim.min_history_date("15minute") is None

    rows = shim.instruments("NSE")
    assert rows[0]["tradingsymbol"] == "AAATECH"
    assert rows[0]["instrument_token"] == 777123
    start = datetime(2026, 1, 1, 9, 15)
    candles = shim.historical_data(777123, start, datetime(2026, 1, 2, 15, 15), "15minute")
    assert candles[0]["close"] == 101.0
    assert calls[0] == ("instruments", "NSE")
    assert calls[1][0] == "historical_data"
    assert calls[1][1] == (777123, "15minute", False, False)


def test_fyers_rate_limit_is_visible_to_the_original_fetch_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _Manager("fyers", True)

    class FakeFyers:
        def fetch_candles(self, _symbol, _interval, _start, _end):
            raise RuntimeError("rate limited by venue (HTTP 429)")

    manager.adapter = FakeFyers()
    monkeypatch.setattr(
        download_broker_adapter,
        "_universe_symbol_rows",
        lambda _csv: [{"tradingsymbol": "ZEEL", "instrument_token": 99}],
    )
    shim = download_broker_adapter.build_selected_broker_shim(manager)
    assert shim.instruments("NSE")[0]["tradingsymbol"] == "ZEEL"
    with pytest.raises(RuntimeError, match="429"):
        shim.historical_data(99, datetime(2026, 1, 1), datetime(2026, 1, 2), "30minute")


def test_failed_requests_never_complete_chunk_save_coverage_or_listing_boundary(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(historical_download_engine, "RETRY_DELAY_S", 0.0)
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(historical_download_engine._throttle, "wait", lambda *_a, **_kw: True)

    db_file = tmp_path / "AAATECH.db"
    cdb = historical_download_engine.CandleDB(str(db_file))
    cdb.connect()
    cdb.upsert(
        [
            {
                "date": datetime(2023, 1, 2, 9, 15),
                "open": 10.0,
                "high": 11.0,
                "low": 9.0,
                "close": 10.5,
                "volume": 100,
            }
        ]
    )

    class FailingKite:
        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return []

        def historical_data(
            self,
            instrument_token: int,
            from_date: datetime,
            to_date: datetime,
            interval: str,
            continuous: bool = False,
            oi: bool = False,
        ):
            _ = (instrument_token, from_date, to_date, interval, continuous, oi)
            raise RuntimeError("venue HTTP 500 timeout")

    events: list[dict[str, Any]] = []
    fetcher = historical_download_engine.FetchEngine(FailingKite(), event_cb=events.append)
    ok, new_rows, all_zero = historical_download_engine.forward_sweep(
        fetcher,
        cdb,
        101,
        "AAATECH",
        "15minute",
        datetime(2022, 1, 1),
        datetime(2022, 12, 31),
        is_head_sweep=True,
        chunk_days=90,
        on_event=events.append,
    )
    assert ok is False
    assert new_rows == 0
    assert all_zero is False
    assert cdb.get_boundary("LISTING_START") is None
    assert not any(e.get("type") == "chunk_done" for e in events)
    assert any(e.get("type") == "chunk_aborted" for e in events)
    cdb.close()


def test_circuit_open_emits_waiting_to_retry_then_succeeds_without_false_completion(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(historical_download_engine._throttle, "wait", lambda *_a, **_kw: True)
    monkeypatch.setattr(historical_download_engine, "_sleep_interruptible", lambda *_a, **_kw: True)

    db_file = tmp_path / "AAATECH.db"
    cdb = historical_download_engine.CandleDB(str(db_file))
    cdb.connect()

    attempts = {"n": 0}

    class CircuitRecoveringKite:
        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return []

        def historical_data(
            self,
            instrument_token: int,
            from_date: datetime,
            to_date: datetime,
            interval: str,
            continuous: bool = False,
            oi: bool = False,
        ):
            _ = (instrument_token, from_date, to_date, interval, continuous, oi)
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise CircuitOpenError(
                    "GET data history",
                    CallClass.READ,
                    retry_after_s=12.0,
                    retry_at=1764500000.0,
                )
            return [
                {
                    "date": datetime(2025, 11, 20, 9, 15),
                    "open": 50.0,
                    "high": 51.0,
                    "low": 49.0,
                    "close": 50.5,
                    "volume": 200,
                }
            ]

    events: list[dict[str, Any]] = []
    fetcher = historical_download_engine.FetchEngine(
        CircuitRecoveringKite(), event_cb=events.append
    )
    ok, new_rows, _all_zero = historical_download_engine.forward_sweep(
        fetcher,
        cdb,
        101,
        "AAATECH",
        "15minute",
        datetime(2025, 11, 1),
        datetime(2025, 11, 25),
        chunk_days=90,
        on_event=events.append,
    )
    assert ok is True
    assert new_rows == 1
    waits = [e for e in events if e.get("type") == "waiting_retry"]
    assert len(waits) == 1
    assert waits[0]["reason"] == "circuit_open"
    assert "IST" in waits[0]["retry_at"]
    assert "waiting to retry" in waits[0]["message"].lower()
    # Duplicate candle insert commits 0 new rows.
    assert (
        cdb.upsert(
            [
                {
                    "date": datetime(2025, 11, 20, 9, 15),
                    "open": 50.0,
                    "high": 51.0,
                    "low": 49.0,
                    "close": 50.5,
                    "volume": 200,
                }
            ]
        )
        == 0
    )
    assert cdb.count() == 1
    cdb.close()


def test_cancel_and_restart_resumes_from_committed_db_candles(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(historical_download_engine, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(historical_download_engine._throttle, "wait", lambda *_a, **_kw: True)
    # Exact job counts are the subject here, not the session-exclusion policy:
    # an excluded day splits the tail into an extra job, which makes the
    # counts depend on the wall-clock date. The exclusion has its own tests.
    monkeypatch.setattr("data.candle_policy.EXCLUDED_SESSIONS", {})

    # Fixed trading Wednesday (after close): chunk shapes and job counts must
    # never depend on the real calendar date of the run.
    today = datetime(2026, 11, 18, 16, 0)
    monkeypatch.setattr(
        historical_download_engine,
        "ist_now",
        lambda: today.replace(tzinfo=historical_download_engine.IST),
    )
    monkeypatch.setattr(
        historical_download_engine,
        "today_end_dt",
        lambda: today.replace(hour=23, minute=59, second=59),
    )
    start_dt = today - timedelta(days=365)
    mid_dt = today - timedelta(days=90)
    old_end = today - timedelta(days=120)

    db_file = tmp_path / "RESUMESYM.db"
    cdb = historical_download_engine.CandleDB(str(db_file))
    cdb.connect()

    aborted = {"flag": False}

    class CancelHalfwayKite:
        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return []

        def historical_data(
            self,
            instrument_token: int,
            from_date: datetime,
            to_date: datetime,
            interval: str,
            continuous: bool = False,
            oi: bool = False,
        ):
            _ = (instrument_token, to_date, interval, continuous, oi)
            if from_date > mid_dt:
                aborted["flag"] = True
                return []
            return [
                {
                    "date": from_date.replace(hour=9, minute=15, second=0, microsecond=0),
                    "open": 10.0,
                    "high": 11.0,
                    "low": 9.0,
                    "close": 10.2,
                    "volume": 50,
                }
            ]

    fetcher = historical_download_engine.FetchEngine(
        CancelHalfwayKite(), should_abort=lambda: aborted["flag"]
    )
    ok, inserted, _ = historical_download_engine.forward_sweep(
        fetcher,
        cdb,
        1,
        "RESUMESYM",
        "15minute",
        start_dt,
        old_end,
        chunk_days=90,
        should_abort=lambda: aborted["flag"],
    )
    assert ok is True
    assert inserted >= 1
    committed_latest = cdb.latest()
    assert committed_latest is not None
    cdb.close()

    # After restart, scanner & queue only request the remaining tail after committed_latest.
    scanner = historical_download_engine.DatabaseScanner()
    infos = scanner.scan(
        [{"trading_symbol": "RESUMESYM", "interval": "15minute"}],
        min_history_fn=lambda _iv: start_dt,
    )
    assert infos[0].state == historical_download_engine.DLState.PARTIAL_DOWNLOAD
    queue = historical_download_engine.DownloadQueue()
    queue.build_from_scan(infos, {"RESUMESYM": 1}, min_history_fn=lambda _iv: start_dt)
    jobs = queue.jobs_for("RESUMESYM", "15minute")
    assert len(jobs) == 1
    assert jobs[0].from_dt > committed_latest


def test_head_sweep_fetches_newest_to_oldest_and_commits_before_older_422(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(historical_download_engine, "DATA_FOLDER", str(tmp_path))
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MIN", 0.0)
    monkeypatch.setattr(historical_download_engine, "CHUNK_DELAY_MAX", 0.0)
    monkeypatch.setattr(historical_download_engine._throttle, "wait", lambda *_a, **_kw: True)

    db_file = tmp_path / "HEADSYM.db"
    cdb = historical_download_engine.CandleDB(str(db_file))
    cdb.connect()
    cdb.upsert(
        [
            {
                "date": datetime(2026, 10, 12, 9, 15),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 1000,
            }
        ]
    )

    requested: list[tuple[datetime, datetime]] = []

    class _HeadOrderKite:
        def instruments(self, exchange: str = "NSE"):
            _ = exchange
            return []

        def historical_data(
            self,
            instrument_token: int,
            from_date: datetime,
            to_date: datetime,
            interval: str,
            continuous: bool = False,
            oi: bool = False,
        ):
            _ = (instrument_token, interval, continuous, oi)
            requested.append((from_date, to_date))
            if from_date < datetime(2026, 1, 1):
                raise RuntimeError("venue rejected historical request (HTTP 422): Invalid input")
            return [
                {
                    "date": to_date.replace(hour=9, minute=15, second=0, microsecond=0),
                    "open": 90.0,
                    "high": 91.0,
                    "low": 89.0,
                    "close": 90.5,
                    "volume": 500,
                }
            ]

    fetcher = historical_download_engine.FetchEngine(_HeadOrderKite())
    ok, inserted, all_zero = historical_download_engine.forward_sweep(
        fetcher,
        cdb,
        1,
        "HEADSYM",
        "15minute",
        datetime(2025, 7, 1, 9, 15),
        datetime(2026, 10, 12, 9, 14),
        is_head_sweep=True,
        chunk_days=90,
    )
    assert ok is False
    assert all_zero is False
    assert inserted >= 1
    assert requested[0][1] == datetime(2026, 10, 12, 9, 14)
    assert cdb.count() == 1 + inserted
    assert cdb.get_boundary("LISTING_START") is None
    cdb.close()
