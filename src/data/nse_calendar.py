"""Centralized Smart NSE Equity Trading Calendar (headless backend).

Single source of truth for verified NSE Capital Market (CM) trading schedules
from 2016 onward, including full-day holidays, weekends, Muhurat trading,
Budget and Disaster Recovery special weekend sessions, multi-window days, and
verified exchange trading interruptions.

Ownership boundaries:
- Original per-symbol SQLite candle databases remain the single source of truth
  for actual saved candle data.
- User-specific session exclusions (``data.candle_policy.EXCLUDED_SESSIONS``)
  remain strictly separate from exchange holidays.
- Symbol-specific listing dates, suspensions, and broker availability remain
  strictly separate from this exchange calendar.
- Dates outside the verified ``[from_date, through_date]`` horizon return
  ``UNKNOWN`` and are never silently converted into holidays or verified
  trading sessions.
- Official NSE calendar updates run lazily once per IST day via an injectable
  fetcher with atomic writes, ``.bak`` rollback, and offline recovery. FYERS /
  Zerodha candle APIs are never queried to infer holidays.
"""

from __future__ import annotations

import contextlib
import copy
import http.cookiejar
import json
import logging
import os
import tempfile
import threading
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
REGULAR_OPEN_HM: tuple[int, int] = (9, 15)
REGULAR_CLOSE_HM: tuple[int, int] = (15, 30)
REGULAR_CLOSE_BUFFER_HM: tuple[int, int] = (15, 40)

OFFICIAL_CALENDAR_PAGE_URL = "https://www.nseindia.com/resources/exchange-communication-holidays"
OFFICIAL_CALENDAR_API_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
OFFICIAL_CIRCULARS_API_URL = "https://www.nseindia.com/api/circulars?index=equities"
OFFICIAL_CIRCULARS_PAGE_URL = (
    "https://www.nseindia.com/companies-listing/circular-for-listed-companies-equity-market"
)
OFFICIAL_CIRCULARS_URL = "https://www.nseindia.com/static/circulars"

_CALENDAR_CIRCULAR_DEPTS: frozenset[str] = frozenset({"CMTR", "MSD", "OPG", "SUR"})
_CALENDAR_CIRCULAR_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("MUHURAT_TRADING", ("muhurat", "laxmi pujan")),
    ("BUDGET_SESSION", ("union budget", "budget session", "budget day")),
    (
        "SPECIAL_WEEKEND_SESSION",
        (
            "disaster recovery",
            "special live trading",
            "live trading session on saturday",
            "live trading session on sunday",
        ),
    ),
    (
        "REVISED_MARKET_TIMINGS",
        (
            "revised market timing",
            "change in market timing",
            "extended market timing",
            "market timing",
        ),
    ),
    (
        "TRADING_INTERRUPTION",
        (
            "trading halt",
            "market halt",
            "connectivity outage",
            "resumption of trading",
            "circuit breaker",
        ),
    ),
    (
        "EMERGENCY_CLOSURE",
        (
            "emergency closure",
            "unscheduled closure",
            "market closed",
            "cancellation of trading holiday",
            "change in trading holiday",
            "trading holiday",
            "assembly election",
            "parliamentary election",
            "municipal election",
        ),
    ),
)

# Canonical alias groups preventing false REVISED_HOLIDAY_NAME conflicts when NSE's
# live holiday-master uses spelling variants for the exact same holiday date.
_HOLIDAY_ALIAS_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"maha shivaratri", "mahashivratri"}),
    frozenset({"eid al-fitr", "id-ul-fitr (ramadan eid)", "id-ul-fitr", "ramadan eid"}),
    frozenset({"eid al-adha", "bakri id", "id-uz-zuha"}),
    frozenset({"ram navami", "shri ram navami"}),
    frozenset({"mahavir jayanti", "shri mahavir jayanti"}),
    frozenset(
        {"ambedkar jayanti", "dr. baba saheb ambedkar jayanti", "dr. babasaheb ambedkar jayanti"}
    ),
    frozenset({"diwali balipratipada", "diwali-balipratipada"}),
    frozenset({"guru nanak jayanti", "prakash gurpurb sri guru nanak dev", "gurunanak jayanti"}),
    frozenset({"maharashtra municipal elections", "municipal corporation election - maharashtra"}),
    frozenset({"maharashtra assembly election", "assembly election - maharashtra"}),
)

BUNDLED_CALENDAR_PATH = Path(__file__).resolve().parent / "nse_equity_calendar.json"
DEFAULT_RUNTIME_CALENDAR_PATH = Path.home() / ".vayren" / "data" / "nse_equity_calendar.json"

_SCHEMA_VERSION = 2
_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": OFFICIAL_CALENDAR_PAGE_URL,
}

# Day classification statuses returned by SmartNseCalendar.classify_day.
STATUS_REGULAR_TRADING = "REGULAR_TRADING"
STATUS_HOLIDAY = "HOLIDAY"
STATUS_WEEKEND = "WEEKEND"
STATUS_SPECIAL_SESSION = "SPECIAL_SESSION"
STATUS_INTERRUPTED = "INTERRUPTED"
STATUS_UNKNOWN = "UNKNOWN"

_MONTH_ABBR = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


@dataclass(frozen=True, slots=True)
class HolidayRecord:
    """One verified NSE Capital Market full-day closure."""

    date_iso: str
    name: str
    source: str
    circular_ref: str
    source_url: str
    verification_status: str
    verified_at: str
    moved_from: str = ""


@dataclass(frozen=True, slots=True)
class SpecialSessionRecord:
    """One special trading day overriding normal holiday/weekend rules."""

    date_iso: str
    kind: str
    name: str
    source: str
    circular_ref: str
    source_url: str
    verified_at: str
    verification_status: str
    windows: tuple[dict[str, str], ...]
    holiday_source: str = ""


@dataclass(frozen=True, slots=True)
class ReviewDayRecord:
    """One verified exchange trading interruption / partial session."""

    date_iso: str
    kind: str
    reason: str
    source: str
    circular_ref: str
    source_url: str
    verification_status: str
    verified_at: str


@dataclass(frozen=True, slots=True)
class CalendarConflict:
    """A detected discrepancy retained for review without overwriting verified data."""

    date_iso: str
    conflict_type: str
    existing_value: str
    incoming_value: str
    source_url: str
    detected_at: str


@dataclass(frozen=True, slots=True)
class PendingVerification:
    """Official notice or Muhurat marker held pending manual/circular timing verification."""

    ref: str
    category: str
    subject: str
    cir_date: str
    source_url: str
    status: str
    detected_at: str
    date_iso: str = ""


@dataclass(frozen=True, slots=True)
class CalendarDayInfo:
    """Complete schedule resolution for one calendar date in Asia/Kolkata."""

    date: date
    status: str
    is_trading_day: bool
    verified: bool
    name: str
    reason: str
    windows: tuple[tuple[str, str], ...]
    circular_ref: str
    source_url: str
    verified_at: str
    is_weekend: bool
    has_special_session: bool
    is_interrupted: bool


@dataclass(frozen=True, slots=True)
class CalendarYearSummary:
    """Non-double-counted yearly summary (categories sum exactly to total_days)."""

    year: int
    total_days: int
    regular_trading_days: int
    full_holidays_weekday: int
    full_holidays_weekend: int
    weekend_closures_non_holiday: int
    special_sessions: int
    interrupted_days: int
    unknown_days: int

    @property
    def total_trading_days(self) -> int:
        return self.regular_trading_days + self.special_sessions + self.interrupted_days

    @property
    def total_full_holidays(self) -> int:
        return self.full_holidays_weekday + self.full_holidays_weekend


@dataclass(frozen=True, slots=True)
class CalendarUpdateResult:
    """Outcome of an update attempt (never mutates calendar on failure)."""

    ok: bool
    applied: bool
    added_holidays: tuple[str, ...] = ()
    revised_holidays: tuple[str, ...] = ()
    cancelled_holidays: tuple[str, ...] = ()
    added_years: tuple[int, ...] = ()
    conflicts: tuple[CalendarConflict, ...] = ()
    error: str = ""
    source_url: str = ""
    checked_at: str = ""


def _parse_iso_date(raw: Any) -> date | None:
    text = str(raw or "").strip()[:10]
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_nse_date(raw: Any) -> date | None:
    """Parse NSE holiday-master date strings such as ``26-Jan-2026`` or ISO."""
    text = str(raw or "").strip()
    if not text:
        return None
    iso = _parse_iso_date(text)
    if iso is not None and "-" in text[:5] and len(text) >= 10 and text[:4].isdigit():
        return iso
    parts = text.split("-")
    if len(parts) != 3:
        return None
    try:
        day_num = int(parts[0])
        month_num = _MONTH_ABBR.get(parts[1].strip()[:3].upper())
        year_num = int(parts[2])
        if month_num is None:
            return None
        return date(year_num, month_num, day_num)
    except ValueError:
        return None


def _parse_hhmm(raw: str) -> tuple[int, int] | None:
    parts = str(raw or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hh, mm = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh, mm


def to_ist_date(value: date | datetime | str) -> date:
    """Convert date, aware/naive datetime, or ISO string to an IST calendar date."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(IST).date()
        return value.date()
    if isinstance(value, date):
        return value
    parsed = _parse_iso_date(value)
    if parsed is None:
        raise ValueError(f"Invalid calendar date: {value!r}")
    return parsed


def _now_ist() -> datetime:
    return datetime.now(tz=IST)


def _validate_window_dict(date_iso: str, spec: Mapping[str, Any]) -> tuple[bool, str]:
    s_hm = _parse_hhmm(str(spec.get("start") or ""))
    e_hm = _parse_hhmm(str(spec.get("end") or ""))
    if s_hm is None or e_hm is None or s_hm >= e_hm:
        return False, f"Invalid session start/end bounds for {date_iso}"
    cas_raw = str(spec.get("cas_end") or "").strip()
    if cas_raw:
        c_hm = _parse_hhmm(cas_raw)
        if c_hm is None or not (s_hm < c_hm <= e_hm):
            return False, f"Invalid cas_end {cas_raw!r} for {date_iso}"
    pre_s_raw = str(spec.get("pre_open_start") or "").strip()
    pre_e_raw = str(spec.get("pre_open_end") or "").strip()
    if pre_s_raw or pre_e_raw:
        ps_hm = _parse_hhmm(pre_s_raw)
        pe_hm = _parse_hhmm(pre_e_raw)
        if ps_hm is None or pe_hm is None or not (ps_hm < pe_hm <= s_hm):
            return False, f"Invalid pre_open bounds for {date_iso}"
    return True, ""


def _validate_calendar_payload(payload: Any) -> tuple[bool, str]:
    """Validate structure and invariants of a full NSE calendar JSON document."""
    if not isinstance(payload, dict):
        return False, "Calendar root must be a JSON object"
    if str(payload.get("exchange") or "").upper() != "NSE":
        return False, "Calendar exchange must be NSE"
    if str(payload.get("segment") or "").upper() != "CM":
        return False, "Calendar segment must be CM"
    if str(payload.get("timezone") or "") != "Asia/Kolkata":
        return False, "Calendar timezone must be Asia/Kolkata"
    from_d = _parse_iso_date(payload.get("from_date"))
    through_d = _parse_iso_date(payload.get("through_date"))
    if from_d is None or through_d is None or from_d > through_d:
        return False, "Invalid from_date / through_date bounds"
    closed = payload.get("closed_dates")
    special = payload.get("special_sessions")
    review = payload.get("review_days", {})
    if (
        not isinstance(closed, dict)
        or not isinstance(special, dict)
        or not isinstance(review, dict)
    ):
        return False, "closed_dates, special_sessions, and review_days must be JSON objects"
    if not closed:
        return False, "closed_dates cannot be empty"
    for iso, item in closed.items():
        if _parse_iso_date(iso) is None or not isinstance(item, dict):
            return False, f"Invalid closed_dates entry: {iso!r}"
        if not str(item.get("name") or "").strip():
            return False, f"Missing holiday name for {iso}"
    for iso, item in special.items():
        if _parse_iso_date(iso) is None or not isinstance(item, dict):
            return False, f"Invalid special_sessions entry: {iso!r}"
        wins = item.get("windows")
        if not isinstance(wins, list) or not wins:
            return False, f"Missing windows list for special session {iso}"
        for w in wins:
            if not isinstance(w, dict):
                return False, f"Window must be object for special session {iso}"
            ok, reason = _validate_window_dict(iso, w)
            if not ok:
                return False, reason
    for iso, item in review.items():
        if _parse_iso_date(iso) is None or not isinstance(item, dict):
            return False, f"Invalid review_days entry: {iso!r}"
    return True, ""


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Persist JSON atomically with fsync and a ``.bak`` rollback copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    bak_path = target.with_suffix(target.suffix + ".bak")
    had_existing = target.is_file()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        if had_existing:
            prev_bytes = target.read_bytes()
            bak_fd, bak_tmp_name = tempfile.mkstemp(
                prefix=f".{bak_path.name}.",
                suffix=".tmp",
                dir=str(target.parent),
            )
            bak_tmp = Path(bak_tmp_name)
            try:
                with os.fdopen(bak_fd, "wb") as bfh:
                    bfh.write(prev_bytes)
                    bfh.flush()
                    os.fsync(bfh.fileno())
                os.replace(bak_tmp, bak_path)
            except BaseException:
                bak_tmp.unlink(missing_ok=True)
                raise
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        if had_existing and bak_path.is_file() and not target.is_file():
            with contextlib.suppress(OSError):
                os.replace(bak_path, target)
        raise


def _norm_holiday_text(name: str) -> str:
    return " ".join(str(name or "").strip().casefold().replace("-", " ").split())


def _holiday_names_equivalent(existing: str, incoming: str) -> bool:
    """True if two holiday labels match or belong to the same known NSE alias group."""
    a_raw = str(existing or "").strip().casefold()
    b_raw = str(incoming or "").strip().casefold()
    if a_raw == b_raw or _norm_holiday_text(a_raw) == _norm_holiday_text(b_raw):
        return True
    for grp in _HOLIDAY_ALIAS_GROUPS:
        norm_grp = {_norm_holiday_text(item) for item in grp}
        if _norm_holiday_text(a_raw) in norm_grp and _norm_holiday_text(b_raw) in norm_grp:
            return True
    return False


def _is_special_holiday_marker(desc: str) -> bool:
    """True for live NSE CM rows denoting a Muhurat special-session day (e.g. ``*``)."""
    cleaned = str(desc or "").strip()
    lowered = cleaned.casefold()
    return cleaned.endswith("*") or "muhurat" in lowered or "laxmi pujan" in lowered


def _classify_exchange_circular(row: Mapping[str, Any]) -> PendingVerification | None:
    """Classify one official NSE circular row into a pending-verification record.

    Never guesses dates or timings from a subject line alone; only flags relevant
    CM/MSD/OPG/SUR calendar circulars for verification.
    """
    dept = str(row.get("fileDept") or "").strip().upper()
    if dept not in _CALENDAR_CIRCULAR_DEPTS:
        return None
    ref = str(row.get("circDisplayNo") or row.get("circNumber") or "").strip()
    subject = str(row.get("sub") or "").strip()
    if not ref or not subject:
        return None
    lowered = subject.casefold()
    category = ""
    for cat, keywords in _CALENDAR_CIRCULAR_RULES:
        if any(kw in lowered for kw in keywords):
            category = cat
            break
    if not category:
        return None
    cir_date = str(row.get("cirDate") or row.get("cirDisplayDate") or "").strip()
    src_url = str(row.get("circFilelink") or OFFICIAL_CIRCULARS_URL).strip()
    return PendingVerification(
        ref=ref,
        category=category,
        subject=subject,
        cir_date=cir_date,
        source_url=src_url,
        status="PENDING_VERIFICATION",
        detected_at="",
    )


def fetch_official_nse_holidays(timeout_s: float = 10.0) -> dict[str, Any]:
    """Fetch official NSE trading holidays JSON (CM segment) without broker APIs.

    Uses NSE's public holiday-master endpoint with a cookie warm-up request.
    Never calls FYERS or Zerodha APIs.
    """
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    warmup_req = urllib.request.Request(OFFICIAL_CALENDAR_PAGE_URL, headers=_BROWSER_HEADERS)
    with opener.open(warmup_req, timeout=timeout_s) as resp:
        resp.read(4096)
    api_req = urllib.request.Request(OFFICIAL_CALENDAR_API_URL, headers=_BROWSER_HEADERS)
    with opener.open(api_req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Unexpected NSE holiday-master payload type")
    return data


def fetch_official_nse_circulars(timeout_s: float = 10.0) -> dict[str, Any]:
    """Fetch recent official NSE equity circulars JSON without broker APIs."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    warmup_req = urllib.request.Request(OFFICIAL_CALENDAR_PAGE_URL, headers=_BROWSER_HEADERS)
    with opener.open(warmup_req, timeout=timeout_s) as resp:
        resp.read(4096)
    circ_headers = {**_BROWSER_HEADERS, "Referer": OFFICIAL_CIRCULARS_PAGE_URL}
    api_req = urllib.request.Request(OFFICIAL_CIRCULARS_API_URL, headers=circ_headers)
    with opener.open(api_req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Unexpected NSE circulars payload type")
    return data


def fetch_official_nse_bundle(
    timeout_s: float = 10.0,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Fetch official NSE holidays + recent circulars using ONE shared cookie session."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    warmup_req = urllib.request.Request(OFFICIAL_CALENDAR_PAGE_URL, headers=_BROWSER_HEADERS)
    with opener.open(warmup_req, timeout=timeout_s) as resp:
        resp.read(4096)
    hol_req = urllib.request.Request(OFFICIAL_CALENDAR_API_URL, headers=_BROWSER_HEADERS)
    with opener.open(hol_req, timeout=timeout_s) as resp:
        holidays_data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(holidays_data, dict):
        raise ValueError("Unexpected NSE holiday-master payload type")
    circulars_data: dict[str, Any] | None = None
    try:
        circ_headers = {**_BROWSER_HEADERS, "Referer": OFFICIAL_CIRCULARS_PAGE_URL}
        circ_req = urllib.request.Request(OFFICIAL_CIRCULARS_API_URL, headers=circ_headers)
        with opener.open(circ_req, timeout=timeout_s) as resp:
            parsed_circ = json.loads(resp.read().decode("utf-8"))
        if isinstance(parsed_circ, dict):
            circulars_data = parsed_circ
    except Exception as exc:
        log.debug("[SmartCalendar] Circulars fetch skipped (holidays still valid): %s", exc)
    return holidays_data, circulars_data


def _extract_cm_holidays_from_nse_api(
    raw_api_payload: Mapping[str, Any],
) -> tuple[dict[str, str], list[str]]:
    """Extract deduplicated ``{iso_date: description}`` strictly for NSE CM segment."""
    cm_rows = raw_api_payload.get("CM")
    if not isinstance(cm_rows, list) or not cm_rows:
        return {}, ["NSE holiday-master payload missing non-empty 'CM' list"]
    holidays: dict[str, str] = {}
    errors: list[str] = []
    for row in cm_rows:
        if not isinstance(row, Mapping):
            errors.append(f"Skipping non-dict CM holiday row: {row!r}")
            continue
        parsed = _parse_nse_date(row.get("tradingDate"))
        desc = str(row.get("Description") or row.get("description") or "").strip()
        if parsed is None or not desc:
            errors.append(f"Skipping invalid CM holiday row: {row!r}")
            continue
        iso = parsed.isoformat()
        # Deduplicate exact duplicates; keep first description and report mismatch.
        if iso in holidays and holidays[iso].casefold() != desc.casefold():
            errors.append(
                f"Duplicate conflicting CM holiday on {iso}: {holidays[iso]!r} vs {desc!r}"
            )
            continue
        holidays[iso] = desc
    return holidays, errors


class SmartNseCalendar:
    """Thread-safe, load-once, shared in-memory NSE Equity trading calendar."""

    def __init__(
        self,
        *,
        store_path: str | Path | None = None,
        bundled_path: str | Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._store_path = (
            Path(store_path) if store_path is not None else DEFAULT_RUNTIME_CALENDAR_PATH
        )
        self._bundled_path = (
            Path(bundled_path) if bundled_path is not None else BUNDLED_CALENDAR_PATH
        )
        self._version: int = 0
        self._raw: dict[str, Any] = {}
        self._from_date: date = date(2016, 1, 1)
        self._through_date: date = date(2026, 12, 31)
        self._holidays: dict[str, HolidayRecord] = {}
        self._holiday_isos: frozenset[str] = frozenset()
        self._special_sessions: dict[str, SpecialSessionRecord] = {}
        self._special_legacy_map: dict[str, tuple[dict[str, str], ...]] = {}
        self._review_days: dict[str, ReviewDayRecord] = {}
        self._conflicts: tuple[CalendarConflict, ...] = ()
        self._pending_verifications: tuple[PendingVerification, ...] = ()
        self._last_update_error: str = ""
        self._recovered_from: str = ""
        self._year_cache: dict[tuple[int, int], CalendarYearSummary] = {}
        self._classify_cache: dict[str, CalendarDayInfo] = {}
        self._updater_thread: threading.Thread | None = None
        self._load_initial()

    def _load_file(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("[SmartCalendar] Failed reading %s: %s", path, exc)
            return None
        ok, reason = _validate_calendar_payload(data)
        if not ok:
            log.warning("[SmartCalendar] Rejected invalid calendar %s: %s", path, reason)
            return None
        return data

    def _load_initial(self) -> None:
        bak_path = self._store_path.with_suffix(self._store_path.suffix + ".bak")
        candidates = (
            ("runtime", self._store_path),
            ("backup", bak_path),
            ("bundled", self._bundled_path),
        )
        for label, path in candidates:
            data = self._load_file(path)
            if data is not None:
                self._apply_in_memory(data)
                if label != "runtime" and self._store_path.exists():
                    self._recovered_from = label
                    log.warning(
                        "[SmartCalendar] Recovered calendar from %s (%s) after runtime corruption.",
                        label,
                        path,
                    )
                return
        raise RuntimeError(
            f"Unable to load a valid NSE calendar from {self._store_path}, "
            f"{bak_path}, or {self._bundled_path}"
        )

    def _apply_in_memory(self, data: dict[str, Any]) -> None:
        holidays: dict[str, HolidayRecord] = {}
        for iso, item in sorted(data["closed_dates"].items()):
            holidays[iso] = HolidayRecord(
                date_iso=iso,
                name=str(item.get("name") or "").strip(),
                source=str(item.get("source") or "").strip(),
                circular_ref=str(item.get("circular_ref") or item.get("source") or "").strip(),
                source_url=str(item.get("source_url") or "").strip(),
                verification_status=str(item.get("verification_status") or "VERIFIED").strip(),
                verified_at=str(item.get("verified_at") or "").strip(),
                moved_from=str(item.get("moved_from") or "").strip(),
            )
        special: dict[str, SpecialSessionRecord] = {}
        legacy_map: dict[str, tuple[dict[str, str], ...]] = {}
        for iso, item in sorted(data["special_sessions"].items()):
            wins = tuple(
                {str(k): str(v) for k, v in w.items() if v is not None}
                for w in item.get("windows", [])
            )
            special[iso] = SpecialSessionRecord(
                date_iso=iso,
                kind=str(item.get("kind") or "SPECIAL").strip().upper(),
                name=str(item.get("name") or "Special Trading Session").strip(),
                source=str(item.get("source") or "").strip(),
                circular_ref=str(item.get("circular_ref") or item.get("source") or "").strip(),
                source_url=str(item.get("source_url") or "").strip(),
                verified_at=str(item.get("verified_at") or "").strip(),
                verification_status=str(item.get("verification_status") or "VERIFIED").strip(),
                windows=wins,
                holiday_source=str(item.get("holiday_source") or "").strip(),
            )
            legacy_map[iso] = wins
        review: dict[str, ReviewDayRecord] = {}
        for iso, item in sorted(data.get("review_days", {}).items()):
            review[iso] = ReviewDayRecord(
                date_iso=iso,
                kind=str(item.get("kind") or "INTERRUPTION").strip().upper(),
                reason=str(item.get("reason") or "").strip(),
                source=str(item.get("source") or "").strip(),
                circular_ref=str(item.get("circular_ref") or item.get("source") or "").strip(),
                source_url=str(item.get("source_url") or "").strip(),
                verification_status=str(
                    item.get("verification_status") or "VERIFIED_INTERRUPTION"
                ).strip(),
                verified_at=str(item.get("verified_at") or "").strip(),
            )
        conflicts: list[CalendarConflict] = []
        for raw_c in data.get("conflicts", []):
            if isinstance(raw_c, dict):
                conflicts.append(
                    CalendarConflict(
                        date_iso=str(raw_c.get("date_iso") or ""),
                        conflict_type=str(raw_c.get("conflict_type") or ""),
                        existing_value=str(raw_c.get("existing_value") or ""),
                        incoming_value=str(raw_c.get("incoming_value") or ""),
                        source_url=str(raw_c.get("source_url") or ""),
                        detected_at=str(raw_c.get("detected_at") or ""),
                    )
                )
        pending: list[PendingVerification] = []
        for raw_p in data.get("pending_verifications", []):
            if isinstance(raw_p, dict):
                pending.append(
                    PendingVerification(
                        ref=str(raw_p.get("ref") or ""),
                        category=str(raw_p.get("category") or ""),
                        subject=str(raw_p.get("subject") or ""),
                        cir_date=str(raw_p.get("cir_date") or ""),
                        source_url=str(raw_p.get("source_url") or ""),
                        status=str(raw_p.get("status") or "PENDING_VERIFICATION"),
                        detected_at=str(raw_p.get("detected_at") or ""),
                        date_iso=str(raw_p.get("date_iso") or ""),
                    )
                )
        self._raw = copy.deepcopy(data)
        self._from_date = date.fromisoformat(str(data["from_date"])[:10])
        self._through_date = date.fromisoformat(str(data["through_date"])[:10])
        self._holidays = holidays
        self._holiday_isos = frozenset(holidays.keys())
        self._special_sessions = special
        self._special_legacy_map = legacy_map
        self._review_days = review
        self._conflicts = tuple(conflicts)
        self._pending_verifications = tuple(pending)
        self._version += 1
        self._year_cache.clear()
        self._classify_cache = {}
        if self is _SINGLETON:
            with contextlib.suppress(Exception):
                from data import settings as _settings

                _settings.refresh_nse_calendar_exports()

    @property
    def version(self) -> int:
        return self._version

    @property
    def from_date(self) -> date:
        return self._from_date

    @property
    def through_date(self) -> date:
        return self._through_date

    @property
    def store_path(self) -> Path:
        return self._store_path

    @property
    def recovered_from(self) -> str:
        return self._recovered_from

    @property
    def last_update_error(self) -> str:
        return self._last_update_error

    @property
    def last_checked_date(self) -> str:
        return str(self._raw.get("last_checked_date") or "")

    @property
    def last_updated_at(self) -> str:
        return str(self._raw.get("last_updated_at") or "")

    @property
    def last_verified_at(self) -> str:
        return str(self._raw.get("last_verified_at") or "")

    @property
    def conflicts(self) -> tuple[CalendarConflict, ...]:
        return self._conflicts

    @property
    def pending_verifications(self) -> tuple[PendingVerification, ...]:
        return self._pending_verifications

    def holidays_set(self) -> frozenset[str]:
        """O(1) immutable set of confirmed NSE full-day holiday ISO dates."""
        return self._holiday_isos

    def holiday_records(self) -> dict[str, HolidayRecord]:
        with self._lock:
            return dict(self._holidays)

    def special_sessions_map(self) -> dict[str, tuple[dict[str, str], ...]]:
        """Legacy-compatible mapping ``{iso: (window_dict, ...)}``."""
        with self._lock:
            return {
                iso: tuple(dict(w) for w in wins) for iso, wins in self._special_legacy_map.items()
            }

    def review_days_map(self) -> dict[str, ReviewDayRecord]:
        with self._lock:
            return dict(self._review_days)

    def is_unknown_date(self, value: date | datetime | str) -> bool:
        day = to_ist_date(value)
        return day < self._from_date or day > self._through_date

    def is_weekend(self, value: date | datetime | str) -> bool:
        return to_ist_date(value).weekday() >= 5

    def is_holiday(self, value: date | datetime | str) -> bool:
        return to_ist_date(value).isoformat() in self._holiday_isos

    def is_special_session(self, value: date | datetime | str) -> bool:
        return to_ist_date(value).isoformat() in self._special_sessions

    def is_review_day(self, value: date | datetime | str) -> bool:
        return to_ist_date(value).isoformat() in self._review_days

    def get_review_day(self, value: date | datetime | str) -> ReviewDayRecord | None:
        return self._review_days.get(to_ist_date(value).isoformat())

    def get_special_session(self, value: date | datetime | str) -> SpecialSessionRecord | None:
        return self._special_sessions.get(to_ist_date(value).isoformat())

    def get_holiday(self, value: date | datetime | str) -> HolidayRecord | None:
        return self._holidays.get(to_ist_date(value).isoformat())

    def classify_day(self, value: date | datetime | str) -> CalendarDayInfo:
        """Resolve complete exchange schedule status for ``value`` in Asia/Kolkata."""
        cache = self._classify_cache
        if type(value) is str and len(value) == 10:
            cached = cache.get(value)
            if cached is not None:
                return cached
        day = to_ist_date(value)
        iso = day.isoformat()
        cached = cache.get(iso)
        if cached is not None:
            return cached
        info = self._compute_day_info(day, iso)
        if len(cache) < 8192:
            cache[iso] = info
        return info

    def _compute_day_info(self, day: date, iso: str) -> CalendarDayInfo:
        weekend = day.weekday() >= 5

        # Special trading sessions ALWAYS override normal holiday and weekend rules.
        spec = self._special_sessions.get(iso)
        if spec is not None:
            wins = tuple((w.get("start", ""), w.get("end", "")) for w in spec.windows)
            return CalendarDayInfo(
                date=day,
                status=STATUS_SPECIAL_SESSION,
                is_trading_day=True,
                verified=spec.verification_status.upper() == "VERIFIED",
                name=spec.name,
                reason=spec.kind,
                windows=wins,
                circular_ref=spec.circular_ref,
                source_url=spec.source_url,
                verified_at=spec.verified_at,
                is_weekend=weekend,
                has_special_session=True,
                is_interrupted=False,
            )

        # Outside verified horizon -> explicitly UNKNOWN (never invent holiday/trading status).
        if day < self._from_date or day > self._through_date:
            return CalendarDayInfo(
                date=day,
                status=STATUS_UNKNOWN,
                is_trading_day=not weekend,
                verified=False,
                name="Calendar Verification Required",
                reason=f"Date {iso} is outside verified calendar range "
                f"({self._from_date.isoformat()} to {self._through_date.isoformat()})",
                windows=(("09:15", "15:30"),) if not weekend else (),
                circular_ref="",
                source_url="",
                verified_at="",
                is_weekend=weekend,
                has_special_session=False,
                is_interrupted=False,
            )

        hol = self._holidays.get(iso)
        if hol is not None:
            return CalendarDayInfo(
                date=day,
                status=STATUS_HOLIDAY,
                is_trading_day=False,
                verified=hol.verification_status.upper() == "VERIFIED",
                name=hol.name,
                reason="Exchange holiday",
                windows=(),
                circular_ref=hol.circular_ref,
                source_url=hol.source_url,
                verified_at=hol.verified_at,
                is_weekend=weekend,
                has_special_session=False,
                is_interrupted=False,
            )

        if weekend:
            return CalendarDayInfo(
                date=day,
                status=STATUS_WEEKEND,
                is_trading_day=False,
                verified=True,
                name="Weekend Closed",
                reason=day.strftime("%A"),
                windows=(),
                circular_ref="",
                source_url="",
                verified_at="",
                is_weekend=True,
                has_special_session=False,
                is_interrupted=False,
            )

        rev = self._review_days.get(iso)
        if rev is not None:
            return CalendarDayInfo(
                date=day,
                status=STATUS_INTERRUPTED,
                is_trading_day=True,
                verified=True,
                name=rev.kind.replace("_", " ").title(),
                reason=rev.reason,
                windows=(("09:15", "15:30"),),
                circular_ref=rev.circular_ref,
                source_url=rev.source_url,
                verified_at=rev.verified_at,
                is_weekend=False,
                has_special_session=False,
                is_interrupted=True,
            )

        return CalendarDayInfo(
            date=day,
            status=STATUS_REGULAR_TRADING,
            is_trading_day=True,
            verified=True,
            name="Regular Trading Day",
            reason="NSE Capital Market continuous session",
            windows=(("09:15", "15:30"),),
            circular_ref=str(self._raw.get("annual_circulars", {}).get(str(day.year), "")),
            source_url="",
            verified_at=str(self._raw.get("last_verified_at") or "")[:10],
            is_weekend=False,
            has_special_session=False,
            is_interrupted=False,
        )

    def is_trading_day(self, value: date | datetime | str) -> bool:
        """True when NSE CM trades on ``value`` (special sessions override weekends/holidays)."""
        day = to_ist_date(value)
        iso = day.isoformat()
        if iso in self._special_sessions:
            return True
        if iso in self._holiday_isos:
            return False
        return day.weekday() < 5

    def is_confirmed_closed(self, value: date | datetime | str) -> bool:
        """True ONLY for confirmed closed dates (never True for UNKNOWN future dates)."""
        day = to_ist_date(value)
        iso = day.isoformat()
        if iso in self._special_sessions:
            return False
        if day < self._from_date or day > self._through_date:
            return False
        return iso in self._holiday_isos or day.weekday() >= 5

    def range_has_possible_trading_session(
        self,
        start: date | datetime | str,
        end: date | datetime | str,
        *,
        excluded_dates: Iterable[date] = (),
    ) -> bool:
        """True if at least one trading or UNKNOWN date exists in ``[start, end]``.

        Used by the Download Engine to guarantee **zero broker requests** when a
        requested range consists strictly of confirmed holidays, closed weekends
        (with no special session), and user-excluded dates, while never silently
        skipping ``UNKNOWN`` future dates as holidays.
        """
        cur = to_ist_date(start)
        end_d = to_ist_date(end)
        if cur > end_d:
            return False
        excluded_set = set(excluded_dates)
        one_day = timedelta(days=1)
        while cur <= end_d:
            if cur not in excluded_set and not self.is_confirmed_closed(cur):
                return True
            cur += one_day
        return False

    def next_trading_day(self, value: date | datetime | str, *, inclusive: bool = False) -> date:
        """Return the next NSE CM trading date (handles weekends, holidays, special sessions)."""
        cur = to_ist_date(value)
        if not inclusive:
            cur += timedelta(days=1)
        one_day = timedelta(days=1)
        for _ in range(366):
            if self.is_trading_day(cur):
                return cur
            cur += one_day
        return cur

    def prev_trading_day(self, value: date | datetime | str, *, inclusive: bool = False) -> date:
        """Return the previous NSE CM trading date."""
        cur = to_ist_date(value)
        if not inclusive:
            cur -= timedelta(days=1)
        one_day = timedelta(days=1)
        for _ in range(366):
            if self.is_trading_day(cur):
                return cur
            cur -= one_day
        return cur

    def count_trading_days(
        self,
        start: date | datetime | str,
        end: date | datetime | str,
        *,
        inclusive_end: bool = False,
        excluded_dates: Iterable[date] = (),
    ) -> int:
        """Count NSE CM trading days between ``start`` and ``end``."""
        cur = to_ist_date(start)
        end_d = to_ist_date(end)
        excluded_set = set(excluded_dates)
        one_day = timedelta(days=1)
        total = 0
        while cur <= end_d if inclusive_end else cur < end_d:
            if cur not in excluded_set and self.is_trading_day(cur):
                total += 1
            cur += one_day
        return total

    def holidays_in_range(
        self, start: date | datetime | str, end: date | datetime | str
    ) -> tuple[HolidayRecord, ...]:
        s_iso = to_ist_date(start).isoformat()
        e_iso = to_ist_date(end).isoformat()
        with self._lock:
            return tuple(rec for iso, rec in self._holidays.items() if s_iso <= iso <= e_iso)

    def year_summary(self, year: int) -> CalendarYearSummary:
        """Return exact, cached, non-double-counted summary for ``year``."""
        with self._lock:
            key = (self._version, int(year))
            cached = self._year_cache.get(key)
            if cached is not None:
                return cached
            cur = date(int(year), 1, 1)
            end = date(int(year), 12, 31)
            one_day = timedelta(days=1)
            total = regular = hol_wd = hol_we = we_non_hol = special = interrupted = unknown = 0
            while cur <= end:
                total += 1
                info = self.classify_day(cur)
                if info.status == STATUS_SPECIAL_SESSION:
                    special += 1
                elif info.status == STATUS_UNKNOWN:
                    unknown += 1
                elif info.status == STATUS_HOLIDAY:
                    if info.is_weekend:
                        hol_we += 1
                    else:
                        hol_wd += 1
                elif info.status == STATUS_WEEKEND:
                    we_non_hol += 1
                elif info.status == STATUS_INTERRUPTED:
                    interrupted += 1
                else:
                    regular += 1
                cur += one_day
            summary = CalendarYearSummary(
                year=int(year),
                total_days=total,
                regular_trading_days=regular,
                full_holidays_weekday=hol_wd,
                full_holidays_weekend=hol_we,
                weekend_closures_non_holiday=we_non_hol,
                special_sessions=special,
                interrupted_days=interrupted,
                unknown_days=unknown,
            )
            self._year_cache[key] = summary
            return summary

    def apply_official_api_payload(
        self,
        raw_api_payload: Mapping[str, Any],
        *,
        source_url: str = OFFICIAL_CALENDAR_API_URL,
        circular_ref: str = "NSE_HOLIDAY_MASTER_CM",
        allow_cancellation: bool = False,
        allow_revision: bool = False,
        now_ist: datetime | None = None,
        persist: bool = True,
    ) -> CalendarUpdateResult:
        """Validate and merge official NSE CM holiday-master payload atomically.

        - Adds newly published years automatically without inventing holidays.
        - Prevents duplicate entries.
        - Detects added, revised, and cancelled holidays.
        - Preserves last verified entries on conflict unless ``allow_revision=True``
          or ``allow_cancellation=True``.
        - Persists atomically with ``.bak`` rollback protection.
        """
        ref_now = (
            now_ist.astimezone(IST) if (now_ist and now_ist.tzinfo) else (now_ist or _now_ist())
        )
        checked_at = ref_now.isoformat(timespec="seconds")
        incoming, parse_errors = _extract_cm_holidays_from_nse_api(raw_api_payload)
        if not incoming:
            err = "; ".join(parse_errors) or "No valid CM holiday rows found"
            with self._lock:
                self._last_update_error = err
            return CalendarUpdateResult(
                ok=False,
                applied=False,
                error=err,
                source_url=source_url,
                checked_at=checked_at,
            )

        with self._lock:
            candidate = copy.deepcopy(self._raw)
            closed_map: dict[str, dict[str, Any]] = dict(candidate.get("closed_dates", {}))
            special_map: dict[str, Any] = dict(candidate.get("special_sessions", {}))
            conflicts_list: list[dict[str, Any]] = list(candidate.get("conflicts", []))
            pending_list: list[dict[str, Any]] = list(candidate.get("pending_verifications", []))
            pending_refs = {
                str(item.get("ref") or "") for item in pending_list if isinstance(item, dict)
            }
            new_conflicts: list[CalendarConflict] = []
            added: list[str] = []
            revised: list[str] = []
            cancelled: list[str] = []
            pending_added = False
            # Filter out Muhurat/special-session asterisk markers so they never enter closed_dates.
            full_closure_incoming: dict[str, str] = {}
            for iso, desc in sorted(incoming.items()):
                if iso in special_map:
                    continue
                if _is_special_holiday_marker(desc):
                    p_ref = f"MUHURAT_MARKER:{iso}"
                    if p_ref not in pending_refs:
                        pending_list.append(
                            {
                                "ref": p_ref,
                                "category": "MUHURAT_TRADING",
                                "subject": desc,
                                "cir_date": ref_now.date().isoformat(),
                                "source_url": source_url,
                                "status": "PENDING_MUHURAT_TIMINGS",
                                "detected_at": checked_at,
                                "date_iso": iso,
                            }
                        )
                        pending_refs.add(p_ref)
                        pending_added = True
                    continue
                full_closure_incoming[iso] = desc

            incoming_years = sorted({int(iso[:4]) for iso in full_closure_incoming})
            added_years = [y for y in incoming_years if y > self._through_date.year]

            # Record parse-level duplicate conflicts without aborting valid rows.
            for p_err in parse_errors:
                c_obj = CalendarConflict(
                    date_iso=ref_now.date().isoformat(),
                    conflict_type="PARSE_WARNING",
                    existing_value="",
                    incoming_value=p_err,
                    source_url=source_url,
                    detected_at=checked_at,
                )
                new_conflicts.append(c_obj)

            # 1) Detect added and revised holiday records.
            for iso, desc in sorted(full_closure_incoming.items()):
                existing = closed_map.get(iso)
                if existing is None:
                    closed_map[iso] = {
                        "name": desc,
                        "source": circular_ref,
                        "circular_ref": circular_ref,
                        "source_url": source_url,
                        "verification_status": "VERIFIED",
                        "verified_at": ref_now.date().isoformat(),
                    }
                    added.append(iso)
                elif not _holiday_names_equivalent(str(existing.get("name") or ""), desc):
                    if allow_revision:
                        updated = dict(existing)
                        updated["name"] = desc
                        updated["revised_from_name"] = str(existing.get("name") or "")
                        updated["source"] = circular_ref
                        updated["circular_ref"] = circular_ref
                        updated["source_url"] = source_url
                        updated["verified_at"] = ref_now.date().isoformat()
                        closed_map[iso] = updated
                        revised.append(iso)
                    else:
                        new_conflicts.append(
                            CalendarConflict(
                                date_iso=iso,
                                conflict_type="REVISED_HOLIDAY_NAME",
                                existing_value=str(existing.get("name") or ""),
                                incoming_value=desc,
                                source_url=source_url,
                                detected_at=checked_at,
                            )
                        )

            # 2) Detect cancellations only within years fully reported by the payload.
            # Never cancel holidays in years the API payload didn't publish.
            for yr in incoming_years:
                yr_prefix = f"{yr:04d}-"
                for iso in sorted(closed_map):
                    if not iso.startswith(yr_prefix):
                        continue
                    if iso not in full_closure_incoming:
                        if allow_cancellation:
                            del closed_map[iso]
                            cancelled.append(iso)
                        else:
                            new_conflicts.append(
                                CalendarConflict(
                                    date_iso=iso,
                                    conflict_type="MISSING_IN_UPDATE",
                                    existing_value=str(closed_map[iso].get("name") or ""),
                                    incoming_value="",
                                    source_url=source_url,
                                    detected_at=checked_at,
                                )
                            )

            candidate["closed_dates"] = dict(sorted(closed_map.items()))
            if incoming_years:
                max_yr = max(self._through_date.year, max(incoming_years))
                candidate["through_date"] = f"{max_yr:04d}-12-31"
            for c_obj in new_conflicts:
                c_dict = {
                    "date_iso": c_obj.date_iso,
                    "conflict_type": c_obj.conflict_type,
                    "existing_value": c_obj.existing_value,
                    "incoming_value": c_obj.incoming_value,
                    "source_url": c_obj.source_url,
                    "detected_at": c_obj.detected_at,
                }
                if c_dict not in conflicts_list:
                    conflicts_list.append(c_dict)
            candidate["conflicts"] = conflicts_list
            candidate["pending_verifications"] = pending_list
            candidate["schema_version"] = _SCHEMA_VERSION
            candidate["last_checked_date"] = ref_now.date().isoformat()
            candidate["last_verified_at"] = checked_at
            applied = bool(added or revised or cancelled or added_years or pending_added)
            if applied:
                candidate["last_updated_at"] = checked_at

            ok, val_err = _validate_calendar_payload(candidate)
            if not ok:
                self._last_update_error = val_err
                return CalendarUpdateResult(
                    ok=False,
                    applied=False,
                    error=val_err,
                    source_url=source_url,
                    checked_at=checked_at,
                )

            if persist:
                try:
                    _atomic_write_json(self._store_path, candidate)
                except OSError as exc:
                    err = f"Atomic calendar write failed: {exc}"
                    self._last_update_error = err
                    return CalendarUpdateResult(
                        ok=False,
                        applied=False,
                        error=err,
                        source_url=source_url,
                        checked_at=checked_at,
                    )

            self._apply_in_memory(candidate)
            self._last_update_error = ""
            return CalendarUpdateResult(
                ok=True,
                applied=applied,
                added_holidays=tuple(added),
                revised_holidays=tuple(revised),
                cancelled_holidays=tuple(cancelled),
                added_years=tuple(added_years),
                conflicts=tuple(new_conflicts),
                source_url=source_url,
                checked_at=checked_at,
            )

    def ingest_official_circulars(
        self,
        raw_circulars_payload: Mapping[str, Any],
        *,
        now_ist: datetime | None = None,
        persist: bool = True,
    ) -> int:
        """Scan official NSE equity circulars and queue relevant notices for verification.

        Returns the count of newly recorded pending-verification entries.
        Never guesses dates/timings or mutates verified holidays/special sessions.
        """
        rows = raw_circulars_payload.get("data")
        if not isinstance(rows, list):
            return 0
        ref_now = (
            now_ist.astimezone(IST) if (now_ist and now_ist.tzinfo) else (now_ist or _now_ist())
        )
        detected_at = ref_now.isoformat(timespec="seconds")
        new_items: list[dict[str, Any]] = []
        with self._lock:
            candidate = copy.deepcopy(self._raw)
            pending_list: list[dict[str, Any]] = list(candidate.get("pending_verifications", []))
            known_refs = {
                str(item.get("ref") or "") for item in pending_list if isinstance(item, dict)
            }
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                item = _classify_exchange_circular(row)
                if item is None or item.ref in known_refs:
                    continue
                known_refs.add(item.ref)
                new_items.append(
                    {
                        "ref": item.ref,
                        "category": item.category,
                        "subject": item.subject,
                        "cir_date": item.cir_date,
                        "source_url": item.source_url,
                        "status": item.status,
                        "detected_at": detected_at,
                        "date_iso": item.date_iso,
                    }
                )
            if not new_items:
                return 0
            pending_list.extend(new_items)
            candidate["pending_verifications"] = pending_list
            ok, val_err = _validate_calendar_payload(candidate)
            if not ok:
                self._last_update_error = val_err
                return 0
            if persist:
                try:
                    _atomic_write_json(self._store_path, candidate)
                except OSError as exc:
                    self._last_update_error = f"Atomic circular write failed: {exc}"
                    return 0
            self._apply_in_memory(candidate)
            return len(new_items)

    def apply_verified_special_session(
        self,
        date_iso: str,
        entry: Mapping[str, Any],
        *,
        now_ist: datetime | None = None,
        persist: bool = True,
    ) -> CalendarUpdateResult:
        """Apply one officially verified special session (rejects guesses/roll-forwards)."""
        ref_now = (
            now_ist.astimezone(IST) if (now_ist and now_ist.tzinfo) else (now_ist or _now_ist())
        )
        checked_at = ref_now.isoformat(timespec="seconds")
        parsed_day = _parse_iso_date(date_iso)
        if parsed_day is None:
            return CalendarUpdateResult(
                ok=False, applied=False, error=f"Invalid date: {date_iso!r}", checked_at=checked_at
            )
        wins = entry.get("windows")
        src_url = str(entry.get("source_url") or "").strip()
        circ_ref = str(entry.get("circular_ref") or "").strip()
        ver_at = str(entry.get("verified_at") or "").strip()
        if (
            not isinstance(wins, list)
            or not wins
            or not circ_ref
            or not src_url.startswith(("https://", "http://"))
            or _parse_iso_date(ver_at) is None
        ):
            return CalendarUpdateResult(
                ok=False,
                applied=False,
                error=(
                    "Missing official verification metadata "
                    "(windows/circular_ref/source_url/verified_at)"
                ),
                source_url=src_url,
                checked_at=checked_at,
            )
        for w in wins:
            if not isinstance(w, Mapping):
                return CalendarUpdateResult(
                    ok=False, applied=False, error="Window must be a mapping", checked_at=checked_at
                )
            if str(w.get("date") or date_iso).strip() != date_iso:
                return CalendarUpdateResult(
                    ok=False,
                    applied=False,
                    error=(
                        f"Window date mismatch for {date_iso} (prior-year roll-forward forbidden)"
                    ),
                    checked_at=checked_at,
                )
            ok_w, err_w = _validate_window_dict(date_iso, w)
            if not ok_w:
                return CalendarUpdateResult(
                    ok=False, applied=False, error=err_w, source_url=src_url, checked_at=checked_at
                )
        with self._lock:
            candidate = copy.deepcopy(self._raw)
            special_map = dict(candidate.get("special_sessions", {}))
            special_map[date_iso] = copy.deepcopy(dict(entry))
            candidate["special_sessions"] = dict(sorted(special_map.items()))
            # Remove any resolved Muhurat marker for this date from pending_verifications.
            candidate["pending_verifications"] = [
                p
                for p in candidate.get("pending_verifications", [])
                if not (isinstance(p, dict) and str(p.get("date_iso") or "") == date_iso)
            ]
            candidate["last_updated_at"] = checked_at
            candidate["last_verified_at"] = checked_at
            ok, val_err = _validate_calendar_payload(candidate)
            if not ok:
                return CalendarUpdateResult(
                    ok=False,
                    applied=False,
                    error=val_err,
                    source_url=src_url,
                    checked_at=checked_at,
                )
            if persist:
                try:
                    _atomic_write_json(self._store_path, candidate)
                except OSError as exc:
                    return CalendarUpdateResult(
                        ok=False,
                        applied=False,
                        error=f"Atomic special-session write failed: {exc}",
                        source_url=src_url,
                        checked_at=checked_at,
                    )
            self._apply_in_memory(candidate)
            return CalendarUpdateResult(
                ok=True, applied=True, source_url=src_url, checked_at=checked_at
            )

    def needs_daily_check(self, now_ist: datetime | None = None) -> bool:
        """True when auto-update is enabled and today's IST check has not yet run."""
        if not bool(self._raw.get("auto_update_enabled", True)):
            return False
        today_iso = to_ist_date(now_ist or _now_ist()).isoformat()
        return self.last_checked_date < today_iso

    def check_and_update(
        self,
        *,
        force: bool = False,
        fetcher: Callable[[], Mapping[str, Any]] | None = None,
        circulars_fetcher: Callable[[], Mapping[str, Any]] | None = None,
        now_ist: datetime | None = None,
        persist: bool = True,
    ) -> CalendarUpdateResult:
        """Check official NSE calendar + circulars once per IST day (or when ``force=True``).

        Never raises on network/offline failures; preserves last verified calendar.
        """
        ref_now = (
            now_ist.astimezone(IST) if (now_ist and now_ist.tzinfo) else (now_ist or _now_ist())
        )
        checked_at = ref_now.isoformat(timespec="seconds")
        if not force and not self.needs_daily_check(ref_now):
            return CalendarUpdateResult(
                ok=True,
                applied=False,
                source_url=OFFICIAL_CALENDAR_API_URL,
                checked_at=checked_at,
            )
        circulars_payload: Mapping[str, Any] | None = None
        try:
            if fetcher is None and circulars_fetcher is None:
                payload, circulars_payload = fetch_official_nse_bundle()
            else:
                fetch_fn = fetcher if fetcher is not None else fetch_official_nse_holidays
                payload = fetch_fn()
                if circulars_fetcher is not None:
                    with contextlib.suppress(Exception):
                        circulars_payload = circulars_fetcher()
        except Exception as exc:
            err = f"Official NSE calendar check failed (using local verified calendar): {exc}"
            log.debug("[SmartCalendar] %s", err)
            with self._lock:
                self._last_update_error = err
            return CalendarUpdateResult(
                ok=False,
                applied=False,
                error=err,
                source_url=OFFICIAL_CALENDAR_API_URL,
                checked_at=checked_at,
            )
        result = self.apply_official_api_payload(
            payload,
            source_url=OFFICIAL_CALENDAR_API_URL,
            now_ist=ref_now,
            persist=persist,
        )
        if result.ok and circulars_payload is not None:
            self.ingest_official_circulars(circulars_payload, now_ist=ref_now, persist=persist)
        return result

    def maybe_check_for_update_async(
        self,
        *,
        fetcher: Callable[[], Mapping[str, Any]] | None = None,
    ) -> bool:
        """Kick off at most one non-blocking daily catch-up check (no polling loop)."""
        if not self.needs_daily_check():
            return False
        with self._lock:
            if self._updater_thread is not None and self._updater_thread.is_alive():
                return False

            def _worker() -> None:
                try:
                    self.check_and_update(force=False, fetcher=fetcher)
                except Exception as exc:  # pragma: no cover - defensive daemon guard
                    log.debug("[SmartCalendar] Background update failed: %s", exc)

            t = threading.Thread(
                target=_worker,
                name="nse-calendar-daily-check",
                daemon=True,
            )
            self._updater_thread = t
            t.start()
            return True


_SINGLETON_LOCK = threading.Lock()
_SINGLETON: SmartNseCalendar | None = None


def get_smart_nse_calendar() -> SmartNseCalendar:
    """Return the process-wide shared Smart NSE Calendar loaded once in memory."""
    global _SINGLETON
    if _SINGLETON is None:
        with _SINGLETON_LOCK:
            if _SINGLETON is None:
                _SINGLETON = SmartNseCalendar()
    return _SINGLETON


__all__ = [
    "BUNDLED_CALENDAR_PATH",
    "DEFAULT_RUNTIME_CALENDAR_PATH",
    "IST",
    "OFFICIAL_CALENDAR_API_URL",
    "OFFICIAL_CALENDAR_PAGE_URL",
    "OFFICIAL_CIRCULARS_API_URL",
    "STATUS_HOLIDAY",
    "STATUS_INTERRUPTED",
    "STATUS_REGULAR_TRADING",
    "STATUS_SPECIAL_SESSION",
    "STATUS_UNKNOWN",
    "STATUS_WEEKEND",
    "CalendarConflict",
    "CalendarDayInfo",
    "CalendarUpdateResult",
    "CalendarYearSummary",
    "HolidayRecord",
    "PendingVerification",
    "ReviewDayRecord",
    "SmartNseCalendar",
    "SpecialSessionRecord",
    "fetch_official_nse_bundle",
    "fetch_official_nse_circulars",
    "fetch_official_nse_holidays",
    "get_smart_nse_calendar",
    "to_ist_date",
]
