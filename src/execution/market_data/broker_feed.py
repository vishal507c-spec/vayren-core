"""Broker-feed provider — venue push quotes → closed timeframe candles.

Bridges any UBL ``MarketDataFace``-shaped feed (duck-typed, injected — this
module never imports broker code) into the :class:`MarketDataProvider`
protocol the session drives. Quote dicts ``{symbol, price, timestamp[,
volume]}`` accumulate into timeframe buckets; only CLOSED buckets emit,
exactly once, oldest first.

Bucket alignment is session-anchor aware (default NSE ``09:15``): intraday
buckets floor from the anchor, so live buckets align with the
session-anchored history the repository serves. Daily+ buckets floor on
calendar days. Volume accumulates from per-quote day-volume deltas when
the feed reports it; feeds without volume yield zero-volume buckets
(surfaced honestly — strategies with volume filters will idle).

This is a genuine broker feed path (reconnect-safe: watermarks and the
partial bucket survive drops), but it is only as real-time as the
underlying face's poll cadence — never confused with tick streaming.
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
from collections.abc import Callable, Collection
from datetime import date, datetime, timedelta, timezone
from typing import Any

from execution.events import CandleEvent, MarketEvent
from execution.market_data.health_policy import (
    DEFAULT_SESSION_END,
    DEFAULT_SESSION_START,
    active_session_window,
    is_post_session_candle,
    is_pre_session_candle,
)
from execution.market_data.native_normalizer import (
    candle_stale_after,
    gap_reason,
    gap_stale,
    stale_floor,
)
from execution.market_data.provider import MarketDataProvider
from market import Bucket, bucket_start, fold_tick, session_anchor_seconds, timeframe_seconds

logger = logging.getLogger(__name__)

#: Venue wall clock (IST: Asia/Kolkata).
VENUE_TZ = timezone(timedelta(hours=5, minutes=30))


def _normalize_venue_stamp(raw: Any) -> str | None:
    """Normalize raw quote timestamp to venue wall-clock string 'YYYY-MM-DD HH:MM:SS'.

    Guarantees:
    - UTC timestamps (epoch or ISO with Z/+00:00) are converted to Asia/Kolkata (IST).
    - Already-converted IST stamps are preserved without double-conversion.
    - Naive wall-clock stamps are preserved verbatim without time shifting.
    - Epoch timestamps (seconds, ms, us) are converted to IST.
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            epoch = float(raw)
            if epoch <= 0:
                return None
            if epoch > 1e14:
                epoch /= 1_000_000.0
            elif epoch > 1e11:
                epoch /= 1000.0
            dt = datetime.fromtimestamp(epoch, tz=VENUE_TZ)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            return None

    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.strftime("%Y-%m-%d %H:%M:%S")
        return raw.astimezone(VENUE_TZ).strftime("%Y-%m-%d %H:%M:%S")

    s = str(raw).strip()
    if not s:
        return None

    try:
        epoch = float(s)
        if epoch > 0:
            if epoch > 1e14:
                epoch /= 1_000_000.0
            elif epoch > 1e11:
                epoch /= 1000.0
            dt = datetime.fromtimestamp(epoch, tz=VENUE_TZ)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        pass

    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        return dt.astimezone(VENUE_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        pass

    if len(s) >= 19 and s[4] == "-" and s[7] == "-" and s[13] == ":" and s[16] == ":":
        return f"{s[:10]} {s[11:19]}"

    return None


# One open bucket: its start stamp and the kernel's OHLCV fold.
_Open = tuple[str, Bucket]


class BrokerFeedProvider(MarketDataProvider):
    """Candle builder over an injected broker quote face."""

    def __init__(
        self,
        face: Any,
        timeframe: str = "15m",
        session_anchor: str = "09:15",
        session_start: str = DEFAULT_SESSION_START,
        session_end: str = DEFAULT_SESSION_END,
        clock: Callable[[], float] | None = None,
        stale_after_s: float | None = None,
        history_face: Any | None = None,
        holidays: Collection[str] = (),
        special_sessions: dict[str, Any] | None = None,
        excluded_dates: Collection[date | str] = (date(2026, 12, 5),),
        session_date_fn: Callable[[], str] | None = None,
    ) -> None:
        self._face = face
        self._timeframe = timeframe
        self._anchor_s = session_anchor_seconds(session_anchor)
        self._session_start = session_start
        self._session_end = session_end
        self._clock = clock or time.time
        self._session_date_fn = session_date_fn
        self._holidays = tuple(holidays)
        self._special_sessions = special_sessions
        self._excluded_dates = tuple(excluded_dates)
        self._excluded_iso = frozenset(
            item.isoformat() if isinstance(item, date) else str(item)[:10]
            for item in self._excluded_dates
        )
        # Candle-close feeds are not tick feeds: 300s would flag every 15m+
        # timeframe as stale between legitimate candles. Rust derives the
        # window from the timeframe unless the caller pins one explicitly.
        self._stale_after_override = stale_after_s is not None
        self._stale_after_s = (
            stale_floor(stale_after_s)
            if stale_after_s is not None
            else candle_stale_after(float(self._size_s() or 60))
        )
        self._subscribed: tuple[str, ...] = ()
        self._open = False
        self._dropped = False
        self._seq: dict[str, int] = {}
        self._buckets: dict[str, _Open] = {}
        self._emitted: dict[str, str] = {}
        self._last_seen: dict[str, float] = {}
        self._last_dayvol: dict[str, int] = {}
        self._last_close: dict[str, float] = {}
        self._last_tick_time: dict[str, str] = {}
        self._prev_close: dict[str, float] = {}
        self._verified_prev_close: dict[str, float] = {}
        self._last_error = ""
        self._history_face = history_face
        self._backfill_events: list[CandleEvent] = []

    @property
    def name(self) -> str:
        return "broker-feed"

    @property
    def capabilities(self) -> tuple[str, ...]:
        return ("candle-close", "heartbeat", "reconnect")

    @property
    def last_emitted(self) -> dict[str, str]:
        return dict(self._emitted)

    @property
    def last_close(self) -> dict[str, float]:
        """Latest seen price per symbol (marks without extra reads)."""
        return dict(self._last_close)

    @property
    def last_tick_time(self) -> dict[str, str]:
        """Latest seen tick timestamp per symbol."""
        return dict(self._last_tick_time)

    @property
    def prev_close(self) -> dict[str, float]:
        """Latest authoritative previous trading day close per symbol."""
        out = dict(self._prev_close)
        out.update(self._verified_prev_close)
        return out

    def set_verified_prev_close(self, symbol: str, close: float) -> None:
        """Pin broker Daily-Candle verified Previous Close (blocks WS overwrite)."""
        val = float(close)
        if math.isfinite(val) and val > 0.0:
            self._verified_prev_close[symbol] = val
            self._prev_close[symbol] = val

    @property
    def overflow_dropped(self) -> int:
        """Ticks the venue face dropped before this provider saw them.

        Zero when the face has no drop counter (replay/SQLite providers). The
        live order gate compares this against its session-start baseline, so
        unreliable data cannot authorise a trade.
        """
        try:
            return max(0, int(getattr(self._face, "overflow_dropped", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def market_snapshot(self, symbol: str) -> Any:
        """Latest immutable market state from the face's single-writer store.

        None when this face has no market-state capability (replay,
        SQLite, test faces) — distinct from "no data yet".
        """
        snapshot = getattr(self._face, "market_snapshot", None)
        if not callable(snapshot):
            return None
        try:
            return snapshot(symbol)
        except Exception:  # noqa: BLE001 - readers never break on state errors
            return None

    def set_last_emitted(self, symbol: str, timestamp: str) -> None:
        """Seed the emitted watermark from startup historical recovery."""
        self._emitted[symbol] = timestamp

    def open(self, symbols: tuple[str, ...], timeframe: str) -> None:
        self._timeframe = timeframe
        if not self._stale_after_override:
            self._stale_after_s = candle_stale_after(float(self._size_s() or 60))
        connect = getattr(self._face, "connect", None)
        if callable(connect):
            try:
                connect()
            except Exception as exc:
                self._last_error = f"feed connect failed: {exc}"
                return
        self.subscribe(symbols)
        self._open = True
        self._dropped = False

    def subscribe(self, symbols: tuple[str, ...]) -> None:
        now = self._clock()
        fresh = tuple(s for s in symbols if s not in self._subscribed)
        self._subscribed = tuple(dict.fromkeys((*self._subscribed, *symbols)))
        for symbol in fresh:
            self._last_seen[symbol] = now
        try:
            self._face.subscribe(tuple(fresh))
        except Exception as exc:
            self._last_error = f"feed subscribe failed: {exc}"
            return
        self._open = True
        self._last_error = ""

    def unsubscribe(self, symbols: tuple[str, ...]) -> None:
        dropped = set(symbols)
        self._subscribed = tuple(s for s in self._subscribed if s not in dropped)
        for symbol in dropped:
            self._buckets.pop(symbol, None)
            self._seq.pop(symbol, None)
            self._emitted.pop(symbol, None)
            self._last_seen.pop(symbol, None)
            self._last_dayvol.pop(symbol, None)
            self._last_close.pop(symbol, None)
            self._last_tick_time.pop(symbol, None)
        try:
            self._face.unsubscribe(tuple(dropped))
        except Exception as exc:
            self._last_error = f"feed unsubscribe failed: {exc}"

    def poll(self) -> tuple[MarketEvent, ...]:
        if not self._open or self._dropped:
            return ()
        try:
            quotes = self._face.poll() or ()
        except Exception as exc:
            self._last_error = f"feed poll failed: {exc}"
            return ()
        self._last_error = ""
        events: list[CandleEvent] = []
        if self._backfill_events:
            events.extend(self._backfill_events)
            self._backfill_events.clear()
        for quote in quotes:
            event = self._ingest(quote)
            if event is not None:
                events.append(event)
        events.sort(key=lambda e: (e.timestamp, e.symbol))
        return tuple(events)

    def health(self) -> tuple[bool, str]:
        if not self._open:
            return False, "not opened"
        if self._dropped:
            return False, "transport dropped"
        try:
            healthy, reason = self._face.health()
        except Exception as exc:
            return False, f"feed health failed: {exc}"
        if not healthy:
            return False, reason
        if not self._subscribed:
            return False, "no symbols subscribed"
        if self._last_error:
            return False, self._last_error
        now = self._clock()
        stale = [
            s
            for s in self._subscribed
            if gap_stale(now, self._last_seen.get(s, now), self._stale_after_s)
        ]
        if stale:
            return False, f"{gap_reason()}: {', '.join(sorted(stale))}"
        return True, "broker feed streaming"

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._face.close()
        self._open = False
        self._dropped = False
        self._subscribed = ()
        self._buckets = {}
        self._seq = {}
        self._emitted = {}
        self._last_seen = {}
        self._last_dayvol = {}
        self._last_close = {}
        self._last_tick_time = {}
        self._prev_close = {}
        self._verified_prev_close = {}
        self._last_error = ""

    def disconnect(self) -> None:
        """Drop transport; buckets and watermarks survive for reconnect."""
        self._dropped = True
        try:
            self._face.disconnect()
        except Exception as exc:
            self._last_error = f"feed disconnect failed: {exc}"

    def reconnect(self) -> None:
        try:
            self._face.reconnect()
        except Exception as exc:
            self._last_error = f"feed reconnect failed: {exc}"
            return
        if self._open:
            self._dropped = False
            self._last_error = ""
            if self._subscribed:
                try:
                    self._face.subscribe(tuple(self._subscribed))
                except Exception as exc:
                    self._last_error = f"feed resubscribe failed: {exc}"
            self._handle_reconnect_backfill()

    def _handle_reconnect_backfill(self) -> None:
        if self._history_face is None:
            return
        from datetime import datetime

        from execution.recovery import VENUE_TZ, backfill_candle_gap

        now_dt = datetime.fromtimestamp(self._clock(), VENUE_TZ)
        for symbol in self._subscribed:
            # Interrupted partial bucket is invalidated so old ticks don't pollute new intervals
            self._buckets.pop(symbol, None)
            last_ts = self._emitted.get(symbol)
            if not last_ts:
                continue
            try:
                recovered = backfill_candle_gap(
                    self._history_face,
                    symbol,
                    self._timeframe,
                    last_ts,
                    now_dt=now_dt,
                    holidays=self._holidays,
                    special_sessions=self._special_sessions,
                    excluded_dates=self._excluded_dates,
                )
                for ev in recovered:
                    self._seq[symbol] = self._seq.get(symbol, 0) + 1
                    event_with_seq = CandleEvent(
                        symbol=ev.symbol,
                        timestamp=ev.timestamp,
                        seq=self._seq[symbol],
                        source=self.name,
                        open=ev.open,
                        high=ev.high,
                        low=ev.low,
                        close=ev.close,
                        volume=ev.volume,
                        timeframe=self._timeframe,
                        is_closed=True,
                    )
                    self._backfill_events.append(event_with_seq)
                    self._emitted[symbol] = ev.timestamp
            except Exception as exc:
                self._last_error = f"reconnect backfill failed for {symbol}: {exc}"

    # ── internals ───────────────────────────────────────────────

    def _size_s(self) -> int | None:
        try:
            return timeframe_seconds(self._timeframe)
        except Exception:
            return None

    @staticmethod
    def _parse_strict_equity_key(raw: str) -> tuple[str, str, str] | None:
        text = str(raw or "").strip().upper()
        if not text:
            return None
        if ":" in text:
            parts = [part.strip() for part in text.split(":")]
            if len(parts) == 2 and all(parts):
                exchange, ticker = parts
                segment = "EQUITY"
            elif len(parts) == 3 and all(parts):
                exchange, segment, ticker = parts
            else:
                return None
            if segment != "EQUITY":
                return None
        else:
            exchange = ""
            ticker = text
        if ticker.endswith("-EQ") and len(ticker) > 3:
            return exchange, ticker[:-3], "EQ"
        if "-" in ticker:
            base, _, series = ticker.rpartition("-")
            return exchange, base, series
        return exchange, ticker, "EQ"

    def _match_symbol(self, raw_sym: str) -> str | None:
        if raw_sym in self._subscribed:
            return raw_sym
        raw_up = raw_sym.strip().upper()
        parsed_raw = self._parse_strict_equity_key(raw_up)
        if parsed_raw is None:
            return None
        r_ex, r_base, r_ser = parsed_raw
        for sub in self._subscribed:
            if sub.strip().upper() == raw_up:
                return sub
            parsed_sub = self._parse_strict_equity_key(sub)
            if parsed_sub is None:
                continue
            s_ex, s_base, s_ser = parsed_sub
            if r_base != s_base or r_ser != s_ser:
                continue
            if r_ex and s_ex:
                if r_ex == s_ex:
                    return sub
            elif (r_ex in ("", "NSE")) and (s_ex in ("", "NSE")):
                return sub
        return None

    def _ingest(self, quote: Any) -> CandleEvent | None:
        if not isinstance(quote, dict):
            return None
        raw_sym = str(quote.get("symbol", "") or "")
        symbol = self._match_symbol(raw_sym)
        if symbol is None:
            return None
        stamp = _normalize_venue_stamp(quote.get("timestamp"))
        if stamp is None or len(stamp) < 19:
            return None
        stamp_iso = stamp[:10]
        if stamp_iso in self._excluded_iso:
            return None
        try:
            stamp_day = date.fromisoformat(stamp_iso)
        except ValueError:
            return None
        if self._session_date_fn is not None:
            expected_iso = str(self._session_date_fn() or "")[:10]
            if expected_iso and stamp_iso != expected_iso:
                return None
        window = active_session_window(
            stamp_day,
            session_start=self._session_start,
            session_end=self._session_end,
            holidays=self._holidays,
            special_sessions=self._special_sessions,
        )
        if window is None:
            return None
        start_hm, end_hm = window
        # Pre-open and post-close ticks must never form a candle: a 08:45
        # bucket shifts C1/C4, and a 15:45 bucket flushes into the next day.
        if is_pre_session_candle(stamp, start_hm) or is_post_session_candle(stamp, end_hm):
            return None
        try:
            price = float(quote.get("price", 0.0) or 0.0)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price) or price <= 0:
            return None
        try:
            dayvol = int(quote.get("volume", 0) or 0)
        except (TypeError, ValueError):
            dayvol = 0
        if not math.isfinite(dayvol) or dayvol < 0:
            dayvol = 0

        # Always record latest mark for LTP and tick freshness monitoring:
        self._last_close[symbol] = price
        self._last_tick_time[symbol] = stamp
        self._last_seen[symbol] = self._clock()

        # Unverified WS quote prev_close must NEVER overwrite a broker-verified
        # Daily Candle Previous Close (BUG-05).
        if symbol not in self._verified_prev_close:
            try:
                pc = float(
                    quote.get("prev_close", 0.0) or quote.get("prev_close_price", 0.0) or 0.0
                )
                if pc > 0 and math.isfinite(pc):
                    self._prev_close[symbol] = pc
            except (TypeError, ValueError):
                pass

        size_s = self._size_s()
        if not size_s:
            return None
        bucket = bucket_start(stamp, size_s, self._anchor_s)

        # Late tick check: belongs to an already closed and emitted candle
        last_emitted = self._emitted.get(symbol)
        if last_emitted is not None and bucket <= last_emitted:
            return None

        # Out-of-order tick check: belongs to a bucket prior to active forming bucket
        held = self._buckets.get(symbol)
        if held is not None and bucket < held[0]:
            return None

        fresh = held is None or held[0] != bucket
        emitted: CandleEvent | None = None
        if held is not None and fresh:
            if held[0][:10] != bucket[:10]:
                # Day boundary: never flush a prior trading day's partial bucket
                # as an executable live candle on the next day's opening tick,
                # and never derive Previous Close from this partial bucket.
                logger.info(
                    "BROKER_FEED_PARTIAL_BUCKET_DROPPED symbol=%s bucket=%s new_bucket=%s",
                    symbol,
                    held[0],
                    bucket,
                )
                self._buckets.pop(symbol, None)
                self._last_dayvol.pop(symbol, None)
                held = None
            elif symbol not in self._emitted or held[0] > self._emitted[symbol]:
                emitted = self._close_bucket(symbol, held)
        previous = held[1] if held is not None and not fresh else None
        self._buckets[symbol] = (
            bucket,
            fold_tick(previous, price, dayvol, self._last_dayvol.get(symbol)),
        )
        self._last_dayvol[symbol] = dayvol
        return emitted

    def _close_bucket(self, symbol: str, held: _Open) -> CandleEvent:
        start, (open_, high, low, close, volume) = held
        self._seq[symbol] = self._seq.get(symbol, 0) + 1
        self._emitted[symbol] = start
        return CandleEvent(
            symbol=symbol,
            timestamp=start,
            seq=self._seq[symbol],
            source=self.name,
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=int(volume),
            timeframe=self._timeframe,
            is_closed=True,
        )
