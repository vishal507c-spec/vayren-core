"""Download settings — the configuration boundary of the historical downloader.

VAYREN has no configuration framework: modules receive everything through
constructor injection from the composition root (CLI args + environment). This dataclass
is that boundary for 02_data. Machine-specific hard-coded paths (the old
engine's ``D:\\ZerodhaTradingData``, ``Desktop\\token.json``) are gone — every
path is derived from ``data_dir`` and overridable.

Broker credentials are NOT part of the settings: they are read from the
environment at auth time by the selected provider's adapter and never appear
in events, logs, manifests or the system model.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from data.nse_calendar import get_smart_nse_calendar

DEFAULT_PROVIDER_BROKER_ID = "zerodha"

# Canonical interval ids (broker-agnostic) and their human-readable labels.
# The selected provider adapter maps these to broker-specific interval ids.
INTERVAL_LABEL: dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
}

INTERVAL_MINUTES: dict[str, int] = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
}

# Single centralized source of truth: loaded once from SmartNseCalendar
# (seed: src/data/nse_equity_calendar.json, runtime cache: ~/.vayren/data/).
# Covers 2016 onward with official NSE circulars, special sessions, and verified
# interruptions. User exclusions remain separate in data.candle_policy.
NSE_HOLIDAYS: frozenset[str] = get_smart_nse_calendar().holidays_set()


# NSE special trading sessions (Muhurat trading, Budget sessions, disaster recovery drills).
# Loaded from the same SmartNseCalendar single source of truth.
# Every verified entry records exact exchange, segment, date, normal CTS start/end (IST),
# optional cas_end, security_category, circular_ref, source_url, and verified_at.
# NEVER copy or roll forward prior-year special-session timings onto another year.
NSE_SPECIAL_SESSIONS: dict[str, tuple[dict[str, str], ...]] = (
    get_smart_nse_calendar().special_sessions_map()
)


def refresh_nse_calendar_exports() -> None:
    """Sync module-level holiday/special exports with the live SmartNseCalendar."""
    global NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS
    cal = get_smart_nse_calendar()
    NSE_HOLIDAYS = cal.holidays_set()
    NSE_SPECIAL_SESSIONS = cal.special_sessions_map()


_REQUIRED_SPECIAL_METADATA_FIELDS: tuple[str, ...] = (
    "exchange",
    "segment",
    "date",
    "security_category",
    "circular_ref",
    "source_url",
    "verified_at",
)


@dataclass(frozen=True)
class SpecialSessionWindow:
    """Resolved special trading session bounds and source verification state."""

    start: str
    end: str
    non_cas_end: str
    cas_end: str | None
    pre_open_start: str | None
    pre_open_end: str | None
    name: str
    exchange: str
    segment: str
    date: str
    verified: bool
    verification_reason: str
    category_status: str
    verified_provider: str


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


def validate_special_session_entry(date_iso: str, spec: Mapping[str, str]) -> tuple[bool, str]:
    """Validate bounds and official exchange verification metadata for one special session."""
    try:
        date.fromisoformat(str(date_iso))
    except ValueError:
        return False, f"Invalid calendar date key: {date_iso!r}"
    s_hm = _parse_hhmm(spec.get("start", ""))
    e_hm = _parse_hhmm(spec.get("end", ""))
    if s_hm is None or e_hm is None or s_hm >= e_hm:
        return False, f"Invalid start/end session bounds for {date_iso}"
    cas_raw = str(spec.get("cas_end") or "").strip()
    if cas_raw:
        c_hm = _parse_hhmm(cas_raw)
        if c_hm is None or not (s_hm < c_hm <= e_hm):
            return False, f"Invalid CAS continuous close bound {cas_raw!r} for {date_iso}"
    pre_s_raw = str(spec.get("pre_open_start") or "").strip()
    pre_e_raw = str(spec.get("pre_open_end") or "").strip()
    if pre_s_raw or pre_e_raw:
        ps_hm = _parse_hhmm(pre_s_raw)
        pe_hm = _parse_hhmm(pre_e_raw)
        if ps_hm is None or pe_hm is None or not (ps_hm < pe_hm <= s_hm):
            return False, f"Invalid pre-open bounds for {date_iso}"
    missing = [k for k in _REQUIRED_SPECIAL_METADATA_FIELDS if not str(spec.get(k) or "").strip()]
    if missing:
        return False, f"Missing source verification metadata ({', '.join(missing)})"
    if str(spec.get("date") or "").strip() != date_iso:
        return (
            False,
            f"Metadata date {spec.get('date')!r} != {date_iso!r} "
            "(prior-year copy/roll-forward forbidden)",
        )
    src_url = str(spec.get("source_url") or "").strip()
    if not (src_url.startswith("https://") or src_url.startswith("http://")):
        return False, f"Invalid official source_url {src_url!r}"
    try:
        date.fromisoformat(str(spec.get("verified_at") or "").strip())
    except ValueError:
        return False, f"Invalid verified_at date {spec.get('verified_at')!r}"
    return True, ""


def special_session_status(
    day: date | str,
    *,
    sessions: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
) -> tuple[str, str]:
    """Return ``('VERIFIED' | 'UNVERIFIED' | 'NONE', reason)`` for exact ``day``."""
    iso = day.isoformat() if isinstance(day, date) else str(day)[:10]
    table = NSE_SPECIAL_SESSIONS if sessions is None else sessions
    specs = table.get(iso)
    if not specs:
        return "NONE", ""
    for spec in specs:
        ok, reason = validate_special_session_entry(iso, spec)
        if not ok:
            return "UNVERIFIED", reason
    return "VERIFIED", ""


def resolve_special_session_windows(
    day: date | str,
    *,
    security_category: str | None = None,
    sessions: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
) -> tuple[SpecialSessionWindow, ...]:
    """Resolve special-session windows by exact date without prior-year fallback."""
    iso = day.isoformat() if isinstance(day, date) else str(day)[:10]
    table = NSE_SPECIAL_SESSIONS if sessions is None else sessions
    specs = table.get(iso)
    if not specs:
        return ()
    cat = str(security_category or "").strip().upper()
    out: list[SpecialSessionWindow] = []
    for spec in specs:
        s_str = str(spec.get("start") or "").strip()
        e_str = str(spec.get("end") or "").strip()
        s_hm = _parse_hhmm(s_str)
        e_hm = _parse_hhmm(e_str)
        if s_hm is None or e_hm is None or s_hm >= e_hm:
            continue
        ok, ver_reason = validate_special_session_entry(iso, spec)
        cas_raw = str(spec.get("cas_end") or "").strip() or None
        cas_hm = _parse_hhmm(cas_raw) if cas_raw else None
        if cas_raw and (cas_hm is None or not (s_hm < cas_hm <= e_hm)):
            cas_raw = None
        if cas_raw and cas_raw != e_str:
            if cat == "CAS":
                eff_end = cas_raw
                cat_status = "VERIFIED_CAS"
            elif cat == "NON_CAS":
                eff_end = e_str
                cat_status = "VERIFIED_NON_CAS"
            else:
                eff_end = cas_raw
                cat_status = "UNKNOWN_CATEGORY"
        else:
            eff_end = e_str
            declared = str(spec.get("security_category") or "").strip().upper()
            if cat in ("CAS", "NON_CAS"):
                cat_status = f"VERIFIED_{cat}"
            elif declared:
                cat_status = f"VERIFIED_{declared}"
            else:
                cat_status = "UNSPECIFIED"
        out.append(
            SpecialSessionWindow(
                start=s_str,
                end=eff_end,
                non_cas_end=e_str,
                cas_end=cas_raw,
                pre_open_start=str(spec.get("pre_open_start") or "").strip() or None,
                pre_open_end=str(spec.get("pre_open_end") or "").strip() or None,
                name=str(spec.get("name") or "Special Session"),
                exchange=str(spec.get("exchange") or ""),
                segment=str(spec.get("segment") or ""),
                date=str(spec.get("date") or iso),
                verified=ok,
                verification_reason=ver_reason,
                category_status=cat_status,
                verified_provider=str(spec.get("verified_provider") or "").strip(),
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class DownloadSettings:
    """Tunables of the historical download engine (old CONFIG section).

    Values are the original engine constants; only the paths are rebuilt:
    everything lives under ``data_dir`` unless explicitly overridden.
    """

    data_dir: str | Path
    symbols_csv: str | Path | None = None  # default: <data_dir>/symbols.csv
    token_file: str | Path | None = None  # default: <data_dir>/token.json
    logs_dir: str | Path | None = None  # default: <data_dir>/logs
    # Derived compatibility field (M7) — NOT an independent selection source.
    # INVARIANT: ``provider`` must always equal the authoritative
    # ``BrokerSelection.name``. The ONLY product write path is the
    # composition root (``00_app`` copies ``selection.name`` here when wired);
    # readers (factory, credentials manager, engine status) treat it as a
    # display/plumbing value. Default venue id single-sourced from the UBL
    # adapter package (one stable broker identity).
    provider: str = DEFAULT_PROVIDER_BROKER_ID
    exchange: str = "NSE"

    chunk_days: int = 200
    max_history_years: int = 10
    max_retries: int = 5
    retry_delay_s: float = 5.0

    chunk_delay_min: float = 1.0
    chunk_delay_max: float = 2.0
    symbol_delay_min: float = 2.0
    symbol_delay_max: float = 4.0

    max_consecutive_429: int = 3

    market_open_h: int = 9
    market_open_m: int = 15
    market_close_h: int = 15
    market_close_m: int = 40

    min_inter_call_seconds: float = 0.5

    tail_lag_tolerance_days: int = 5
    head_tolerance_trading_days: int = 5

    lock_stale_seconds: int = 120
    max_passes: int = 5

    default_interval: str = "15m"

    holidays: frozenset[str] = field(default_factory=lambda: NSE_HOLIDAYS)

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_dir", Path(self.data_dir))
        object.__setattr__(self, "symbols_csv", self._resolve("symbols.csv", self.symbols_csv))
        object.__setattr__(self, "token_file", self._resolve("token.json", self.token_file))
        object.__setattr__(self, "logs_dir", self._resolve("logs", self.logs_dir))

    def _resolve(self, default_name: str, override: str | Path | None) -> Path:
        if override is None:
            return Path(self.data_dir) / default_name
        return Path(override)

    @property
    def lock_file(self) -> Path:
        """Single-instance lock file inside the data directory."""
        return Path(self.data_dir) / "hist_engine.lock"

    @property
    def db_path(self) -> Path:
        """Directory holding one per-symbol candle database."""
        return Path(self.data_dir)
