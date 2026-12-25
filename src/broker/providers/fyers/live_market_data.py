"""FyersLiveMarketData — real-time market data WebSocket adapter for FYERS.

Streams live ticks using FYERS API v3 DataSocket and normalizes them to
broker-neutral quote dicts ``{symbol, price, timestamp[, volume, ...]}`` —
the same contract as the Zerodha market-data face, folded exactly once by
the execution ``BrokerFeedProvider`` into its own closed-candle buckets.
No execution-domain objects are built here (provider SDKs never import
execution); tracks transport and heartbeat health. Reconnection is owned by
this adapter (single flight, bounded backoff), never by the vendor socket.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from broker.capabilities import CapabilitySet, Caps, Domain, capability_set
from broker.market_state import MarketStateStore
from broker.providers.fyers.socket_close import bounded_close_sdk_socket
from broker.vocab import BrokerError, ErrorCode

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo

    _VENUE_TZ = ZoneInfo("Asia/Kolkata")
except Exception:
    _VENUE_TZ = timezone(timedelta(hours=5, minutes=30))
_SESSION_PRE_OPEN_MINUTE = 9 * 60  # 09:00 IST
_SESSION_START_MINUTE = 9 * 60 + 15  # 09:15 IST
_SESSION_END_MINUTE = 15 * 60 + 30  # 15:30 IST


def get_nse_market_session(
    epoch: float | None = None,
    *,
    security_category: str | None = None,
) -> dict[str, Any]:
    """Authoritative market session state and schedule for NSE Cash.

    Returns a dict with:
      - session: 'OPEN' | 'CLOSED' | 'PRE_OPEN' | 'PRE_MARKET' | 'HOLIDAY' | 'UNKNOWN'
      - is_open: bool (True only during regular or verified special continuous trading hours)
      - description: human-readable status
      - current_time_ist: 'HH:MM:SS'
      - next_session: description of next session transition
    """
    import math

    if epoch is not None:
        try:
            t = float(epoch)
            if math.isnan(t) or t < 0:
                return {
                    "session": "UNKNOWN",
                    "is_open": False,
                    "description": "Market Status Unknown (Invalid Clock)",
                    "current_time_ist": "",
                    "next_session": "Unknown",
                }
        except Exception:
            return {
                "session": "UNKNOWN",
                "is_open": False,
                "description": "Market Status Unknown (Clock Error)",
                "current_time_ist": "",
                "next_session": "Unknown",
            }
    else:
        t = time.time()

    try:
        dt = datetime.fromtimestamp(t, _VENUE_TZ)
    except Exception:
        return {
            "session": "UNKNOWN",
            "is_open": False,
            "description": "Market Status Unknown (Timezone Conversion Error)",
            "current_time_ist": "",
            "next_session": "Unknown",
        }

    time_str = dt.strftime("%H:%M:%S")
    date_str = dt.strftime("%Y-%m-%d")
    minute_of_day = dt.hour * 60 + dt.minute

    # Load holidays and special sessions from configuration
    _holidays: frozenset[str] = frozenset()
    _special_sessions: dict[str, Any] = {}
    _resolve_special_fn: Any = None
    try:
        import importlib

        _settings = importlib.import_module("data.settings")
        _holidays = getattr(_settings, "NSE_HOLIDAYS", frozenset())
        _special_sessions = getattr(_settings, "NSE_SPECIAL_SESSIONS", {})
        _resolve_special_fn = getattr(_settings, "resolve_special_session_windows", None)
    except Exception:
        pass

    # 1. Special trading sessions (e.g. Muhurat trading on Diwali)
    if date_str in _special_sessions:
        resolved: tuple[Any, ...] = (
            cast(
                "tuple[Any, ...]",
                _resolve_special_fn(
                    dt.date(),
                    security_category=security_category,
                    sessions=_special_sessions,
                )
                or (),
            )
            if callable(_resolve_special_fn)
            else ()
        )
        if resolved:
            any_unverified = any(not w.verified for w in resolved)
            if any_unverified:
                reasons = "; ".join(w.verification_reason for w in resolved if not w.verified)
                return {
                    "session": "UNKNOWN",
                    "is_open": False,
                    "description": (
                        f"Market Status Uncertain (Unverified special session {date_str}: "
                        f"{reasons})"
                    ),
                    "current_time_ist": time_str,
                    "next_session": "Verify official NSE circular timing",
                    "verified": False,
                    "uncertain": True,
                }
            for win in resolved:
                try:
                    s_h, s_m = map(int, win.start.split(":"))
                    e_h, e_m = map(int, win.end.split(":"))
                    nc_h, nc_m = map(int, win.non_cas_end.split(":"))
                except Exception:
                    continue
                s_min = s_h * 60 + s_m
                e_min = e_h * 60 + e_m
                non_cas_min = nc_h * 60 + nc_m
                pre_min = max(0, s_min - 15)
                if win.pre_open_start:
                    try:
                        ps_h, ps_m = map(int, win.pre_open_start.split(":"))
                        pre_min = ps_h * 60 + ps_m
                    except Exception:
                        pass

                if s_min <= minute_of_day < e_min:
                    return {
                        "session": "OPEN",
                        "is_open": True,
                        "description": f"Market Open ({win.name}: {win.start}–{win.end} IST)",
                        "current_time_ist": time_str,
                        "next_session": f"{win.end} IST (Special Session Close)",
                        "verified": True,
                        "category_status": win.category_status,
                    }
                if (
                    e_min <= minute_of_day < non_cas_min
                    and win.cas_end
                    and win.category_status == "UNKNOWN_CATEGORY"
                ):
                    return {
                        "session": "UNKNOWN",
                        "is_open": False,
                        "description": (
                            f"Market Status Uncertain ({win.name}: CAS closed at "
                            f"{win.cas_end} IST; Non-CAS until {win.non_cas_end} IST; "
                            "instrument classification unknown)"
                        ),
                        "current_time_ist": time_str,
                        "next_session": f"{win.non_cas_end} IST (Non-CAS Close)",
                        "verified": True,
                        "uncertain": True,
                        "category_status": win.category_status,
                    }
                if pre_min <= minute_of_day < s_min:
                    return {
                        "session": "PRE_OPEN",
                        "is_open": False,
                        "description": (
                            f"Pre-Open Session ({win.name}: normal trading opens {win.start} IST)"
                        ),
                        "current_time_ist": time_str,
                        "next_session": f"{win.start} IST (Market Open)",
                        "verified": True,
                        "category_status": win.category_status,
                    }
                if minute_of_day < pre_min:
                    is_weekend = dt.weekday() >= 5
                    is_hol = date_str in _holidays
                    ctx = "Weekend" if is_weekend else ("Holiday" if is_hol else "Pre-market")
                    sess_type = "CLOSED" if is_weekend else ("HOLIDAY" if is_hol else "PRE_MARKET")
                    return {
                        "session": sess_type,
                        "is_open": False,
                        "description": f"Market Closed ({ctx}; {win.name} opens {win.start} IST)",
                        "current_time_ist": time_str,
                        "next_session": f"{win.start} IST ({win.name})",
                        "verified": True,
                        "category_status": win.category_status,
                    }
            return {
                "session": "CLOSED",
                "is_open": False,
                "description": "Market Closed (Special session ended)",
                "current_time_ist": time_str,
                "next_session": "Next Trading Day 09:15 IST",
                "verified": True,
            }
        sessions = _special_sessions[date_str]
        return {
            "session": "UNKNOWN",
            "is_open": False,
            "description": (
                f"Market Status Uncertain (Unverified special session config for {date_str}: "
                f"{len(sessions)} entry)"
            ),
            "current_time_ist": time_str,
            "next_session": "Verify official NSE circular timing",
            "verified": False,
            "uncertain": True,
        }

    # 2. Weekends
    if dt.weekday() >= 5:  # Saturday or Sunday
        day_name = "Saturday" if dt.weekday() == 5 else "Sunday"
        return {
            "session": "CLOSED",
            "is_open": False,
            "description": f"Market Closed (Weekend: {day_name})",
            "current_time_ist": time_str,
            "next_session": "Monday 09:15 IST",
        }

    # 3. Exchange Holidays
    if date_str in _holidays:
        return {
            "session": "HOLIDAY",
            "is_open": False,
            "description": f"Market Closed (Exchange Holiday: {date_str})",
            "current_time_ist": time_str,
            "next_session": "Next Trading Day 09:15 IST",
        }

    # 4. Regular weekday trading hours
    if minute_of_day < _SESSION_PRE_OPEN_MINUTE:
        return {
            "session": "CLOSED",
            "is_open": False,
            "description": "Market Closed (Pre-market, reopens 09:15 IST)",
            "current_time_ist": time_str,
            "next_session": "09:00 IST (Pre-Open)",
        }
    if _SESSION_PRE_OPEN_MINUTE <= minute_of_day < _SESSION_START_MINUTE:
        return {
            "session": "PRE_OPEN",
            "is_open": False,
            "description": "Pre-Open Session (09:00–09:15 IST)",
            "current_time_ist": time_str,
            "next_session": "09:15 IST (Market Open)",
        }
    if _SESSION_START_MINUTE <= minute_of_day < _SESSION_END_MINUTE:
        return {
            "session": "OPEN",
            "is_open": True,
            "description": "Market Open (Regular Trading Session: 09:15–15:30 IST)",
            "current_time_ist": time_str,
            "next_session": "15:30 IST (Market Close)",
        }
    return {
        "session": "CLOSED",
        "is_open": False,
        "description": "Market Closed (Post-market, closed at 15:30 IST)",
        "current_time_ist": time_str,
        "next_session": "Next Trading Day 09:15 IST",
    }


def is_nse_market_open(
    epoch: float | None = None,
    *,
    security_category: str | None = None,
) -> bool:
    """True if epoch (default now) is within regular or verified special NSE trading hours."""
    try:
        session = get_nse_market_session(epoch, security_category=security_category)
        return bool(session.get("is_open", False))
    except Exception:
        return False


#: A stream that WAS delivering and then goes quiet this long is stale.
#: A socket that never delivered (market closed) is not stale — that is a
#: different, honest state.
MARKET_DATA_STALE_SECONDS = 120.0

MARKET_DATA_CAPABILITIES: CapabilitySet = capability_set(
    {
        Domain.MARKET_DATA: (
            Caps.MD_CANDLE_STREAM,
            Caps.MD_QUOTES,
            Caps.MD_DEPTH,
            Caps.MD_HEARTBEAT,
        )
    }
)

# FYERS DataSocket connection states
STATE_DISCONNECTED = "DISCONNECTED"
STATE_CONNECTING = "CONNECTING"
STATE_CONNECTED = "CONNECTED"
STATE_RECONNECTING = "RECONNECTING"
STATE_ERROR = "ERROR"

#: Bounded reconnect backoff in seconds; the last value repeats.
RECONNECT_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0, 30.0)
#: Attempts scheduled before the adapter stops and reports STATE_ERROR.
MAX_RECONNECT_ATTEMPTS = 10
#: A connection that stayed up this long resets the retry budget when it drops.
RECONNECT_STABLE_SECONDS = 30.0
#: One-shot check for a handshake the vendor may swallow without a callback.
HANDSHAKE_VERIFY_SECONDS = 5.0


class FyersLiveMarketData:
    """Live FYERS market data adapter implementing MarketDataFace & MarketDataProvider."""

    name = "fyers"

    def __init__(
        self,
        app_id: str,
        access_token: str,
        socket_factory: Callable[..., Any] | None = None,
        max_queue_size: int = 50_000,
        market_hours_checker: Callable[[], bool] | None = None,
    ) -> None:
        self._app_id = str(app_id or "").strip()
        self._token = str(access_token or "").strip()
        self._socket_factory = socket_factory
        self._max_queue_size = max(1, int(max_queue_size))
        self._is_market_open = market_hours_checker
        self._last_tick_time: str = ""
        self._last_latency_ms: float | None = None
        # One ingestion history, one independent cursor per consumer. The old
        # single Queue was drained destructively: the first session's poll
        # consumed every symbol and silently starved the other 21. A bounded
        # history is appended once and each consumer advances its own cursor,
        # so polling order can never change who receives an event.
        self._history: deque[tuple[int, dict[str, Any]]] = deque(maxlen=self._max_queue_size)
        self._history_seq = 0
        self._consumer_cursors: dict[str, int] = {}
        self._consumer_delivered: dict[str, int] = {}
        self._consumer_dropped: dict[str, int] = {}
        # Per-consumer liveness (monotonic last-poll). A consumer idle longer
        # than this window no longer pins the shared history prune floor —
        # its gap is counted as ITS dropped ticks on its next poll, never as
        # global overflow. (Dec-17: an idle chart consumer pinned the floor
        # for hours, filled the 50k buffer, and the resulting "overflow"
        # blocked valid orders all session.)
        self._consumer_last_poll: dict[str, float] = {}
        self._consumer_idle_exclude_s = 15.0
        self._last_overflow_mono: float | None = None
        self._history_lock = threading.Lock()
        # Single-writer market state: THIS face is the only writer (its
        # socket thread calls update); consumers get immutable snapshots.
        self._market_state = MarketStateStore()
        # Optional ingest-activity callback (event-driven wakeup): invoked
        # after each accepted tick batch is appended. Must be cheap and
        # non-blocking (typically sets an Event); exceptions suppressed.
        self._activity_callback: Any = None
        self._overflow_dropped = 0
        self._subscriptions: set[str] = set()
        self._venue_to_requested: dict[str, str] = {}
        self._alias_to_venue: dict[str, str] = {}
        self._ambiguous_aliases: set[str] = set()
        self._venue_requesters: dict[str, set[tuple[str, str]]] = {}
        self._sub_lock = threading.RLock()
        self._timeframe: str = "1m"
        self._state = STATE_DISCONNECTED
        self._last_error_reason: str = ""
        self._ws_client: Any = None
        self._is_closed = False
        # Reconnection is adapter-owned. The vendor socket's own loop
        # (``reconnect=True``) re-enters through singleton state, never tells
        # the adapter that a socket closed, and resets its retry counter on
        # every open — which produced thousands of overlapping attempts.
        self._generation = 0
        self._retry_attempts = 0
        self._retry_timer: Any = None
        self._handshake_timer: Any = None
        self._reconnect_suspended = False
        self._connected_at: float | None = None
        self._reconnect_lock = threading.Lock()
        # Serializes teardown+connect so a timer and an explicit connect can
        # never tear down each other's socket.
        self._attempt_lock = threading.RLock()
        # Indirection so tests can drive the schedule deterministically.
        self._timer_factory: Callable[..., Any] = threading.Timer
        # Data-flow evidence, tracked separately from transport state: a
        # connected socket proves nothing about delivery. These count the
        # messages actually received and when the last one arrived, so a
        # silent stream can never be reported as streaming.
        self._messages_received = 0
        self._last_message_at: float | None = None
        # Per-symbol data-flow evidence. A connected socket and a single global
        # tick counter cannot prove that EACH configured symbol is streaming:
        # the 27-Nov incident had all 22 subscribed yet six never produced a
        # candle, and no raw/decoded/fanout counters survived the stop. These
        # bounded maps are persisted through health()/diagnostics() and logged
        # periodically so an upstream break can be localized next session.
        self._raw_counts: dict[str, int] = {}
        self._decoded_counts: dict[str, int] = {}
        self._rejected_counts: dict[str, int] = {}
        self._last_raw_epoch: dict[str, float] = {}
        self._last_decoded_epoch: dict[str, float] = {}
        self._subscribe_results: dict[str, str] = {}
        self._last_diag_epoch: float = 0.0

    @property
    def capabilities(self) -> CapabilitySet:
        return MARKET_DATA_CAPABILITIES

    @property
    def state(self) -> str:
        return self._state

    def connect(self) -> None:
        """Establish WebSocket connection to FYERS data stream (idempotent).

        An explicit connect is also the recovery action: it clears an
        exhausted retry budget and re-enables automatic reconnection.
        """
        if self._is_closed:
            raise BrokerError("FyersLiveMarketData is closed", code=ErrorCode.NOT_CONNECTED)
        with self._attempt_lock:
            if self._state == STATE_CONNECTED and self._ws_client is not None:
                return

            self._retry_attempts = 0
            self._establish()

    def _establish(self) -> None:
        """Create one socket and connect it; the retry policy belongs to the caller."""
        if not self._app_id or not self._token:
            self._state = STATE_ERROR
            self._last_error_reason = "credentials or session token missing"
            raise BrokerError(self._last_error_reason, code=ErrorCode.CREDENTIALS_NOT_READY)

        self._cancel_pending_timers()
        self._reconnect_suspended = False
        # One connection attempt owns one generation: callbacks from an older
        # socket are ignored instead of overwriting this connection's state.
        self._generation += 1
        generation = self._generation
        self._state = STATE_CONNECTING
        logger.info("MARKET_WS_CONNECTING broker=FYERS")

        # Format token required by FyersDataSocket: appId:token or token
        token_str = (
            f"{self._app_id}:{self._token}"
            if not self._token.startswith(f"{self._app_id}:")
            else self._token
        )

        try:
            self._ws_client = self._build_socket(token_str, generation)
            if hasattr(self._ws_client, "connect"):
                self._ws_client.connect()
        except Exception as exc:
            self._last_error_reason = f"websocket connection failure: {exc}"
            logger.error("MARKET_WS_ERROR broker=FYERS reason=%s", exc)
            self._teardown_socket()
            self._state = STATE_ERROR
            raise BrokerError(self._last_error_reason, code=ErrorCode.NETWORK_ERROR) from exc

        # The vendor's connect() returns without proof of a live socket: it can
        # swallow a failed token/handshake step and still call on_open. When the
        # socket exposes no live connection, arm one bounded handshake check.
        self._watch_handshake(generation)

    def _build_socket(self, token_str: str, generation: int) -> Any:
        """Build the vendor socket with callbacks bound to one generation.

        ``reconnect=False`` is deliberate: the vendor's own loop re-enters
        through singleton state, never surfaces a usable close event, and
        resets its retry budget on every open. The adapter owns reconnection.
        """
        callbacks: dict[str, Any] = {
            "on_message": lambda message: self._on_message(message, _gen=generation),
            "on_error": lambda message: self._on_error(message, _gen=generation),
            "on_connect": lambda: self._on_connect(_gen=generation),
            "on_close": lambda *args: self._on_close(*args, _gen=generation),
        }
        if self._socket_factory is not None:
            return self._socket_factory(access_token=token_str, reconnect=False, **callbacks)

        import importlib

        data_ws_mod = importlib.import_module("fyers_apiv3.FyersWebsocket.data_ws")
        fyers_data_socket_cls = data_ws_mod.FyersDataSocket
        return fyers_data_socket_cls(
            access_token=token_str,
            litemode=False,
            reconnect=False,
            **callbacks,
        )

    def open(self, symbols: tuple[str, ...], timeframe: str) -> None:
        """Start streaming for symbols (idempotent)."""
        self._timeframe = timeframe or "1m"
        self.connect()
        if symbols:
            self.subscribe(symbols)

    def _register_alias_safe(self, alias: str, venue: str) -> bool:
        """Bind a verified alias -> canonical venue symbol; reject conflicts."""
        a = str(alias or "").strip().upper()
        v = str(venue or "").strip().upper()
        if not a or not v:
            return False
        if a in self._ambiguous_aliases:
            return False
        if a == v:
            self._alias_to_venue[a] = v
            return True
        existing = self._alias_to_venue.get(a)
        if existing is not None and existing != v:
            self._alias_to_venue.pop(a, None)
            self._ambiguous_aliases.add(a)
            self._market_state.register_alias(a, v)  # marks ambiguous in store too
            logger.warning(
                "MARKET_SYMBOL_ALIAS_CONFLICT broker=FYERS alias=%s existing=%s incoming=%s",
                a,
                existing,
                v,
            )
            return False
        self._alias_to_venue[a] = v
        return self._market_state.register_alias(a, v)

    @staticmethod
    def _verified_aliases_for(venue: str, requested: str) -> tuple[str, ...]:
        """Return safe aliases preserving exchange and explicit non-EQ series.

        Never strips ``-BE``, ``-BZ``, ``-SM``, ``-ST``, ``-INDEX``, etc.
        Bare (exchange-less) aliases are emitted ONLY for ``NSE:<BASE>-EQ``.
        """
        v = str(venue or "").strip().upper()
        req = str(requested or "").strip().upper()
        aliases: list[str] = [v]
        if req and req not in aliases:
            aliases.append(req)
        if ":" in v:
            exchange, _, ticker = v.partition(":")
            if ticker.endswith("-EQ") and len(ticker) > 3:
                base = ticker[:-3]
                ex_unsuffixed = f"{exchange}:{base}"
                if ex_unsuffixed not in aliases:
                    aliases.append(ex_unsuffixed)
                if exchange == "NSE" and base not in aliases:
                    aliases.append(base)
        return tuple(aliases)

    def _choose_preferred_requester(self, requesters: set[tuple[str, str]]) -> str:
        """Prefer non-chart owners when promoting a canonical requested label."""
        non_chart = sorted(
            req for owner, req in requesters if not str(owner).lower().startswith("market_chart")
        )
        if non_chart:
            return non_chart[0]
        return sorted(req for _owner, req in requesters)[0]

    def subscribe(self, symbols: tuple[str, ...], *, owner: str = "default") -> None:
        """Add symbols for ``owner``; send only genuinely new venue symbols."""
        owner_id = str(owner or "default").strip() or "default"
        raw_items = [str(s).strip() for s in symbols if str(s or "").strip()]
        if not raw_items:
            return
        to_subscribe_wire: list[str] = []
        wire_labels: list[str] = []
        with self._sub_lock:
            for s in raw_items:
                req_key = s.upper()
                norm = self._normalize_symbol(req_key)
                if not norm:
                    continue
                is_new_venue = norm not in self._subscriptions
                requesters = self._venue_requesters.setdefault(norm, set())
                requesters.add((owner_id, req_key))
                # Never overwrite an existing live/primary mapping when a secondary
                # alias (e.g. chart subscribing NSE:SAGILITY-EQ after LIVE's
                # NSE:SAGILITY) registers for the exact same verified venue symbol.
                if norm not in self._venue_to_requested:
                    self._venue_to_requested[norm] = req_key
                elif (
                    self._venue_to_requested[norm].endswith("-EQ")
                    and not req_key.endswith("-EQ")
                    and not owner_id.lower().startswith("market_chart")
                ):
                    # Keep non-chart caller label stable while MarketStateStore
                    # always stores canonical venue and resolves all verified aliases.
                    pass
                for alias in self._verified_aliases_for(norm, req_key):
                    self._register_alias_safe(alias, norm)
                if is_new_venue:
                    self._subscriptions.add(norm)
                    to_subscribe_wire.append(norm)
                    wire_labels.append(req_key)
            client = self._ws_client
            connected = self._state == STATE_CONNECTED

        if to_subscribe_wire and connected and client is not None:
            try:
                if hasattr(client, "subscribe"):
                    result = client.subscribe(symbols=to_subscribe_wire, data_type="SymbolUpdate")
                    self._record_subscribe_result(result, wire_labels)
                    logger.info("MARKET_WS_SUBSCRIBED broker=FYERS symbols=%s", to_subscribe_wire)
            except Exception as exc:
                for sym in to_subscribe_wire:
                    self._subscribe_results[sym] = f"EXCEPTION: {type(exc).__name__}"
                logger.error("MARKET_WS_SUBSCRIBE_FAILED broker=FYERS reason=%s", exc)

    def unsubscribe(self, symbols: tuple[str, ...], *, owner: str = "default") -> None:
        """Detach ``owner`` from symbols; drop upstream only when zero owners remain."""
        owner_id = str(owner or "default").strip() or "default"
        raw_items = [str(s).strip() for s in symbols if str(s or "").strip()]
        if not raw_items:
            return
        to_remove: list[str] = []
        with self._sub_lock:
            for s in raw_items:
                req_key = s.upper()
                norm = self._normalize_symbol(req_key)
                if not norm:
                    continue
                requesters = self._venue_requesters.get(norm)
                if not requesters:
                    continue
                requesters.discard((owner_id, req_key))
                if not requesters:
                    self._venue_requesters.pop(norm, None)
                    self._subscriptions.discard(norm)
                    self._venue_to_requested.pop(norm, None)
                    to_remove.append(norm)
                elif self._venue_to_requested.get(norm) == req_key:
                    self._venue_to_requested[norm] = self._choose_preferred_requester(requesters)
            client = self._ws_client
            connected = self._state == STATE_CONNECTED

        if to_remove and connected and client is not None:
            try:
                if hasattr(client, "unsubscribe"):
                    client.unsubscribe(symbols=to_remove)
                    logger.info("MARKET_WS_UNSUBSCRIBED broker=FYERS symbols=%s", to_remove)
            except Exception as exc:
                logger.error("MARKET_WS_UNSUBSCRIBE_FAILED broker=FYERS reason=%s", exc)

    def set_activity_callback(self, callback: Any) -> None:
        """Register the ingest-activity wakeup (see ``_activity_callback``)."""
        self._activity_callback = callback

    @property
    def market_state(self) -> MarketStateStore:
        """The single-writer market state store (consumers: read-only)."""
        return self._market_state

    def market_snapshot(self, symbol: str) -> Any:
        """Latest immutable market state for one symbol (read-only)."""
        return self._market_state.snapshot(symbol)

    def set_tick_size_source(self, tick_size_for: Any) -> None:
        """Attach instrument metadata so states carry the exchange tick size."""
        self._market_state.set_tick_size_source(tick_size_for)

    def register_consumer(self, consumer_id: str) -> None:
        """Register a delivery cursor starting at the current stream head.

        Registration is explicit so a consumer created after a burst does
        not replay history it never subscribed to. ``poll()`` without a
        registration keeps the legacy behaviour of replaying the retained
        buffer once, then returning only new arrivals.
        """
        if not consumer_id:
            raise ValueError("consumer_id must be non-empty")
        with self._history_lock:
            self._consumer_cursors.setdefault(consumer_id, self._history_seq)
            self._consumer_delivered.setdefault(consumer_id, 0)
            self._consumer_dropped.setdefault(consumer_id, 0)
            self._consumer_last_poll.setdefault(consumer_id, time.monotonic())

    def unregister_consumer(self, consumer_id: str) -> None:
        """Drop one consumer cursor; other consumers are untouched."""
        with self._history_lock:
            self._consumer_cursors.pop(consumer_id, None)
            self._consumer_delivered.pop(consumer_id, None)
            self._consumer_dropped.pop(consumer_id, None)
            self._consumer_last_poll.pop(consumer_id, None)

    def _prune_consumed_locked(self) -> None:
        """Drop history every ACTIVE consumer has already advanced past.

        ``poll()`` is a cursor read, not a destructive drain. Without this,
        a filled bounded history stays at max_queue_size forever and every
        later tick is falsely counted as overflow. Consumers idle longer
        than the exclusion window (e.g. a chart consumer while the user is
        on the LIVE tab, or a disconnected desktop) no longer pin the
        floor: their gap is accounted per-consumer on their next poll
        (``_consumer_dropped``), never as global ``overflow_dropped``.
        Genuine loss — buffer full while all active consumers still lag —
        still increments the global counter at append time.
        """
        if not self._history:
            return
        now_mono = time.monotonic()
        active_cursors = [
            cursor
            for cid, cursor in self._consumer_cursors.items()
            if now_mono - self._consumer_last_poll.get(cid, 0.0) <= self._consumer_idle_exclude_s
        ]
        if not self._consumer_cursors:
            # Nobody registered yet: retain (legacy first-poll replay).
            return
        if not active_cursors:
            # Registered consumers exist but ALL are idle: nothing needs the
            # retained history. Idle consumers account their own gap on
            # their next poll; this eviction is not global overflow.
            self._history.clear()
            return
        floor = min(active_cursors)
        while self._history and self._history[0][0] <= floor:
            self._history.popleft()

    def poll(self, consumer_id: str | None = None) -> tuple[dict[str, Any], ...]:
        """Return this consumer's new quotes without consuming anyone else's.

        ``consumer_id=None`` is the legacy single-consumer call. It maps to
        the reserved ``"default"`` cursor, which starts at 0 so existing
        callers still receive everything retained, then only new arrivals.
        """
        cid = consumer_id or "default"
        if self._is_closed:
            return ()
        with self._history_lock:
            if cid not in self._consumer_cursors:
                self._consumer_cursors[cid] = 0
                self._consumer_delivered[cid] = 0
                self._consumer_dropped[cid] = 0
            self._consumer_last_poll[cid] = time.monotonic()
            cursor = self._consumer_cursors[cid]
            oldest_seq = self._history[0][0] if self._history else self._history_seq + 1
            if cursor < oldest_seq - 1:
                # The consumer fell further behind than the bounded history.
                # Count the loss explicitly; never pretend it saw the events.
                missed = oldest_seq - 1 - cursor
                self._consumer_dropped[cid] += missed
                cursor = oldest_seq - 1
            quotes = tuple(quote for seq, quote in self._history if seq > cursor)
            if self._history:
                cursor = max(cursor, self._history[-1][0])
            self._consumer_cursors[cid] = cursor
            self._consumer_delivered[cid] += len(quotes)
            self._prune_consumed_locked()
        return quotes

    @property
    def buffered_quotes(self) -> int:
        with self._history_lock:
            return len(self._history)

    @property
    def overflow_dropped(self) -> int:
        with self._history_lock:
            return self._overflow_dropped

    @property
    def last_overflow_mono(self) -> float | None:
        """Monotonic timestamp of the last genuine overflow increment."""
        with self._history_lock:
            return self._last_overflow_mono

    def consumer_stats(self) -> dict[str, dict[str, int]]:
        """Per-consumer cursors/loss counters for the remote snapshot."""
        now_mono = time.monotonic()
        with self._history_lock:
            return {
                cid: {
                    "cursor": cursor,
                    "delivered": self._consumer_delivered.get(cid, 0),
                    "dropped": self._consumer_dropped.get(cid, 0),
                    "idle_excluded": int(
                        now_mono - self._consumer_last_poll.get(cid, 0.0)
                        > self._consumer_idle_exclude_s
                    ),
                }
                for cid, cursor in self._consumer_cursors.items()
            }

    def _record_subscribe_result(self, result: Any, symbols: list[str]) -> None:
        """Persist the vendor subscribe verdict per symbol (never a bare 'sent')."""
        if isinstance(result, dict):
            status = str(result.get("s", "") or "")
            code = result.get("code")
            message = str(result.get("message", "") or result.get("msg", "") or "")
            text = f"{status or 'UNKNOWN'}/{code}: {message[:120]}".strip()
        elif result is None:
            text = "NO_RESULT"
        else:
            text = str(result)[:160]
        for sym in symbols:
            self._subscribe_results[sym] = text
            self._subscribe_results[self._normalize_symbol(sym)] = text
        if text.upper().startswith(("ERROR", "NO_RESULT")) or "invalid" in text.lower():
            self._last_error_reason = f"subscribe: {text}"
            logger.warning(
                "MARKET_WS_SUBSCRIBE_RESULT broker=FYERS result=%s symbols=%s", text, symbols
            )

    def diagnostics(self, now_epoch: float | None = None) -> dict[str, Any]:
        """Per-symbol raw/decoded/delivery evidence for the live snapshot.

        Ordered by the configured universe (capped for wire safety). Counts are
        monotonic for the process lifetime; a zero raw count with a working
        socket proves a venue/ACK problem, while raw>0 and decoded==0 proves a
        decoder/alias rejection. Neither was observable on 27-Nov.
        """
        now = now_epoch if now_epoch is not None else time.monotonic()
        rows: dict[str, dict[str, Any]] = {}
        for requested in sorted(set(self._venue_to_requested.values()))[:64]:
            venue = self._normalize_symbol(requested)
            raw = self._raw_counts.get(venue, 0)
            decoded = self._decoded_counts.get(requested, 0)
            last_raw = self._last_raw_epoch.get(venue)
            last_dec = self._last_decoded_epoch.get(requested)
            rows[requested] = {
                "venue_symbol": venue,
                "raw_ticks": raw,
                "decoded_ticks": decoded,
                "rejected_ticks": self._rejected_counts.get(venue, 0),
                "subscribe_result": self._subscribe_results.get(requested, "UNKNOWN"),
                "last_raw_age_s": round(max(0.0, now - last_raw), 3) if last_raw else None,
                "last_decoded_age_s": round(max(0.0, now - last_dec), 3) if last_dec else None,
            }
        return {
            "symbols": rows,
            "messages_received": self._messages_received,
            "last_message_at": self._last_message_at,
            "overflow_dropped": self._overflow_dropped,
            "last_error": self._last_error_reason,
        }

    def _maybe_log_diag(self) -> None:
        now = time.monotonic()
        if now - self._last_diag_epoch < 60.0:
            return
        self._last_diag_epoch = now
        diag = self.diagnostics(now)
        for sym, row in diag["symbols"].items():
            logger.info(
                "MARKET_FEED_DIAG broker=FYERS symbol=%s raw=%d decoded=%d rejected=%d "
                "subscribe=%s last_raw_age_s=%s last_decoded_age_s=%s",
                sym,
                row["raw_ticks"],
                row["decoded_ticks"],
                row["rejected_ticks"],
                row["subscribe_result"],
                row["last_raw_age_s"],
                row["last_decoded_age_s"],
            )

    def health(self) -> tuple[bool, str]:
        """(healthy, reason) — transport health AND genuine data flow.

        Transport and delivery are different facts. A connected socket
        that has never delivered a tick (outside market hours, or not
        subscribed) is reported as awaiting data, NOT as streaming, and a
        stream that was live and then went quiet is reported STALE — which
        is a real degradation, unlike the closed-market case.
        """
        if self._is_closed:
            return False, "closed"
        if not self._app_id or not self._token:
            return False, "CREDENTIALS not ready"
        if self._state == STATE_CONNECTED:
            age = self.data_age_s
            market_open = self._is_market_open() if self._is_market_open is not None else True

            if self._messages_received == 0:
                return (
                    True,
                    "connected — no market data received yet (market closed or unsubscribed)",
                )
            if age is not None and age > MARKET_DATA_STALE_SECONDS:
                if not market_open:
                    return (
                        True,
                        f"connected — market closed (last msg {int(age or 0)}s ago)",
                    )
                return False, f"stale — no market data for {int(age)}s"
            return True, f"streaming — {self._messages_received} msgs, last {int(age or 0)}s ago"
        if self._state == STATE_CONNECTING:
            return False, "connecting"
        if self._state == STATE_RECONNECTING:
            return False, "reconnecting"
        if self._state == STATE_ERROR:
            return False, f"error: {self._last_error_reason}"
        return False, "disconnected"

    @property
    def messages_received(self) -> int:
        """Messages actually delivered by the stream (not a connect claim)."""
        return self._messages_received

    @property
    def data_age_s(self) -> float | None:
        """Seconds since the last real message, or None if never received."""
        if self._last_message_at is None:
            return None
        return max(0.0, time.monotonic() - self._last_message_at)

    @property
    def last_tick_time(self) -> str:
        """Timestamp of the last ingested tick, or empty string."""
        return self._last_tick_time

    @property
    def last_latency_ms(self) -> float | None:
        """Measured delivery latency of the last tick, or None."""
        return self._last_latency_ms

    def disconnect(self) -> None:
        """Drop transport, cancel any pending retry, stay down until connect().

        Subscription memory survives so an explicit reconnect can restore it.
        """
        self._cancel_pending_timers()
        self._reconnect_suspended = True
        with self._attempt_lock:
            self._teardown_socket()
            self._state = STATE_DISCONNECTED
        logger.info("MARKET_WS_DISCONNECTED broker=FYERS")

    def reconnect(self) -> None:
        """Explicit recovery: exactly one teardown/connect, subscriptions restore on connect."""
        self._state = STATE_RECONNECTING
        logger.info("MARKET_WS_RECONNECTING broker=FYERS")
        self.disconnect()
        self.connect()

    # ── Reconnect scheduler (adapter-owned, single flight) ─────────────

    def _schedule_reconnect(self, reason: str) -> None:
        """Schedule exactly one bounded retry; never reconnect inside a callback."""
        with self._reconnect_lock:
            if self._is_closed or self._reconnect_suspended:
                return
            if self._retry_timer is not None:
                return  # single flight: a retry is already pending
            if self._retry_attempts >= MAX_RECONNECT_ATTEMPTS:
                self._state = STATE_ERROR
                self._last_error_reason = (
                    f"reconnect attempts exhausted after {MAX_RECONNECT_ATTEMPTS} "
                    f"attempts: {reason}"
                )
                logger.error(
                    "MARKET_WS_RECONNECT_EXHAUSTED broker=FYERS attempts=%d reason=%s",
                    MAX_RECONNECT_ATTEMPTS,
                    reason,
                )
                return

            delay = RECONNECT_DELAYS[min(self._retry_attempts, len(RECONNECT_DELAYS) - 1)]
            self._retry_attempts += 1
            attempt = self._retry_attempts
            timer = self._timer_factory(delay, self._run_reconnect, (self._generation,))
            timer.daemon = True
            self._retry_timer = timer
            self._state = STATE_RECONNECTING
            logger.warning(
                "MARKET_WS_RECONNECT_SCHEDULED broker=FYERS attempt=%d delay_s=%.0f reason=%s",
                attempt,
                delay,
                reason,
            )
        timer.start()

    def _run_reconnect(self, generation: int) -> None:
        """Timer entry point: one teardown plus one connect attempt."""
        with self._reconnect_lock:
            self._retry_timer = None
            superseded = generation != self._generation
            stopped = self._is_closed or self._reconnect_suspended
        if superseded or stopped:
            return

        with self._attempt_lock:
            if generation != self._generation:
                return  # an explicit connect/reconnect superseded this retry
            self._teardown_socket()
            try:
                self._establish()
            except Exception as exc:
                self._last_error_reason = str(exc)
                self._schedule_reconnect("reconnect failed")

    def _watch_handshake(self, generation: int) -> None:
        """Arm one bounded check for a handshake the vendor may never report.

        The FYERS SDK swallows token/handshake failures inside its own connect
        path: it can call ``on_open`` (so the adapter looks connected) while no
        socket exists, and it emits neither ``on_error`` nor ``on_close``. One
        one-shot probe per attempt turns that silence into a scheduled retry
        instead of a dead stream; sockets that expose no probe keep the
        callback-driven behavior unchanged.
        """
        if self._socket_is_connected():
            return
        with self._reconnect_lock:
            if self._is_closed or self._reconnect_suspended:
                return
            if self._handshake_timer is not None:
                return  # single flight: a check is already pending
            timer = self._timer_factory(
                HANDSHAKE_VERIFY_SECONDS, self._verify_handshake, (generation,)
            )
            timer.daemon = True
            self._handshake_timer = timer
        timer.start()

    def _verify_handshake(self, generation: int) -> None:
        """One-shot check: still no vendor socket means the handshake failed."""
        with self._reconnect_lock:
            self._handshake_timer = None
            superseded = generation != self._generation
            stopped = self._is_closed or self._reconnect_suspended
        if superseded or stopped:
            return
        if self._socket_is_connected():
            return
        self._last_error_reason = "handshake did not complete (no vendor connection)"
        logger.warning("MARKET_WS_HANDSHAKE_INCOMPLETE broker=FYERS")
        self._schedule_reconnect("handshake incomplete")

    def _socket_is_connected(self) -> bool:
        """Vendor truth about the handshake, when the socket can report it.

        ``FyersDataSocket.is_connected()`` is False while no WebSocket object
        exists — including the window after a swallowed token/handshake failure
        in which the SDK still called ``on_open``. Sockets without a probe are
        trusted via callbacks, exactly as before.
        """
        probe = getattr(self._ws_client, "is_connected", None)
        if not callable(probe):
            return True
        try:
            return bool(probe())
        except Exception as exc:
            logger.warning("MARKET_WS_HANDSHAKE_PROBE_WARN broker=FYERS reason=%s", exc)
            return True

    def _recovery_pending(self) -> bool:
        """True while a scheduled retry or a handshake check is still pending."""
        return self._retry_timer is not None or self._handshake_timer is not None

    def _cancel_pending_timers(self) -> None:
        """Cancel any pending retry or handshake check; never leave either armed."""
        with self._reconnect_lock:
            retry, self._retry_timer = self._retry_timer, None
            handshake, self._handshake_timer = self._handshake_timer, None
        for timer in (retry, handshake):
            if timer is not None:
                cancel = getattr(timer, "cancel", None)
                if callable(cancel):
                    cancel()

    def _teardown_socket(self) -> None:
        """Close and forget the current socket, invalidating its callbacks."""
        self._generation += 1
        self._connected_at = None
        client, self._ws_client = self._ws_client, None
        if client is None:
            return
        try:
            if hasattr(client, "close_connection") and not bounded_close_sdk_socket(
                client, label="MARKET"
            ):
                logger.warning("MARKET_WS_DISCONNECT_BOUNDED broker=FYERS")
        except Exception as exc:
            logger.warning("MARKET_WS_DISCONNECT_WARN broker=FYERS reason=%s", exc)

    def close(self) -> None:
        """Stop streaming and release all resources."""
        self._is_closed = True
        self.disconnect()
        with self._history_lock:
            self._history.clear()
            self._consumer_cursors.clear()
            self._consumer_delivered.clear()
            self._consumer_dropped.clear()

    # ── Socket callbacks ───────────────────────────────────────────────

    def _on_connect(self, _gen: int | None = None) -> None:
        if _gen is not None and _gen != self._generation:
            return  # stale socket opened after a newer one took ownership
        self._cancel_pending_timers()
        self._state = STATE_CONNECTED
        self._market_state.set_feed(generation=self._generation, healthy=True)
        self._last_error_reason = ""
        self._connected_at = time.monotonic()
        logger.info("MARKET_WS_CONNECTED broker=FYERS")
        # Resubscribe registered symbols exactly once for this connection.
        if self._subscriptions and self._ws_client is not None:
            try:
                if hasattr(self._ws_client, "subscribe"):
                    self._ws_client.subscribe(
                        symbols=list(self._subscriptions), data_type="SymbolUpdate"
                    )
                    logger.info(
                        "MARKET_WS_RESUBSCRIBED broker=FYERS symbols=%s", list(self._subscriptions)
                    )
            except Exception as exc:
                logger.error("MARKET_WS_RESUBSCRIBE_ON_CONNECT_FAILED reason=%s", exc)

    def _on_close(self, *args: Any, _gen: int | None = None) -> None:
        if _gen is not None and _gen != self._generation:
            return  # stale close from a socket that no longer owns the state
        logger.info("MARKET_WS_CLOSED broker=FYERS args=%s", args)
        self._market_state.set_feed(generation=self._generation, healthy=False)
        if self._is_closed or self._reconnect_suspended:
            self._connected_at = None
            if not self._is_closed:
                self._state = STATE_DISCONNECTED
            return

        connected_at = self._connected_at
        self._connected_at = None
        if connected_at is not None and (
            time.monotonic() - connected_at >= RECONNECT_STABLE_SECONDS
        ):
            # Only a connection that actually survived resets the budget; a
            # socket that opens and drops again keeps counting towards the cap.
            self._retry_attempts = 0
        self._schedule_reconnect("socket closed")

    def _on_error(self, message: Any, _gen: int | None = None) -> None:
        if _gen is not None and _gen != self._generation:
            return
        self._last_error_reason = str(message)
        self._market_state.set_feed(generation=self._generation, healthy=False)
        logger.error("MARKET_WS_ERROR broker=FYERS error=%s", message)
        if not self._recovery_pending():
            self._state = STATE_ERROR

    def _on_message(self, message: Any, _gen: int | None = None) -> None:
        """Ingest one raw tick dict from FYERS DataSocket into a normalized quote."""
        if _gen is not None and _gen != self._generation:
            return
        if not isinstance(message, dict):
            return

        raw_symbol = str(message.get("symbol") or "").strip()
        if raw_symbol:
            now = time.monotonic()
            self._raw_counts[raw_symbol] = self._raw_counts.get(raw_symbol, 0) + 1
            self._last_raw_epoch[raw_symbol] = now

        normalized_events = self.normalize_tick(message)
        if not normalized_events:
            if raw_symbol:
                self._rejected_counts[raw_symbol] = self._rejected_counts.get(raw_symbol, 0) + 1
            self._maybe_log_diag()
            return
        for ev in normalized_events:
            decoded_symbol = str(ev.get("symbol") or "").strip()
            if decoded_symbol:
                self._decoded_counts[decoded_symbol] = (
                    self._decoded_counts.get(decoded_symbol, 0) + 1
                )
                self._last_decoded_epoch[decoded_symbol] = time.monotonic()
        self._maybe_log_diag()
        # Delivery evidence: count what actually reached us, so health can
        # distinguish "streaming" from "socket open but silent".
        self._messages_received += len(normalized_events)
        self._last_message_at = time.monotonic()
        for ev in normalized_events:
            ts = ev.get("timestamp")
            if ts:
                self._last_tick_time = str(ts)
            exch_ts = ev.get("exchange_timestamp")
            if isinstance(exch_ts, (int, float)) and exch_ts > 0:
                self._last_latency_ms = max(0.0, (time.time() - float(exch_ts)) * 1000.0)
        # Single-writer market state update (same ingest thread, no locks
        # beyond the store's short one; ordered stream is untouched below).
        # Key by verified canonical venue symbol so every registered alias
        # (e.g. NSE:SAGILITY and NSE:SAGILITY-EQ) reads the exact same state.
        for ev in normalized_events:
            ex_ts = ev.get("exchange_timestamp")
            px = ev.get("price")
            if not isinstance(px, (int, float)):
                continue
            canonical_key = str(ev.get("venue_symbol") or ev.get("symbol") or "")
            self._market_state.update(
                canonical_key,
                float(px),
                exchange_ts=float(ex_ts) if isinstance(ex_ts, (int, float)) else None,
                last_trade_ts=str(ev.get("timestamp") or ""),
                generation=self._generation,
                heartbeat_mono=self._last_message_at,
            )
        overflow_snapshot = 0
        buffer_snapshot = 0
        with self._history_lock:
            for ev in normalized_events:
                self._prune_consumed_locked()
                if len(self._history) >= self._max_queue_size:
                    self._overflow_dropped += 1
                    self._last_overflow_mono = time.monotonic()
                self._history_seq += 1
                self._history.append((self._history_seq, ev))
            overflow_snapshot = self._overflow_dropped
            buffer_snapshot = len(self._history)
        callback = self._activity_callback
        if callback is not None:
            with contextlib.suppress(Exception):
                callback()
        if overflow_snapshot and overflow_snapshot % 1000 == 0:
            logger.warning(
                "MARKET_QUEUE_OVERFLOW broker=FYERS dropped=%d buffer=%d",
                overflow_snapshot,
                buffer_snapshot,
            )

    # ── Payload normalization ──────────────────────────────────────────

    @staticmethod
    def _safe_float(value: Any) -> float:
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def normalize_tick(self, msg: dict[str, Any]) -> tuple[dict[str, Any], ...]:
        """Convert one FYERS raw tick into a normalized quote dict.

        Exactly ONE dict per tick — ``{symbol, price, timestamp[, volume,
        bid/ask legs, OHLC legs]}`` — so the execution ``BrokerFeedProvider``
        folds each tick once into its own closed-candle buckets (emitting a
        trade dict plus a candle dict for the same tick would double-fold).
        A tick without a positive price yields nothing: there is no honest
        quote to fold.
        """
        raw_sym = str(msg.get("symbol") or "").strip().upper()
        if not raw_sym:
            return ()
        with self._sub_lock:
            if raw_sym in self._ambiguous_aliases:
                return ()
            venue = self._alias_to_venue.get(raw_sym) or self._normalize_symbol(raw_sym)
            symbol = self._venue_to_requested.get(venue, raw_sym)
        ts_str = self._extract_timestamp(msg)
        raw_ltp = self._safe_float(msg.get("ltp"))
        price = raw_ltp
        bid = self._safe_float(msg.get("bid_price") or msg.get("bidPrice1"))
        ask = self._safe_float(msg.get("ask_price") or msg.get("askPrice1"))
        if price <= 0:
            if bid > 0 and ask > 0:
                price = (bid + ask) / 2.0
            elif bid > 0:
                price = bid
            elif ask > 0:
                price = ask
        if price <= 0:
            return ()

        volume = 0.0
        volume_kind = "unverified"
        raw_day_vol = msg.get("vol_traded_today")
        raw_trade_qty = msg.get("last_traded_qty")
        if raw_day_vol is not None and not isinstance(raw_day_vol, bool):
            parsed_dv = self._safe_float(raw_day_vol)
            if math.isfinite(parsed_dv) and parsed_dv >= 0.0:
                volume = parsed_dv
                volume_kind = "cumulative_day"
        if (
            volume_kind == "unverified"
            and raw_trade_qty is not None
            and not isinstance(raw_trade_qty, bool)
        ):
            parsed_tq = self._safe_float(raw_trade_qty)
            if math.isfinite(parsed_tq) and parsed_tq >= 0.0:
                volume = parsed_tq
                volume_kind = "trade_delta"
        raw_exch = (
            msg.get("exch_feed_time")
            or msg.get("last_traded_time")
            or msg.get("timestamp")
            or msg.get("feed_time")
        )
        exch_epoch: float | None = None
        if raw_exch is not None:
            try:
                ep = float(raw_exch)
                if ep > 0:
                    if ep > 1e14:
                        ep /= 1_000_000.0
                    elif ep > 1e11:
                        ep /= 1000.0
                    exch_epoch = ep
            except (ValueError, TypeError, OverflowError):
                pass
        quote: dict[str, Any] = {
            "symbol": symbol,
            "venue_symbol": venue,
            "price": price,
            "timestamp": ts_str,
            "volume": volume,
            "volume_kind": volume_kind,
            "raw_ltp_present": bool(math.isfinite(raw_ltp) and raw_ltp > 0.0),
        }
        if exch_epoch is not None:
            quote["exchange_timestamp"] = exch_epoch
        bid_qty = self._safe_float(msg.get("bid_size") or msg.get("bidQty1"))
        ask_qty = self._safe_float(msg.get("ask_size") or msg.get("askQty1"))
        if bid > 0 or ask > 0:
            quote.update(bid=bid, ask=ask, bid_qty=bid_qty, ask_qty=ask_qty)
        open_p = self._safe_float(msg.get("open_price"))
        high_p = self._safe_float(msg.get("high_price"))
        low_p = self._safe_float(msg.get("low_price"))
        close_p = self._safe_float(msg.get("prev_close_price") or msg.get("ltp"))
        if open_p > 0 and high_p > 0 and low_p > 0 and close_p > 0:
            quote.update(open=open_p, high=high_p, low=low_p, close=close_p)
        v_raw = msg.get("v")
        v_dict: dict[str, Any] = v_raw if isinstance(v_raw, dict) else {}
        prev_close_p = self._safe_float(
            msg.get("prev_close_price") or msg.get("prev_close") or v_dict.get("prev_close_price")
        )
        if prev_close_p > 0:
            quote["prev_close"] = prev_close_p
        return (quote,)

    def _extract_timestamp(self, msg: dict[str, Any]) -> str:
        """Parse tick timestamp to ISO-8601 IST (Asia/Kolkata) string.

        Guarantees:
        - Epoch timestamps (seconds, ms, us) are converted to Asia/Kolkata (IST).
        - Aware ISO strings (UTC or other) are converted to IST.
        - Naive timestamps are preserved in IST without double conversion.
        - Exactly-once conversion: passing an IST timestamp keeps it unchanged.
        """
        raw_ts = (
            msg.get("last_traded_time")
            or msg.get("exch_feed_time")
            or msg.get("timestamp")
            or msg.get("feed_time")
        )
        if raw_ts is not None:
            # 1. Numeric epoch (float / int) or numeric string
            try:
                epoch = float(raw_ts)
                if epoch > 0:
                    if epoch > 1e14:
                        epoch /= 1_000_000.0
                    elif epoch > 1e11:
                        epoch /= 1000.0
                    dt = datetime.fromtimestamp(epoch, tz=_VENUE_TZ)
                    return dt.isoformat()
            except (ValueError, TypeError, OverflowError, OSError):
                pass

            # 2. String timestamp (ISO-8601 or wall-clock string)
            if isinstance(raw_ts, str):
                s = raw_ts.strip()
                if s:
                    try:
                        dt = datetime.fromisoformat(s)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=_VENUE_TZ)
                        else:
                            dt = dt.astimezone(_VENUE_TZ)
                        return dt.isoformat()
                    except (ValueError, TypeError):
                        pass

            # 3. Datetime object
            if isinstance(raw_ts, datetime):
                if raw_ts.tzinfo is None:
                    dt = raw_ts.replace(tzinfo=_VENUE_TZ)
                else:
                    dt = raw_ts.astimezone(_VENUE_TZ)
                return dt.isoformat()

        # Fallback to current IST time
        return datetime.now(_VENUE_TZ).isoformat()

    def _normalize_symbol(self, symbol: str) -> str:
        s = str(symbol or "").strip().upper()
        if not s:
            return ""
        if ":" not in s:
            return f"NSE:{s}-EQ" if "-" not in s else f"NSE:{s}"
        exchange, _, ticker = s.partition(":")
        exchange = exchange.strip().upper()
        ticker = ticker.strip().upper()
        if not exchange or not ticker:
            return ""
        if not ticker.endswith("-EQ") and "-" not in ticker:
            return f"{exchange}:{ticker}-EQ"
        return f"{exchange}:{ticker}"


__all__ = [
    "FyersLiveMarketData",
    "HANDSHAKE_VERIFY_SECONDS",
    "MARKET_DATA_CAPABILITIES",
    "MAX_RECONNECT_ATTEMPTS",
    "RECONNECT_DELAYS",
    "RECONNECT_STABLE_SECONDS",
    "STATE_CONNECTED",
    "STATE_CONNECTING",
    "STATE_DISCONNECTED",
    "STATE_ERROR",
    "STATE_RECONNECTING",
]
