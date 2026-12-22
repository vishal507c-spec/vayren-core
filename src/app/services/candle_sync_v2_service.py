"""Event-driven EC2-to-local candle sync v2 (feature-flagged, OFF by default).

This service is additive: the legacy :class:`CandleCollectorSyncService` and its
30 s polling path remain intact for rollback. v2 uses durable EC2 delta events,
per-symbol/timeframe local checkpoints, an idempotent ACK outbox, DB-identity
evidence, and the optimized bounded-connection writer.

Safety invariants:
* local CandleDB remains the source of truth; verified candles are never
  silently overwritten (conflicts are kept local and never ACKed as verified);
* no automatic historical gap repair or broker backfill;
* no deletion of buffer rows (retention is dry-run only);
* new sync stays disabled unless ``VAYREN_CANDLE_SYNC_V2=1`` is explicitly set.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.candle_sync_v2_state import (
    CandleSyncV2State,
    SyncWorkerLock,
    compute_db_identity,
    db_stat_identity,
    identity_json,
    identity_stat_changed,
    merge_identity_after_write,
    merge_identity_stat,
    try_acquire_sync_worker_lock,
    v2_status_path,
)
from app.services.candle_sync_v2_writer import CandleSyncV2Writer, WriteOutcome
from app.services.ec2_candle_buffer_service import (
    atomic_write_json,
    normalize_selected_symbols,
)
from app.services.live_universe_authority import (
    STATE_CORRUPT_CONFIG,
    STATE_MISSING_CONFIG,
    STATE_OVER_CAPACITY,
    resolve_live_universe,
)
from data.candle_policy import VENUE_TZ
from data.candle_store import store_path

logger = logging.getLogger(__name__)

MAX_LOCAL_QUARANTINE_SAMPLES = 20


def _to_naive_ist(now_ist: datetime | None) -> datetime:
    if now_ist is None:
        return datetime.now(VENUE_TZ).replace(tzinfo=None)
    if now_ist.tzinfo is not None:
        return now_ist.astimezone(VENUE_TZ).replace(tzinfo=None)
    return now_ist


def _identity_full_changed(stored_json: str, full: Mapping[str, Any]) -> bool:
    """Compare full DB evidence (counts/watermarks/schema) with stored identity."""
    if not str(stored_json or "").strip():
        return False
    try:
        stored = json.loads(stored_json)
    except (TypeError, ValueError):
        return True
    if not isinstance(stored, dict):
        return True
    for key in ("path", "schema_version", "row_count", "min_stamp", "max_stamp"):
        if stored.get(key) != full.get(key):
            return True
    stored_xor = str(stored.get("xor_hash") or "")
    full_xor = str(full.get("xor_hash") or "")
    return bool(stored_xor and full_xor and stored_xor != full_xor)


def _default_checkpoint(symbol: str) -> dict[str, Any]:
    return {
        "symbol": str(symbol).upper(),
        "timeframe": "15m",
        "last_event_id": 0,
        "last_local_stamp": "",
        "last_acked_stamp": "",
        "db_identity": "",
        "identity_valid": True,
        "identity_note": "",
        "updated_at": "",
    }


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(fn)
        if name in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    return False


class CandleSyncV2Service:
    """Local PC event-driven sync coordinator for EC2 closed-15m deltas."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        buffer_client: Any = None,
        security_category: str | None = None,
        consumer_id: str | None = None,
        pull_limit: int = 1500,
        wait_timeout_s: float = 5.0,
        reconcile_interval_s: float = 60.0,
        full_identity_check_interval_s: float = 300.0,
        lease_seconds: int = 90,
        max_drain_batches: int = 100,
        flush_rows_total: int = 10000,
        max_rows_per_commit: int = 5000,
        ack_chunk_items: int = 2000,
        fallback_interval_s: float = 5.0,
        state: CandleSyncV2State | None = None,
        writer: CandleSyncV2Writer | None = None,
        fault_hook: Callable[[str, Mapping[str, Any]], None] | None = None,
    ) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._client = buffer_client
        self._state = state or CandleSyncV2State(self._dir)
        self._consumer_id = (
            str(consumer_id or "").strip()
            or self._state.meta_get("consumer_id")
            or f"pc-{uuid.uuid4().hex[:16]}"
        )
        if self._state.meta_get("consumer_id") != self._consumer_id:
            self._state.meta_set("consumer_id", self._consumer_id)
        self._writer = writer or CandleSyncV2Writer(
            self._dir,
            security_category=security_category,
            fault_hook=fault_hook,
        )
        self._pull_limit = max(1, min(5000, int(pull_limit)))
        self._wait_timeout_s = max(0.5, min(15.0, float(wait_timeout_s)))
        self._reconcile_interval_s = max(1.0, float(reconcile_interval_s))
        self._full_identity_interval_s = max(0.0, float(full_identity_check_interval_s))
        self._lease_seconds = max(5, min(3600, int(lease_seconds)))
        self._max_drain_batches = max(1, int(max_drain_batches))
        self._flush_rows_total = max(1, int(flush_rows_total))
        self._max_rows_per_commit = max(1, int(max_rows_per_commit))
        self._ack_chunk_items = max(1, int(ack_chunk_items))
        self._fallback_interval_s = max(0.5, float(fallback_interval_s))
        self._bg_lock = threading.Lock()
        self._bg_stop = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self._lock_owned = False
        self._lease_owned = False
        self._worker_lock: SyncWorkerLock | None = None
        self._last_reconcile_at = 0.0
        self._last_full_identity_at = 0.0
        self._last_ec2_status: dict[str, Any] = {}
        self._last_status: dict[str, Any] = {}
        self._last_error = ""
        self._quarantined_total = 0
        self._quarantine_samples: list[dict[str, Any]] = []

    # ── lifecycle ────────────────────────────────────────────────────────

    def start_background_sync(self, *, interval_s: float = 5.0) -> None:
        """Start app-owned event-driven v2 sync loop (explicit opt-in only)."""
        with self._bg_lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._bg_stop.clear()
            poll_fallback = max(0.5, float(interval_s))

            def _loop() -> None:
                if self._bg_stop.wait(timeout=1.0):
                    return
                while not self._bg_stop.is_set():
                    if not self._lock_owned:
                        lock = try_acquire_sync_worker_lock(self._dir, owner="candle-sync-v2")
                        if lock is None:
                            self._write_status(
                                self._base_snapshot(
                                    collector_health="YIELDED",
                                    ok=False,
                                    error="Another candle sync worker is active",
                                )
                            )
                            if self._bg_stop.wait(timeout=5.0):
                                break
                            continue
                        self._worker_lock = lock
                        self._lock_owned = True
                    if not self._acquire_or_renew_lease(initial=True):
                        if self._bg_stop.wait(timeout=5.0):
                            break
                        continue
                    try:
                        self.sync_once()
                    except Exception as exc:  # noqa: BLE001
                        self._last_error = f"v2 sync cycle failed: {exc}"
                        logger.debug("v2 candle sync transient failure: %s", exc)
                    if self._bg_stop.is_set():
                        break
                    pending = self._state.snapshot().get("pending_by_state") or {}
                    retry_due = any(
                        int(pending.get(k) or 0) > 0 for k in ("PENDING", "VERIFIED", "FAILED")
                    )
                    delay = (
                        min(self._fallback_interval_s, self._wait_timeout_s)
                        if retry_due
                        else self._reconcile_interval_s
                    )
                    woke = False
                    if self._client is not None and callable(
                        getattr(self._client, "wait_for_delta", None)
                    ):
                        selected = self._resolve_symbols_silent()
                        cursors = {sym: self._state.get_cursor(sym) for sym in selected}
                        try:
                            wait_kwargs: dict[str, Any] = {
                                "symbols": list(selected),
                                "cursors": cursors,
                                "timeout_s": min(self._wait_timeout_s, delay),
                            }
                            waited = self._client.wait_for_delta(**wait_kwargs)
                            woke = bool(waited.get("woke"))
                        except Exception as exc:  # noqa: BLE001
                            self._last_error = f"Delta wait failed: {exc}"
                            woke = False
                            if self._bg_stop.wait(timeout=2.0):
                                break
                            continue
                    else:
                        if self._bg_stop.wait(timeout=min(delay, poll_fallback)):
                            break
                        woke = True
                    if woke:
                        continue
                    if retry_due:
                        continue
                    if self._bg_stop.wait(timeout=max(0.1, delay - self._wait_timeout_s)):
                        break

            thread = threading.Thread(
                target=_loop,
                name="vayren-candle-sync-v2",
                daemon=True,
            )
            self._bg_thread = thread
            thread.start()

    def stop_background_sync(self, *, timeout_s: float = 3.0) -> None:
        """Stop the v2 loop, release worker locks, and close pooled writer."""
        self._bg_stop.set()
        with self._bg_lock:
            thread = self._bg_thread
            self._bg_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        self._release_lease_if_owned()
        self._release_local_lock_if_owned()
        with contextlib.suppress(Exception):
            self._writer.close()
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()

    def close(self) -> None:
        self._release_lease_if_owned()
        self._release_local_lock_if_owned()
        with contextlib.suppress(Exception):
            self._writer.close()

    # ── lock/lease helpers ───────────────────────────────────────────────

    def _acquire_or_renew_lease(self, *, initial: bool = False) -> bool:
        if self._client is None or not callable(
            getattr(self._client, "acquire_worker_lease", None)
        ):
            return True
        try:
            res = self._client.acquire_worker_lease(
                consumer_id=self._consumer_id,
                mode="v2",
                lease_seconds=self._lease_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"EC2 worker lease failed: {exc}"
            return False
        if res.get("acquired"):
            self._lease_owned = True
            return True
        self._lease_owned = False
        holder = res.get("holder") if isinstance(res.get("holder"), dict) else {}
        self._last_error = (
            "EC2 sync worker busy: "
            f"{holder.get('consumer_id', 'unknown')} ({holder.get('mode', '')})"
        )
        if initial:
            self._write_status(
                self._base_snapshot(
                    collector_health="EC2_WORKER_BUSY",
                    ok=False,
                    error=self._last_error,
                )
            )
        return False

    def _release_lease_if_owned(self) -> None:
        if not self._lease_owned or self._client is None:
            self._lease_owned = False
            return
        self._lease_owned = False
        if not callable(getattr(self._client, "release_worker_lease", None)):
            return
        with contextlib.suppress(Exception):
            self._client.release_worker_lease(consumer_id=self._consumer_id)

    def _release_local_lock_if_owned(self) -> None:
        if not self._lock_owned:
            return
        self._lock_owned = False
        lock, self._worker_lock = self._worker_lock, None
        if lock is not None:
            with contextlib.suppress(Exception):
                lock.release()

    # ── symbol resolution / status ───────────────────────────────────────

    def _resolve_symbols_silent(self) -> tuple[str, ...]:
        with contextlib.suppress(Exception):
            res = resolve_live_universe(self._dir)
            if res.symbols:
                return tuple(res.symbols)
        return ()

    def read_status(self) -> dict[str, Any]:
        if self._last_status:
            return dict(self._last_status)
        path = v2_status_path(self._dir)
        if path.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        return self._base_snapshot(collector_health="IDLE", ok=True, error="")

    def _base_snapshot(self, *, collector_health: str, ok: bool, error: str = "") -> dict[str, Any]:
        return {
            "kind": "vayren.candle_sync_v2_status",
            "version": 2,
            "engine": "delta_v2",
            "ok": bool(ok),
            "complete": False,
            "data_dir": str(self._dir),
            "consumer_id": self._consumer_id,
            "collector_health": collector_health,
            "selected_symbols": [],
            "inserted_from_delta": 0,
            "verified_rows": 0,
            "identical_rows": 0,
            "conflict_rows": 0,
            "rejected_rows": 0,
            "acked_rows": 0,
            "ack_rejected_rows": 0,
            "pull_batches": 0,
            "last_error": str(error or ""),
            "last_cycle_at": "",
            "pending_by_state": {},
            "ack_outbox_pending": 0,
            "identity_invalidated_symbols": [],
            "symbol_errors": {},
            "ec2_status": {},
            "quarantined_count": self._quarantined_total,
            "quarantined_samples": list(self._quarantine_samples),
        }

    def _write_status(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(snapshot)
        self._last_status = payload
        with contextlib.suppress(OSError, ValueError):
            atomic_write_json(v2_status_path(self._dir), payload)
        return payload

    # ── ACK outbox ───────────────────────────────────────────────────────

    def _apply_ack_response(
        self,
        batch: Mapping[str, Any],
        response: Mapping[str, Any],
        now_naive: datetime,
    ) -> tuple[int, int, str]:
        """Apply an ACK response: mark only accepted rows ACKED, never rejected."""
        items = list(batch.get("items") or [])
        batch_id = str(batch.get("batch_id") or "")
        rejected_raw = response.get("rejected")
        rejected_list = rejected_raw if isinstance(rejected_raw, list) else []
        rejected_map: dict[tuple[str, str, int], str] = {}
        for entry in rejected_list:
            if not isinstance(entry, Mapping):
                continue
            key = (
                str(entry.get("symbol") or "").upper(),
                str(entry.get("candle_time") or ""),
                max(1, int(entry.get("revision") or 1)),
            )
            rejected_map[key] = str(entry.get("reason") or "rejected")
        now_iso = now_naive.isoformat()
        if not response.get("ok"):
            err = str(response.get("error") or "ACK rejected")
            item_rows = [dict(i) for i in items if isinstance(i, Mapping)]
            if item_rows:
                self._state.mark_pending_many(
                    item_rows,
                    "REJECTED",
                    detail=f"ack_rejected:{err}"[:200],
                    batch_id=batch_id,
                    now_iso=now_iso,
                )
            self._state.finish_outbox_batch(
                batch_id,
                state="REJECTED",
                response=dict(response),
                now_iso=now_iso,
            )
            return 0, len(item_rows), err
        try:
            declared_rejected = max(0, int(response.get("rejected_count") or 0))
        except (TypeError, ValueError):
            declared_rejected = 0
        if declared_rejected > len(rejected_map):
            err = "ACK response rejected list incomplete"
            item_rows = [dict(i) for i in items if isinstance(i, Mapping)]
            if item_rows:
                self._state.mark_pending_many(
                    item_rows,
                    "PENDING",
                    detail=err,
                    batch_id=batch_id,
                    now_iso=now_iso,
                )
            return 0, len(item_rows), err
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        rejected_rows: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            key = (
                str(item.get("symbol") or "").upper(),
                str(item.get("candle_time") or ""),
                max(1, int(item.get("revision") or 1)),
            )
            if key in rejected_map:
                reason = rejected_map[key]
                rejected.append(dict(item))
                rejected_rows.append(
                    {
                        "symbol": key[0],
                        "candle_time": key[1],
                        "revision": key[2],
                        "reason": reason,
                    }
                )
            else:
                accepted.append(dict(item))
        if accepted:
            self._state.mark_pending_many(
                accepted,
                "ACKED",
                batch_id=batch_id,
                now_iso=now_iso,
            )
        if rejected_rows:
            conflict_reasons = {
                "stale_revision",
                "conflicting_revision",
                "stale_or_unknown_event_id",
            }
            conflict_items = [r for r in rejected_rows if r["reason"] in conflict_reasons]
            other_items = [r for r in rejected_rows if r["reason"] not in conflict_reasons]
            if conflict_items:
                self._state.mark_pending_many(
                    conflict_items,
                    "CONFLICT",
                    detail="ack_rejected",
                    batch_id=batch_id,
                    now_iso=now_iso,
                )
            if other_items:
                self._state.mark_pending_many(
                    other_items,
                    "REJECTED",
                    detail="ack_rejected",
                    batch_id=batch_id,
                    now_iso=now_iso,
                )
        outbox_state = "ACKED"
        if rejected and not accepted:
            outbox_state = "REJECTED"
        elif rejected:
            outbox_state = "PARTIAL"
        self._state.finish_outbox_batch(
            batch_id,
            state=outbox_state,
            response=dict(response),
            now_iso=now_iso,
        )
        if accepted:
            by_sym: dict[str, str] = {}
            for item in accepted:
                sym = str(item.get("symbol") or "").upper()
                ts = str(item.get("candle_time") or "")
                if ts > by_sym.get(sym, ""):
                    by_sym[sym] = ts
            self._state.update_acked_stamps_batch(by_sym, now_iso=now_iso)
        return len(accepted), len(rejected), ""

    def _send_outbox(self, batch: Mapping[str, Any], now_naive: datetime) -> tuple[int, int, str]:
        if self._client is None or not callable(getattr(self._client, "ack_delta", None)):
            return 0, len(list(batch.get("items") or [])), "Client lacks ack_delta support"
        try:
            ack_fn = self._client.ack_delta
            kwargs: dict[str, Any] = {
                "batch_id": str(batch.get("batch_id") or ""),
                "items": list(batch.get("items") or []),
                "digest": str(batch.get("digest") or ""),
                "consumer_id": self._consumer_id,
                "ack_token": f"v2-{batch.get('batch_id', '')}",
            }
            if _supports_kwarg(ack_fn, "include_status"):
                kwargs["include_status"] = False
            response = ack_fn(**kwargs)
        except Exception as exc:  # noqa: BLE001
            return 0, len(list(batch.get("items") or [])), f"Delta ACK failed: {exc}"
        if not isinstance(response, Mapping):
            return 0, len(list(batch.get("items") or [])), "Delta ACK malformed response"
        return self._apply_ack_response(batch, response, now_naive)

    def _flush_outbox(self, now_naive: datetime) -> tuple[int, int, str]:
        accepted_total = 0
        rejected_total = 0
        for batch in self._state.list_outbox_pending():
            accepted, rejected, err = self._send_outbox(batch, now_naive)
            accepted_total += accepted
            rejected_total += rejected
            if err:
                return accepted_total, rejected_total, err
        return accepted_total, rejected_total, ""

    # ── main sync cycle ──────────────────────────────────────────────────

    def sync_once(self, *, now_ist: datetime | None = None) -> dict[str, Any]:
        """Run one bounded event-driven delta sync cycle."""
        now_naive = _to_naive_ist(now_ist)
        now_iso = now_naive.isoformat()
        cycle_t0 = time.perf_counter()
        local_lock_here: SyncWorkerLock | None = None
        lease_here = False
        sync_error = ""
        symbol_errors: dict[str, str] = {}
        identity_invalidated: list[str] = []
        inserted_total = 0
        verified_total = 0
        identical_total = 0
        conflict_total = 0
        rejected_total = 0
        acked_total = 0
        ack_rejected_total = 0
        pull_batches = 0
        ec2_reachable = bool(self._last_ec2_status)

        res = resolve_live_universe(self._dir)
        if res.state in (STATE_CORRUPT_CONFIG, STATE_OVER_CAPACITY):
            snap = self._base_snapshot(
                collector_health=(res.state),
                ok=False,
                error=res.error,
            )
            snap["last_cycle_at"] = now_iso
            return self._write_status(snap)
        selected = tuple(res.symbols)
        if not selected and res.state == STATE_MISSING_CONFIG and self._client is not None:
            with contextlib.suppress(Exception):
                raw_st = self._client.status()
                st = raw_st.get("status") if isinstance(raw_st.get("status"), dict) else raw_st
                remote_syms = (st.get("subscribed_symbols") if isinstance(st, dict) else ()) or ()
                if isinstance(remote_syms, list) and remote_syms:
                    selected = normalize_selected_symbols([str(s) for s in remote_syms])
                    if isinstance(st, dict):
                        self._last_ec2_status = dict(st)
                        ec2_reachable = bool(raw_st.get("ok", True))
        if not selected:
            snap = self._base_snapshot(
                collector_health="IDLE",
                ok=not bool(res.error),
                error=res.error,
            )
            snap.update(
                {
                    "last_cycle_at": now_iso,
                    "pending_by_state": self._state.snapshot().get("pending_by_state", {}),
                }
            )
            return self._write_status(snap)

        if not self._lock_owned:
            local_lock_here = try_acquire_sync_worker_lock(self._dir, owner="candle-sync-v2")
            if local_lock_here is None:
                snap = self._base_snapshot(
                    collector_health="YIELDED",
                    ok=False,
                    error="Another candle sync worker holds the local lock",
                )
                snap["selected_symbols"] = list(selected)
                snap["last_cycle_at"] = now_iso
                return self._write_status(snap)

        try:
            if self._client is None:
                sync_error = "EC2 buffer client unavailable"
            elif not self._lease_owned:
                lease_res_ok = self._acquire_or_renew_lease(initial=False)
                if not lease_res_ok:
                    snap = self._base_snapshot(
                        collector_health="EC2_WORKER_BUSY",
                        ok=False,
                        error=self._last_error,
                    )
                    snap["selected_symbols"] = list(selected)
                    snap["last_cycle_at"] = now_iso
                    return self._write_status(snap)
                lease_here = self._lease_owned
            else:
                if not self._acquire_or_renew_lease(initial=False):
                    self._lease_owned = False
                    snap = self._base_snapshot(
                        collector_health="EC2_WORKER_BUSY",
                        ok=False,
                        error=self._last_error,
                    )
                    snap["selected_symbols"] = list(selected)
                    snap["last_cycle_at"] = now_iso
                    return self._write_status(snap)

            # 1. Detect restored/replaced/modified local DBs and invalidate
            # stale verification checkpoints (never trust cursor over DB evidence).
            checkpoint_cache = self._state.get_checkpoints_batch(selected)
            for sym in selected:
                checkpoint_cache.setdefault(sym, _default_checkpoint(sym))
            full_check_due = (
                self._full_identity_interval_s <= 0
                or (time.monotonic() - self._last_full_identity_at)
                >= self._full_identity_interval_s
            )
            identity_refreshes: list[dict[str, Any]] = []
            for sym in selected:
                cp = checkpoint_cache[sym]
                db_path = store_path(self._dir, sym)
                current_stat = db_stat_identity(db_path)
                stored_identity = str(cp.get("db_identity") or "")
                if not stored_identity or not bool(cp.get("identity_valid")):
                    continue
                stat_changed = identity_stat_changed(stored_identity, current_stat)
                if not stat_changed and not full_check_due:
                    continue
                full_identity = compute_db_identity(db_path)
                if _identity_full_changed(stored_identity, full_identity):
                    self._state.invalidate_identity(
                        sym,
                        "Local DB full evidence mismatch (counts/watermarks/schema)",
                        now_iso=now_iso,
                    )
                    cp["last_event_id"] = 0
                    cp["db_identity"] = ""
                    cp["identity_valid"] = False
                    cp["identity_note"] = (
                        "Local DB full evidence mismatch (counts/watermarks/schema)"
                    )
                    identity_invalidated.append(sym)
                elif stat_changed:
                    # File stats moved but content evidence is unchanged (e.g. our
                    # own WAL checkpoint/close); refresh stat instead of invalidating.
                    refreshed = identity_json(full_identity)
                    cp["db_identity"] = refreshed
                    identity_refreshes.append(
                        {
                            "symbol": sym,
                            "event_id": 0,
                            "db_identity": refreshed,
                            "identity_valid": True,
                            "identity_note": "",
                        }
                    )
            if identity_refreshes:
                self._state.update_checkpoints_batch(identity_refreshes, now_iso=now_iso)
            if full_check_due:
                self._last_full_identity_at = time.monotonic()

            # 2. Retry any durable ACK outbox batches first (lost/partial ACK).
            if not sync_error:
                ack_acc, ack_rej, outbox_err = self._flush_outbox(now_naive)
                acked_total += ack_acc
                ack_rejected_total += ack_rej
                if outbox_err:
                    sync_error = outbox_err

            # 3. Low-frequency fallback reconciliation (detect missed events).
            now_mono = time.monotonic()
            reconcile_due = (now_mono - self._last_reconcile_at) >= self._reconcile_interval_s
            if reconcile_due and self._client is not None:
                self._last_reconcile_at = now_mono
                if callable(getattr(self._client, "reconcile_delta", None)):
                    try:
                        rec = self._client.reconcile_delta(
                            symbols=list(selected),
                            limit=self._pull_limit,
                            include_status=False,
                        )
                        if isinstance(rec, Mapping) and rec.get("ok"):
                            ec2_reachable = True
                            max_map = rec.get("max_event_id_by_symbol") or {}
                            if isinstance(max_map, Mapping):
                                for sym, mx in max_map.items():
                                    sym_u = str(sym).upper()
                                    if int(mx or 0) > self._state.get_cursor(sym_u):
                                        # Do not advance blindly; pull_delta will
                                        # replay durable events from the cursor.
                                        pass
                        else:
                            sync_error = str((rec or {}).get("error") or "Reconcile rejected")
                    except Exception as exc:  # noqa: BLE001
                        sync_error = f"Reconcile failed: {exc}"
                if callable(getattr(self._client, "status", None)):
                    with contextlib.suppress(Exception):
                        raw_st = self._client.status()
                        st = (
                            raw_st.get("status")
                            if isinstance(raw_st.get("status"), dict)
                            else raw_st
                        )
                        if isinstance(st, dict):
                            self._last_ec2_status = dict(st)
                            ec2_reachable = bool(raw_st.get("ok", ec2_reachable))

            # 4. Drain durable delta events + pending rows in bounded batches.
            #    Rows are gathered per symbol first and written in larger chunks:
            #    each symbol DB pays far fewer durable commits (fsync) per drain,
            #    while cursors still advance only after commit + verification.
            processed_legacy_keys: set[tuple[str, str, int]] = set()
            gathered_rev: dict[tuple[str, str], int] = {}
            queued: dict[str, dict[str, dict[str, Any]]] = {}
            queued_max_eid: dict[str, int] = {}
            queued_rows_total = 0
            if not sync_error and self._client is not None:
                for _batch_idx in range(self._max_drain_batches):
                    pull_batches += 1
                    cursors = {
                        sym: max(
                            int((checkpoint_cache.get(sym) or {}).get("last_event_id") or 0),
                            queued_max_eid.get(sym, 0),
                        )
                        for sym in selected
                    }
                    try:
                        pulled = self._client.pull_delta(
                            symbols=list(selected),
                            cursors=cursors,
                            limit=self._pull_limit,
                            include_pending=True,
                            include_status=False,
                        )
                    except Exception as exc:  # noqa: BLE001
                        sync_error = f"Delta pull failed: {exc}"
                        break
                    if not isinstance(pulled, Mapping) or not pulled.get("ok", True):
                        sync_error = str((pulled or {}).get("error") or "Delta pull rejected")
                        break
                    ec2_reachable = True
                    raw_rows = pulled.get("candles") or []
                    rows = [dict(r) for r in raw_rows if isinstance(r, Mapping)]
                    if not rows:
                        break
                    batch_id = f"pull-{uuid.uuid4().hex[:16]}"
                    pre_states = self._state.pending_states_for(rows)
                    self._state.record_pending_rows(
                        rows,
                        state="PENDING",
                        batch_id=batch_id,
                        now_iso=now_iso,
                    )
                    grouped: dict[str, list[dict[str, Any]]] = {}
                    for row in rows:
                        sym_u = str(row.get("symbol") or "").upper()
                        if sym_u:
                            grouped.setdefault(sym_u, []).append(row)
                    raw_max_map = pulled.get("max_event_id_by_symbol")
                    use_max_map = isinstance(raw_max_map, Mapping)
                    max_event_map = (
                        {str(k).upper(): max(0, int(v or 0)) for k, v in raw_max_map.items()}
                        if use_max_map
                        else {}
                    )
                    cp_only_updates: list[dict[str, Any]] = []
                    batch_advanced = False
                    ordered_syms = [s for s in selected if s in grouped] + [
                        s for s in grouped if s not in selected
                    ]
                    for sym in ordered_syms:
                        sym_rows = grouped.get(sym) or []
                        if not sym_rows:
                            continue
                        # Skip legacy pending rows already gathered this cycle and
                        # terminal conflict/rejected revisions (kept visible,
                        # never ACKed as verified).
                        fresh_rows: list[dict[str, Any]] = []
                        skipped_terminal = False
                        for row in sym_rows:
                            ts = str(row.get("candle_time") or "")
                            rev = max(1, int(row.get("revision") or 1))
                            key = (sym, ts, rev)
                            if int(row.get("event_id") or 0) <= 0 and key in processed_legacy_keys:
                                continue
                            pre = pre_states.get((sym, ts))
                            if (
                                pre is not None
                                and pre[0] == rev
                                and pre[1] in ("CONFLICT", "REJECTED")
                            ):
                                skipped_terminal = True
                                continue
                            # Unacked rows are returned by every pull until the
                            # deferred flush ACKs them; gather each revision once.
                            if rev <= gathered_rev.get((sym, ts), 0):
                                continue
                            fresh_rows.append(row)
                            gathered_rev[(sym, ts)] = rev
                            if int(row.get("event_id") or 0) <= 0:
                                processed_legacy_keys.add(key)
                        if not fresh_rows:
                            if skipped_terminal:
                                max_eid_skip = int(max_event_map.get(sym) or 0)
                                if max_eid_skip > int(cursors.get(sym, 0)):
                                    cp_skip = checkpoint_cache.get(sym) or _default_checkpoint(sym)
                                    cp_only_updates.append(
                                        {
                                            "symbol": sym,
                                            "event_id": max_eid_skip,
                                            "local_stamp": "",
                                            "acked_stamp": "",
                                            "db_identity": "",
                                            "identity_valid": bool(cp_skip.get("identity_valid")),
                                            "identity_note": str(
                                                cp_skip.get("identity_note") or ""
                                            ),
                                        }
                                    )
                                    batch_advanced = True
                            continue
                        max_eid = (
                            int(max_event_map.get(sym) or 0)
                            if use_max_map
                            else max(int(r.get("event_id") or 0) for r in fresh_rows)
                        )
                        bucket = queued.setdefault(sym, {})
                        bucket_before = len(bucket)
                        for row in fresh_rows:
                            ts = str(row.get("candle_time") or "")
                            prev = bucket.get(ts)
                            rev = max(1, int(row.get("revision") or 1))
                            if prev is None or rev >= max(1, int(prev.get("revision") or 1)):
                                # Keep only fields the writer needs: bounded RAM.
                                bucket[ts] = {
                                    "symbol": sym,
                                    "candle_time": ts,
                                    "open": row.get("open"),
                                    "high": row.get("high"),
                                    "low": row.get("low"),
                                    "close": row.get("close"),
                                    "volume": row.get("volume"),
                                    "revision": rev,
                                    "event_id": int(row.get("event_id") or 0),
                                    "source": str(row.get("source") or ""),
                                }
                        queued_rows_total += len(bucket) - bucket_before
                        queued_max_eid[sym] = max(queued_max_eid.get(sym, 0), max_eid)
                        batch_advanced = True
                    # Advance cursors for symbols whose only fetched event rows
                    # referenced deleted EC2 buffer rows (no historical backfill).
                    for sym, max_eid_only in max_event_map.items():
                        if sym in grouped:
                            continue
                        if max_eid_only <= int(cursors.get(sym, 0)):
                            continue
                        cp_only = checkpoint_cache.get(sym) or _default_checkpoint(sym)
                        cp_only_updates.append(
                            {
                                "symbol": sym,
                                "event_id": max_eid_only,
                                "local_stamp": "",
                                "acked_stamp": "",
                                "db_identity": "",
                                "identity_valid": bool(cp_only.get("identity_valid")),
                                "identity_note": str(cp_only.get("identity_note") or ""),
                            }
                        )
                        queued_max_eid[sym] = max(queued_max_eid.get(sym, 0), max_eid_only)
                        batch_advanced = True
                    if cp_only_updates:
                        self._state.update_checkpoints_batch(cp_only_updates, now_iso=now_iso)
                    if queued_rows_total >= self._flush_rows_total:
                        deltas, flush_err = self._flush_queued(
                            queued,
                            queued_max_eid,
                            selected=selected,
                            now_naive=now_naive,
                            now_iso=now_iso,
                            symbol_errors=symbol_errors,
                            checkpoint_cache=checkpoint_cache,
                        )
                        inserted_total += deltas["inserted"]
                        verified_total += deltas["verified"]
                        identical_total += deltas["identical"]
                        conflict_total += deltas["conflicts"]
                        rejected_total += deltas["rejected"]
                        acked_total += deltas["acked"]
                        ack_rejected_total += deltas["ack_rejected"]
                        queued_rows_total = 0
                        if flush_err:
                            sync_error = flush_err
                            break
                    if not pulled.get("has_more"):
                        break
                    if not batch_advanced:
                        break
                if queued:
                    deltas, flush_err = self._flush_queued(
                        queued,
                        queued_max_eid,
                        selected=selected,
                        now_naive=now_naive,
                        now_iso=now_iso,
                        symbol_errors=symbol_errors,
                        checkpoint_cache=checkpoint_cache,
                    )
                    inserted_total += deltas["inserted"]
                    verified_total += deltas["verified"]
                    identical_total += deltas["identical"]
                    conflict_total += deltas["conflicts"]
                    rejected_total += deltas["rejected"]
                    acked_total += deltas["acked"]
                    ack_rejected_total += deltas["ack_rejected"]
                    if flush_err and not sync_error:
                        sync_error = flush_err
        finally:
            if lease_here:
                self._release_lease_if_owned()
            if local_lock_here is not None:
                with contextlib.suppress(Exception):
                    local_lock_here.release()

        state_snap = self._state.snapshot()
        pending_by_state = dict(state_snap.get("pending_by_state") or {})
        storage_blocked = bool(self._last_ec2_status.get("storage_blocked", False))
        unresolved = any(
            int(pending_by_state.get(k) or 0) > 0
            for k in ("PENDING", "VERIFIED", "CONFLICT", "REJECTED", "FAILED")
        )
        if storage_blocked:
            health = "STORAGE_BLOCKED"
        elif sync_error and not ec2_reachable:
            health = "OFFLINE"
        elif (
            sync_error
            or symbol_errors
            or unresolved
            or (not ec2_reachable and self._client is not None)
        ):
            health = "DEGRADED"
        else:
            health = "HEALTHY"
        ok = health not in ("STORAGE_BLOCKED", "OFFLINE") and not sync_error
        complete = health == "HEALTHY" and not unresolved and not symbol_errors
        if not sync_error and not symbol_errors:
            self._last_error = ""
        else:
            self._last_error = sync_error or next(iter(symbol_errors.values()), "")
        snapshot = self._base_snapshot(
            collector_health=health,
            ok=ok,
            error=self._last_error,
        )
        snapshot.update(
            {
                "complete": complete,
                "selected_symbols": list(selected),
                "inserted_from_delta": inserted_total,
                "verified_rows": verified_total,
                "identical_rows": identical_total,
                "conflict_rows": conflict_total,
                "rejected_rows": rejected_total,
                "acked_rows": acked_total,
                "ack_rejected_rows": ack_rejected_total,
                "pull_batches": pull_batches,
                "last_cycle_at": now_iso,
                "cycle_seconds": round(time.perf_counter() - cycle_t0, 4),
                "pending_by_state": pending_by_state,
                "ack_outbox_pending": int(state_snap.get("ack_outbox_pending") or 0),
                "identity_invalidated_symbols": identity_invalidated,
                "symbol_errors": dict(symbol_errors),
                "ec2_status": dict(self._last_ec2_status),
                "ec2_reachable": ec2_reachable,
                "quarantined_count": self._quarantined_total,
                "quarantined_samples": list(self._quarantine_samples),
            }
        )
        return self._write_status(snapshot)

    def _flush_queued(
        self,
        queued: dict[str, dict[str, dict[str, Any]]],
        queued_max_eid: dict[str, int],
        *,
        selected: Sequence[str],
        now_naive: datetime,
        now_iso: str,
        symbol_errors: dict[str, str],
        checkpoint_cache: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, int], str]:
        """Write gathered per-symbol rows in bounded durable chunks, then ACK.

        One commit per symbol chunk (instead of per pull batch) keeps the
        store write lock short while cutting fsync counts by orders of
        magnitude. Cursors advance only after the final chunk committed and
        read-back verification succeeded.
        """
        deltas = {
            "inserted": 0,
            "verified": 0,
            "identical": 0,
            "conflicts": 0,
            "rejected": 0,
            "acked": 0,
            "ack_rejected": 0,
        }
        if not queued:
            return deltas, ""
        sym_order = [s for s in selected if s in queued] + [s for s in queued if s not in selected]
        ack_items: list[dict[str, Any]] = []
        cp_updates: list[dict[str, Any]] = []
        health_ok: list[tuple[str, str]] = []
        health_err: list[tuple[str, str]] = []
        verified_all: list[dict[str, Any]] = []
        conflict_all: list[dict[str, Any]] = []
        rejected_all: list[dict[str, Any]] = []
        for sym in sym_order:
            bucket = queued.pop(sym, None) or {}
            max_eid = int(queued_max_eid.pop(sym, 0))
            if not bucket:
                continue
            cp = checkpoint_cache.get(sym) or _default_checkpoint(sym)
            stored_identity = str(cp.get("db_identity") or "")
            identity_valid = bool(cp.get("identity_valid"))
            db_path = store_path(self._dir, sym)
            rows_sorted = sorted(bucket.values(), key=lambda r: str(r["candle_time"]))
            chunks = [
                rows_sorted[i : i + self._max_rows_per_commit]
                for i in range(0, len(rows_sorted), self._max_rows_per_commit)
            ]
            for ci, chunk in enumerate(chunks):
                final_chunk = ci == len(chunks) - 1
                try:
                    outcome: WriteOutcome = self._writer.write_symbol_rows(
                        sym,
                        chunk,
                        now_naive=now_naive,
                        source_label="ec2_delta",
                    )
                except Exception as exc:  # noqa: BLE001
                    outcome = WriteOutcome(
                        symbol=sym,
                        error=f"Local writer failed: {exc}",
                    )
                deltas["inserted"] += outcome.inserted
                deltas["identical"] += outcome.identical
                verified_rows = [dict(r) for r in outcome.verified_rows]
                deltas["verified"] += len(verified_rows)
                if verified_rows:
                    verified_all.extend(verified_rows)
                    for vr in verified_rows:
                        ack_items.append(
                            {
                                "symbol": sym,
                                "candle_time": str(vr["candle_time"]),
                                "revision": max(1, int(vr.get("revision") or 1)),
                                "event_id": int(vr.get("event_id") or 0),
                            }
                        )
                if outcome.conflicts:
                    deltas["conflicts"] += len(outcome.conflicts)
                    conflict_all.extend(dict(c) for c in outcome.conflicts)
                    symbol_errors[sym] = f"conflict_count={len(outcome.conflicts)}"
                if outcome.rejected:
                    deltas["rejected"] += len(outcome.rejected)
                    rejected_all.extend(dict(r) for r in outcome.rejected)
                if outcome.error:
                    symbol_errors[sym] = outcome.error
                    health_err.append((sym, outcome.error))
                    self._state.mark_pending_many(
                        chunk,
                        "PENDING",
                        detail=outcome.error,
                        now_iso=now_iso,
                    )
                elif not outcome.conflicts and not outcome.rejected:
                    health_ok.append(
                        (
                            sym,
                            max(
                                (str(vr["candle_time"]) for vr in verified_rows),
                                default="",
                            ),
                        )
                    )
                if stored_identity and identity_valid and not outcome.error:
                    new_identity = merge_identity_after_write(
                        stored_identity,
                        db_path,
                        inserted=outcome.inserted,
                        stamps=[str(vr["candle_time"]) for vr in verified_rows],
                        inserted_rows=[
                            vr for vr in verified_rows if str(vr.get("status") or "") == "inserted"
                        ],
                    )
                elif not outcome.error:
                    new_identity = identity_json(compute_db_identity(db_path))
                else:
                    new_identity = (
                        merge_identity_stat(stored_identity, db_path) if stored_identity else ""
                    )
                cp_updates.append(
                    {
                        "symbol": sym,
                        "event_id": max_eid if (final_chunk and not outcome.error) else 0,
                        "local_stamp": max(
                            (str(vr["candle_time"]) for vr in verified_rows),
                            default="",
                        ),
                        "acked_stamp": "",
                        "db_identity": new_identity,
                        "identity_valid": identity_valid if outcome.error else True,
                        "identity_note": "" if not outcome.error else "write pending",
                    }
                )
                if outcome.error:
                    break
                stored_identity = new_identity
                identity_valid = True
        # Batch pending-state transitions: one durable transaction per state.
        if verified_all:
            self._state.mark_pending_many(verified_all, "VERIFIED", now_iso=now_iso)
        if conflict_all:
            self._state.mark_pending_many(
                conflict_all,
                "CONFLICT",
                detail="conflict_kept_local",
                now_iso=now_iso,
            )
        if rejected_all:
            self._state.mark_pending_many(
                rejected_all,
                "REJECTED",
                detail="local_validation_rejected",
                now_iso=now_iso,
            )
        # Durable ACK outbox chunks first, then send; failures stay queued.
        outboxes: list[dict[str, Any]] = []
        for start in range(0, len(ack_items), self._ack_chunk_items):
            chunk_items = ack_items[start : start + self._ack_chunk_items]
            outbox_id = f"ack-{uuid.uuid4().hex[:20]}"
            outboxes.append(
                self._state.create_outbox_batch(outbox_id, chunk_items, now_iso=now_iso)
            )
        ack_err = ""
        for outbox in outboxes:
            accepted, rejected, err = self._send_outbox(outbox, now_naive)
            deltas["acked"] += accepted
            deltas["ack_rejected"] += rejected
            if err:
                ack_err = err
                break
            if rejected > 0:
                symbol_errors.setdefault("_ack", f"ack_rejected_count={rejected}")
        if cp_updates:
            self._state.update_checkpoints_batch(cp_updates, now_iso=now_iso)
            for item in cp_updates:
                sym_u = str(item.get("symbol") or "").upper()
                cur = dict(checkpoint_cache.get(sym_u) or _default_checkpoint(sym_u))
                cur["last_event_id"] = max(
                    int(cur.get("last_event_id") or 0),
                    int(item.get("event_id") or 0),
                )
                if str(item.get("db_identity") or ""):
                    cur["db_identity"] = str(item["db_identity"])
                cur["identity_valid"] = bool(item.get("identity_valid"))
                cur["identity_note"] = str(item.get("identity_note") or "")
                checkpoint_cache[sym_u] = cur
        if health_ok or health_err:
            self._state.update_symbol_health_batch(
                successes=health_ok,
                errors=health_err,
                now_iso=now_iso,
            )
        return deltas, ack_err


__all__ = ["CandleSyncV2Service"]
