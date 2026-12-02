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
import threading
import time
from collections.abc import Callable
from typing import Any, cast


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
        name = str(act.get("action", "") or "").strip().lower()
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
        if name == "download_action":
            wire = str(act.get("wire", "") or "").strip()
            if wire in ("dl:download", "dl:retry", "dl:retry-failed"):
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
                    raw_rows = list(adapter.fetch_candles(symbol, interval, start_dt, end_dt))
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
        self._broker_manager = None
