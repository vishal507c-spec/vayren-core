"""Broker-neutral snapshot + event projection for remote clients.

Reads ONLY the existing live-service snapshot dict (the same shape the
native UI consumes) and re-projects it into the remote contract. No second
state machine: every value is copied or directly derived from backend
facts, with a ``source`` note wherever a section is derived rather than
verbatim. Anything that looks credential-like is scrubbed — broker
secrets can never reach a client even if an upstream shape ever changed.
"""

from __future__ import annotations

from typing import Any

#: Key fragments that must never travel to a remote client. Matched
#: case-insensitively against every dict key before it leaves the backend.
FORBIDDEN_KEY_SUBSTRINGS = (
    "secret",
    "token",
    "totp",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "private_key",
    "seed",
    "otp",
    "auth_code",
    "session_token",
    "access_token",
    "refresh_token",
)

#: Substrings that must never appear in serialized outbound traffic.
#: Checked by tests over real snapshots (defense in depth, not parsing).
#: Venue display names (e.g. "FYERS") are legitimate identity facts and are
#: NOT in this list — only credential-shaped fragments are.
FORBIDDEN_VALUE_MARKERS = (
    "secret",
    "totp",
    "password",
    "api_key",
    "access_token",
    "private_key",
)


def _is_forbidden_key(key: str) -> bool:
    lowered = str(key).lower()
    return any(mark in lowered for mark in FORBIDDEN_KEY_SUBSTRINGS)


def _is_render_flag(key: str, item: Any) -> bool:
    """Exact ``secret: bool`` entries are form render metadata, never values.

    Credential schemas mark password fields with a boolean flag. A boolean
    cannot carry a secret, so the flag survives scrubbing while any
    string-valued ``secret*`` key is still dropped unconditionally.
    """
    return str(key).lower() == "secret" and isinstance(item, bool)


def scrub(value: Any) -> Any:
    """Deep-copy plain data while dropping credential-like keys."""
    if isinstance(value, dict):
        return {
            str(key): scrub(item)
            for key, item in value.items()
            if not _is_forbidden_key(key) or _is_render_flag(key, item)
        }
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _strategy_status(live: dict[str, Any]) -> dict[str, Any]:
    """Map backend lifecycle facts to RUNNING / STOPPED / BLOCKED / ERROR."""
    status = str(live.get("session_status", "STOPPED") or "STOPPED").upper()
    blockers = list(live.get("start_blockers", []) or [])
    recon = live.get("reconciliation") or {}
    kill = live.get("kill") or {}
    worker_dead = bool(live.get("worker_started")) and live.get("worker_alive") is False
    if status == "RUNNING":
        if worker_dead:
            return {"status": "ERROR", "reason": "worker not confirmed running"}
        if bool(kill.get("halted")):
            return {"status": "ERROR", "reason": "kill switch halted"}
        if bool(recon.get("blocks_live")):
            return {"status": "BLOCKED", "reason": "reconciliation blocks live"}
        return {"status": "RUNNING", "reason": ""}
    if status == "STARTING":
        return {
            "status": "STARTING",
            "reason": str(live.get("status_reason", "") or "initializing live engine and sessions"),
        }
    if status == "STOPPING":
        return {
            "status": "STOPPING",
            "reason": str(live.get("status_reason", "") or "stopping live engine"),
        }
    if status == "ERROR":
        return {
            "status": "ERROR",
            "reason": str(live.get("status_reason", "") or "backend error"),
        }
    if blockers or bool(kill.get("halted")):
        reason = "; ".join(blockers) if blockers else str(live.get("status_reason", ""))
        return {"status": "BLOCKED", "reason": reason}
    return {"status": "STOPPED", "reason": str(live.get("status_reason", "") or "")}


def _recon_status(live: dict[str, Any]) -> dict[str, Any]:
    """Map backend reconciliation facts to SYNCED / REQUIRED / ERROR."""
    recon = live.get("reconciliation") or {}
    raw = str(recon.get("status", "") or "").upper()
    mismatches = list(recon.get("mismatches") or ())
    uncertain = list(recon.get("uncertain_orders") or ())
    detail = "; ".join(str(m) for m in mismatches[:5] if str(m).strip()) or raw
    if bool(recon.get("blocks_live")):
        return {
            "status": "REQUIRED",
            "detail": detail or "reconciliation blocks live",
            "mismatches": mismatches[:20],
            "uncertain_orders": uncertain[:20],
            "positions": int(recon.get("positions", 0) or 0),
            "orders": int(recon.get("orders", 0) or 0),
            "last_check": str(recon.get("last_check", "") or ""),
        }
    if "ERROR" in raw or "MISMATCH" in raw:
        return {
            "status": "ERROR",
            "detail": detail or raw,
            "mismatches": mismatches[:20],
            "uncertain_orders": uncertain[:20],
            "positions": int(recon.get("positions", 0) or 0),
            "orders": int(recon.get("orders", 0) or 0),
            "last_check": str(recon.get("last_check", "") or ""),
        }
    if "SYNC" in raw or "RECONCILED" in raw or "OK" in raw or "SAFE" in raw or "CLEAN" in raw:
        return {
            "status": "SYNCED",
            "detail": detail or raw,
            "mismatches": [],
            "uncertain_orders": [],
            "positions": int(recon.get("positions", 0) or 0),
            "orders": int(recon.get("orders", 0) or 0),
            "last_check": str(recon.get("last_check", "") or ""),
        }
    return {
        "status": raw or "NOT REPORTED",
        "detail": detail or raw,
        "mismatches": mismatches[:20],
        "uncertain_orders": uncertain[:20],
        "positions": int(recon.get("positions", 0) or 0),
        "orders": int(recon.get("orders", 0) or 0),
        "last_check": str(recon.get("last_check", "") or ""),
    }


def _stop_state(live: dict[str, Any]) -> dict[str, Any]:
    """Derive SL protection from real orders + positions (never assumed).

    Backend sessions arm a protective STOP order per filled position; the
    live snapshot carries the engine's orders, so protection is read from
    working STOP orders covering open positions — not from a second table.
    """
    positions = live.get("positions") or []
    orders = live.get("orders") or []
    open_positions = [p for p in positions if isinstance(p, dict) and p.get("status") == "OPEN"]
    if not open_positions:
        return {"status": "NONE", "detail": "no open positions"}
    working_stops = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        state = str(order.get("status", "") or "").upper()
        kind = str(order.get("type", "") or "").upper()
        if state in ("WORKING", "OPEN", "ACKNOWLEDGED", "SUBMITTED") and (
            "STOP" in kind or "SL" in kind
        ):
            working_stops += 1
    if working_stops >= len(open_positions):
        return {
            "status": "PROTECTED",
            "detail": f"{working_stops} working stop order(s) for "
            f"{len(open_positions)} open position(s)",
        }
    return {
        "status": "AT RISK",
        "detail": f"{len(open_positions)} open position(s), {working_stops} working stop order(s)",
    }


def build_snapshot(live: dict[str, Any]) -> dict[str, Any]:
    """Project one live-service snapshot into the remote contract.

    Sections: broker, market, order_stream, strategy, risk, capital,
    orders, positions, stops, reconciliation, system, blockers. Every
    section names its derivation in ``source``; genuinely unknown facts
    stay ``NOT REPORTED`` instead of being invented.
    """
    if not isinstance(live, dict):
        return {"error": "backend snapshot unavailable"}
    broker = live.get("broker") or {}
    websocket = live.get("websocket") or {}
    market_data = live.get("market_data") or {}
    risk_engine = live.get("risk_engine") or {}
    live_risk = live.get("risk") or {}
    capital = live.get("capital") or {}
    recon = live.get("reconciliation") or {}
    execution = live.get("execution") or {}
    kill = live.get("kill") or {}

    broker_connected = bool(broker.get("connected", False))
    _raw_broker_session = live.get("broker_session")
    broker_session: dict[str, Any] = (
        _raw_broker_session if isinstance(_raw_broker_session, dict) else {}
    )
    feed = str(live.get("feed", "none") or "none")
    order_ws_leg = None
    legs = broker_session.get("legs")
    if isinstance(legs, list):
        for leg in legs:
            if isinstance(leg, dict) and leg.get("name") in ("order_ws", "order_stream"):
                order_ws_leg = leg
                break
    elif isinstance(legs, dict):
        order_ws_leg = legs.get("order_ws") or legs.get("order_stream")

    if order_ws_leg and str(
        order_ws_leg.get("state") or order_ws_leg.get("status", "")
    ).upper() in ("FAILED", "DEGRADED"):
        order_stream = {
            "status": "DEGRADED",
            "detail": str(
                order_ws_leg.get("reason")
                or order_ws_leg.get("last_error")
                or "Order WebSocket degraded"
            ),
        }
    elif broker_connected and feed == "live":
        order_stream = {"status": "CONNECTED", "detail": "broker order stream"}
    elif broker_connected:
        order_stream = {"status": "CONNECTED", "detail": "broker connected (local tail)"}
    else:
        order_stream = {"status": "DISCONNECTED", "detail": "broker not connected"}

    strategy = _strategy_status(live)
    strategy["mode"] = str(live.get("mode", "BACKTEST") or "BACKTEST")
    strategy["source"] = "live session lifecycle + start blockers"
    # Authoritative session timing (nested). Used for worker uptime/started_at.
    raw_timing = live.get("session_timing")
    timing: dict[str, Any] = raw_timing if isinstance(raw_timing, dict) else {}
    live_strat = live.get("strategy") or {}
    live_strat_id = str(
        live_strat.get("id") or live_strat.get("name") or live.get("selected_strategy") or ""
    )
    strategy["id"] = live_strat_id
    strategy["name"] = str(live_strat.get("name") or live_strat_id)
    strategy["strategy_id"] = str(
        live_strat.get("strategy_id") or live_strat.get("canonical_id") or live_strat_id
    )
    strategy["canonical_id"] = str(
        live_strat.get("canonical_id") or live_strat.get("strategy_id") or live_strat_id
    )
    strategy["display_name"] = str(
        live_strat.get("display_name") or live_strat.get("name") or live_strat_id
    )
    strategy["timeframe"] = str(
        live_strat.get("timeframe")
        or live.get("selected_timeframe")
        or live.get("market_timeframe")
        or ""
    )

    sizing_status = str(risk_engine.get("sizing_status", "") or "").upper()
    risk_status = str(risk_engine.get("status", "") or "").upper()
    # Policy configuration is a distinct fact from sizing. An explicit False
    # blocks the overall risk section even when capital sizing is READY; a
    # missing value (older backend) keeps the historical sizing-only verdict.
    configuration_valid = live_risk.get("configuration_valid")
    if configuration_valid is False:
        ready = False
    else:
        ready = sizing_status == "READY" or risk_status == "READY"
    risk_label = "BLOCKED" if configuration_valid is False else ("READY" if ready else "NOT READY")
    risk = {
        "status": risk_label,
        "sizing_status": sizing_status or "NOT REPORTED",
        "sizing_reason": str(risk_engine.get("sizing_reason", "") or ""),
        "configuration_valid": configuration_valid,
        "configuration_reasons": [
            str(reason) for reason in (live_risk.get("configuration_reasons") or [])
        ],
        # Limits/policy are the backend's own facts; preserve them instead of
        # reducing the risk section to a sizing verdict the UI cannot audit.
        "limits": scrub(live_risk.get("limits") or []),
        "policy": scrub(live_risk.get("policy") or {}),
        "source": "risk engine sizing verdict + policy validation",
    }
    capital_block = {
        "available": _num(capital.get("available_margin") or capital.get("available")),
        "available_margin": _num(capital.get("available_margin") or capital.get("available")),
        "effective": _num(risk_engine.get("effective_capital")),
        "max_risk": _num(risk_engine.get("max_allowed_risk")),
        "broker_capital": _num(
            capital.get("broker_capital")
            or capital.get("available_margin")
            or risk_engine.get("broker_capital")
        ),
        "capital_source": str(capital.get("source", "") or "NOT REPORTED"),
        "broker_name": str(capital.get("broker_name", "") or ""),
        "status": str(capital.get("status", "") or ""),
        "label": str(capital.get("label", "") or ""),
        "last_updated": str(capital.get("last_updated", "") or ""),
        "source": "broker-reported funds via risk engine (no fallback)",
    }
    server_code = live.get("server_code")
    if not isinstance(server_code, dict):
        try:
            from remote.server_code_status import get_server_code_status

            server_code = get_server_code_status(force=False, nonblocking=True)
        except Exception as exc:  # noqa: BLE001
            server_code = {
                "status": "SERVER CODE: UNKNOWN",
                "state": "UNKNOWN",
                "updated": False,
                "error": str(exc),
            }

    snapshot = {
        "broker": {
            "status": "CONNECTED" if broker_connected else "DISCONNECTED",
            "name": str(broker.get("name", "") or ""),
            "account_id": str(broker.get("account_id", "") or ""),
            "reason": str(broker.get("reason", "") or ""),
            "connected": broker_connected,
            "last_sync": str(broker.get("last_sync", "") or ""),
            "source": "SYSTEM broker manager view",
        },
        "market": {
            "status": str(market_data.get("status", "") or "NOT REPORTED"),
            "feed": feed,
            "exchange": str(market_data.get("exchange", "") or ""),
            "timeframe": str(
                market_data.get("timeframe")
                or live.get("selected_timeframe")
                or live.get("market_timeframe")
                or ""
            ),
            "health": scrub(market_data.get("health", {})),
            "delivery": scrub(market_data.get("delivery", [])),
            "source": "market-data service + venue feed",
        },
        "recovery": scrub(
            live.get("recovery")
            or {
                "phase": "NOT_REQUIRED",
                "required": False,
                "operator_authorization_required": False,
            }
        ),
        "desired_state": scrub(live.get("desired_state", {})),
        "order_stream": {**order_stream, "source": "broker connection + feed kind"},
        "strategy": strategy,
        "risk": risk,
        "capital": capital_block,
        # Authoritative IST trading date for the UI's Today/History split.
        "today_session_date": str(live.get("today_session_date", "") or ""),
        "orders": scrub(live.get("orders", [])),
        "positions": scrub(live.get("positions", [])),
        "fills": scrub(live.get("fills", [])),
        "stops": {**_stop_state(live), "source": "engine orders covering open positions"},
        "reconciliation": {
            **_recon_status(live),
            "blocks_live": bool(recon.get("blocks_live", False)),
            "source": "session reconciliation verdict",
        },
        "worker": {
            "status": (
                "ERROR"
                if (
                    str(live.get("session_status", "STOPPED") or "STOPPED").upper() == "RUNNING"
                    and bool(live.get("worker_started"))
                    and live.get("worker_alive") is False
                )
                else str(live.get("session_status", "STOPPED") or "STOPPED").upper()
            ),
            "running": (
                str(strategy.get("status", "") or live.get("session_status", "") or "").upper()
                == "RUNNING"
                and not (bool(live.get("worker_started")) and live.get("worker_alive") is False)
            ),
            "alive": bool(live.get("worker_alive", False)),
            "desired_status": str(live.get("desired_status", "") or ""),
            # These live under `session_timing`, not at the top level. Read
            # from the wrong level they were ALWAYS blank/0, which hid how
            # long a LIVE session had actually been armed.
            "uptime_seconds": int(timing.get("elapsed_seconds", 0) or 0),
            "started_at": str(timing.get("started_at", "") or ""),
            "stopped_at": str(timing.get("stopped_at", "") or ""),
            # Authoritative start epoch for the client-side elapsed timer.
            # None (never invented) when the session never ran or is terminal.
            "start_epoch": timing.get("start_epoch"),
            "strategy": str(strategy.get("name", "") if isinstance(strategy, dict) else ""),
            "symbols_count": len(live.get("selected_symbols", []) or []),
            "broker": str(broker.get("name", "") or ""),
            "mode": str(live.get("mode", "BACKTEST") or "BACKTEST"),
            "source": "server-side trading runtime",
        },
        "system": {
            "execution_ready": bool(execution.get("ready", False)),
            "execution_reason": str(execution.get("reason", "") or ""),
            "kill_halted": bool(kill.get("halted", False)),
            "websocket": str(websocket.get("status", "") or "NOT REPORTED"),
            "gateway_instance_id": str(live.get("gateway_instance_id", "") or ""),
            "gateway_pid": int(live.get("gateway_pid", 0) or 0),
            "source": "execution readiness + kill switch + transport",
        },
        "blockers": [str(item) for item in (live.get("start_blockers", []) or [])],
        "gates": scrub(live.get("gates", [])),
        "lifecycle_progress": scrub(live.get("lifecycle_progress", {})),
        "quotes": scrub(live.get("quotes", [])),
        "pnl": scrub(live.get("pnl", {})),
        "available_strategies": scrub(live.get("available_strategies", [])),
        "available_symbols": scrub(live.get("available_symbols", [])),
        "selected_symbols": scrub(live.get("selected_symbols", [])),
        "available_timeframes": scrub(live.get("available_timeframes", [])),
        "selected_timeframe": str(live.get("selected_timeframe", "") or ""),
        "quantity": float(live.get("quantity", 1.0) or 1.0),
        "risk_engine": scrub(risk_engine),
        "brokers": scrub(live.get("brokers", [])),
        "as_of": str(live.get("as_of", "") or ""),
        "broker_session": scrub(broker_session),
        "websocket": scrub(websocket),
        "server_code": scrub(server_code),
        "safe_disconnect": scrub(live.get("safe_disconnect", {})),
    }
    if "daily_auto_start" in live and isinstance(live.get("daily_auto_start"), dict):
        snapshot["daily_auto_start"] = scrub(live["daily_auto_start"])
    for order_stat_key in (
        "orders_submitted",
        "orders_pending",
        "orders_filled",
        "orders_rejected",
        "orders_cancelled",
        "orders_today_count",
        "fills_today_count",
        "orders_session_scope",
    ):
        if order_stat_key in live:
            snapshot[order_stat_key] = scrub(live[order_stat_key])
    return scrub(snapshot)


#: Remote event names (fixed vocabulary for EXE/APK clients).
EVENT_NAMES = (
    "MARKET_TICK",
    "SIGNAL_GENERATED",
    "RISK_VALIDATED",
    "RISK_BLOCKED",
    "ORDER_SENT",
    "BROKER_ACK",
    "ORDER_WORKING",
    "PARTIAL_FILL",
    "FILL",
    "POSITION_UPDATE",
    "SL_UPDATE",
    "REJECTION",
    "CANCELLATION",
    "RECONCILIATION",
    "SYSTEM",
)

_EVENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SIGNAL_GENERATED", ("SIGNAL GENERATED", "SIGNAL")),
    ("RISK_VALIDATED", ("RISK VALIDATED",)),
    ("RISK_BLOCKED", ("RISK BLOCKED", "RISK DENIED", "DENIED")),
    ("BROKER_ACK", ("ACKNOWLEDGED BY BROKER",)),
    ("ORDER_SENT", ("ORDER SUBMITTED", "ORDER SENT")),
    ("ORDER_WORKING", ("WORKING",)),
    ("FILL", ("FILLED", "FILL")),
    ("REJECTION", ("REJECTED", "REJECT")),
    ("CANCELLATION", ("CANCEL",)),
    ("RECONCILIATION", ("RECONCIL", "SYNC")),
    ("POSITION_UPDATE", ("POSITION",)),
    ("SL_UPDATE", (" SL", "SL ", "STOP LOSS", "STOP_LOSS", "STOP PROTECTION")),
    ("MARKET_TICK", ("TICK", "QUOTE", "MARKET DATA", "FEED")),
)


def classify_event(entry: dict[str, Any]) -> str:
    """Map one backend activity entry to the fixed remote event vocabulary.

    Uses the backend's own category first (the service already buckets
    every journal kind), then the entry text. Unknown entries land in
    ``SYSTEM`` — the vocabulary never grows by invention.
    """
    if not isinstance(entry, dict):
        return "SYSTEM"
    text = str(entry.get("event", "") or "").upper()
    category = str(entry.get("category", "") or "").upper()
    if "PARTIAL" in text and "FILL" in text:
        return "PARTIAL_FILL"
    for name, keywords in _EVENT_KEYWORDS:
        if any(word in text for word in keywords):
            return name
    if category == "ORDERS":
        return "ORDER_WORKING"
    if category == "RISK":
        return "RISK_BLOCKED"
    if category == "STRATEGY":
        return "SIGNAL_GENERATED"
    if category == "MARKET DATA":
        return "MARKET_TICK"
    if category == "BROKER":
        return "SYSTEM"
    return "SYSTEM"


def project_event(entry: dict[str, Any]) -> dict[str, Any]:
    """Project one activity entry into the remote ``event`` payload."""
    if not isinstance(entry, dict):
        entry = {}
    return scrub(
        {
            "name": classify_event(entry),
            "timestamp": str(entry.get("timestamp", "") or ""),
            "strategy": str(entry.get("strategy", "") or ""),
            "symbol": str(entry.get("symbol", "") or ""),
            "detail": str(entry.get("event", "") or ""),
            "status": str(entry.get("status", "") or ""),
        }
    )
