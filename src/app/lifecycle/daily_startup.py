"""EC2 daily-startup timer CLI (systemd oneshot entry point).

Fired by ``vayren-daily-startup.timer`` at 08:45/08:50/08:55/09:00/09:15
Asia/Kolkata. The CLI is deliberately thin: it classifies the trading day
(skipping weekends/holidays without touching the broker), takes a
single-flight PID lock, publishes one request file for the long-running
gateway, and waits — bounded — for the gateway's result file. All broker

and LIVE work happens inside the gateway process (exactly one owner of
the broker manager and live service); the resulting audit trail and
alerts live under ``<data_dir>/live/daily_startup_*``.

Exit codes: 0 = the morning workflow was handled (any outcome, including
BLOCKED — the journal/audit carries the exact reason); 1 = no gateway
result within the timeout or an internal failure; 2 = bad invocation.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any


def _bootstrap_src_path() -> None:
    """Make ``src/`` importable when run as ``python -m app.lifecycle...``."""
    try:
        src_dir = Path(__file__).resolve().parents[2]
        if src_dir.is_dir() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))
    except Exception:  # noqa: BLE001
        pass


_bootstrap_src_path()

PHASE_TIMEOUTS_S: dict[str, float] = {
    "health": 90.0,
    "auth": 300.0,
    "precheck": 300.0,
    "start": 900.0,
    "verify": 600.0,
    "set_preference": 120.0,
}


class TimerAlreadyRunningError(RuntimeError):
    """Another daily-startup invocation holds the single-flight lock."""


class TimerPidLock:
    """Single-flight lock file under ``<data_dir>/live`` (O_EXCL + pid)."""

    def __init__(self, data_dir: str | Path, token: str) -> None:
        self._path = Path(data_dir) / "live" / "daily_startup.pid"
        self._token = token

    def __enter__(self) -> TimerPidLock:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = self._holder_pid()
            if holder is not None and holder != os.getpid() and _pid_alive(holder):
                raise TimerAlreadyRunningError(f"pid={holder}") from None
            # Stale lock (dead holder): reclaim atomically.
            with contextlib.suppress(OSError):
                self._path.unlink()
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), "token": self._token}))
        return self

    def _holder_pid(self) -> int | None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            pid = int(raw.get("pid") or 0)
            return pid or None
        except Exception:  # noqa: BLE001
            return None

    def __exit__(self, *_exc: object) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if str(raw.get("token") or "") == self._token:
                self._path.unlink()
        except Exception:  # noqa: BLE001
            pass


def _pid_alive(pid: int) -> bool:
    if sys.platform.startswith("win"):
        return True  # conservative on the desktop dev host; EC2 is POSIX
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _host_checks(data_dir: str | Path) -> dict[str, Any]:
    """Host facts recorded with every request (never secrets)."""
    checks: dict[str, Any] = {"clock_synchronized": "unknown", "gateway_unit": "unknown"}
    with contextlib.suppress(Exception):
        usage = shutil.disk_usage(Path(data_dir))
        checks["disk_free_gib"] = round(usage.free / (1024**3), 2)
    with contextlib.suppress(Exception):
        out = subprocess.run(
            ["systemctl", "is-active", "vayren-remote"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        checks["gateway_unit"] = (out.stdout or "").strip() or "unknown"
    with contextlib.suppress(Exception):
        out = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        val = (out.stdout or "").strip().lower()
        if val in ("yes", "no"):
            checks["clock_synchronized"] = val
    import platform

    checks["hostname"] = platform.node()
    return checks


def _build_service(data_dir: str | Path) -> Any:
    """Service instance for timer-side audit/alert writes (no ports needed)."""
    from app.services.daily_startup_service import DailyStartupService, telegram_notifier

    class _NullPort:
        def ensure(self, request_id: str, session_date: str) -> dict[str, Any]:
            del request_id, session_date
            return {"ok": False, "kind": "TIMER_SIDE", "reason": "timer-side only"}

        def status(self) -> dict[str, Any]:
            return {}

        def start(self) -> dict[str, Any]:
            return {"ok": False, "reasons": ("timer-side only",)}

    return DailyStartupService(
        data_dir,
        _NullPort(),  # type: ignore[arg-type]
        _NullPort(),  # type: ignore[arg-type]
        external_notifier=telegram_notifier(data_dir),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VAYREN EC2 daily startup (timer CLI)")
    parser.add_argument("--data-dir", required=True, help="gateway data directory")
    parser.add_argument("--strategy-dir", default="", help="strategy directory (informational)")
    parser.add_argument(
        "--phase",
        default="auto",
        choices=("auto", "health", "auth", "precheck", "start", "verify"),
        help="phase to run (default: by IST clock)",
    )
    parser.add_argument("--timeout-s", type=float, default=0.0, help="result wait (0 = per-phase)")
    parser.add_argument("--force", action="store_true", help="rerun a completed phase today")
    parser.add_argument(
        "--set-auto-start",
        action="store_true",
        help="enable the persistent auto-start preference (via gateway)",
    )
    parser.add_argument(
        "--clear-auto-start",
        action="store_true",
        help="disable the persistent auto-start preference (via gateway)",
    )
    parser.add_argument(
        "--calendar-only",
        action="store_true",
        help="print today's calendar classification and exit (no request)",
    )
    args = parser.parse_args(argv)

    from datetime import datetime

    from app.services.daily_startup_service import (
        VENUE_TZ,
        classify_day,
        phase_for_time,
        read_result,
        write_request,
    )

    attempt_id = uuid.uuid4().hex[:12]
    now_ist = datetime.now(VENUE_TZ)
    classification = classify_day(now_ist)
    if args.calendar_only:
        print(
            json.dumps(
                {
                    "session_date": classification.session_date,
                    "kind": classification.kind,
                    "reason": classification.reason,
                    "market_session": classification.market_session,
                    "is_open": classification.is_open,
                    "stale_calendar": classification.stale_calendar,
                }
            )
        )
        return 0

    service = _build_service(args.data_dir)
    if classification.kind == "NON_TRADING" and not (args.set_auto_start or args.clear_auto_start):
        service.record_event(
            {
                "event": "timer_skip_non_trading_day",
                "phase": args.phase,
                "attempt_id": attempt_id,
                "session_date": classification.session_date,
                "reason": classification.reason,
                "source": "timer_cli",
            }
        )
        print(
            f"daily-startup outcome=SKIPPED_NON_TRADING_DAY date={classification.session_date} "
            f"reason={classification.reason} attempt={attempt_id}"
        )
        return 0

    if args.set_auto_start or args.clear_auto_start:
        kind = "set_preference"
        phase = "set_preference"
        payload: dict[str, Any] = {
            "kind": kind,
            "enabled": bool(args.set_auto_start),
            "attempt_id": attempt_id,
            "source": "timer_cli",
            "requested_at_ist": now_ist.isoformat(),
        }
    else:
        phase = phase_for_time(now_ist) if args.phase == "auto" else args.phase
        payload = {
            "kind": "phase",
            "phase": phase,
            "attempt_id": attempt_id,
            "session_date": classification.session_date,
            "requested_at_ist": now_ist.isoformat(),
            "force": bool(args.force),
            "host": _host_checks(args.data_dir),
        }
    timeout_s = args.timeout_s if args.timeout_s > 0 else PHASE_TIMEOUTS_S[phase]

    try:
        with TimerPidLock(args.data_dir, attempt_id):
            write_request(args.data_dir, payload)
            result = read_result(args.data_dir, attempt_id, timeout_s)
    except TimerAlreadyRunningError as exc:
        print(f"daily-startup outcome=DUPLICATE_IGNORED holder={exc} attempt={attempt_id}")
        return 0

    if result is None:
        service.record_event(
            {
                "event": "timer_gateway_timeout",
                "phase": phase,
                "attempt_id": attempt_id,
                "session_date": classification.session_date,
                "timeout_s": timeout_s,
                "source": "timer_cli",
            }
        )
        service.raise_alert(
            "GATEWAY_TIMEOUT",
            f"daily startup phase {phase} got no gateway result within {timeout_s:.0f}s",
            attempt_id=attempt_id,
            severity="critical",
        )
        print(
            f"daily-startup phase={phase} outcome=GATEWAY_TIMEOUT "
            f"attempt={attempt_id} timeout_s={timeout_s:.0f}"
        )
        return 1

    outcome = str(result.get("outcome") or ("OK" if result.get("ok") else "FAILED"))
    state = str(result.get("state") or "")
    print(
        f"daily-startup phase={phase} outcome={outcome} state={state} "
        f"attempt={attempt_id} session_date={result.get('session_date', '')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
