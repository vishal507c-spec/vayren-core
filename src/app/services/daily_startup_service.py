"""Daily startup orchestration for unattended EC2 LIVE trading.

One small state machine owns the morning sequence (health -> auth ->
precheck -> start -> verify) for a single IST trading session:

* The trading day is decided by the existing exchange calendar authority
  (``data.settings`` holidays/special sessions + the FYERS session reader);
  weekends, holidays and excluded sessions skip without burning an
  authentication attempt, and unverified special sessions fail closed.
* Broker authentication is delegated to the injected auth port (the shared
  ``BrokerManager`` in production: a valid saved token is reused after a
  live ``/profile`` proof, an expired one goes through the existing
  PIN/TOTP auto-auth flow). Manual 2FA is never bypassed: it lands in
  ``AUTH_REQUIRED``, stops automatic retries for the day, and raises a
  durable alert with the operator login link.
* LIVE start is delegated to the injected live port (the existing
  ``LiveTradingService`` through headless). A scheduled start additionally
  requires the persistent auto-start preference (see
  :meth:`DailyStartupService.preference_load`), enabled once by the
  operator: a normal manual STOP bars only today's remaining scheduled
  phases (recorded same-day, see :meth:`record_manual_stop`) and leaves
  tomorrow's preference intact, while an explicit disable or DISARM
  revokes it for future days. Engine already RUNNING is verified, never
  double-started.

State, audit and alerts are JSON files under ``<data_dir>/live/`` written
atomically (tempfile + fsync + ``os.replace``); the audit log rotates at
2 MiB keeping three generations. The systemd timer CLI
(``app.lifecycle.daily_startup``) talks to the long-running gateway through
request/result files in the same directory, following the established
restart-helper pattern, so exactly one process ever owns the broker
manager and the live service.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo

    VENUE_TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # noqa: BLE001
    VENUE_TZ = timezone(timedelta(hours=5, minutes=30))

PHASES: tuple[str, ...] = ("health", "auth", "precheck", "start", "verify")
PHASE_TIMES_IST: tuple[tuple[str, int, int], ...] = (
    ("health", 8, 45),
    ("auth", 8, 50),
    ("precheck", 8, 55),
    ("start", 9, 0),
    ("verify", 9, 15),
)
STATES: frozenset[str] = frozenset(
    {
        "SCHEDULED",
        "AUTH_CHECKING",
        "AUTH_REQUIRED",
        "AUTHENTICATED",
        "PRECHECK_RUNNING",
        "WAITING_FOR_MARKET",
        "READY",
        "RUNNING",
        "DEGRADED",
        "BLOCKED",
        "STOPPED",
    }
)
# Auth-port failure kinds that need a human and stop automatic retries.
MANUAL_AUTH_KINDS: frozenset[str] = frozenset(
    {"AUTH_REQUIRED", "NOT_CONFIGURED", "CHALLENGE", "LOGIN_REQUIRED", "NO_BROKER"}
)
AUTH_EXPIRED_STATES: frozenset[str] = frozenset(
    {"LOGIN_REQUIRED", "SESSION_EXPIRED", "DISCONNECTED", "ERROR"}
)
MAX_AUTH_FAILURES_PER_DAY = 3
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_GENERATIONS = 3
ALERTS_CAP = 50
REQUEST_TTL_S = 600.0


def _now_ist() -> datetime:
    return datetime.now(VENUE_TZ)


def phase_for_time(now_ist: datetime) -> str:
    """Phase a timer fire belongs to, by IST clock (late fires included)."""
    minute = now_ist.hour * 60 + now_ist.minute
    for name, hour, minute_of_hour in reversed(PHASE_TIMES_IST):
        if minute >= hour * 60 + minute_of_hour:
            return name
    return "health"


def next_scheduled_iso(now_ist: datetime) -> str:
    """Next daily-startup fire time in IST (ISO string)."""
    minute = now_ist.hour * 60 + now_ist.minute
    for _name, hour, minute_of_hour in PHASE_TIMES_IST:
        if hour * 60 + minute_of_hour > minute:
            return now_ist.replace(
                hour=hour, minute=minute_of_hour, second=0, microsecond=0
            ).isoformat()
    nxt = now_ist + timedelta(days=1)
    hour, minute_of_hour = PHASE_TIMES_IST[0][1], PHASE_TIMES_IST[0][2]
    return nxt.replace(hour=hour, minute=minute_of_hour, second=0, microsecond=0).isoformat()


def account_fingerprint(account_id: str) -> str:
    """Stable non-secret account fingerprint (sha256 prefix) for pinning."""
    return hashlib.sha256(str(account_id or "").encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class DayClassification:
    session_date: str
    kind: str  # TRADING | NON_TRADING | UNVERIFIED | SPECIAL
    reason: str
    market_session: str = "UNKNOWN"
    is_open: bool = False
    window_start_minute: int | None = None
    window_end_minute: int | None = None
    stale_calendar: bool = False


def _parse_hhmm_minute(raw: str) -> int | None:
    parts = str(raw or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def classify_day(now_ist: datetime) -> DayClassification:
    """Exchange-calendar verdict for ``now_ist``'s date (fail-closed).

    Weekends/holidays/excluded sessions are NON_TRADING; a special session
    that is not source-verified is UNVERIFIED (blocked, never guessed); a
    verified special session is SPECIAL with its real window bounds.
    """
    from data import settings as _settings

    day: date = now_ist.date()
    iso = day.isoformat()
    holidays = set(_settings.NSE_HOLIDAYS)
    stale = False
    years = [int(d[:4]) for d in holidays if len(d) >= 4 and d[:4].isdigit()]
    if years and day.year > max(years):
        stale = True

    market_session = "UNKNOWN"
    is_open = False
    with contextlib.suppress(Exception):
        from broker.providers.fyers.live_market_data import get_nse_market_session

        info = get_nse_market_session(now_ist.timestamp())
        market_session = str(info.get("session") or "UNKNOWN")
        is_open = bool(info.get("is_open", False))

    with contextlib.suppress(Exception):
        from data.candle_policy import EXCLUDED_SESSIONS

        if day in EXCLUDED_SESSIONS:
            return DayClassification(
                iso, "NON_TRADING", f"excluded session {iso}", market_session, stale_calendar=stale
            )

    special_status, special_reason = _settings.special_session_status(day)
    if special_status == "UNVERIFIED":
        return DayClassification(
            iso,
            "UNVERIFIED",
            f"special session {iso} unverified: {special_reason}",
            market_session,
            stale_calendar=stale,
        )
    if special_status == "VERIFIED":
        start_min: int | None = None
        end_min: int | None = None
        windows = _settings.resolve_special_session_windows(day)
        if windows:
            start_min = _parse_hhmm_minute(windows[0].start)
            end_min = _parse_hhmm_minute(windows[0].end)
        return DayClassification(
            iso,
            "SPECIAL",
            f"verified special session {iso}",
            market_session,
            is_open,
            start_min,
            end_min,
            stale,
        )
    if iso in holidays:
        return DayClassification(
            iso, "NON_TRADING", f"exchange holiday {iso}", market_session, stale_calendar=stale
        )
    if day.weekday() >= 5:
        return DayClassification(
            iso,
            "NON_TRADING",
            f"weekend {iso} ({day.strftime('%A')})",
            market_session,
            stale_calendar=stale,
        )
    return DayClassification(
        iso,
        "TRADING",
        f"regular trading day {iso}",
        market_session,
        is_open,
        9 * 60 + 15,
        15 * 60 + 30,
        stale,
    )


class AuthPort(Protocol):
    """Broker authentication proof (shared BrokerManager in production)."""

    def ensure(self, request_id: str, session_date: str) -> dict[str, Any]: ...


class LivePort(Protocol):
    """Live engine status/start surface (LiveTradingService in production)."""

    def status(self) -> dict[str, Any]: ...

    def start(self) -> dict[str, Any]: ...


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, default=str))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def telegram_notifier(data_dir: str | Path) -> Callable[[dict[str, Any]], str] | None:
    """External Telegram sender when bot creds exist; ``None`` when not.

    Creds are read from the operator environment first, then the existing
    secure credential store (``vayren:telegram`` seeded by the legacy
    migration). Values are never logged; every failure collapses to the
    literal status ``"failed"``.
    """
    token = os.environ.get("VAYREN_TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("VAYREN_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        with contextlib.suppress(Exception):
            from broker.common.credentials_store import default_store, provider_service

            blob = default_store(data_dir).load(provider_service("telegram")) or {}
            token = (
                token or str(blob.get("TELEGRAM_BOT_TOKEN") or blob.get("bot_token") or "").strip()
            )
            chat_id = (
                chat_id or str(blob.get("TELEGRAM_CHAT_ID") or blob.get("chat_id") or "").strip()
            )
    if not token or not chat_id:
        return None

    def _send(event: dict[str, Any]) -> str:
        import urllib.error
        import urllib.request

        text = (
            f"VAYREN daily startup: {event.get('code', '')} "
            f"[{event.get('session_date', '')}] {event.get('message', '')}"
        )[:1000]
        body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
                return "sent" if 200 <= int(resp.status) < 300 else "failed"
        except Exception:  # noqa: BLE001
            return "failed"

    return _send


class DailyStartupService:
    """Morning state machine for one trading session (see module docstring)."""

    def __init__(
        self,
        data_dir: str | Path,
        auth_port: AuthPort,
        live_port: LivePort,
        *,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        external_notifier: Callable[[dict[str, Any]], str] | None = None,
    ) -> None:
        self._live_dir = Path(data_dir) / "live"
        self._auth = auth_port
        self._live = live_port
        self._now = now_fn or _now_ist
        self._sleep = sleep_fn or time.sleep
        self._external: Callable[[dict[str, Any]], str] | None = external_notifier

    # ── paths ──────────────────────────────────────────────────────────
    @property
    def state_path(self) -> Path:
        return self._live_dir / "daily_startup_state.json"

    @property
    def audit_path(self) -> Path:
        return self._live_dir / "daily_startup_audit.jsonl"

    @property
    def alerts_path(self) -> Path:
        return self._live_dir / "daily_startup_alerts.json"

    @property
    def preference_path(self) -> Path:
        return self._live_dir / "daily_auto_start.json"

    @property
    def request_path(self) -> Path:
        return self._live_dir / "daily_startup.request.json"

    @property
    def result_path(self) -> Path:
        return self._live_dir / "daily_startup.result.json"

    # ── persistent auto-start preference ───────────────────────────────
    def preference_load(self) -> dict[str, Any]:
        """Standing scheduled-start authorization (disabled unless explicit)."""
        try:
            raw = json.loads(self.preference_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"enabled": False}
        return raw if isinstance(raw, dict) else {"enabled": False}

    def preference_set(self, enabled: bool, account_id: str, source: str) -> dict[str, Any]:
        """Enable/disable the standing authorization, pinning the account."""
        now_iso = self._now().isoformat()
        payload: dict[str, Any] = {
            "enabled": bool(enabled),
            "account_hash": account_fingerprint(account_id) if account_id else "",
            "source": source,
            "updated_at_ist": now_iso,
        }
        if enabled:
            payload["enabled_at_ist"] = now_iso
        _atomic_write_json(self.preference_path, payload)
        self._audit(
            {
                "event": "auto_start_preference_set",
                "enabled": bool(enabled),
                "source": source,
                "session_date": self._now().date().isoformat(),
            }
        )
        return payload

    def preference_clear(self, reason: str) -> dict[str, Any]:
        """Revoke the standing authorization (explicit disable/DISARM/setup edit)."""
        payload: dict[str, Any] = {
            "enabled": False,
            "account_hash": "",
            "cleared_reason": reason,
            "cleared_at_ist": self._now().isoformat(),
            "source": "daily_startup_service",
        }
        _atomic_write_json(self.preference_path, payload)
        self._audit(
            {
                "event": "auto_start_preference_cleared",
                "reason": reason,
                "session_date": self._now().date().isoformat(),
            }
        )
        return payload

    def record_manual_stop(self) -> dict[str, Any]:
        """Record today's normal manual STOP (preference untouched).

        The marker lives in today's per-session state only: it bars today's
        remaining scheduled phases (including a 09:15 late-start retry),
        while tomorrow loads a fresh state and the standing preference —
        enabled once by the operator — attempts the 09:00 start again.
        """
        session_date = classify_day(self._now()).session_date
        state = self._load_state(session_date)
        marker = {
            "at_ist": self._now().isoformat(),
            "source": "manual_stop",
            "session_date": session_date,
        }
        state["manual_stop"] = marker
        self._save_state(state)
        self._audit(
            {
                "event": "manual_stop_recorded",
                "session_date": session_date,
                "at_ist": marker["at_ist"],
                "source": "daily_startup_service",
            }
        )
        return marker

    def auto_status(self) -> dict[str, Any]:
        """UI-facing daily auto-start status from preference + today's audit state."""
        pref = self.preference_load()
        enabled = bool(pref.get("enabled", False))
        classification = classify_day(self._now())
        session_date = classification.session_date
        state = self._load_state(session_date)
        phases = dict(state.get("phases") or {})
        start_outcome = str((phases.get("start") or {}).get("outcome") or "")
        verify_outcome = str((phases.get("verify") or {}).get("outcome") or "")
        manual_stop_today = bool(state.get("manual_stop"))
        if not enabled:
            status = "disabled"
        elif start_outcome in ("START_OK", "LATE_START_OK", "ALREADY_RUNNING"):
            status = "started"
        elif (
            start_outcome.startswith("BLOCKED")
            or verify_outcome == "ENGINE_NOT_RUNNING_AT_VERIFY"
            or manual_stop_today
        ):
            status = "blocked"
        else:
            status = "enabled"
        return {
            "state": status,
            "preference_enabled": enabled,
            "manual_stop_today": manual_stop_today,
            "today_start_outcome": start_outcome,
            "session_date": session_date,
        }

    # ── state / audit / alerts ─────────────────────────────────────────
    def record_event(self, event: dict[str, Any]) -> None:
        """Append one audit record (timer-side observations: skip/timeout)."""
        self._audit(dict(event))

    def raise_alert(
        self, code: str, message: str, *, severity: str = "warn", attempt_id: str = ""
    ) -> dict[str, Any]:
        """Durable deduped alert (timer-side failures the gateway never saw)."""
        return self._alert(
            code,
            message,
            session_date=self._now().date().isoformat(),
            attempt_id=attempt_id,
            severity=severity,
        )

    def _load_state(self, session_date: str) -> dict[str, Any]:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            raw = None
        if isinstance(raw, dict) and raw.get("session_date") == session_date:
            return raw
        return {
            "session_date": session_date,
            "state": "SCHEDULED",
            "outcome": "",
            "phases": {},
            "auth_failures": 0,
            "auth_manual_required": False,
            "auth": {},
            "runtime_auth_state": "",
            "updated_at_ist": "",
            "next_scheduled": "",
        }

    def _save_state(self, state: dict[str, Any]) -> None:
        state["updated_at_ist"] = self._now().isoformat()
        state["next_scheduled"] = next_scheduled_iso(self._now())
        _atomic_write_json(self.state_path, state)

    def read_state(self) -> dict[str, Any]:
        return self._load_state(self._now().date().isoformat())

    def _rotate_audit(self) -> None:
        try:
            if self.audit_path.stat().st_size < AUDIT_MAX_BYTES:
                return
        except OSError:
            return
        oldest = self.audit_path.with_suffix(f".jsonl.{AUDIT_GENERATIONS}")
        with contextlib.suppress(OSError):
            oldest.unlink()
        for gen in range(AUDIT_GENERATIONS - 1, 0, -1):
            with contextlib.suppress(OSError):
                self.audit_path.with_suffix(f".jsonl.{gen}").rename(
                    self.audit_path.with_suffix(f".jsonl.{gen + 1}")
                )
        with contextlib.suppress(OSError):
            self.audit_path.rename(self.audit_path.with_suffix(".jsonl.1"))

    def _audit(self, event: dict[str, Any]) -> None:
        record = {"ts_ist": self._now().isoformat(), **event}
        try:
            self._live_dir.mkdir(parents=True, exist_ok=True)
            self._rotate_audit()
            with open(self.audit_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, default=str) + "\n")
        except OSError as exc:  # noqa: BLE001
            logger.warning("daily startup audit write failed: %s", exc)

    def _alert(
        self,
        code: str,
        message: str,
        *,
        session_date: str,
        attempt_id: str = "",
        severity: str = "warn",
    ) -> dict[str, Any]:
        """Durable deduped alert + optional external notification."""
        alert: dict[str, Any] = {
            "code": code,
            "severity": severity,
            "session_date": session_date,
            "ts_ist": self._now().isoformat(),
            "attempt_id": attempt_id,
            "message": message[:500],
        }
        existing: list[dict[str, Any]] = []
        try:
            raw = json.loads(self.alerts_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("alerts"), list):
                existing = [a for a in raw["alerts"] if isinstance(a, dict)]
        except Exception:  # noqa: BLE001
            existing = []
        duplicate = any(
            a.get("code") == code and a.get("session_date") == session_date for a in existing
        )
        alert["duplicate"] = duplicate
        notify_status = "skipped"
        if not duplicate:
            existing.append({k: v for k, v in alert.items() if k != "duplicate"})
            _atomic_write_json(self.alerts_path, {"alerts": existing[-ALERTS_CAP:]})
            if self._external is not None:
                with contextlib.suppress(Exception):
                    notify_status = str(self._external(alert) or "failed")
            else:
                notify_status = "skipped_not_configured"
        alert["notify"] = notify_status
        return alert

    # ── auth step ──────────────────────────────────────────────────────
    def _ensure_auth(
        self, state: dict[str, Any], attempt_id: str, *, force: bool = False
    ) -> dict[str, Any]:
        """Return today's auth verdict, renewing through the port if needed."""
        cached = dict(state.get("auth") or {})
        if cached.get("ok") and not force and not state.get("auth_manual_required"):
            live_now = self._live.status()
            auth_state = str(live_now.get("auth_state") or "")
            if auth_state not in AUTH_EXPIRED_STATES:
                return {**cached, "reused": True}
            cached = {}
        if state.get("auth_manual_required"):
            return {
                "ok": False,
                "kind": "AUTH_REQUIRED",
                "reason": "manual authentication required (retries stopped)",
            }
        if int(state.get("auth_failures") or 0) >= MAX_AUTH_FAILURES_PER_DAY:
            return {
                "ok": False,
                "kind": "RETRY_LIMIT",
                "reason": "daily authentication retry limit reached",
            }
        session_date = str(state.get("session_date") or "")
        result = self._auth.ensure(f"daily:{session_date}:{attempt_id}", session_date)
        result = dict(result or {})
        if result.get("ok"):
            state["auth"] = result
            state["auth_manual_required"] = False
            if not cached.get("ok"):
                self._alert(
                    "AUTH_SUCCESS",
                    "FYERS authentication verified/renewed",
                    session_date=session_date,
                    attempt_id=attempt_id,
                    severity="info",
                )
            return result
        kind = str(result.get("kind") or "AUTH_FAILED")
        state["auth"] = {"ok": False, "kind": kind, "reason": str(result.get("reason") or "")}
        if kind in MANUAL_AUTH_KINDS:
            state["auth_manual_required"] = True
            link = str(result.get("login_url") or "").strip()
            message = "manual FYERS authentication required"
            if link:
                message += f" — login: {link}"
            self._alert(
                "AUTH_REQUIRED",
                message,
                session_date=session_date,
                attempt_id=attempt_id,
                severity="critical",
            )
        else:
            state["auth_failures"] = int(state.get("auth_failures") or 0) + 1
            self._alert(
                "BROKER_DISCONNECTED",
                f"broker authentication failed ({kind}): {result.get('reason', '')}",
                session_date=session_date,
                attempt_id=attempt_id,
                severity="warn",
            )
        return result

    # ── precheck ───────────────────────────────────────────────────────
    def _precheck(
        self, state: dict[str, Any], host: Mapping[str, Any], classification: DayClassification
    ) -> dict[str, Any]:
        live = self._live.status()
        pref = self.preference_load()
        blockers = [
            str(b)
            for b in (live.get("blockers") or ())
            if "confirmation required" not in str(b).lower()
        ]
        recon = [b for b in blockers if "reconcil" in b.lower()]
        hard = [b for b in blockers if b not in recon]
        # Today's recorded manual STOP bars today's remaining phases; the
        # legacy cleared_reason check keeps pre-fix preference files
        # fail-closed until the operator explicitly re-enables auto-start.
        manual_stop = (
            bool(state.get("manual_stop")) or str(pref.get("cleared_reason") or "") == "manual_stop"
        )
        halted = str(live.get("desired_status") or "").upper() == "HALTED"
        account_ok = True
        pref_hash = str(pref.get("account_hash") or "")
        auth = dict(state.get("auth") or {})
        if pref.get("enabled"):
            if not pref_hash:
                account_ok = False
            elif auth.get("account_id"):
                account_ok = account_fingerprint(str(auth["account_id"])) == pref_hash
        clock_ok = str(host.get("clock_synchronized") or "unknown") != "no"
        funds = auth.get("funds_available")
        checks: dict[str, Any] = {
            "engine_status": str(live.get("status") or ""),
            "desired_status": str(live.get("desired_status") or ""),
            "recovery_pending": bool(live.get("recovery_pending", False)),
            "manual_stop": manual_stop,
            "halted": halted,
            "account_match": account_ok,
            "clock_ok": clock_ok,
            "funds_present": funds is not None and float(funds) > 0 if funds is not None else None,
            "positions_open": auth.get("positions_open"),
            "orders_open": auth.get("orders_open"),
            "recon_blockers": recon,
            "blockers": hard,
            "preference_enabled": bool(pref.get("enabled", False)),
            "market_session": classification.market_session,
            "is_open": classification.is_open,
            "calendar_stale": classification.stale_calendar,
        }
        return checks

    def _start_block_reason(self, checks: dict[str, Any]) -> str:
        if checks.get("manual_stop"):
            return "BLOCKED_MANUAL_STOP"
        if checks.get("halted"):
            return "BLOCKED_HALTED"
        if not checks.get("account_match"):
            return "BLOCKED_ACCOUNT_MISMATCH"
        if not checks.get("clock_ok"):
            return "BLOCKED_CLOCK_UNSYNCED"
        if checks.get("blockers"):
            return "BLOCKED_PRECHECK"
        return ""

    # ── phase runner ───────────────────────────────────────────────────
    def run_phase(
        self,
        phase: str,
        attempt_id: str = "",
        *,
        force: bool = False,
        host: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        phase = phase if phase in PHASES else phase_for_time(self._now())
        attempt_id = attempt_id or uuid.uuid4().hex[:12]
        now = self._now()
        classification = classify_day(now)
        session_date = classification.session_date
        host = dict(host or {})
        result: dict[str, Any] = {
            "phase": phase,
            "attempt_id": attempt_id,
            "session_date": session_date,
            "state": "SCHEDULED",
            "outcome": "",
            "reason": classification.reason,
            "checks": {},
        }
        if classification.kind == "NON_TRADING":
            result["outcome"] = "SKIPPED_NON_TRADING_DAY"
            self._audit({**result, "event": "phase", "source": "daily_startup_service"})
            return result
        if classification.kind == "UNVERIFIED":
            result.update(state="BLOCKED", outcome="BLOCKED_CALENDAR_UNVERIFIED")
            self._alert(
                "CALENDAR_UNVERIFIED",
                classification.reason,
                session_date=session_date,
                attempt_id=attempt_id,
                severity="warn",
            )
            self._audit({**result, "event": "phase", "source": "daily_startup_service"})
            return result

        state = self._load_state(session_date)
        phases_done: dict[str, Any] = dict(state.get("phases") or {})
        if phase in phases_done and not force:
            cached = dict(phases_done[phase])
            cached["outcome"] = "DUPLICATE_IGNORED"
            cached["attempt_id"] = attempt_id
            self._audit(
                {
                    "event": "phase_duplicate_ignored",
                    "phase": phase,
                    "attempt_id": attempt_id,
                    "session_date": session_date,
                    "original_outcome": phases_done[phase].get("outcome", ""),
                }
            )
            return cached

        special_later = (
            classification.kind == "SPECIAL"
            and classification.window_start_minute is not None
            and (now.hour * 60 + now.minute) < classification.window_start_minute - 30
        )

        def finish(res: dict[str, Any]) -> dict[str, Any]:
            state["state"] = res["state"]
            state["outcome"] = res["outcome"]
            phases_done[res["phase"]] = {
                "attempt_id": attempt_id,
                "outcome": res["outcome"],
                "state": res["state"],
                "at_ist": self._now().isoformat(),
            }
            state["phases"] = phases_done
            res["checks"] = res.get("checks") or {}
            res["next_scheduled"] = next_scheduled_iso(self._now())
            self._save_state(state)
            self._audit(
                {
                    "event": "phase",
                    "phase": res["phase"],
                    "attempt_id": attempt_id,
                    "session_date": session_date,
                    "state": res["state"],
                    "outcome": res["outcome"],
                    "reason": res.get("reason", ""),
                    "auth_status": str((state.get("auth") or {}).get("kind", "")),
                    "readiness": {
                        k: res["checks"].get(k)
                        for k in ("account_match", "clock_ok", "funds_present", "manual_stop")
                    },
                    "engine_status": str(res["checks"].get("engine_status", "")),
                    "next_scheduled": res["next_scheduled"],
                    "source": "daily_startup_service",
                }
            )
            return res

        if phase == "health":
            # One bulk FYERS symbol-master refresh (conditional download) so
            # the day starts with verified tick sizes. Non-blocking: a failed
            # refresh keeps the last verified cache and only the affected
            # symbols' new entries fail closed later.
            tick_report: dict[str, Any] = {}
            try:
                from app.services.tick_master_service import refresh_tick_master

                tick_report = refresh_tick_master(self._live_dir.parent)
            except Exception as exc:  # noqa: BLE001 - startup must not die here
                tick_report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            checks = {
                "host": host,
                "live_dir_writable": self._live_dir.is_dir() or self._probe_writable(),
                "calendar": classification.kind,
                "calendar_stale": classification.stale_calendar,
                "tick_master": {
                    "ok": bool(tick_report.get("ok")),
                    "instruments": int(tick_report.get("instruments") or 0),
                    "source_last_update": str(tick_report.get("source_last_update") or ""),
                    "error": str(tick_report.get("error") or "")[:200],
                },
            }
            result.update(
                state="SCHEDULED",
                outcome="HEALTH_OK" if checks["live_dir_writable"] else "BLOCKED_HEALTH",
                checks=checks,
            )
            if classification.stale_calendar:
                self._alert(
                    "CALENDAR_STALE",
                    "exchange calendar tables end in 2026 — extend before 2027",
                    session_date=session_date,
                    attempt_id=attempt_id,
                )
            return finish(result)

        # auth / precheck / start / verify all prove the broker session first
        state["state"] = "AUTH_CHECKING"
        auth = self._ensure_auth(state, attempt_id)
        if not auth.get("ok"):
            kind = str(auth.get("kind") or "AUTH_FAILED")
            if kind in MANUAL_AUTH_KINDS:
                result.update(
                    state="AUTH_REQUIRED",
                    outcome="BLOCKED_AUTH_REQUIRED",
                    reason=str(auth.get("reason") or kind),
                )
            else:
                result.update(
                    state="BLOCKED",
                    outcome=f"BLOCKED_{kind}",
                    reason=str(auth.get("reason") or kind),
                )
            return finish(result)

        if phase == "auth":
            result.update(
                state="DEGRADED" if auth.get("degraded") else "AUTHENTICATED",
                outcome="AUTH_OK_RENEWED" if not auth.get("reused") else "AUTH_OK_REUSED",
                checks={"auth": auth},
            )
            return finish(result)

        state["state"] = "PRECHECK_RUNNING"
        checks = self._precheck(state, host, classification)
        result["checks"] = checks
        if phase == "precheck":
            block = self._start_block_reason(checks)
            if special_later:
                result.update(state="SCHEDULED", outcome="SPECIAL_SESSION_LATER")
            elif block:
                result.update(
                    state="STOPPED" if block == "BLOCKED_MANUAL_STOP" else "BLOCKED",
                    outcome=block,
                    reason="; ".join(checks.get("blockers") or [])[:300] or block,
                )
                if block == "BLOCKED_MANUAL_STOP":
                    self._alert(
                        "MANUAL_STOP_RESPECTED",
                        "scheduled start skipped — explicit manual STOP is preserved",
                        session_date=session_date,
                        attempt_id=attempt_id,
                    )
            elif checks.get("engine_status") in ("RUNNING", "STARTING"):
                result.update(state="READY", outcome="ENGINE_ALREADY_RUNNING")
            else:
                result.update(state="READY", outcome="READY")
            return finish(result)

        if phase == "start":
            return finish(
                self._do_start(result, state, checks, classification, attempt_id, special_later)
            )

        # verify
        return finish(
            self._do_verify(result, state, checks, classification, attempt_id, special_later)
        )

    def _probe_writable(self) -> bool:
        try:
            self._live_dir.mkdir(parents=True, exist_ok=True)
            probe = self._live_dir / ".daily_startup_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return True
        except OSError:
            return False

    def _do_start(
        self,
        result: dict[str, Any],
        state: dict[str, Any],
        checks: dict[str, Any],
        classification: DayClassification,
        attempt_id: str,
        special_later: bool,
    ) -> dict[str, Any]:
        session_date = classification.session_date
        if special_later:
            result.update(state="SCHEDULED", outcome="SPECIAL_SESSION_LATER")
            return result
        if checks.get("engine_status") in ("RUNNING", "STARTING"):
            live_open = classification.is_open
            result.update(
                state="RUNNING" if live_open else "WAITING_FOR_MARKET",
                outcome="ALREADY_RUNNING",
            )
            return result
        block = self._start_block_reason(checks)
        if block:
            result.update(
                state="STOPPED" if block == "BLOCKED_MANUAL_STOP" else "BLOCKED",
                outcome=block,
                reason="; ".join(checks.get("blockers") or [])[:300] or block,
            )
            if block == "BLOCKED_MANUAL_STOP":
                self._alert(
                    "MANUAL_STOP_RESPECTED",
                    "scheduled start skipped — explicit manual STOP is preserved",
                    session_date=session_date,
                    attempt_id=attempt_id,
                )
            else:
                self._alert(
                    "START_BLOCKED",
                    f"scheduled LIVE start blocked: {result['reason']}",
                    session_date=session_date,
                    attempt_id=attempt_id,
                )
            return result
        if not checks.get("preference_enabled"):
            result.update(
                state="BLOCKED",
                outcome="BLOCKED_AUTO_START_DISABLED",
                reason="persistent auto-start preference is not enabled",
            )
            self._alert(
                "START_BLOCKED",
                "scheduled LIVE start blocked: auto-start preference disabled",
                session_date=session_date,
                attempt_id=attempt_id,
            )
            return result
        was_recovery = bool(checks.get("recovery_pending"))
        started = self._live.start()
        if started.get("ok"):
            result.update(
                state="RUNNING" if classification.is_open else "WAITING_FOR_MARKET",
                outcome="START_OK",
            )
            self._alert(
                "START_SUCCESS",
                "LIVE engine started by daily startup",
                session_date=session_date,
                attempt_id=attempt_id,
                severity="info",
            )
            if was_recovery:
                self._alert(
                    "RECOVERY_SUCCESS",
                    "engine resumed after restart recovery with gates green",
                    session_date=session_date,
                    attempt_id=attempt_id,
                    severity="info",
                )
            return result
        reasons = "; ".join(str(r) for r in (started.get("reasons") or ()))[:300]
        lowered = reasons.lower()
        result["reason"] = reasons or "start refused"
        if "reconcil" in lowered:
            result.update(state="BLOCKED", outcome="BLOCKED_RECONCILIATION")
            self._alert(
                "START_BLOCKED",
                f"scheduled LIVE start blocked by reconciliation: {reasons}",
                session_date=session_date,
                attempt_id=attempt_id,
                severity="critical",
            )
        elif "stream" in lowered or "socket" in lowered or "websocket" in lowered:
            result.update(state="WAITING_FOR_MARKET", outcome="START_DEFERRED_ORDER_STREAM")
        elif any(tok in lowered for tok in ("login", "token", "auth", "session")):
            state["auth"] = {}
            result.update(state="BLOCKED", outcome="BLOCKED_AUTH_AT_START")
            self._alert(
                "START_BLOCKED",
                f"scheduled LIVE start blocked by broker session: {reasons}",
                session_date=session_date,
                attempt_id=attempt_id,
                severity="critical",
            )
        else:
            result.update(state="BLOCKED", outcome="BLOCKED_START_REFUSED")
            self._alert(
                "START_BLOCKED",
                f"scheduled LIVE start refused: {reasons}",
                session_date=session_date,
                attempt_id=attempt_id,
            )
        return result

    def _do_verify(
        self,
        result: dict[str, Any],
        state: dict[str, Any],
        checks: dict[str, Any],
        classification: DayClassification,
        attempt_id: str,
        special_later: bool,
    ) -> dict[str, Any]:
        session_date = classification.session_date
        live = self._live.status()
        checks = {**checks, **{k: live.get(k) for k in ("status", "desired_status")}}
        checks["engine_status"] = str(live.get("status") or checks.get("engine_status") or "")
        result["checks"] = checks
        auth_state = str(live.get("auth_state") or "")
        if str(live.get("status") or "") == "RUNNING" and auth_state in AUTH_EXPIRED_STATES:
            state["auth"] = {}
            result.update(state="DEGRADED", outcome="RUNTIME_AUTH_EXPIRED")
            self._alert(
                "AUTH_EXPIRED_RUNTIME",
                "broker authentication expired while engine running — "
                "protective orders preserved, new entries blocked by readiness",
                session_date=session_date,
                attempt_id=attempt_id,
                severity="critical",
            )
            return result
        if str(live.get("status") or "") in ("RUNNING", "STARTING"):
            if not classification.is_open:
                result.update(state="WAITING_FOR_MARKET", outcome="RUNNING_WAITING_FOR_MARKET")
                return result
            strategy_dim = str(live.get("strategy_state") or "")
            md_dim = str(live.get("market_data_state") or "")
            grace_end = (classification.window_start_minute or 9 * 60 + 15) + 10
            now_minute = self._now().hour * 60 + self._now().minute
            if strategy_dim == "WAITING_FOR_MARKET" or md_dim in ("DISCONNECTED", "STALE"):
                if now_minute < grace_end:
                    result.update(state="WAITING_FOR_MARKET", outcome="VERIFY_PENDING_FEED_GRACE")
                else:
                    result.update(state="DEGRADED", outcome="MARKET_FEED_NOT_READY")
                    self._alert(
                        "MARKET_FEED_NOT_READY",
                        "market open but feed not live after grace window",
                        session_date=session_date,
                        attempt_id=attempt_id,
                        severity="warn",
                    )
                return result
            result.update(state="RUNNING", outcome="VERIFY_RUNNING")
            return result
        # Engine not running at verify: one late pipeline attempt, bounded by
        # the session end. Signals are never replayed by this service — the
        # engine's own recovery decides what is still actionable.
        end_minute = classification.window_end_minute or (15 * 60 + 30)
        now_minute = self._now().hour * 60 + self._now().minute
        if (
            not special_later
            and checks.get("preference_enabled")
            and now_minute < end_minute - 15
            and not self._start_block_reason(checks)
        ):
            started = self._do_start(
                {**result, "checks": checks},
                state,
                checks,
                classification,
                attempt_id,
                special_later,
            )
            started["outcome"] = f"LATE_{started['outcome']}"
            started["checks"] = checks
            return started
        result.update(
            state="BLOCKED",
            outcome="ENGINE_NOT_RUNNING_AT_VERIFY",
            reason="engine not running at verify and late start not permitted",
        )
        if checks.get("preference_enabled"):
            self._alert(
                "START_BLOCKED",
                "engine not running at 09:15 verify — check daily startup audit",
                session_date=session_date,
                attempt_id=attempt_id,
            )
        return result

    # ── runtime auth watch (poll-tick, cheap) ──────────────────────────
    def watch_runtime(self, light: Mapping[str, Any]) -> dict[str, Any] | None:
        """Alert once when auth expires under a RUNNING engine; never touches it."""
        now = self._now()
        session_date = now.date().isoformat()
        state = self._load_state(session_date)
        engine = str(light.get("engine_status") or "")
        auth_state = str(light.get("auth_state") or "")
        previous = str(state.get("runtime_auth_state") or "")
        if engine == "RUNNING" and auth_state in AUTH_EXPIRED_STATES:
            if previous in AUTH_EXPIRED_STATES:
                return None
            state["runtime_auth_state"] = auth_state
            self._save_state(state)
            alert = self._alert(
                "AUTH_EXPIRED_RUNTIME",
                "broker authentication expired while engine running — "
                "protective orders preserved, new entries blocked by readiness",
                session_date=session_date,
                severity="critical",
            )
            self._audit(
                {
                    "event": "runtime_auth_expired",
                    "session_date": session_date,
                    "engine_status": engine,
                    "auth_status": auth_state,
                    "source": "daily_startup_watch",
                }
            )
            return alert
        if previous in AUTH_EXPIRED_STATES and auth_state not in AUTH_EXPIRED_STATES and auth_state:
            state["runtime_auth_state"] = auth_state
            state["auth"] = {}
            self._save_state(state)
            return self._alert(
                "AUTH_RECOVERED",
                "broker authentication recovered during runtime",
                session_date=session_date,
                severity="info",
            )
        if auth_state and auth_state != previous:
            state["runtime_auth_state"] = auth_state
            self._save_state(state)
        return None

    # ── request/result file protocol (timer CLI <-> gateway) ───────────
    def consume_request(self) -> dict[str, Any] | None:
        """Atomically claim the pending timer request, if any."""
        if not self.request_path.is_file():
            return None
        claim = self.request_path.with_suffix(f".json.claim{os.getpid()}")
        try:
            os.replace(self.request_path, claim)
        except OSError:
            return None
        try:
            raw = json.loads(claim.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            raw = None
        with contextlib.suppress(OSError):
            claim.unlink()
        return raw if isinstance(raw, dict) else None

    def write_result(self, result: Mapping[str, Any]) -> None:
        _atomic_write_json(self.result_path, dict(result))

    def run_request(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Execute one claimed timer request and publish its result."""
        attempt_id = str(request.get("attempt_id") or uuid.uuid4().hex[:12])
        kind = str(request.get("kind") or "phase")
        if kind == "set_preference":
            account_id = str(request.get("account_id") or "")
            if not account_id:
                live = self._live.status()
                account_id = str(live.get("account_id") or "")
            payload = self.preference_set(
                bool(request.get("enabled", False)),
                account_id,
                source=str(request.get("source") or "timer_cli"),
            )
            result = {
                "kind": kind,
                "attempt_id": attempt_id,
                "ok": bool(payload.get("enabled")) == bool(request.get("enabled", False)),
                "preference": payload,
                "session_date": self._now().date().isoformat(),
            }
            self.write_result(result)
            return result
        requested_at = str(request.get("requested_at_ist") or "")
        result = self.run_phase(
            str(request.get("phase") or "auto"),
            attempt_id,
            force=bool(request.get("force", False)),
            host=dict(request.get("host") or {}),
        )
        result["requested_at_ist"] = requested_at
        self.write_result(result)
        return result


def write_request(data_dir: str | Path, payload: Mapping[str, Any]) -> Path:
    """Publish one timer request for the gateway to claim (atomic)."""
    path = Path(data_dir) / "live" / "daily_startup.request.json"
    _atomic_write_json(path, dict(payload))
    return path


def read_result(
    data_dir: str | Path,
    attempt_id: str,
    timeout_s: float,
    *,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> dict[str, Any] | None:
    """Poll the result file for ``attempt_id`` until timeout (bounded)."""
    sleep = sleep_fn or time.sleep
    monotonic = monotonic_fn or time.monotonic
    path = Path(data_dir) / "live" / "daily_startup.result.json"
    deadline = monotonic() + max(0.0, timeout_s)
    delay = 0.5
    while True:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and str(raw.get("attempt_id") or "") == attempt_id:
                return raw
        except Exception:  # noqa: BLE001
            raw = None
        if monotonic() >= deadline:
            return None
        sleep(delay)
        delay = min(delay * 1.5, 5.0)


__all__ = [
    "ALERTS_CAP",
    "AUTH_EXPIRED_STATES",
    "MANUAL_AUTH_KINDS",
    "PHASE_TIMES_IST",
    "PHASES",
    "REQUEST_TTL_S",
    "STATES",
    "VENUE_TZ",
    "AuthPort",
    "DailyStartupService",
    "DayClassification",
    "LivePort",
    "account_fingerprint",
    "classify_day",
    "next_scheduled_iso",
    "phase_for_time",
    "read_result",
    "telegram_notifier",
    "write_request",
]
