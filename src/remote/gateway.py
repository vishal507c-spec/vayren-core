"""Backend binding for the remote transport (adapter, no logic).

The remote server never talks to strategies, sessions, or brokers itself:
it talks to a :class:`BackendGateway`. The production binding
(:class:`HeadlessGateway`) delegates to the EXISTING headless backend
helpers — the same snapshot the native UI reads and the same action path
with the same safety gates — so remote commands can never bypass execution
mode, capital/risk validation, broker health, or reconciliation.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)


def _clamp_priority(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, min(5, parsed))


def _seconds_to_next_bar_close() -> float:
    """Seconds until the next venue 15m boundary (fallback: far future)."""
    try:
        from datetime import datetime

        from data.candle_policy import VENUE_TZ

        now = datetime.now(VENUE_TZ).replace(tzinfo=None)
        elapsed = (now.minute % 15) * 60 + now.second
        return float(15 * 60 - elapsed)
    except Exception:  # noqa: BLE001 - cadence helper must never break the loop
        return 3600.0


class BackendGateway:
    """Minimal backend surface the remote server needs (injectable)."""

    def get_snapshot(self) -> dict[str, Any]:
        """Current backend snapshot (live-service shape)."""
        raise NotImplementedError

    def apply_command(self, action: dict[str, Any]) -> dict[str, Any]:
        """Apply one control action; returns the fresh backend snapshot."""
        raise NotImplementedError

    def close(self) -> None:
        """Release backend resources (manager workers, if any)."""


def entry_signature(entry: dict[str, Any]) -> tuple[str, str, str, str]:
    """Identity of one activity entry for cursor diffing."""
    if not isinstance(entry, dict):
        return ("", "", "", "")
    return (
        str(entry.get("timestamp", "") or ""),
        str(entry.get("strategy", "") or ""),
        str(entry.get("symbol", "") or ""),
        str(entry.get("event", "") or ""),
    )


def new_entries(
    previous: list[dict[str, Any]], current: list[dict[str, Any]], *, cap: int = 20
) -> tuple[list[dict[str, Any]], bool]:
    """Incremental activity slice since the last poll (bounded).

    Finds the last previously-seen entry in the current list and returns
    everything after it. When the overlap is gone (restart, overflow) the
    tail is returned with ``resync=True`` so the client knows it missed
    history instead of silently seeing a partial stream.
    """
    cap = max(1, int(cap))
    if not current:
        return [], False
    if not previous:
        return list(current[-cap:]), True
    seen = {entry_signature(item) for item in previous}
    fresh: list[dict[str, Any]] = []
    for item in current:
        if entry_signature(item) in seen:
            fresh = []
        else:
            fresh.append(item)
    if not fresh:
        return [], False
    if len(fresh) >= len(current):
        return list(current[-cap:]), True
    return fresh[-cap:], False


class _LiveEngineClient:
    """JSON-lines pipe client to the dedicated LIVE engine process.

    Lockstep request/response over the child's stdin/stdout with request
    ids, a background reader thread, and hard timeouts. A failed call
    raises — the parent NEVER falls back to local execution (that would
    create a second order owner). The NEXT call after a crash restarts
    the child, which re-acquires the owner lock and reconciles from its
    persisted checkpoint before serving entries.
    """

    def __init__(self, data_dir: str, strategy_dir: str, *, mock: bool = False) -> None:
        self._data_dir = str(data_dir)
        self._strategy_dir = str(strategy_dir)
        self._mock = bool(mock)
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()
        self._seq = 0

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.alive:
            return
        src_dir = str(Path(__file__).resolve().parents[1])
        env = dict(os.environ)
        env.pop("VAYREN_LIVE_ENGINE_PROCESS", None)
        env["VAYREN_LIVE_ENGINE_CHILD"] = "1"
        env["PYTHONPATH"] = src_dir + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        argv = [
            sys.executable,
            "-u",
            "-m",
            "remote.live_engine_process",
            "--data-dir",
            self._data_dir,
            "--strategy-dir",
            self._strategy_dir,
        ]
        if self._mock:
            argv.append("--mock")
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        proc = self._proc
        # Fresh queue per spawn: a killed child's reader thread may still
        # deliver its EOF sentinel; it must never poison the new child.
        lines: queue.Queue[str | None] = queue.Queue()
        self._lines = lines

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lines.put(line)
            except Exception:  # noqa: BLE001 - reader EOF is the signal
                pass
            lines.put(None)

        threading.Thread(target=_reader, name="live-engine-reader", daemon=True).start()
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                raise RuntimeError("live engine process exited during startup")
            with contextlib.suppress(ValueError):
                payload = json.loads(line)
                if payload.get("ready"):
                    return
        raise TimeoutError("live engine process startup timed out")

    def call(self, op: str, action: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
        with self._lock:
            if not self.alive:
                self._proc = None
                self.start()
            assert self._proc is not None and self._proc.stdin is not None
            self._seq += 1
            req_id = self._seq
            self._proc.stdin.write(
                json.dumps({"v": 1, "id": req_id, "op": op, "action": action or {}}) + "\n"
            )
            self._proc.stdin.flush()
            deadline = time.monotonic() + timeout
            lines = self._lines
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"live engine {op} timed out")
                try:
                    line = lines.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError(f"live engine {op} timed out") from None
                if line is None:
                    raise RuntimeError("live engine process exited mid-request")
                with contextlib.suppress(ValueError):
                    payload = json.loads(line)
                    if payload.get("id") != req_id or payload.get("v") != 1:
                        continue
                    if payload.get("ok"):
                        return payload.get("result")
                    raise RuntimeError(str(payload.get("error") or "live engine error"))

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=5.0)
                if proc.poll() is None:
                    proc.kill()


class HeadlessGateway(BackendGateway):
    """Production binding over the existing headless backend.

    Importing this module starts nothing: the headless helpers (and the
    broker manager) are resolved lazily on first use, and this gateway
    never calls ``start`` — serving transport must never start trading.
    """

    def __init__(self, data_dir: str, strategy_dir: str) -> None:
        self._data_dir = str(data_dir)
        self._strategy_dir = str(strategy_dir)
        self._broker_manager: Any | None = None
        self._manager_started = False
        # Short-TTL snapshot coalescing: the poll loop, fresh connections
        # and lifecycle workers all read the same snapshot within
        # milliseconds of each other. Rebuilding the full service snapshot
        # (sessions × orders × reconciliation) per reader multiplied
        # backend work per poll. Reads within 250ms reuse one build;
        # every apply_command invalidates the cache.
        self._snapshot_cache: dict[str, Any] | None = None
        self._snapshot_cached_at: float = 0.0
        self._snapshot_lock = threading.Lock()
        self._snapshot_inflight: threading.Event | None = None
        self._candle_buffer_lock = threading.Lock()
        self._candle_buffer_service: Any | None = None
        self._buffer_stop = threading.Event()
        self._buffer_thread: threading.Thread | None = None
        self._buffer_rest_thread: threading.Thread | None = None
        self._buffer_reconnect_event = threading.Event()
        self._buffer_process: subprocess.Popen | None = None
        self._live_client: _LiveEngineClient | None = None
        self._live_client_lock = threading.Lock()
        self._market_stream_lock = threading.Lock()
        self._market_stream_symbol: str = ""
        self._market_stream_symbols: dict[str, str] = {}
        self._market_stream_last_poll: float = 0.0
        self._market_stream_consumer: str = "market_chart"
        self._ec2_ws_consumer: str = "ec2_candle_buffer"
        self._ec2_ws_subscribed: tuple[str, ...] = ()
        self._ec2_ws_engine: Any | None = None
        self._ec2_ws_was_connected: bool = False
        self._daily_tick_last: float = 0.0
        # Lightweight per-stage WS collection diagnostics (Dec-16 lesson: a
        # silent contract mismatch dropped every tick with no trace). Counts
        # are process-lifetime and surfaced via candle_buffer status.
        self._ec2_ws_diag: dict[str, int] = {
            "polled": 0,
            "submitted": 0,
            "accepted": 0,
            "formation_rejected": 0,
            "dropped_no_symbol": 0,
            "dropped_no_price": 0,
            "bars_emitted": 0,
            "bars_inserted": 0,
            "bars_quarantined": 0,
            "bars_skipped_unverified": 0,
        }
        # -inf so the first dropping step always alarms (a fresh runner's
        # monotonic clock can be <60s since boot).
        self._ec2_ws_last_alarm_mono: float = float("-inf")

    def daily_startup_tick(self) -> dict[str, Any]:
        """Claim EC2 daily-startup timer requests (throttled, never raises).

        The systemd timer CLI publishes request files under the data dir;
        the headless tick executes them here — in the gateway process that
        owns the shared broker manager — on a dedicated thread. Called from
        the server poll loop, including with zero clients connected.
        """
        if self._live_process_enabled():
            # Daily-startup requests execute ONLY in the owner process.
            try:
                result = self._ensure_live_client().call("daily_tick", timeout=120.0)
                if isinstance(result, dict):
                    return result
            except Exception as exc:  # noqa: BLE001
                logger.warning("delegated daily startup tick failed: %s", exc)
            return {"consumed": False, "executing": False}
        now = time.monotonic()
        if now - self._daily_tick_last < 2.0:
            return {"consumed": False, "executing": False}
        self._daily_tick_last = now
        try:
            from app.headless import _daily_startup_tick

            return _daily_startup_tick(self._data_dir, self._strategy_dir, self._ensure_manager())
        except Exception as exc:  # noqa: BLE001
            logger.warning("daily startup tick failed: %s", exc)
            return {"consumed": False, "executing": False}

    def _ensure_manager(self) -> Any | None:
        """The SYSTEM broker manager — shared singleton, not a second instance.

        Headless IPC and the EC2 gateway use the same authoritative manager
        (same worker, same venue registration, same snapshot source), so local
        and remote views can never drift.
        """
        if self._manager_started:
            return self._broker_manager
        self._manager_started = True
        try:
            import broker.providers  # noqa: F401
            from app.services.broker_manager import shared_manager

            self._broker_manager = shared_manager(self._data_dir)
        except Exception:
            self._broker_manager = None
        return self._broker_manager

    def _invalidate_snapshot_cache(self) -> None:
        with self._snapshot_lock:
            self._snapshot_cache = None
            self._snapshot_cached_at = 0.0

    # ── dedicated LIVE engine process (Phase-3 isolation, opt-in) ───────

    def _live_process_enabled(self) -> bool:
        return (
            os.environ.get("VAYREN_LIVE_ENGINE_PROCESS", "").strip() == "1"
            and os.environ.get("VAYREN_LIVE_ENGINE_CHILD", "").strip() != "1"
        )

    def _ensure_live_client(self) -> _LiveEngineClient:
        with self._live_client_lock:
            if self._live_client is None:
                self._live_client = _LiveEngineClient(
                    self._data_dir,
                    self._strategy_dir,
                    mock=os.environ.get("VAYREN_LIVE_ENGINE_MOCK", "").strip() == "1",
                )
            return self._live_client

    def engines_status(self) -> dict[str, Any]:
        """Engine topology for the health UI (truthful, never fake-healthy)."""
        if self._live_process_enabled():
            client = self._live_client
            live: dict[str, Any] = {
                "mode": "process",
                "pid": client.pid if client else None,
                "alive": bool(client and client.alive),
            }
        else:
            live = {"mode": "inprocess", "pid": os.getpid(), "alive": True}
        buf_proc = self._buffer_process
        if buf_proc is not None:
            candle: dict[str, Any] = {
                "mode": "process",
                "pid": buf_proc.pid,
                "alive": buf_proc.poll() is None,
            }
        elif self._buffer_thread is not None and self._buffer_thread.is_alive():
            candle = {"mode": "thread", "pid": os.getpid(), "alive": True}
        else:
            candle = {"mode": "inprocess", "pid": os.getpid(), "alive": False}
        return {"live_engine": live, "candle_engine": candle}

    def _inject_engines(self, snap: dict[str, Any]) -> dict[str, Any]:
        """Attach engine topology only in process modes (default shape kept)."""
        if self._live_process_enabled() or self._buffer_process is not None:
            snap["engines"] = self.engines_status()
        return snap

    def _delegated_snapshot(self) -> dict[str, Any]:
        try:
            result = self._ensure_live_client().call("snapshot", timeout=60.0)
            if isinstance(result, dict):
                return self._inject_engines(result)
            raise RuntimeError("live engine returned a non-dict snapshot")
        except Exception as exc:  # noqa: BLE001 - fail-closed, never fake-healthy
            logger.warning("live engine snapshot unavailable: %s", exc)
            return {
                "live_engine_unavailable": True,
                "error": str(exc),
                "sessions": [],
                "engines": self.engines_status(),
            }

    def get_snapshot(self) -> dict[str, Any]:
        """Fresh live-service snapshot (same source as the native UI).

        The authoritative unified broker session rides on EVERY snapshot —
        not only after broker commands — so the remote SYSTEM panel and
        LIVE always read the same EC2-owned session state and can never
        render opposite verdicts from different sections.

        Single-flight & coalesced: calls within 250ms share one backend
        build, and concurrent misses wait on the in-flight owner instead of
        stampeding into simultaneous builds.
        """
        if self._live_process_enabled():
            return self._delegated_snapshot()
        inflight: threading.Event | None = None
        owner_event: threading.Event | None = None
        now = time.monotonic()
        with self._snapshot_lock:
            cached = self._snapshot_cache
            if cached is not None and (now - self._snapshot_cached_at) < 0.25:
                return cached
            if self._snapshot_inflight is not None:
                inflight = self._snapshot_inflight
            else:
                owner_event = threading.Event()
                self._snapshot_inflight = owner_event

        if inflight is not None:
            finished = inflight.wait(timeout=5.0)
            with self._snapshot_lock:
                if (
                    self._snapshot_cache is not None
                    and (time.monotonic() - self._snapshot_cached_at) < 5.0
                ):
                    return self._snapshot_cache
            if not finished:
                raise TimeoutError("backend snapshot build timed out")

        assert owner_event is not None or self._snapshot_cache is None
        need_cleanup = False
        if owner_event is None:
            with self._snapshot_lock:
                if self._snapshot_inflight is None:
                    owner_event = threading.Event()
                    self._snapshot_inflight = owner_event
        if owner_event is not None:
            need_cleanup = True

        try:
            from app.headless import _trading_service_snapshot

            live = _trading_service_snapshot(
                self._data_dir, self._strategy_dir, self._ensure_manager()
            )
            with contextlib.suppress(Exception):
                manager = self._ensure_manager()
                if manager is not None and isinstance(live, dict):
                    active = str((manager.snapshot() or {}).get("active_broker", "") or "")
                    if active:
                        live["broker_session"] = manager.get_session_snapshot(active)
            if isinstance(live, dict):
                with self._snapshot_lock:
                    self._snapshot_cache = live
                    self._snapshot_cached_at = time.monotonic()
                return self._inject_engines(live)
            return live
        finally:
            if need_cleanup and owner_event is not None:
                with self._snapshot_lock:
                    if self._snapshot_inflight is owner_event:
                        self._snapshot_inflight = None
                owner_event.set()

    def apply_command(self, action: dict[str, Any]) -> dict[str, Any]:
        """One control action through the existing gated action path."""
        from app.headless import _live_action

        act = dict(action)
        if self._live_process_enabled():
            # Single-owner rule: EVERY command executes in the child only.
            # On failure we return a refusal — never a local fallback.
            try:
                result = self._ensure_live_client().call("command", act, timeout=180.0)
                return result if isinstance(result, dict) else {"ok": True, "result": result}
            except Exception as exc:  # noqa: BLE001
                logger.warning("live engine command unavailable: %s", exc)
                return {
                    "ok": False,
                    "reason": f"live engine process unavailable: {exc}",
                }
        name = str(act.get("action", "") or "").strip().lower()
        if name != "market_stream":
            self._invalidate_snapshot_cache()
        # Broker session commands go straight to the authoritative manager
        # (same path the local SYSTEM screen uses) — never a parallel flow.
        if name in (
            "connect_broker",
            "disconnect_broker",
            "revoke_session",
            "broker_status",
            "save_broker_credentials",
            "safe_disconnect",
        ):
            return self._apply_broker_command(act)
        if name == "broker_history":
            return self._apply_broker_history(act)
        if name == "candle_buffer":
            return self._apply_candle_buffer(act)
        if name == "market_stream":
            return self._apply_market_stream(act)
        if name == "download_action":
            wire = str(act.get("wire", "") or "").strip()
            if wire in ("dl:download", "dl:retry", "dl:retry-failed", "dl:include-missing"):
                return {
                    "ok": False,
                    "reason": (
                        "Historical download writes only to local PC candle DBs "
                        "(D:\\ZerodhaTradingData) — EC2 candle DB writes are disabled."
                    ),
                }
            # Read-only download inspection only (never writes EC2 candle DBs).
            from app.headless import _download_action, _ensure_download_service

            _ensure_download_service(self._data_dir, self._ensure_manager())
            result = _download_action({"action": wire})
            return {
                "download": result["snapshot"],
                "ok": bool(result.get("outcome", {}).get("ok", True)),
                "reason": str(result.get("outcome", {}).get("reason", "") or ""),
            }
        return _live_action(
            self._data_dir,
            self._strategy_dir,
            act,
            self._ensure_manager(),
        )

    def _apply_broker_history(self, action: dict[str, Any]) -> dict[str, Any]:
        """Read-only broker symbol/candle proxy for local desktop downloads.

        Never reads or writes any EC2 candle DB.
        """
        from datetime import datetime

        from data.download_broker_adapter import _selected_broker

        manager = self._ensure_manager()
        if manager is None:
            return {"ok": False, "error": "broker backend unavailable"}
        try:
            broker_id = _selected_broker(manager)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        op = str(action.get("op") or "").strip()
        if op == "status":
            return {"ok": True, "broker_id": broker_id}

        adapter = manager.read_only_adapter(broker_id)
        if adapter is None:
            return {"ok": False, "error": f"No authenticated session for {broker_id!r}"}

        try:
            if op == "resolve_nse_symbols":
                symbols = [
                    str(s).strip().upper() for s in (action.get("symbols") or []) if str(s).strip()
                ]
                if hasattr(adapter, "resolve_nse_symbols") and symbols:
                    rows = list(adapter.resolve_nse_symbols(symbols))
                elif hasattr(adapter, "nse_instruments"):
                    rows = list(adapter.nse_instruments())
                else:
                    rows = list(adapter.instruments("NSE"))
                if symbols:
                    wanted = set(symbols)
                    rows = [
                        r
                        for r in rows
                        if str(r.get("tradingsymbol") or "").strip().upper() in wanted
                    ]
                return {"ok": True, "broker_id": broker_id, "rows": rows}

            if op == "fetch_candles":
                symbol = str(action.get("symbol") or "").strip().upper()
                interval = str(action.get("interval") or "").strip()
                start_dt = datetime.fromisoformat(str(action.get("start_iso") or ""))
                end_dt = datetime.fromisoformat(str(action.get("end_iso") or ""))
                if hasattr(adapter, "fetch_candles"):
                    from broker.common.api_governance import (
                        PRIORITY_MANUAL_DOWNLOAD,
                        call_with_priority,
                    )

                    prio = _clamp_priority(action.get("priority"), PRIORITY_MANUAL_DOWNLOAD)
                    raw_rows = list(
                        call_with_priority(
                            adapter.fetch_candles, prio, symbol, interval, start_dt, end_dt
                        )
                    )
                else:
                    raw_rows = list(adapter.historical_data(0, start_dt, end_dt, interval))
                candles: list[dict[str, Any]] = []
                for row in raw_rows:
                    d = row.get("date")
                    date_str = d.isoformat() if isinstance(d, datetime) else str(d or "")
                    candles.append(
                        {
                            "date": date_str,
                            "open": float(row.get("open", 0.0)),
                            "high": float(row.get("high", 0.0)),
                            "low": float(row.get("low", 0.0)),
                            "close": float(row.get("close", 0.0)),
                            "volume": int(row.get("volume", 0)),
                        }
                    )
                return {"ok": True, "broker_id": broker_id, "candles": candles}
        except Exception as exc:
            return {
                "ok": False,
                "broker_id": broker_id,
                "http_status": getattr(exc, "http_status", None),
                "venue_code": getattr(exc, "venue_code", None),
                "raw_error": getattr(exc, "raw_error", ""),
                "error": str(exc),
                "retry_after_s": getattr(exc, "retry_after_s", None),
                "retry_at": getattr(exc, "retry_at", None),
            }
        return {"ok": False, "error": f"unknown broker_history op: {op!r}"}

    def _buffer_broker_status(self) -> tuple[bool, str]:
        from data.download_broker_adapter import _selected_broker

        manager = self._ensure_manager()
        if manager is None:
            return False, "broker backend unavailable"
        try:
            broker_id = _selected_broker(manager)
            if not broker_id:
                return False, "no broker selected"
            snap = manager.get_session_snapshot(broker_id)
            state = str((snap or {}).get("state") or (snap or {}).get("status") or "").strip()
            if state.upper() != "CONNECTED" or not bool((snap or {}).get("auth_valid", True)):
                return False, f"broker {broker_id} not connected"
            if manager.read_only_adapter(broker_id) is None:
                return False, f"no authenticated session for {broker_id}"
            return True, broker_id
        except Exception as exc:
            return False, str(exc)

    def _buffer_history_fetch(
        self, symbol: str, interval: str, start_dt: Any, end_dt: Any
    ) -> list[Any]:
        from data.download_broker_adapter import _selected_broker

        manager = self._ensure_manager()
        if manager is None:
            raise RuntimeError("broker backend unavailable")
        broker_id = _selected_broker(manager)
        adapter = manager.read_only_adapter(broker_id)
        if adapter is None:
            raise RuntimeError(f"No authenticated session for {broker_id!r}")
        if hasattr(adapter, "fetch_candles"):
            from broker.common.api_governance import (
                PRIORITY_COLLECTOR,
                call_with_priority,
            )

            return list(
                call_with_priority(
                    adapter.fetch_candles, PRIORITY_COLLECTOR, symbol, interval, start_dt, end_dt
                )
            )
        return list(adapter.historical_data(0, start_dt, end_dt, interval))

    def _get_candle_buffer_service(self) -> Any:
        with self._candle_buffer_lock:
            if self._candle_buffer_service is None:
                from app.services.ec2_candle_buffer_service import EC2CandleBufferService

                self._candle_buffer_service = EC2CandleBufferService(
                    Path(self._data_dir) / "candle_buffer",
                    history_fn=self._buffer_history_fetch,
                    broker_status_fn=self._buffer_broker_status,
                )
            return self._candle_buffer_service

    def _get_ec2_ws_engine(self) -> Any:
        """Lazy multi-symbol WS -> 15m candle engine writing directly to EC2 buffer."""
        if self._ec2_ws_engine is None:
            from app.services.live_market_candle_service import LiveMarketCandleService

            svc = self._get_candle_buffer_service()

            def _on_closed_bar(
                sym: str, bar: tuple[str, float, float, float, float, int, bool]
            ) -> None:
                stamp, op, hi, lo, cl, vol, vol_unverified = bar
                self._ec2_ws_diag["bars_emitted"] += 1
                res = svc.ingest_closed_15m_bars(
                    sym,
                    [(stamp, op, hi, lo, cl, vol)],
                    volume_unverified=bool(vol_unverified),
                )
                if isinstance(res, Mapping):
                    self._ec2_ws_diag["bars_inserted"] += int(res.get("inserted") or 0)
                    self._ec2_ws_diag["bars_quarantined"] += int(res.get("quarantined") or 0)
                    self._ec2_ws_diag["bars_skipped_unverified"] += int(
                        res.get("skipped_unverified") or 0
                    )

            self._ec2_ws_engine = LiveMarketCandleService(
                Path(self._data_dir) / "candle_buffer" / "ws_engine",
                on_closed_bar=_on_closed_bar,
                skip_local_persist=True,
            )
        return self._ec2_ws_engine

    def _step_ec2_ws_collector(self, svc: Any) -> bool:
        """Drive independent EC2 WebSocket tick collection + 15m bar building."""
        from datetime import datetime

        from data.candle_policy import VENUE_TZ

        sync_res = svc.sync_authoritative_universe(self._data_dir)
        sub = svc.get_subscription()
        target_syms = tuple(sub.symbols)
        if not target_syms and sync_res.get("symbols"):
            target_syms = tuple(str(s) for s in sync_res["symbols"])

        md, detail, connected = self._active_market_data_face()
        if md is None or not connected:
            if self._ec2_ws_was_connected:
                self._ec2_ws_was_connected = False
            svc.note_ws_tick(
                status=f"DISCONNECTED ({detail})" if detail else "DISCONNECTED",
                tick_count=0,
            )
            return False

        reconnected = not self._ec2_ws_was_connected
        self._ec2_ws_was_connected = True
        engine = self._get_ec2_ws_engine()
        engine.set_formation_symbols(target_syms)

        if hasattr(md, "register_consumer"):
            with contextlib.suppress(Exception):
                md.register_consumer(self._ec2_ws_consumer)

        if target_syms != self._ec2_ws_subscribed and target_syms:
            venue_syms = tuple(v for v in (self._venue_symbol_for_nse(s) for s in target_syms) if v)
            if venue_syms and hasattr(md, "subscribe"):
                with contextlib.suppress(Exception):
                    try:
                        md.subscribe(venue_syms, owner=self._ec2_ws_consumer)
                    except TypeError:
                        md.subscribe(venue_syms)
            self._ec2_ws_subscribed = target_syms

        if not target_syms:
            svc.note_ws_tick(status="IDLE_EMPTY", tick_count=0)
            return False

        try:
            raw_quotes = md.poll(consumer_id=self._ec2_ws_consumer) if hasattr(md, "poll") else ()
        except TypeError:
            raw_quotes = md.poll() if hasattr(md, "poll") else ()
        except Exception:
            raw_quotes = ()

        now_naive = datetime.now(VENUE_TZ).replace(tzinfo=None)
        polled_before = self._ec2_ws_diag["polled"]
        ticks: list[dict[str, Any]] = []
        # poll() contract (ALL faces): returns quote DICTS
        # {symbol, price, timestamp, volume, volume_kind, exchange_timestamp,
        # raw_ltp_present}. The previous object-attribute conversion dropped
        # every dict tick silently (Dec-16: ws_ticks_seen stuck at 0 while
        # the feed decoded fine). Accept Mapping and legacy objects alike,
        # pass volume_kind/raw_ltp_present through untouched, and count
        # every drop reason — silent loss must never happen again.
        for q in raw_quotes or ():
            self._ec2_ws_diag["polled"] += 1
            is_map = isinstance(q, Mapping)
            raw_sym = str((q.get("symbol") if is_map else getattr(q, "symbol", "")) or "")
            bare = self._normalize_bare_symbol(raw_sym)
            if not bare:
                self._ec2_ws_diag["dropped_no_symbol"] += 1
                continue
            price_raw = (
                q.get("price", q.get("last_price", q.get("ltp")))
                if is_map
                else (
                    getattr(q, "price", None)
                    or getattr(q, "last_price", None)
                    or getattr(q, "ltp", None)
                )
            )
            try:
                price = float(price_raw or 0.0)
            except (TypeError, ValueError):
                price = 0.0
            if not (price > 0.0 and price == price and price not in (float("inf"), float("-inf"))):
                self._ec2_ws_diag["dropped_no_price"] += 1
                continue
            ts_val = (
                q.get("exchange_timestamp") if is_map else getattr(q, "exchange_timestamp", None)
            )
            if ts_val is None:
                ts_val = (
                    q.get("timestamp")
                    if is_map
                    else (getattr(q, "timestamp", None) or getattr(q, "epoch", None))
                )
            if isinstance(ts_val, str) and ts_val.strip():
                ts_str = ts_val.strip()
            elif (
                isinstance(ts_val, (int, float))
                and not isinstance(ts_val, bool)
                and float(ts_val) > 0
            ):
                ts_str = (
                    datetime.fromtimestamp(float(ts_val), VENUE_TZ).replace(tzinfo=None).isoformat()
                )
            else:
                ts_str = now_naive.isoformat()
            tick: dict[str, Any] = {
                "symbol": bare,
                "price": price,
                "timestamp": ts_str,
                "volume": q.get("volume") if is_map else getattr(q, "volume", None),
            }
            vkind = q.get("volume_kind") if is_map else getattr(q, "volume_kind", None)
            if vkind:
                tick["volume_kind"] = vkind
            raw_ltp = q.get("raw_ltp_present") if is_map else getattr(q, "raw_ltp_present", None)
            if raw_ltp is not None:
                tick["raw_ltp_present"] = bool(raw_ltp)
            ticks.append(tick)
        if ticks:
            self._ec2_ws_diag["submitted"] += len(ticks)
            ingest_res = engine.ingest_ticks(ticks, now_ist=now_naive)
            if isinstance(ingest_res, Mapping):
                self._ec2_ws_diag["accepted"] += int(ingest_res.get("accepted") or 0)
                self._ec2_ws_diag["formation_rejected"] += int(ingest_res.get("rejected") or 0)
            svc.note_ws_tick(now_ist=now_naive, status="STREAMING", tick_count=len(ticks))
        else:
            # Anti-silent-drop alarm — PER-STEP delta only: quotes delivered
            # THIS step but none submitted. An empty poll (market closed)
            # must stay silent; the cumulative counter would alarm forever.
            step_polled = self._ec2_ws_diag["polled"] - polled_before
            if step_polled > 0 and time.monotonic() - self._ec2_ws_last_alarm_mono >= 60.0:
                self._ec2_ws_last_alarm_mono = time.monotonic()
                logger.warning(
                    "ec2 ws collector: polled %s quotes this step submitted=0 "
                    "(dropped_no_symbol=%s dropped_no_price=%s) — poll contract mismatch?",
                    step_polled,
                    self._ec2_ws_diag["dropped_no_symbol"],
                    self._ec2_ws_diag["dropped_no_price"],
                )
            svc.note_ws_tick(now_ist=now_naive, status="AWAITING_TICKS", tick_count=0)
        engine.flush_closed(now_ist=now_naive)
        return reconnected

    def start_candle_buffer_loop(self, *, interval_s: float = 60.0) -> None:
        """Start EC2 WS tick collection and REST recovery on SEPARATE threads.

        Phase-2 isolation: the WS step must never wait for a REST history
        cycle. Previously both ran on one thread, so a slow/429-throttled
        collect_once() starved WS polling for its whole duration and the
        shared face buffer filled behind it. The service's own
        single-collector guard keeps REST cycles single-flight.
        """
        with self._candle_buffer_lock:
            if self._buffer_thread is not None and self._buffer_thread.is_alive():
                return
            if self._buffer_process is not None and self._buffer_process.poll() is None:
                return
            if os.environ.get("VAYREN_CANDLE_ENGINE_PROCESS", "").strip() == "1":
                # Dedicated candle-engine OS process (Phase-3 isolation,
                # opt-in): the child owns WS+REST collection against the
                # same buffer DB; this gateway keeps in-process loops OFF.
                # Rollback is simply unsetting the env var + restart.
                try:
                    engine_spec = importlib.util.find_spec("remote.candle_engine_process")
                except (ImportError, AttributeError, ValueError):
                    engine_spec = None
                if engine_spec is None:
                    # Unsupported setting: keep the supported in-process path
                    # alive instead of silently disabling candle collection.
                    logger.warning(
                        "VAYREN_CANDLE_ENGINE_PROCESS=1 ignored: "
                        "remote.candle_engine_process is not available; "
                        "using in-process candle collection"
                    )
                else:
                    src_dir = str(Path(__file__).resolve().parents[1])
                    env = dict(os.environ)
                    env["PYTHONPATH"] = src_dir + os.pathsep + env.get("PYTHONPATH", "")
                    argv = [
                        sys.executable,
                        "-m",
                        "remote.candle_engine_process",
                        "--data-dir",
                        str(self._data_dir),
                        "--strategy-dir",
                        str(self._strategy_dir),
                    ]
                    if os.environ.get("VAYREN_MARKET_RING", "").strip() == "1":
                        # Ring transport: the candle child forms candles from
                        # the shared-memory ring the live fanout writes into.
                        argv += [
                            "--ring-name",
                            os.environ.get("VAYREN_MARKET_RING_NAME", "").strip()
                            or "vayren_tick_ring",
                        ]
                    self._buffer_process = subprocess.Popen(argv, env=env)
                    logger.info("candle engine process started pid=%s", self._buffer_process.pid)
                    return
            self._buffer_stop.clear()
            self._buffer_reconnect_event.clear()
            poll_s = max(5.0, float(interval_s))
            ws_tick_interval_s = min(2.0, poll_s)

            def _ws_loop() -> None:
                if self._buffer_stop.wait(timeout=1.5):
                    return
                while not self._buffer_stop.is_set():
                    try:
                        svc = self._get_candle_buffer_service()
                        if self._step_ec2_ws_collector(svc):
                            self._buffer_reconnect_event.set()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("ec2 ws candle step failed: %s", exc)
                    if self._buffer_stop.wait(timeout=ws_tick_interval_s):
                        break

            def _rest_loop() -> None:
                if self._buffer_stop.wait(timeout=2.5):
                    return
                next_rest_at = 0.0
                while not self._buffer_stop.is_set():
                    due_in = max(0.0, next_rest_at - time.monotonic())
                    signalled = self._buffer_reconnect_event.wait(timeout=due_in)
                    if self._buffer_stop.is_set():
                        break
                    if not signalled and time.monotonic() < next_rest_at:
                        continue
                    self._buffer_reconnect_event.clear()
                    try:
                        svc = self._get_candle_buffer_service()
                        svc.collect_once()
                        wait_rest = min(poll_s, _seconds_to_next_bar_close() + 2.0)
                        next_rest_at = time.monotonic() + max(5.0, wait_rest)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("ec2 candle buffer cycle failed: %s", exc)
                        next_rest_at = time.monotonic() + poll_s

            thread = threading.Thread(
                target=_ws_loop,
                name="ec2-candle-buffer",
                daemon=True,
            )
            self._buffer_thread = thread
            thread.start()
            rest_thread = threading.Thread(
                target=_rest_loop,
                name="ec2-candle-rest",
                daemon=True,
            )
            self._buffer_rest_thread = rest_thread
            rest_thread.start()

    def stop_candle_buffer_loop(self) -> None:
        """Stop the background 15m candle buffer collector loop cleanly."""
        proc = self._buffer_process
        if proc is not None:
            self._buffer_process = None
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=5.0)
                if proc.poll() is None:
                    proc.kill()
        self._buffer_stop.set()
        self._buffer_reconnect_event.set()
        thread = self._buffer_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._buffer_thread = None
        rest_thread = self._buffer_rest_thread
        if rest_thread is not None and rest_thread is not threading.current_thread():
            rest_thread.join(timeout=3.0)
        self._buffer_rest_thread = None
        md, _bid, _ok = self._active_market_data_face()
        if md is not None and hasattr(md, "unregister_consumer"):
            with contextlib.suppress(Exception):
                md.unregister_consumer(self._ec2_ws_consumer)

    def _apply_candle_buffer(self, action: dict[str, Any]) -> dict[str, Any]:
        """Execute one bounded EC2 closed-15m candle buffer RPC operation."""
        from datetime import datetime

        svc = self._get_candle_buffer_service()
        op = str(action.get("op") or "").strip()
        try:
            if op == "status":
                status = svc.status()
                # Attach the account-level FYERS budget consumption from the
                # manager/governor so PC health surfaces show real persisted usage.
                with contextlib.suppress(Exception):
                    manager = self._ensure_manager()
                    if manager is not None and hasattr(manager, "api_usage_summary"):
                        status["api_usage"] = manager.api_usage_summary("fyers")
                    elif manager is not None:
                        from data.download_broker_adapter import _selected_broker

                        adapter = manager.read_only_adapter(_selected_broker(manager))
                        summary_fn = getattr(adapter, "api_usage_summary", None)
                        if callable(summary_fn):
                            status["api_usage"] = summary_fn()
                with contextlib.suppress(Exception):
                    status["ws_diagnostics"] = dict(self._ec2_ws_diag)
                return {"ok": True, "status": status}
            if op == "set_subscription":
                from app.services.live_universe_authority import NON_AUTHORITATIVE_CLIENT_SOURCES

                raw_syms = action.get("symbols") or []
                symbols = [str(s).strip().upper() for s in raw_syms if str(s).strip()]
                exp_ver = action.get("expected_version")
                src = str(action.get("source") or "local-pc").strip() or "local-pc"
                src_lower = src.lower()
                if src_lower in NON_AUTHORITATIVE_CLIENT_SOURCES:
                    return {
                        "ok": False,
                        "ack": False,
                        "rejected": True,
                        "error": f"non-authoritative client overwrite rejected (source={src})",
                    }
                has_authoritative_file = (
                    Path(self._data_dir) / "live" / "strategy_universes.json"
                ).exists()
                if has_authoritative_file and src_lower != "ec2-live-authority":
                    return {
                        "ok": False,
                        "ack": False,
                        "rejected": True,
                        "error": (
                            "EC2 owns authoritative LIVE strategy_universes.json; "
                            f"refused client overwrite (source={src})"
                        ),
                    }
                return svc.set_subscription(
                    symbols,
                    expected_version=int(exp_ver) if exp_ver is not None else None,
                    source=src,
                )
            if op == "pull_candles":
                raw_syms = action.get("symbols")
                symbols = (
                    [str(s).strip().upper() for s in raw_syms if str(s).strip()]
                    if isinstance(raw_syms, list)
                    else None
                )
                since = action.get("since_by_symbol")
                limit = int(action.get("limit") or 1500)
                include_status = bool(action.get("include_status", True))
                return svc.pull_candles(
                    symbols=symbols,
                    since_by_symbol=dict(since) if isinstance(since, dict) else None,
                    limit=limit,
                    include_status=include_status,
                )
            if op == "ack_candles":
                raw_items = action.get("items") or []
                items: list[tuple[str, str]] = [
                    (str(e[0]), str(e[1]))
                    for e in raw_items
                    if isinstance(e, (list, tuple)) and len(e) >= 2
                ]
                include_status = bool(action.get("include_status", True))
                return svc.ack_candles(
                    items,
                    ack_token=str(action.get("ack_token") or ""),
                    include_status=include_status,
                )
            if op == "pull_delta":
                raw_syms = action.get("symbols")
                symbols = (
                    [str(s).strip().upper() for s in raw_syms if str(s).strip()]
                    if isinstance(raw_syms, list)
                    else None
                )
                raw_cursors = action.get("cursors")
                cursors = (
                    {str(k).strip().upper(): max(0, int(v or 0)) for k, v in raw_cursors.items()}
                    if isinstance(raw_cursors, dict)
                    else {}
                )
                return svc.pull_delta(
                    symbols=symbols,
                    cursors=cursors,
                    limit=int(action.get("limit") or 1500),
                    include_pending=bool(action.get("include_pending", True)),
                    include_status=bool(action.get("include_status", True)),
                )
            if op == "reconcile_delta":
                raw_syms = action.get("symbols")
                symbols = (
                    [str(s).strip().upper() for s in raw_syms if str(s).strip()]
                    if isinstance(raw_syms, list)
                    else None
                )
                return svc.reconcile_delta(
                    symbols=symbols,
                    limit=int(action.get("limit") or 1500),
                    include_status=bool(action.get("include_status", True)),
                )
            if op == "ack_delta":
                raw_items = action.get("items") or []
                delta_items: list[Any] = [
                    dict(e) if isinstance(e, dict) else e
                    for e in raw_items
                    if isinstance(e, (dict, list, tuple))
                ]
                return svc.ack_delta(
                    batch_id=str(action.get("batch_id") or ""),
                    items=delta_items,
                    digest=str(action.get("digest") or ""),
                    consumer_id=str(action.get("consumer_id") or ""),
                    ack_token=str(action.get("ack_token") or ""),
                    include_status=bool(action.get("include_status", False)),
                )
            if op == "wait_for_delta":
                raw_syms = action.get("symbols")
                symbols = (
                    [str(s).strip().upper() for s in raw_syms if str(s).strip()]
                    if isinstance(raw_syms, list)
                    else None
                )
                raw_cursors = action.get("cursors")
                cursors = (
                    {str(k).strip().upper(): max(0, int(v or 0)) for k, v in raw_cursors.items()}
                    if isinstance(raw_cursors, dict)
                    else {}
                )
                return svc.wait_for_delta(
                    symbols=symbols,
                    cursors=cursors,
                    timeout_s=float(action.get("timeout_s") or 5.0),
                )
            if op == "acquire_worker_lease":
                return svc.acquire_worker_lease(
                    consumer_id=str(action.get("consumer_id") or ""),
                    mode=str(action.get("mode") or "v2"),
                    lease_seconds=int(action.get("lease_seconds") or 90),
                )
            if op == "release_worker_lease":
                return svc.release_worker_lease(consumer_id=str(action.get("consumer_id") or ""))
            if op == "delta_status":
                now_raw = str(action.get("now_iso") or "").strip()
                now_dt = datetime.fromisoformat(now_raw) if now_raw else None
                return svc.delta_status(now_ist=now_dt)
            if op == "retention_dry_run":
                now_raw = str(action.get("now_iso") or "").strip()
                now_dt = datetime.fromisoformat(now_raw) if now_raw else None
                report = svc.retention_dry_run(
                    now_ist=now_dt,
                    warmup_days=int(action.get("warmup_days") or 30),
                    retention_days=int(action.get("retention_days") or 7),
                )
                return {"ok": True, "dry_run": True, "report": report}
            if op == "collect_once":
                now_raw = str(action.get("now_iso") or "").strip()
                now_dt = datetime.fromisoformat(now_raw) if now_raw else None
                lookback = int(action.get("lookback_days") or 7)
                return svc.collect_once(now_ist=now_dt, lookback_days=lookback)
            if op == "audit_backlog":
                # Read-only LIVE vs non-LIVE backlog audit. No broker calls,
                # no ACK/prune — safe to run in production data dirs.
                now_raw = str(action.get("now_iso") or "").strip()
                now_dt = datetime.fromisoformat(now_raw) if now_raw else None
                return {"ok": True, "audit": svc.audit_backlog(now_ist=now_dt)}
            if op == "recovery_plan":
                # Dry-run only: computes recoverable ranges, fetches nothing.
                now_raw = str(action.get("now_iso") or "").strip()
                now_dt = datetime.fromisoformat(now_raw) if now_raw else None
                lookback = int(action.get("lookback_days") or 7)
                plan = svc.build_recovery_plan(now_ist=now_dt, lookback_days=lookback)
                return {"ok": True, "dry_run": True, "plan": plan}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": f"unknown candle_buffer op: {op!r}"}

    @staticmethod
    def _normalize_bare_symbol(raw: str) -> str:
        s = str(raw or "").strip().upper()
        if ":" in s:
            s = s.split(":")[-1].strip()
        if s.endswith("-EQ"):
            s = s[:-3]
        return s

    @staticmethod
    def _venue_symbol_for_nse(raw: str) -> str:
        s = str(raw or "").strip().upper()
        if not s:
            return ""
        if ":" in s:
            exch, _, rest = s.partition(":")
            if not rest.endswith("-EQ") and "-" not in rest:
                return f"{exch}:{rest}-EQ"
            return s
        return f"NSE:{s}-EQ" if "-" not in s else f"NSE:{s}"

    @staticmethod
    def _market_stream_match(wanted: str, quote_symbol: str) -> bool:
        """Strict exchange+series match for chart quote filtering."""
        w = str(wanted or "").strip().upper()
        q = str(quote_symbol or "").strip().upper()
        if not w or not q:
            return False
        if w == q:
            return True
        w_v = HeadlessGateway._venue_symbol_for_nse(w)
        q_v = HeadlessGateway._venue_symbol_for_nse(q)
        return bool(w_v and q_v and w_v == q_v)

    @staticmethod
    def _safe_owner_subscribe(md: Any, symbols: tuple[str, ...], owner: str) -> None:
        if not symbols or not hasattr(md, "subscribe"):
            return
        with contextlib.suppress(Exception):
            try:
                md.subscribe(symbols, owner=owner)
            except TypeError:
                md.subscribe(symbols)

    @staticmethod
    def _safe_owner_unsubscribe(md: Any, symbols: tuple[str, ...], owner: str) -> None:
        """Only unsubscribe upstream when the adapter supports owner isolation."""
        if not symbols or not hasattr(md, "unsubscribe"):
            return
        with contextlib.suppress(TypeError, Exception):
            md.unsubscribe(symbols, owner=owner)

    def _active_market_data_face(self) -> tuple[Any | None, str, bool]:
        from data.download_broker_adapter import _selected_broker

        manager = self._ensure_manager()
        if manager is None:
            return None, "broker backend unavailable", False
        try:
            broker_id = _selected_broker(manager)
            if not broker_id:
                return None, "no broker selected", False
            snap = manager.get_session_snapshot(broker_id)
            state = str((snap or {}).get("state") or (snap or {}).get("status") or "").strip()
            if state.upper() != "CONNECTED" or not bool((snap or {}).get("auth_valid", True)):
                return None, f"broker {broker_id} not connected", False
            getter = getattr(manager, "market_data_face", None)
            md = getter(broker_id) if callable(getter) else None
            if md is None:
                return None, f"market data socket unavailable for {broker_id}", False
            return md, broker_id, True
        except Exception as exc:  # noqa: BLE001
            return None, str(exc), False

    def _release_market_stream_consumer(self, consumer_id: str | None = None) -> None:
        with self._market_stream_lock:
            cid = str(consumer_id or self._market_stream_consumer).strip()
            if consumer_id is None:
                released = list(self._market_stream_symbols.items())
                self._market_stream_symbols.clear()
                self._market_stream_symbol = ""
            else:
                prev_sym = self._market_stream_symbols.pop(cid, "")
                released = [(cid, prev_sym)] if prev_sym else []
                if cid == self._market_stream_consumer:
                    self._market_stream_symbol = ""
            self._market_stream_last_poll = 0.0
        md, _bid, _ok = self._active_market_data_face()
        if md is None:
            return
        for rel_cid, rel_sym in released:
            rel_venue = self._venue_symbol_for_nse(rel_sym)
            if rel_venue:
                self._safe_owner_unsubscribe(md, (rel_venue,), rel_cid)
        if hasattr(md, "unregister_consumer"):
            for rel_cid in {cid, *(r_cid for r_cid, _ in released)}:
                with contextlib.suppress(Exception):
                    md.unregister_consumer(rel_cid)

    def _apply_market_stream(self, action: dict[str, Any]) -> dict[str, Any]:
        """Non-stealing read-only live tick poll for desktop MARKET chart."""
        from datetime import datetime

        from data.candle_policy import VENUE_TZ
        from data.candle_store import session_windows_for_day
        from data.settings import special_session_status

        op = str(action.get("op") or "").strip()
        req_cid = str(action.get("consumer_id") or "").strip() or self._market_stream_consumer
        if op == "unsubscribe":
            self._release_market_stream_consumer(req_cid if "consumer_id" in action else None)
            return {"ok": True, "subscribed_symbol": ""}

        md, detail, connected = self._active_market_data_face()
        now_naive = datetime.now(VENUE_TZ).replace(tzinfo=None)
        sp_state, _ = special_session_status(now_naive.date())
        if sp_state == "UNVERIFIED":
            market_open = False
            sess_label = "UNKNOWN"
        else:
            windows = session_windows_for_day(now_naive.date())
            market_open = any(s <= now_naive < e for s, e in windows)
            sess_label = "OPEN" if market_open else "CLOSED"
        session_info = {"is_open": market_open, "session": sess_label}
        if md is None or not connected:
            return {
                "ok": False,
                "connected": False,
                "reason": detail,
                "market_open": bool(session_info.get("is_open", False)),
                "session": str(session_info.get("session") or ""),
                "ticks": [],
                "data_age_s": None,
            }

        raw_sym = str(action.get("symbol") or "").strip().upper()
        bare_sym = self._normalize_bare_symbol(raw_sym)
        if op == "status":
            healthy, reason = md.health() if hasattr(md, "health") else (True, "connected")
            with self._market_stream_lock:
                cur_sym = self._market_stream_symbols.get(req_cid, self._market_stream_symbol)
            return {
                "ok": True,
                "connected": bool(healthy),
                "reason": str(reason or ""),
                "market_open": bool(session_info.get("is_open", False)),
                "session": str(session_info.get("session") or ""),
                "subscribed_symbol": cur_sym,
                "data_age_s": getattr(md, "data_age_s", None),
                "ticks": [],
            }

        if op not in ("subscribe", "poll_ticks") or not bare_sym:
            return {"ok": False, "error": f"invalid market_stream op/symbol: {op!r}"}

        venue_sym = self._venue_symbol_for_nse(raw_sym)
        with self._market_stream_lock:
            cid = req_cid
            prev_venue = self._market_stream_symbols.get(cid, "")
            need_sub = venue_sym != prev_venue
            self._market_stream_symbols[cid] = venue_sym
            if cid == self._market_stream_consumer:
                self._market_stream_symbol = bare_sym
            self._market_stream_last_poll = time.monotonic()

        if hasattr(md, "register_consumer"):
            with contextlib.suppress(Exception):
                md.register_consumer(cid)
        if need_sub:
            if prev_venue:
                self._safe_owner_unsubscribe(md, (prev_venue,), cid)
            if venue_sym:
                self._safe_owner_subscribe(md, (venue_sym,), cid)

        if op == "subscribe":
            healthy, reason = md.health() if hasattr(md, "health") else (True, "connected")
            return {
                "ok": True,
                "connected": bool(healthy),
                "reason": str(reason or ""),
                "market_open": bool(session_info.get("is_open", False)),
                "session": str(session_info.get("session") or ""),
                "subscribed_symbol": bare_sym,
                "data_age_s": getattr(md, "data_age_s", None),
                "ticks": [],
            }

        try:
            raw_quotes = md.poll(consumer_id=cid) if hasattr(md, "poll") else ()
        except TypeError:
            raw_quotes = ()

        ticks: list[dict[str, Any]] = []
        for q in raw_quotes or ():
            if not isinstance(q, dict):
                continue
            q_raw = str(q.get("venue_symbol") or q.get("symbol") or "")
            if not self._market_stream_match(venue_sym, q_raw):
                continue
            ticks.append(
                {
                    "symbol": bare_sym,
                    "price": q.get("price"),
                    "timestamp": q.get("timestamp"),
                    "exchange_timestamp": q.get("exchange_timestamp"),
                    "volume": q.get("volume", 0.0),
                    "volume_kind": str(q.get("volume_kind") or "unverified"),
                    "raw_ltp_present": bool(q.get("raw_ltp_present", True)),
                }
            )
        healthy, reason = md.health() if hasattr(md, "health") else (True, "connected")
        return {
            "ok": True,
            "connected": bool(healthy),
            "reason": str(reason or ""),
            "market_open": bool(session_info.get("is_open", False)),
            "session": str(session_info.get("session") or ""),
            "subscribed_symbol": bare_sym,
            "data_age_s": getattr(md, "data_age_s", None),
            "ticks": ticks[-200:],
        }

    def _apply_broker_command(self, action: dict[str, Any]) -> dict[str, Any]:
        """Broker connect/disconnect/status via the shared manager."""
        from app.headless import _trading_service_snapshot

        name = str(action.get("action", "") or "").strip().lower()
        broker_id = str(action.get("broker_id") or action.get("broker") or "").strip()
        request_id = str(action.get("request_id", "") or "")
        manager = self._ensure_manager()
        if manager is None:
            return {"error": "broker backend unavailable", "session_status": "STOPPED"}
        if not broker_id:
            return {
                "error": f"{name} requires a broker id",
                "session_status": "STOPPED",
                "action_note": f"{name} requires a broker id",
                "action_ok": False,
            }
        if name == "safe_disconnect":
            from app.headless import _safe_disconnect_service

            coordinator = _safe_disconnect_service(self._data_dir, self._strategy_dir, manager)
            outcome = coordinator.run(
                request_id,
                broker_id,
                acknowledge_exposure=bool(action.get("acknowledge_exposure", False)),
            )
            snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
            snapshot["safe_disconnect"] = outcome
            snapshot["action_note"] = outcome.get("reason", "")
            snapshot["action_ok"] = bool(outcome.get("ok", False))
            return snapshot
        if name == "connect_broker":
            credentials = action.get("credentials")
            creds = dict(credentials) if isinstance(credentials, dict) else {}
            ok, message, session = manager.connect_broker(broker_id, creds, request_id=request_id)
            if ok:
                # A failed safe-disconnect deliberately keeps the venue link
                # up. Once the operator reconnects, that stale FAILED verdict
                # no longer describes the current session.
                from app.headless import _safe_disconnect_service

                with contextlib.suppress(Exception):
                    _safe_disconnect_service(
                        self._data_dir, self._strategy_dir, manager
                    ).note_broker_connected(broker_id)
            snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
            snapshot["broker_session"] = session
            snapshot["action_note"] = message
            snapshot["action_ok"] = ok
            return snapshot
        if name == "disconnect_broker":
            ok, message = manager.disconnect_broker(broker_id, request_id=request_id)
            with contextlib.suppress(Exception):
                from app import headless as _headless

                _headless._ARMED[0] = False
                svc = _headless._live_service(self._data_dir, self._strategy_dir, manager)
                if svc is not None:
                    svc.note_armed(False)
            snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
            snapshot["broker_session"] = manager.get_session_snapshot(broker_id)
            snapshot["action_note"] = message
            snapshot["action_ok"] = ok
            return snapshot
        if name == "revoke_session":
            ok, message = manager.revoke_session(broker_id, request_id=request_id)
            with contextlib.suppress(Exception):
                from app import headless as _headless

                _headless._ARMED[0] = False
                svc = _headless._live_service(self._data_dir, self._strategy_dir, manager)
                if svc is not None:
                    svc.note_armed(False)
            snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
            snapshot["broker_session"] = manager.get_session_snapshot(broker_id)
            snapshot["action_note"] = message
            snapshot["action_ok"] = ok
            return snapshot
        if name == "save_broker_credentials":
            # Save-only: vault write via configure, no authentication.
            credentials = action.get("credentials")
            creds_raw = dict(credentials) if isinstance(credentials, dict) else {}
            creds = {
                str(k).strip(): str(v).strip()
                for k, v in creds_raw.items()
                if str(k).strip() and "•" not in str(v) and str(v).strip()
            }
            if not creds:
                snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
                snapshot["broker_session"] = manager.get_session_snapshot(broker_id)
                snapshot["action_note"] = "nothing to save — no credential values provided"
                snapshot["action_ok"] = False
                return snapshot
            save_fn = cast(
                "Callable[[str, dict[str, str]], tuple[bool, str]] | None",
                getattr(manager, "save_credentials", None),
            )
            if callable(save_fn):
                ok, message = save_fn(broker_id, creds)
            else:
                ok, message = manager.configure(broker_id, creds)
            snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
            snapshot["broker_session"] = manager.get_session_snapshot(broker_id)
            snapshot["action_note"] = message
            snapshot["action_ok"] = ok
            return snapshot
        # broker_status: read-only unified snapshot, no mutation.
        snapshot = _trading_service_snapshot(self._data_dir, self._strategy_dir, manager)
        snapshot["broker_session"] = manager.get_session_snapshot(broker_id)
        return snapshot

    def close(self) -> None:
        """Release the gateway handle (shared manager stays alive).

        The manager is shared with headless IPC; stopping its worker here
        would kill the desktop session's broker checks. Ownership stays with
        the process, so close only drops our reference.
        """
        if self._live_client is not None:
            self._live_client.close()
            self._live_client = None
        self.stop_candle_buffer_loop()
        self._release_market_stream_consumer()
        self._broker_manager = None
