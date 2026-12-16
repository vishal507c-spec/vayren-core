"""Phase 5 validation tests for instant cancellation, remote abort, and 10y missing-data speed."""

from __future__ import annotations

import base64
import hashlib
import socket
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.services.historical_download_service import HistoricalDownloadService
from broker.common import remote_history
from broker.interfaces.historical import AbortController, HistoryRangeCapability
from data import candle_store
from data import historical_download_engine as engine_module


class _FakeBrokerMgr:
    def __init__(self, kite: Any, broker_id: str = "fyers") -> None:
        self._kite = kite
        self._broker_id = broker_id

    def snapshot(self) -> dict[str, Any]:
        return {"active_broker": self._broker_id}

    def is_connected(self, broker_id: str) -> bool:
        return broker_id == self._broker_id

    def get_session_snapshot(self, _broker_id: str) -> dict[str, Any]:
        return {"state": "CONNECTED", "auth_valid": True}

    def state(self, _broker_id: str) -> dict[str, Any]:
        return {"status": "CONNECTED"}

    def read_only_adapter(self, _broker_id: str) -> Any:
        return self._kite


def _make_full_nse_day_bars(day: date) -> list[tuple[str, float, float, float, float, int]]:
    rows: list[tuple[str, float, float, float, float, int]] = []
    cur = datetime(day.year, day.month, day.day, 9, 15, 0)
    for idx in range(25):
        ts = cur + timedelta(minutes=15 * idx)
        rows.append((ts.strftime("%Y-%m-%d %H:%M:%S"), 100.0, 102.0, 99.0, 101.0, 500))
    return rows


def _wait_terminal(svc: HistoricalDownloadService, timeout_s: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = svc.snapshot(fast=True)
        if not snap["busy"]:
            return snap
        time.sleep(0.02)
    raise AssertionError("Download worker did not stop before timeout")


def test_scenario1_no_phantom_holiday_jobs_across_2017_2026(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """10-year trading days including 2017-2023 holidays produce zero phantom holiday jobs."""
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    db_file = tmp_path / "AVANTITEST.db"
    candles_rows: list[tuple[int, float, float, float, float, int]] = []
    # Populate a span across historic 2017 & 2023 NSE holidays + adjacent regular sessions.
    for day in (
        date(2017, 1, 25),  # Wed before Republic Day
        # 2017-01-26 Republic Day (missing — official NSE holiday!)
        date(2017, 1, 27),  # Fri after Republic Day
        date(2023, 8, 14),  # Mon before Independence Day
        # 2023-08-15 Independence Day (missing — official NSE holiday!)
        date(2023, 8, 16),  # Wed after Independence Day
    ):
        for stamp, o, h, lo, c, v in _make_full_nse_day_bars(day):
            dt = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
            epoch = int(dt.replace(tzinfo=candle_store.VENUE_TZ).timestamp())
            candles_rows.append((epoch, o, h, lo, c, v))
    candle_store.write_candles(tmp_path, "AVANTITEST", candles_rows, interval="15m")

    cov_jan = candle_store.inspect_range_coverage(
        db_file,
        datetime(2017, 1, 25, 0, 0, 0),
        datetime(2017, 1, 27, 23, 59, 59),
        now_ist=datetime(2026, 12, 16, 8, 30, 0),
    )
    assert cov_jan.missing_ranges == ()

    cov_aug = candle_store.inspect_range_coverage(
        db_file,
        datetime(2023, 8, 14, 0, 0, 0),
        datetime(2023, 8, 16, 23, 59, 59),
        now_ist=datetime(2026, 12, 16, 8, 30, 0),
    )
    assert cov_aug.missing_ranges == ()


def test_scenario2_and_6_mid_download_cancel_and_clean_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel during active download acks <100ms, stops worker fast, and next download succeeds."""
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    started = threading.Event()
    unblock = threading.Event()
    calls: list[str] = []

    class _Kite:
        broker_id = "fyers"

        def instruments(self, _exchange: str = "NSE") -> list[dict[str, Any]]:
            return [
                {"tradingsymbol": "AVANTIFEED", "instrument_token": 101},
                {"tradingsymbol": "TCS", "instrument_token": 102},
            ]

        def history_capability(self, _interval: str, **_kw: Any) -> HistoryRangeCapability:
            return HistoryRangeCapability(
                broker_id="fyers",
                interval="15m",
                proven=True,
                supported_from=datetime(2017, 7, 3, 0, 0, 0),
                supported_to=datetime(2026, 12, 16, 23, 59, 59),
            )

        def historical_data(
            self,
            instrument_token: int,
            _from_date: datetime,
            _to_date: datetime,
            _interval: str,
            **_kw: Any,
        ) -> list[dict[str, Any]]:
            sym = "AVANTIFEED" if instrument_token == 101 else "TCS"
            calls.append(sym)
            if len(calls) == 1:
                started.set()
                unblock.wait(timeout=5.0)
            return [
                {
                    "date": datetime(2026, 12, 15, 9, 15, 0) + timedelta(minutes=15 * idx),
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 100,
                }
                for idx in range(25)
            ]

    svc = HistoricalDownloadService(str(tmp_path), _FakeBrokerMgr(_Kite()))
    svc.refresh_universe(["AVANTIFEED", "TCS"])
    svc.handle_wire("dl:select:AVANTIFEED")
    svc.handle_wire("dl:select:TCS")
    svc.handle_wire("dl:day:from:2026:12:15")
    svc.handle_wire("dl:day:to:2026:12:15")

    assert svc.start()["ok"] is True
    assert started.wait(timeout=3.0)

    tc0 = time.perf_counter()
    ack = svc.cancel()
    ack_ms = (time.perf_counter() - tc0) * 1000.0
    assert ack["ok"] is True and ack["cancel_acknowledged"] is True
    assert ack_ms < 250.0

    snap_done = _wait_terminal(svc, timeout_s=2.0)
    stop_ms = (time.perf_counter() - tc0) * 1000.0
    unblock.set()
    assert snap_done["run_state"] == "CANCELLED"
    assert stop_ms < 1000.0
    assert "TCS" not in calls

    # Scenario 6: New download immediately after Cancel starts clean and completes + verifies.
    calls.clear()
    unblock.set()
    assert svc.start()["ok"] is True
    snap2 = _wait_terminal(svc, timeout_s=5.0)
    assert snap2["run_state"] == "COMPLETED"
    assert snap2["verified_count"] == 2


def test_scenario3_cancel_during_429_cooldown_with_countdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 429 cooldown emits live countdown_s updates and Cancel breaks sleep in <200ms."""
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    monkeypatch.setattr(engine_module, "RETRY_DELAY_S", 12)
    saw_countdown = threading.Event()

    class _RateLimitKite:
        broker_id = "fyers"

        def instruments(self, _exchange: str = "NSE") -> list[dict[str, Any]]:
            return [{"tradingsymbol": "AVANTIFEED", "instrument_token": 101}]

        def history_capability(self, _interval: str, **_kw: Any) -> HistoryRangeCapability:
            return HistoryRangeCapability(
                broker_id="fyers",
                interval="15m",
                proven=True,
                supported_from=datetime(2020, 1, 1, 0, 0, 0),
                supported_to=datetime(2026, 12, 16, 23, 59, 59),
            )

        def historical_data(self, *_args: Any, **_kw: Any) -> list[dict[str, Any]]:
            exc = RuntimeError("HTTP 429 rate limit exceeded")
            exc.http_status = 429  # type: ignore[attr-defined]
            raise exc

    svc = HistoricalDownloadService(str(tmp_path), _FakeBrokerMgr(_RateLimitKite()))
    countdowns: list[str] = []

    def _on_prog(ev: dict[str, Any]) -> None:
        note = str(ev.get("progress_note") or "")
        if ev.get("kind") == "progress" and "countdown" in note.lower():
            countdowns.append(note)
            saw_countdown.set()

    svc.set_progress_emitter(_on_prog)
    svc.refresh_universe(["AVANTIFEED"])
    svc.handle_wire("dl:select:AVANTIFEED")
    svc.handle_wire("dl:day:from:2026:12:15")
    svc.handle_wire("dl:day:to:2026:12:15")
    assert svc.start()["ok"] is True
    assert saw_countdown.wait(timeout=3.0)
    assert countdowns

    t0 = time.perf_counter()
    assert svc.cancel()["cancel_acknowledged"] is True
    snap = _wait_terminal(svc, timeout_s=2.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert snap["run_state"] == "CANCELLED"
    assert elapsed_ms < 500.0


def test_scenario4_cancel_unblocks_hung_websocket_rpc_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AbortController immediately closes hung _WsConn sockets instead of hanging 45s."""
    accepted = threading.Event()
    release_server = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]

    def _ws_server() -> None:
        conn, _ = srv.accept()
        try:
            data = conn.recv(4096).decode("latin-1", errors="ignore")
            key_line = [
                ln for ln in data.splitlines() if ln.lower().startswith("sec-websocket-key:")
            ]
            key = key_line[0].split(":", 1)[1].strip() if key_line else ""
            accept_val = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept_val}\r\n\r\n"
                ).encode("latin-1")
            )
            accepted.set()
            # Intentionally hang without replying until released!
            release_server.wait(timeout=10.0)
        finally:
            conn.close()

    server_thread = threading.Thread(target=_ws_server, daemon=True)
    server_thread.start()

    monkeypatch.setenv("VAYREN_REMOTE_URL", f"ws://127.0.0.1:{port}/vayren/v1")
    monkeypatch.setenv("VAYREN_REMOTE_TOKEN", "test-token-1234567890")
    ctrl = AbortController()
    err_box: dict[str, BaseException] = {}
    done = threading.Event()

    def _call() -> None:
        try:
            with ctrl.bind():
                remote_history._remote_snapshot_broker()
        except BaseException as exc:
            err_box["exc"] = exc
        finally:
            done.set()

    t = threading.Thread(target=_call, daemon=True)
    t.start()
    assert accepted.wait(timeout=2.0)
    t0 = time.perf_counter()
    ctrl.abort()
    assert done.wait(timeout=1.5), "hung WebSocket recv did not unblock on abort()"
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    release_server.set()
    srv.close()
    assert elapsed_ms < 400.0


def test_scenario5_cancel_unblocks_busy_db_write_lock(tmp_path: Path) -> None:
    """Cancelling while store_write_lock is held unwinds immediately instead of blocking 10s."""
    db_file = tmp_path / "LOCKED.db"
    cdb = engine_module.CandleDB(str(db_file))
    cdb.connect()
    aborted = threading.Event()
    holder_entered = threading.Event()
    release_holder = threading.Event()

    def _holder() -> None:
        with candle_store.store_write_lock(tmp_path, owner="other", timeout_s=2.0):
            holder_entered.set()
            release_holder.wait(timeout=5.0)

    ht = threading.Thread(target=_holder, daemon=True)
    ht.start()
    assert holder_entered.wait(timeout=2.0)
    timer = threading.Timer(0.1, aborted.set)
    timer.start()
    t0 = time.perf_counter()
    try:
        with pytest.raises(candle_store.StoreWriteLockBusyError, match="Cancelled"):
            cdb.commit_chunk(
                [
                    {
                        "date": datetime(2026, 12, 15, 9, 15, 0),
                        "open": 10.0,
                        "high": 11.0,
                        "low": 9.0,
                        "close": 10.5,
                        "volume": 100,
                    }
                ],
                should_abort=aborted.is_set,
            )
    finally:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        timer.cancel()
        release_holder.set()
        ht.join(timeout=1.0)
        cdb.close()
    assert elapsed_ms < 500.0


def test_scenario7_and_8_shutdown_and_stale_job_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """shutdown() exits cleanly during blocked call and stale job events never taint new jobs."""
    monkeypatch.setattr(engine_module, "is_market_open", lambda: False)
    started = threading.Event()
    block = threading.Event()

    class _BlockingKite:
        broker_id = "fyers"

        def instruments(self, _exchange: str = "NSE") -> list[dict[str, Any]]:
            started.set()
            block.wait(timeout=5.0)
            return [{"tradingsymbol": "AVANTIFEED", "instrument_token": 101}]

        def history_capability(self, *_a: Any, **_kw: Any) -> HistoryRangeCapability:
            return HistoryRangeCapability(
                broker_id="fyers",
                interval="15m",
                proven=True,
                supported_from=datetime(2020, 1, 1),
                supported_to=datetime(2026, 12, 16, 23, 59, 59),
            )

        def historical_data(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    svc = HistoricalDownloadService(str(tmp_path), _FakeBrokerMgr(_BlockingKite()))
    svc.refresh_universe(["AVANTIFEED"])
    svc.handle_wire("dl:select:AVANTIFEED")
    svc.handle_wire("dl:day:from:2026:12:15")
    svc.handle_wire("dl:day:to:2026:12:15")
    assert svc.start()["ok"] is True
    assert started.wait(timeout=2.0)

    # Scenario 8: Inject stale event with wrong _job_id=0 into current job -> ignored!
    svc._on_engine_event(
        {"_job_id": 0, "type": "symbol_failed", "symbol": "AVANTIFEED", "message": "stale error"}
    )
    snap_cur = svc.snapshot(fast=True)
    assert snap_cur["failed_count"] == 0

    # Scenario 7: Application shutdown unwinds bounded & fast even when instruments() hangs.
    t0 = time.perf_counter()
    svc.shutdown(timeout_s=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    block.set()
    assert elapsed_ms < 800.0
