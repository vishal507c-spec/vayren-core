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
import inspect
import logging
import os
import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from broker.common.remote_history import (
    RemoteBrokerError,
    RemoteBrokerHistoryAdapter,
    remote_broker_status,
)
from broker.interfaces.historical import HistoryRangeCapability

logger = logging.getLogger(__name__)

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


class BrokerRateLimitError(RuntimeError):
    """Structured rate-limit error preserving venue vs local cooldown provenance."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = 429,
        retry_after_s: float | None = None,
        retry_after_source: str = "",
        raw_retry_after_s: float | None = None,
        error_source: str = "broker",
        error_category: str = "rate_limit",
        cooldown_until: float | None = None,
        request_dispatched: bool = True,
    ) -> None:
        super().__init__(_redact_secret_text(message))
        self.http_status = http_status
        self.retry_after_s = retry_after_s
        self.retry_after_source = retry_after_source
        self.raw_retry_after_s = raw_retry_after_s
        self.error_source = error_source
        self.error_category = error_category
        self.cooldown_until = cooldown_until
        self.request_dispatched = request_dispatched


_DATE_RANGE_ERROR_MARKERS: tuple[str, ...] = (
    "invalid date",
    "invalid range",
    "date range",
    "range_from",
    "range_to",
    "from_date",
    "to_date",
    "before listing",
    "exceeds max",
    "max range",
    "max days",
)


def classify_broker_error(exc: Exception) -> tuple[str, int | None, str, str, str]:
    """Classify a broker exception into canonical historical-download categories.

    Distinguishes unsupported symbols, explicit date-range rejections, generic
    HTTP 400/422 validation errors (e.g. ``Invalid input``), auth errors,
    HTTP 429 rate limits, timeouts, and temporary 5xx server errors without
    labelling every HTTP 422 as an invalid date range.
    """
    status = getattr(exc, "http_status", None)
    venue_code = getattr(exc, "venue_code", None)
    raw_error = _redact_secret_text(str(getattr(exc, "raw_error", "") or ""))
    safe_msg = _redact_secret_text(str(exc))
    lowered = safe_msg.lower()

    err_cat = str(getattr(exc, "error_category", "") or "").lower()
    req_dispatched = getattr(exc, "request_dispatched", None)
    if err_cat in ("local_cooldown", "local_budget") or (
        getattr(exc, "error_source", "") == "local_governor" and err_cat != "circuit_open"
    ):
        return (
            err_cat.upper() or "LOCAL_COOLDOWN",
            None,
            str(venue_code or ""),
            safe_msg,
            raw_error,
        )
    if err_cat == "circuit_open" or status == 503 or "circuit open" in lowered:
        return ("CIRCUIT_OPEN", 503, str(venue_code or ""), safe_msg, raw_error)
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
        isinstance(exc, TimeoutError)
        or status in (408, 504)
        or "timeout" in lowered
        or "timed out" in lowered
    ):
        err_status = int(status) if isinstance(status, int) else 408
        return ("NETWORK_TIMEOUT", err_status, str(venue_code or ""), safe_msg, raw_error)
    if (
        status == 429
        or "429" in lowered
        or "rate limit" in lowered
        or "too many requests" in lowered
        or err_cat == "rate_limit"
    ) and req_dispatched is not False:
        return ("RATE_LIMIT", 429, str(venue_code or ""), safe_msg, raw_error)
    if status in (401, 403) or any(
        marker in lowered
        for marker in ("auth", "token", "unauthorized", "session expired", "401", "403")
    ):
        err_status = int(status) if isinstance(status, int) else 401
        return ("AUTHENTICATION", err_status, str(venue_code or ""), safe_msg, raw_error)
    if (
        isinstance(exc, BrokerValidationError)
        or status in (400, 422)
        or "http 422" in lowered
        or ("422" in lowered and "invalid" in lowered)
        or any(m in lowered for m in _DATE_RANGE_ERROR_MARKERS)
    ):
        err_status = int(status) if isinstance(status, int) else (400 if "400" in lowered else 422)
        is_date_range = any(m in lowered for m in _DATE_RANGE_ERROR_MARKERS)
        category = "INVALID_DATE_RANGE" if is_date_range else "VALIDATION_ERROR"
        return (
            category,
            err_status,
            str(venue_code or ""),
            safe_msg,
            raw_error,
        )
    if isinstance(status, int) and status in (500, 502, 503):
        return ("SERVER_ERROR", status, str(venue_code or ""), safe_msg, raw_error)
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
        transition_discoverer: Any = None,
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
        self._venue_by_symbol: dict[str, str] = {}
        self._meta_by_symbol: dict[str, dict[str, Any]] = {}
        self._refreshed_symbols: set[str] = set()
        self._master_refreshed_this_run: bool = False
        self._transition_discoverer = transition_discoverer
        self._transition_cache: dict[
            tuple[str, date, date, tuple[date, ...], int],
            tuple[list[dict[str, str]], str],
        ] = {}

    @property
    def broker_id(self) -> str:
        return self._broker_id

    @property
    def governor(self) -> Any:
        """Return the active adapter's shared APIGovernor if exposed."""
        adapter = self._active_adapter()
        if adapter is None:
            return None
        return getattr(adapter, "governor", None) or getattr(adapter, "_governor", None)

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
        self._venue_by_symbol = {}
        self._meta_by_symbol = {}
        for row in self._rows:
            sym = str(row.get("tradingsymbol") or "").strip().upper()
            tok = row.get("instrument_token")
            if sym and tok is not None:
                self._by_token[int(tok)] = sym
                self._meta_by_symbol[sym] = dict(row)
                venue_sym = str(row.get("venue_symbol") or "").strip().upper()
                if venue_sym:
                    self._venue_by_symbol[sym] = venue_sym
        return [dict(r) for r in self._rows]

    def venue_symbol_for(self, symbol: str) -> str:
        """Return verified broker ticker for canonical bare ``symbol``, or empty string."""
        return self._venue_by_symbol.get(str(symbol or "").strip().upper(), "")

    def plan_symbol_segments(
        self, symbol: str, from_date: datetime, to_date: datetime
    ) -> list[tuple[datetime, datetime, str]]:
        """Split ``[from_date, to_date]`` across verified same-ISIN series transitions.

        Only splits on explicit dated transitions carrying matching exchange and
        ISIN. Never invents transition dates or guesses suffixes.
        """
        canon_sym = str(symbol or "").strip().upper()
        meta = self._meta_by_symbol.get(canon_sym) or {}
        active_venue = self._venue_by_symbol.get(canon_sym) or canon_sym
        expected_isin = str(meta.get("isin") or "").strip().upper()
        transitions = meta.get("series_transitions") or ()
        if not isinstance(transitions, (list, tuple)) or not transitions:
            return [(from_date, to_date, active_venue)]

        req_start_d = from_date.date()
        req_end_d = to_date.date()
        segments: list[tuple[datetime, datetime, str]] = []
        valid_spans: list[tuple[date, date, str]] = []
        for entry in transitions:
            if not isinstance(entry, dict):
                continue
            venue = str(entry.get("venue_symbol") or "").strip().upper()
            exch = str(entry.get("exchange") or "NSE").strip().upper()
            t_isin = str(entry.get("isin") or "").strip().upper()
            if not venue or exch != "NSE":
                continue
            if expected_isin and t_isin and t_isin != expected_isin:
                logger.warning(
                    "Ignoring series transition with ISIN mismatch sym=%s expected=%s got=%s",
                    canon_sym,
                    expected_isin,
                    t_isin,
                )
                continue
            raw_from = str(entry.get("from_date") or "").strip()
            raw_to = str(entry.get("to_date") or "").strip()
            try:
                s_d = date.fromisoformat(raw_from) if raw_from else req_start_d
                e_d = date.fromisoformat(raw_to) if raw_to else req_end_d
            except ValueError:
                continue
            if s_d > e_d:
                continue
            valid_spans.append((s_d, e_d, venue))
        if not valid_spans:
            return [(from_date, to_date, active_venue)]
        valid_spans.sort(key=lambda item: (item[0], item[1]))
        prev_end: date | None = None
        for s_d, e_d, venue in valid_spans:
            if prev_end is not None and s_d <= prev_end:
                # Overlapping conflicting series timeline: do not merge blindly.
                logger.warning(
                    "Ignoring overlapping series transitions sym=%s prev_end=%s next_start=%s",
                    canon_sym,
                    prev_end,
                    s_d,
                )
                return [(from_date, to_date, active_venue)]
            prev_end = e_d
            lo_d = max(s_d, req_start_d)
            hi_d = min(e_d, req_end_d)
            if lo_d <= hi_d:
                seg_from = (
                    from_date
                    if lo_d == req_start_d
                    else datetime.combine(lo_d, datetime.min.time())
                )
                seg_to = (
                    to_date
                    if hi_d == req_end_d
                    else datetime.combine(hi_d, datetime.max.time().replace(microsecond=0))
                )
                segments.append((seg_from, seg_to, venue))
        if not segments:
            return [(from_date, to_date, active_venue)]
        # Preserve uncovered tail beyond the last transition only when active_venue differs
        # and no conflicting transition claimed those dates.
        last_hi = max(hi for _s, hi, _v in segments).date()
        if last_hi < req_end_d and last_hi < valid_spans[-1][1]:
            pass
        elif last_hi < req_end_d and valid_spans[-1][1] < req_end_d and active_venue:
            next_d = last_hi + timedelta(days=1)
            segments.append((datetime.combine(next_d, datetime.min.time()), to_date, active_venue))
        return segments

    def _try_refresh_symbol_mapping(self, symbol: str, old_venue: str) -> str | None:
        """Refresh official symbol master once and return new venue symbol only if changed."""
        canon_sym = str(symbol or "").strip().upper()
        if canon_sym in self._refreshed_symbols:
            return None
        adapter = self._active_adapter()
        resolve_fn = getattr(adapter, "resolve_nse_symbols", None)
        if not callable(resolve_fn):
            return None
        self._refreshed_symbols.add(canon_sym)
        do_force = not self._master_refreshed_this_run
        old_meta = self._meta_by_symbol.get(canon_sym) or {}
        old_isin = str(old_meta.get("isin") or "").strip().upper()
        kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(resolve_fn).parameters
            if "force_refresh" in params:
                kwargs["force_refresh"] = do_force
            if "expected_isins" in params and old_isin:
                kwargs["expected_isins"] = {canon_sym: old_isin}
        except (TypeError, ValueError):
            pass
        self._master_refreshed_this_run = True
        try:
            res: Any = resolve_fn([canon_sym], **kwargs)
            refreshed = list(res or ())
        except Exception as exc:
            logger.warning("Symbol master refresh failed sym=%s err=%s", canon_sym, exc)
            return None
        match = next(
            (
                r
                for r in refreshed
                if str(r.get("tradingsymbol") or "").strip().upper() == canon_sym
            ),
            None,
        )
        if match is None:
            return None
        new_isin = str(match.get("isin") or "").strip().upper()
        new_exch = str(match.get("exchange") or "NSE").strip().upper()
        if new_exch != "NSE" or (old_isin and new_isin and new_isin != old_isin):
            logger.warning(
                "Refreshed symbol rejected due to identity mismatch sym=%s old_isin=%s new_isin=%s",
                canon_sym,
                old_isin,
                new_isin,
            )
            return None
        new_venue = str(match.get("venue_symbol") or "").strip().upper()
        if not new_venue or new_venue == old_venue.strip().upper():
            return None
        self._meta_by_symbol[canon_sym] = dict(match)
        self._venue_by_symbol[canon_sym] = new_venue
        logger.info(
            "Symbol mapping updated after refresh sym=%s isin=%s %s -> %s",
            canon_sym,
            new_isin or "?",
            old_venue,
            new_venue,
        )
        return new_venue

    def _fetch_one_segment(
        self,
        adapter: Any,
        instrument_token: int,
        symbol: str,
        venue_symbol: str,
        canonical: str,
        interval: str,
        from_date: datetime,
        to_date: datetime,
    ) -> list[dict[str, Any]]:
        if hasattr(adapter, "fetch_candles"):
            from broker.common.api_governance import (
                PRIORITY_MANUAL_DOWNLOAD,
                call_with_priority,
            )

            return list(
                call_with_priority(
                    adapter.fetch_candles,
                    PRIORITY_MANUAL_DOWNLOAD,
                    venue_symbol or symbol,
                    canonical,
                    from_date,
                    to_date,
                )
            )
        return list(adapter.historical_data(int(instrument_token), from_date, to_date, interval))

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

    def _first_expected_trading_day(self, start_d: date, end_d: date) -> date | None:
        if end_d < start_d:
            return None
        try:
            from data.nse_calendar import get_smart_nse_calendar

            cal = get_smart_nse_calendar()
            cur = start_d
            while cur <= end_d:
                if cal.is_trading_day(cur):
                    return cur
                cur += timedelta(days=1)
            return None
        except Exception:
            cur = start_d
            while cur <= end_d:
                if cur.weekday() < 5:
                    return cur
                cur += timedelta(days=1)
            return None

    def _candle_date(self, row: dict[str, Any]) -> date | None:
        raw = row.get("date")
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        text = str(raw or "").strip()
        if len(text) >= 10:
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None
        return None

    def _trading_days_in_range(self, start_d: date, end_d: date) -> list[date]:
        if end_d < start_d:
            return []
        try:
            from data.nse_calendar import get_smart_nse_calendar

            cal = get_smart_nse_calendar()
            out: list[date] = []
            cur = start_d
            while cur <= end_d:
                if cal.is_trading_day(cur):
                    out.append(cur)
                cur += timedelta(days=1)
            return out
        except Exception:
            out = []
            cur = start_d
            while cur <= end_d:
                if cur.weekday() < 5:
                    out.append(cur)
                cur += timedelta(days=1)
            return out

    def _missing_gap_anchors(
        self, row_dates: list[date], expected_days: list[date], *, max_anchors: int = 8
    ) -> list[date]:
        """Return bounded representative dates inside leading/trailing or >=3d interior gaps."""
        if not expected_days:
            return []
        present = set(row_dates)
        spans: list[tuple[list[date], bool]] = []
        cur: list[date] = []
        start_idx = 0
        for idx, d in enumerate(expected_days):
            if d not in present:
                if not cur:
                    start_idx = idx
                cur.append(d)
            elif cur:
                is_edge = start_idx == 0
                spans.append((cur, is_edge))
                cur = []
        if cur:
            is_edge = start_idx == 0 or (start_idx + len(cur) == len(expected_days))
            spans.append((cur, is_edge))
        anchors: list[date] = []
        for sp, is_edge in spans:
            if not is_edge and len(sp) < 3:
                continue
            if len(anchors) >= max_anchors:
                break
            anchors.append(sp[len(sp) // 2])
            if len(sp) > 10 and len(anchors) < max_anchors:
                anchors.append(sp[0])
            if len(sp) > 10 and len(anchors) < max_anchors:
                anchors.append(sp[-1])
        return sorted(set(anchors))[:max_anchors]

    def _discover_historical_segments(
        self,
        symbol: str,
        from_date: datetime,
        to_date: datetime,
        *,
        anchor_dates: tuple[date, ...] = (),
        interior_probe_count: int = 0,
    ) -> tuple[list[tuple[datetime, datetime, str]], str]:
        """Discover verified same-ISIN historical segments on demand (never at startup)."""
        from broker.interfaces.historical import is_current_aborted

        if is_current_aborted():
            raise InterruptedError("Historical series lookup cancelled")
        canon_sym = str(symbol or "").strip().upper()
        meta = self._meta_by_symbol.get(canon_sym) or {}
        isin = str(meta.get("isin") or "").strip().upper()
        if not isin:
            return [], "missing_isin"
        s_d = from_date.date()
        e_d = to_date.date()
        sorted_anchors = tuple(sorted(set(anchor_dates)))
        key = (isin, s_d, e_d, sorted_anchors, int(interior_probe_count))
        cached = self._transition_cache.get(key)
        if cached is None:
            discover_fn = self._transition_discoverer
            if discover_fn is None:
                from broker.common.nse_symbol_history import discover_series_transitions

                discover_fn = discover_series_transitions
            kwargs: dict[str, Any] = {"should_abort": is_current_aborted}
            try:
                sig_params = inspect.signature(discover_fn).parameters
                accepts_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                )
                if sorted_anchors and (accepts_kw or "anchor_dates" in sig_params):
                    kwargs["anchor_dates"] = sorted_anchors
                if interior_probe_count > 0 and (
                    accepts_kw or "interior_probe_count" in sig_params
                ):
                    kwargs["interior_probe_count"] = int(interior_probe_count)
                if accepts_kw or "trading_days_fn" in sig_params:
                    kwargs["trading_days_fn"] = self._trading_days_in_range
            except (TypeError, ValueError):
                pass
            transitions, reason = discover_fn(
                canon_sym,
                isin,
                s_d,
                e_d,
                **kwargs,
            )
            cached = (list(transitions or ()), str(reason or ""))
            self._transition_cache[key] = cached
        transitions, reason = cached
        if not transitions:
            return [], reason
        prev_meta = self._meta_by_symbol.get(canon_sym)
        merged_meta = dict(prev_meta or {})
        merged_meta["series_transitions"] = transitions
        self._meta_by_symbol[canon_sym] = merged_meta
        try:
            segs = self.plan_symbol_segments(canon_sym, from_date, to_date)
        finally:
            if prev_meta is not None:
                self._meta_by_symbol[canon_sym] = prev_meta
            else:
                self._meta_by_symbol.pop(canon_sym, None)
        return segs, reason

    def _merge_segment_rows(
        self,
        symbol: str,
        seen_by_ts: dict[Any, dict[str, Any]],
        merged: list[dict[str, Any]],
        rows: list[dict[str, Any]],
    ) -> None:
        for row in rows:
            ts = row.get("date")
            prev = seen_by_ts.get(ts)
            if prev is not None:
                prev_ohlc = (
                    prev.get("open"),
                    prev.get("high"),
                    prev.get("low"),
                    prev.get("close"),
                )
                cur_ohlc = (row.get("open"), row.get("high"), row.get("low"), row.get("close"))
                if prev_ohlc != cur_ohlc:
                    raise ValueError(
                        f"Conflicting OHLCV across series transition for {symbol} at {ts}"
                    )
                continue
            seen_by_ts[ts] = row
            merged.append(row)

    def _resolve_missing_via_transitions(
        self,
        adapter: Any,
        instrument_token: int,
        symbol: str,
        canonical: str,
        interval: str,
        from_date: datetime,
        to_date: datetime,
        current_venue: str,
        existing_rows: list[dict[str, Any]],
        *,
        initial_error: BrokerInvalidSymbolError | None = None,
    ) -> list[dict[str, Any]] | None:
        """Attempt continuity-safe recovery across verified NSE series/rename transitions."""
        expected_days = self._trading_days_in_range(from_date.date(), to_date.date())
        first_td = expected_days[0] if expected_days else None
        last_td = expected_days[-1] if expected_days else None
        if first_td is None and initial_error is None:
            return None
        row_dates: list[date] = []
        anchor_dates: tuple[date, ...] = ()
        probe_cnt = 0
        if existing_rows:
            row_dates = [d for r in existing_rows if (d := self._candle_date(r)) is not None]
            if row_dates and first_td is not None and last_td is not None:
                missing_anchors = self._missing_gap_anchors(row_dates, expected_days)
                # Current symbol covers all trading days (no edge or >=3d interior gap):
                # zero archive lookups on healthy normal downloads.
                if not missing_anchors:
                    return None
                anchor_dates = tuple(missing_anchors)
        else:
            probe_cnt = 4

        disc_segs, _reason = self._discover_historical_segments(
            symbol,
            from_date,
            to_date,
            anchor_dates=anchor_dates,
            interior_probe_count=probe_cnt,
        )
        if not disc_segs:
            return None
        distinct_venues = {v.upper() for _s, _e, v in disc_segs if v}
        # Only re-fetch when verified history actually uses another venue symbol.
        if distinct_venues == {current_venue.strip().upper()} and initial_error is None:
            return None

        merged: list[dict[str, Any]] = []
        seen_by_ts: dict[Any, dict[str, Any]] = {}
        unavailable: list[str] = []
        row_date_set = set(row_dates)
        for seg_from, seg_to, seg_venue in disc_segs:
            seg_venue_u = seg_venue.strip().upper()
            seg_tdays = [d for d in expected_days if seg_from.date() <= d <= seg_to.date()]
            seg_covered = bool(seg_tdays) and all(d in row_date_set for d in seg_tdays)
            if existing_rows and seg_venue_u == current_venue.strip().upper() and seg_covered:
                seg_rows = [
                    r
                    for r in existing_rows
                    if (d := self._candle_date(r)) is not None
                    and seg_from.date() <= d <= seg_to.date()
                ]
                self._merge_segment_rows(symbol, seen_by_ts, merged, seg_rows)
                continue
            try:
                seg_rows = self._fetch_one_segment(
                    adapter,
                    int(instrument_token),
                    symbol,
                    seg_venue,
                    canonical,
                    interval,
                    seg_from,
                    seg_to,
                )
            except InterruptedError:
                raise
            except Exception as exc:
                err_type, _st, _vc, safe_msg, _raw = classify_broker_error(exc)
                if err_type in ("UNSUPPORTED_SYMBOL", "VALIDATION_ERROR", "INVALID_DATE_RANGE"):
                    unavailable.append(
                        f"{seg_venue} ({seg_from.date().isoformat()} → "
                        f"{seg_to.date().isoformat()}: {safe_msg})"
                    )
                    continue
                raise
            if (
                not seg_rows
                and self._first_expected_trading_day(seg_from.date(), seg_to.date()) is not None
            ):
                unavailable.append(
                    f"{seg_venue} ({seg_from.date().isoformat()} → "
                    f"{seg_to.date().isoformat()}: 0 candles returned)"
                )
                continue
            self._merge_segment_rows(symbol, seen_by_ts, merged, seg_rows)

        if unavailable:
            # Never return disconnected later candles ahead of an unavailable historical segment.
            raise BrokerValidationError(
                f"Historical transition segment unavailable for {symbol}: "
                + "; ".join(unavailable),
                http_status=422,
                error_type="VALIDATION_ERROR",
                raw_error="; ".join(unavailable),
            )
        merged.sort(key=lambda r: r.get("date") or datetime.min)
        return merged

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
        meta = self._meta_by_symbol.get(symbol) or {}
        has_explicit_transitions = bool(meta.get("series_transitions"))
        segments = self.plan_symbol_segments(symbol, from_date, to_date)
        merged: list[dict[str, Any]] = []
        seen_by_ts: dict[Any, dict[str, Any]] = {}
        for seg_from, seg_to, seg_venue in segments:
            attempt_venue = seg_venue or symbol
            retried_refresh = False
            while True:
                try:
                    rows = self._fetch_one_segment(
                        adapter,
                        int(instrument_token),
                        symbol,
                        attempt_venue,
                        canonical,
                        interval,
                        seg_from,
                        seg_to,
                    )
                    break
                except InterruptedError:
                    raise
                except Exception as exc:
                    # Preserve local governor cooldown/budget/circuit refusals untouched so
                    # downstream retry logic never counts them as venue HTTP 429s.
                    if (
                        getattr(exc, "error_source", "") == "local_governor"
                        or getattr(exc, "request_dispatched", None) is False
                        or getattr(exc, "http_status", None) == 503
                        or "circuit open" in str(exc).lower()
                    ):
                        raise
                    if isinstance(exc, BrokerRateLimitError) or (
                        isinstance(exc, BrokerValidationError)
                        and not isinstance(exc, BrokerInvalidSymbolError)
                    ):
                        raise
                    err_type, status, v_code, safe_msg, safe_raw = classify_broker_error(exc)
                    if err_type == "UNSUPPORTED_SYMBOL":
                        if not retried_refresh:
                            new_venue = self._try_refresh_symbol_mapping(symbol, attempt_venue)
                            if new_venue is not None:
                                attempt_venue = new_venue
                                retried_refresh = True
                                continue
                        inv_err = BrokerInvalidSymbolError(
                            f"venue rejected symbol {attempt_venue} (canonical={symbol}, "
                            f"HTTP {status or 422}): {safe_msg}",
                            http_status=status or 422,
                            venue_code=v_code or None,
                            raw_error=safe_raw,
                        )
                        if len(segments) == 1 and not has_explicit_transitions:
                            recovered = self._resolve_missing_via_transitions(
                                adapter,
                                int(instrument_token),
                                symbol,
                                canonical,
                                interval,
                                seg_from,
                                seg_to,
                                attempt_venue,
                                [],
                                initial_error=inv_err,
                            )
                            if recovered is not None:
                                return recovered
                        raise inv_err from exc
                    if err_type in ("INVALID_DATE_RANGE", "VALIDATION_ERROR"):
                        raise BrokerValidationError(
                            f"venue rejected historical request (HTTP {status or 422}): {safe_msg}",
                            http_status=status or 422,
                            venue_code=v_code or None,
                            raw_error=safe_raw,
                            error_type=err_type,
                        ) from exc
                    if err_type == "NETWORK_TIMEOUT":
                        raise TimeoutError(f"venue request timeout: {safe_msg}") from exc
                    if err_type == "RATE_LIMIT":
                        rl_msg = (
                            safe_msg
                            if "rate limited" in safe_msg.lower()
                            else f"rate limited by venue (HTTP 429): {safe_msg}"
                        )
                        raise BrokerRateLimitError(
                            rl_msg,
                            http_status=429,
                            retry_after_s=getattr(exc, "retry_after_s", None),
                            retry_after_source=str(getattr(exc, "retry_after_source", "") or ""),
                            raw_retry_after_s=getattr(exc, "raw_retry_after_s", None),
                            error_source="broker",
                            error_category="rate_limit",
                            cooldown_until=getattr(exc, "cooldown_until", None),
                            request_dispatched=True,
                        ) from exc
                    if err_type == "AUTHENTICATION":
                        raise RuntimeError(
                            f"invalid broker token / authentication failed: {safe_msg}"
                        ) from exc
                    raise
            if len(segments) == 1:
                if not has_explicit_transitions:
                    recovered = self._resolve_missing_via_transitions(
                        adapter,
                        int(instrument_token),
                        symbol,
                        canonical,
                        interval,
                        seg_from,
                        seg_to,
                        attempt_venue,
                        rows,
                    )
                    if recovered is not None:
                        return recovered
                return rows
            self._merge_segment_rows(symbol, seen_by_ts, merged, rows)
        merged.sort(key=lambda r: r.get("date") or datetime.min)
        return merged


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
    "BrokerRateLimitError",
    "BrokerValidationError",
    "RemoteBrokerError",
    "RemoteBrokerHistoryAdapter",
    "SelectedBrokerKite",
    "build_selected_broker_shim",
    "classify_broker_error",
    "min_history_date_for",
    "remote_broker_status",
]
