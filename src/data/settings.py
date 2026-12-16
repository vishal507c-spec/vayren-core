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

# NSE market holidays — preserved unchanged from the original engine.
NSE_HOLIDAYS: frozenset[str] = frozenset(
    {
        # 2017 (verified exchange closures)
        "2017-01-26",
        "2017-02-24",
        "2017-03-13",
        "2017-04-04",
        "2017-04-14",
        "2017-05-01",
        "2017-06-26",
        "2017-08-15",
        "2017-08-25",
        "2017-10-02",
        "2017-10-20",
        "2017-12-25",
        # 2018 (verified exchange closures)
        "2018-01-26",
        "2018-02-13",
        "2018-03-02",
        "2018-03-29",
        "2018-03-30",
        "2018-05-01",
        "2018-08-15",
        "2018-08-22",
        "2018-09-13",
        "2018-09-20",
        "2018-10-02",
        "2018-10-18",
        "2018-11-08",
        "2018-11-23",
        "2018-12-25",
        # 2019 (verified exchange closures)
        "2019-03-04",
        "2019-03-21",
        "2019-04-17",
        "2019-04-19",
        "2019-04-29",
        "2019-05-01",
        "2019-06-05",
        "2019-08-12",
        "2019-08-15",
        "2019-09-02",
        "2019-09-10",
        "2019-10-02",
        "2019-10-08",
        "2019-10-21",
        "2019-10-28",
        "2019-11-12",
        "2019-12-25",
        # 2020 (verified exchange closures)
        "2020-02-21",
        "2020-03-10",
        "2020-04-02",
        "2020-04-06",
        "2020-04-10",
        "2020-04-14",
        "2020-05-01",
        "2020-05-25",
        "2020-10-02",
        "2020-11-16",
        "2020-11-30",
        "2020-12-25",
        # 2021 (verified exchange closures)
        "2021-01-26",
        "2021-03-11",
        "2021-03-29",
        "2021-04-02",
        "2021-04-14",
        "2021-04-21",
        "2021-05-13",
        "2021-07-21",
        "2021-08-19",
        "2021-09-10",
        "2021-10-15",
        "2021-11-05",
        "2021-11-19",
        # 2022 (verified exchange closures)
        "2022-01-26",
        "2022-03-01",
        "2022-03-18",
        "2022-04-14",
        "2022-04-15",
        "2022-05-03",
        "2022-08-09",
        "2022-08-15",
        "2022-08-31",
        "2022-10-05",
        "2022-10-26",
        "2022-11-08",
        # 2023 (verified exchange closures)
        "2023-01-26",
        "2023-03-07",
        "2023-03-30",
        "2023-04-04",
        "2023-04-07",
        "2023-04-14",
        "2023-05-01",
        "2023-06-29",
        "2023-08-15",
        "2023-09-19",
        "2023-10-02",
        "2023-10-24",
        "2023-11-14",
        "2023-11-27",
        "2023-12-25",
        # 2024
        "2024-01-22",
        "2024-01-26",
        "2024-03-08",
        "2024-03-25",
        "2024-03-29",
        "2024-04-11",
        "2024-04-14",
        "2024-04-17",
        "2024-04-21",
        "2024-05-01",
        "2024-05-20",
        "2024-05-23",
        "2024-06-17",
        "2024-07-17",
        "2024-08-15",
        "2024-10-02",
        "2024-10-12",
        "2024-10-14",
        "2024-11-01",
        "2024-11-15",
        "2024-11-20",
        "2024-12-25",
        # 2025
        "2025-01-26",
        "2025-02-26",
        "2025-03-14",
        "2025-03-31",
        "2025-04-10",
        "2025-04-14",
        "2025-04-18",
        "2025-04-21",
        "2025-05-01",
        "2025-06-07",
        "2025-07-06",
        "2025-08-15",
        "2025-08-27",
        "2025-10-02",
        "2025-10-20",
        "2025-10-22",
        "2025-10-23",
        "2025-11-05",
        "2025-12-25",
        # 2026
        "2026-01-15",
        "2026-01-26",
        "2026-03-03",
        "2026-03-20",
        "2026-03-26",
        "2026-03-31",
        "2026-04-02",
        "2026-04-03",
        "2026-04-14",
        "2026-05-01",
        "2026-05-28",
        "2026-06-26",
        "2026-07-25",
        "2026-08-15",
        "2026-09-14",
        "2026-09-16",
        "2026-10-02",
        "2026-10-20",
        "2026-11-10",
        "2026-11-24",
        "2026-12-25",
    }
)


# NSE special trading sessions (Muhurat trading, disaster recovery drills, etc.)
# Every newly verified entry must record exact exchange, segment, date,
# normal CTS start/end (IST), optional cas_end, security_category, pre_open
# bounds (kept separate from normal trading), circular_ref, source_url, and verified_at.
# NEVER copy or roll forward prior-year special-session timings onto another year.
NSE_SPECIAL_SESSIONS: dict[str, tuple[dict[str, str], ...]] = {
    # 2024 (historical entries prior to source-verification metadata enforcement)
    "2024-03-02": (
        {"start": "09:15", "end": "10:00", "name": "Disaster Recovery Session 1"},
        {"start": "11:30", "end": "12:30", "name": "Disaster Recovery Session 2"},
    ),
    "2024-05-18": (
        {"start": "09:15", "end": "10:00", "name": "Disaster Recovery Session 1"},
        {"start": "11:30", "end": "12:30", "name": "Disaster Recovery Session 2"},
    ),
    "2024-11-01": (
        {"start": "18:00", "end": "19:15", "name": "Diwali Laxmi Pujan (Muhurat Trading)"},
    ),
    # 2025 (historical entry prior to source-verification metadata enforcement)
    "2025-10-21": (
        {"start": "18:15", "end": "19:15", "name": "Diwali Laxmi Pujan (Muhurat Trading)"},
    ),
    # 2026 — Official NSE Capital Market circular NSE/CMTR/76941 (149/2026), 19 Oct 2026:
    # Block deal: 13:50-14:05; Pre-open: 14:05-14:20; Normal CTS open: 14:20 IST.
    # CAS continuous close: 15:15 (CAS auction phases 15:15-15:35 separate);
    # Non-CAS Normal CTS close: 15:30 IST. FYERS 15m clock-grid bars: 14:15..15:15.
    "2026-11-08": (
        {
            "start": "14:20",
            "end": "15:30",
            "cas_end": "15:15",
            "pre_open_start": "14:05",
            "pre_open_end": "14:20",
            "cas_phase": "15:15-15:35",
            "name": "Diwali Laxmi Pujan (Muhurat Trading)",
            "exchange": "NSE",
            "segment": "CAPITAL_MARKET",
            "date": "2026-11-08",
            "timezone": "Asia/Kolkata",
            "session_type": "NORMAL_CTS",
            "security_category": "NON_CAS",
            "circular_ref": "NSE/CMTR/76941 (149/2026)",
            "source_url": "https://nsearchives.nseindia.com/content/circulars/CMTR76941.pdf",
            "verified_at": "2026-12-06",
            "verified_provider": "FYERS_15M",
            "verified_15m_grid": "14:15,14:30,14:45,15:00,15:15",
        },
    ),
}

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
