"""Composition service for the preserved historical download engine.

It owns no download logic: it runs ``data.historical_download_engine`` on a
worker thread, feeds it the UI's symbol/interval choice through the engine's
own ``symbols.csv`` input, captures its existing log lines for the UI and
projects the exact ``download`` snapshot section the Slint console consumes.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.candle_sync_client_service import (
    load_collector_selection,
    save_collector_selection,
)
from app.services.download_universe_service import DownloadUniverseService
from data import candle_policy, candle_store
from data import download_broker_adapter as broker_adapter
from data import download_schema_compat as schema_compat
from data import historical_download_engine as engine_module

# Display interval -> the Kite interval id the preserved engine expects in
# symbols.csv (INTERVAL_LABEL in the original file). Phase 1 restricts
# base persistent storage strictly to 15m (`15minute`).
_DISPLAY_TO_KITE = {
    "15m": "15minute",
}

_QUICK_DAYS = {"1M": 30, "3M": 90, "6M": 180, "1Y": 365, "MAX": 3650}
_BARS_PER_DAY = {"1m": 375, "5m": 75, "15m": 25, "30m": 13, "1h": 7, "1d": 1}

# Local DB coverage reads one SQLite file per symbol. Opening hundreds of
# 8 MB DBs on every snapshot took ~55 s for a 3,143-symbol Select All, so large
# selections (> 50 symbols) sample a bounded set; focused watchlists (<= 50)
# inspect every selected symbol accurately. The engine always inspects full DBs.
_COVERAGE_SAMPLE_LIMIT = 8
_EXACT_SCAN_THRESHOLD = 50
# Cash-session bar counts (09:15–15:30) used to decide whether the last stored
# session is complete enough to call "saved through". A single stray candle is
# not continuity evidence.
_SESSION_BARS = {"1m": 375, "5m": 75, "15m": 25, "30m": 13, "1h": 7}


def _fmt_date(d: date) -> str:
    return d.strftime("%d %b %Y")


def _fmt_dt(dt: datetime) -> str:
    return dt.strftime("%d %b %Y %H:%M")


def _parse_user_date(raw: str) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _format_count_preview(items: Sequence[str], limit: int = 3) -> str:
    if not items:
        return "0"
    preview = ", ".join(items[:limit])
    suffix = "…" if len(items) > limit else ""
    return f"{len(items)} ({preview}{suffix})"


def _as_date(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def _overlap_bounds(
    requested_from: datetime,
    requested_to: datetime,
    supported_from: datetime | None,
    supported_to: datetime | None,
) -> tuple[datetime, datetime] | None:
    """Intersection of the user's request and the proven broker support window."""
    if supported_from is None or supported_to is None:
        return None
    start = max(requested_from, supported_from)
    end = min(requested_to, supported_to)
    return (start, end) if start <= end else None


def _missing_segments(
    start: datetime,
    end: datetime,
    earliest: datetime | None,
    latest: datetime | None,
    listing_verified: bool,
) -> list[tuple[datetime, datetime]]:
    """Missing sub-ranges inside ``start..end`` using the engine's own tolerances."""
    if start > end:
        return []
    if earliest is None or latest is None:
        return [(start, end)]
    if latest < start or earliest > end:
        return [(start, end)]
    segments: list[tuple[datetime, datetime]] = []
    if earliest > start:
        head_days = _trading_days_inclusive(start, earliest)
        if head_days > engine_module.HEAD_TOLERANCE_TRADING_DAYS and not listing_verified:
            segments.append((start, min(end, earliest - timedelta(minutes=1))))
    if latest < end:
        tail_start = max(start, latest + timedelta(minutes=1))
        # Trading-day truth: weekends/holidays cost nothing, but a real
        # missing session is never hidden by a calendar-day tolerance.
        if tail_start <= end and engine_module.missing_tail_trading_days(latest, end) > 0:
            segments.append((tail_start, end))
    return [(a, b) for a, b in segments if a <= b]


def _weekdays_inclusive(first: date, last: date) -> int:
    """Weekday count for an inclusive date span in O(1)."""
    days = (last - first).days + 1
    weeks, rem = divmod(days, 7)
    count = weeks * 5
    start_wd = first.weekday()
    for i in range(rem):
        if (start_wd + i) % 7 < 5:
            count += 1
    return count


def _trading_days_inclusive(start: datetime, end: datetime) -> int:
    """NSE trading days in an inclusive span without per-day strftime work.

    ``count_trading_days`` walks the calendar one day at a time and formats a
    string per day; that cost dominated coverage checks over multi-year ranges.
    """
    if end < start:
        return 0
    first, last = start.date(), end.date()
    count = _weekdays_inclusive(first, last)
    for raw in engine_module.NSE_HOLIDAYS:
        try:
            holiday = date.fromisoformat(raw)
        except ValueError:
            continue
        if first <= holiday <= last and holiday.weekday() < 5:
            count -= 1
    # Excluded sessions are neither missing nor saved: never count them.
    for excluded_day in candle_policy.EXCLUDED_SESSIONS:
        if first <= excluded_day <= last and excluded_day.weekday() < 5:
            count -= 1
    return max(0, count)


def _format_unavailable_ranges(items: Sequence[dict[str, Any]]) -> str:
    spans: set[tuple[date, date]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _parse_user_date(str(item.get("from_date") or ""))
        end = _parse_user_date(str(item.get("to_date") or ""))
        if start is not None and end is not None and start <= end:
            spans.add((start, end))
    if not spans:
        return "None"
    parts = [f"{_fmt_date(start)} → {_fmt_date(end)}" for start, end in sorted(spans)[:3]]
    if len(spans) > 3:
        parts.append("…")
    return "; ".join(parts)


def _fmt_range(start: datetime, end: datetime) -> str:
    return f"{_fmt_date(_as_date(start))} → {_fmt_date(_as_date(end))}"


def _intersect_segments(
    segments: Sequence[tuple[datetime, datetime]],
    window: tuple[datetime, datetime],
) -> list[tuple[datetime, datetime]]:
    start, end = window
    out: list[tuple[datetime, datetime]] = []
    for seg_start, seg_end in segments:
        lo = max(seg_start, start)
        hi = min(seg_end, end)
        if lo <= hi:
            out.append((lo, hi))
    return out


def _subtract_segments(
    segments: Sequence[tuple[datetime, datetime]],
    window: tuple[datetime, datetime],
) -> list[tuple[datetime, datetime]]:
    """Parts of ``segments`` outside ``window`` (one-second boundary safe)."""
    start, end = window
    out: list[tuple[datetime, datetime]] = []
    for seg_start, seg_end in segments:
        if seg_end < start or seg_start > end:
            out.append((seg_start, seg_end))
            continue
        if seg_start < start:
            out.append((seg_start, min(seg_end, start - timedelta(seconds=1))))
        if seg_end > end:
            out.append((max(seg_start, end + timedelta(seconds=1)), seg_end))
    return [(a, b) for a, b in out if a <= b]


def _ordered_unique_symbols(raw: Sequence[Any]) -> list[str]:
    """Preserve explicit list order while trimming whitespace and deduplicating."""
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        sym = str(item or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def _classify_error_category(reason: str, message: str = "") -> str:
    """Map engine failure reasons into canonical user-facing categories."""
    r = str(reason or "").strip().lower()
    m = str(message or "").strip().lower()
    if r == "aborted" or "cancel" in r or "cancelled" in m:
        return "Cancelled"
    if r == "token_expired" or "auth" in r or "token" in m or "401" in m or "403" in m:
        return "Authentication error"
    if r in ("rate_limited", "rate_limit") or "429" in m or "rate limit" in m:
        return "Rate limit exceeded"
    if r == "network_timeout" or "timeout" in r or "timeout" in m or "timed out" in m:
        return "Network timeout"
    if r == "unsupported_symbol" or "symbol resolution" in m or "unsupported symbol" in m:
        return "Unsupported symbol"
    if (
        r in ("invalid_date_range", "validation_error")
        or "http 422" in m
        or "invalid input" in m
        or "invalid date" in m
    ):
        return "Invalid date range"
    return "Market/broker error"


def _format_classified_error(
    reason: str,
    message: str,
    *,
    symbol: str = "",
    from_date: str = "",
    to_date: str = "",
) -> str:
    """Format a concise English error line naming category, symbol, and range."""
    category = _classify_error_category(reason, message)
    clean_msg = str(message or "").strip() or category
    sym = str(symbol or "").strip().upper()
    if sym and (from_date or to_date):
        target = f"{sym} ({from_date or '?'} → {to_date or '?'})"
        return f"{category}: {target} — {clean_msg}"
    if sym:
        return f"{category}: {sym} — {clean_msg}"
    return f"{category}: {clean_msg}"


def _simple_error_message(
    reason: str,
    message: str = "",
    *,
    symbol: str = "",
    from_date: str = "",
    to_date: str = "",
) -> str:
    """Short user-friendly error message without technical HTTP noise."""
    category = _classify_error_category(reason, message)
    sym = str(symbol or "").strip().upper()
    hints = {
        "Authentication error": "Reconnect broker in SYSTEM",
        "Rate limit exceeded": "Broker rate limit reached",
        "Network timeout": "Broker request timed out",
        "Invalid date range": "Requested date range rejected by broker",
        "Unsupported symbol": "Symbol not available on active broker",
        "Cancelled": "Download cancelled by user",
        "Market/broker error": "Broker returned an error for this request",
    }
    hint = hints.get(category, category)
    if sym and (from_date or to_date):
        return f"{category} ({sym}: {from_date or '?'} → {to_date or '?'}) — {hint}"
    if sym:
        return f"{category} ({sym}) — {hint}"
    return f"{category} — {hint}"


_ENGINE_LOG_TAGS = frozenset(
    {
        "HISTDL",
        "FETCH",
        "QUEUE",
        "SCANNER",
        "SWEEP",
        "CLEANUP",
        "CANDLEDB",
        "AUTH",
        "MIGRATION",
        "1M",
        "3M",
        "5M",
        "10M",
        "15M",
        "30M",
        "1H",
        "1D",
    }
)


class _LogCapture(logging.Handler):
    """Forward the engine's own log lines; no engine logging is rewritten."""

    def __init__(self, sink: Callable[[str], None]) -> None:
        super().__init__(level=logging.INFO)
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self._sink(record.getMessage())


class HistoricalDownloadService:
    def __init__(
        self,
        data_dir: str,
        broker_manager: Any,
        *,
        universe_service: DownloadUniverseService | None = None,
    ) -> None:
        self._data_dir = str(data_dir)
        self._broker_manager = broker_manager
        self._lock = threading.RLock()
        # The authoritative NSE instrument master is the ONLY symbol source.
        # Candle DBs are a separate coverage fact, never the download universe.
        self._universe_service = universe_service or DownloadUniverseService(data_dir)
        self._universe: list[str] = []
        saved_sel = load_collector_selection(data_dir)
        self._selected: list[str] = list(saved_sel.symbols) if saved_sel is not None else []
        self._has_persisted_selection = saved_sel is not None
        self._watchlists: dict[str, list[str]] = {}
        self._watchlist_order: list[str] = ["All Symbols"]
        self._watchlist_kinds: dict[str, str] = {}
        self._watchlist_name = "All Symbols"
        self._watchlist_synced = False
        self._universe_source = ""
        self._universe_error = ""
        self._coverage_cache: dict[str, tuple[int, int, tuple[int, str, str, bool] | None]] = {}
        # Range-scoped row statistics, keyed by (symbol, mtime, size, window).
        # The whole-DB cache above cannot answer "how many candles for THIS
        # selection and date range" — that mismatch is what showed unrelated
        # database-wide rows as if they belonged to the chosen range.
        self._range_cache: dict[tuple[str, int, int, str], tuple[int, str, str] | None] = {}
        self._range_cov_cache: dict[
            tuple[str, int, int, str], candle_store.RangeCoverage | None
        ] = {}
        # (monotonic timestamp, symbols with a candle DB) for the data folder.
        self._candle_symbols_cache: tuple[float, set[str]] | None = None
        # Coverage is expensive (one SQLite read per selected symbol). The
        # snapshot poll reuses the last projection until its inputs change,
        # and selection/date edits schedule one debounced background refresh
        # instead of blocking the backend command loop.
        self._coverage_key: tuple[Any, ...] | None = None
        self._coverage_seq = 0
        self._coverage_timer: threading.Timer | None = None
        self._coverage_scanning = False
        # Continuity protection: an intervening gap between verified saved data
        # and the requested start must be approved explicitly before download.
        self._continuity: dict[str, Any] | None = None
        self._continuity_approved_for = -1
        self._run_from_date: date | None = None
        self._last_coverage: dict[str, Any] | None = None
        self._coverage_verified = False
        self._verification_note = ""
        self._verified_present: set[str] = set()
        self._verified_missing: set[str] = set()
        self._broker_probe_pending = False
        self._interval_items: list[str] = [candle_store.BASE_STORE_INTERVAL]
        self._interval = candle_store.BASE_STORE_INTERVAL
        today_d = datetime.now().date()
        self._from_date: date = today_d - timedelta(days=_QUICK_DAYS["MAX"])
        self._to_date: date = today_d
        self._from_display = _fmt_date(self._from_date)
        self._to_display = _fmt_date(self._to_date)
        self._date_error = ""
        self._coverage_required = False
        # Monotonic request generation: bumped on every date/interval/selection
        # change so a late asynchronous coverage/broker answer can be discarded
        # instead of replacing the current selection's state.
        self._selection_generation = 0
        self._capability_cache: dict[tuple[str, str], broker_adapter.BrokerHistoryCapability] = {}
        self._last_capability: tuple[str, str, broker_adapter.BrokerHistoryCapability] | None = None
        self._partial_broker_limit = False
        self._unavailable_ranges_run: list[dict[str, Any]] = []
        self._unavailable_symbols: set[str] = set()
        self._incomplete_symbols: dict[str, dict[str, Any]] = {}
        self._busy = False
        self._chunks = 0
        self._log: deque[str] = deque(maxlen=200)
        self._status: dict[str, Any] = self._empty_status()
        # SYSTEM UI is the ONLY broker authority. No selector state is kept here.
        self._broker_id = ""
        self._broker_is_remote = False
        self._broker_block = ""
        self._broker_aborted = False
        self._last_error = ""
        self._simple_error = ""
        self._rate_limit_status = "Normal"
        self._market_open_msg = ""
        self._all_complete = False
        self._committed_rows = 0
        self._last_broker_requests = 0
        self._run_state = "IDLE"
        self._phase_label = "IDLE"
        self._cancel_acknowledged = False
        self._last_activity_mono = 0.0
        self._last_activity_at = ""
        self._current_chunk_num = 0
        self._current_chunk_total = 0
        self._current_date_range = ""
        self._overall_pct = 0.0
        self._chunk_pct = 0.0
        self._speed_text = "—"
        self._run_symbols: list[str] = []
        self._completed_symbols: set[str] = set()
        self._failed_symbols: list[str] = []
        self._failed_symbol_errors: dict[str, str] = {}
        self._remaining_symbols: list[str] = []
        self._symbol_states: dict[str, dict[str, str]] = {}
        self._symbol_new_rows: dict[str, int] = {}
        self._has_structured_events = False
        self._text_chunk_rows: dict[tuple[str, str], int] = {}
        self._known_symbols: set[str] = set()
        self._run_started_monotonic = 0.0
        self._engine_print_original: Any = None
        self._engine_print_had_attr = False
        self._monitor_stop = threading.Event()
        self._cancel = threading.Event()
        self._engine: Any = None
        self._thread: threading.Thread | None = None
        self._progress: Callable[[dict[str, Any]], None] | None = None
        self._capture: _LogCapture | None = None

    # ── setup ────────────────────────────────────────────────────────────────

    def set_progress_emitter(self, emitter: Callable[[dict[str, Any]], None] | None) -> None:
        self._progress = emitter

    def sync_watchlists(
        self,
        active_watchlist: str | None,
        entries: Sequence[dict[str, Any]],
        *,
        preserve_custom: bool = True,
    ) -> list[str]:
        """Synchronize MARKET watchlists into the Download panel without mixing lists."""
        with self._lock:
            new_map: dict[str, list[str]] = {}
            new_order: list[str] = []
            new_kinds: dict[str, str] = {}
            if preserve_custom:
                for name in self._watchlist_order:
                    if self._watchlist_kinds.get(name) == "custom" and name in self._watchlists:
                        new_map[name] = list(self._watchlists[name])
                        new_order.append(name)
                        new_kinds[name] = "custom"
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                kind = str(entry.get("kind") or "custom").strip().lower()
                syms = _ordered_unique_symbols(entry.get("symbols") or ())
                if name in new_map and kind != "custom" and not new_map[name]:
                    # Never let an empty custom stub shadow a strategy watchlist.
                    new_map[name] = syms
                    new_kinds[name] = kind
                elif (
                    name in new_map
                    and preserve_custom
                    and kind != "custom"
                    and new_kinds.get(name) == "custom"
                ):
                    # Existing non-empty custom list keeps precedence unless overridden explicitly.
                    if not new_map[name]:
                        new_map[name] = syms
                        new_kinds[name] = kind
                else:
                    new_map[name] = syms
                    new_kinds[name] = kind
                    if name not in new_order:
                        new_order.append(name)
            if "All Symbols" in new_order:
                new_order = ["All Symbols", *[n for n in new_order if n != "All Symbols"]]
            elif new_order:
                pass
            if not new_map:
                return list(self._universe)
            self._watchlists = new_map
            self._watchlist_order = new_order
            self._watchlist_kinds = new_kinds
            was_synced = self._watchlist_synced
            self._watchlist_synced = True
            self._universe_source = "market-watchlist"
            self._universe_error = ""

            requested = str(active_watchlist or "").strip()
            if requested and requested in new_map:
                target_name = requested
            elif self._watchlist_name in new_map:
                target_name = self._watchlist_name
            elif "All Symbols" in new_map:
                target_name = "All Symbols"
            else:
                target_name = new_order[0]
            self._apply_active_watchlist_locked(
                target_name,
                keep_selection=self._busy or (not was_synced and self._has_persisted_selection),
            )
            return list(self._universe)

    def _persist_collector_selection_locked(self) -> None:
        self._has_persisted_selection = True
        try:
            save_collector_selection(
                self._data_dir,
                self._selected,
                source=f"download-ui:{self._watchlist_name}",
            )
        except OSError as exc:
            self._note(f"Collector selection save skipped: {exc}")

    def _apply_active_watchlist_locked(self, name: str, *, keep_selection: bool = False) -> None:
        switched = name != self._watchlist_name
        self._watchlist_name = name
        syms = list(self._watchlists.get(name, ()))
        if keep_selection:
            self._universe = syms
            return
        self._universe = syms
        if switched:
            self._selected = []
            self._remaining_symbols = []
            self._reset_idle_run_state_locked()
        else:
            allowed = set(syms)
            self._selected = [s for s in self._selected if s in allowed]
            self._remaining_symbols = [s for s in self._remaining_symbols if s in allowed]
            self._sync_idle_symbol_states_locked()
        self._coverage_cache.clear()

    def _reset_idle_run_state_locked(self) -> None:
        """Return to a clean IDLE state when switching lists/selections/dates while inactive."""
        if self._busy:
            return
        self._run_state = "IDLE"
        self._phase_label = "IDLE"
        self._cancel_acknowledged = False
        self._all_complete = False
        self._partial_broker_limit = False
        self._unavailable_ranges_run = []
        self._unavailable_symbols = set()
        self._committed_rows = 0
        self._last_broker_requests = 0
        self._run_symbols = []
        self._completed_symbols = set()
        self._failed_symbols = []
        self._failed_symbol_errors = {}
        self._last_error = ""
        self._simple_error = ""
        self._overall_pct = 0.0
        self._chunk_pct = 0.0
        self._current_chunk_num = 0
        self._current_chunk_total = 0
        self._current_date_range = ""
        self._speed_text = "â€”"
        self._coverage_verified = False
        self._verification_note = ""
        self._verified_present = set()
        self._verified_missing = set()
        self._symbol_new_rows = {}
        self._status = self._empty_status()
        self._sync_idle_symbol_states_locked()

    def _requested_bounds(self) -> tuple[datetime, datetime]:
        start_date = self._run_from_date or self._from_date
        start_dt = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        end_dt = datetime(self._to_date.year, self._to_date.month, self._to_date.day, 23, 59, 59)
        return start_dt, end_dt

    def _apply_date_change_locked(self, new_from: date, new_to: date) -> None:
        """Update authoritative user dates and clear all stale coverage/plan/progress state."""
        self._from_date = new_from
        self._to_date = new_to
        self._from_display = _fmt_date(new_from)
        self._to_display = _fmt_date(new_to)
        self._coverage_cache.clear()
        self._capability_cache.clear()
        self._last_capability = None
        self._last_coverage = None
        self._coverage_key = None
        self._range_cache.clear()
        self._unavailable_symbols.clear()
        self._unavailable_ranges_run = []
        self._remaining_symbols = []
        self._coverage_required = True
        self._selection_generation += 1
        self._continuity_approved_for = -1
        self._run_from_date = None
        self._reset_idle_run_state_locked()
        if new_from > new_to:
            self._date_error = "From date must be on or before To date."
        else:
            self._date_error = ""
        self._status["progress_note"] = (
            self._date_error or "Date range changed. Coverage refreshes automatically on Download."
        )
        self._note(
            f"Requested period updated to {self._from_display} → {self._to_display}. "
            "Coverage will refresh automatically on Download."
        )

    def _sync_idle_symbol_states_locked(self) -> None:
        if self._busy or self._run_state != "IDLE":
            return
        self._symbol_states = {
            sym: {
                "symbol": sym,
                "status": "Pending",
                "rows": "0",
                "progress": "0%",
                "last_message": "Ready",
            }
            for sym in self._selected
        }

    def _mark_activity(self) -> None:
        self._last_activity_mono = time.monotonic()
        self._last_activity_at = datetime.now().strftime("%H:%M:%S IST")

    def _schedule_coverage(self, delay: float = 0.12, *, probe: bool = True) -> None:
        """Debounce a background coverage refresh (never blocks the command loop)."""
        with self._lock:
            self._coverage_seq += 1
            seq = self._coverage_seq
            self._coverage_scanning = True
            if self._coverage_timer is not None:
                self._coverage_timer.cancel()
            timer = threading.Timer(delay, self._run_scheduled_coverage, args=(seq, probe))
            timer.daemon = True
            self._coverage_timer = timer
            timer.start()

    def _run_scheduled_coverage(self, seq: int, probe: bool = True) -> None:
        with self._lock:
            if seq != self._coverage_seq or self._busy:
                if seq == self._coverage_seq:
                    self._coverage_scanning = False
                return
            # A late refresh must never repaint a terminal run (failed,
            # partial, completed, cancelled) or a pending continuity proposal.
            if self._run_state != "IDLE":
                self._coverage_scanning = False
                return
            if not self._selected:
                self._coverage_scanning = False
                return
            gen = self._selection_generation
            probe_symbol = self._selected[0]
        try:
            # Never hold self._lock across broker status checks or multi-year
            # SQLite scans — otherwise UI snapshots and clicks freeze.
            self.refresh_broker_state()
            cap = self._resolve_capability(allow_network_probe=False, probe_symbol=probe_symbol)
            cov = self._collect_selection_coverage(cap=cap)
        except Exception as exc:  # coverage must never kill the worker
            with self._lock:
                if seq == self._coverage_seq:
                    self._coverage_scanning = False
                self._note(f"Coverage refresh failed: {exc}")
            return
        with self._lock:
            if seq == self._coverage_seq:
                self._coverage_scanning = False
            if (
                seq != self._coverage_seq
                or gen != self._selection_generation
                or self._busy
                or self._run_state != "IDLE"
                or not self._selected
            ):
                return
            try:
                self._project_coverage_locked(cap, probe=probe, cov=cov)
                if (
                    probe
                    and not bool(getattr(cap, "proven", False))
                    and not self._broker_probe_pending
                ):
                    self._broker_probe_pending = True
                    thread = threading.Thread(
                        target=self._probe_coverage_capability,
                        args=(probe_symbol, self._selection_generation),
                        name="historical-download-coverage-probe",
                        daemon=True,
                    )
                    thread.start()
            except Exception as exc:  # coverage must never kill the worker
                self._note(f"Coverage refresh failed: {exc}")

    def refresh_universe(self, symbols: list[str]) -> list[str]:
        """Adopt an explicit universe list, pruning only stale choices."""
        universe = sorted({str(item).strip().upper() for item in symbols if str(item).strip()})
        with self._lock:
            if universe != self._universe:
                allowed = set(universe)
                self._universe = universe
                self._candle_symbols_cache = None
                self._selected = [symbol for symbol in self._selected if symbol in allowed]
                self._remaining_symbols = [
                    symbol for symbol in self._remaining_symbols if symbol in allowed
                ]
        return universe

    def refresh_universe_from_catalog(self) -> list[str]:
        """Re-read the NSE instrument master only when no MARKET watchlist is active."""
        with self._lock:
            # A running download owns the selection; re-reading the catalog on
            # every 400 ms poll only adds work without changing the universe.
            if self._watchlist_synced or self._busy:
                return list(self._universe)
        snap = self._universe_service.snapshot()
        with self._lock:
            if self._watchlist_synced or self._busy:
                return list(self._universe)
            self._universe_source = snap.source
            self._universe_error = snap.error
            if not snap.symbols:
                return list(self._universe)
        return self.refresh_universe(list(snap.symbols))

    def _candle_symbols(self) -> set[str]:
        """Which eligible symbols already have a candle DB (coverage only).

        Legacy EC2 DBs exist as both ``SYM.db`` and ``NSESYM.db``; both map to
        the same authoritative symbol so duplicates can never inflate counts.
        The directory listing is cached briefly: the 400 ms snapshot poll must
        not re-glob a multi-thousand-file data folder on every tick, and the
        cache is dropped whenever coverage is invalidated (download finished).
        """
        now = time.monotonic()
        cached = self._candle_symbols_cache
        if cached is not None and now - cached[0] < 2.0:
            return set(cached[1])
        allowed = set(self._universe)
        found: set[str] = set()
        try:
            paths = list(Path(self._data_dir).glob("*.db"))
        except OSError:
            return found
        for path in paths:
            name = path.stem.upper()
            candidates = [name]
            if name.startswith("NSE:"):
                candidates.append(name[4:])
            elif name.startswith("NSE") and len(name) > 3:
                candidates.append(name[3:])
            if name.endswith("-EQ"):
                candidates.append(name[:-3])
            for candidate in candidates:
                if candidate in allowed:
                    found.add(candidate)
                    break
        self._candle_symbols_cache = (now, found)
        return found

    def _connected_broker(self, *, allow_remote: bool = True) -> str:
        """Resolve the authoritative SYSTEM broker (local first, then EC2 proxy)."""
        local_err: RuntimeError | None = None
        manager = self._broker_manager
        if manager is None:
            local_err = RuntimeError("Connect broker in SYSTEM")
        else:
            try:
                snapshot = manager.snapshot() or {}
                broker_id = str(snapshot.get("active_broker") or "").strip()
                if not broker_id or broker_id == "paper":
                    raise RuntimeError("Connect broker in SYSTEM")
                if not manager.is_connected(broker_id):
                    raise RuntimeError(f"Connect broker in SYSTEM — {broker_id} is disconnected")
                get_session = getattr(manager, "get_session_snapshot", None)
                if not callable(get_session):
                    raise RuntimeError(
                        f"Broker {broker_id} is selected but not authenticated in SYSTEM"
                    )
                raw_session = get_session(broker_id) or {}
                session = raw_session if isinstance(raw_session, dict) else {}
                state = str(session.get("state") or "").strip()
                auth_valid = session.get("auth_valid")
                # ``auth_valid`` is the unified session's authority (DEGRADED keeps it
                # true: REST history still works while a websocket leg recovers).
                if auth_valid is False or (
                    auth_valid is None and state and state not in ("CONNECTED", "DEGRADED")
                ):
                    raise RuntimeError(
                        f"Broker {broker_id} is selected but not authenticated in SYSTEM"
                    )
                self._broker_is_remote = False
                return broker_id
            except RuntimeError as exc:
                local_err = exc
            except Exception:
                local_err = RuntimeError("Connect broker in SYSTEM — broker state unavailable")

        remote_id, remote_err = broker_adapter.remote_broker_status(allow_network=allow_remote)
        if remote_id:
            self._broker_is_remote = True
            return remote_id
        if not allow_remote:
            if self._broker_is_remote and self._broker_id:
                return self._broker_id
            if local_err is not None:
                raise local_err
            raise RuntimeError("Connect broker in SYSTEM")
        self._broker_is_remote = False
        if remote_err:
            raise RuntimeError(remote_err)
        assert local_err is not None
        raise local_err

    def refresh_broker_state(self, *, allow_remote: bool = True) -> str:
        """Re-read SYSTEM on every snapshot so a switch/disconnect is visible."""
        try:
            broker_id = self._connected_broker(allow_remote=allow_remote)
        except RuntimeError as exc:
            with self._lock:
                if not allow_remote and self._broker_is_remote and self._broker_id:
                    return self._broker_id
                self._broker_id = ""
                self._broker_block = str(exc)
            return ""
        with self._lock:
            self._broker_id = broker_id
            self._broker_block = ""
        return broker_id

    def _watch_broker(self, broker_id: str) -> None:
        """Abort ONLY on a sustained, authoritative SYSTEM broker loss or switch.

        A desktop reconnect or an unrelated SYSTEM snapshot refresh must not
        cancel a healthy download. This watcher uses the manager's read-only
        state (no session-refresh side effects) and requires three consecutive
        unhealthy checks before touching the engine's own abort flag.
        """
        misses = 0
        last_reason = "SYSTEM broker changed or disconnected - download stopped"
        expected_broker = broker_id.strip().lower()
        while not self._monitor_stop.wait(1.0):
            healthy = False
            reason = "SYSTEM broker changed or disconnected - download stopped"
            try:
                if self._broker_is_remote:
                    remote_id, remote_err = broker_adapter.remote_broker_status(max_age_s=2.0)
                    if remote_id == expected_broker:
                        healthy = True
                    elif remote_id:
                        reason = (
                            f"SYSTEM broker changed or disconnected "
                            f"(active broker switched from {broker_id} to {remote_id})"
                        )
                    elif remote_err:
                        reason = remote_err
                elif self._broker_manager is not None:
                    manager = self._broker_manager
                    snap = manager.snapshot() or {}
                    active = str(snap.get("active_broker") or "").strip().lower()
                    if active != expected_broker:
                        reason = (
                            f"SYSTEM broker changed or disconnected "
                            f"(active broker switched from {broker_id} to {active or 'none'})"
                        )
                    elif manager.is_connected(broker_id):
                        get_sess = getattr(manager, "get_session_snapshot", None)
                        sess = get_sess(broker_id) if callable(get_sess) else None
                        if isinstance(sess, dict) and sess.get("auth_valid") is False:
                            reason = (
                                "SYSTEM broker changed or disconnected "
                                f"({broker_id} authentication expired)"
                            )
                        else:
                            state = manager.state(broker_id) or {}
                            status = state.get("status")
                            text = getattr(status, "value", str(status or ""))
                            healthy = text in (
                                "CONNECTED",
                                "LIVE_READY",
                                "MARKET_DATA_NOT_READY",
                                "EXECUTION_NOT_READY",
                            )
            except Exception:  # noqa: BLE001 - fail closed, but only after repeats
                healthy = False
            if healthy:
                misses = 0
                continue
            misses += 1
            last_reason = reason
            if misses < 3:
                continue
            with self._lock:
                self._broker_aborted = True
                self._broker_block = last_reason
                if self._engine is not None:
                    self._engine._abort = True
            self._note(f"{last_reason} - download stopping safely.")
            return

    # ── engine driver ────────────────────────────────────────────────────────

    def _write_symbols_csv(self, symbols: Sequence[str] | None = None) -> None:
        candle_store.validate_base_write_interval(self._interval)
        path = engine_module.SYMBOLS_CSV
        target_symbols = list(symbols if symbols is not None else self._selected)
        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["trading_symbol", "interval"])
            writer.writeheader()
            for symbol in target_symbols:
                writer.writerow(
                    {
                        "trading_symbol": symbol,
                        "interval": _DISPLAY_TO_KITE[candle_store.BASE_STORE_INTERVAL],
                    }
                )

    def _active_broker_hint(self) -> str:
        """Best-known connected broker id without failing on offline state."""
        if self._broker_id:
            return self._broker_id
        manager = self._broker_manager
        if manager is not None:
            try:
                snap = manager.snapshot() or {}
                bid = str(snap.get("active_broker") or "").strip().lower()
                if bid and bid != "paper":
                    return bid
            except Exception:
                pass
        return ""

    def _note(self, line: str) -> None:
        with self._lock:
            self._log.append(line)
        if self._progress is not None:
            self._progress({"kind": "log", "line": line})

    def retry_failed(self) -> dict[str, Any]:
        """Re-run download ONLY for failed symbols, never restarting completed ones."""
        with self._lock:
            if self._busy:
                return {"ok": False, "reason": "A download is already running."}
            candidates = list(self._failed_symbols)
            if not candidates:
                return {"ok": False, "reason": "No failed symbols to retry."}
            prior_completed = set(self._completed_symbols)
        return self.start(
            symbols_override=candidates,
            preserve_completed=prior_completed,
        )

    def retry_remaining(self) -> dict[str, Any]:
        """Compatibility alias: retry failed/incomplete symbols without duplicating work."""
        with self._lock:
            if self._failed_symbols:
                candidates = list(self._failed_symbols)
            elif self._remaining_symbols:
                candidates = list(self._remaining_symbols)
            else:
                candidates = self._incomplete_symbols_for(self._selected)
            if not candidates:
                if self._selected:
                    return {
                        "ok": False,
                        "reason": "All selected stocks are already complete in local DB.",
                    }
                return {"ok": False, "reason": "No failed or remaining symbols to retry."}
            prior_completed = set(self._completed_symbols)
        return self.start(
            symbols_override=candidates,
            preserve_completed=prior_completed,
        )

    def _incomplete_symbols_for(self, symbols: Sequence[str]) -> list[str]:
        """Filter symbols down to those with missing closed 15m slots in requested range."""
        target_dt, today_end = self._requested_bounds()
        now_ist = engine_module.ist_now().replace(tzinfo=None)
        incomplete: list[str] = []
        for sym in symbols:
            path = self._verified_db_path(sym)
            if not path or not os.path.isfile(path):
                cov = candle_store.inspect_range_coverage(
                    Path(self._data_dir) / f"{sym}.db",
                    target_dt,
                    today_end,
                    now_ist=now_ist,
                )
                if cov.missing_ranges:
                    incomplete.append(sym)
                continue
            cov = self._range_coverage(sym, path, target_dt, today_end)
            if cov is None or cov.missing_ranges:
                incomplete.append(sym)
        return incomplete

    def _verified_saved_through(self, path: str, latest: datetime) -> datetime | None:
        """Latest candle that belongs to a plausibly complete session.

        MIN/MAX alone is not continuity evidence: a single stray candle would
        claim a whole session is saved. The last stored session must contain a
        reasonable share of the interval's expected bars.
        """
        session = latest.date().isoformat()
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            raw = conn.execute(
                "SELECT COUNT(*) FROM ohlcv WHERE candle_time >= ? AND candle_time <= ?",
                (f"{session} 00:00:00", f"{session} 23:59:59"),
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            if conn is not None:
                conn.close()
        count = int((raw or (0,))[0] or 0)
        if count <= 0:
            return None
        expected = _SESSION_BARS.get(self._interval)
        if expected is not None and count < max(2, expected // 2):
            return None
        return latest

    def _continuity_proposal(self, symbols: Sequence[str]) -> dict[str, Any] | None:
        """Pause when requested dates start after a verified saved-through point.

        The intervening eligible period is missing: downloading the later
        period would leave a silent hole. Only an explicit approval expands the
        request; otherwise the user edits the dates or cancels.
        """
        requested_from, requested_to = self._requested_bounds()
        rows: list[str] = []
        proposed_starts: list[datetime] = []
        saved_values: list[datetime] = []
        blocked: list[str] = []
        for sym in symbols:
            path = self._verified_db_path(sym)
            if not path or not os.path.isfile(path):
                continue
            stats = self._coverage_of(sym, path)
            if stats is None or stats[0] <= 0:
                continue
            latest = engine_module.parse_dt(stats[2])
            if latest is None:
                continue
            saved = self._verified_saved_through(path, latest)
            if saved is None:
                blocked.append(sym)
                rows.append(f"{sym}: last stored session is incomplete — continuity unverified")
                continue
            if saved.date() >= self._from_date:
                continue
            gap_start = datetime.combine(saved.date() + timedelta(days=1), datetime.min.time())
            gap_trading_days = _trading_days_inclusive(gap_start, requested_from)
            if gap_trading_days <= 0:
                continue
            proposed_starts.append(gap_start)
            saved_values.append(saved)
            rows.append(
                f"{sym}: saved through {saved:%d %b %Y %H:%M} · missing "
                f"{_fmt_date(gap_start.date())} → "
                f"{_fmt_date((requested_from - timedelta(minutes=1)).date())}"
            )
        if not proposed_starts:
            return None
        proposed_from = min(proposed_starts)
        saved_through = min(saved_values)
        gap_to = requested_from - timedelta(minutes=1)
        summary = (
            f"Requested {_fmt_range(requested_from, requested_to)}. "
            f"Saved through {_fmt_date(saved_through.date())}. "
            f"Missing {_fmt_date(proposed_from.date())} → {_fmt_date(gap_to.date())}. "
            f"Proposed download {_fmt_range(proposed_from, requested_to)}."
        )
        if blocked:
            summary += f" {len(blocked)} stock(s) blocked: continuity unverified."
        return {
            "generation": self._selection_generation,
            "requested_from": requested_from.date().isoformat(),
            "requested_to": requested_to.date().isoformat(),
            "saved_through": saved_through.isoformat(),
            "proposed_from": proposed_from.date().isoformat(),
            "blocked": blocked,
            "summary": summary,
            "details": rows,
        }

    def include_missing(self) -> dict[str, Any]:
        """Explicitly authorize the expanded continuity period, then start."""
        with self._lock:
            proposal = self._continuity
            if proposal is None or proposal.get("generation") != self._selection_generation:
                return {
                    "ok": False,
                    "reason": "The continuity proposal is stale. Click Download again.",
                }
            if self._busy:
                return {"ok": False, "reason": "A download is already running."}
            self._continuity_approved_for = self._selection_generation
            self._run_from_date = date.fromisoformat(str(proposal["proposed_from"]))
        return self.start()

    def discard_continuity(self) -> dict[str, Any]:
        """Drop the proposal and return to the idle requested-period state."""
        with self._lock:
            had = self._continuity is not None
            self._continuity = None
            self._continuity_approved_for = -1
            self._run_from_date = None
            self._reset_idle_run_state_locked()
            if had:
                self._note("Continuity proposal discarded. Adjust the dates or download again.")
        return {"ok": True}

    def _resolve_capability(
        self,
        *,
        allow_network_probe: bool,
        probe_symbol: str = "RELIANCE",
    ) -> broker_adapter.BrokerHistoryCapability | None:
        """Return dynamic per-interval broker capability (without guessing 2017-07-03)."""
        bid = self._active_broker_hint()
        if not bid:
            return None
        key = (bid, self._interval)
        session_snap = None
        if self._broker_manager is not None and hasattr(
            self._broker_manager, "get_session_snapshot"
        ):
            try:
                session_snap = self._broker_manager.get_session_snapshot(bid)
            except Exception:
                session_snap = None

        cached = self._capability_cache.get(key)
        req_from, req_to = self._requested_bounds()
        if cached is not None and cached.proven and not allow_network_probe:
            # supported_to is "at least this date exists", measured at probe
            # time. A cached upper bound from an older day must never clip a
            # newer request (that silently turned a real tail gap into "no
            # downloadable range" / zero broker requests).
            today = engine_module.ist_now().date()
            if cached.supported_to is None or cached.supported_to.date() >= today:
                return cached
            self._capability_cache.pop(key, None)
            if self._last_capability and self._last_capability[:2] == key:
                self._last_capability = None

        if not allow_network_probe:
            if self._last_capability and self._last_capability[:2] == key:
                last = self._last_capability[2]
                today = engine_module.ist_now().date()
                if last.supported_to is None or last.supported_to.date() >= today:
                    return last
                self._last_capability = None
            cap = broker_adapter.resolve_broker_history_capability(
                None,
                bid,
                self._interval,
                session_snapshot=session_snap,
                adapter=None,
                requested_from=req_from,
                requested_to=req_to,
                probe_symbol=probe_symbol,
                allow_network_probe=False,
            )
            self._last_capability = (bid, self._interval, cap)
            if cap.proven:
                self._capability_cache[key] = cap
            return cap

        cap = broker_adapter.resolve_broker_history_capability(
            self._broker_manager,
            bid,
            self._interval,
            session_snapshot=session_snap,
            requested_from=req_from,
            requested_to=req_to,
            probe_symbol=probe_symbol,
        )
        self._last_capability = (bid, self._interval, cap)
        if cap.proven:
            self._capability_cache[key] = cap
        return cap

    def start(
        self,
        *,
        symbols_override: Sequence[str] | None = None,
        preserve_completed: set[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._busy:
                return {"ok": False, "reason": "A download is already running."}
            if self._date_error:
                return {"ok": False, "reason": self._date_error}
            run_symbols = list(symbols_override if symbols_override is not None else self._selected)
            if not run_symbols:
                return {"ok": False, "reason": "Select at least one stock first."}
            try:
                candle_store.validate_base_write_interval(self._interval)
            except ValueError as exc:
                msg = str(exc)
                self._note(msg)
                return {"ok": False, "reason": msg}
            blocked_guards: dict[str, str] = {}
            safe_run_symbols: list[str] = []
            for sym in run_symbols:
                guard_msg = ""
                try:
                    ambig = candle_store.detect_symbol_ambiguity(self._data_dir, sym)
                    if ambig is not None:
                        guard_msg = ambig.reason
                    else:
                        sym_path = candle_store.store_path(self._data_dir, sym)
                        if sym_path.is_file():
                            rep = candle_store.inspect_store_interval(sym_path)
                            if not rep.writable:
                                guard_msg = rep.reason
                except ValueError as exc:
                    guard_msg = str(exc)
                if guard_msg:
                    blocked_guards[sym] = guard_msg
                    self._note(f"Blocked {sym}: {guard_msg}")
                else:
                    safe_run_symbols.append(sym)
            if blocked_guards and not safe_run_symbols:
                first_reason = next(iter(blocked_guards.values()))
                self._last_error = first_reason
                self._simple_error = first_reason
                self._status = self._empty_status()
                self._status["mode"] = "failed"
                self._status["run_state"] = "FAILED"
                self._status["phase_label"] = "FAILED"
                self._status["error_line"] = first_reason
                self._status["last_error"] = first_reason
                return {"ok": False, "reason": first_reason}
            run_symbols = safe_run_symbols
            guard_from, guard_to = self._requested_bounds()
            if not candle_policy.has_eligible_day(guard_from, guard_to):
                # The ONLY selected period is an excluded session: no broker
                # request, no engine, no "saved" claim.
                self._last_broker_requests = 0
                msg = f"{candle_policy.exclusion_notice()} No data downloaded."
                self._status["progress_note"] = "No data downloaded."
                self._status["next_action"] = "Choose a range that includes a trading day."
                self._note(msg)
                return {"ok": False, "reason": msg}
            approved = (
                self._continuity is not None
                and self._continuity.get("generation") == self._selection_generation
                and self._continuity_approved_for == self._selection_generation
            )
            if approved and self._continuity is not None:
                self._run_from_date = date.fromisoformat(str(self._continuity["proposed_from"]))
                blocked = set(self._continuity.get("blocked") or ())
                if blocked:
                    run_symbols = [s for s in run_symbols if s not in blocked]
                    self._note("Blocked (continuity unverified): " + ", ".join(sorted(blocked)))
                    if not run_symbols:
                        return {
                            "ok": False,
                            "reason": "All selected stocks have unverified continuity.",
                        }
            else:
                self._run_from_date = None
                proposal = self._continuity_proposal(run_symbols)
                if proposal is not None:
                    self._continuity = proposal
                    self._run_state = "AWAITING_APPROVAL"
                    self._phase_label = "AWAITING APPROVAL"
                    self._status = self._empty_status()
                    self._status["mode"] = "awaiting"
                    self._status["run_state"] = "AWAITING_APPROVAL"
                    self._status["phase_label"] = "AWAITING APPROVAL"
                    self._status["progress_note"] = str(proposal["summary"])
                    self._status["next_action"] = (
                        "Include the missing period and download, or change the dates."
                    )
                    self._note(str(proposal["summary"]))
                    for line in proposal.get("details") or ():
                        self._note(str(line))
                    return {
                        "ok": False,
                        "awaiting_approval": True,
                        "reason": str(proposal["summary"]),
                    }
            try:
                broker_id = self._connected_broker()
            except Exception as exc:
                self._broker_block = str(exc)
                self._run_state = "FAILED"
                self._phase_label = "FAILED"
                self._simple_error = _simple_error_message("token_expired", str(exc))
                self._status = self._empty_status()
                self._status["mode"] = "failed"
                self._status["run_state"] = "FAILED"
                self._status["phase_label"] = "FAILED"
                self._status["error_line"] = str(exc)
                self._status["last_error"] = str(exc)
                return {"ok": False, "reason": str(exc)}
            self._broker_id = broker_id
            self._broker_block = ""

            req_from, req_to = self._requested_bounds()
            probe_sym = run_symbols[0] if run_symbols else "RELIANCE"
            # Use a capability already proven by Check Coverage (or a session
            # response). If it is still unknown, the engine resolves it on its
            # own worker thread — never block this command loop with a probe.
            cap = self._resolve_capability(allow_network_probe=False, probe_symbol=probe_sym)
            # One clear action: Download refreshes coverage for the captured
            # request itself. No mandatory manual Check Coverage step.
            pre_cov = self._collect_selection_coverage(run_symbols, cap=cap)
            self._last_coverage = pre_cov
            self._coverage_required = False
            if cap is not None and cap.proven and pre_cov["no_downloadable_range"]:
                msg = (
                    f"No downloadable range available from {broker_id.upper()}. "
                    "Local data is unchanged."
                )
                self._status["progress_note"] = msg
                self._note(msg)
                return {"ok": False, "reason": msg}

            # Configuration injection only: the engine's directory paths.
            engine_module.DATA_FOLDER = self._data_dir
            engine_module.LOCK_FILE = os.path.join(self._data_dir, "hist_engine.lock")
            engine_module.SYMBOLS_CSV = os.path.join(self._data_dir, "symbols.csv")
            engine_module.configure_broker_context(self._broker_manager, self._data_dir)
            migration = schema_compat.ensure_download_schema(self._data_dir, symbols=run_symbols)
            if migration["repaired"] or migration["failed"]:
                self._note(
                    "Database compatibility: "
                    f"{len(migration['repaired'])} DB(s) migrated, "
                    f"{len(migration['failed'])} failed."
                )
            self._write_symbols_csv(run_symbols)

            self._cancel.clear()
            self._cancel_acknowledged = False
            self._chunks = 0
            self._coverage_verified = False
            self._verification_note = ""
            self._verified_present = set()
            self._verified_missing = set()
            self._last_error = ""
            self._simple_error = ""
            self._rate_limit_status = "Normal"
            self._market_open_msg = ""
            self._all_complete = False
            self._partial_broker_limit = False
            self._unavailable_ranges_run = []
            self._unavailable_symbols = set()
            self._incomplete_symbols = {}
            self._committed_rows = 0
            self._last_broker_requests = 0
            kept_completed = set(preserve_completed or ()) - set(run_symbols)
            if kept_completed and self._run_symbols:
                full_order = list(dict.fromkeys([*self._run_symbols, *run_symbols]))
            else:
                full_order = list(run_symbols)
            self._run_symbols = full_order
            self._completed_symbols = set(kept_completed)
            self._failed_symbols = []
            self._failed_symbol_errors = {}
            self._remaining_symbols = []
            self._symbol_new_rows = {
                s: self._symbol_new_rows.get(s, 0) if s in kept_completed else 0 for s in full_order
            }
            next_states: dict[str, dict[str, str]] = {}
            for sym in full_order:
                if sym in kept_completed and sym in self._symbol_states:
                    next_states[sym] = dict(self._symbol_states[sym])
                else:
                    next_states[sym] = {
                        "symbol": sym,
                        "status": "Pending",
                        "rows": "0",
                        "progress": "0%",
                        "last_message": "Queued",
                    }
            self._symbol_states = next_states
            self._has_structured_events = False
            self._text_chunk_rows.clear()
            self._known_symbols = {s.strip().upper() for s in full_order if s.strip()}
            self._run_started_monotonic = time.monotonic()
            self._mark_activity()
            self._busy = True
            self._run_state = "RUNNING"
            self._phase_label = "RUNNING"
            self._current_chunk_num = 0
            self._current_chunk_total = 0
            self._chunk_pct = 5.0
            total_run = max(1, len(full_order))
            self._overall_pct = min(99.0, max(1.0, (len(kept_completed) / total_run) * 100.0))
            self._speed_text = "0 rows/s"
            self._log.clear()
            self._status = self._empty_status()
            first_sym = run_symbols[0] if run_symbols else ""
            init_cov = (
                self._db_actual_bounds_str(first_sym)
                if len(run_symbols) == 1 and first_sym
                else "Derived per symbol from candle DB"
            )
            broker_label = broker_id.upper()
            kite_iv = _DISPLAY_TO_KITE.get(self._interval, "15minute")
            init_range = f"{_fmt_date(self._from_date)} → {_fmt_date(self._to_date)}"
            self._current_date_range = init_range
            run_sym = first_sym if len(run_symbols) == 1 else ", ".join(run_symbols[:6])
            self._status.update(
                {
                    "mode": "running",
                    "run_state": "RUNNING",
                    "phase_label": "RUNNING",
                    "run_broker": broker_label,
                    "run_status": "RUNNING",
                    "run_symbol": run_sym,
                    "run_interval": self._interval,
                    "run_range": init_range,
                    "run_chunk": "Preparing…",
                    "run_rows": "0",
                    "run_coverage": init_cov,
                    "watchlist_label": f"{self._watchlist_name} ({len(self._universe)})",
                    "symbols_progress": f"{len(kept_completed)}/{total_run} completed",
                    "saved_rows": "0",
                    "rate_limit_status": "Normal",
                    "last_error": "None",
                    "progress_pct": self._overall_pct,
                    "progress_note": f"Downloading via {broker_label}…",
                }
            )
            engine = engine_module.HistoricalDownloadEngine()
            if hasattr(engine, "configure_range"):
                bounds = (
                    {kite_iv: (cap.supported_from, cap.supported_to)}
                    if cap is not None and cap.proven
                    else {}
                )
                engine.configure_range(
                    start_dt=req_from,
                    end_dt=req_to,
                    broker_bounds_by_interval=bounds,
                )
            if hasattr(engine, "set_event_callback"):
                engine.set_event_callback(self._on_engine_event)
            self._engine = engine
            self._broker_aborted = False
            self._monitor_stop.clear()
            self._capture = _LogCapture(self._on_engine_log)
            engine_module.log.addHandler(self._capture)
            # Capture engine console output at the module boundary only
            # (never by replacing global stdout, which is the backend's IPC).
            engine_mod: Any = engine_module
            self._engine_print_had_attr = hasattr(engine_mod, "print")
            self._engine_print_original = getattr(engine_mod, "print", None)

            def _engine_print(*args: Any, **_kwargs: Any) -> None:
                self._on_engine_log(" ".join(str(part) for part in args))

            engine_mod.print = _engine_print

            def _run() -> None:
                monitor = threading.Thread(
                    target=self._watch_broker,
                    args=(broker_id,),
                    name="historical-download-broker-watch",
                    daemon=True,
                )
                monitor.start()
                try:
                    engine.run()
                    self._invalidate_selection_coverage()
                    # Verify the WHOLE run (including preserved symbols), not
                    # just the subset engine.run() was asked to fetch.
                    verify_symbols = list(self._run_symbols)
                    verification = (
                        self._verify_run(verify_symbols)
                        if verify_symbols
                        else {
                            "verified": False,
                            "cap_proven": False,
                            "rows_in_range": 0,
                            "present": [],
                            "missing": [],
                            "note": "No symbols selected.",
                        }
                    )
                    self._verified_present = set(verification["present"])
                    self._verified_missing = set(verification["missing"])
                    self._coverage_verified = bool(verification["verified"])
                    self._verification_note = str(verification["note"])
                    cov = (
                        self._collect_selection_coverage(verify_symbols) if verify_symbols else None
                    )
                    self._last_coverage = cov
                    total_db_rows = int((cov or {}).get("total_rows") or 0)
                    with self._lock:
                        self._remaining_symbols = [
                            s for s in self._run_symbols if s not in self._completed_symbols
                        ]
                        self._status["saved_rows"] = f"{total_db_rows:,}"
                        if self._remaining_symbols:
                            rem_count = len(self._remaining_symbols)
                            self._status["symbols_progress"] = (
                                f"{len(self._completed_symbols)}/{len(self._run_symbols)} "
                                f"completed · {rem_count} remaining"
                            )

                    def _stopped_msg(reason_text: str) -> str:
                        if self._committed_rows <= 0:
                            return reason_text
                        return (
                            f"{self._committed_rows:,} candle(s) saved "
                            f"({total_db_rows:,} total in DB) · "
                            f"remaining download stopped ({reason_text})."
                        )

                    if self._broker_aborted:
                        reason = self._broker_block or "Broker session disconnected"
                        self._simple_error = self._simple_error or reason
                        self._finish(
                            "COMPLETED_WITH_ERRORS" if self._completed_symbols else "FAILED",
                            _stopped_msg(reason),
                        )
                    elif self._market_open_msg:
                        self._simple_error = self._market_open_msg
                        self._finish("FAILED", self._market_open_msg)
                    elif self._cancel.is_set():
                        msg = (
                            f"Download cancelled by user — {self._committed_rows:,} "
                            f"candle(s) saved ({total_db_rows:,} total in DB)."
                        )
                        self._finish("CANCELLED", msg)
                    elif self._failed_symbols:
                        reason = self._last_error or "One or more symbols failed"
                        end_state = "COMPLETED_WITH_ERRORS" if self._completed_symbols else "FAILED"
                        self._finish(end_state, _stopped_msg(reason))
                    elif getattr(engine, "_abort", False):
                        reason = self._last_error or "Engine aborted before completion"
                        self._finish(
                            "COMPLETED_WITH_ERRORS" if self._completed_symbols else "FAILED",
                            _stopped_msg(reason),
                        )
                    elif self._all_complete:
                        self._remaining_symbols = []
                        self._populate_complete_stats()
                        if not self._coverage_verified:
                            # "All symbols attempted" is not "range complete".
                            # The verification read the exact requested window
                            # back from SQLite; when it is missing, the run is
                            # Partial even though the engine said complete.
                            missing_sorted = sorted(self._verified_missing)
                            preview = ", ".join(missing_sorted[:4])
                            more = (
                                ""
                                if len(missing_sorted) <= 4
                                else f" +{len(missing_sorted) - 4} more"
                            )
                            note = (
                                f"Partial: {preview}{more} still missing. {self._verification_note}"
                            ).strip()
                            self._finish("PARTIAL", note)
                        elif self._last_broker_requests == 0 and self._committed_rows == 0:
                            self._finish(
                                "COMPLETED",
                                "Already up to date: the requested period is verified "
                                "locally (0 broker requests).",
                            )
                        else:
                            self._finish("COMPLETED", "Download complete")
                    elif self._partial_broker_limit:
                        b_name = broker_id.upper() if broker_id else "broker"
                        if self._committed_rows > 0:
                            msg = (
                                f"Downloaded {self._committed_rows:,} candle(s) "
                                f"within {b_name} limit. "
                                f"Older history unavailable from {b_name}."
                            )
                        else:
                            msg = (
                                f"No downloadable range available from {b_name}. "
                                "Local data is unchanged."
                            )
                        self._finish("PARTIAL", msg)
                    elif self._incomplete_symbols:
                        missing_sorted = sorted(
                            self._verified_missing or set(self._incomplete_symbols)
                        )
                        preview = ", ".join(missing_sorted[:4])
                        more = (
                            "" if len(missing_sorted) <= 4 else f" +{len(missing_sorted) - 4} more"
                        )
                        note = (
                            f"Partial: {preview}{more} still missing. {self._verification_note}"
                        ).strip()
                        self._finish("PARTIAL", note)
                    else:
                        reason = self._last_error or "Engine finished without completion proof"
                        self._finish("FAILED", _stopped_msg(reason))
                except Exception as exc:  # engine already logs its own failure
                    self._invalidate_selection_coverage()
                    with self._lock:
                        self._remaining_symbols = [
                            s for s in self._run_symbols if s not in self._completed_symbols
                        ]
                        if not self._last_error:
                            self._last_error = _format_classified_error("fetch_failed", str(exc))
                        if not self._simple_error:
                            self._simple_error = _simple_error_message("fetch_failed", str(exc))
                    end_state = (
                        "CANCELLED"
                        if self._cancel.is_set()
                        else ("COMPLETED_WITH_ERRORS" if self._completed_symbols else "FAILED")
                    )
                    if self._committed_rows > 0:
                        self._finish(
                            end_state,
                            f"{self._committed_rows:,} candle(s) saved · "
                            f"remaining download stopped ({exc}).",
                        )
                    else:
                        self._finish(end_state, str(exc))
                finally:
                    self._monitor_stop.set()
                    engine_mod: Any = engine_module
                    if self._engine_print_had_attr:
                        engine_mod.print = self._engine_print_original
                    elif hasattr(engine_mod, "print"):
                        delattr(engine_mod, "print")

            self._thread = threading.Thread(target=_run, name="historical-download", daemon=True)
            self._thread.start()
            return {"ok": True, "broker": broker_id}

    def _verified_db_path(self, symbol: str) -> str:
        """Exact candle DB path shared with ``data.candle_store`` inside ``self._data_dir``."""
        try:
            return os.path.abspath(str(candle_store.store_path(self._data_dir, symbol)))
        except ValueError:
            return ""

    def _db_source_label(self, path: str) -> str:
        host = socket.gethostname() or "localhost"
        return f"{host}:{os.path.abspath(path)}"

    def _db_actual_bounds_str(self, symbol: str) -> str:
        """Read actual MIN(candle_time)/MAX(candle_time) directly from the candle DB."""
        path = self._verified_db_path(symbol)
        if not path or not os.path.isfile(path):
            return "No candles in DB yet"
        stats = self._coverage_of(str(symbol or "").strip().upper(), path)
        if stats is None or stats[0] <= 0:
            return "No candles in DB yet"
        return f"{stats[1][:16]} → {stats[2][:16]}"

    def _verify_run(self, run_symbols: Sequence[str]) -> dict[str, Any]:
        """Read the exact candle DBs back after a run.

        The progress bar is not evidence. Completion is only reported when the
        requested (or broker-supported) window is actually present in the
        local SQLite files for the selected symbols and interval.
        """
        req_from, req_to = self._requested_bounds()
        cap = self._resolve_capability(allow_network_probe=False)
        cap_proven = bool(
            cap is not None
            and cap.proven
            and cap.supported_from is not None
            and cap.supported_to is not None
        )
        overlap = (
            _overlap_bounds(req_from, req_to, cap.supported_from, cap.supported_to)
            if cap_proven and cap is not None
            else None
        )
        target_from, target_to = overlap if overlap is not None else (req_from, req_to)
        target_label = _fmt_range(target_from, target_to)
        self._range_cache.clear()
        self._range_cov_cache.clear()
        present: list[str] = []
        missing: list[str] = []
        rows_in_range = 0
        invalid_in_range = 0
        now_ist = engine_module.ist_now().replace(tzinfo=None)
        for sym in run_symbols:
            path = self._verified_db_path(sym)
            has_file = bool(path and os.path.isfile(path))
            stats = self._range_stats(sym, path, target_from, target_to) if has_file else None
            cov = (
                self._range_coverage(sym, path, target_from, target_to)
                if has_file
                else candle_store.inspect_range_coverage(
                    Path(self._data_dir) / f"{sym}.db",
                    target_from,
                    target_to,
                    now_ist=now_ist,
                )
            )
            if stats is not None and stats[0] > 0:
                present.append(sym)
                rows_in_range += stats[0]
            if cov is not None:
                invalid_in_range += cov.invalid_rows
            if cov is None or cov.missing_ranges:
                missing.append(sym)
        verified = bool(present) and not missing and invalid_in_range == 0
        if not present:
            note = (
                f"No candles were saved for {', '.join(run_symbols[:4])} "
                f"[{self._interval}] {target_label}. The broker returned no rows; "
                "check the broker session, symbol availability, and date range."
            )
        elif missing:
            note = (
                f"Candles exist for {len(present)}/{len(run_symbols)} symbol(s), but "
                f"{target_label} is still incomplete for {', '.join(missing[:4])}. "
                "Click Download Data to resume the missing range."
            )
        elif cap_proven:
            note = (
                f"Verified {rows_in_range:,} candle(s) in {target_label} "
                f"for {len(present)} symbol(s) · {self._interval}."
            )
        else:
            note = (
                f"{rows_in_range:,} candle(s) present in {target_label} "
                f"for {len(present)} symbol(s) · {self._interval}. "
                "Broker availability is unknown, so full range coverage is not "
                "broker-verified."
            )
        return {
            "verified": verified,
            "cap_proven": cap_proven,
            "rows_in_range": rows_in_range,
            "present": present,
            "missing": missing,
            "note": note,
            "target_label": target_label,
        }

    def _populate_complete_stats(self) -> None:
        with self._lock:
            elapsed_s = max(0.0, time.monotonic() - self._run_started_monotonic)
            mins, secs = divmod(int(elapsed_s), 60)
            sym = self._status.get("run_symbol") or (self._selected[0] if self._selected else "")
            cov = (
                self._db_actual_bounds_str(sym)
                if sym and "," not in str(sym)
                else self._status.get("run_coverage", "")
            )
            if cov and sym and "," not in str(sym):
                self._status["run_coverage"] = cov
            self._status["complete_status"] = (
                "Download complete — verified in local DB"
                if self._coverage_verified
                else "Download stopped — selected range not fully verified"
            )
            self._status["complete_rows"] = f"{self._committed_rows:,} new candle(s)"
            self._status["complete_coverage"] = (
                self._verification_note or cov or "No candles in DB yet"
            )
            self._status["complete_duration"] = f"{mins:02d}:{secs:02d}"
            self._status["complete_size"] = f"~{self._committed_rows * 64 / 1024:.1f} KB"

    def _update_symbol_row_locked(
        self,
        symbol: str,
        *,
        status: str | None = None,
        rows: str | None = None,
        progress: str | None = None,
        last_message: str | None = None,
    ) -> None:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return
        entry = self._symbol_states.setdefault(
            sym,
            {
                "symbol": sym,
                "status": "Pending",
                "rows": "0",
                "progress": "0%",
                "last_message": "Ready",
            },
        )
        if status is not None:
            entry["status"] = status
        if rows is not None:
            entry["rows"] = rows
        if progress is not None:
            entry["progress"] = progress
        if last_message is not None:
            entry["last_message"] = last_message

    def _recompute_active_progress_locked(self) -> None:
        total_syms = max(1, len(self._run_symbols))
        done_syms = len(self._completed_symbols) + len(self._failed_symbols)
        if self._run_state == "COMPLETED":
            self._overall_pct = 100.0
            self._chunk_pct = 100.0
        elif self._run_state in ("RUNNING", "CANCELLING"):
            partial = min(1.0, max(0.0, self._chunk_pct / 100.0)) if done_syms < total_syms else 0.0
            self._overall_pct = min(99.0, max(1.0, ((done_syms + partial) / total_syms) * 100.0))
        else:
            self._overall_pct = min(99.0, (done_syms / total_syms) * 100.0)
        self._status["progress_pct"] = self._overall_pct

    def _sym_from_event(self, event: dict[str, Any]) -> str:
        return str(event.get("symbol") or self._status.get("run_symbol") or "").strip().upper()

    def _on_engine_event(self, event: dict[str, Any]) -> None:
        """Consume structured facts emitted directly by the download engine."""
        kind = str(event.get("type") or "")
        with self._lock:
            self._mark_activity()
            if "broker_requests" in event:
                self._last_broker_requests = int(event.get("broker_requests") or 0)
            if kind == "market_open":
                msg = str(event.get("message") or "Market is open — historical download disabled.")
                formatted = _format_classified_error("market_open", msg)
                self._market_open_msg = msg
                self._last_error = formatted
                self._simple_error = _simple_error_message("market_open", msg)
                self._phase_label = "FAILED"
                self._status["run_status"] = "Blocked (Market Open)"
                self._status["last_error"] = formatted
                self._status["progress_note"] = msg
                return
            self._has_structured_events = True
            if kind == "broker_ready":
                broker = str(event.get("broker") or "").strip().upper()
                if broker:
                    self._status["run_broker"] = broker
            elif kind == "job_start":
                broker = str(event.get("broker") or "").strip().upper()
                if broker:
                    self._status["run_broker"] = broker
                sym = str(event.get("symbol") or "").strip().upper()
                if sym:
                    self._status["run_symbol"] = sym
                iv = str(event.get("interval") or "").strip()
                if iv:
                    self._status["run_interval"] = iv
                from_d = str(event.get("from_date") or "")
                to_d = str(event.get("to_date") or "")
                reason = str(event.get("reason") or "")
                suffix = f" ({reason})" if reason else ""
                date_span = f"{from_d} → {to_d}" if from_d and to_d else ""
                self._current_date_range = date_span
                self._current_chunk_num = 0
                self._current_chunk_total = 0
                self._chunk_pct = 5.0
                self._status["run_range"] = f"{date_span}{suffix}"
                self._status["missing_range"] = date_span
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                cov_str = (
                    f"{earliest} → {latest}" if (earliest and latest) else "No candles in DB yet"
                )
                self._status["run_coverage"] = cov_str
                self._status["local_coverage"] = cov_str
                if not self._cancel.is_set():
                    self._phase_label = "RUNNING"
                self._status["run_status"] = self._phase_label
                if sym:
                    self._update_symbol_row_locked(
                        sym,
                        status="Cancelled" if self._cancel.is_set() else "Running",
                        progress="5%",
                        last_message=date_span or "Starting…",
                    )
                self._recompute_active_progress_locked()
            elif kind == "chunk_start":
                sym = self._sym_from_event(event)
                iv = str(event.get("interval") or self._status.get("run_interval") or "")
                n = int(event.get("chunk") or 1)
                tot = max(1, int(event.get("total_chunks") or 1))
                from_d = str(event.get("from_date") or "")
                to_d = str(event.get("to_date") or "")
                date_span = f"{from_d} → {to_d}" if from_d and to_d else ""
                self._current_chunk_num = n
                self._current_chunk_total = tot
                self._current_date_range = date_span
                self._chunk_pct = min(99.0, max(5.0, ((n - 0.5) / tot) * 100.0))
                if sym:
                    self._status["run_symbol"] = sym
                if iv:
                    self._status["run_interval"] = iv
                if not self._cancel.is_set():
                    self._phase_label = "WAITING FOR BROKER"
                self._status["run_status"] = self._phase_label
                self._status["run_chunk"] = f"{n:02d}/{tot:02d} · {date_span}"
                self._status["chunk_label"] = f"{n:02d}/{tot:02d}"
                self._status["progress_note"] = (
                    f"Requesting {sym} [{iv}] chunk {n:02d}/{tot:02d} ({date_span})"
                )
                if sym:
                    self._update_symbol_row_locked(
                        sym,
                        status="Running",
                        progress=f"{self._chunk_pct:.0f}%",
                        last_message=f"Chunk {n:02d}/{tot:02d} ({date_span})",
                    )
                self._recompute_active_progress_locked()
            elif kind == "chunk_retrying":
                sym = self._sym_from_event(event)
                n = int(event.get("chunk") or self._current_chunk_num or 1)
                attempt = int(event.get("attempt") or 2)
                max_r = int(event.get("max_retries") or 2)
                if not self._cancel.is_set():
                    self._phase_label = "RETRYING"
                self._status["run_status"] = self._phase_label
                if sym:
                    self._update_symbol_row_locked(
                        sym,
                        status="Retrying",
                        last_message=f"Retrying chunk {n:02d} ({attempt}/{max_r})",
                    )
            elif kind == "chunk_saving":
                sym = self._sym_from_event(event)
                n = int(event.get("chunk") or self._current_chunk_num or 1)
                tot = max(1, int(event.get("total_chunks") or self._current_chunk_total or 1))
                rows = int(event.get("rows") or 0)
                if not self._cancel.is_set():
                    self._phase_label = "SAVING"
                self._status["run_status"] = self._phase_label
                if sym:
                    self._update_symbol_row_locked(
                        sym,
                        status="Running",
                        last_message=f"Saving chunk {n:02d}/{tot:02d} (+{rows:,})",
                    )
            elif kind == "waiting_retry":
                sym = self._sym_from_event(event)
                retry_at = str(event.get("retry_at") or "").strip()
                retry_after = event.get("retry_after_s")
                msg = str(event.get("message") or "").strip()
                reason_w = str(event.get("reason") or "").strip().lower()
                if retry_at:
                    status_txt = f"Waiting to retry ({retry_at})"
                elif retry_after is not None:
                    status_txt = f"Waiting to retry (in {retry_after}s)"
                else:
                    status_txt = "Waiting to retry"
                if not self._cancel.is_set():
                    self._phase_label = (
                        "WAITING FOR BROKER" if reason_w == "rate_limit" else "RETRYING"
                    )
                self._status["run_status"] = status_txt
                if reason_w == "rate_limit":
                    self._rate_limit_status = (
                        f"Rate limited (429) — retrying at {retry_at}"
                        if retry_at
                        else f"Rate limited (429) — retrying in {retry_after}s"
                    )
                else:
                    self._rate_limit_status = status_txt
                self._status["rate_limit_status"] = self._rate_limit_status
                self._status["progress_note"] = msg or status_txt
                if sym:
                    self._update_symbol_row_locked(
                        sym,
                        status="Waiting" if reason_w == "rate_limit" else "Retrying",
                        last_message=status_txt,
                    )
            elif kind == "chunk_done":
                sym = self._sym_from_event(event)
                n = int(event.get("chunk") or self._current_chunk_num or 1)
                tot = max(1, int(event.get("total_chunks") or self._current_chunk_total or 1))
                new_rows = int(event.get("new_rows") or 0)
                self._committed_rows += new_rows
                if sym:
                    self._symbol_new_rows[sym] = self._symbol_new_rows.get(sym, 0) + new_rows
                self._rate_limit_status = "Normal"
                self._status["rate_limit_status"] = "Normal"
                if not self._cancel.is_set():
                    self._phase_label = "RUNNING"
                self._status["run_status"] = self._phase_label
                self._status["run_rows"] = f"{self._committed_rows:,}"
                db_total = int(event.get("db_total") or 0)
                if db_total:
                    self._status["saved_rows"] = f"{db_total:,}"
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                cov_str = (
                    f"{earliest} → {latest}" if (earliest and latest) else "No candles in DB yet"
                )
                self._status["run_coverage"] = cov_str
                self._status["local_coverage"] = cov_str
                pct = float(event.get("pct") or ((n / tot) * 100.0))
                self._chunk_pct = min(100.0, max(5.0, pct))
                if sym:
                    self._update_symbol_row_locked(
                        sym,
                        status="Running",
                        rows=f"+{self._symbol_new_rows.get(sym, new_rows):,}",
                        progress=f"{self._chunk_pct:.0f}%",
                        last_message=f"Saved chunk {n:02d}/{tot:02d}",
                    )
                self._recompute_active_progress_locked()
                elapsed_s = max(0.001, time.monotonic() - self._run_started_monotonic)
                mins, secs = divmod(int(elapsed_s), 60)
                self._status["perf_elapsed"] = f"{mins:02d}:{secs:02d}"
                speed_val = self._committed_rows / elapsed_s
                self._status["perf_rows"] = f"{speed_val:.1f}"
                self._speed_text = f"{speed_val:.0f} rows/s"
                self._status["perf_size"] = f"~{self._committed_rows * 64 / 1024:.1f} KB"
            elif kind == "chunk_aborted":
                reason_a = str(event.get("reason") or "failed")
                raw_msg = str(event.get("message") or reason_a or "Request failed")
                sym = self._sym_from_event(event)
                from_d = str(event.get("from_date") or "")
                to_d = str(event.get("to_date") or "")
                formatted = _format_classified_error(
                    reason_a, raw_msg, symbol=sym, from_date=from_d, to_date=to_d
                )
                simple = _simple_error_message(
                    reason_a, raw_msg, symbol=sym, from_date=from_d, to_date=to_d
                )
                self._last_error = formatted
                if reason_a == "aborted" or self._cancel.is_set():
                    if sym:
                        self._update_symbol_row_locked(
                            sym,
                            status="Cancelled",
                            rows=f"+{self._symbol_new_rows.get(sym, 0):,}",
                            last_message="Cancelled — completed chunks saved",
                        )
                else:
                    self._simple_error = simple
                    if sym:
                        self._failed_symbol_errors[sym] = formatted
                        if sym not in self._failed_symbols:
                            self._failed_symbols.append(sym)
                        self._update_symbol_row_locked(
                            sym,
                            status="Failed",
                            rows=f"+{self._symbol_new_rows.get(sym, 0):,}",
                            last_message=simple,
                        )
                if reason_a == "rate_limited":
                    self._rate_limit_status = "Rate limit exceeded (HTTP 429) — paused"
                    self._status["rate_limit_status"] = self._rate_limit_status
                self._status["last_error"] = formatted
                self._status["run_status"] = "CANCELLING" if self._cancel.is_set() else "FAILED"
                self._status["progress_note"] = formatted
                self._recompute_active_progress_locked()
            elif kind == "symbol_done":
                sym = str(event.get("symbol") or "").strip().upper()
                if sym:
                    self._completed_symbols.add(sym)
                    if sym in self._failed_symbols:
                        self._failed_symbols.remove(sym)
                    self._failed_symbol_errors.pop(sym, None)
                    total_target = max(1, len(self._run_symbols))
                    self._status["symbols_progress"] = (
                        f"{len(self._completed_symbols)}/{total_target} completed"
                    )
                    rows_cnt = self._symbol_new_rows.get(sym, int(event.get("new_rows") or 0))
                    self._update_symbol_row_locked(
                        sym,
                        status="Completed",
                        rows=f"+{rows_cnt:,}" if rows_cnt > 0 else "0",
                        progress="100%",
                        last_message="Up to date" if event.get("already_complete") else "Completed",
                    )
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                if earliest and latest:
                    cov_str = f"{earliest} → {latest}"
                    self._status["run_coverage"] = cov_str
                    self._status["local_coverage"] = cov_str
                self._recompute_active_progress_locked()
            elif kind == "symbol_incomplete":
                sym = str(event.get("symbol") or "").strip().upper()
                raw_msg = str(event.get("message") or "Incomplete closed slots remaining")
                missing_cnt = int(event.get("missing_slots") or 0)
                if sym:
                    self._incomplete_symbols[sym] = dict(event)
                    self._completed_symbols.discard(sym)
                    rows_cnt = self._symbol_new_rows.get(sym, int(event.get("new_rows") or 0))
                    self._update_symbol_row_locked(
                        sym,
                        status="Partial",
                        rows=f"+{rows_cnt:,}" if rows_cnt > 0 else "0",
                        progress=self._symbol_states.get(sym, {}).get("progress", "99%"),
                        last_message=(
                            raw_msg if raw_msg else f"Partial ({missing_cnt} slot(s) missing)"
                        ),
                    )
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                if earliest and latest:
                    cov_str = f"{earliest} → {latest}"
                    self._status["run_coverage"] = cov_str
                    self._status["local_coverage"] = cov_str
                self._recompute_active_progress_locked()
            elif kind == "symbol_failed":
                sym = str(event.get("symbol") or "").strip().upper()
                reason_f = str(event.get("reason") or "fetch_failed")
                raw_msg = str(event.get("message") or "Download failed")
                from_d = str(event.get("from_date") or "")
                to_d = str(event.get("to_date") or "")
                formatted = _format_classified_error(
                    reason_f, raw_msg, symbol=sym, from_date=from_d, to_date=to_d
                )
                simple = _simple_error_message(
                    reason_f, raw_msg, symbol=sym, from_date=from_d, to_date=to_d
                )
                if sym:
                    self._failed_symbol_errors[sym] = formatted
                    if sym not in self._failed_symbols:
                        self._failed_symbols.append(sym)
                    self._update_symbol_row_locked(
                        sym,
                        status="Failed",
                        rows=f"+{self._symbol_new_rows.get(sym, 0):,}",
                        last_message=simple,
                    )
                self._last_error = formatted
                self._simple_error = simple
                self._status["last_error"] = formatted
                self._status["progress_note"] = formatted
                self._recompute_active_progress_locked()
            elif kind == "run_incomplete":
                self._all_complete = False
                if event.get("partial_broker_limit"):
                    self._partial_broker_limit = True
                for u_item in event.get("unavailable") or ():
                    if not isinstance(u_item, dict):
                        continue
                    if u_item not in self._unavailable_ranges_run:
                        self._unavailable_ranges_run.append(dict(u_item))
                    u_sym = str(u_item.get("symbol") or "").strip().upper()
                    if u_sym:
                        self._unavailable_symbols.add(u_sym)
                if self._partial_broker_limit:
                    self._status["progress_note"] = str(
                        event.get("message")
                        or "Broker-supported range saved; older requested history is unavailable."
                    )
                failed_items = event.get("failed") or ()
                for f_item in failed_items:
                    if isinstance(f_item, dict):
                        f_sym = str(f_item.get("symbol") or "").strip().upper()
                        f_reason = str(f_item.get("reason") or "fetch_failed")
                        f_msg = str(f_item.get("message") or "Download incomplete")
                        f_from = str(f_item.get("from_date") or "")
                        f_to = str(f_item.get("to_date") or "")
                        if f_sym and f_sym not in self._failed_symbols:
                            self._failed_symbols.append(f_sym)
                            fmt = _format_classified_error(
                                f_reason, f_msg, symbol=f_sym, from_date=f_from, to_date=f_to
                            )
                            simp = _simple_error_message(
                                f_reason, f_msg, symbol=f_sym, from_date=f_from, to_date=f_to
                            )
                            self._failed_symbol_errors[f_sym] = fmt
                            self._update_symbol_row_locked(
                                f_sym, status="Failed", last_message=simp
                            )
                            if not self._last_error:
                                self._last_error = fmt
                            if not self._simple_error:
                                self._simple_error = simp
                for inc_item in event.get("incomplete") or ():
                    if not isinstance(inc_item, dict):
                        continue
                    inc_sym = str(inc_item.get("symbol") or "").strip().upper()
                    if inc_sym:
                        self._incomplete_symbols[inc_sym] = dict(inc_item)
                        self._completed_symbols.discard(inc_sym)
                        self._update_symbol_row_locked(
                            inc_sym,
                            status="Partial",
                            last_message=str(
                                inc_item.get("message") or "Incomplete closed slots remaining"
                            ),
                        )
                if self._incomplete_symbols and not self._partial_broker_limit:
                    first_inc = next(iter(self._incomplete_symbols.values()))
                    self._status["progress_note"] = str(
                        first_inc.get("message") or "Partial coverage: missing closed slots remain."
                    )
                if self._last_error:
                    self._status["last_error"] = self._last_error
            elif kind == "error":
                msg = str(event.get("message") or "Download error")
                formatted = _format_classified_error("error", msg)
                self._last_error = formatted
                self._simple_error = _simple_error_message("error", msg)
                self._status["last_error"] = formatted
                self._status["progress_note"] = formatted
            elif kind == "complete":
                if (
                    not self._failed_symbol_errors
                    and not self._failed_symbols
                    and not self._incomplete_symbols
                ):
                    self._all_complete = True
                    for sym in self._run_symbols:
                        if sym not in self._completed_symbols:
                            self._completed_symbols.add(sym)
                            self._update_symbol_row_locked(
                                sym, status="Completed", progress="100%", last_message="Completed"
                            )
                    self._overall_pct = 100.0
                    self._chunk_pct = 100.0

    def _on_engine_log(self, line: str) -> None:
        """Capture engine log/print lines and handle legacy text-only progress."""
        lowered = line.lower()
        with self._lock:
            self._log.append(line)
            if self._busy:
                self._mark_activity()
            if not self._has_structured_events:
                self._status["progress_note"] = line
            if "market is open" in lowered and "disabled" in lowered and not self._market_open_msg:
                self._market_open_msg = line.strip()
            if any(
                marker in lowered
                for marker in (
                    "token expired",
                    "[fetch]",
                    "rate limit",
                    "rejected",
                    "error",
                    "symbol resolution failed",
                )
            ):
                self._last_error = line.strip()
                if not self._simple_error:
                    self._simple_error = _simple_error_message("fetch_failed", line.strip())
            if (
                "All symbols DOWNLOAD_COMPLETE" in line
                or "No download jobs — all historical ranges covered" in line
                or "No download jobs - all historical ranges covered" in line
            ):
                self._all_complete = True

            if not self._has_structured_events:
                pair = re.search(r"(\d+)\s*/\s*(\d+)", line)
                chunk_num = re.search(r"\bchunk\s+(\d+)\b", lowered)
                rows = re.search(r"\+\s*([\d,]+)\s*rows", line)
                pct = re.search(r"([\d]+\.[\d]+)\s*%", line)
                symbol_match = re.search(r"\[([A-Z0-9][A-Z0-9._&-]*)\]", line)
                if symbol_match:
                    candidate = symbol_match.group(1).upper()
                    if candidate in self._known_symbols or candidate not in _ENGINE_LOG_TAGS:
                        self._status["run_symbol"] = candidate
                        self._status["run_coverage"] = self._db_actual_bounds_str(candidate)
                        self._update_symbol_row_locked(
                            candidate, status="Running", last_message=line.strip()
                        )
                if pair:
                    self._current_chunk_num = int(pair.group(1))
                    self._current_chunk_total = max(1, int(pair.group(2)))
                    self._chunks = int(pair.group(2))
                    self._status["run_chunk"] = f"{pair.group(1)}/{pair.group(2)}"
                elif chunk_num and rows:
                    self._chunks += 1
                    self._current_chunk_num = int(chunk_num.group(1))
                    self._status["run_chunk"] = chunk_num.group(1)
                if pct:
                    self._chunk_pct = min(99.0, max(5.0, float(pct.group(1))))
                    self._overall_pct = self._chunk_pct
                    self._status["progress_pct"] = min(99.0, float(pct.group(1)))
                elif pair:
                    done, total = int(pair.group(1)), max(1, int(pair.group(2)))
                    pct_val = min(99.0, max(5.0, done * 100.0 / total))
                    self._chunk_pct = pct_val
                    self._overall_pct = pct_val
                    self._status["progress_pct"] = min(99.0, done * 100.0 / total)
                if rows:
                    chunk_key_idx = (
                        str(int(pair.group(1)))
                        if pair
                        else (chunk_num.group(1) if chunk_num else str(self._chunks))
                    )
                    sym_key = str(self._status.get("run_symbol") or "")
                    added = int(rows.group(1).replace(",", ""))
                    self._text_chunk_rows[(sym_key, chunk_key_idx)] = added
                    self._committed_rows = sum(self._text_chunk_rows.values())
                    self._status["run_rows"] = f"{self._committed_rows:,}"
                    if sym_key:
                        sym_tot = sum(
                            v for (k_sym, _), v in self._text_chunk_rows.items() if k_sym == sym_key
                        )
                        self._symbol_new_rows[sym_key] = sym_tot
                        self._update_symbol_row_locked(
                            sym_key,
                            status="Running",
                            rows=f"+{sym_tot:,}",
                            progress=f"{self._chunk_pct:.0f}%",
                        )
        if self._progress is not None:
            self._progress({"kind": "log", "line": line})

    def _invalidate_selection_coverage(self) -> None:
        with self._lock:
            for sym in self._selected:
                self._coverage_cache.pop(sym, None)
            self._range_cov_cache.clear()
            self._candle_symbols_cache = None
            self._coverage_key = None

    def _finish(self, mode: str, note: str) -> None:
        raw_upper = str(mode or "").strip().upper()
        if raw_upper in ("COMPLETE", "COMPLETED"):
            run_state = "COMPLETED"
        elif raw_upper == "CANCELLED":
            run_state = "CANCELLED"
        elif raw_upper == "COMPLETED_WITH_ERRORS":
            run_state = "COMPLETED_WITH_ERRORS"
        elif raw_upper == "PARTIAL":
            run_state = (
                "PARTIAL"
                if (
                    self._completed_symbols
                    or self._committed_rows > 0
                    or bool(self._verified_present)
                )
                else "FAILED"
            )
        elif raw_upper == "FAILED":
            run_state = (
                "CANCELLED"
                if self._cancel.is_set()
                else ("COMPLETED_WITH_ERRORS" if self._completed_symbols else "FAILED")
            )
        else:
            run_state = "COMPLETED" if mode == "complete" else "FAILED"

        # The engine saying "done" is not proof. Completion is only shown when
        # the exact selection/range is actually readable back from the local
        # candle DBs. Otherwise the run is partial (some data saved, range not
        # proven) or completed-with-errors (some symbols failed).
        if run_state == "COMPLETED" and not self._coverage_verified:
            run_state = "COMPLETED_WITH_ERRORS" if self._failed_symbols else "PARTIAL"
            # The engine may have shouted 100% on its own; an unverified run
            # must never leave the bar at 100.
            self._overall_pct = min(self._overall_pct, 99.0)
            self._chunk_pct = min(self._chunk_pct, 99.0)

        legacy_mode = "complete" if run_state in ("COMPLETED", "PARTIAL") else "failed"
        phase_map = {
            "COMPLETED": "COMPLETED",
            "PARTIAL": "PARTIAL",
            "CANCELLED": "CANCELLED",
            "COMPLETED_WITH_ERRORS": "COMPLETED WITH ERRORS",
            "FAILED": "FAILED",
        }
        with self._lock:
            self._busy = False
            self._coverage_cache.clear()
            self._run_state = run_state
            self._phase_label = phase_map.get(run_state, "FAILED")
            self._mark_activity()
            if run_state == "COMPLETED":
                self._overall_pct = 100.0
                self._chunk_pct = 100.0
                for sym in self._run_symbols:
                    rows_cnt = self._symbol_new_rows.get(sym, 0)
                    self._update_symbol_row_locked(
                        sym,
                        status="Completed",
                        rows=f"+{rows_cnt:,}" if rows_cnt > 0 else "0",
                        progress="100%",
                        last_message="Completed",
                    )
            elif run_state == "PARTIAL":
                for sym in self._run_symbols:
                    if self._symbol_states.get(sym, {}).get("status") == "Failed":
                        continue
                    # A symbol is "Completed" only when the exact range was
                    # read back from SQLite — the engine's own flag is not proof.
                    proven = sym in self._verified_present
                    rows_cnt = self._symbol_new_rows.get(sym, 0)
                    self._update_symbol_row_locked(
                        sym,
                        status="Completed" if proven else "Partial",
                        rows=f"+{rows_cnt:,}" if rows_cnt > 0 else "0",
                        progress="100%" if proven else None,
                        last_message=(
                            "Completed"
                            if proven
                            else (
                                self._verification_note
                                or "Saved — selected range is not fully verified"
                            )
                        ),
                    )
            elif run_state == "CANCELLED":
                for sym in self._run_symbols:
                    if self._symbol_states.get(sym, {}).get("status") == "Failed":
                        continue
                    rows_cnt = self._symbol_new_rows.get(sym, 0)
                    # Cancellation ends every unfinished symbol as Cancelled;
                    # never leave an unproven row claiming completion.
                    self._update_symbol_row_locked(
                        sym,
                        status="Cancelled",
                        rows=f"+{rows_cnt:,}" if rows_cnt > 0 else "0",
                        last_message=(
                            "Cancelled — completed chunks saved" if rows_cnt > 0 else "Cancelled"
                        ),
                    )
            else:
                for sym in self._run_symbols:
                    cur_st = self._symbol_states.get(sym, {}).get("status", "Pending")
                    if cur_st == "Failed":
                        if sym not in self._failed_symbols:
                            self._failed_symbols.append(sym)
                            self._failed_symbol_errors[sym] = self._last_error or note
                        continue
                    # Keep engine-completed rows only when verification proves
                    # them; otherwise the row is Failed, not Completed.
                    if cur_st == "Completed" and sym in self._verified_present:
                        continue
                    rows_cnt = self._symbol_new_rows.get(sym, 0)
                    self._update_symbol_row_locked(
                        sym,
                        status="Failed",
                        rows=f"+{rows_cnt:,}" if rows_cnt > 0 else "0",
                        last_message=self._simple_error or "Stopped before completion",
                    )
                    if sym not in self._failed_symbols:
                        self._failed_symbols.append(sym)
                        self._failed_symbol_errors[sym] = self._last_error or note

            self._status["mode"] = legacy_mode
            self._status["run_state"] = run_state
            self._status["phase_label"] = self._phase_label
            self._status["next_action"] = ""
            if run_state != "COMPLETED":
                # A partial/failed run is never 100%: the bar must not claim
                # the range was finished when verification says otherwise.
                self._overall_pct = min(self._overall_pct, 99.0)
            self._status["progress_pct"] = 100.0 if run_state == "COMPLETED" else self._overall_pct
            self._status["progress_note"] = note
            self._status["run_status"] = self._phase_label
            self._status["rate_limit_status"] = self._rate_limit_status
            self._status["broker_requests"] = self._last_broker_requests
            if run_state == "COMPLETED":
                self._status["last_error"] = "None"
                self._status["missing_range"] = "None — complete"
            elif run_state == "PARTIAL":
                self._status["last_error"] = "None"
                self._status["missing_range"] = _format_unavailable_ranges(
                    self._unavailable_ranges_run
                )
            elif run_state in ("FAILED", "COMPLETED_WITH_ERRORS", "CANCELLED"):
                self._status["error_line"] = self._simple_error or note
                self._status["last_error"] = self._last_error or note
                rem_list = ", ".join(self._failed_symbols[:4])
                rem_suffix = "…" if len(self._failed_symbols) > 4 else ""
                rem_hint = (
                    f"Next: Click Retry Failed to retry {rem_list}{rem_suffix} "
                    "without restarting completed symbols."
                    if self._failed_symbols
                    else (
                        "Cancelled by user — previously saved chunks remain intact."
                        if run_state == "CANCELLED"
                        else "Next: Click Retry Failed (or Download Data) to resume missing ranges."
                    )
                )
                detail_lines = [
                    line
                    for line in (
                        self._last_error,
                        *list(self._failed_symbol_errors.values())[:5],
                        f"DB coverage: {self._db_actual_bounds_str(self._run_symbols[0])}"
                        if len(self._run_symbols) == 1
                        else "",
                        rem_hint,
                    )
                    if line
                ]
                self._status["error_detail"] = " | ".join(dict.fromkeys(detail_lines))
                if self._broker_aborted:
                    self._broker_block = note
            if self._capture is not None:
                engine_module.log.removeHandler(self._capture)
                self._capture = None
        if self._progress is not None:
            self._progress(
                {
                    "kind": "done",
                    "mode": legacy_mode,
                    "run_state": run_state,
                    "note": note,
                }
            )

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if not self._busy or self._engine is None:
                return {"ok": False, "reason": "No download is running."}
            self._engine._abort = True  # existing engine abort flag
            self._cancel.set()
            self._cancel_acknowledged = True
            self._run_state = "CANCELLING"
            self._phase_label = "CANCELLING"
            self._mark_activity()
            for sym, row in self._symbol_states.items():
                if row.get("status") in ("Running", "Waiting", "Retrying"):
                    self._update_symbol_row_locked(sym, last_message="Cancelling…")
            self._status["run_state"] = "CANCELLING"
            self._status["phase_label"] = "CANCELLING"
            self._status["run_status"] = "CANCELLING"
            self._status["progress_note"] = (
                "Cancellation acknowledged — stopping remaining requests"
            )
            return {"ok": True, "cancel_acknowledged": True}

    # ── UI wires ─────────────────────────────────────────────────────────────

    def handle_wire(self, wire: str) -> dict[str, Any]:
        if wire == "dl:download":
            return self.start()
        if wire == "dl:retry-failed":
            return self.retry_failed()
        if wire == "dl:retry":
            return self.retry_remaining()
        if wire == "dl:cancel":
            return self.cancel()
        if wire == "dl:include-missing":
            return self.include_missing()
        if wire == "dl:discard-continuity":
            return self.discard_continuity()
        if wire.startswith("dl:sync-watchlists:"):
            raw = wire.split(":", 2)[-1]
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                return {"ok": False, "reason": "Invalid watchlist sync payload."}
            entries = payload.get("watchlists") if isinstance(payload, dict) else None
            active = payload.get("active_watchlist") if isinstance(payload, dict) else None
            if isinstance(entries, list):
                self.sync_watchlists(active, entries, preserve_custom=False)
            return {"ok": True}
        if wire == "dl:refresh":
            self.refresh_universe_from_catalog()
            self.refresh_broker_state()
            self._schedule_coverage(delay=0.05, probe=False)
            return {"ok": True}
        if wire == "dl:log-clear":
            with self._lock:
                # Clear ONLY UI log buffer; never touch SQLite DBs, checkpoints, or history.
                self._log.clear()
            return {"ok": True}
        with self._lock:
            if self._busy:
                return {
                    "ok": False,
                    "reason": "Conflicting control disabled while a download is active.",
                }
            if wire.startswith("dl:watchlist:"):
                name = wire.split(":", 2)[-1].strip()
                if name in self._watchlists:
                    self._apply_active_watchlist_locked(name, keep_selection=False)
                    self._persist_collector_selection_locked()
                    self._schedule_coverage()
            elif wire.startswith("dl:select:"):
                symbol = wire.split(":", 2)[-1].strip().upper()
                self._selection_generation += 1
                if symbol in self._selected:
                    self._selected.remove(symbol)
                elif symbol in self._universe or (
                    symbol
                    and self._verified_db_path(symbol)
                    and os.path.isfile(self._verified_db_path(symbol))
                ):
                    self._selected.append(symbol)
                self._selected.sort()
                self._persist_collector_selection_locked()
                self._remaining_symbols = []
                self._reset_idle_run_state_locked()
                self._schedule_coverage()
            elif wire == "dl:select-all":
                self._selection_generation += 1
                self._selected = list(self._universe)
                self._persist_collector_selection_locked()
                self._remaining_symbols = []
                self._reset_idle_run_state_locked()
                self._schedule_coverage()
            elif wire == "dl:clear-all":
                self._selection_generation += 1
                self._selected = []
                self._persist_collector_selection_locked()
                self._remaining_symbols = []
                self._reset_idle_run_state_locked()
                self._schedule_coverage()
            elif wire.startswith("dl:interval:"):
                try:
                    index = int(wire.rsplit(":", 1)[-1])
                    picked = self._interval_items[index]
                    candle_store.validate_base_write_interval(picked)
                    self._selection_generation += 1
                    self._interval = picked
                    self._remaining_symbols = []
                    self._reset_idle_run_state_locked()
                    self._schedule_coverage()
                except ValueError as exc:
                    msg = str(exc)
                    self._note(msg)
                    return {"ok": False, "reason": msg}
                except IndexError:
                    msg = (
                        f"Only {candle_store.BASE_STORE_INTERVAL} base interval is "
                        "supported in Phase 1 (higher timeframes derive from 15m)."
                    )
                    self._note(msg)
                    return {"ok": False, "reason": msg}
            elif wire.startswith("dl:quick:"):
                caption = wire.rsplit(":", 1)[-1].strip().upper()
                days = _QUICK_DAYS.get(caption)
                if days:
                    today = date.today()
                    self._apply_date_change_locked(
                        today - timedelta(days=days),
                        today,
                    )
                    self._schedule_coverage()
                else:
                    self._note(f"Unknown quick range {caption!r}; dates unchanged.")
            elif wire.startswith("dl:day:"):
                parts = wire.split(":")
                if len(parts) == 6:
                    field, raw_year, raw_month, raw_day = parts[2:]
                    try:
                        picked = date(int(raw_year), int(raw_month), int(raw_day))
                    except ValueError:
                        picked = None
                    if picked is not None and field in ("from", "to"):
                        if field == "from":
                            self._apply_date_change_locked(picked, self._to_date)
                        else:
                            self._apply_date_change_locked(self._from_date, picked)
                        self._schedule_coverage()
                    else:
                        self._note("Ignored invalid calendar date.")
            elif wire in ("dl:coverage", "dl:view-coverage"):
                self._populate_coverage_status()
        return {"ok": True}

    def _coverage_of(self, symbol: str, path: str) -> tuple[int, str, str, bool] | None:
        """Cached (COUNT, MIN, MAX, listing_verified) for one DB."""
        try:
            stat = os.stat(path)
            fingerprint = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None
        cached = self._coverage_cache.get(symbol)
        if cached is not None and cached[:2] == fingerprint:
            return cached[2]
        row: tuple[int, str, str, bool] | None = None
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            raw = conn.execute(
                "SELECT COUNT(*), MIN(candle_time), MAX(candle_time) FROM ohlcv"
            ).fetchone()
            if raw and int(raw[0] or 0) > 0 and isinstance(raw[1], str) and isinstance(raw[2], str):
                listing_verified = False
                try:
                    b = conn.execute(
                        "SELECT boundary_date, verified FROM history_boundaries "
                        "WHERE boundary_type='LISTING_START'"
                    ).fetchone()
                    if b and int(b[1] or 0) == 1 and str(b[0] or "") <= str(raw[1])[:10]:
                        listing_verified = True
                except sqlite3.Error:
                    listing_verified = False
                row = (int(raw[0]), str(raw[1]), str(raw[2]), listing_verified)
        except sqlite3.Error:
            row = None
        finally:
            if conn is not None:
                conn.close()
        self._coverage_cache[symbol] = (fingerprint[0], fingerprint[1], row)
        return row

    def _range_stats(
        self, symbol: str, path: str, start: datetime, end: datetime
    ) -> tuple[int, str, str] | None:
        """Cached (COUNT, MIN, MAX) for one DB restricted to ``start..end``.

        The coverage card and the post-run verification must describe the
        EXACT selected range — a database-wide ``COUNT(*)`` cannot prove that
        the rows belong to the requested symbol/interval/period.
        """
        try:
            stat = os.stat(path)
        except OSError:
            return None
        lo = start.strftime("%Y-%m-%d %H:%M:%S")
        hi = end.strftime("%Y-%m-%d %H:%M:%S")
        # One query can answer both facts when the requested window covers the
        # whole stored span: the range count is then the known total. Avoiding
        # the second SQLite pass keeps selection instant on loaded machines.
        whole = self._coverage_of(symbol, path)
        if whole is not None and whole[0] > 0 and whole[1] >= lo and whole[2] <= hi:
            return (whole[0], whole[1], whole[2])
        key = (symbol, stat.st_mtime_ns, stat.st_size, f"{lo}|{hi}")
        if key in self._range_cache:
            return self._range_cache[key]
        row: tuple[int, str, str] | None = None
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            raw = conn.execute(
                "SELECT COUNT(*), MIN(candle_time), MAX(candle_time) FROM ohlcv "
                "WHERE candle_time >= ? AND candle_time <= ?",
                (lo, hi),
            ).fetchone()
            if raw is not None:
                row = (int(raw[0] or 0), str(raw[1] or ""), str(raw[2] or ""))
        except sqlite3.Error:
            row = None
        finally:
            if conn is not None:
                conn.close()
        if len(self._range_cache) > 512:
            self._range_cache.clear()
        self._range_cache[key] = row
        return row

    def _range_coverage(
        self, symbol: str, path: str, start: datetime, end: datetime
    ) -> candle_store.RangeCoverage | None:
        """Cached exact closed-15m-slot coverage for ``symbol`` across ``start..end``."""
        try:
            stat = os.stat(path)
        except OSError:
            return None
        lo = start.strftime("%Y-%m-%d %H:%M:%S")
        hi = end.strftime("%Y-%m-%d %H:%M:%S")
        key = (symbol, stat.st_mtime_ns, stat.st_size, f"{lo}|{hi}")
        if key in self._range_cov_cache:
            return self._range_cov_cache[key]
        now_ist = engine_module.ist_now().replace(tzinfo=None)
        cov = candle_store.inspect_range_coverage(path, start, end, now_ist=now_ist)
        if len(self._range_cov_cache) > 512:
            self._range_cov_cache.clear()
        self._range_cov_cache[key] = cov
        return cov

    def _collect_selection_coverage(
        self,
        symbols_override: Sequence[str] | None = None,
        *,
        cap: broker_adapter.BrokerHistoryCapability | None = None,
    ) -> dict[str, Any]:
        """Separate requested, local, broker-downloadable, and unavailable ranges.

        The user's From/To dates are the only source of truth. Local DB facts and
        the dynamically proven broker capability are projected independently so
        an old local candle or a broker floor can never rewrite the request.
        """
        selection = list(symbols_override if symbols_override is not None else self._selected)
        requested_from, requested_to = self._requested_bounds()
        requested_label = _fmt_range(requested_from, requested_to)
        if cap is None:
            cap = self._resolve_capability(allow_network_probe=False)
        cap_proven = bool(
            cap is not None
            and cap.proven
            and cap.supported_from is not None
            and cap.supported_to is not None
        )
        overlap = (
            _overlap_bounds(
                requested_from,
                requested_to,
                cap.supported_from,
                cap.supported_to,
            )
            if cap_proven and cap is not None
            else None
        )
        if cap_proven and overlap is not None:
            downloadable_label = _fmt_range(*overlap)
            unavailable_parts = _subtract_segments(
                [(requested_from, requested_to)],
                overlap,
            )
            unavailable_label = "; ".join(_fmt_range(a, b) for a, b in unavailable_parts) or "None"
        elif cap_proven:
            downloadable_label = "None"
            unavailable_label = requested_label
        else:
            downloadable_label = "Broker availability unknown"
            unavailable_label = "Broker availability unknown"

        paths: list[tuple[str, str]] = []
        for symbol in selection:
            path = self._verified_db_path(symbol)
            if path and os.path.isfile(path):
                paths.append((symbol, path))
        total_dbs = len(paths)
        large_selection = len(selection) > _EXACT_SCAN_THRESHOLD
        sampled = large_selection and total_dbs > _COVERAGE_SAMPLE_LIMIT
        sample_paths = paths[:_COVERAGE_SAMPLE_LIMIT] if sampled else paths
        by_symbol: dict[str, tuple[int, str, str, bool]] = {}
        if sample_paths:
            with ThreadPoolExecutor(max_workers=min(8, len(sample_paths))) as pool:
                for sym_item, item in zip(
                    (p[0] for p in sample_paths),
                    pool.map(lambda pair: self._coverage_of(*pair), sample_paths),
                    strict=True,
                ):
                    if item is not None:
                        by_symbol[sym_item] = item

        # Exact-range statistics for the effective target: the broker-supported
        # window when that is proven, otherwise the user's own request. These
        # rows — never a database-wide COUNT — are what the coverage card and
        # the post-run verification report.
        effective_from, effective_to = (
            overlap if (cap_proven and overlap is not None) else (requested_from, requested_to)
        )
        range_by_symbol: dict[str, tuple[int, str, str]] = {}
        range_cov_by_symbol: dict[str, candle_store.RangeCoverage] = {}
        if sample_paths:
            with ThreadPoolExecutor(max_workers=min(8, len(sample_paths))) as pool:

                def _scan_pair(
                    pair: tuple[str, str],
                ) -> tuple[tuple[int, str, str] | None, candle_store.RangeCoverage | None]:
                    rs = self._range_stats(pair[0], pair[1], effective_from, effective_to)
                    rc = (
                        None
                        if sampled
                        else self._range_coverage(pair[0], pair[1], requested_from, requested_to)
                    )
                    return rs, rc

                for sym_item, (rs_item, rc_item) in zip(
                    (p[0] for p in sample_paths),
                    pool.map(_scan_pair, sample_paths),
                    strict=True,
                ):
                    if rs_item is not None:
                        range_by_symbol[sym_item] = rs_item
                    if rc_item is not None:
                        range_cov_by_symbol[sym_item] = rc_item
        stats_list = list(by_symbol.values())
        range_stats_list = [s for s in range_by_symbol.values() if s[0] > 0]
        total_rows = sum(s[0] for s in range_stats_list)
        db_total_rows = sum(s[0] for s in stats_list)
        # The stored span describes what the DB holds for this symbol/interval
        # (the coverage card's "Saved locally"). The selected-range row count
        # above is a separate fact and must never be a database-wide total.
        first_ts = min((s[1] for s in stats_list), default="")
        last_ts = max((s[2] for s in stats_list), default="")
        all_head_verified = bool(stats_list) and all(s[3] for s in stats_list)

        remaining_symbols: list[str] = []
        missing_symbols: list[str] = []
        remaining_td_total = 0
        remaining_slots_total = 0
        unavailable_missing = False
        if not sampled:
            now_ist = engine_module.ist_now().replace(tzinfo=None)
            absent_cov: candle_store.RangeCoverage | None = None
            for sym in selection:
                cov_item = range_cov_by_symbol.get(sym)
                if cov_item is None:
                    path_item = self._verified_db_path(sym)
                    if path_item and os.path.isfile(path_item):
                        cov_item = self._range_coverage(
                            sym, path_item, requested_from, requested_to
                        )
                if cov_item is None:
                    if absent_cov is None:
                        absent_cov = candle_store.inspect_range_coverage(
                            Path(self._data_dir) / "__absent__.db",
                            requested_from,
                            requested_to,
                            now_ist=now_ist,
                        )
                    cov_item = absent_cov
                missing = list(cov_item.missing_ranges)
                if missing:
                    missing_symbols.append(sym)
                if cap_proven:
                    if overlap is not None:
                        downloadable_missing = _intersect_segments(missing, overlap)
                        unavailable_missing_parts = _subtract_segments(missing, overlap)
                    else:
                        downloadable_missing = []
                        unavailable_missing_parts = missing
                else:
                    downloadable_missing = missing
                    unavailable_missing_parts = []
                if downloadable_missing:
                    remaining_symbols.append(sym)
                    if not cap_proven or (
                        overlap is not None and overlap == (requested_from, requested_to)
                    ):
                        dl_slots = cov_item.missing_slots
                    elif overlap is not None:
                        lo_s = overlap[0].strftime("%Y-%m-%d %H:%M:%S")
                        hi_s = overlap[1].strftime("%Y-%m-%d %H:%M:%S")
                        dl_slots = tuple(s for s in cov_item.missing_slots if lo_s <= s <= hi_s)
                    else:
                        dl_slots = ()
                    remaining_slots_total += len(dl_slots)
                    remaining_td_total += len({s[:10] for s in dl_slots})
                if unavailable_missing_parts:
                    unavailable_missing = True

        remaining_rows = int(remaining_slots_total)
        if sampled:
            remaining_label = "Derived per symbol on start"
        elif remaining_rows > 0:
            remaining_label = f"{remaining_rows:,} ({int(remaining_td_total):,} trading day(s))"
        else:
            remaining_label = "0"

        if not stats_list:
            local_label = "No local candles"
        else:
            first_dt = engine_module.parse_dt(first_ts)
            last_dt = engine_module.parse_dt(last_ts)
            if first_dt is None or last_dt is None:
                local_label = "No local candles"
            elif len(selection) == 1:
                local_label = _fmt_range(first_dt, last_dt)
            else:
                suffix = (
                    f" (sample: first {len(sample_paths)} of {total_dbs} DBs)"
                    if sampled
                    else f" (min–max across {len(selection)} symbols)"
                )
                local_label = _fmt_range(first_dt, last_dt) + suffix
            if not range_stats_list:
                local_label += f" · 0 candles in selected range (DB total: {db_total_rows:,})"

        broker_known = bool(cap_proven)
        broker_reason = str(getattr(cap, "reason", "") or "").strip()
        broker_action = (
            ""
            if broker_known
            else (
                "Broker availability unknown — connect the broker in SYSTEM, then "
                "click Check Coverage to verify what history it can serve."
            )
        )

        if len(selection) == 1:
            single_path = self._verified_db_path(selection[0])
            target_path = single_path or self._data_dir
        else:
            target_path = self._data_dir
        db_source = self._db_source_label(target_path)
        return {
            "requested_from": requested_from,
            "requested_to": requested_to,
            "requested_label": requested_label,
            "effective_from": effective_from,
            "effective_to": effective_to,
            "capability": cap,
            "capability_proven": cap_proven,
            "capability_reason": broker_reason,
            "broker_known": broker_known,
            "broker_reason": broker_reason,
            "broker_action": broker_action,
            "downloadable_label": downloadable_label,
            "unavailable_label": unavailable_label,
            "local_label": local_label,
            "total_dbs": total_dbs,
            "sampled": sampled,
            "sample_count": len(sample_paths),
            "total_rows": total_rows,
            "db_total_rows": db_total_rows,
            "range_rows": total_rows,
            "first_ts": first_ts,
            "last_ts": last_ts,
            "head_verified": all_head_verified,
            "db_source": db_source,
            "large_selection": large_selection,
            "remaining_symbols": remaining_symbols,
            "missing_symbols": missing_symbols,
            "remaining_rows": remaining_rows,
            "remaining_rows_label": remaining_label,
            "remaining_td_total": int(remaining_td_total),
            "missing_td_total": int(remaining_td_total),
            "has_missing": bool(missing_symbols),
            "has_unavailable_missing": unavailable_missing,
            "no_downloadable_range": cap_proven and overlap is None,
        }

    def _populate_coverage_status(self, *, probe: bool = True) -> None:
        """Project local coverage immediately, then probe the broker off-thread.

        The old implementation called the broker capability probe while holding
        the service lock, so the panel (and every progress event) waited for a
        network round-trip before showing anything. Local facts are cheap and
        are shown at once; the broker answer arrives asynchronously.
        """
        if not self._selected:
            self._coverage_verified = False
            self._verification_note = ""
            self._status["mode"] = "coverage"
            self._status["cov_symbol"] = "None selected"
            self._status["cov_interval"] = self._interval
            self._status["cov_range"] = f"DB source: {self._db_source_label(self._data_dir)}"
            self._status["cov_coverage"] = "Select at least one stock to check coverage."
            self._status["cov_rows"] = "0 candles in range"
            self._status["broker_known"] = False
            self._status["broker_action"] = ""
            self._status["next_action"] = "Select at least one stock."
            self._coverage_required = False
            self._note("Select at least one stock to check coverage.")
            return
        probe_symbol = self._selected[0]
        cap = self._resolve_capability(
            allow_network_probe=False,
            probe_symbol=probe_symbol,
        )
        self._project_coverage_locked(cap, probe=probe)
        if probe and not bool(getattr(cap, "proven", False)) and not self._broker_probe_pending:
            self._broker_probe_pending = True
            thread = threading.Thread(
                target=self._probe_coverage_capability,
                args=(probe_symbol, self._selection_generation),
                name="historical-download-coverage-probe",
                daemon=True,
            )
            thread.start()

    def _project_coverage_locked(
        self,
        cap: broker_adapter.BrokerHistoryCapability | None,
        *,
        probe: bool,
        reset_verification: bool = True,
        cov: dict[str, Any] | None = None,
    ) -> None:
        if cov is None:
            cov = self._collect_selection_coverage(cap=cap)
        self._last_coverage = cov
        self._coverage_key = (
            tuple(self._selected),
            self._interval,
            self._from_date,
            self._to_date,
            self._selection_generation,
        )
        # An explicit Check Coverage describes the CURRENT selection/range and
        # retires any previous run's verification. A late async broker answer
        # must not erase the verification of a run that finished meanwhile.
        if reset_verification:
            self._coverage_verified = False
            self._verification_note = ""
        selected_count = len(self._selected)
        sym_label = (
            self._selected[0]
            if selected_count == 1
            else f"{selected_count} selected (first: {self._selected[0]})"
        )
        rows_label = f"{cov['total_rows']:,} candles in selected range"
        if cov["sampled"]:
            rows_label += f" (first {cov['sample_count']} of {cov['total_dbs']} DBs)"
        cov_text = f"Saved locally: {cov['local_label']} | Remaining: {cov['remaining_rows_label']}"
        next_action = ""
        if candle_policy.exclusion_notice() and not candle_policy.has_eligible_day(
            *self._requested_bounds()
        ):
            next_action = "No data downloaded for the excluded session."
        elif cov["broker_action"]:
            next_action = cov["broker_action"]
        elif cov["has_missing"]:
            next_action = "Next: click Download Data to fetch the remaining range."
        else:
            next_action = "Coverage check complete — local data already covers the selection."
        if probe:
            self._status["progress_note"] = "Checking broker availability…"
        self._status["mode"] = "coverage"
        self._status["cov_symbol"] = sym_label
        self._status["cov_interval"] = self._interval
        self._status["cov_range"] = (
            f"Requested: {cov['requested_label']} | "
            f"Downloadable from broker: {cov['downloadable_label']} | "
            f"Unavailable from broker: {cov['unavailable_label']}"
        )
        self._status["cov_coverage"] = cov_text
        self._status["cov_rows"] = rows_label
        self._status["broker_known"] = cov["broker_known"]
        self._status["broker_action"] = cov["broker_action"]
        self._status["next_action"] = next_action
        self._coverage_required = bool(self._date_error)
        self._note(
            f"[Coverage] {sym_label} [{self._interval}] | requested "
            f"{cov['requested_label']} | saved {cov['local_label']} | "
            f"downloadable {cov['downloadable_label']} | "
            f"unavailable {cov['unavailable_label']} | {rows_label}"
        )

    def _probe_coverage_capability(self, probe_symbol: str, generation: int = -1) -> None:
        """Resolve broker history capability off the command thread."""
        try:
            cap = self._resolve_capability(
                allow_network_probe=True,
                probe_symbol=probe_symbol,
            )
            with self._lock:
                # A date change, a new selection, or a running job supersedes
                # this probe; never overwrite newer state with an older answer.
                if generation >= 0 and generation != self._selection_generation:
                    return
                if self._busy or not self._selected or self._coverage_required:
                    return
                if self._selected[0] != probe_symbol:
                    return
                # A terminal outcome (notably a failed start because no broker
                # is connected) is authoritative. A late capability answer may
                # not repaint it as a coverage panel — that broke the
                # "failed" contract only when the probe landed after start().
                if self._broker_block or self._run_state in {
                    "FAILED",
                    "CANCELLED",
                    "COMPLETED",
                    "COMPLETED_WITH_ERRORS",
                    "PARTIAL",
                }:
                    return
                self._project_coverage_locked(cap, probe=False, reset_verification=False)
        except Exception as exc:  # broker probe must never crash the service
            with self._lock:
                self._status["broker_action"] = (
                    f"Broker availability check failed: {exc}. Click Check Coverage to retry."
                )
        finally:
            with self._lock:
                self._broker_probe_pending = False
            if self._progress is not None:
                self._progress({"kind": "coverage_ready"})

    def _coverage_text(self, cov: dict[str, Any] | None = None) -> str:
        """Read-only projection of the four independent range facts."""
        if not self._selected:
            return "Select stocks to see requested, local, and broker coverage."
        info = cov if cov is not None else self._collect_selection_coverage()
        return (
            f"Requested {info['requested_label']}; saved locally {info['local_label']}; "
            f"downloadable from broker {info['downloadable_label']}; "
            f"unavailable from broker {info['unavailable_label']}; "
            f"remaining {info['remaining_rows_label']}."
        )

    # ── snapshot (exact contract consumed by apply_download_snapshot) ────────

    @staticmethod
    def _empty_status() -> dict[str, Any]:
        return {
            "mode": "idle",
            "run_state": "IDLE",
            "phase_label": "IDLE",
            "cancel_acknowledged": False,
            "run_broker": "",
            "run_status": "IDLE",
            "run_symbol": "",
            "run_interval": "",
            "run_range": "",
            "run_chunk": "",
            "chunk_label": "",
            "run_rows": "0",
            "run_coverage": "",
            "watchlist_label": "",
            "symbols_progress": "",
            "local_coverage": "",
            "missing_range": "",
            "saved_rows": "",
            "rate_limit_status": "Normal",
            "last_error": "None",
            "simple_error": "",
            "failed_count": 0,
            "failed_symbols_text": "",
            "broker_requests": 0,
            "progress_pct": 0.0,
            "overall_pct": 0.0,
            "chunk_pct": 0.0,
            "current_date_range": "",
            "speed_text": "—",
            "last_activity_at": "—",
            "no_progress_s": 0,
            "stall_note": "",
            "progress_note": "",
            "perf_rows": "",
            "perf_elapsed": "",
            "perf_eta": "",
            "perf_size": "",
            "complete_status": "",
            "complete_rows": "",
            "complete_coverage": "",
            "complete_duration": "",
            "complete_size": "",
            "error_line": "",
            "error_detail": "",
            "cov_symbol": "",
            "cov_interval": "",
            "cov_range": "",
            "cov_coverage": "",
            "cov_rows": "",
            "broker_known": False,
            "broker_action": "",
            "next_action": "",
            "coverage_verified": False,
            "verification_note": "",
            "range_rows": "",
            "db_total_rows": "",
            "exclusion_notice": "",
        }

    def snapshot(self, *, fast: bool = False) -> dict[str, Any]:
        with self._lock:
            status = dict(self._status)
            universe = list(self._universe)
            selected = list(self._selected)
            with_candles = sorted(self._candle_symbols())
            missing = [symbol for symbol in universe if symbol not in set(with_candles)]
            source = self._universe_source
            catalog_error = self._universe_error
            active_job = self._run_state in ("RUNNING", "CANCELLING") or bool(self._busy)
            if selected:
                # While a job runs, the 400 ms snapshot poll must never re-scan
                # the candle DBs: the worker owns those files and the live
                # counters already arrive as structured events. Reuse the last
                # authoritative projection instead. Idle polls reuse it too
                # until its inputs (selection/interval/dates/generation) change.
                cov_key = (
                    tuple(selected),
                    self._interval,
                    self._from_date,
                    self._to_date,
                    self._selection_generation,
                )
                if self._last_coverage is not None and (
                    active_job or self._coverage_key == cov_key
                ):
                    cov = self._last_coverage
                elif fast:
                    cov = None
                else:
                    cov = self._collect_selection_coverage()
                    # First view after a change: paint the local coverage
                    # immediately so the panel never shows an empty card while
                    # the debounced refresh is pending. The broker probe stays
                    # off-thread; this only reuses the scan just performed.
                    if (
                        not active_job
                        and self._run_state == "IDLE"
                        and self._status.get("mode") in ("idle", "coverage")
                    ):
                        self._project_coverage_locked(
                            None, probe=False, reset_verification=False, cov=cov
                        )
                        cov = self._last_coverage or cov
                        # The projection wrote into the authoritative status
                        # dict; refresh the local copy returned by this call.
                        status = dict(self._status)
                    else:
                        self._last_coverage = cov
                        self._coverage_key = cov_key
            else:
                cov = None

            no_downloadable_msg = ""
            if cov is not None and cov.get("no_downloadable_range") and not active_job:
                broker_name = (self._broker_id or self._active_broker_hint() or "broker").upper()
                no_downloadable_msg = (
                    f"No downloadable range available from {broker_name}. Local data is unchanged."
                )
            if not universe:
                error = catalog_error or (
                    f"Watchlist {self._watchlist_name!r} has no symbols."
                    if self._watchlist_synced
                    else "NSE instrument master unavailable"
                )
            elif active_job:
                error = self._date_error or self._broker_block or ""
            elif self._run_state == "AWAITING_APPROVAL":
                # The proposal itself explains the state; the primary action
                # (include missing period) must stay enabled.
                error = ""
            else:
                error = (
                    self._date_error
                    or self._broker_block
                    or ("" if selected else "Select at least one stock.")
                    or no_downloadable_msg
                )
            universe_text = (
                f"{len(universe)} in watchlist · {len(with_candles)} with local DB · "
                f"{len(missing)} without DB"
                if self._watchlist_synced
                else f"{len(universe)} available · {len(with_candles)} with candles · "
                f"{len(missing)} need download"
            )
            if universe and catalog_error:
                universe_text += f" — {catalog_error}"
            plan_rows = f"{cov['total_rows']:,} saved" if cov is not None else ""
            saved_rows_total = f"{cov['total_rows']:,}" if cov is not None else "0"
            if cov is None and fast and selected:
                db_count = sum(1 for sym in selected if sym in with_candles)
                req_range = f"{self._from_display} → {self._to_display}"
                local_cov_str = f"{db_count}/{len(selected)} DBs present (scanning on open)"
                downloadable_str = "Broker availability unknown (not probed)"
                unavailable_str = "Pending scan"
                remaining_rows_str = ""
                missing_syms_summary = f"{len(selected)} selected"
                rem_syms_str = "Pending coverage scan"
            elif cov is None:
                req_range = "Select stocks to calculate"
                local_cov_str = "Select stocks"
                downloadable_str = "Select stocks"
                unavailable_str = "Select stocks"
                remaining_rows_str = ""
                missing_syms_summary = f"0 of {len(universe)}"
                rem_syms_str = f"0 selected of {len(universe)}"
            else:
                req_range = cov["requested_label"]
                local_cov_str = cov["local_label"]
                downloadable_str = cov["downloadable_label"]
                unavailable_str = cov["unavailable_label"]
                remaining_rows_str = cov["remaining_rows_label"]
                if cov["sampled"]:
                    missing_syms_summary = f"{len(selected)} selected"
                    rem_syms_str = "Derived per symbol on start"
                else:
                    missing_syms_summary = _format_count_preview(cov["missing_symbols"])
                    rem_syms_str = (
                        f"{len(cov['remaining_symbols'])} remaining"
                        if cov["remaining_symbols"]
                        else "0 remaining"
                    )
            watchlist_label = f"{self._watchlist_name} ({len(universe)} symbols)"
            symbols_summary = f"{len(selected)} selected of {len(universe)}"
            plan = {
                "stocks": str(len(selected)),
                "interval": self._interval,
                "range": req_range,
                "days": (
                    str(cov["remaining_td_total"]) if cov is not None and not cov["sampled"] else ""
                ),
                "rows": plan_rows,
                "universe": universe_text,
                "error": error,
            }

            no_progress_s = 0
            stall_note = ""
            display_phase = self._phase_label
            if active_job and self._last_activity_mono > 0:
                no_progress_s = int(max(0.0, time.monotonic() - self._last_activity_mono))
                if no_progress_s >= 2:
                    stall_note = f"No progress for {no_progress_s} seconds"
                    if self._run_state == "RUNNING" and display_phase == "RUNNING":
                        display_phase = "WAITING FOR BROKER"

            symbol_rows: list[dict[str, str]] = []
            order_syms = list(self._run_symbols) if self._run_symbols else list(selected)
            for sym in order_syms:
                entry = dict(
                    self._symbol_states.get(
                        sym,
                        {
                            "symbol": sym,
                            "status": "Pending",
                            "rows": "0",
                            "progress": "0%",
                            "last_message": "Ready",
                        },
                    )
                )
                if no_progress_s >= 2 and entry.get("status") == "Running":
                    entry["status"] = "Waiting"
                    entry["last_message"] = stall_note
                symbol_rows.append(entry)

            total_run = len(self._run_symbols) if self._run_symbols else len(selected)
            completed_cnt = len(self._completed_symbols)
            failed_cnt = len(self._failed_symbols)
            failed_syms_text = ", ".join(self._failed_symbols) if self._failed_symbols else "None"
            failed_overview = _format_count_preview(self._failed_symbols)

            simple_err = self._simple_error
            if not simple_err and self._run_state in ("FAILED", "COMPLETED_WITH_ERRORS"):
                simple_err = self._last_error or status.get("error_line") or ""

            status["run_state"] = self._run_state
            status["phase_label"] = display_phase
            status["exclusion_notice"] = candle_policy.exclusion_notice()
            status["cancel_acknowledged"] = self._cancel_acknowledged
            status["overall_pct"] = self._overall_pct
            status["chunk_pct"] = self._chunk_pct
            status["progress_pct"] = (
                100.0
                if self._run_state == "COMPLETED"
                else (
                    self._overall_pct
                    if active_job
                    else status.get("progress_pct", self._overall_pct)
                )
            )
            status["current_date_range"] = self._current_date_range or req_range
            status["speed_text"] = self._speed_text
            status["last_activity_at"] = (
                f"{self._last_activity_at} ({stall_note})"
                if (self._last_activity_at and stall_note)
                else (stall_note or self._last_activity_at or "—")
            )
            status["no_progress_s"] = no_progress_s
            status["stall_note"] = stall_note
            status["failed_count"] = failed_cnt
            status["failed_symbols_text"] = failed_syms_text
            status["failed_overview"] = failed_overview
            status["simple_error"] = simple_err
            status["symbols_completed_text"] = f"{completed_cnt} / {total_run}"
            status["missing_symbols_text"] = missing_syms_summary
            status["saved_rows"] = (
                status.get("saved_rows")
                if (active_job and status.get("saved_rows"))
                else saved_rows_total
            )
            status["range_rows"] = saved_rows_total
            status["db_total_rows"] = (
                f"{cov['db_total_rows']:,}"
                + (f" (sample {cov['sample_count']}/{cov['total_dbs']})" if cov["sampled"] else "")
                if cov is not None
                else "0"
            )
            status["coverage_verified"] = self._coverage_verified
            status["verification_note"] = self._verification_note
            if cov is not None:
                status["broker_known"] = cov["broker_known"]
                if not status.get("broker_action"):
                    status["broker_action"] = cov["broker_action"]
            if not status.get("next_action"):
                status["next_action"] = (
                    cov["broker_action"]
                    if cov is not None and cov["broker_action"]
                    else (
                        "Next: click Download Data to fetch the remaining range."
                        if cov is not None and cov["has_missing"]
                        else ""
                    )
                )
            if not status.get("watchlist_label"):
                status["watchlist_label"] = watchlist_label
            if not status.get("rate_limit_status"):
                status["rate_limit_status"] = self._rate_limit_status
            if not status.get("last_error"):
                status["last_error"] = self._last_error or "None"
            return {
                "busy": self._busy,
                "run_state": self._run_state,
                "phase_label": display_phase,
                "cancel_acknowledged": self._cancel_acknowledged,
                "watchlist_name": self._watchlist_name,
                "watchlist_label": watchlist_label,
                "watchlists": list(self._watchlist_order),
                "watchlist_synced": self._watchlist_synced,
                "symbols_summary": symbols_summary,
                "requested_range": req_range,
                "local_coverage": local_cov_str,
                "downloadable_from_broker": downloadable_str,
                "unavailable_from_broker": unavailable_str,
                "remaining_rows": remaining_rows_str,
                "missing_range": downloadable_str,
                "missing_rows": remaining_rows_str,
                "missing_symbols_text": missing_syms_summary,
                "remaining_symbols_text": rem_syms_str,
                "interval_items": list(self._interval_items),
                "interval_index": max(0, self._interval_items.index(self._interval)),
                "universe": universe,
                "selected": selected,
                "with_candles": with_candles,
                "missing_candles": missing,
                "remaining_symbols": list(self._remaining_symbols),
                "failed_symbols": list(self._failed_symbols),
                "symbol_rows": symbol_rows,
                "broker_requests": self._last_broker_requests,
                "universe_source": source,
                "universe_error": catalog_error,
                "from_display": self._from_display,
                "to_display": self._to_display,
                "calendar": {
                    "from": {
                        "year": self._from_date.year,
                        "month": self._from_date.month,
                        "day": self._from_date.day,
                    },
                    "to": {
                        "year": self._to_date.year,
                        "month": self._to_date.month,
                        "day": self._to_date.day,
                    },
                },
                "plan": plan,
                "status": status,
                "log": list(self._log),
                "coverage_loading": bool(
                    self._coverage_scanning or (fast and bool(selected) and cov is None)
                ),
            }


__all__ = ["HistoricalDownloadService"]
