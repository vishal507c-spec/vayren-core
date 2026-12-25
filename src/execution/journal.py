"""Execution journal (JSONL audit trail) + stage latency telemetry.

Every decision answers WHAT/WHY/WHEN/WHICH: the journal is the permanent
record; latency tracking is pure measurement (no performance claims).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from execution.native_execution import native_percentile

logger = logging.getLogger(__name__)

# Records that must be durable BEFORE the action they describe proceeds
# (order intent submission MUST be on disk before the broker call, so a
# crash can never re-submit blindly). Everything else rides the OS buffer.
_DURABLE_KINDS = frozenset(
    {
        "ORDER_PLANNED",
        "ORDER_SUBMITTED",
        "ORDER_ACK",
        "FILL",
        "SIGNAL_GENERATED",
        "RISK_APPROVED",
        "RISK_VALIDATED",
        "DATA_RECOVERED",
        "DATA_RECOVERED_TRADING",
    }
)


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class JournalEntry:
    kind: str
    timestamp: str
    payload: dict[str, Any] = field(default_factory=dict)


class ExecutionJournal:
    """Append-only JSONL journal. One file per session; persistent handle,
    flush per record, group-committed fsync for durable kinds (see
    ``sync_durable`` — session syncs before every broker mutation)."""

    def __init__(self, path: Path | str | None = None, *, read_only: bool = False) -> None:
        self._path = Path(path) if path is not None else None
        self._read_only = bool(read_only)
        self._entries: list[JournalEntry] = []
        # Persistent append handle (Phase-3 perf): reopening the file per
        # record measured ~1ms/record on Windows and dominated the order
        # path. Durability is unchanged — every record still flushes to the
        # OS before returning; only open/close syscalls are amortized.
        self._handle: Any = None
        self._lock = threading.Lock()
        # Group-commit state (Phase-3 latency fix): durable records are
        # written+flushed immediately (process-crash safe) but their fsync
        # is coalesced into sync_durable(). Measured 2.07ms per fsync on
        # the reference disk × 5 durable records per order placement =
        # ~10ms of pure fsync in the tick->broker path. The session calls
        # sync_durable() before EVERY broker mutation (intent durable
        # before submit — unchanged guarantee) and once at step end.
        self._pending_sync = False
        self._write_errors = 0
        self._last_write_error = ""

    @property
    def write_errors(self) -> int:
        return self._write_errors

    @property
    def last_write_error(self) -> str:
        return self._last_write_error

    def record(self, kind: str, timestamp: str | None = None, **payload: Any) -> JournalEntry:
        entry = JournalEntry(kind=kind, timestamp=timestamp or utcnow_iso(), payload=dict(payload))
        self._entries.append(entry)
        if self._path is not None and not self._read_only:
            with self._lock:
                try:
                    if self._handle is None:
                        self._path.parent.mkdir(parents=True, exist_ok=True)
                        # SIM115: long-lived append handle is intentional (Phase-3
                        # perf: per-record open/close measured ~1ms/record).
                        self._handle = open(self._path, "a", encoding="utf-8")  # noqa: SIM115
                    self._handle.write(
                        json.dumps({"kind": entry.kind, "ts": entry.timestamp, **entry.payload})
                        + "\n"
                    )
                    self._handle.flush()
                    if entry.kind in _DURABLE_KINDS:
                        # Mark pending power-loss sync; the fsync itself is
                        # group-committed by sync_durable() (called by the
                        # session before every broker mutation and at step
                        # end), so one placement costs 1-2 fsyncs, not 5.
                        self._pending_sync = True
                except OSError as exc:
                    self._write_errors += 1
                    self._last_write_error = str(exc)
                    logger.error(
                        "EXECUTION_JOURNAL_WRITE_FAILED kind=%s path=%s err=%s",
                        entry.kind,
                        self._path,
                        exc,
                    )
        return entry

    def sync_durable(self) -> bool:
        """fsync once if durable records are pending. Returns True if synced."""
        with self._lock:
            if not self._pending_sync or self._handle is None:
                return False
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._pending_sync = False
            return True

    @property
    def entries(self) -> tuple[JournalEntry, ...]:
        return tuple(self._entries)

    def of_kind(self, kind: str) -> tuple[JournalEntry, ...]:
        return tuple(e for e in self._entries if e.kind == kind)


class LatencyTracker:
    """Stage latency recorder with p50/p95/p99/max summaries. Measurement only."""

    def __init__(self) -> None:
        self._samples: dict[str, list[float]] = {}

    def observe(self, stage: str, seconds: float) -> None:
        if seconds < 0:
            return
        self._samples.setdefault(stage, []).append(float(seconds))

    def summary(self, stage: str) -> dict[str, float | int]:
        samples = sorted(self._samples.get(stage, ()))
        if not samples:
            return {"n": 0}
        return {
            "n": len(samples),
            "p50": native_percentile(samples, 50),
            "p95": native_percentile(samples, 95),
            "p99": native_percentile(samples, 99),
            "max": samples[-1],
        }

    def stages(self) -> tuple[str, ...]:
        return tuple(sorted(self._samples))
