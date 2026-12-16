"""KiteConnect-shaped seam for the Mode 1 historical download engine.

Every request routes through the SINGLE broker that is authenticated and active
in VAYREN's SYSTEM UI (`BrokerManager` — local or remote EC2 gateway). No
separate Selenium/TOTP/token-file login is ever invoked here:
- When FYERS is active: symbol resolution and candles both use FYERS.
- When Zerodha is active: symbol resolution and candles both use Kite.

Broker selection is fail-closed: no active connected session -> no download.
"""

from __future__ import annotations

import csv
import os
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from broker.common.remote_history import (
    RemoteBrokerError,
    RemoteBrokerHistoryAdapter,
    remote_broker_status,
)
from broker.interfaces.historical import HistoryRangeCapability

BrokerHistoryCapability = HistoryRangeCapability

# Kite interval ids used by the historical engine -> canonical VAYREN intervals.
_KITE_TO_CANONICAL: dict[str, str] = {
    "minute": "1m",
    "5minute": "5m",
    "15minute": "15m",
    "30minute": "30m",
    "60minute": "1h",
    "day": "1d",
}

_ZERODHA_CHUNK_DAYS: dict[str, int] = {
    "1m": 60,
    "5m": 100,
    "15m": 200,
    "30m": 200,
    "1h": 400,
    "1d": 2000,
}


def _redact_secret_text(text: str) -> str:
    """Strip any bearer tokens, secrets, or auth fields from error messages."""
    cleaned = str(text or "")
    for pat, repl in (
        (r"(?i)(authorization|bearer)\s*[:=]\s*[^\s,;]+", r"\1=[REDACTED]"),
        (r"(?i)\bBearer\s+[A-Za-z0-9\-_.~+/=]+", "Bearer [REDACTED]"),
        (
            r"(?i)(access_token|refresh_token|app_id|appIdHash|secret|auth_code)\s*[:=]\s*['\"]?[^'\"\s,;]+['\"]?",
            r"\1=[REDACTED]",
        ),
    ):
        cleaned = re.sub(pat, repl, cleaned)
    return cleaned


class BrokerValidationError(RuntimeError):
    """Non-retriable venue request/range validation error (e.g. HTTP 400/422)."""

    error_type: str = "INVALID_DATE_RANGE"

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 422,
        venue_code: Any = None,
        raw_error: str = "",
        error_type: str = "INVALID_DATE_RANGE",
    ) -> None:
        super().__init__(_redact_secret_text(message))
        self.http_status = http_status
        self.venue_code = venue_code
        self.raw_error = _redact_secret_text(raw_error) if raw_error else ""
        self.error_type = error_type


class BrokerInvalidSymbolError(BrokerValidationError):
    """Venue rejected the symbol / instrument mapping permanently."""

    error_type: str = "UNSUPPORTED_SYMBOL"

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 422,
        venue_code: Any = None,
        raw_error: str = "",
    ) -> None:
        super().__init__(
            message,
            http_status=http_status,
            venue_code=venue_code,
            raw_error=raw_error,
            error_type="UNSUPPORTED_SYMBOL",
        )


def classify_broker_error(exc: Exception) -> tuple[str, int | None, str, str, str]:
    """Classify a broker exception into canonical historical-download categories."""
    status = getattr(exc, "http_status", None)
    venue_code = getattr(exc, "venue_code", None)
    raw_error = _redact_secret_text(str(getattr(exc, "raw_error", "") or ""))
    safe_msg = _redact_secret_text(str(exc))
    lowered = safe_msg.lower()

    if isinstance(exc, BrokerInvalidSymbolError) or any(
        k in lowered
        for k in (
            "invalid symbol",
            "unknown symbol",
            "unsupported symbol",
            "symbol not found",
            "no matching symbol",
            "invalid instrument token",
        )
    ):
        return (
            "UNSUPPORTED_SYMBOL",
            int(status or 422),
            str(venue_code or ""),
            safe_msg,
            raw_error,
        )
    if (
        isinstance(exc, BrokerValidationError)
        or status in (400, 422)
        or "http 422" in lowered
        or ("422" in lowered and "invalid" in lowered)
        or "invalid date" in lowered
        or "invalid range" in lowered
    ):
        err_status = int(status) if isinstance(status, int) else 422
        return (
            "INVALID_DATE_RANGE",
            err_status,
            str(venue_code or ""),
            safe_msg,
            raw_error,
        )
    if (
        isinstance(exc, TimeoutError)
        or status in (408, 504)
        or "timeout" in lowered
        or "timed out" in lowered
    ):
        err_status = int(status) if isinstance(status, int) else 408
        return ("NETWORK_TIMEOUT", err_status, str(venue_code or ""), safe_msg, raw_error)
    if status == 429 or "429" in lowered or "rate limit" in lowered or "rate" in lowered:
        return ("RATE_LIMIT", 429, str(venue_code or ""), safe_msg, raw_error)
    if status in (401, 403) or any(
        marker in lowered
        for marker in ("auth", "token", "unauthorized", "session expired", "401", "403")
    ):
        err_status = int(status) if isinstance(status, int) else 401
        return ("AUTHENTICATION", err_status, str(venue_code or ""), safe_msg, raw_error)
    return (
        "MARKET_BROKER_ERROR",
        int(status) if isinstance(status, int) else None,
        str(venue_code or ""),
        safe_msg,
        raw_error,
    )


def min_history_date_for(broker_id: str, interval: str) -> datetime | None:
    """Return None: no universal hard-coded history start date is imposed."""
    _ = (broker_id, interval)
    return None


def _parse_cap_dt(value: Any, *, end_of_day: bool = False) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if len(text) == 10:
        return (
            dt.replace(hour=23, minute=59, second=59, microsecond=0)
            if end_of_day
            else dt.replace(hour=0, minute=0, second=0, microsecond=0)
        )
    return dt


def _capability_from_session(
    broker_id: str, interval: str, session: dict[str, Any] | None
) -> BrokerHistoryCapability | None:
    if not isinstance(session, dict) or not session:
        return None
    raw = session.get("history_capability") or session.get("history_capabilities")
    if not isinstance(raw, dict):
        return None
    entry = raw.get(interval) if isinstance(raw.get(interval), dict) else raw
    if not isinstance(entry, dict) or entry.get("proven") is not True:
        return None
    sf = _parse_cap_dt(entry.get("supported_from"), end_of_day=False)
    if sf is None:
        return None
    st = _parse_cap_dt(entry.get("supported_to"), end_of_day=True)
    if st is None:
        st = datetime.now().replace(hour=23, minute=59, second=59, microsecond=0)
    return BrokerHistoryCapability(
        broker_id=broker_id,
        interval=interval,
        proven=True,
        supported_from=sf,
        supported_to=st,
        reason=str(entry.get("reason") or ""),
        source=str(entry.get("source") or "session_capability"),
    )


def resolve_broker_history_capability(
    broker_manager: Any,
    broker_id: str = "",
    interval: str = "15m",
    *,
    session_snapshot: dict[str, Any] | None = None,
    adapter: Any = None,
    requested_from: datetime | None = None,
    requested_to: datetime | None = None,
    probe_symbol: str = "RELIANCE",
    allow_network_probe: bool = True,
) -> BrokerHistoryCapability:
    """Resolve dynamic historical-date capability per interval without guessing."""
    canon = _KITE_TO_CANONICAL.get(str(interval or "15m"), str(interval or "15m").lower())
    bid = str(broker_id or "").strip().lower()
    if not bid and broker_manager is not None:
        try:
            bid = _selected_broker(broker_manager)
        except Exception:
            if not allow_network_probe:
                return BrokerHistoryCapability(
                    broker_id="broker",
                    interval=canon,
                    proven=False,
                    reason="Broker availability unknown",
                    source="unprobed",
                )
            remote_bid, remote_err = remote_broker_status(max_age_s=0.0)
            if not remote_bid:
                return BrokerHistoryCapability(
                    broker_id="broker",
                    interval=canon,
                    proven=False,
                    reason=f"Broker availability unknown ({remote_err})"
                    if remote_err
                    else "Broker availability unknown",
                    source="broker_disconnected",
                )
            bid = remote_bid

    if not bid or bid == "paper":
        return BrokerHistoryCapability(
            broker_id=bid or "broker",
            interval=canon,
            proven=False,
            reason="Broker availability unknown (no connected broker)",
            source="broker_disconnected",
        )

    session = session_snapshot
    if (
        session is None
        and broker_manager is not None
        and hasattr(broker_manager, "get_session_snapshot")
    ):
        try:
            session = broker_manager.get_session_snapshot(bid)
        except Exception:
            session = None

    from_session = _capability_from_session(bid, canon, session)
    if from_session is not None:
        return from_session

    if not allow_network_probe:
        return BrokerHistoryCapability(
            broker_id=bid,
            interval=canon,
            proven=False,
            reason="Broker availability unknown",
            source="capability_unprobed",
        )

    resolved_adapter = adapter
    if resolved_adapter is None and broker_manager is not None:
        try:
            resolved_adapter = broker_manager.read_only_adapter(bid)
        except Exception:
            resolved_adapter = None
    if resolved_adapter is None:
        remote_bid, _remote_err = remote_broker_status(max_age_s=0.0)
        if remote_bid == bid:
            resolved_adapter = RemoteBrokerHistoryAdapter()

    if resolved_adapter is not None and callable(
        getattr(resolved_adapter, "history_capability", None)
    ):
        try:
            cap = resolved_adapter.history_capability(
                canon,
                requested_from=requested_from,
                requested_to=requested_to,
                probe_symbol=probe_symbol,
            )
            if isinstance(cap, BrokerHistoryCapability):
                return cap
        except Exception as exc:
            return BrokerHistoryCapability(
                broker_id=bid,
                interval=canon,
                proven=False,
                reason=f"Broker availability unknown ({_redact_secret_text(str(exc))})",
                source="probe_error",
            )

    return BrokerHistoryCapability(
        broker_id=bid,
        interval=canon,
        proven=False,
        reason="Broker availability unknown",
        source="capability_unproven",
    )


def _universe_symbol_rows(symbols_csv: str) -> list[dict[str, Any]]:
    """Bare symbols from the engine's own symbols.csv.

    FYERS addresses history by symbol, not by Kite's numeric token, so stable
    synthetic tokens are used only as opaque handles; the reverse map resolves
    them back to symbols before any venue call. Zerodha likewise resolves the
    symbol through its own instrument master inside its provider.
    """
    rows: list[dict[str, Any]] = []
    if not os.path.isfile(symbols_csv):
        return rows
    with open(symbols_csv, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            symbol = str(row.get("trading_symbol", "") or "").strip().upper()
            if not symbol:
                continue
            token = sum(
                byte << (8 * index) for index, byte in enumerate(symbol.encode("utf-8")[:6])
            )
            rows.append(
                {
                    "tradingsymbol": symbol,
                    "instrument_token": token,
                    "exchange": "NSE",
                    "segment": "NSE",
                }
            )
    return rows


class SelectedBrokerKite:
    """The two-call surface the historical engine expects, backed by UI session."""

    def __init__(
        self,
        broker_id: str,
        symbols_csv: str,
        provider: Any = None,
        fyers: Any = None,
        *,
        symbols: Iterable[str] | None = None,
    ) -> None:
        self._broker_id = str(broker_id or "").strip().lower()
        self._symbols_csv = symbols_csv
        self._provider = provider
        self._fyers = fyers
        self._requested_symbols = [
            str(sym or "").strip().upper() for sym in (symbols or ()) if str(sym or "").strip()
        ]
        self._rows: list[dict[str, Any]] = []
        self._by_token: dict[int, str] = {}

    @property
    def broker_id(self) -> str:
        return self._broker_id

    def chunk_days_for(self, interval: str) -> int:
        """Maximum safe chunk days per historical API request for active broker."""
        canon = _KITE_TO_CANONICAL.get(str(interval), str(interval).lower())
        if self._broker_id == "fyers":
            return 365 if canon == "1d" else 90
        if self._broker_id == "zerodha":
            return _ZERODHA_CHUNK_DAYS.get(canon, 200)
        return 200

    def min_history_date(self, interval: str) -> datetime | None:
        """Earliest supported history boundary only when dynamically proven, else None."""
        _ = interval
        return None

    def history_capability(
        self,
        interval: str,
        *,
        requested_from: datetime | None = None,
        requested_to: datetime | None = None,
        probe_symbol: str = "RELIANCE",
    ) -> BrokerHistoryCapability:
        """Dynamically resolve historical support via the wrapped broker adapter."""
        canon = _KITE_TO_CANONICAL.get(str(interval or "15m"), str(interval or "15m").lower())
        adapter = self._active_adapter()
        if adapter is not None and callable(getattr(adapter, "history_capability", None)):
            return adapter.history_capability(
                canon,
                requested_from=requested_from,
                requested_to=requested_to,
                probe_symbol=probe_symbol,
            )
        return BrokerHistoryCapability(
            broker_id=self._broker_id or "broker",
            interval=canon,
            proven=False,
            reason="Broker availability unknown",
            source="capability_unproven",
        )

    def _active_adapter(self) -> Any:
        return self._provider if self._provider is not None else self._fyers

    def _index_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self._rows = [dict(r) for r in rows]
        self._by_token = {}
        for row in self._rows:
            sym = str(row.get("tradingsymbol") or "").strip().upper()
            tok = row.get("instrument_token")
            if sym and tok is not None:
                self._by_token[int(tok)] = sym
        return [dict(r) for r in self._rows]

    def instruments(self, exchange: str = "NSE") -> list[dict[str, Any]]:
        """Resolve NSE equity instruments exclusively via the active broker."""
        adapter = self._active_adapter()
        if adapter is not None:
            if hasattr(adapter, "resolve_nse_symbols") and self._requested_symbols:
                rows = list(adapter.resolve_nse_symbols(self._requested_symbols))
                return self._index_rows(rows)
            if hasattr(adapter, "nse_instruments"):
                rows = list(adapter.nse_instruments())
                return self._index_rows(rows)
            if hasattr(adapter, "instruments"):
                rows = list(adapter.instruments(exchange))
                return self._index_rows(rows)
        # Fallback strictly for minimal unit-test doubles lacking instrument methods.
        return self._index_rows(_universe_symbol_rows(self._symbols_csv))

    def historical_data(
        self,
        instrument_token: int,
        from_date: datetime,
        to_date: datetime,
        interval: str,
        continuous: bool = False,
        oi: bool = False,
    ) -> list[dict[str, Any]]:
        _ = (continuous, oi)  # Kite signature compatibility; both are unused here.
        symbol = self._by_token.get(int(instrument_token))
        if symbol is None:
            raise RuntimeError(f"invalid instrument token: {instrument_token!r}")
        canonical = _KITE_TO_CANONICAL.get(str(interval))
        if canonical is None:
            raise RuntimeError(f"invalid interval: {interval!r}")
        adapter = self._active_adapter()
        try:
            if hasattr(adapter, "fetch_candles"):
                from broker.common.api_governance import (
                    PRIORITY_MANUAL_DOWNLOAD,
                    call_with_priority,
                )

                return list(
                    call_with_priority(
                        adapter.fetch_candles,
                        PRIORITY_MANUAL_DOWNLOAD,
                        symbol,
                        canonical,
                        from_date,
                        to_date,
                    )
                )
            return list(
                adapter.historical_data(int(instrument_token), from_date, to_date, interval)
            )
        except InterruptedError:
            raise
        except Exception as exc:
            # Never mask an already-open API circuit as a generic or auth error.
            if getattr(exc, "http_status", None) == 503 or "circuit open" in str(exc).lower():
                raise
            if isinstance(exc, BrokerValidationError):
                raise
            err_type, status, v_code, safe_msg, safe_raw = classify_broker_error(exc)
            if err_type == "UNSUPPORTED_SYMBOL":
                raise BrokerInvalidSymbolError(
                    f"venue rejected symbol {symbol} (HTTP {status or 422}): {safe_msg}",
                    http_status=status or 422,
                    venue_code=v_code or None,
                    raw_error=safe_raw,
                ) from exc
            if err_type == "INVALID_DATE_RANGE":
                raise BrokerValidationError(
                    f"venue rejected historical request (HTTP {status or 422}): {safe_msg}",
                    http_status=status or 422,
                    venue_code=v_code or None,
                    raw_error=safe_raw,
                ) from exc
            if isinstance(exc, InterruptedError):
                raise
            if err_type == "NETWORK_TIMEOUT":
                raise TimeoutError(f"venue request timeout: {safe_msg}") from exc
            if err_type == "RATE_LIMIT":
                raise RuntimeError(f"rate limited by venue (HTTP 429): {safe_msg}") from exc
            if err_type == "AUTHENTICATION":
                raise RuntimeError(
                    f"invalid broker token / authentication failed: {safe_msg}"
                ) from exc
            raise


def _selected_broker(broker_manager: Any) -> str:
    """Fail-closed resolution of the broker selected+CONNECTED in SYSTEM."""
    snapshot = broker_manager.snapshot() or {}
    broker_id = str(snapshot.get("active_broker") or "").strip().lower()
    if not broker_id or broker_id == "paper":
        raise RuntimeError(
            "No broker CONNECTED in VAYREN SYSTEM UI — historical download not started. "
            "Select and connect a broker in SYSTEM first."
        )
    if not broker_manager.is_connected(broker_id):
        raise RuntimeError(
            f"Broker {broker_id!r} is not CONNECTED in VAYREN SYSTEM UI — "
            "historical download not started."
        )
    session = broker_manager.get_session_snapshot(broker_id) or {}
    auth_valid = session.get("auth_valid")
    if auth_valid is False:
        raise RuntimeError(
            f"Broker {broker_id!r} session authentication failed/expired — "
            "historical download not started."
        )
    state = str(session.get("state") or "").strip().upper()
    # Post-market sessions can be DEGRADED on order WebSocket while REST auth stays valid.
    if state == "DEGRADED" and auth_valid is True:
        return broker_id
    if state and state != "CONNECTED":
        raise RuntimeError(
            f"Broker {broker_id!r} session state is {state!r}, not CONNECTED — "
            "historical download not started."
        )
    return broker_id


def build_selected_broker_shim(
    broker_manager: Any,
    data_dir: str | None = None,
    *,
    symbols: Iterable[str] | None = None,
) -> SelectedBrokerKite:
    """Build the Kite-shaped seam exclusively from the UI's active verified session."""
    symbols_csv = os.path.join(
        str(data_dir or os.path.dirname(os.path.abspath(__file__))), "symbols.csv"
    )
    try:
        broker_id = _selected_broker(broker_manager)
        adapter = broker_manager.read_only_adapter(broker_id)
    except Exception:
        remote_id, remote_err = remote_broker_status(max_age_s=0.0)
        if not remote_id:
            if remote_err:
                raise RuntimeError(remote_err) from None
            raise
        return SelectedBrokerKite(
            remote_id,
            symbols_csv,
            fyers=RemoteBrokerHistoryAdapter(),
            symbols=symbols,
        )
    if adapter is None or (
        not hasattr(adapter, "fetch_candles") and not hasattr(adapter, "historical_data")
    ):
        raise RuntimeError(
            f"No authenticated historical session for broker {broker_id!r} — "
            "historical download not started."
        )
    return SelectedBrokerKite(
        broker_id,
        symbols_csv,
        fyers=adapter,
        symbols=symbols,
    )


__all__ = [
    "BrokerInvalidSymbolError",
    "BrokerValidationError",
    "RemoteBrokerError",
    "RemoteBrokerHistoryAdapter",
    "SelectedBrokerKite",
    "build_selected_broker_shim",
    "classify_broker_error",
    "min_history_date_for",
    "remote_broker_status",
]
