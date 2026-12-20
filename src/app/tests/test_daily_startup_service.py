"""Daily-startup state machine: isolated fakes, no broker, no real orders.

Covers the morning matrix — valid/expired/manual authentication, weekend,
holiday and special sessions, pre-market start, market-open verify,
duplicate invocation, manual STOP, delayed/late authentication, runtime
token expiry, and recovery without a second start. The live port is a
scripted fake: ``start`` is counted, never performed.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.lifecycle.daily_startup import TimerAlreadyRunningError, TimerPidLock
from app.services.daily_startup_service import (
    VENUE_TZ,
    DailyStartupService,
    account_fingerprint,
    classify_day,
    next_scheduled_iso,
    phase_for_time,
    read_result,
    write_request,
)


def _ist(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=VENUE_TZ)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _FakeAuth:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self._results = list(results)
        self.calls = 0

    def ensure(self, request_id: str, session_date: str) -> dict[str, Any]:
        del request_id, session_date
        self.calls += 1
        if self._results:
            return dict(self._results.pop(0))
        return {"ok": False, "kind": "AUTH_TIMEOUT", "reason": "script exhausted"}


class _FakeLive:
    def __init__(
        self, status: dict[str, Any] | None = None, start: dict[str, Any] | None = None
    ) -> None:
        self.current: dict[str, Any] = {
            "status": "STOPPED",
            "desired_status": "STOPPED",
            "blockers": (),
            "recovery_pending": False,
            "auth_state": "CONNECTED",
            "strategy_state": "LOADED",
            "market_data_state": "DISCONNECTED",
            "account_id": "ACC1",
        }
        if status:
            self.current.update(status)
        self.start_result: dict[str, Any] = start or {"ok": True, "reasons": ()}
        self.start_calls = 0
        self.status_calls = 0

    def status(self) -> dict[str, Any]:
        self.status_calls += 1
        return dict(self.current)

    def start(self) -> dict[str, Any]:
        self.start_calls += 1
        return dict(self.start_result)


def _auth_ok(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": True,
        "kind": "OK",
        "reused": True,
        "account_id": "ACC1",
        "funds_available": 250_000.0,
        "positions_open": 0,
        "orders_open": 0,
    }
    base.update(over)
    return base


def _service(
    tmp_path: Path,
    *,
    auth_results: list[dict[str, Any]] | None = None,
    live_status: dict[str, Any] | None = None,
    start: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[DailyStartupService, _FakeAuth, _FakeLive, _Clock]:
    clock = _Clock(now or _ist(2026, 12, 10, 8, 50))
    auth = _FakeAuth(auth_results if auth_results is not None else [_auth_ok()])
    live = _FakeLive(live_status, start)
    service = DailyStartupService(tmp_path, auth, live, now_fn=clock, sleep_fn=lambda _s: None)
    return service, auth, live, clock


def _alert_codes(service: DailyStartupService) -> list[str]:
    raw = json.loads(service.alerts_path.read_text(encoding="utf-8"))
    return [str(a.get("code") or "") for a in raw.get("alerts", [])]


# ── calendar ───────────────────────────────────────────────────────────


def test_classify_weekend_holiday_special() -> None:
    assert classify_day(_ist(2026, 12, 12, 9, 0)).kind == "NON_TRADING"  # Saturday
    assert classify_day(_ist(2026, 12, 25, 9, 0)).kind == "NON_TRADING"  # Christmas holiday
    special = classify_day(_ist(2026, 11, 8, 9, 0))  # Sunday Muhurat, verified
    assert special.kind == "SPECIAL"
    assert special.window_start_minute == 14 * 60 + 20
    assert classify_day(_ist(2024, 11, 1, 9, 0)).kind == "SPECIAL"  # CMTR64628 verified
    assert classify_day(_ist(2026, 12, 10, 9, 20)).is_open is True
    assert classify_day(_ist(2026, 12, 10, 9, 0)).is_open is False  # pre-open


def test_phase_for_time_and_next_scheduled() -> None:
    assert phase_for_time(_ist(2026, 12, 10, 8, 45)) == "health"
    assert phase_for_time(_ist(2026, 12, 10, 8, 49)) == "health"
    assert phase_for_time(_ist(2026, 12, 10, 8, 50)) == "auth"
    assert phase_for_time(_ist(2026, 12, 10, 9, 14)) == "start"
    assert phase_for_time(_ist(2026, 12, 10, 10, 5)) == "verify"  # late fire resumes state machine
    nxt = next_scheduled_iso(_ist(2026, 12, 10, 9, 15))
    assert nxt.startswith("2026-12-11T08:45")


# ── authentication outcomes ────────────────────────────────────────────


def test_valid_token_reused_start_needs_preference(tmp_path: Path) -> None:
    service, auth, live, _clock = _service(tmp_path)
    done = service.run_phase("auth", "a1")
    assert done["state"] == "AUTHENTICATED"
    assert done["outcome"] == "AUTH_OK_REUSED"
    assert auth.calls == 1
    # Same morning, cached proof reused (no second broker call).
    blocked = service.run_phase("start", "a2")
    assert blocked["outcome"] == "BLOCKED_AUTO_START_DISABLED"
    assert auth.calls == 1
    assert live.start_calls == 0


def test_expired_token_renews_then_starts_when_enabled(tmp_path: Path) -> None:
    service, auth, live, _clock = _service(
        tmp_path,
        auth_results=[_auth_ok(reused=False)],
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("start", "a1")
    assert done["outcome"] == "START_OK"
    assert done["state"] == "WAITING_FOR_MARKET"  # 09:00, market not open yet
    assert live.start_calls == 1
    assert auth.calls == 1


def test_manual_auth_required_stops_retries_and_alerts_link(tmp_path: Path) -> None:
    service, auth, live, _clock = _service(
        tmp_path,
        auth_results=[
            {
                "ok": False,
                "kind": "AUTH_REQUIRED",
                "reason": "2FA challenge",
                "login_url": "https://www.fyers.in/api/v3/generate-authcode?client_id=X",
            }
        ],
    )
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("auth", "a1")
    assert done["state"] == "AUTH_REQUIRED"
    assert done["outcome"] == "BLOCKED_AUTH_REQUIRED"
    alerts = json.loads(service.alerts_path.read_text(encoding="utf-8"))["alerts"]
    required = [a for a in alerts if a["code"] == "AUTH_REQUIRED"]
    assert required and "generate-authcode" in required[0]["message"]
    again = service.run_phase("start", "a2")
    assert again["outcome"] == "BLOCKED_AUTH_REQUIRED"
    assert auth.calls == 1  # no automatic retry after a manual-required verdict
    assert live.start_calls == 0


def test_transient_auth_failures_are_bounded_per_day(tmp_path: Path) -> None:
    service, auth, _live, _clock = _service(
        tmp_path,
        auth_results=[
            {"ok": False, "kind": "RATE_LIMITED", "reason": "429"},
            {"ok": False, "kind": "RATE_LIMITED", "reason": "429"},
            {"ok": False, "kind": "RATE_LIMITED", "reason": "429"},
        ],
    )
    assert service.run_phase("auth", "a1")["outcome"] == "BLOCKED_RATE_LIMITED"
    assert service.run_phase("precheck", "a2")["outcome"] == "BLOCKED_RATE_LIMITED"
    assert service.run_phase("start", "a3")["outcome"] == "BLOCKED_RATE_LIMITED"
    limited = service.run_phase("verify", "a4")
    assert limited["outcome"] == "BLOCKED_RETRY_LIMIT"
    assert auth.calls == 3


# ── calendar skips burn no authentication ──────────────────────────────


def test_weekend_and_holiday_skip_without_auth(tmp_path: Path) -> None:
    for stamp in (_ist(2026, 12, 12, 9, 0), _ist(2026, 12, 25, 9, 0)):
        service, auth, live, _clock = _service(tmp_path / stamp.date().isoformat(), now=stamp)
        done = service.run_phase("start", "a1")
        assert done["outcome"] == "SKIPPED_NON_TRADING_DAY"
        assert auth.calls == 0
        assert live.start_calls == 0


def test_unverified_special_session_fails_closed(tmp_path: Path, monkeypatch: Any) -> None:
    from data import settings as _settings

    patched = {
        **_settings.NSE_SPECIAL_SESSIONS,
        "2027-10-29": ({"start": "18:00", "end": "19:00", "name": "Unverified Muhurat"},),
    }
    monkeypatch.setattr(_settings, "NSE_SPECIAL_SESSIONS", patched)
    service, auth, _live, _clock = _service(tmp_path, now=_ist(2027, 10, 29, 9, 0))
    done = service.run_phase("auth", "a1")
    assert done["outcome"] == "BLOCKED_CALENDAR_UNVERIFIED"
    assert auth.calls == 0


def test_verified_evening_special_session_not_started_in_morning(tmp_path: Path) -> None:
    service, _auth, live, _clock = _service(tmp_path, now=_ist(2026, 11, 8, 9, 0))
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("start", "a1")
    assert done["outcome"] == "SPECIAL_SESSION_LATER"
    assert live.start_calls == 0


# ── start gates ────────────────────────────────────────────────────────


def test_manual_stop_is_never_overridden(tmp_path: Path) -> None:
    service, _auth, live, _clock = _service(
        tmp_path,
        live_status={"status": "STOPPED", "desired_status": "STOPPED"},
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    service.preference_clear("manual_stop")
    done = service.run_phase("start", "a1")
    assert done["state"] == "STOPPED"
    assert done["outcome"] == "BLOCKED_MANUAL_STOP"
    assert live.start_calls == 0
    assert "MANUAL_STOP_RESPECTED" in _alert_codes(service)


def test_yesterdays_evening_stop_keeps_tomorrow_scheduled_start(tmp_path: Path) -> None:
    # Regression (2026-12-11 audit): preference enabled on Dec 10, a normal
    # manual STOP that same evening, then next morning's 09:00 scheduled
    # start must still attempt — the STOP is same-day only.
    service, _auth, live, clock = _service(tmp_path, now=_ist(2026, 12, 10, 20, 50))
    service.preference_set(True, "ACC1", source="timer_cli")
    service.record_manual_stop()
    assert service.preference_load()["enabled"] is True
    clock.now = _ist(2026, 12, 11, 9, 0)
    done = service.run_phase("start", "next-day")
    assert done["outcome"] == "START_OK"
    assert live.start_calls == 1
    status = service.auto_status()
    assert status["state"] == "started"
    assert status["preference_enabled"] is True
    assert status["manual_stop_today"] is False


def test_explicit_disable_blocks_future_scheduled_starts(tmp_path: Path) -> None:
    # The deliberate "turn auto-start off" path (headless operator_disabled
    # clear) revokes every future scheduled start until re-enabled.
    service, _auth, live, clock = _service(tmp_path, now=_ist(2026, 12, 10, 20, 50))
    service.preference_set(True, "ACC1", source="test")
    service.preference_clear("operator_disabled")
    assert service.auto_status()["state"] == "disabled"
    clock.now = _ist(2026, 12, 11, 9, 0)
    done = service.run_phase("start", "next-day")
    assert done["outcome"] == "BLOCKED_AUTO_START_DISABLED"
    assert live.start_calls == 0


def test_today_stop_blocks_start_and_late_retry(tmp_path: Path) -> None:
    # STOP recorded today (before 09:00) bars today's scheduled start.
    early, _auth, live, clock = _service(tmp_path / "early", now=_ist(2026, 12, 11, 8, 0))
    early.preference_set(True, "ACC1", source="test")
    early.record_manual_stop()
    clock.now = _ist(2026, 12, 11, 9, 0)
    blocked = early.run_phase("start", "today-stop")
    assert blocked["outcome"] == "BLOCKED_MANUAL_STOP"
    assert live.start_calls == 0
    assert early.auto_status()["state"] == "blocked"
    # STOP recorded today after a successful start bars the 09:15 late retry.
    service, _auth2, live2, clock2 = _service(tmp_path / "late", now=_ist(2026, 12, 11, 9, 0))
    service.preference_set(True, "ACC1", source="test")
    assert service.run_phase("start", "first-start")["outcome"] == "START_OK"
    assert live2.start_calls == 1
    service.record_manual_stop()
    clock2.now = _ist(2026, 12, 11, 9, 15)
    verify = service.run_phase("verify", "late-retry")
    assert verify["outcome"] == "ENGINE_NOT_RUNNING_AT_VERIFY"
    assert live2.start_calls == 1  # the STOP was respected; no second start


def test_auto_status_disabled_by_default_then_enabled(tmp_path: Path) -> None:
    service, _auth, _live, _clock = _service(tmp_path, now=_ist(2026, 12, 11, 8, 45))
    assert service.auto_status()["state"] == "disabled"
    service.preference_set(True, "ACC1", source="test")
    status = service.auto_status()
    assert status["state"] == "enabled"
    assert status["preference_enabled"] is True


def test_account_mismatch_blocks_start(tmp_path: Path) -> None:
    service, _auth, live, _clock = _service(
        tmp_path,
        auth_results=[_auth_ok(account_id="ACC2")],
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("start", "a1")
    assert done["outcome"] == "BLOCKED_ACCOUNT_MISMATCH"
    assert live.start_calls == 0


def test_reconciliation_blocker_surfaces_at_start(tmp_path: Path) -> None:
    service, _auth, live, _clock = _service(
        tmp_path,
        live_status={"blockers": ("reconciliation mismatch blocks live",)},
        start={"ok": False, "reasons": ("reconciliation mismatch blocks live",)},
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("start", "a1")
    assert done["outcome"] == "BLOCKED_RECONCILIATION"
    assert live.start_calls == 1


def test_order_stream_deferred_pre_open(tmp_path: Path) -> None:
    service, _auth, _live, _clock = _service(
        tmp_path,
        start={"ok": False, "reasons": ("order websocket could not be verified",)},
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("start", "a1")
    assert done["state"] == "WAITING_FOR_MARKET"
    assert done["outcome"] == "START_DEFERRED_ORDER_STREAM"


def test_duplicate_phase_ignored_and_recovery_single_start(tmp_path: Path) -> None:
    service, _auth, live, _clock = _service(
        tmp_path,
        live_status={"recovery_pending": True},
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    first = service.run_phase("start", "a1")
    assert first["outcome"] == "START_OK"
    duplicate = service.run_phase("start", "a2")
    assert duplicate["outcome"] == "DUPLICATE_IGNORED"
    assert live.start_calls == 1  # exactly one start across duplicate fires
    assert "RECOVERY_SUCCESS" in _alert_codes(service)


def test_already_running_is_verified_not_restarted(tmp_path: Path) -> None:
    service, _auth, live, _clock = _service(
        tmp_path,
        live_status={"status": "RUNNING", "desired_status": "RUNNING"},
        now=_ist(2026, 12, 10, 9, 0),
    )
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("start", "a1")
    assert done["outcome"] == "ALREADY_RUNNING"
    assert live.start_calls == 0


# ── verify / late start / runtime expiry ───────────────────────────────


def test_preopen_start_then_verify_at_open(tmp_path: Path) -> None:
    service, _auth, live, clock = _service(tmp_path, now=_ist(2026, 12, 10, 9, 0))
    service.preference_set(True, "ACC1", source="test")
    started = service.run_phase("start", "a1")
    assert started["state"] == "WAITING_FOR_MARKET"
    clock.now = _ist(2026, 12, 10, 9, 20)
    live.current.update(
        status="RUNNING",
        desired_status="RUNNING",
        strategy_state="RUNNING",
        market_data_state="LIVE",
    )
    verified = service.run_phase("verify", "a2")
    assert verified["state"] == "RUNNING"
    assert verified["outcome"] == "VERIFY_RUNNING"


def test_late_auth_late_start_at_verify(tmp_path: Path) -> None:
    # Delayed authentication: first broker proof only lands at the 09:15 fire.
    service, _auth, live, _clock = _service(tmp_path, now=_ist(2026, 12, 10, 9, 16))
    service.preference_set(True, "ACC1", source="test")
    done = service.run_phase("verify", "a1")
    assert done["outcome"] == "LATE_START_OK"
    assert live.start_calls == 1


def test_runtime_auth_expiry_alerts_once_per_episode(tmp_path: Path) -> None:
    service, _auth, _live, _clock = _service(tmp_path)
    light = {"engine_status": "RUNNING", "auth_state": "LOGIN_REQUIRED"}
    alert = service.watch_runtime(light)
    assert alert is not None and alert["code"] == "AUTH_EXPIRED_RUNTIME"
    assert alert["severity"] == "critical"
    assert service.watch_runtime(light) is None  # same episode: no spam
    healed = service.watch_runtime({"engine_status": "RUNNING", "auth_state": "CONNECTED"})
    assert healed is not None and healed["code"] == "AUTH_RECOVERED"
    assert _alert_codes(service).count("AUTH_EXPIRED_RUNTIME") == 1


# ── preference, request/result, lock, credential store ─────────────────


def test_preference_pinning_and_revoke(tmp_path: Path) -> None:
    service, _auth, _live, _clock = _service(tmp_path)
    payload = service.preference_set(True, "ACC1", source="test")
    assert payload["account_hash"] == account_fingerprint("ACC1")
    assert "ACC1" not in json.dumps(payload)  # raw account id never persisted here
    loaded = service.preference_load()
    assert loaded["enabled"] is True
    service.preference_clear("manual_disarm")
    cleared = service.preference_load()
    assert cleared["enabled"] is False
    assert cleared["cleared_reason"] == "manual_disarm"


def test_request_result_roundtrip(tmp_path: Path) -> None:
    service, _auth, _live, _clock = _service(tmp_path, now=_ist(2026, 12, 10, 8, 45))
    write_request(
        tmp_path,
        {
            "kind": "phase",
            "phase": "health",
            "attempt_id": "req1",
            "requested_at_ist": _ist(2026, 12, 10, 8, 45).isoformat(),
            "host": {"clock_synchronized": "yes"},
        },
    )
    request = service.consume_request()
    assert request is not None and request["attempt_id"] == "req1"
    assert service.consume_request() is None  # claimed exactly once
    result = service.run_request(request)
    assert result["outcome"] == "HEALTH_OK"
    polled = read_result(tmp_path, "req1", 1.0, sleep_fn=lambda _s: None)
    assert polled is not None and polled["attempt_id"] == "req1"


def test_timer_pidlock_rejects_live_holder(tmp_path: Path) -> None:
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lock_path = tmp_path / "live" / "daily_startup.pid"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(json.dumps({"pid": sleeper.pid, "token": "other"}), encoding="utf-8")
        with pytest.raises(TimerAlreadyRunningError), TimerPidLock(tmp_path, "mine"):
            pass
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=10)


def test_file_credential_store_atomic_and_private(tmp_path: Path) -> None:
    from broker.common.credentials_store import FileCredentialStore

    store = FileCredentialStore(tmp_path)
    store.save("vayren:fyers:session", {"access_token": "tok", "saved_at": "x"})
    assert store.load("vayren:fyers:session") == {"access_token": "tok", "saved_at": "x"}
    path = tmp_path / "credentials" / "vayren.fyers.session.json"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    leftovers = [p for p in (tmp_path / "credentials").iterdir() if p.name.startswith(".")]
    assert leftovers == []
    # Overwrite keeps serving the newest value (crash-safe replace).
    store.save("vayren:fyers:session", {"access_token": "tok2"})
    assert store.load("vayren:fyers:session") == {"access_token": "tok2"}


def test_remote_translate_set_daily_auto_start() -> None:
    from remote.server import MUTATING_ACTIONS, RemoteServer

    assert "set_daily_auto_start" in MUTATING_ACTIONS
    server = RemoteServer.__new__(RemoteServer)  # branch is a pure function of args
    ok = server._translate_command("set_daily_auto_start", {"enabled": True}, "r1")  # noqa: SLF001
    assert ok == {"action": "set_daily_auto_start", "enabled": True}
    assert server._translate_command("set_daily_auto_start", {}, "r1") is None  # noqa: SLF001
    assert server._translate_command("set_daily_auto_start", {"enabled": "yes"}, "r1") is None  # noqa: SLF001
