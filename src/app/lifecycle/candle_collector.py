"""Per-user Windows background collector for closed 15m candle sync.

Runs independently of the VAYREN desktop window (e.g. launched via Windows
per-user Task Scheduler with ``pythonw.exe`` on user logon) while preserving
access to Windows Credential Manager (``remote-token.vayren-remote``) without
requiring administrator rights.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.services.candle_sync_client_service import (
    CandleCollectorSyncService,
    load_collector_selection,
    save_collector_selection,
)
from app.services.market_data_service import resolve_data_dir
from broker.common.remote_history import (
    RemoteBrokerHistoryAdapter,
    RemoteCandleBufferClient,
    configure_remote_env_from_keyring,
)
from data.candle_policy import VENUE_TZ
from data.candle_store import release_advisory_file_lock, try_advisory_file_lock

logger = logging.getLogger(__name__)


def _seconds_to_next_bar_close() -> float:
    """Seconds until the next venue 15m boundary (fallback: far future)."""
    try:
        now = datetime.now(VENUE_TZ).replace(tzinfo=None)
        elapsed = (now.minute % 15) * 60 + now.second
        return float(15 * 60 - elapsed)
    except Exception:  # noqa: BLE001 - cadence helper must never break the loop
        return 3600.0


DEFAULT_TASK_NAME = "VAYREN_CandleCollector_15m"
DEFAULT_POLL_INTERVAL_SECONDS = 60.0
DEFAULT_BACKFILL_DAYS = 30
_HELD_LOCKS_GUARD = threading.Lock()
_HELD_LOCK_PATHS: set[Path] = set()


class CollectorAlreadyRunningError(RuntimeError):
    """Raised when a single-instance background collector is already running."""


def _pid_lock_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "live" / "candle_collector.pid"


class CollectorPidLock:
    """Single-instance OS advisory + PID file lock stored under ``<data_dir>/live``."""

    def __init__(self, data_dir: str | Path) -> None:
        self._path = _pid_lock_path(data_dir)
        self._lck_path = self._path.with_suffix(".lck").resolve()
        self._fh: Any = None
        self._acquired = False

    def __enter__(self) -> CollectorPidLock:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with _HELD_LOCKS_GUARD:
            if self._lck_path in _HELD_LOCK_PATHS:
                raise CollectorAlreadyRunningError(
                    f"Candle collector already active (pid={os.getpid()})"
                )
        fh = open(self._lck_path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            if not try_advisory_file_lock(fh):
                existing = ""
                with contextlib.suppress(OSError, ValueError):
                    if self._path.is_file():
                        raw = json.loads(self._path.read_text(encoding="utf-8"))
                        if isinstance(raw, dict) and raw.get("pid"):
                            existing = f" (pid={raw['pid']})"
                raise CollectorAlreadyRunningError(f"Candle collector already active{existing}")
        except Exception:
            fh.close()
            raise

        with _HELD_LOCKS_GUARD:
            if self._lck_path in _HELD_LOCK_PATHS:
                with contextlib.suppress(OSError):
                    release_advisory_file_lock(fh)
                fh.close()
                raise CollectorAlreadyRunningError(
                    f"Candle collector already active (pid={os.getpid()})"
                )
            _HELD_LOCK_PATHS.add(self._lck_path)

        payload = {
            "pid": os.getpid(),
            "started_at": datetime.now(VENUE_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp = self._path.with_suffix(".pid.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)
        self._fh = fh
        self._acquired = True
        return self

    def __exit__(self, *_exc: object) -> None:
        if not self._acquired:
            return
        with contextlib.suppress(OSError):
            if self._path.is_file():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and int(raw.get("pid") or 0) == os.getpid():
                    self._path.unlink()
        if self._fh is not None:
            with contextlib.suppress(OSError):
                release_advisory_file_lock(self._fh)
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None
        with _HELD_LOCKS_GUARD:
            _HELD_LOCK_PATHS.discard(self._lck_path)
        self._acquired = False


def resolve_pythonw_executable(python_exe: str | Path | None = None) -> Path:
    """Locate ``pythonw.exe`` alongside the active interpreter (falls back cleanly)."""
    base = Path(python_exe or sys.executable)
    if base.name.lower() == "python.exe":
        candidate = base.with_name("pythonw.exe")
        if candidate.is_file():
            return candidate
    return base


def build_windows_task_xml(
    *,
    pythonw_exe: str | Path,
    data_dir: str | Path,
    src_dir: str | Path,
    interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    user_id: str | None = None,
) -> str:
    """Build per-user Task Scheduler XML for silent ``pythonw.exe`` startup."""
    exe_str = xml_escape(str(Path(pythonw_exe)))
    src_str = xml_escape(str(Path(src_dir).resolve()))
    data_arg = str(Path(data_dir).resolve()).replace('"', "")
    poll_s = max(15, int(round(interval_seconds)))
    args_str = xml_escape(
        f'-m app.lifecycle.candle_collector --daemon --data-dir "{data_arg}" --interval {poll_s}'
    )
    resolved_user = user_id or os.environ.get("USERNAME", "") or os.environ.get("USER", "")
    principal_block = f"<UserId>{xml_escape(resolved_user)}</UserId>" if resolved_user else ""
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>VAYREN background closed-15m candle collector and EC2 buffer sync"
        "</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        f"      {principal_block}\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      {principal_block}\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>true</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "    <RestartOnFailure>\n"
        "      <Interval>PT1M</Interval>\n"
        "      <Count>999</Count>\n"
        "    </RestartOnFailure>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{exe_str}</Command>\n"
        f"      <Arguments>{args_str}</Arguments>\n"
        f"      <WorkingDirectory>{src_str}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def register_windows_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    data_dir: str | Path,
    pythonw_exe: str | Path | None = None,
    src_dir: str | Path | None = None,
    interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Register or update per-user Windows Task Scheduler logon startup task."""
    if os.name != "nt":
        return {"ok": False, "error": "Windows Task Scheduler is only supported on Windows"}
    resolved_exe = resolve_pythonw_executable(pythonw_exe)
    resolved_src = Path(src_dir) if src_dir else Path(__file__).resolve().parents[2]
    xml_body = build_windows_task_xml(
        pythonw_exe=resolved_exe,
        data_dir=data_dir,
        src_dir=resolved_src,
        interval_seconds=interval_seconds,
    )
    fd, tmp_name = tempfile.mkstemp(prefix="vayren_task_", suffix=".xml")
    os.close(fd)
    xml_path = Path(tmp_name)
    try:
        xml_path.write_text(xml_body, encoding="utf-16")
        proc = runner(
            ["schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"],
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "task_name": task_name,
            "pythonw_exe": str(resolved_exe),
            "src_dir": str(resolved_src),
            "data_dir": str(Path(data_dir).resolve()),
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
        }
    finally:
        with contextlib.suppress(OSError):
            xml_path.unlink()


def query_windows_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Query status of the registered Windows Task Scheduler task (read-only)."""
    if os.name != "nt":
        return {"ok": False, "installed": False, "error": "Windows only"}
    proc = runner(
        ["schtasks", "/Query", "/TN", task_name, "/V", "/FO", "LIST"],
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "installed": proc.returncode == 0,
        "task_name": task_name,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
    }


def unregister_windows_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Remove the Windows Task Scheduler task cleanly."""
    if os.name != "nt":
        return {"ok": False, "error": "Windows only"}
    proc = runner(
        ["schtasks", "/Delete", "/TN", task_name, "/F"],
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "task_name": task_name,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
    }


def _configure_file_logging(data_dir: Path) -> None:
    log_path = data_dir / "live" / "candle_collector.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if not any(
        isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == log_path
        for h in root_logger.handlers
    ):
        handler = RotatingFileHandler(
            log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_logger.addHandler(handler)


def build_collector_service(
    data_dir: str | Path,
    *,
    backfill_lookback_days: int = DEFAULT_BACKFILL_DAYS,
    configure_keyring: bool = True,
    enable_direct_backfill: bool = False,
) -> CandleCollectorSyncService:
    """Create a sync service bound to EC2 buffer (zero PC FYERS backfill by default)."""
    if configure_keyring:
        configure_remote_env_from_keyring()
    direct_fn = RemoteBrokerHistoryAdapter().fetch_candles if enable_direct_backfill else None
    return CandleCollectorSyncService(
        data_dir,
        buffer_client=RemoteCandleBufferClient(),
        direct_history_fn=direct_fn,
        backfill_lookback_days=backfill_lookback_days,
    )


def _sleep_gap_seconds(
    prev_wall: float, prev_mono: float, now_wall: float, now_mono: float
) -> float:
    """Wall-clock seconds that passed without monotonic time passing (sleep).

    During Windows Modern Standby the wall clock jumps forward while the
    monotonic clock largely pauses, so a large positive gap means the
    machine slept between the two samples.
    """
    return (now_wall - prev_wall) - (now_mono - prev_mono)


def run_collector_daemon(
    data_dir: str | Path,
    *,
    interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    stop_event: threading.Event | None = None,
    sync_service: CandleCollectorSyncService | None = None,
    max_cycles: int | None = None,
) -> int:
    """Run closed-15m sync continuously under a single-instance PID lock.

    Self-contained recovery (no watchdog process): per-cycle failures are
    logged and retried next cycle, network outages surface as sync errors
    and heal on reconnect, and sleep/wake gaps are detected in-process so
    pending sync resumes immediately after wake.
    """
    root = Path(data_dir)
    _configure_file_logging(root)
    halt = stop_event or threading.Event()
    poll_s = max(5.0, float(interval_seconds))
    service = sync_service or build_collector_service(root)
    cycles = 0
    exit_reason = "completed"

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal exit_reason
        exit_reason = f"signal:{signum}"
        logger.warning("collector daemon stop requested reason=signal:%s", signum)
        halt.set()

    previous_handlers: dict[int, Any] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError, OSError):
            previous_handlers[sig] = signal.signal(sig, _on_signal)
    try:
        with CollectorPidLock(root):
            logger.info(
                "candle_collector daemon started (data_dir=%s, poll=%.0fs, pid=%s)",
                root,
                poll_s,
                os.getpid(),
            )
            while not halt.is_set():
                try:
                    report = service.sync_once()
                    logger.info(
                        "collector cycle health=%s selected=%d buf=%d bf=%d written=%d acked=%d",
                        report.get("collector_health", ""),
                        len(report.get("selected_symbols") or ()),
                        int(report.get("inserted_from_buffer") or 0),
                        int(report.get("inserted_from_backfill") or 0),
                        int(report.get("written_local") or 0),
                        int(report.get("acked_to_ec2") or 0),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("collector cycle failed: %s", exc)
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    exit_reason = "max_cycles"
                    break
                # Pull right after each 15m close (EC2 collects at boundary+2s;
                # +3s here lets that write land) instead of waiting out the
                # fixed cadence; capped at poll_s, floored at 1s.
                wait_s = max(1.0, min(poll_s, _seconds_to_next_bar_close() + 3.0))
                wait_wall_start = time.time()
                wait_mono_start = time.monotonic()
                if halt.wait(timeout=wait_s):
                    break
                gap_s = _sleep_gap_seconds(
                    wait_wall_start, wait_mono_start, time.time(), time.monotonic()
                )
                if gap_s > 30.0:
                    logger.info(
                        "collector wake detected sleep_gap_s=%.0f — resuming pending sync now",
                        gap_s,
                    )
    except CollectorAlreadyRunningError:
        raise
    except BaseException as exc:  # noqa: BLE001 - record abnormal exit, never die silently
        exit_reason = f"abnormal:{type(exc).__name__}:{exc}"
        logger.exception("collector daemon exited abnormally reason=%s", exit_reason)
    finally:
        for sig, handler in previous_handlers.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, handler)
    logger.info("candle_collector daemon stopped cleanly reason=%s cycles=%d", exit_reason, cycles)
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VAYREN closed-15m candle collector & sync")
    parser.add_argument("--data-dir", default=None, help="Local primary store (default resolved)")
    parser.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL_SECONDS)
    parser.add_argument("--backfill-days", type=int, default=DEFAULT_BACKFILL_DAYS)
    parser.add_argument("--task-name", default=DEFAULT_TASK_NAME)
    parser.add_argument(
        "--legacy-standalone",
        action="store_true",
        help="Explicit rollback flag required to run or install deprecated standalone collector",
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true", help="Run one sync cycle and exit")
    group.add_argument("--daemon", action="store_true", help="Run continuous background sync")
    group.add_argument("--status", action="store_true", help="Print local + EC2 status JSON")
    group.add_argument("--show-selection", action="store_true", help="Print selected stocks")
    group.add_argument("--select", nargs="+", metavar="SYMBOL", help="Set selected stocks")
    group.add_argument("--install-task", action="store_true", help="Install Windows logon task")
    group.add_argument("--uninstall-task", action="store_true", help="Remove Windows logon task")
    group.add_argument("--task-status", action="store_true", help="Query Windows task state")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.data_dir is not None and not Path(args.data_dir).exists():
        Path(args.data_dir).mkdir(parents=True, exist_ok=True)
    data_dir = resolve_data_dir(args.data_dir)
    if args.show_selection:
        sel = load_collector_selection(data_dir)
        payload = (
            {
                "ok": True,
                "data_dir": str(data_dir),
                "symbols": list(sel.symbols),
                "local_version": sel.local_version,
                "synced_version_on_ec2": sel.synced_version_on_ec2,
            }
            if sel is not None
            else {"ok": True, "data_dir": str(data_dir), "symbols": [], "configured": False}
        )
        print(json.dumps(payload, indent=2))
        return 0
    if args.select is not None:
        sel = save_collector_selection(data_dir, args.select, source="cli")
        print(
            json.dumps(
                {
                    "ok": True,
                    "data_dir": str(data_dir),
                    "symbols": list(sel.symbols),
                    "local_version": sel.local_version,
                },
                indent=2,
            )
        )
        return 0
    allow_legacy = bool(
        getattr(args, "legacy_standalone", False)
        or os.environ.get("VAYREN_ALLOW_LEGACY_COLLECTOR", "").strip() == "1"
    )
    if args.install_task:
        if not allow_legacy:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "retired": True,
                        "error": (
                            "Standalone PC collector task is retired; EC2 gateway owns continuous "
                            "15m collection and desktop app syncs deltas while open."
                        ),
                    },
                    indent=2,
                )
            )
            return 1
        res = register_windows_task(
            task_name=args.task_name,
            data_dir=data_dir,
            interval_seconds=args.interval,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.uninstall_task:
        res = unregister_windows_task(task_name=args.task_name)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.task_status:
        res = query_windows_task(task_name=args.task_name)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    service = build_collector_service(data_dir, backfill_lookback_days=args.backfill_days)
    if args.status:
        local = service.read_status()
        ec2: dict[str, Any] = {}
        try:
            ec2 = RemoteCandleBufferClient().status()
        except Exception as exc:  # noqa: BLE001
            ec2 = {"ok": False, "error": str(exc)}
        print(json.dumps({"local": local, "ec2": ec2}, indent=2))
        return 0
    if args.once:
        _configure_file_logging(data_dir)
        with CollectorPidLock(data_dir):
            res = service.sync_once()
        print(json.dumps(res, indent=2))
        return 0
    if args.daemon:
        if not allow_legacy:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "retired": True,
                        "error": (
                            "Standalone PC collector daemon is retired; use desktop app sync "
                            "(or pass --legacy-standalone only for documented rollback)."
                        ),
                    },
                    indent=2,
                )
            )
            return 1
        try:
            return run_collector_daemon(
                data_dir,
                interval_seconds=args.interval,
                sync_service=service,
            )
        except CollectorAlreadyRunningError as exc:
            logger.info("%s", exc)
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
