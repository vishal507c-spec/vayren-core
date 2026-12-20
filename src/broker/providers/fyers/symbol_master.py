"""FYERS official Symbol Master -> validated tick-size cache (Phase: tick mgmt).

The operational source is the exchange-authorized FYERS public symbol master
(``NSE_CM.csv``) already served by the broker we trade through - no paid
provider, no third-party account, one bulk file per refresh (never one call
per stock). NSE publishes per-security tick sizes that are NOT 0.01 for every
stock (the reference master shows 0.05 / 0.1 rows), so any hardcoded default
is wrong by construction.

CSV facts verified against the live file (positional, NO header row):
    0 fyToken | 1 description | 2 ? | 3 ? | 4 tick_size | 5 ISIN
    6 trading session | 7 last_update (date) | 8 expiry | 9 ticker
    ... | 13 bare symbol | ... | 21+ fields total
Columns 2/3/12/14..20 have undocumented meanings, so they are NOT interpreted:
identity uses the ticker (index 9) and tick uses index 4 only, with per-row
validation. Series comes from the ticker suffix (``-EQ`` cash equity,
``-BE/-BZ`` trade-to-trade, others unknown) - a suspended/unknown series is
never assumed tradable.

Refresh protocol (atomic, fail-safe):
download -> validate every row -> verify plausible count -> checksum ->
atomic replace -> registry snapshot swap. Any failure leaves the previous
verified cache untouched. Conditional download (If-None-Match /
If-Modified-Since) avoids re-downloading when the file is unchanged and the
server supports it; a 200 response is always parsed in full.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import math
import os
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FYERS_SYMBOL_MASTER_URL = "https://public.fyers.in/sym_details/NSE_CM.csv"
SOURCE_FYERS = "fyers-symbol-master-nse-cm"

CACHE_KIND = "vayren.fyers_tick_master"
CACHE_VERSION = 1

#: Plausible NSE equity tick-size bounds (paise to rupees).
MIN_PLAUSIBLE_TICK = 0.0001
MAX_PLAUSIBLE_TICK = 10.0
#: Sanity floor: a real NSE CM master has thousands of rows; below this the
#: payload is partial/corrupt and must never replace a good cache.
MIN_PLAUSIBLE_ROWS = 1000
#: Instruments older than this are stale. The master updates every trading
#: day; 4 days covers a weekend (+ one holiday) with one day of slack. A
#: 7-day assumption is explicitly NOT accepted (a week-old master means the
#: refresh pipeline is broken, not that the data is fine).
STALE_AFTER_DAYS = 4
FETCH_TIMEOUT_SECONDS = 30

_TICK_INDEX = 4
_ISIN_INDEX = 5
_TICKER_INDEX = 9
_LAST_UPDATE_INDEX = 7
_MIN_FIELDS = 10
_MIN_HISTORY_PLAUSIBLE_ROWS = 1000

#: Official NSE cash-equity series eligible for historical downloads.
#: Covers mainboard (EQ), trade-to-trade (BE, BZ), and SME (SM, ST) without
#: mixing bonds (N0..), G-secs (SG/GS/TB), indices, or ETFs.
SUPPORTED_HISTORY_SERIES: tuple[str, ...] = ("EQ", "BE", "BZ", "SM", "ST")
_SERIES_PRIORITY: dict[str, int] = {s: idx for idx, s in enumerate(SUPPORTED_HISTORY_SERIES)}


@dataclass(frozen=True)
class MasterInstrument:
    """One symbol's exchange identity + tick size (immutable)."""

    symbol: str
    ticker: str
    series: str
    tick_size: float
    isin: str
    last_update: str
    trading_status: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "series": self.series,
            "tick_size": self.tick_size,
            "isin": self.isin,
            "last_update": self.last_update,
            "trading_status": self.trading_status,
        }


def _series_status(series: str) -> str:
    if series == "EQ":
        return "TRADING"
    if series in ("BE", "BZ"):
        return "TRADE_TO_TRADE"
    return f"SERIES_{series or 'UNKNOWN'}"


def _valid_tick(value: str) -> float | None:
    try:
        tick = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(tick) or tick < MIN_PLAUSIBLE_TICK or tick > MAX_PLAUSIBLE_TICK:
        return None
    return tick


def parse_symbol_master(text: str) -> tuple[dict[str, MasterInstrument], int, tuple[str, ...]]:
    """Parse the FYERS NSE-CM master into (instruments, rejected, conflicts).

    A bare symbol with several EQ rows carrying DIFFERENT tick sizes is a
    genuine conflict: it is excluded from ``instruments`` and reported in
    ``conflicts`` (never resolved by picking one blindly).
    """
    reader = csv.reader(io.StringIO(text))
    by_symbol: dict[str, list[MasterInstrument]] = {}
    rejected = 0
    for row in reader:
        if len(row) < _MIN_FIELDS:
            rejected += 1
            continue
        ticker = str(row[_TICKER_INDEX]).strip().upper()
        if not ticker.startswith("NSE:") or "-" not in ticker:
            rejected += 1
            continue
        series = ticker.rsplit("-", 1)[1]
        bare = ticker[4:].rsplit("-", 1)[0]
        tick = _valid_tick(row[_TICK_INDEX])
        if not bare or tick is None:
            rejected += 1
            continue
        raw_last_update = (
            str(row[_LAST_UPDATE_INDEX]).strip() if len(row) > _LAST_UPDATE_INDEX else ""
        )
        # FYERS writes the literal text "None" for never-updated rows; that is
        # absence of evidence, not a date (and string-sorting it would win).
        if raw_last_update == "None":
            raw_last_update = ""
        inst = MasterInstrument(
            symbol=bare,
            ticker=ticker,
            series=series,
            tick_size=tick,
            isin=str(row[5]).strip() if len(row) > 5 else "",
            last_update=raw_last_update,
            trading_status=_series_status(series),
        )
        by_symbol.setdefault(bare, []).append(inst)
    if len(by_symbol) < MIN_PLAUSIBLE_ROWS:
        raise ValueError(f"only {len(by_symbol)} NSE instruments parsed; refusing a partial master")
    instruments: dict[str, MasterInstrument] = {}
    conflicts: list[str] = []
    for sym, rows in by_symbol.items():
        eq_rows = [r for r in rows if r.series == "EQ"] or rows
        ticks = {r.tick_size for r in eq_rows}
        if len(ticks) > 1:
            conflicts.append(sym)
            continue
        instruments[sym] = eq_rows[0]
    return instruments, rejected, tuple(sorted(conflicts))


def parse_history_instruments(
    text: str,
    *,
    allowed_series: tuple[str, ...] = SUPPORTED_HISTORY_SERIES,
    min_rows: int = _MIN_HISTORY_PLAUSIBLE_ROWS,
) -> tuple[dict[str, list[dict[str, Any]]], int, tuple[str, ...]]:
    """Parse FYERS ``NSE_CM.csv`` into bare-symbol → verified cash-equity rows.

    Preserves exact ``venue_symbol``, ``series``, ``isin``, ``fytoken``, and
    ``last_update`` for every row in ``allowed_series``. Never discards ``-BE``,
    ``-BZ``, ``-SM``, or ``-ST`` equities. Bare symbols whose rows carry
    conflicting non-empty ISINs (or missing ISIN across multiple series) are
    recorded in ``conflicts`` rather than resolved blindly.
    """
    import zlib

    allowed = {s.strip().upper() for s in allowed_series if s.strip()}
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    seen_tickers: set[str] = set()
    rejected = 0
    for cols in csv.reader(io.StringIO(text)):
        if len(cols) < _MIN_FIELDS:
            rejected += 1
            continue
        venue_sym = str(cols[_TICKER_INDEX]).strip().upper()
        if not venue_sym.startswith("NSE:") or "-" not in venue_sym:
            continue
        bare, series = venue_sym[4:].rsplit("-", 1)
        bare = bare.strip()
        series = series.strip().upper()
        if not bare or series not in allowed or venue_sym in seen_tickers:
            continue
        seen_tickers.add(venue_sym)
        fytoken = str(cols[0]).strip()
        try:
            token = int(fytoken) if fytoken else zlib.crc32(venue_sym.encode("utf-8"))
        except ValueError:
            token = zlib.crc32(venue_sym.encode("utf-8"))
        isin = str(cols[_ISIN_INDEX]).strip().upper() if len(cols) > _ISIN_INDEX else ""
        if isin in ("NONE", "NULL", "N/A", "-"):
            isin = ""
        raw_last_update = (
            str(cols[_LAST_UPDATE_INDEX]).strip() if len(cols) > _LAST_UPDATE_INDEX else ""
        )
        if raw_last_update == "None":
            raw_last_update = ""
        by_symbol.setdefault(bare, []).append(
            {
                "tradingsymbol": bare,
                "exchange": "NSE",
                "segment": "NSE",
                "series": series,
                "instrument_type": series,
                "instrument_token": token,
                "venue_symbol": venue_sym,
                "fytoken": fytoken,
                "isin": isin,
                "last_update": raw_last_update,
                "broker": "fyers",
            }
        )
    if min_rows > 0 and len(by_symbol) < min_rows:
        raise ValueError(f"only {len(by_symbol)} NSE instruments parsed; refusing a partial master")
    conflicts: list[str] = []
    for sym, rows in by_symbol.items():
        if len(rows) <= 1:
            continue
        isins = {str(r.get("isin") or "").strip().upper() for r in rows}
        non_empty = {i for i in isins if i}
        if len(non_empty) > 1 or not non_empty:
            conflicts.append(sym)
    return by_symbol, rejected, tuple(sorted(conflicts))


def select_verified_history_instrument(
    candidates: list[dict[str, Any]],
    *,
    expected_isin: str = "",
    exact_venue_symbol: str = "",
    allowed_series: tuple[str, ...] = SUPPORTED_HISTORY_SERIES,
) -> tuple[dict[str, Any] | None, str]:
    """Select one unambiguous verified instrument record from master candidates.

    Returns ``(record_or_None, reason)``. Never mixes securities with different
    ISINs or exchanges and never guesses between ambiguous candidates.
    """
    if not candidates:
        return None, "not_found"
    allowed = {s.strip().upper() for s in allowed_series if s.strip()}
    wanted_isin = str(expected_isin or "").strip().upper()
    wanted_venue = str(exact_venue_symbol or "").strip().upper()

    pool = [
        dict(r)
        for r in candidates
        if str(r.get("exchange") or "NSE").strip().upper() == "NSE"
        and str(r.get("series") or r.get("instrument_type") or "").strip().upper() in allowed
    ]
    if not pool:
        return None, "series_not_eligible"
    if wanted_isin:
        isin_matched = [r for r in pool if str(r.get("isin") or "").strip().upper() == wanted_isin]
        if not isin_matched:
            return None, "isin_mismatch"
        pool = isin_matched
    if wanted_venue:
        exact = [
            r for r in pool if str(r.get("venue_symbol") or "").strip().upper() == wanted_venue
        ]
        if len(exact) == 1:
            return exact[0], "exact_venue"
        if not exact:
            return None, "venue_not_found"
        pool = exact
    if len(pool) == 1:
        return pool[0], "unique_match"

    # Multiple eligible series rows: require identical non-empty verified ISIN.
    non_empty_isins = {str(r.get("isin") or "").strip().upper() for r in pool if r.get("isin")}
    has_missing_isin = any(not str(r.get("isin") or "").strip() for r in pool)
    if len(non_empty_isins) > 1:
        return None, "ambiguous_isin_conflict"
    if not non_empty_isins or has_missing_isin:
        return None, "ambiguous_missing_isin"

    ordered = sorted(
        pool,
        key=lambda r: (
            _SERIES_PRIORITY.get(str(r.get("series") or "").upper(), 99),
            str(r.get("venue_symbol") or ""),
        ),
    )
    chosen = dict(ordered[0])
    chosen["alternate_series"] = [str(r.get("venue_symbol") or "") for r in ordered[1:]]
    return chosen, "verified_same_isin"


def _sha256(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tick_master_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def fetch_symbol_master(
    url: str = FYERS_SYMBOL_MASTER_URL,
    *,
    etag: str = "",
    last_modified: str = "",
) -> tuple[str | None, dict[str, str]]:
    """Download the master (conditional when the server supports it).

    Returns ``(csv_text_or_None, headers)``: None means HTTP 304 (unchanged).
    Raises on network/HTTP failure - callers keep the existing cache.
    """
    headers = {"User-Agent": "vayren-core/tick-master"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            text = response.read().decode("utf-8", "replace")
            return text, {
                "etag": str(response.headers.get("ETag") or ""),
                "last_modified": str(response.headers.get("Last-Modified") or ""),
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, {}
        raise


def load_tick_master(path: Path | str) -> dict[str, Any] | None:
    """Read + integrity-verify the cache; None when absent/corrupt."""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("kind") != CACHE_KIND:
        return None
    if int(data.get("version") or 0) != CACHE_VERSION:
        return None
    instruments = data.get("instruments")
    if not isinstance(instruments, dict):
        return None
    if data.get("checksum") != _sha256(instruments):
        return None  # corrupt / hand-edited cache: never trust it
    return data


def cache_is_stale(data: dict[str, Any] | None, *, now: datetime | None = None) -> bool:
    if not data:
        return True
    raw = str(data.get("instrument_date") or "")
    try:
        stamp = datetime.fromisoformat(raw).date()
    except ValueError:
        return True
    today = (now or datetime.now(UTC)).date()
    return (today - stamp).days > STALE_AFTER_DAYS


def refresh_symbol_master(
    cache_path: Path | str,
    *,
    url: str = FYERS_SYMBOL_MASTER_URL,
    fetch: Any = fetch_symbol_master,
    force: bool = False,
) -> dict[str, Any]:
    """Download -> validate -> checksum -> atomic replace. Never raises.

    Returns a bounded report ``{ok, downloaded, instruments, conflicts,
    error, source_last_update, skipped_reason}``. On any failure the
    previous verified cache stays exactly as it was.
    """
    path = Path(cache_path)
    previous = load_tick_master(path)
    etag = "" if force else str((previous or {}).get("source_etag") or "")
    last_modified = "" if force else str((previous or {}).get("source_last_modified") or "")
    report: dict[str, Any] = {
        "ok": False,
        "downloaded": False,
        "instruments": 0,
        "conflicts": 0,
        "error": "",
        "source_last_update": str((previous or {}).get("instrument_date") or ""),
        "skipped_reason": "",
    }
    try:
        text, headers = fetch(url, etag=etag, last_modified=last_modified)
    except Exception as exc:  # noqa: BLE001 - keep the last good cache
        report["error"] = f"download failed: {type(exc).__name__}: {exc}"
        report["instruments"] = len((previous or {}).get("instruments") or {})
        return report
    if text is None:
        # HTTP 304: the server says the master is unchanged. That is only a
        # valid revalidation if the CACHED file still passes integrity
        # (checksum) verification; the revalidation evidence is recorded.
        verified = load_tick_master(path)
        if verified is None:
            report["error"] = "304 received but cached master failed integrity verification"
            return report
        verified["revalidated_at"] = datetime.now(UTC).isoformat()
        if etag:
            verified["source_etag"] = etag
        if last_modified:
            verified["source_last_modified"] = last_modified
        try:
            _atomic_write_json(path, verified)
        except OSError as exc:
            report["error"] = f"cache revalidation write failed: {exc}"
            return report
        report.update(
            ok=True,
            skipped_reason="not_modified",
            instruments=len(verified.get("instruments") or {}),
            source_last_update=str(verified.get("instrument_date") or ""),
        )
        return report
    try:
        instruments, rejected, conflicts = parse_symbol_master(text)
    except ValueError as exc:
        report["error"] = f"validation failed: {exc}"
        return report
    payload = {sym: inst.to_payload() for sym, inst in instruments.items()}
    # Only real ISO dates count (defends against literal "None" sentinels and
    # any other non-date text the vendor may emit).
    import re as _re

    dates = sorted(
        {
            str(v.get("last_update") or "")
            for v in payload.values()
            if _re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v.get("last_update") or ""))
        }
    )
    instrument_date = dates[-1] if dates else ""
    cache = {
        "kind": CACHE_KIND,
        "version": CACHE_VERSION,
        "source": SOURCE_FYERS,
        "source_url": url,
        "source_etag": headers.get("etag", ""),
        "source_last_modified": headers.get("last_modified", ""),
        "fetched_at": datetime.now(UTC).isoformat(),
        "instrument_date": instrument_date,
        "validation_status": "VALID",
        "checksum": _sha256(payload),
        "rejected_rows": rejected,
        "conflicts": list(conflicts),
        "instruments": payload,
    }
    try:
        _atomic_write_json(path, cache)
    except OSError as exc:
        report["error"] = f"cache write failed: {exc}"
        return report
    report.update(
        ok=True,
        downloaded=True,
        instruments=len(payload),
        conflicts=len(conflicts),
        source_last_update=instrument_date,
    )
    return report


__all__ = [
    "CACHE_KIND",
    "CACHE_VERSION",
    "FYERS_SYMBOL_MASTER_URL",
    "MIN_PLAUSIBLE_ROWS",
    "MasterInstrument",
    "SOURCE_FYERS",
    "STALE_AFTER_DAYS",
    "SUPPORTED_HISTORY_SERIES",
    "cache_is_stale",
    "fetch_symbol_master",
    "load_tick_master",
    "parse_history_instruments",
    "parse_symbol_master",
    "refresh_symbol_master",
    "select_verified_history_instrument",
]
