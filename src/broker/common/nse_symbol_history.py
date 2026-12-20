"""Targeted, cached historical NSE equity series-transition discovery.

Uses official public NSE Capital Market BhavCopy archives (never broker candle
APIs, never authenticated calls, never downloads years of archives at startup):

- UDiFF format (>= 2024-07-08):
  ``https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{YYYYMMDD}_F_0000.csv.zip``
- Legacy format (< 2024-07-08):
  ``https://nsearchives.nseindia.com/content/historical/EQUITIES/{YYYY}/{MMM}/cm{DD}{MMM}{YYYY}bhav.csv.zip``

Matching is strictly by exchange (``NSE``) and verified ``ISIN``, supporting:
- ``EQ`` <-> ``BE`` / ``BZ`` / ``SM`` / ``ST`` transitions
- Multiple transitions inside a window (via optional ``anchor_dates``)
- Verified symbol renames carrying the same ISIN

All metadata lives in one disposable, atomically updated JSON cache file shared
across every stock — never a second candle database.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import os
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from broker.interfaces.historical import current_abort_controller, is_current_aborted

logger = logging.getLogger(__name__)

SUPPORTED_HISTORY_SERIES: tuple[str, ...] = ("EQ", "BE", "BZ", "SM", "ST")
_ALLOWED_SERIES = frozenset(SUPPORTED_HISTORY_SERIES)
_SERIES_RANK = {s: i for i, s in enumerate(SUPPORTED_HISTORY_SERIES)}

UDIFF_START_DATE = date(2024, 7, 8)
MAX_ARCHIVE_FETCHES_PER_CALL = 24
MAX_CACHED_DATES = 128
ARCHIVE_TIMEOUT_S = 10.0

_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_CACHE_VERSION = 1
_CACHE_KIND = "vayren.nse_bhavcopy_series_cache"
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

DaySnapshot = dict[str, tuple[str, str]]  # isin -> (bare_symbol, series)
DayFetcher = Callable[[date], DaySnapshot | None]


def bhavcopy_url_for_date(day: date) -> str:
    """Return the official public NSE CM BhavCopy URL for ``day``."""
    if day >= UDIFF_START_DATE:
        return (
            "https://nsearchives.nseindia.com/content/cm/"
            f"BhavCopy_NSE_CM_0_0_0_{day.strftime('%Y%m%d')}_F_0000.csv.zip"
        )
    mon = _MONTHS[day.month - 1]
    return (
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/"
        f"{day.year}/{mon}/cm{day.day:02d}{mon}{day.year}bhav.csv.zip"
    )


def parse_bhavcopy_zip(raw_zip: bytes) -> DaySnapshot:
    """Parse an official NSE CM BhavCopy zip into ``{ISIN: (symbol, series)}``.

    Filters strictly to ``SUPPORTED_HISTORY_SERIES`` (dropping block-deal ``BL``,
    bonds, ETFs, etc.) and refuses conflicting symbols or ambiguous entries for
    the same ISIN on the same day.
    """
    candidates: dict[str, list[tuple[str, str]]] = {}
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")] or zf.namelist()
        if not csv_names:
            return {}
        with zf.open(csv_names[0]) as fh:
            reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"))
            for row in reader:
                if not row:
                    continue
                isin = str(row.get("ISIN") or "").strip().upper()
                sym = str(row.get("TckrSymb") or row.get("SYMBOL") or "").strip().upper()
                series = str(row.get("SctySrs") or row.get("SERIES") or "").strip().upper()
                if not isin or not sym or series not in _ALLOWED_SERIES:
                    continue
                if isin in ("NONE", "NULL", "N/A", "-"):
                    continue
                candidates.setdefault(isin, []).append((sym, series))

    out: DaySnapshot = {}
    for isin, rows in candidates.items():
        unique_pairs = sorted(set(rows), key=lambda pair: (_SERIES_RANK.get(pair[1], 99), pair[0]))
        syms = {p[0] for p in unique_pairs}
        if len(syms) > 1:
            # Conflicting ticker symbols for the same ISIN on one day: never guess.
            logger.warning("BhavCopy ISIN conflict isin=%s pairs=%s", isin, unique_pairs)
            continue
        out[isin] = unique_pairs[0]
    return out


def fetch_bhavcopy_day(
    day: date,
    *,
    timeout_s: float = ARCHIVE_TIMEOUT_S,
    should_abort: Callable[[], bool] | None = None,
) -> DaySnapshot | None:
    """Download and parse one official NSE BhavCopy archive (abort-aware)."""
    if (should_abort is not None and should_abort()) or is_current_aborted():
        raise InterruptedError("Historical series lookup cancelled")
    if "PYTEST_CURRENT_TEST" in os.environ:
        # Offline test isolation: unit tests must inject fetch_day or transition_discoverer.
        return None
    url = bhavcopy_url_for_date(day)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    ctrl = current_abort_controller()
    resp_ref: list[Any] = []
    token = -1
    if ctrl is not None:

        def _close_resp() -> None:
            for item in list(resp_ref):
                with contextlib.suppress(Exception):
                    item.close()

        token = ctrl.register_closer(_close_resp)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_ref.append(resp)
            if (should_abort is not None and should_abort()) or is_current_aborted():
                raise InterruptedError("Historical series lookup cancelled")
            raw = resp.read()
        return parse_bhavcopy_zip(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        logger.warning("NSE BhavCopy HTTP %s for %s", exc.code, day.isoformat())
        return None
    except InterruptedError:
        raise
    except Exception as exc:
        if (should_abort is not None and should_abort()) or is_current_aborted():
            raise InterruptedError("Historical series lookup cancelled") from exc
        logger.warning("NSE BhavCopy fetch failed date=%s err=%s", day.isoformat(), exc)
        return None
    finally:
        if ctrl is not None:
            ctrl.unregister_closer(token)


def default_cache_path() -> Path | None:
    """Resolve disposable shared cache path inside ``VAYREN_DATA_DIR`` when set."""
    data_dir = os.environ.get("VAYREN_DATA_DIR", "").strip()
    if not data_dir:
        return None
    return Path(data_dir) / "cache" / "nse_bhavcopy_series_cache.json"


class SeriesTransitionCache:
    """Shared in-memory + atomic JSON cache of NSE BhavCopy ``{ISIN: (sym, series)}``."""

    def __init__(
        self, cache_path: Path | None = None, *, max_dates: int = MAX_CACHED_DATES
    ) -> None:
        self._cache_path = cache_path
        self._max_dates = max(8, int(max_dates))
        self._lock = threading.Lock()
        self._loaded = False
        self._days: dict[str, DaySnapshot] = {}
        self._missing: set[str] = set()
        self._transitions: dict[str, list[dict[str, str]]] = {}
        self._dirty = False

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        path = self._cache_path
        if path is None or not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if (
            not isinstance(payload, dict)
            or payload.get("kind") != _CACHE_KIND
            or int(payload.get("version") or 0) != _CACHE_VERSION
        ):
            return
        raw_days = payload.get("days")
        if isinstance(raw_days, dict):
            for iso, snap in raw_days.items():
                if not isinstance(snap, dict):
                    continue
                parsed: DaySnapshot = {}
                for isin, pair in snap.items():
                    if (
                        isinstance(pair, (list, tuple))
                        and len(pair) == 2
                        and isinstance(pair[0], str)
                        and isinstance(pair[1], str)
                    ):
                        parsed[str(isin).upper()] = (pair[0].upper(), pair[1].upper())
                if parsed:
                    self._days[str(iso)] = parsed
        raw_missing = payload.get("missing")
        if isinstance(raw_missing, list):
            self._missing = {str(d) for d in raw_missing if isinstance(d, str)}
        raw_trans = payload.get("transitions")
        if isinstance(raw_trans, dict):
            for isin, items in raw_trans.items():
                if not isinstance(items, list):
                    continue
                clean_items = [
                    {str(k): str(v) for k, v in item.items()}
                    for item in items
                    if isinstance(item, dict)
                    and str(item.get("exchange") or "NSE").upper() == "NSE"
                    and str(item.get("venue_symbol") or "").strip()
                    and str(item.get("from_date") or "").strip()
                    and str(item.get("to_date") or "").strip()
                ]
                if clean_items:
                    self._transitions[str(isin).upper()] = clean_items

    def put_verified_transitions(self, isin: str, records: Sequence[dict[str, str]]) -> None:
        """Store verified same-ISIN NSE transition records in the shared cache."""
        clean_isin = str(isin or "").strip().upper()
        if not clean_isin:
            return
        clean_recs: list[dict[str, str]] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            exch = str(rec.get("exchange") or "NSE").strip().upper()
            r_isin = str(rec.get("isin") or clean_isin).strip().upper()
            venue = str(rec.get("venue_symbol") or "").strip().upper()
            f_d = str(rec.get("from_date") or "").strip()
            t_d = str(rec.get("to_date") or "").strip()
            if exch != "NSE" or r_isin != clean_isin or not venue or not f_d or not t_d:
                continue
            try:
                if date.fromisoformat(f_d) > date.fromisoformat(t_d):
                    continue
            except ValueError:
                continue
            item = {str(k): str(v) for k, v in rec.items()}
            item["exchange"] = "NSE"
            item["isin"] = clean_isin
            item["venue_symbol"] = venue
            item["from_date"] = f_d
            item["to_date"] = t_d
            clean_recs.append(item)
        if not clean_recs:
            return
        clean_recs.sort(key=lambda r: (r["from_date"], r["to_date"]))
        with self._lock:
            self._ensure_loaded_locked()
            self._transitions[clean_isin] = clean_recs
            self._dirty = True

    def get_verified_transitions(
        self, isin: str, start_date: date, end_date: date
    ) -> list[dict[str, str]]:
        """Return cached verified transition records covering ``[start_date, end_date]``."""
        clean_isin = str(isin or "").strip().upper()
        if not clean_isin:
            return []
        with self._lock:
            self._ensure_loaded_locked()
            items = self._transitions.get(clean_isin) or []
            if not items:
                return []
            # Only return ledger records that cover the requested span continuously.
            spans: list[tuple[date, date, dict[str, str]]] = []
            for rec in items:
                try:
                    s_d = date.fromisoformat(rec["from_date"])
                    e_d = date.fromisoformat(rec["to_date"])
                except (KeyError, ValueError):
                    return []
                spans.append((s_d, e_d, rec))
            spans.sort(key=lambda t: (t[0], t[1]))
            if spans[0][0] > start_date or spans[-1][1] < end_date:
                return []
            for prev, nxt in zip(spans, spans[1:], strict=False):
                if nxt[0] > prev[1] + timedelta(days=4) or nxt[0] <= prev[1]:
                    return []
            clipped: list[dict[str, str]] = []
            for s_d, e_d, rec in spans:
                lo_d = max(s_d, start_date)
                hi_d = min(e_d, end_date)
                if lo_d <= hi_d:
                    out = dict(rec)
                    out["from_date"] = lo_d.isoformat()
                    out["to_date"] = hi_d.isoformat()
                    clipped.append(out)
            return clipped

    def get_day(self, day: date) -> tuple[bool, DaySnapshot | None]:
        """Return ``(hit, snapshot_or_None)`` from the shared cache."""
        iso = day.isoformat()
        with self._lock:
            self._ensure_loaded_locked()
            if iso in self._days:
                return True, self._days[iso]
            if iso in self._missing:
                return True, None
            return False, None

    def put_day(self, day: date, snapshot: DaySnapshot | None) -> None:
        iso = day.isoformat()
        today = date.today()
        with self._lock:
            self._ensure_loaded_locked()
            if snapshot is not None:
                self._days[iso] = snapshot
                self._missing.discard(iso)
                self._dirty = True
                if len(self._days) > self._max_dates:
                    for old_key in sorted(self._days)[: len(self._days) - self._max_dates]:
                        self._days.pop(old_key, None)
            elif (today - day).days >= 2:
                # Only negative-cache confirmed past dates so same-day uploads retry cleanly.
                self._missing.add(iso)
                self._dirty = True
                if len(self._missing) > self._max_dates:
                    for old_key in sorted(self._missing)[: len(self._missing) - self._max_dates]:
                        self._missing.discard(old_key)

    def flush(self) -> None:
        """Atomically persist dirty cache updates to disk (best-effort)."""
        path = self._cache_path
        if path is None:
            return
        with self._lock:
            if not self._dirty:
                return
            payload = {
                "kind": _CACHE_KIND,
                "version": _CACHE_VERSION,
                "days": {
                    iso: {isin: [pair[0], pair[1]] for isin, pair in snap.items()}
                    for iso, snap in sorted(self._days.items())
                },
                "missing": sorted(self._missing),
                "transitions": self._transitions,
            }
            self._dirty = False
        tmp_path = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".bhav_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
        except OSError as exc:
            logger.debug("BhavCopy cache flush skipped: %s", exc)
            if tmp_path:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)


_SHARED_CACHE_LOCK = threading.Lock()
_SHARED_CACHE: SeriesTransitionCache | None = None


def get_shared_series_cache() -> SeriesTransitionCache:
    """Return the process-wide shared NSE BhavCopy series cache."""
    global _SHARED_CACHE
    with _SHARED_CACHE_LOCK:
        if _SHARED_CACHE is None:
            _SHARED_CACHE = SeriesTransitionCache(default_cache_path())
        return _SHARED_CACHE


def _default_trading_days(start_d: date, end_d: date) -> list[date]:
    if end_d < start_d:
        return []
    try:
        from data.nse_calendar import get_smart_nse_calendar

        cal = get_smart_nse_calendar()
        days: list[date] = []
        cur = start_d
        while cur <= end_d:
            if cal.is_trading_day(cur):
                days.append(cur)
            cur += timedelta(days=1)
        return days
    except Exception:
        days = []
        cur = start_d
        while cur <= end_d:
            if cur.weekday() < 5:
                days.append(cur)
            cur += timedelta(days=1)
        return days


def discover_series_transitions(
    symbol: str,
    isin: str,
    start_date: date,
    end_date: date,
    *,
    cache: SeriesTransitionCache | None = None,
    fetch_day: DayFetcher | None = None,
    trading_days_fn: Callable[[date, date], list[date]] | None = None,
    anchor_dates: Sequence[date] = (),
    interior_probe_count: int = 0,
    max_fetches: int = MAX_ARCHIVE_FETCHES_PER_CALL,
    should_abort: Callable[[], bool] | None = None,
) -> tuple[list[dict[str, str]], str]:
    """Discover verified NSE series/rename spans for ``isin`` within ``[start_date, end_date]``.

    Checks verified cached transition ledger records first, then probes
    endpoints, explicit ``anchor_dates`` (e.g. interior missing gaps returned by
    the broker), and optional bounded ``interior_probe_count`` evenly spaced
    trading-day probes so ``EQ -> BE -> EQ`` changes with matching endpoints are
    detected without downloading years of archives.
    """
    clean_sym = str(symbol or "").strip().upper()
    clean_isin = str(isin or "").strip().upper()
    if not clean_isin:
        return [], "missing_isin"
    if end_date < start_date:
        return [], "invalid_range"

    store = cache if cache is not None else get_shared_series_cache()
    ledger = store.get_verified_transitions(clean_isin, start_date, end_date)
    if ledger:
        has_chg = len({item["venue_symbol"] for item in ledger}) > 1
        return ledger, "transition_ledger" if has_chg else "single_verified_series_ledger"

    tdays = (trading_days_fn or _default_trading_days)(start_date, end_date)
    if not tdays:
        return [], "no_trading_days"

    fetcher = (
        fetch_day
        if fetch_day is not None
        else (lambda d: fetch_bhavcopy_day(d, should_abort=should_abort))
    )
    fetches_used = 0
    memo: dict[date, tuple[str, str] | None] = {}

    def _lookup(d: date) -> tuple[str, str] | None:
        nonlocal fetches_used
        if (should_abort is not None and should_abort()) or is_current_aborted():
            raise InterruptedError("Historical series lookup cancelled")
        if d in memo:
            return memo[d]
        hit, snap = store.get_day(d)
        if not hit:
            if fetches_used >= max_fetches:
                memo[d] = None
                return None
            fetches_used += 1
            snap = fetcher(d)
            store.put_day(d, snap)
        val = snap.get(clean_isin) if snap is not None else None
        memo[d] = val
        return val

    # Pick ordered probe indices: start, end, explicit interior gap anchors,
    # and optional evenly spaced interior probes (bounded by max_fetches).
    idx_by_date = {d: i for i, d in enumerate(tdays)}
    probe_indices: set[int] = {0, len(tdays) - 1}
    for anc in anchor_dates:
        if anc in idx_by_date:
            probe_indices.add(idx_by_date[anc])
    if interior_probe_count > 0 and len(tdays) > 2:
        n_probes = min(int(interior_probe_count), len(tdays) - 2, max(0, max_fetches - 2))
        for k in range(1, n_probes + 1):
            probe_indices.add(int((len(tdays) - 1) * k / (n_probes + 1)))
    probes = sorted(probe_indices)

    def _resolve_span(lo_i: int, hi_i: int) -> list[tuple[date, date, tuple[str, str]]]:
        lo_val = _lookup(tdays[lo_i])
        hi_val = _lookup(tdays[hi_i])
        if lo_val is None and hi_val is None:
            return []
        if lo_i == hi_i:
            val = lo_val or hi_val
            return [(tdays[lo_i], tdays[hi_i], val)] if val is not None else []
        if lo_val == hi_val and lo_val is not None:
            return [(tdays[lo_i], tdays[hi_i], lo_val)]
        if hi_i - lo_i == 1:
            segs: list[tuple[date, date, tuple[str, str]]] = []
            if lo_val is not None:
                segs.append((tdays[lo_i], tdays[lo_i], lo_val))
            if hi_val is not None:
                segs.append((tdays[hi_i], tdays[hi_i], hi_val))
            return segs
        if fetches_used >= max_fetches:
            segs = []
            if lo_val is not None:
                segs.append((tdays[lo_i], tdays[lo_i], lo_val))
            if hi_val is not None:
                segs.append((tdays[hi_i], tdays[hi_i], hi_val))
            return segs
        mid_i = (lo_i + hi_i) // 2
        left = _resolve_span(lo_i, mid_i)
        right = _resolve_span(mid_i, hi_i)
        return left + right

    raw_spans: list[tuple[date, date, tuple[str, str]]] = []
    try:
        if len(probes) == 1:
            raw_spans = _resolve_span(probes[0], probes[0])
        else:
            for a_i, b_i in zip(probes, probes[1:], strict=False):
                raw_spans.extend(_resolve_span(a_i, b_i))
    finally:
        store.flush()

    if not raw_spans:
        return [], "not_found_in_archives"

    # Coalesce adjacent/overlapping spans sharing the same verified (symbol, series).
    merged: list[tuple[date, date, tuple[str, str]]] = []
    for s_d, e_d, ident in sorted(raw_spans, key=lambda item: (item[0], item[1])):
        if not merged:
            merged.append((s_d, e_d, ident))
            continue
        p_s, p_e, p_ident = merged[-1]
        if ident == p_ident and s_d <= p_e + timedelta(days=4):
            merged[-1] = (p_s, max(p_e, e_d), p_ident)
        elif s_d <= p_e:
            # Skip duplicate boundary day already assigned to the previous span.
            adj = p_e + timedelta(days=1)
            if adj <= e_d:
                merged.append((adj, e_d, ident))
        else:
            merged.append((s_d, e_d, ident))

    # Expand outer edges across non-trading boundary days inside [start_date, end_date].
    out: list[dict[str, str]] = []
    for idx, (s_d, e_d, (sym_val, ser_val)) in enumerate(merged):
        eff_start = start_date if idx == 0 else s_d
        eff_end = end_date if idx == len(merged) - 1 else e_d
        out.append(
            {
                "exchange": "NSE",
                "isin": clean_isin,
                "canonical_symbol": clean_sym,
                "symbol": sym_val,
                "series": ser_val,
                "venue_symbol": f"NSE:{sym_val}-{ser_val}",
                "from_date": eff_start.isoformat(),
                "to_date": eff_end.isoformat(),
                "source": "nse_bhavcopy_archive",
            }
        )
    has_change = len({item["venue_symbol"] for item in out}) > 1
    reason = "transition_discovered" if has_change else "single_verified_series"
    if fetches_used >= max_fetches:
        reason = f"{reason}_budget_capped"
    return out, reason


__all__ = [
    "MAX_ARCHIVE_FETCHES_PER_CALL",
    "MAX_CACHED_DATES",
    "SUPPORTED_HISTORY_SERIES",
    "SeriesTransitionCache",
    "UDIFF_START_DATE",
    "bhavcopy_url_for_date",
    "default_cache_path",
    "discover_series_transitions",
    "fetch_bhavcopy_day",
    "get_shared_series_cache",
    "parse_bhavcopy_zip",
]
