"""Composition service for the preserved historical download engine.

It owns no download logic: it runs ``data.historical_download_engine`` on a
worker thread, feeds it the UI's symbol/interval choice through the engine's
own ``symbols.csv`` input, captures its existing log lines for the UI and
projects the exact ``download`` snapshot section the Slint console consumes.
"""

from __future__ import annotations

import csv
import logging
import os
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.download_universe_service import DownloadUniverseService
from data import download_schema_compat as schema_compat
from data import historical_download_engine as engine_module

# Display interval -> the Kite interval id the preserved engine expects in
# symbols.csv (INTERVAL_LABEL in the original file).
_DISPLAY_TO_KITE = {
    "1m": "minute",
    "5m": "5minute",
    "15m": "15minute",
    "30m": "30minute",
    "1h": "60minute",
}

_QUICK_DAYS = {"1M": 30, "3M": 90, "6M": 180, "1Y": 365, "MAX": 3650}

# Display-only coverage reads one SQLite file per symbol. Opening hundreds of
# 8 MB DBs on every snapshot took ~55 s for a 3,143-symbol Select All, so the
# panel samples a bounded, clearly-labelled set; the preserved engine still
# derives FULL coverage itself before downloading anything.
_COVERAGE_SAMPLE_LIMIT = 8

_ENGINE_LOG_TAGS = frozenset(
    {
        "HISTDL",
        "FETCH",
        "QUEUE",
        "SCANNER",
        "SWEEP",
        "CLEANUP",
        "CANDLEDB",
        "AUTH",
        "MIGRATION",
        "1M",
        "3M",
        "5M",
        "10M",
        "15M",
        "30M",
        "1H",
        "1D",
    }
)


class _LogCapture(logging.Handler):
    """Forward the engine's own log lines; no engine logging is rewritten."""

    def __init__(self, sink: Callable[[str], None]) -> None:
        super().__init__(level=logging.INFO)
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self._sink(record.getMessage())


class HistoricalDownloadService:
    def __init__(
        self,
        data_dir: str,
        broker_manager: Any,
        *,
        universe_service: DownloadUniverseService | None = None,
    ) -> None:
        self._data_dir = str(data_dir)
        self._broker_manager = broker_manager
        self._lock = threading.RLock()
        # The authoritative NSE instrument master is the ONLY symbol source.
        # Candle DBs are a separate coverage fact, never the download universe.
        self._universe_service = universe_service or DownloadUniverseService(data_dir)
        self._universe: list[str] = []
        self._selected: list[str] = []
        self._universe_source = ""
        self._universe_error = ""
        self._coverage_cache: dict[str, tuple[int, int, tuple[str, str] | None]] = {}
        self._interval_items: list[str] = list(_DISPLAY_TO_KITE)
        self._interval = "15m"
        self._from_display = ""
        self._to_display = ""
        self._busy = False
        self._chunks = 0
        self._log: deque[str] = deque(maxlen=200)
        self._status: dict[str, Any] = self._empty_status()
        # SYSTEM UI is the ONLY broker authority. No selector state is kept here.
        self._broker_id = ""
        self._broker_block = ""
        self._broker_aborted = False
        self._last_error = ""
        self._market_open_msg = ""
        self._all_complete = False
        self._committed_rows = 0
        self._has_structured_events = False
        self._text_chunk_rows: dict[tuple[str, str], int] = {}
        self._known_symbols: set[str] = set()
        self._run_started_monotonic = 0.0
        self._engine_print_original: Any = None
        self._engine_print_had_attr = False
        self._monitor_stop = threading.Event()
        self._cancel = threading.Event()
        self._engine: Any = None
        self._thread: threading.Thread | None = None
        self._progress: Callable[[dict[str, Any]], None] | None = None
        self._capture: _LogCapture | None = None

    # ── setup ────────────────────────────────────────────────────────────────

    def set_progress_emitter(self, emitter: Callable[[dict[str, Any]], None] | None) -> None:
        self._progress = emitter

    def refresh_universe(self, symbols: list[str]) -> list[str]:
        """Adopt the authoritative NSE universe, pruning only stale choices.

        Availability never implies selection: existing selections are kept only
        when they are still an eligible NSE equity, and nothing is auto-selected.
        """
        universe = sorted({str(item).strip().upper() for item in symbols if str(item).strip()})
        with self._lock:
            if universe != self._universe:
                allowed = set(universe)
                self._universe = universe
                self._selected = [symbol for symbol in self._selected if symbol in allowed]
        return universe

    def refresh_universe_from_catalog(self) -> list[str]:
        """Re-read the NSE instrument master (never the candle DB inventory).

        A failed refresh with no usable catalog is reported but never wipes a
        previously authoritative universe or its selections.
        """
        snap = self._universe_service.snapshot()
        with self._lock:
            self._universe_source = snap.source
            self._universe_error = snap.error
            if not snap.symbols:
                return list(self._universe)
        return self.refresh_universe(list(snap.symbols))

    def _candle_symbols(self) -> set[str]:
        """Which eligible symbols already have a candle DB (coverage only).

        Legacy EC2 DBs exist as both ``SYM.db`` and ``NSESYM.db``; both map to
        the same authoritative symbol so duplicates can never inflate counts.
        """
        allowed = set(self._universe)
        found: set[str] = set()
        try:
            paths = list(Path(self._data_dir).glob("*.db"))
        except OSError:
            return found
        for path in paths:
            name = path.stem.upper()
            candidates = [name]
            if name.startswith("NSE:"):
                candidates.append(name[4:])
            elif name.startswith("NSE") and len(name) > 3:
                candidates.append(name[3:])
            if name.endswith("-EQ"):
                candidates.append(name[:-3])
            for candidate in candidates:
                if candidate in allowed:
                    found.add(candidate)
                    break
        return found

    def _connected_broker(self) -> str:
        """Resolve the authoritative SYSTEM broker; never fall back/switch."""
        manager = self._broker_manager
        if manager is None:
            raise RuntimeError("Connect broker in SYSTEM")
        try:
            snapshot = manager.snapshot() or {}
            broker_id = str(snapshot.get("active_broker") or "").strip()
            if not broker_id or broker_id == "paper":
                raise RuntimeError("Connect broker in SYSTEM")
            if not manager.is_connected(broker_id):
                raise RuntimeError(f"Connect broker in SYSTEM — {broker_id} is disconnected")
            get_session = getattr(manager, "get_session_snapshot", None)
            if not callable(get_session):
                raise RuntimeError(
                    f"Broker {broker_id} is selected but not authenticated in SYSTEM"
                )
            raw_session = get_session(broker_id) or {}
            session = raw_session if isinstance(raw_session, dict) else {}
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Connect broker in SYSTEM — broker state unavailable") from None
        state = str(session.get("state") or "").strip()
        auth_valid = session.get("auth_valid")
        # ``auth_valid`` is the unified session's authority (DEGRADED keeps it
        # true: REST history still works while a websocket leg recovers).
        if auth_valid is False or (
            auth_valid is None and state and state not in ("CONNECTED", "DEGRADED")
        ):
            raise RuntimeError(f"Broker {broker_id} is selected but not authenticated in SYSTEM")
        return broker_id

    def refresh_broker_state(self) -> str:
        """Re-read SYSTEM on every snapshot so a switch/disconnect is visible."""
        try:
            broker_id = self._connected_broker()
        except RuntimeError as exc:
            with self._lock:
                self._broker_id = ""
                self._broker_block = str(exc)
            return ""
        with self._lock:
            self._broker_id = broker_id
            self._broker_block = ""
        return broker_id

    def _watch_broker(self, broker_id: str) -> None:
        """Abort ONLY on a sustained, authoritative SYSTEM broker loss or switch.

        A desktop reconnect or an unrelated SYSTEM snapshot refresh must not
        cancel a healthy download. This watcher uses the manager's read-only
        state (no session-refresh side effects) and requires three consecutive
        unhealthy checks before touching the engine's own abort flag.
        """
        misses = 0
        last_reason = "SYSTEM broker changed or disconnected - download stopped"
        expected_broker = broker_id.strip().lower()
        while not self._monitor_stop.wait(1.0):
            healthy = False
            reason = "SYSTEM broker changed or disconnected - download stopped"
            try:
                manager = self._broker_manager
                if manager is not None:
                    snap = manager.snapshot() or {}
                    active = str(snap.get("active_broker") or "").strip().lower()
                    if active != expected_broker:
                        reason = (
                            f"SYSTEM broker changed or disconnected "
                            f"(active broker switched from {broker_id} to {active or 'none'})"
                        )
                    elif manager.is_connected(broker_id):
                        get_sess = getattr(manager, "get_session_snapshot", None)
                        sess = get_sess(broker_id) if callable(get_sess) else None
                        if isinstance(sess, dict) and sess.get("auth_valid") is False:
                            reason = (
                                "SYSTEM broker changed or disconnected "
                                f"({broker_id} authentication expired)"
                            )
                        else:
                            state = manager.state(broker_id) or {}
                            status = state.get("status")
                            text = getattr(status, "value", str(status or ""))
                            healthy = text in (
                                "CONNECTED",
                                "LIVE_READY",
                                "MARKET_DATA_NOT_READY",
                                "EXECUTION_NOT_READY",
                            )
            except Exception:  # noqa: BLE001 - fail closed, but only after repeats
                healthy = False
            if healthy:
                misses = 0
                continue
            misses += 1
            last_reason = reason
            if misses < 3:
                continue
            with self._lock:
                self._broker_aborted = True
                self._broker_block = last_reason
                if self._engine is not None:
                    self._engine._abort = True
            self._note(f"{last_reason} - download stopping safely.")
            return

    # ── engine driver ────────────────────────────────────────────────────────

    def _write_symbols_csv(self) -> None:
        path = engine_module.SYMBOLS_CSV
        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["trading_symbol", "interval"])
            writer.writeheader()
            for symbol in self._selected:
                writer.writerow(
                    {
                        "trading_symbol": symbol,
                        "interval": _DISPLAY_TO_KITE.get(self._interval, "15minute"),
                    }
                )

    def _note(self, line: str) -> None:
        with self._lock:
            self._log.append(line)
        if self._progress is not None:
            self._progress({"kind": "log", "line": line})

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._busy:
                return {"ok": False, "reason": "A download is already running."}
            if not self._selected:
                return {"ok": False, "reason": "Select at least one stock first."}
            try:
                broker_id = self._connected_broker()
            except Exception as exc:
                self._broker_block = str(exc)
                self._status = self._empty_status()
                self._status["mode"] = "failed"
                self._status["error_line"] = str(exc)
                return {"ok": False, "reason": str(exc)}
            self._broker_block = ""

            # Configuration injection only: the engine's CODE is untouched.
            # Using VAYREN's resolved data dir makes the UI and engine read the
            # same per-symbol candle DBs (legacy local default is preserved by
            # the engine when no data dir is supplied).
            engine_module.DATA_FOLDER = self._data_dir
            engine_module.LOCK_FILE = os.path.join(self._data_dir, "hist_engine.lock")
            engine_module.SYMBOLS_CSV = os.path.join(self._data_dir, "symbols.csv")
            engine_module.configure_broker_context(self._broker_manager, self._data_dir)
            # Legacy candle DBs predate the boundary columns the engine reads.
            # Repair in place (with a one-time backup) BEFORE the engine opens
            # them; the preserved engine itself is untouched.
            migration = schema_compat.ensure_download_schema(self._data_dir)
            if migration["repaired"] or migration["failed"]:
                self._note(
                    "Database compatibility: "
                    f"{len(migration['repaired'])} DB(s) migrated, "
                    f"{len(migration['failed'])} failed."
                )
            self._write_symbols_csv()

            self._cancel.clear()
            self._chunks = 0
            self._last_error = ""
            self._market_open_msg = ""
            self._all_complete = False
            self._committed_rows = 0
            self._has_structured_events = False
            self._text_chunk_rows.clear()
            self._known_symbols = {s.strip().upper() for s in self._selected if s.strip()}
            self._run_started_monotonic = time.monotonic()
            self._busy = True
            self._log.clear()
            self._status = self._empty_status()
            first_sym = self._selected[0] if self._selected else ""
            init_cov = (
                self._db_actual_bounds_str(first_sym)
                if len(self._selected) == 1 and first_sym
                else "Derived per symbol from candle DB"
            )
            broker_label = broker_id.upper()
            init_range = (
                f"{engine_module.target_start_dt().date().isoformat()} → "
                f"{datetime.now().date().isoformat()}"
            )
            run_sym = first_sym if len(self._selected) == 1 else ", ".join(self._selected[:6])
            self._status.update(
                {
                    "mode": "running",
                    "run_broker": broker_label,
                    "run_status": "Downloading",
                    "run_symbol": run_sym,
                    "run_interval": self._interval,
                    "run_range": init_range,
                    "run_chunk": "Preparing…",
                    "run_rows": "0",
                    "run_coverage": init_cov,
                    "progress_note": f"Starting Mode 1 download via {broker_label}…",
                }
            )
            engine = engine_module.HistoricalDownloadEngine()
            if hasattr(engine, "set_event_callback"):
                engine.set_event_callback(self._on_engine_event)
            self._engine = engine
            self._broker_aborted = False
            self._monitor_stop.clear()
            self._capture = _LogCapture(self._on_engine_log)
            engine_module.log.addHandler(self._capture)
            # Capture engine console output at the module boundary only
            # (never by replacing global stdout, which is the backend's IPC).
            engine_mod: Any = engine_module
            self._engine_print_had_attr = hasattr(engine_mod, "print")
            self._engine_print_original = getattr(engine_mod, "print", None)

            def _engine_print(*args: Any, **_kwargs: Any) -> None:
                self._on_engine_log(" ".join(str(part) for part in args))

            engine_mod.print = _engine_print

            def _run() -> None:
                monitor = threading.Thread(
                    target=self._watch_broker,
                    args=(broker_id,),
                    name="historical-download-broker-watch",
                    daemon=True,
                )
                monitor.start()
                try:
                    engine.run()
                    if self._broker_aborted:
                        self._finish("failed", self._broker_block)
                    elif self._market_open_msg:
                        self._finish("failed", self._market_open_msg)
                    elif self._cancel.is_set():
                        msg = (
                            f"Download cancelled by user — {self._committed_rows:,} "
                            "committed candle(s) saved in DB."
                        )
                        self._finish("failed", msg)
                    elif getattr(engine, "_abort", False):
                        reason = self._last_error or "Engine aborted before completion"
                        self._finish("failed", reason)
                    elif self._all_complete:
                        self._populate_complete_stats()
                        self._finish("complete", "Download complete")
                    else:
                        reason = self._last_error or "Engine finished without completion proof"
                        self._finish("failed", reason)
                except Exception as exc:  # engine already logs its own failure
                    self._finish("failed", str(exc))
                finally:
                    self._monitor_stop.set()
                    engine_mod: Any = engine_module
                    if self._engine_print_had_attr:
                        engine_mod.print = self._engine_print_original
                    elif hasattr(engine_mod, "print"):
                        delattr(engine_mod, "print")

            self._thread = threading.Thread(target=_run, name="historical-download", daemon=True)
            self._thread.start()
            return {"ok": True, "broker": broker_id}

    def _db_actual_bounds_str(self, symbol: str) -> str:
        """Read actual MIN(candle_time)/MAX(candle_time) directly from the candle DB."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            return "No candles in DB yet"
        candidates = [
            os.path.join(self._data_dir, f"{re.sub(r'[^A-Za-z0-9_]', '', sym)}.db"),
            os.path.join(self._data_dir, f"{re.sub(r'[^A-Za-z0-9_-]', '', sym)}.db"),
        ]
        path = next((p for p in candidates if os.path.isfile(p)), "")
        if not path:
            return "No candles in DB yet"
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            raw = conn.execute(
                "SELECT MIN(candle_time), MAX(candle_time), COUNT(*) FROM ohlcv"
            ).fetchone()
            if not raw or not raw[2] or not raw[0] or not raw[1]:
                return "No candles in DB yet"
            return f"{str(raw[0])[:16]} → {str(raw[1])[:16]}"
        except sqlite3.Error:
            return "No candles in DB yet"
        finally:
            if conn is not None:
                conn.close()

    def _populate_complete_stats(self) -> None:
        with self._lock:
            elapsed_s = max(0.0, time.monotonic() - self._run_started_monotonic)
            mins, secs = divmod(int(elapsed_s), 60)
            sym = self._status.get("run_symbol") or (self._selected[0] if self._selected else "")
            cov = (
                self._db_actual_bounds_str(sym)
                if sym and "," not in str(sym)
                else self._status.get("run_coverage", "")
            )
            if cov and sym and "," not in str(sym):
                self._status["run_coverage"] = cov
            self._status["complete_status"] = "Download complete"
            self._status["complete_rows"] = f"{self._committed_rows:,} new candle(s)"
            self._status["complete_coverage"] = cov or "No candles in DB yet"
            self._status["complete_duration"] = f"{mins:02d}:{secs:02d}"
            self._status["complete_size"] = f"~{self._committed_rows * 64 / 1024:.1f} KB"

    def _on_engine_event(self, event: dict[str, Any]) -> None:
        """Consume structured facts emitted directly by the download engine."""
        kind = str(event.get("type") or "")
        with self._lock:
            if kind == "market_open":
                msg = str(event.get("message") or "Market is open — historical download disabled.")
                self._market_open_msg = msg
                self._last_error = msg
                self._status["run_status"] = "Blocked (Market Open)"
                self._status["progress_note"] = msg
                return
            self._has_structured_events = True
            if kind == "broker_ready":
                broker = str(event.get("broker") or "").strip().upper()
                if broker:
                    self._status["run_broker"] = broker
            elif kind == "job_start":
                broker = str(event.get("broker") or "").strip().upper()
                if broker:
                    self._status["run_broker"] = broker
                sym = str(event.get("symbol") or "").strip()
                if sym:
                    self._status["run_symbol"] = sym
                iv = str(event.get("interval") or "").strip()
                if iv:
                    self._status["run_interval"] = iv
                from_d = str(event.get("from_date") or "")
                to_d = str(event.get("to_date") or "")
                reason = str(event.get("reason") or "")
                suffix = f" ({reason})" if reason else ""
                self._status["run_range"] = f"{from_d} → {to_d}{suffix}"
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                self._status["run_coverage"] = (
                    f"{earliest} → {latest}" if (earliest and latest) else "No candles in DB yet"
                )
                self._status["run_status"] = "Downloading"
            elif kind == "chunk_start":
                sym = str(event.get("symbol") or self._status.get("run_symbol") or "")
                iv = str(event.get("interval") or self._status.get("run_interval") or "")
                n = int(event.get("chunk") or 1)
                tot = max(1, int(event.get("total_chunks") or 1))
                from_d = str(event.get("from_date") or "")
                to_d = str(event.get("to_date") or "")
                if sym:
                    self._status["run_symbol"] = sym
                if iv:
                    self._status["run_interval"] = iv
                self._status["run_status"] = "Downloading"
                self._status["run_chunk"] = f"{n:02d}/{tot:02d} · {from_d} → {to_d}"
                self._status["progress_note"] = (
                    f"Requesting {sym} [{iv}] chunk {n:02d}/{tot:02d} ({from_d} → {to_d})"
                )
            elif kind == "waiting_retry":
                retry_at = str(event.get("retry_at") or "").strip()
                retry_after = event.get("retry_after_s")
                msg = str(event.get("message") or "").strip()
                if retry_at:
                    status_txt = f"Waiting to retry ({retry_at})"
                elif retry_after is not None:
                    status_txt = f"Waiting to retry (in {retry_after}s)"
                else:
                    status_txt = "Waiting to retry"
                self._status["run_status"] = status_txt
                self._status["progress_note"] = msg or status_txt
            elif kind == "chunk_done":
                new_rows = int(event.get("new_rows") or 0)
                self._committed_rows += new_rows
                self._status["run_status"] = "Downloading"
                self._status["run_rows"] = f"{self._committed_rows:,}"
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                self._status["run_coverage"] = (
                    f"{earliest} → {latest}" if (earliest and latest) else "No candles in DB yet"
                )
                pct = float(event.get("pct") or 0.0)
                self._status["progress_pct"] = min(99.0, pct)
                elapsed_s = max(0.001, time.monotonic() - self._run_started_monotonic)
                mins, secs = divmod(int(elapsed_s), 60)
                self._status["perf_elapsed"] = f"{mins:02d}:{secs:02d}"
                self._status["perf_rows"] = f"{self._committed_rows / elapsed_s:.1f}"
                self._status["perf_size"] = f"~{self._committed_rows * 64 / 1024:.1f} KB"
            elif kind == "chunk_aborted":
                msg = str(event.get("message") or event.get("reason") or "Request failed")
                self._last_error = msg
                self._status["run_status"] = (
                    "Cancelling…" if event.get("reason") == "aborted" else "Failed"
                )
                self._status["progress_note"] = msg
            elif kind == "symbol_done":
                earliest = str(event.get("earliest") or "")
                latest = str(event.get("latest") or "")
                if earliest and latest:
                    self._status["run_coverage"] = f"{earliest} → {latest}"
            elif kind == "error":
                msg = str(event.get("message") or "Download error")
                self._last_error = msg
                self._status["progress_note"] = msg
            elif kind == "complete":
                self._all_complete = True

    def _on_engine_log(self, line: str) -> None:
        """Capture engine log/print lines and handle legacy text-only progress."""
        lowered = line.lower()
        with self._lock:
            self._log.append(line)
            if not self._has_structured_events:
                self._status["progress_note"] = line
            if "market is open" in lowered and "disabled" in lowered and not self._market_open_msg:
                self._market_open_msg = line.strip()
            if any(
                marker in lowered
                for marker in (
                    "token expired",
                    "[fetch]",
                    "rate limit",
                    "rejected",
                    "error",
                    "symbol resolution failed",
                )
            ):
                self._last_error = line.strip()
            if (
                "All symbols DOWNLOAD_COMPLETE" in line
                or "No download jobs — all historical ranges covered" in line
                or "No download jobs - all historical ranges covered" in line
            ):
                self._all_complete = True

            if not self._has_structured_events:
                pair = re.search(r"(\d+)\s*/\s*(\d+)", line)
                chunk_num = re.search(r"\bchunk\s+(\d+)\b", lowered)
                rows = re.search(r"\+\s*([\d,]+)\s*rows", line)
                pct = re.search(r"([\d]+\.[\d]+)\s*%", line)
                symbol_match = re.search(r"\[([A-Z0-9][A-Z0-9._&-]*)\]", line)
                if symbol_match:
                    candidate = symbol_match.group(1).upper()
                    if candidate in self._known_symbols or candidate not in _ENGINE_LOG_TAGS:
                        self._status["run_symbol"] = candidate
                        self._status["run_coverage"] = self._db_actual_bounds_str(candidate)
                if pair:
                    self._chunks = int(pair.group(2))
                    self._status["run_chunk"] = f"{pair.group(1)}/{pair.group(2)}"
                elif chunk_num and rows:
                    self._chunks += 1
                    self._status["run_chunk"] = chunk_num.group(1)
                if pct:
                    self._status["progress_pct"] = min(99.0, float(pct.group(1)))
                elif pair:
                    done, total = int(pair.group(1)), max(1, int(pair.group(2)))
                    self._status["progress_pct"] = min(99.0, done * 100.0 / total)
                if rows:
                    chunk_key_idx = (
                        str(int(pair.group(1)))
                        if pair
                        else (chunk_num.group(1) if chunk_num else str(self._chunks))
                    )
                    sym_key = str(self._status.get("run_symbol") or "")
                    self._text_chunk_rows[(sym_key, chunk_key_idx)] = int(
                        rows.group(1).replace(",", "")
                    )
                    self._committed_rows = sum(self._text_chunk_rows.values())
                    self._status["run_rows"] = f"{self._committed_rows:,}"
        if self._progress is not None:
            self._progress({"kind": "log", "line": line})

    def _finish(self, mode: str, note: str) -> None:
        with self._lock:
            self._busy = False
            self._status["mode"] = mode
            self._status["progress_pct"] = (
                100.0 if mode == "complete" else self._status.get("progress_pct", 0.0)
            )
            self._status["progress_note"] = note
            self._status["run_status"] = note
            if mode == "failed":
                self._status["error_line"] = note
                if self._broker_aborted:
                    self._broker_block = note
            if self._capture is not None:
                engine_module.log.removeHandler(self._capture)
                self._capture = None
        if self._progress is not None:
            self._progress({"kind": "done", "mode": mode, "note": note})

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if not self._busy or self._engine is None:
                return {"ok": False, "reason": "No download is running."}
            self._engine._abort = True  # existing engine abort flag
            self._cancel.set()
            self._status["progress_note"] = "Cancellation requested…"
            return {"ok": True}

    # ── UI wires ─────────────────────────────────────────────────────────────

    def handle_wire(self, wire: str) -> dict[str, Any]:
        if wire == "dl:download":
            return self.start()
        if wire == "dl:retry":
            return self.start()
        if wire == "dl:cancel":
            return self.cancel()
        if wire == "dl:log-clear":
            with self._lock:
                self._log.clear()
            return {"ok": True}
        with self._lock:
            if wire.startswith("dl:select:"):
                symbol = wire.split(":", 2)[-1]
                if symbol in self._selected:
                    self._selected.remove(symbol)
                elif symbol in self._universe:
                    self._selected.append(symbol)
                self._selected.sort()
            elif wire == "dl:select-all":
                self._selected = list(self._universe)
            elif wire == "dl:clear-all":
                self._selected = []
            elif wire.startswith("dl:interval:"):
                try:
                    index = int(wire.rsplit(":", 1)[-1])
                    self._interval = self._interval_items[index]
                except (ValueError, IndexError):
                    pass
            elif wire.startswith("dl:quick:"):
                caption = wire.rsplit(":", 1)[-1]
                days = _QUICK_DAYS.get(caption)
                if days:
                    today = datetime.now()
                    self._from_display = (today - timedelta(days=days)).strftime("%d %b %Y")
                    self._to_display = today.strftime("%d %b %Y")
                self._note(
                    f"UI range {caption} is display-only; the engine derives its own coverage."
                )
            elif wire.startswith("dl:day:"):
                self._note("UI date is display-only; the engine derives its own coverage.")
            elif wire in ("dl:coverage", "dl:view-coverage"):
                self._note("Coverage is derived from candle DBs on every engine start.")
        return {"ok": True}

    def _coverage_of(self, symbol: str, path: str) -> tuple[str, str] | None:
        """Cached MIN/MAX for one DB; re-read only when the file actually changes."""
        try:
            stat = os.stat(path)
            fingerprint = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None
        cached = self._coverage_cache.get(symbol)
        if cached is not None and cached[:2] == fingerprint:
            return cached[2]
        row: tuple[str, str] | None = None
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            raw = conn.execute("SELECT MIN(candle_time), MAX(candle_time) FROM ohlcv").fetchone()
            if raw and all(isinstance(value, str) and value for value in raw):
                row = (str(raw[0])[:10], str(raw[1])[:10])
        except sqlite3.Error:
            row = None
        finally:
            if conn is not None:
                conn.close()
        self._coverage_cache[symbol] = (fingerprint[0], fingerprint[1], row)
        return row

    def _coverage_text(self) -> str:
        """Read-only, bounded projection of the range the engine will use.

        The engine derives its target from ``MAX_HISTORY_YEARS`` and fills
        head/tail gaps from the per-symbol candle DBs. Nothing here changes
        that logic; the panel only reports a SMALL, clearly-labelled sample of
        existing candles so a 3,143-symbol Select All cannot freeze the UI.
        """
        if not self._selected:
            return "Select stocks to see engine-derived coverage."
        target_from = engine_module.target_start_dt().date().isoformat()
        target_to = datetime.now().date().isoformat()
        paths: list[tuple[str, str]] = []
        for symbol in self._selected:
            safe = re.sub(r"[^A-Za-z0-9_-]", "", symbol)
            path = os.path.join(self._data_dir, f"{safe}.db")
            if os.path.isfile(path):
                paths.append((symbol, path))
        total = len(paths)
        sampled = total > _COVERAGE_SAMPLE_LIMIT
        if sampled:
            paths = paths[:_COVERAGE_SAMPLE_LIMIT]
        rows: list[tuple[str, str]] = []
        if paths:
            with ThreadPoolExecutor(max_workers=min(8, len(paths))) as pool:
                for row in pool.map(lambda item: self._coverage_of(*item), paths):
                    if row is not None:
                        rows.append(row)
        earliest = min((row[0] for row in rows), default=None)
        latest = max((row[1] for row in rows), default=None)
        scope = (
            f" (sample: first {len(paths)} of {total} selected DBs; engine derives full coverage)"
            if sampled
            else ""
        )
        prefix = f"Engine-derived from candle DBs{scope}: target {target_from} to {target_to}"
        if earliest is None or latest is None:
            return f"{prefix}; no candles yet. FROM/TO controls are display-only."
        head = f"; missing head {target_from}..{earliest}" if target_from < earliest else ""
        tail = f"; missing tail {latest}..{target_to}" if latest < target_to else ""
        return (
            f"{prefix}; existing {earliest} to {latest}{head}{tail}. "
            "FROM/TO controls are display-only."
        )

    # ── snapshot (exact contract consumed by apply_download_snapshot) ────────

    @staticmethod
    def _empty_status() -> dict[str, Any]:
        return {
            "mode": "idle",
            "run_broker": "",
            "run_status": "",
            "run_symbol": "",
            "run_interval": "",
            "run_range": "",
            "run_chunk": "",
            "run_rows": "",
            "run_coverage": "",
            "progress_pct": 0.0,
            "progress_note": "",
            "perf_rows": "",
            "perf_elapsed": "",
            "perf_eta": "",
            "perf_size": "",
            "complete_status": "",
            "complete_rows": "",
            "complete_coverage": "",
            "complete_duration": "",
            "complete_size": "",
            "error_line": "",
            "error_detail": "",
            "cov_symbol": "",
            "cov_interval": "",
            "cov_range": "",
            "cov_coverage": "",
            "cov_rows": "",
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            status = dict(self._status)
            universe = list(self._universe)
            selected = list(self._selected)
            with_candles = sorted(self._candle_symbols())
            missing = [symbol for symbol in universe if symbol not in set(with_candles)]
            source = self._universe_source
            catalog_error = self._universe_error
            active_job = bool(self._busy) or status.get("mode") in ("pending", "running")
            if not universe:
                error = catalog_error or "NSE instrument master unavailable"
            elif active_job:
                error = self._broker_block or ""
            else:
                error = self._broker_block or ("" if selected else "Select at least one stock.")
            universe_text = (
                f"{len(universe)} available · {len(with_candles)} with candles · "
                f"{len(missing)} need download"
            )
            if universe and catalog_error:
                universe_text += f" — {catalog_error}"
            plan = {
                "stocks": str(len(selected)),
                "interval": self._interval,
                "range": self._coverage_text(),
                "days": "",
                "rows": "",
                "universe": universe_text,
                "error": error,
            }
            return {
                "busy": self._busy,
                "interval_items": list(self._interval_items),
                "interval_index": max(0, self._interval_items.index(self._interval)),
                "universe": universe,
                "selected": selected,
                "with_candles": with_candles,
                "missing_candles": missing,
                "universe_source": source,
                "universe_error": catalog_error,
                "from_display": self._from_display,
                "to_display": self._to_display,
                "plan": plan,
                "status": status,
                "log": list(self._log),
            }


__all__ = ["HistoricalDownloadService"]
