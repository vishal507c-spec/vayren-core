"""Headless VAYREN backend — native service mode for the Rust UI.

Entry point for running VAYREN business logic (EventBus, market data,
strategies, backtest, execution) without any UI toolkit. Communicates
with the Rust native UI via JSON over stdin/stdout.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import math
import os
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from broker import BrokerStatus

if TYPE_CHECKING:
    from app.progress import RunProgress


def _bootstrap_chapter_path() -> None:
    """Ensure sibling chapter packages resolve regardless of cwd.

    ``python -m app.headless`` only guarantees ``app`` itself is importable
    (cwd or an editable install). The composition root needs every domain
    package, so ``src/`` is added to ``sys.path`` when it is missing.
    Fail-closed: an unresolvable layout keeps the original path untouched.
    """
    try:
        anchor = Path(__file__).resolve()
        repo_root = anchor.parents[2]  # src/app/headless.py → repo root
        src = repo_root / "src"
        if src.is_dir() and str(src) not in sys.path:
            sys.path.insert(0, str(src))
    except Exception as exc:  # noqa: BLE001
        # logging-only: logger is defined below, so use the module directly.
        logging.getLogger(__name__).warning("src path bootstrap failed: %s", exc)


_bootstrap_chapter_path()

logger = getLogger(__name__)

#: ids of the log handlers this process installed itself. Only these are
#: recycled on reconfigure — an imported SDK's handlers are left alone.
_OWNED_HANDLER_IDS: set[int] = set()


def _logs_to_stderr(level: str) -> None:
    """Route all logs to stderr — stdout carries ONLY protocol JSON.

    ``core.logger`` was removed in the Rust-owned core cleanup, so fall back
    to stdlib ``basicConfig`` when the shared helper is gone. Either way, any
    stdout handler is then moved to stderr — stdout carries ONLY protocol
    JSON, never log text.
    """
    try:
        from core.logger import configure_logging  # pyright: ignore[reportMissingImports]

        configure_logging(level)
    except ImportError:
        logging.basicConfig(
            level=getattr(logging, level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
    root = logging.getLogger()
    for handler in list(root.handlers):
        # Only our own stderr handler is recycled; SDK-installed handlers
        # (venue clients, drivers) are left exactly as imported code left them.
        if id(handler) in _OWNED_HANDLER_IDS:
            root.removeHandler(handler)
            _OWNED_HANDLER_IDS.discard(id(handler))
            with suppress(Exception):
                handler.close()
    # Windowless launches (pythonw / CREATE_NO_WINDOW) have no console: a
    # broken stderr must degrade to silence, never kill the backend — the
    # JSON protocol on stdout stays the single source of truth either way.
    try:
        sys.stderr.write("")
        sys.stderr.flush()
        handler: logging.Handler = logging.StreamHandler(sys.stderr)
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler.setLevel(getattr(logging, level.upper(), logging.INFO))
    _OWNED_HANDLER_IDS.add(id(handler))
    root.addHandler(handler)


_IPC_STREAM: Any = sys.stdout
_IPC_LOCK = threading.Lock()
_MARKET_CTX_LOCK = threading.RLock()
_MARKET_SNAP_LOCK = threading.Lock()
_MARKET_SNAP_GEN = 0


def _next_market_snap_gen() -> int:
    global _MARKET_SNAP_GEN
    with _MARKET_SNAP_LOCK:
        _MARKET_SNAP_GEN += 1
        return _MARKET_SNAP_GEN


def _is_market_snap_current(gen: int) -> bool:
    with _MARKET_SNAP_LOCK:
        return gen == _MARKET_SNAP_GEN


def _emit(payload: dict, req_id: Any = None) -> bool:
    """Write one JSON response line. False when the pipe is gone.

    UTF-8 is forced on BOTH ends so the rupee sign, the bullets and the
    glyphs the UI draws survive the pipe as themselves instead of arriving
    as escape soup a downstream reader has to guess about (``ensure_ascii``
    alone would be safe, but a reconfigured stdout encoding could still
    transcode the line to cp1252 on the way out, which is exactly how
    ``₹`` becomes ``?`` in the footer). ``ensure_ascii=False`` keeps the
    payload human-readable on the wire; the Rust bridge decodes UTF-8.
    """
    try:
        wire_obj = {**payload, "req_id": req_id} if req_id is not None else payload
        line = json.dumps(wire_obj, ensure_ascii=False, separators=(",", ":"))
        with _IPC_LOCK:
            _IPC_STREAM.write(line + "\n")
            _IPC_STREAM.flush()
    except (OSError, ValueError, TypeError):
        return False
    return True


def _bar_to_dict(bar) -> dict:
    """One backend Bar as bridge JSON (mirrors Rust MarketBar fields)."""

    def _get(name: str):
        if isinstance(bar, dict):
            if name in bar:
                return bar[name]
            if name == "timestamp":
                return bar.get("time") or bar.get("date") or bar.get("candle_time") or ""
            return bar.get(name)
        return getattr(bar, name, None)

    return {
        "time": _get("timestamp"),
        "open": _get("open"),
        "high": _get("high"),
        "low": _get("low"),
        "close": _get("close"),
        "volume": _get("volume"),
    }


def _bars_revision(bars: Sequence[Any]) -> str:
    """Compact identity of one bar series, shared by full and viewport replies.

    A viewport-only answer carries no bars, so the native side needs a cheap
    proof that the cached series it is styling is still the series the backend
    sees. Hashing every OHLCV field (not just ``len(bars)``) means a rewritten
    or appended candle can never be silently skipped by a viewport refresh.
    The hash is computed from the already-loaded tuple — no extra SQLite read
    and no JSON serialization.
    """
    if not bars:
        return ""
    digest = hashlib.blake2b(digest_size=8)
    digest.update(str(len(bars)).encode("ascii"))
    for bar in bars:
        digest.update(
            f"|{bar.timestamp!r}|{bar.open!r}|{bar.high!r}|{bar.low!r}|"
            f"{bar.close!r}|{bar.volume!r}".encode()
        )
    return digest.hexdigest()


# Compact identity of the last full bar snapshot, reused by viewport-only
# replies. Key: (symbol, timeframe, limit). No bars are stored here.
_MARKET_BARS_CONTEXT: dict[tuple[str, str, int | None], dict[str, Any]] = {}


def _store_market_bars_context(
    symbol: str,
    timeframe: str,
    limit: int | None,
    bars: Sequence[Any],
    *,
    has_more_bars: bool = False,
) -> None:
    key = (symbol.upper(), timeframe.lower(), limit)
    entry = {
        "count": len(bars),
        "first": str(bars[0].timestamp) if bars else "",
        "last": str(bars[-1].timestamp) if bars else "",
        "revision": _bars_revision(bars),
        "bars": tuple(bars),
        "has_more_bars": bool(has_more_bars),
    }
    with _MARKET_CTX_LOCK:
        _MARKET_BARS_CONTEXT.pop(key, None)
        _MARKET_BARS_CONTEXT[key] = entry
        while len(_MARKET_BARS_CONTEXT) > 8:
            _MARKET_BARS_CONTEXT.pop(next(iter(_MARKET_BARS_CONTEXT)))


def _market_repository(data_dir: str | Path) -> Any | None:
    """Resolve the canonical market-data service, or None when unavailable.

    The single OHLCV read path for Chart and Strategy Lab
    (``app.services.market_data_service``). A missing/unreadable store
    fails closed to honest-empty snapshots — never invented bars.
    """
    try:
        from app.services.market_data_service import MarketDataService
    except ImportError as exc:
        logger.error("Market backend unavailable: %s", exc)
        return None
    try:
        return MarketDataService(data_dir)
    except Exception as exc:  # noqa: BLE001
        logger.error("Market backend unavailable: %s", exc)
        return None


def _normalize_watch_symbol(raw: object) -> str:
    """Strip exchange prefix (e.g. NSE:KAYNES -> KAYNES) for Market watchlist matching."""
    text = str(raw or "").strip().upper()
    if ":" in text:
        text = text.rsplit(":", 1)[-1].strip()
    if text.endswith("-EQ"):
        text = text[:-3]
    return text


def _strict_strategy_universe(
    name: str,
    reg: Any,
    saved_map: dict[str, Any],
) -> Any:
    """Resolve a strategy's saved universe WITHOUT cross-aliasing distinct strategies.

    Unlike ``universe_strategy_id("OBR")`` (which maps legacy ``obr`` -> ``obr-c1c4``
    for LIVE backward compatibility), Download/Market strategy lists MUST keep ``OBR``
    and ``OBR C1C4`` strictly separate so an empty strategy never inherits another's stocks.
    """
    candidates: list[str] = []
    clean = str(name or "").strip()
    if clean.lower().endswith(".py"):
        clean = clean[:-3].strip()
    if reg is not None:
        try:
            if reg.contains(clean):
                rid = str(getattr(reg.get(clean), "id", "") or "").strip()
                if rid:
                    candidates.append(rid)
        except Exception:  # noqa: BLE001
            pass
    if clean:
        slug = clean.lower().replace("_", "-").replace(" ", "-")
        candidates.extend([clean, clean.lower(), slug])
    by_lower = {str(k).strip().lower(): v for k, v in saved_map.items()}
    for key in candidates:
        if key in saved_map:
            return saved_map[key]
        low = key.lower()
        if low in by_lower:
            return by_lower[low]
    return None


def _strategy_stock_lists(strategy_dir: str, data_dir: str | Path | None) -> list[dict[str, Any]]:
    """Read-only configured symbols per strategy for Market's 'From strategy' popup."""
    try:
        rows = _lab_library_rows(strategy_dir)
    except Exception:  # noqa: BLE001
        return []
    saved_map: dict[str, Any] = {}
    if data_dir:
        try:
            from app.services.lab_universe_service import LabUniverseService

            universe_service = LabUniverseService(data_dir)
            saved_map = universe_service._store.load_all()
        except Exception:  # noqa: BLE001
            saved_map = {}
    reg = None
    try:
        from strategy.registry import get_strategy_registry

        reg = get_strategy_registry(data_dir=strategy_dir)
    except Exception:  # noqa: BLE001
        reg = None
    out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for row in rows:
        name = str(row.get("name") or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        raw_symbols: list[str] = []
        saved = _strict_strategy_universe(name, reg, saved_map)
        if saved is not None:
            raw_symbols = [str(s) for s in saved.symbols]
        else:
            raw_symbols = [str(s) for s in (row.get("configured_symbols") or ())]
        seen: set[str] = set()
        symbols: list[str] = []
        for sym in raw_symbols:
            clean = _normalize_watch_symbol(sym)
            if clean and clean not in seen:
                seen.add(clean)
                symbols.append(clean)
        out.append({"name": name, "symbols": symbols})
    return out


def _quote_to_dict(quote: Any) -> dict[str, Any]:
    """Serialize one Quote with optional local SQLite trend points."""
    return {
        "symbol": quote.symbol,
        "price": quote.price,
        "change_pct": quote.change_pct,
        "trend": list(getattr(quote, "trend", ()) or ()),
    }


def _empty_market_snapshot(
    notice: str = "",
    strategies: list[str] | None = None,
    strategy_stocks: list[dict[str, Any]] | None = None,
    overlay: dict[str, Any] | None = None,
) -> dict:
    """Honest-empty market snapshot (never invented bars)."""
    base = {
        "symbols": [],
        "selected_symbol": "",
        "timeframes": [],
        "timeframe": "",
        "exchange": "",
        "bars": [],
        "bars_revision": "",
        "strategies": list(strategies or []),
        "strategy_stocks": list(strategy_stocks or []),
        "strategy_markers": [],
        "strategy_rays": [],
        "strategy_lines": [],
        "strategy_text": [],
        "strategy_status": {
            "visible": False,
            "strategy": "",
            "strategy_id": "",
            "symbol": "",
            "timeframe": "",
            "runtime_status": "STRATEGY_NOT_SELECTED",
            "events_generated": 0,
            "events_rendered": 0,
            "last_event_time": "",
            "last_error": "",
            "data_status": "EMPTY",
            "message": "",
            "tone": "info",
        },
        "notice": notice,
    }
    if overlay:
        base.update(overlay)
    return base


def _merge_strategy_overlay(
    snapshot: dict[str, Any],
    *,
    symbol: str,
    timeframe: str,
    bars: Sequence[Any],
    backtest_bars: Sequence[Any] | None = None,
    strategy_dir: str,
    command: dict,
    strategy_service: Any | None = None,
    bar_count: int | None = None,
    first_timestamp: str | None = None,
    last_timestamp: str | None = None,
    bars_revision: str | None = None,
) -> dict[str, Any]:
    """Attach compiled universal PlotEvent overlays and status to a snapshot."""
    from app.services.market_strategy_service import MarketStrategyService

    svc = strategy_service
    ephemeral = False
    explicit_strategy = str(command.get("strategy") or command.get("strategy_id") or "").strip()
    explicit_action = str(command.get("indicator_action") or command.get("action") or "").strip()
    explicit_multi = command.get("active_strategies")
    restore_payload = command.get("restore")

    if svc is None and (
        explicit_strategy or explicit_action or explicit_multi or isinstance(restore_payload, dict)
    ):
        svc = MarketStrategyService(strategy_dir=strategy_dir)
        ephemeral = True

    if svc is not None:
        # One-shot authoritative restore runs before any explicit action on the
        # same command, so a restored row and an add never double-apply.
        if isinstance(restore_payload, dict):
            svc.restore(restore_payload, strategy_dir=strategy_dir)
        if ephemeral:
            if explicit_multi and isinstance(explicit_multi, (list, tuple)):
                for item in explicit_multi:
                    if str(item).strip():
                        svc.dispatch(f"indicator:add:{item}", strategy_dir=strategy_dir)
            if explicit_strategy:
                svc.dispatch(f"indicator:add:{explicit_strategy}", strategy_dir=strategy_dir)
            if explicit_action and explicit_action.startswith("indicator:"):
                svc.dispatch(explicit_action, strategy_dir=strategy_dir)
        vis_start = command.get("visible_start")
        vis_end = command.get("visible_end")
        overlay = svc.build_overlay(
            symbol=symbol,
            timeframe=timeframe,
            bars=tuple(bars),
            backtest_bars=tuple(backtest_bars) if backtest_bars else None,
            strategy_dir=strategy_dir,
            visible_start=int(vis_start) if isinstance(vis_start, int) else None,
            visible_end=int(vis_end) if isinstance(vis_end, int) else None,
            bar_count=bar_count,
            first_timestamp=first_timestamp,
            last_timestamp=last_timestamp,
            bars_revision=bars_revision,
        )
        # Keep non-strategy built-in indicators intact when no strategy was added or removed.
        if not overlay.get("indicators") and not overlay.get("removed_indicators"):
            overlay.pop("indicators", None)
            overlay.pop("indicator_params", None)
        if not overlay.get("removed_indicators"):
            overlay.pop("removed_indicators", None)
        snapshot.update(overlay)
    return snapshot


def _viewport_update(
    repository: Any,
    command: dict,
    strategy_dir: str,
    strategy_service: Any | None = None,
) -> dict[str, Any]:
    """Light answer to a pure viewport change.

    No bars, no watchlist quotes and no download/broker state: only the
    overlay diff compiled for the requested visible window plus enough
    context for the native side to reject a stale reply. A real bar-data
    change is signalled through ``bars_revision`` and makes the host issue
    a full snapshot instead of trusting these overlays.
    """
    symbol = str(command.get("symbol") or "").strip().upper()
    timeframe = str(command.get("timeframe") or "").strip()
    limit = command.get("limit")
    try:
        limit = int(limit) if limit is not None else None
    except (TypeError, ValueError):
        limit = None
    with _MARKET_CTX_LOCK:
        context = _MARKET_BARS_CONTEXT.get((symbol.upper(), timeframe.lower(), limit))
    cache_hit = False
    if context is not None:
        # The authoritative full snapshot already loaded and hashed these bars.
        # A viewport change must NOT re-read or re-sort the whole history.
        bar_count = int(context["count"])
        first_ts = str(context["first"])
        last_ts = str(context["last"])
        revision = str(context["revision"])
        cached_bars: Sequence[Any] = tuple(context.get("bars") or ())
        has_active = bool(
            strategy_service is not None
            and getattr(strategy_service, "active_strategy_ids", None)
            and strategy_service.active_strategy_ids()
        )
        import hashlib

        identity = revision or f"{bar_count}|{first_ts}|{last_ts}"
        expected_data_sig = hashlib.sha256(
            f"{symbol.upper()}|{timeframe.lower()}|{identity}".encode()
        ).hexdigest()[:12]
        has_cached_fn = (
            getattr(strategy_service, "has_cached_overlay", None)
            if strategy_service is not None
            else None
        )
        if callable(has_cached_fn):
            cache_hit = bool(has_cached_fn(symbol, timeframe, expected_data_sig))
        else:
            cached_overlay = (
                getattr(strategy_service, "_overlay_cache", None)
                if strategy_service is not None
                else None
            )
            cache_hit = bool(
                cached_overlay is not None
                and getattr(cached_overlay, "key", None) is not None
                and len(cached_overlay.key) >= 5
                and cached_overlay.key[-5:-3] == (symbol.upper(), timeframe.lower())
                and cached_overlay.key[-2] == expected_data_sig
            )
        bars: Sequence[Any] = cached_bars if (has_active and not cache_hit) else ()
        backtest_bars: Sequence[Any] | None = None
        if (
            has_active
            and not cache_hit
            and repository is not None
            and symbol
            and bool(context.get("has_more_bars"))
        ):
            try:
                backtest_bars = repository.get_bars(symbol, timeframe, None)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Full backtest bars unavailable for %s %s: %s", symbol, timeframe, exc
                )
    else:
        bars = ()
        backtest_bars = None
        if repository is not None and symbol:
            try:
                bars = repository.get_bars(symbol, timeframe, limit)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Viewport bars unavailable for %s %s: %s", symbol, timeframe, exc)
        boundary_fn: Any = (
            getattr(repository, "history_boundary", None) if repository is not None else None
        )
        if callable(boundary_fn) and bars:
            boundary: Any = boundary_fn(symbol, timeframe, bars)
            has_more, _, _ = boundary
        else:
            has_more = bool(limit is not None and limit > 0 and len(bars) >= limit)
        _store_market_bars_context(symbol, timeframe, limit, bars, has_more_bars=has_more)
        with _MARKET_CTX_LOCK:
            context = _MARKET_BARS_CONTEXT[(symbol.upper(), timeframe.lower(), limit)]
        bar_count = int(context["count"])
        first_ts = str(context["first"])
        last_ts = str(context["last"])
        revision = str(context["revision"])
        if has_more and repository is not None and symbol:
            try:
                backtest_bars = repository.get_bars(symbol, timeframe, None)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Full backtest bars unavailable for %s %s: %s", symbol, timeframe, exc
                )
    # Compile overlays across the full loaded bar window so rapid zoom-out or
    # pan never temporarily hides markers outside an earlier sub-window;
    # Rust's project_viewport() filters rendered glyphs to the screen window.
    overlay = _merge_strategy_overlay(
        {},
        symbol=symbol,
        timeframe=timeframe,
        bars=bars,
        backtest_bars=backtest_bars,
        strategy_dir=strategy_dir,
        command={**command, "visible_start": None, "visible_end": None},
        strategy_service=strategy_service,
        bar_count=bar_count,
        first_timestamp=first_ts,
        last_timestamp=last_ts,
        bars_revision=revision,
    )
    overlay.pop("run_record", None)
    # Keep non-empty authoritative full-history backtest performance so the
    # Phase-2 overlay after a fast stock switch populates the table immediately;
    # drop empty payloads so pure pan/zoom never clears an existing table.
    if not overlay.get("strategy_performance"):
        overlay.pop("strategy_performance", None)
    overlay["status"] = "ready" if bar_count else "empty"
    overlay["bars_revision"] = revision
    overlay["bar_count"] = bar_count
    overlay["first_timestamp"] = first_ts
    overlay["last_timestamp"] = last_ts
    overlay["symbol"] = symbol
    overlay["timeframe"] = timeframe
    overlay["generation"] = int(command.get("generation") or 0)
    overlay["visible_start"] = command.get("visible_start")
    overlay["visible_end"] = command.get("visible_end")
    if strategy_service is not None and repository is not None and symbol:
        bump_fn: Any = getattr(strategy_service, "bump_selection_generation", None)
        mem_fn: Any = getattr(strategy_service, "apply_memory_pressure", None)
        preload_fn: Any = getattr(strategy_service, "schedule_preload", None)
        if callable(mem_fn):
            with suppress(Exception):
                mem_fn(protect_symbol=symbol)
        if callable(preload_fn) and getattr(strategy_service, "active_strategy_ids", None):
            with suppress(Exception):
                if strategy_service.active_strategy_ids():
                    syms = repository.list_symbols()
                    if callable(bump_fn) and not cache_hit:
                        bump_fn()
                    preload_fn(
                        watchlist=syms,
                        selected_symbol=symbol,
                        timeframe=timeframe,
                        load_bars_fn=lambda s, tf: repository.get_bars(s, tf, None),
                        strategy_dir=strategy_dir,
                        chart_limit=limit or 1500,
                        radius=2,
                    )
        stats_fn: Any = getattr(strategy_service, "cache_stats", None)
        if callable(stats_fn):
            with suppress(Exception):
                overlay["cache_stats"] = stats_fn()
    return overlay


def _load_trade_bars(
    repository: Any,
    command: dict[str, Any],
    *,
    strategy_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only sliced OHLCV window for Strategy Lab's Trade Forensic Chart.

    Reuses the existing MarketDataService repository so symbol normalization,
    SQLite schema, timestamp semantics, and timeframe aggregation stay 1:1 with
    backtests and Market View. When a strategy is provided, computes indicator
    overlays via an isolated ephemeral MarketStrategyService (same pipeline and
    payload schema as MARKET) without mutating MARKET's active indicators or
    writing to any DB.
    """
    raw_symbol = str(command.get("symbol") or "").strip().upper()
    # Accept bare symbols ("AARTIIND") as well as exchange-qualified EQ tickers
    # ("NSE:AARTIIND", "NSE:AARTIIND-EQ") without altering non-EQ series codes.
    symbol = (
        _normalize_watch_symbol(raw_symbol)
        if (":" in raw_symbol or raw_symbol.endswith("-EQ"))
        else raw_symbol
    )
    raw_tf = str(command.get("timeframe") or "").strip()
    tf_aliases = {
        "1": "1m",
        "1min": "1m",
        "3": "3m",
        "3min": "3m",
        "5": "5m",
        "5min": "5m",
        "10": "10m",
        "10min": "10m",
        "15": "15m",
        "15min": "15m",
        "30": "30m",
        "30min": "30m",
        "45": "45m",
        "45min": "45m",
        "60": "1h",
        "60m": "1h",
        "60min": "1h",
        "1hr": "1h",
        "120": "2h",
        "120m": "2h",
        "d": "1d",
        "day": "1d",
        "daily": "1d",
    }
    timeframe = tf_aliases.get(raw_tf.lower(), raw_tf) or None
    entry_ts = str(command.get("entry_ts") or "").strip()
    exit_ts = str(command.get("exit_ts") or "").strip() or entry_ts
    try:
        request_id = int(command.get("request_id") or 0)
    except (TypeError, ValueError):
        request_id = 0
    try:
        pre_bars = max(0, min(500, int(command.get("pre_bars") or 40)))
        post_bars = max(0, min(500, int(command.get("post_bars") or 30)))
    except (TypeError, ValueError):
        pre_bars, post_bars = 40, 30
    strategy_name = str(command.get("strategy") or command.get("strategy_id") or "").strip()
    raw_params = command.get("parameters")
    parameters = raw_params if isinstance(raw_params, dict) else {}
    empty: dict[str, Any] = {
        "symbol": raw_symbol or symbol,
        "timeframe": timeframe or "",
        "entry_ts": entry_ts,
        "exit_ts": exit_ts,
        "request_id": request_id,
        "bars": [],
        "strategy_markers": [],
        "strategy_rays": [],
        "strategy_lines": [],
        "strategy_text": [],
        "error": "",
    }
    if repository is None or not symbol or not entry_ts:
        return empty
    from datetime import date, datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))

    def _norm_key(raw: str) -> str:
        text = raw.strip()
        if not text:
            return ""
        # Handle numeric Unix epoch timestamps (seconds or milliseconds) as IST.
        num_probe = text[1:] if text.startswith("-") else text
        if num_probe.isdigit() and len(num_probe) >= 9:
            try:
                val = int(text)
                secs = val / 1000.0 if abs(val) >= 100_000_000_000 else float(val)
                return datetime.fromtimestamp(secs, tz=ist).strftime("%Y-%m-%d %H:%M:%S")
            except (OSError, OverflowError, ValueError):
                pass
        text = text.replace("T", " ")
        # Strip trailing UTC/offset suffixes (both +HH:MM and -HH:MM after date).
        if text.endswith("Z"):
            text = text[:-1]
        plus_idx = text.find("+")
        if plus_idx >= 10:
            text = text[:plus_idx]
        else:
            time_sep = text.find(" ")
            if time_sep >= 10:
                minus_idx = text.find("-", time_sep)
                if minus_idx > time_sep:
                    text = text[:minus_idx]
        # Drop fractional seconds if present.
        dot_idx = text.find(".")
        if dot_idx >= 10:
            text = text[:dot_idx]
        text = text.strip()
        if len(text) >= 19:
            return text[:19]
        if len(text) == 16:
            return f"{text}:00"
        return text

    def _parse_iso_day(raw: str) -> date | None:
        text = _norm_key(raw)
        if len(text) < 10:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None

    e_day = _parse_iso_day(entry_ts)
    x_day = _parse_iso_day(exit_ts) or e_day
    if e_day is None or x_day is None:
        return empty
    if x_day < e_day:
        e_day, x_day = x_day, e_day
    # Generous calendar padding for weekends/holidays so SQLite stays tiny.
    tf_low = (timeframe or "15m").lower()
    if tf_low in ("1d", "d", "day"):
        pad_pre = max(20, int(pre_bars * 1.8) + 14)
        pad_post = max(20, int(post_bars * 1.8) + 14)
    else:
        pad_pre = max(14, (pre_bars // 5) + 12)
        pad_post = max(14, (post_bars // 5) + 12)
    start_s = (e_day - timedelta(days=pad_pre)).isoformat()
    end_s = (x_day + timedelta(days=pad_post)).isoformat()
    # Fetch additional prior warmup bars when computing strategy overlays so
    # session/indicator state matches MARKET 1:1 without mutating MARKET state.
    if strategy_name and strategy_dir:
        warmup_days = max(400, pad_pre) if tf_low in ("1d", "d", "day") else max(120, pad_pre)
        fetch_start_s = (e_day - timedelta(days=warmup_days)).isoformat()
    else:
        fetch_start_s = start_s
    try:
        bars = repository.get_bars(symbol, timeframe, start=fetch_start_s, end=end_s)
    except Exception as exc:  # noqa: BLE001 - missing symbol/range returns clean empty state
        msg = str(exc)
        if "no candle" in msg.lower() or "not found" in msg.lower() or "no data" in msg.lower():
            return empty
        return {**empty, "error": msg}
    if not bars:
        return empty
    e_key = _norm_key(entry_ts)
    x_key = _norm_key(exit_ts)
    keys = [_norm_key(str(getattr(b, "timestamp", ""))) for b in bars]
    e_idx = next((i for i, k in enumerate(keys) if k == e_key), None)
    if e_idx is None and len(e_key) >= 10:
        dp = e_key[:10]
        e_idx = next((i for i, k in enumerate(keys) if len(k) == 10 and k == dp), None)
    if e_idx is None:
        e_idx = next((i for i, k in enumerate(keys) if k >= e_key), len(bars) - 1)
    x_idx = next((i for i, k in enumerate(keys) if k == x_key), None)
    if x_idx is None and len(x_key) >= 10:
        dp = x_key[:10]
        x_idx = next((i for i, k in enumerate(keys) if len(k) == 10 and k == dp), None)
    if x_idx is None:
        x_idx = next((i for i, k in enumerate(keys) if k >= x_key), len(bars) - 1)
    if x_idx < e_idx:
        x_idx = e_idx
    lo_i = max(0, e_idx - pre_bars)
    hi_i = min(len(bars), x_idx + post_bars + 1)
    sliced = bars[lo_i:hi_i]
    overlay_payload: dict[str, list[dict[str, Any]]] = {
        "strategy_markers": [],
        "strategy_rays": [],
        "strategy_lines": [],
        "strategy_text": [],
    }
    if strategy_name and strategy_dir and sliced:
        try:
            from app.services.market_strategy_service import MarketStrategyService

            svc = MarketStrategyService(strategy_dir=strategy_dir)
            ok, _ = svc.dispatch(f"indicator:add:{strategy_name}", strategy_dir=strategy_dir)
            if ok:
                if parameters:
                    num_params: dict[str, float] = {}
                    for pk, pv in parameters.items():
                        try:
                            fv = float(pv)
                        except (TypeError, ValueError):
                            continue
                        if fv == fv and abs(fv) != float("inf"):
                            num_params[str(pk)] = fv
                    if num_params:
                        reg = svc._get_registry(strategy_dir)
                        try:
                            from app.services.market_strategy_service import (
                                _resolve_indicator_def,
                                _specs_for_def,
                            )

                            defn = _resolve_indicator_def(strategy_name, reg)
                            allowed = {spec.key for spec in _specs_for_def(defn, reg)}
                            filtered = {k: v for k, v in num_params.items() if k in allowed}
                        except Exception:  # noqa: BLE001 - graceful param filter fallback
                            filtered = {}
                        if filtered:
                            svc.dispatch(
                                f"indicator:params:{strategy_name}:{json.dumps(filtered)}",
                                strategy_dir=strategy_dir,
                            )
                svc.build_overlay(
                    symbol=symbol,
                    timeframe=str(timeframe or ""),
                    bars=tuple(bars),
                    strategy_dir=strategy_dir,
                )
                clipped = svc.slice_overlay_for_bars(
                    symbol=symbol,
                    timeframe=str(timeframe or ""),
                    page_bars=tuple(sliced),
                    strategy_dir=strategy_dir,
                )
                for key in (
                    "strategy_markers",
                    "strategy_rays",
                    "strategy_lines",
                    "strategy_text",
                ):
                    rows = clipped.get(key)
                    if isinstance(rows, list):
                        overlay_payload[key] = rows
        except Exception:  # noqa: BLE001 - indicator overlay failure must never hide candles
            pass
    return {
        **empty,
        "bars": [_bar_to_dict(b) for b in sliced],
        **overlay_payload,
    }


def _load_older_bars(
    repository: Any,
    command: dict[str, Any],
    *,
    strategy_service: Any | None = None,
    strategy_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only keyset pagination for older historical candles."""
    symbol = str(command.get("symbol") or "").strip().upper()
    timeframe = str(command.get("timeframe") or "").strip()
    before = str(command.get("before") or "").strip() or None
    generation = int(command.get("generation") or 0)
    try:
        limit = max(100, min(10_000, int(command.get("limit") or 2000)))
    except (TypeError, ValueError):
        limit = 2000
    if repository is None or not symbol:
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "before": before or "",
            "generation": generation,
            "bars": [],
            "has_more_bars": False,
            "history_start_verified": False,
            "history_start_time": "",
            "recoverable_error": True,
            "error": "Repository unavailable",
        }
    page_fn: Any = getattr(repository, "get_history_page", None)
    if not callable(page_fn):
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "before": before or "",
            "generation": generation,
            "bars": [],
            "has_more_bars": True,
            "history_start_verified": False,
            "history_start_time": "",
            "recoverable_error": True,
            "error": "History pagination unavailable",
        }
    try:
        page: Any = page_fn(symbol, timeframe or None, before=before, limit=limit)
    except Exception as exc:  # noqa: BLE001 - DB lock/IO must stay recoverable
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "before": before or "",
            "generation": generation,
            "bars": [],
            "has_more_bars": True,
            "history_start_verified": False,
            "history_start_time": "",
            "recoverable_error": True,
            "error": str(exc),
        }
    payload: dict[str, Any] = {
        "symbol": symbol,
        "timeframe": timeframe,
        "before": before or "",
        "generation": generation,
        "bars": [_bar_to_dict(bar) for bar in page.bars],
        "bars_revision": _bars_revision(page.bars),
        "has_more_bars": bool(page.has_older),
        "history_start_verified": bool(page.history_start_verified),
        "history_start_time": str(page.history_start_time),
        "oldest_source_ts": str(page.oldest_source_ts),
        "recoverable_error": False,
        "error": "",
    }
    if page.bars and strategy_service is not None:
        slice_fn: Any = getattr(strategy_service, "slice_overlay_for_bars", None)
        active_fn: Any = getattr(strategy_service, "active_strategy_ids", None)
        if callable(slice_fn) and callable(active_fn) and active_fn():
            try:
                page_overlays = slice_fn(
                    symbol=symbol,
                    timeframe=timeframe,
                    page_bars=tuple(page.bars),
                    strategy_dir=strategy_dir,
                    load_full_bars_fn=lambda: repository.get_bars(symbol, timeframe, None),
                )
                if isinstance(page_overlays, dict) and page_overlays:
                    payload.update(page_overlays)
            except Exception as exc:  # noqa: BLE001 - candle pagination stays resilient
                logger.warning(
                    "Historical overlay slice unavailable for %s %s: %s",
                    symbol,
                    timeframe,
                    exc,
                )
    return payload


def _market_snapshot(
    repository: Any,
    command: dict,
    strategy_dir: str,
    data_dir: str | Path | None = None,
    strategy_service: Any | None = None,
) -> dict:
    """Build the native Market snapshot from real SQLite data.

    Single round-trip feeding Rust ``apply_snapshot_json``: watchlist rows
    with live quotes, the selected symbol's bars (base or kernel-aggregated
    timeframe), the detected timeframe ladder, the strategy library names,
    and read-only universal PlotEvent overlays + status from active strategies.
    """
    strategies = _strategy_names(strategy_dir)
    resolved_data_dir = data_dir or getattr(repository, "_data_dir", None)
    strategy_stocks = _strategy_stock_lists(strategy_dir, resolved_data_dir)
    if repository is None:
        snap = _empty_market_snapshot(
            "Data directory not found or unreadable", strategies, strategy_stocks
        )
        return _merge_strategy_overlay(
            snap,
            symbol=str(command.get("symbol") or "").strip().upper(),
            timeframe=str(command.get("timeframe") or "").strip(),
            bars=(),
            strategy_dir=strategy_dir,
            command=command,
            strategy_service=strategy_service,
        )
    symbols = repository.list_symbols()
    if not symbols:
        snap = _empty_market_snapshot("No symbols discovered", strategies, strategy_stocks)
        return _merge_strategy_overlay(
            snap,
            symbol=str(command.get("symbol") or "").strip().upper(),
            timeframe=str(command.get("timeframe") or "").strip(),
            bars=(),
            strategy_dir=strategy_dir,
            command=command,
            strategy_service=strategy_service,
        )
    requested = (command.get("symbol") or "").strip().upper()
    if requested and requested not in symbols:
        quotes = repository.get_quotes(symbols)
        notice = f"Unknown symbol {requested} ({len(symbols)} symbols available)"
        snap = {
            **_empty_market_snapshot(notice, strategies, strategy_stocks),
            "symbols": [_quote_to_dict(q) for q in quotes],
            "selected_symbol": requested,
        }
        return _merge_strategy_overlay(
            snap,
            symbol=requested,
            timeframe=str(command.get("timeframe") or "").strip(),
            bars=(),
            strategy_dir=strategy_dir,
            command=command,
            strategy_service=strategy_service,
        )
    symbol = requested or symbols[0]
    limit = command.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = None
        if limit is not None and limit < 0:
            limit = None
    try:
        timeframes = list(repository.available_timeframes(symbol))
    except Exception as exc:  # noqa: BLE001
        snap = {
            **_empty_market_snapshot(str(exc), strategies, strategy_stocks),
            "selected_symbol": symbol,
        }
        return _merge_strategy_overlay(
            snap,
            symbol=symbol,
            timeframe=str(command.get("timeframe") or "").strip(),
            bars=(),
            strategy_dir=strategy_dir,
            command=command,
            strategy_service=strategy_service,
        )
    timeframe = (command.get("timeframe") or "").strip() or repository.base_timeframe(symbol)
    if timeframe not in timeframes:
        notice = (
            f"Unsupported timeframe {timeframe} for {symbol} (available: {', '.join(timeframes)})"
        )
        quotes = repository.get_quotes(symbols)
        snap = {
            **_empty_market_snapshot(notice, strategies, strategy_stocks),
            "symbols": [_quote_to_dict(q) for q in quotes],
            "selected_symbol": symbol,
            "timeframes": timeframes,
            "timeframe": timeframe,
        }
        return _merge_strategy_overlay(
            snap,
            symbol=symbol,
            timeframe=timeframe,
            bars=(),
            strategy_dir=strategy_dir,
            command=command,
            strategy_service=strategy_service,
        )
    include_symbols = bool(command.get("include_symbols", True))
    include_strategy = bool(command.get("include_strategy", True))
    quotes = repository.get_quotes(symbols) if include_symbols else ()
    try:
        bars = repository.get_bars(symbol, timeframe, limit)
    except Exception as exc:  # noqa: BLE001
        snap = {
            **_empty_market_snapshot(str(exc), strategies, strategy_stocks),
            "selected_symbol": symbol,
            "timeframes": timeframes,
            "timeframe": timeframe,
        }
        if include_symbols:
            snap["symbols"] = [_quote_to_dict(q) for q in quotes]
        else:
            snap.pop("symbols", None)
        return _merge_strategy_overlay(
            snap,
            symbol=symbol,
            timeframe=timeframe,
            bars=(),
            strategy_dir=strategy_dir,
            command=command,
            strategy_service=strategy_service,
        )
    boundary_fn: Any = (
        getattr(repository, "history_boundary", None) if repository is not None else None
    )
    if callable(boundary_fn) and bars:
        boundary: Any = boundary_fn(symbol, timeframe, bars)
        has_more, history_start_verified, history_start_time = boundary
    else:
        has_more = bool(limit is not None and limit > 0 and len(bars) >= limit)
        history_start_verified = False
        history_start_time = ""
    snap = {
        **_empty_market_snapshot("", strategies, strategy_stocks),
        "selected_symbol": symbol,
        "timeframes": timeframes,
        "timeframe": timeframe,
        "exchange": "",
        "bars": [_bar_to_dict(bar) for bar in bars],
        "bars_revision": _bars_revision(bars),
        "has_more_bars": has_more,
        "history_start_verified": history_start_verified,
        "history_start_time": history_start_time,
        "bars_window_limit": limit,
    }
    if include_symbols:
        snap["symbols"] = [_quote_to_dict(q) for q in quotes]
    else:
        snap.pop("symbols", None)
    _store_market_bars_context(symbol, timeframe, limit, bars, has_more_bars=has_more)
    restore_payload = command.get("restore")
    if strategy_service is not None and isinstance(restore_payload, dict):
        strategy_service.restore(restore_payload, strategy_dir=strategy_dir)
    if not include_strategy and strategy_service is not None:
        meta = strategy_service.lightweight_metadata(
            symbol=symbol, timeframe=timeframe, strategy_dir=strategy_dir
        )
        snap.update(meta)
        return snap
    backtest_bars: Sequence[Any] | None = None
    has_strat = bool(
        (
            strategy_service is not None
            and getattr(strategy_service, "active_strategy_ids", None)
            and strategy_service.active_strategy_ids()
        )
        or command.get("strategy")
        or command.get("strategy_id")
        or command.get("active_strategies")
        or str(command.get("indicator_action") or command.get("action") or "").startswith(
            "indicator:"
        )
    )
    if strategy_service is not None:
        bump_fn: Any = getattr(strategy_service, "bump_selection_generation", None)
        mem_fn: Any = getattr(strategy_service, "apply_memory_pressure", None)
        if callable(bump_fn):
            with suppress(Exception):
                bump_fn()
        if callable(mem_fn):
            with suppress(Exception):
                mem_fn(protect_symbol=symbol)
    if has_more and has_strat and repository is not None:
        try:
            backtest_bars = repository.get_bars(symbol, timeframe, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Full backtest bars unavailable for %s %s: %s", symbol, timeframe, exc)
    merged = _merge_strategy_overlay(
        snap,
        symbol=symbol,
        timeframe=timeframe,
        bars=bars,
        backtest_bars=backtest_bars,
        strategy_dir=strategy_dir,
        command={**command, "restore": None} if isinstance(restore_payload, dict) else command,
        strategy_service=strategy_service,
        bar_count=len(bars),
        first_timestamp=str(bars[0].timestamp) if bars else "",
        last_timestamp=str(bars[-1].timestamp) if bars else "",
        bars_revision=snap["bars_revision"],
    )
    if has_strat and strategy_service is not None and repository is not None:
        preload_fn: Any = getattr(strategy_service, "schedule_preload", None)
        if callable(preload_fn):
            with suppress(Exception):
                preload_fn(
                    watchlist=symbols,
                    selected_symbol=symbol,
                    timeframe=timeframe,
                    load_bars_fn=lambda s, tf: repository.get_bars(s, tf, None),
                    strategy_dir=strategy_dir,
                    chart_limit=limit or 1500,
                    radius=2,
                )
    return merged


def _credential_field_rows(record: dict, saved_keys: set | None = None) -> list:
    """Venue credential shapes for the form (shapes only, never values).

    Same hint-only placeholders the legacy bootstrap used; the Rust side also
    falls back to "Enter {label}" when a placeholder is absent.

    ``saved_keys`` is the set of credential keys that already have a persisted
    value in the OS vault.  A field marked ``saved: True`` tells the UI to show
    a "saved" indicator so the user knows they do not need to re-enter.  Actual
    secret values are never included.
    """
    schema = record.get("credential_schema")
    saved = saved_keys or set()
    rows = []
    if not isinstance(schema, (list, tuple)):
        return rows
    display = str(record.get("name", "") or "").upper()
    for field in schema:
        if not isinstance(field, dict):
            continue
        key = str(field.get("key", "") or "")
        if not key:
            continue
        label = str(field.get("label", "") or key)
        if key == "pin":
            placeholder = "Enter 4-digit PIN"
        elif key == "app_id" and display:
            placeholder = f"Enter {display} App ID"
        elif key == "secret" and display:
            placeholder = f"Enter {display} Secret ID"
        elif key == "client_id":
            placeholder = "Enter your Client ID"
        else:
            placeholder = f"Enter {label}"
        rows.append(
            {
                "key": key,
                "label": label,
                "placeholder": placeholder,
                "secret": bool(field.get("secret", False)),
                "required": bool(field.get("required", False)),
                "saved": key in saved,
            }
        )
    return rows


#: Last refused broker-selection reason (latched by `_live_action`, surfaced
#: once by the next SYSTEM snapshot so the refusal can never be silent).
_LAST_SELECTION_ERROR: str = ""


def _system_health_rows(out: dict, full: dict, session: dict) -> list[dict]:
    """System-health grid from the same backend facts the panel renders.

    Shapes (label/value/tone, tone 0-3 shared convention): broker session,
    credential configuration, auth validity, and per-leg transport state.
    Only facts the backend actually reported become rows.
    """
    rows: list[dict] = []
    status = str(out.get("status_raw", "") or "").strip()
    if status:
        tone = (
            1
            if status in ("CONNECTED", "LIVE_READY")
            else 3
            if status in ("ERROR", "DISCONNECTED", "LOGIN_REQUIRED")
            else 2
        )
        rows.append({"label": "Broker Session", "value": status, "tone": tone})
    rows.append(
        {
            "label": "Credentials",
            "value": "CONFIGURED" if out.get("configured") else "NOT CONFIGURED",
            "tone": 1 if out.get("configured") else 2,
        }
    )
    if session:
        auth_valid = session.get("auth_valid")
        if auth_valid is not None:
            rows.append(
                {
                    "label": "Auth",
                    "value": "VALID" if auth_valid else "INVALID",
                    "tone": 1 if auth_valid else 3,
                }
            )
    checks = full.get("checks") if isinstance(full, dict) else None
    if isinstance(checks, dict):
        for key, value in checks.items():
            text = str(value).strip() if value is not None else ""
            if not text:
                continue
            upper = text.upper()
            tone = 1 if upper in ("OK", "READY", "PASS", "CONNECTED") else 2
            if upper.startswith(("FAIL", "ERROR", "BLOCK")):
                tone = 3
            rows.append({"label": str(key), "value": text, "tone": tone})
    legs = session.get("legs") if isinstance(session, dict) else None
    if isinstance(legs, list):
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            name = str(leg.get("name", "") or "").strip()
            leg_status = str(leg.get("status", "") or "").strip()
            if name and leg_status:
                tone = (
                    1
                    if leg_status in ("READY", "CONNECTED")
                    else 3
                    if leg_status.startswith("FAILED")
                    else 2
                )
                rows.append({"label": name, "value": leg_status, "tone": tone})
    return rows


def _system_log_rows(out: dict, full: dict, session: dict) -> list[dict]:
    """Event-log lines from the same backend facts — no invented events."""
    rows: list[dict] = []
    reason = str(out.get("reason", "") or "").strip()
    if reason:
        status = str(out.get("status_raw", "") or "")
        tone = 3 if "ERROR" in status.upper() or "FAILED" in reason.upper() else 0
        rows.append({"text": reason, "tone": tone})
    next_action = str(out.get("next_action", "") or "").strip()
    if next_action:
        rows.append({"text": next_action, "tone": 0})
    checks = full.get("checks") if isinstance(full, dict) else None
    if isinstance(checks, dict):
        for key, value in checks.items():
            text = str(value).strip() if value is not None else ""
            if not text:
                continue
            upper = text.upper()
            if upper in ("OK", "READY", "PASS"):
                continue
            tone = 3 if upper.startswith(("FAIL", "ERROR", "BLOCK")) else 0
            rows.append({"text": f"{key}: {text}", "tone": tone})
    legs = session.get("legs") if isinstance(session, dict) else None
    if isinstance(legs, list):
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            name = str(leg.get("name", "") or "").strip()
            leg_status = str(leg.get("status", "") or "").strip()
            if not name or not leg_status or leg_status in ("READY", "CONNECTED"):
                continue
            tone = 3 if leg_status.startswith("FAILED") else 0
            rows.append({"text": f"{name}: {leg_status}", "tone": tone})
    return rows


def _system_snapshot(
    data_dir: str,
    selected_broker: str | None = None,
    manager: Any | None = None,
    strategy_dir: str | None = None,  # noqa: ARG001 - kept for callers; panel-open no longer selects
) -> dict:
    """Build the native System workspace snapshot from the broker manager.

    Mirrors the legacy bootstrap provider: authoritative selection + manager
    snapshot + read-only startup session checks. Fail-closed honest-empty
    when the broker stack cannot load.

    SYSTEM is the only place a broker may be selected. The change is refused
    while a trading session is running (the venue is bound at session build
    time), and the refusal is reported rather than applied.
    """
    try:
        import broker.providers  # noqa: F401
        from app.services.broker_manager import BrokerManager
        from app.services.broker_selection_service import (
            BrokerSelectionService,
            app_selection_store,
        )
    except Exception as exc:  # noqa: BLE001
        return {"brokers": [], "error": f"system backend unavailable: {exc}"}
    global _LAST_SELECTION_ERROR
    selection_error = _LAST_SELECTION_ERROR
    _LAST_SELECTION_ERROR = ""
    try:
        selection_service = BrokerSelectionService(app_selection_store(data_dir))
        selection = selection_service.current()
    except Exception:  # noqa: BLE001
        selection = None

    owned_manager = False
    try:
        active_manager = manager
        if active_manager is None:
            active_manager = BrokerManager(data_dir=data_dir)
            owned_manager = True
        try:
            snap = active_manager.snapshot()
        except Exception as exc:  # noqa: BLE001
            return {"brokers": [], "error": f"system snapshot failed: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"brokers": [], "error": f"system backend unavailable: {exc}"}

    # Every fact below (environment, status, fields, session) describes
    # ``target_id`` — the open panel. ``selected_id``/``default_id`` stays the
    # separate authoritative default. Mixing another broker's environment
    # into this panel's state was the old cross-broker bug.
    selected_id = getattr(selection, "name", "") or ""
    if not selected_id:
        selected_id = str(snap.get("active_broker", "") or "")
    panel_id = selected_broker or selected_id
    target_id = panel_id if panel_id else selected_id
    brokers = []
    for entry in snap.get("brokers", []):
        if not isinstance(entry, dict):
            continue
        broker_id = str(entry.get("id", "") or "")
        if not broker_id:
            continue
        brokers.append(
            {
                "id": broker_id,
                "display_name": str(entry.get("name", "") or broker_id),
                "venue_subtitle": str(entry.get("venue_subtitle", "") or ""),
                "status": str(entry.get("status", "") or ""),
                "connected": bool(entry.get("connected", False)),
                "selected": broker_id == selected_id,
            }
        )
    full = next(
        (e for e in snap.get("brokers", []) if isinstance(e, dict) and e.get("id") == target_id),
        {},
    )
    record = next((b for b in brokers if b["id"] == target_id), None)
    # Environment belongs to the DEFAULT selection; only report it when the
    # open panel IS that default. Viewing another broker must never show
    # the default's environment.
    environment = ""
    if selection is not None and target_id == selected_id:
        try:
            environment = selection.environment.value
        except Exception:  # noqa: BLE001
            environment = ""
    # Detect which credential keys are already saved in the OS vault so the
    # UI can show a "saved" indicator without ever echoing the actual values.
    saved_keys: set = set()
    try:
        from broker.common.credentials_store import default_store, provider_service

        vault_store = default_store(data_dir)
        stored = vault_store.load(provider_service(target_id)) if target_id else None
        if isinstance(stored, dict):
            saved_keys = {k for k, v in stored.items() if isinstance(v, str) and v.strip()}
    except Exception:  # noqa: BLE001
        pass
    try:
        out: dict = {
            "brokers": brokers,
            "selected_id": selected_id,
            "default_id": selected_id,
            "panel_id": panel_id,
            "display_name": record["display_name"] if record else "",
            "venue_subtitle": record["venue_subtitle"] if record else "",
            "environment": environment,
            "status_raw": str(full.get("status", "") or ""),
            "configured": bool(full.get("configured", False)),
            "can_login": bool(full.get("can_login", False)),
            "can_disconnect": bool(full.get("can_disconnect", False)),
            "reason": str(full.get("reason", "") or ""),
            "last_sync": str(full.get("last_sync", "") or ""),
            "connected": bool(full.get("connected", False)),
            "checks": dict(full.get("checks", {})),
            "credential_fields": _credential_field_rows(full, saved_keys),
            # A refused switch (e.g. requested mid-session) is reported here so
            # SYSTEM can say why the requested broker is not the selected one,
            # instead of silently keeping the old selection.
            "selection_error": selection_error,
            "action_note": selection_error,
        }
        # Unified authoritative session for the open panel (new consumers read
        # `session.state`; legacy `status_raw` stays for compatibility). The
        # owned ephemeral manager must stay alive until this read completes —
        # stopping it first made this always report empty/stale.
        session: dict = {}
        try:
            if target_id and hasattr(active_manager, "get_session_snapshot"):
                session = active_manager.get_session_snapshot(target_id) or {}
                if isinstance(session, dict):
                    out["session"] = session
                    out["status_raw"] = str(session.get("state", out["status_raw"]))
                    out["reason"] = str(session.get("reason", out["reason"]) or out["reason"])
                    out["connected"] = bool(session.get("auth_valid", out["connected"]))
                    out["next_action"] = str(session.get("next_action", ""))
                    out["session_version"] = int(session.get("version", 0) or 0)
        except Exception:  # noqa: BLE001
            session = {}
        # Ops sections (system-health grid + event log) from the SAME facts
        # the panel already renders — nothing is invented: a leg/field with
        # no backend fact simply never appears (honest empty).
        out["health_rows"] = _system_health_rows(out, full, session)
        out["log_rows"] = _system_log_rows(out, full, session)
        return out
    finally:
        if owned_manager:
            with contextlib.suppress(Exception):
                active_manager.stop_worker()


_LIVE_ACTION_ERRORS: dict[str, str] = {}


def _live_action(
    data_dir: str, strategy_dir: str, action: dict, broker_manager: Any = None
) -> dict:
    """Apply one UI action to the live service and return the fresh snapshot.

    The native Live view is HOST-MODE: the buttons never mutate state in Rust,
    they queue an action (`crates/vayren-domain/src/live.rs::take_action`) that
    the shell forwards here. This is the only place those actions land, so each
    one is applied to the real service and the resulting snapshot comes straight
    back — the screen never shows an action as taken until the service agrees.

    A refused action is NOT an error: `start` returns `(ok, reasons)` and the
    reasons are carried in the snapshot, so a blocked START explains itself
    instead of failing silently. An unexpected fault is reported the same way,
    never raised into the command loop.
    """
    global _LAST_SELECTION_ERROR
    name = str(action.get("action") or "").strip().lower()
    # Async-lifecycle plumbing (set ONLY by the gateway worker, never from
    # client params — _translate_command allowlists forbid those keys).
    _progress_cb = action.pop("_progress_cb", None)
    if not callable(_progress_cb):
        _progress_cb = None
    _cancel_event = action.pop("_cancel_event", None)
    if not (hasattr(_cancel_event, "is_set") or _cancel_event is None):
        _cancel_event = None
    try:
        service = _live_service(data_dir, strategy_dir, broker_manager)
        if service is None:
            return _live_unavailable("trading backend unavailable")
        if name in ("setup", "mode") and getattr(service, "status", "") == "RUNNING":
            # The service freezes setup while a session runs (configure()
            # raises there); refusing here keeps the honest RUNNING snapshot
            # instead of turning the page into an error over one edit.
            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            snapshot["action_note"] = "setup is frozen while a session runs — stop first"
            return snapshot
        note = ""
        if name == "setup":
            from app.services.live_trading_service import LiveConfigError

            # Rust sends `strategy_name` (live.rs::push_setup_action); accept
            # the legacy `strategy` key too. Stock universe management is exclusively
            # in Strategy Lab (LIVE is read-only for stocks), so symbols are always
            # loaded from the authoritative store on disk rather than client chips.
            raw_strat = action.get("strategy_name", action.get("strategy"))
            strat_param = str(raw_strat).strip() if raw_strat is not None else None
            raw_syms = action.get("symbols")
            symbols_param = (
                tuple(str(s) for s in raw_syms) if isinstance(raw_syms, (list, tuple)) else None
            )
            try:
                service.configure(
                    strategy_name=strat_param,
                    symbols=symbols_param,
                    timeframe=_opt_str(action.get("timeframe")),
                    mode=_opt_str(action.get("mode")),
                    quantity=_opt_float(action.get("quantity")),
                    eligibility_enabled=_opt_bool(action.get("eligibility_enabled")),
                )
            except LiveConfigError as exc:
                # A refused setup (no owning strategy, non-NSE symbol,
                # unknown/inactive instrument) keeps the current snapshot and
                # says why — it never degrades the page into a blank book.
                snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
                snapshot["action_note"] = f"setup refused: {exc}"
                return snapshot
            note = "setup updated — readiness re-evaluated"
            # Consent binds to the reviewed setup: any setup edit voids it.
            if hasattr(service, "clear_live_confirmation"):
                service.clear_live_confirmation()
            _daily_preference_clear(data_dir, "setup_changed")

            if broker_manager is not None:
                try:
                    configured_symbols = list(service.config.symbols or ())
                    timeframe = str(service.config.timeframe or "30m")
                    missing: list[str] = [
                        s
                        for s in configured_symbols
                        if not service._repository.get_candles_timeframe(
                            s.split(":")[-1].strip().upper(), timeframe, 1
                        )
                    ]
                    if missing:
                        from app.services.candle_sync_service import sync_candles
                        from app.services.market_data_service import MarketDataService
                        from data.candle_store import BASE_STORE_INTERVAL

                        report = sync_candles(
                            data_dir,
                            missing,
                            broker_manager,
                            timeframe=BASE_STORE_INTERVAL,
                        )
                        if int(report.get("written_total") or 0) > 0:
                            service._quotes_reader = MarketDataService(data_dir)
                            service._quotes_reader.refresh()
                            service.invalidate_validation_cache()
                except Exception as sync_exc:  # noqa: BLE001
                    logger.warning("auto candle sync during setup failed: %s", sync_exc)
        elif name == "mode":
            requested = _opt_str(action.get("mode"))
            if requested is None:
                note = "mode unchanged — see Live Readiness"
            else:
                try:
                    from execution.modes import parse_mode

                    parse_mode(requested)
                except Exception:
                    note = f"mode {requested} not supported — mode stays {service.config.mode}"
                else:
                    try:
                        service.configure(mode=requested)
                    except Exception:  # noqa: BLE001
                        note = f"mode {requested} not supported — mode stays {service.config.mode}"
                    else:
                        # A mode switch voids any earlier consent.
                        if hasattr(service, "clear_live_confirmation"):
                            service.clear_live_confirmation()
                        _daily_preference_clear(data_dir, "mode_changed")
                        note = f"mode set to {service.config.mode} — see Live Readiness"
        elif name == "start":
            current_status = getattr(service, "status", "")
            if current_status == "RUNNING":
                # Idempotent START: already running, return success snapshot
                _LIVE_ACTION_ERRORS.pop("start", None)
                snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
                snapshot["action_ok"] = True
                snapshot["action_note"] = "strategy already running"
                return snapshot
            if current_status == "STARTING":
                # Idempotent START: start already in progress, return success snapshot
                _LIVE_ACTION_ERRORS.pop("start", None)
                snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
                snapshot["action_ok"] = True
                snapshot["action_note"] = "strategy start in progress"
                return snapshot

            confirmed = bool(action.get("confirmed", False)) or bool(
                getattr(service, "is_live_confirmed", lambda: False)()
            )
            ok, reasons = service.start(
                confirmed=confirmed,
                progress_cb=_progress_cb,
                cancel_event=_cancel_event,
            )
            if ok:
                # START itself is the single LIVE authorization: keep consent
                # and every session ARMED until STOP. clear_live_confirmation()
                # also disarms sessions, so calling it here silently killed
                # dispatch seconds after a successful START (b90a68df).
                _LIVE_ACTION_ERRORS.pop("start", None)
                if getattr(service, "status", "") == "STARTING":
                    note = "strategy start in progress"
                else:
                    note = "strategy started"
            elif any("already running" in r or "start in progress" in r for r in reasons):
                # Service transitioned to running/starting during call: treat as idempotent success
                _LIVE_ACTION_ERRORS.pop("start", None)
                if getattr(service, "status", "") == "RUNNING":
                    note = "strategy already running"
                else:
                    note = "strategy start in progress"
            else:
                _LIVE_ACTION_ERRORS["start"] = "; ".join(reasons)
                note = f"START blocked: {'; '.join(reasons)}"
        elif name == "refresh":
            # Re-read the selected strategy's saved universe from disk so
            # changes saved in Strategy Lab appear immediately on refresh.
            if hasattr(service, "_universes") and service.config.strategy_name:
                service._config.symbols = service._universes.symbols_for(
                    service.config.strategy_name
                )
            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            snapshot["action_note"] = "stocks refreshed from Strategy Lab"
            return snapshot
        elif name == "stop":
            service.stop(progress_cb=_progress_cb)
            _LIVE_ACTION_ERRORS.pop("start", None)
            # A finished run voids consent: the next START needs fresh consent.
            if hasattr(service, "clear_live_confirmation"):
                service.clear_live_confirmation()
            # A normal manual STOP bars only today's remaining scheduled
            # phases (the 09:15 late-start retry included); the standing
            # auto-start preference survives for tomorrow. Explicit
            # disable/DISARM below is what revokes it.
            _daily_record_manual_stop(data_dir, strategy_dir)
            note = "strategy stopped"
        elif name == "confirm_live":
            # Operator confirmation is the persistent LIVE ARMED ceremony:
            # it authorizes future STARTs and re-arms a running session.
            service.confirm_live_execution()
            note = "LIVE ARMED — START will execute immediately"
        elif name == "disarm_live":
            # Persistent LIVE ARMED toggle OFF: clear consent AND disarm
            # every session. A running session keeps tracking working
            # orders (never cancelled) but can dispatch no new ones.
            disarm = getattr(service, "disarm_live_execution", None)
            if callable(disarm):
                disarm("operator disarmed")
            else:
                if hasattr(service, "clear_live_confirmation"):
                    service.clear_live_confirmation()
                if hasattr(service, "note_armed"):
                    service.note_armed(False)
            _daily_preference_clear(data_dir, "manual_disarm")
            note = "LIVE DISARMED — ARM required before the next START"
        elif name == "set_daily_auto_start":
            # Standing authorization for the EC2 08:45–09:15 scheduled startup.
            # Enabling pins the currently confirmed broker account; explicit
            # disabling (or DISARM/setup edits above) revokes it immediately.
            # A normal manual STOP only bars today's remaining phases.
            enabled = _opt_bool(action.get("enabled"))
            if enabled is None:
                note = "daily auto-start unchanged — enabled flag required"
            else:
                daily_svc = _daily_startup_service_for(data_dir, strategy_dir, broker_manager)
                if enabled:
                    account_id = _daily_active_account_id(broker_manager)
                    daily_svc.preference_set(True, account_id, source="headless_action")
                    note = (
                        "daily auto-start ENABLED for the confirmed broker account"
                        if account_id
                        else "daily auto-start ENABLED (account unpinned — connect broker first)"
                    )
                else:
                    daily_svc.preference_clear("operator_disabled")
                    note = "daily auto-start DISABLED"
        elif name == "confirm_account":
            account_id = str(action.get("account_id") or "").strip()
            service.confirm_account(account_id)
            note = f"account confirmed: {account_id}" if account_id else "account confirmed"
        elif name == "select_broker":
            # SYSTEM's "make this the default broker" action. It lives in the
            # ONE gated action path so the remote gateway can apply the very
            # same change the local UI makes — the gateway's store was a
            # separate file, so a SYSTEM change on the desktop never reached
            # it and LIVE kept resolving its own default.
            requested = str(action.get("broker") or "").strip().lower()
            if not requested:
                return _live_unavailable("select_broker requires a broker id")
            running = str(getattr(service, "status", "") or "") in ("RUNNING", "STARTING")
            try:
                from app.services.broker_selection_service import (
                    BrokerSelectionService,
                    app_selection_store,
                )

                selection_svc = BrokerSelectionService(app_selection_store(data_dir))
                selection_svc.select(requested, session_running=running)
                note = f"default broker set to {requested}"
                _LAST_SELECTION_ERROR = ""
                _daily_preference_clear(data_dir, "broker_changed")
            except Exception as exc:  # noqa: BLE001
                # A refused switch (mid-session, unknown broker) is reported,
                # never silently applied. Latch it so the SYSTEM panel's next
                # snapshot carries the reason (the LiveAction response itself
                # is discarded by the shell after spawning the snapshot).
                _LAST_SELECTION_ERROR = f"broker selection refused: {exc}"
                snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
                snapshot["action_note"] = _LAST_SELECTION_ERROR
                return snapshot
        elif name == "select_symbol":
            sym = str(action.get("symbol") or "")
            if hasattr(service, "select_symbol"):
                service.select_symbol(sym)
        elif name == "tick":
            service.tick()
        elif name == "eligibility":
            # Read-only readiness diagnostics (Phase-6 truth, same shape the
            # snapshot carries) — never starts, stops, or submits anything.
            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            snapshot["action_note"] = "eligibility evaluated — see eligibility section"
            return snapshot
        elif name == "navigate":
            # Host-owned navigation intent (CONFIGURE BROKER -> BROKERS). It
            # changes no trading state, so the honest answer is the CURRENT
            # live snapshot. Falling through to `unknown live action` returned
            # `_live_unavailable(...)`, whose blank degraded snapshot wiped
            # every panel on the Live screen on one click.
            return _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
        elif name == "refresh":
            # Re-read the selected strategy's saved universe from disk so
            # changes saved in Strategy Lab appear immediately on refresh.
            if hasattr(service, "_universes") and service.config.strategy_name:
                service._config.symbols = service._universes.symbols_for(
                    service.config.strategy_name
                )
            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            snapshot["action_note"] = "stocks refreshed from Strategy Lab"
            return snapshot
        elif name == "refresh_capital":
            # Read-only funds re-read. The manager may run the venue check
            # inline (adapter present) or queue it on its worker; either way
            # this handler answers with what the session ACTUALLY reports
            # afterwards — never an assumed success.
            refresh_targets: list[str] = []
            if broker_manager is not None:
                bview = getattr(service, "_broker_view", lambda: {})()
                current_broker = bview.get("id") or service.broker_name()
                if not current_broker:
                    active = (broker_manager.snapshot() or {}).get("active_broker")
                    if active:
                        current_broker = active
                if current_broker:
                    refresh_targets = [current_broker]
                elif hasattr(broker_manager, "broker_ids"):
                    refresh_targets = list(broker_manager.broker_ids())
            for b_id in refresh_targets:
                with contextlib.suppress(Exception):
                    if broker_manager is not None:
                        broker_manager.refresh_funds(b_id)
            # Give an inline venue check a moment to publish its numbers
            # before the snapshot that answers this command is taken. A
            # partially stubbed manager has no session state to wait on.
            if refresh_targets and hasattr(broker_manager, "_specs"):
                _await_broker_settled(refresh_targets[0], broker_manager)
            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            funds = snapshot.get("capital") or {}
            available = funds.get("available_margin", funds.get("available"))
            if not refresh_targets:
                snapshot["action_note"] = "no broker configured — nothing to refresh"
            elif available is None:
                detail = str(funds.get("status") or "") or str(
                    funds.get("source") or "NOT REPORTED"
                )
                snapshot["action_note"] = (
                    f"broker funds unavailable ({detail}) — no verified broker response"
                )
            else:
                snapshot["action_note"] = "broker capital refreshed"
            return snapshot
        elif name == "sync_candles":
            # Fill the candle store from the venue's own history. Refused while
            # a session is live: rewriting the bars under a running strategy
            # would move the ground an in-flight decision stands on.
            from app.services.candle_sync_service import sync_candles
            from data.candle_store import BASE_STORE_INTERVAL

            live_view = service.snapshot()
            if str(live_view.get("session_status") or "") == "RUNNING":
                snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
                snapshot["action_note"] = (
                    "candle sync refused — strategy is RUNNING (stop it first)"
                )
                return snapshot
            universe = [
                str(s) for s in (service.config.symbols or live_view.get("selected_symbols") or [])
            ]
            req_tf = str(action.get("timeframe") or "").strip() or BASE_STORE_INTERVAL
            report = sync_candles(
                data_dir,
                universe,
                broker_manager,
                timeframe=req_tf,
                days=int(action.get("days") or 60),
            )
            # The store changed on disk, so the quote cache must be re-read or
            # the next snapshot keeps reporting the pre-sync emptiness.
            with contextlib.suppress(Exception):
                from app.services.market_data_service import MarketDataService

                service._quotes_reader = MarketDataService(data_dir)
                service._quotes_reader.refresh()
            # The same staleness had a second cache behind it: validate() keys
            # its verdict on the config tuple, which carries no candle-store
            # state, so a "no market data for <symbol>" blocker outlived the
            # very sync that satisfied it and START showed it as current. Only
            # bars the venue actually stored may retire that verdict - a FAILED
            # or empty sync leaves every blocker exactly as it found them, so a
            # sync can never imply data it did not fetch.
            if int(report.get("written_total") or 0) > 0:
                service.invalidate_validation_cache()
            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            snapshot["action_note"] = report["detail"]
            snapshot["candle_sync"] = report
            return snapshot
        elif name == "order_test":
            # Operator-authorized verification of the LIVE order path. This is
            # deliberately NOT the strategy: it never starts, arms or consults
            # the session, so it cannot emit a strategy signal. It is still a
            # real-money action and therefore refuses unless LIVE consent has
            # already been granted through the ordinary ceremony - the test
            # path never grants its own consent and never bypasses it.
            from app.services.order_path_test_service import submit_buy, submit_exit

            configured = tuple(service.config.symbols or ())
            side = str(action.get("side") or "buy").strip().lower()
            symbol = str(action.get("symbol") or (configured[0] if configured else "")).strip()
            ledger = Path(data_dir) / "live" / "order_path_test.json"

            def _refuse(note: str) -> dict[str, Any]:
                snap = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
                snap["action_note"] = note
                return snap

            if side not in ("buy", "exit"):
                return _refuse(f"order test side must be 'buy' or 'exit', got {side!r}")
            if symbol not in configured:
                return _refuse(
                    f"symbol {symbol or '(none)'} is not the configured universe {list(configured)}"
                )
            if str(getattr(service, "status", "")).upper() == "RUNNING":
                return _refuse("order test refused - a strategy session is RUNNING; stop it first")

            service._ensure_live_venues()
            state = (broker_manager.state(service.broker_name()) or {}) if broker_manager else {}
            adapter = state.get("adapter")
            if adapter is None or not hasattr(adapter, "place_order"):
                return _refuse("no trading-capable broker adapter; connect the broker first")

            if side == "buy":
                # Consent is NOT bypassed: it must already exist from the
                # operator's own confirm_live ceremony.
                if not service.is_live_confirmed():
                    return _refuse("order test refused - LIVE consent has not been granted")
                quantity = _opt_float(action.get("quantity"))
                wanted = service.config.quantity if quantity is None else quantity
                if float(wanted) != float(service.config.quantity):
                    return _refuse(
                        f"order test uses the configured quantity {service.config.quantity}"
                    )
                stop = _opt_float(action.get("stop_price"))
                if stop is None:
                    return _refuse("order test requires an explicit stop_price")
                result = submit_buy(
                    adapter=adapter,
                    symbol=symbol,
                    quantity=float(wanted),
                    stop_price=float(stop),
                    ledger_path=ledger,
                    authorize=bool(action.get("authorize")),
                )
            else:
                result = submit_exit(
                    adapter=adapter,
                    symbol=symbol,
                    ledger_path=ledger,
                )

            snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
            snapshot["action_note"] = result.detail
            snapshot["order_test"] = {
                "outcome": result.outcome,
                "detail": result.detail,
                "symbol": result.symbol,
                "side": result.side,
                "quantity": result.quantity,
                "client_order_id": result.client_order_id,
                "broker_order_id": result.broker_order_id,
                "broker_status": result.broker_status,
                "position_qty": result.position_qty,
                "verified_closed": result.verified_closed,
                "retryable": result.retryable,
            }
            return snapshot
        else:
            return _live_unavailable(f"unknown live action {name!r}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Live action %r failed: %s", name, exc)
        snapshot = _live_unavailable(f"{name} failed: {exc}")
        snapshot["session_status"] = "STOPPED"
        return snapshot
    snapshot = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
    reason = _LIVE_ACTION_ERRORS.get("start")
    if reason and snapshot.get("session_status") != "RUNNING":
        fresh_blockers = tuple(str(b) for b in (snapshot.get("start_blockers", []) or []))
        if fresh_blockers and set(reason.split("; ")) == set(fresh_blockers):
            snapshot["status_reason"] = reason
        elif fresh_blockers:
            # The blocker set changed (broker reconnected, venue activated,
            # data landed): the fresh validation owns the status reason.
            snapshot["status_reason"] = "; ".join(fresh_blockers)
        else:
            # No current blocker — the recorded refusal is history, not state.
            _LIVE_ACTION_ERRORS.pop("start", None)
            snapshot["status_reason"] = str(snapshot.get("status_reason", "") or "")
    if (
        getattr(service, "is_live_confirmed", lambda: False)()
        and snapshot.get("session_status") != "RUNNING"
    ):
        snapshot["action_note"] = note or "LIVE consent confirmed on START"
        # The operator has confirmed LIVE consent, so the snapshot drops exactly those lines.
        snapshot["start_blockers"] = [
            b
            for b in snapshot.get("start_blockers", [])
            if "confirmation" not in b and "consent" not in b
        ]
    elif note:
        # The backend confirms what it just accepted, so a request note
        # ("mode requested — awaiting backend") never sticks around.
        snapshot["action_note"] = note
    return snapshot


#: Operator LIVE consent, consumed by the next START.


#: Operator LIVE consent compatibility alias for legacy test teardown.
_ARMED: list[bool] = [False]


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes")


def _live_session_running(
    data_dir: str,
    strategy_dir: str | None = None,
    manager: Any = None,
) -> bool:
    """True when a trading session is live (broker switch must be refused).

    Fails CLOSED in the safe direction: if the running service cannot be
    reached we cannot prove a session is stopped, so we report running and
    block the switch rather than rebinding a possibly-active venue.
    """
    try:
        service = _live_service(data_dir, strategy_dir or str(data_dir), manager)
        if service is None:
            return True
        return str(getattr(service, "status", "") or "") in ("RUNNING", "STARTING")
    except Exception:  # noqa: BLE001
        return True


# ── EC2 daily startup (systemd timer CLI <-> this process) ─────────────
# The timer CLI only publishes a request file; every broker/LIVE action runs
# here, in the one process that owns the shared BrokerManager singleton and
# the cached LiveTradingService, through the same gated paths the UI uses.

_DAILY_STARTUP_SERVICES: dict[tuple[str, str], Any] = {}
_DAILY_STARTUP_THREADS: dict[tuple[str, str], threading.Thread] = {}
_DAILY_WATCH_LAST: dict[tuple[str, str], float] = {}
_DAILY_AUTH_TIMEOUT_S = 240.0


def _daily_resolve_manager(data_dir: str, broker_manager: Any = None) -> Any:
    if broker_manager is not None:
        return broker_manager
    try:
        from app.services.broker_manager import shared_manager

        return shared_manager(data_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily startup: broker manager unavailable: %s", exc)
        return None


def _daily_active_broker_row(manager: Any) -> dict[str, Any]:
    """(active broker id, snapshot row, unified session) — all read-only."""
    if manager is None:
        return {}
    try:
        snap = manager.snapshot() or {}
    except Exception:  # noqa: BLE001
        return {}
    active = str(snap.get("active_broker") or "").strip()
    row: dict[str, Any] = {}
    for broker_row in snap.get("brokers") or ():
        if isinstance(broker_row, dict) and str(broker_row.get("id") or "") == active:
            row = broker_row
            break
    session: dict[str, Any] = {}
    if active:
        with contextlib.suppress(Exception):
            session = manager.get_session_snapshot(active) or {}
    return {"broker_id": active, "row": row, "session": session}


def _daily_active_account_id(broker_manager: Any) -> str:
    info = _daily_active_broker_row(broker_manager)
    session = info.get("session") or {}
    row = info.get("row") or {}
    return str(session.get("account_id") or row.get("account_id") or "").strip()


def _daily_login_url(data_dir: str, session_date: str) -> str:
    """Official FYERS browser-login URL for the manual-auth alert (no secrets)."""
    try:
        from broker.common.credentials_store import default_store
        from broker.providers.fyers.live_auth import login_url as _fyers_login_url

        config = default_store(data_dir).load("vayren:fyers") or {}
        app_id = str(config.get("app_id") or "").strip()
        redirect_uri = str(config.get("redirect_uri") or "").strip()
        if app_id:
            return _fyers_login_url(app_id, redirect_uri, f"daily-{session_date}")
    except Exception:  # noqa: BLE001
        return ""
    return ""


class _DailyAuthPort:
    """Auth proof over the shared BrokerManager (reuse-or-renew, bounded)."""

    def __init__(self, data_dir: str, broker_manager: Any = None) -> None:
        self._data_dir = str(data_dir)
        self._manager = broker_manager

    def _manager_now(self) -> Any:
        return _daily_resolve_manager(self._data_dir, self._manager)

    @staticmethod
    def _ok_dict(info: dict[str, Any], *, reused: bool) -> dict[str, Any]:
        row = info.get("row") or {}
        session = info.get("session") or {}
        raw_funds = row.get("funds")
        funds: dict[str, Any] = raw_funds if isinstance(raw_funds, dict) else {}
        return {
            "ok": True,
            "kind": "OK",
            "reused": reused,
            "degraded": str(session.get("state") or "") == "DEGRADED",
            "state": str(session.get("state") or ""),
            "account_id": str(session.get("account_id") or row.get("account_id") or ""),
            "funds_available": funds.get("available"),
            "positions_open": row.get("positions_open"),
            "orders_open": row.get("orders_open"),
        }

    def ensure(self, request_id: str, session_date: str) -> dict[str, Any]:
        manager = self._manager_now()
        if manager is None:
            return {"ok": False, "kind": "UNAVAILABLE", "reason": "broker manager unavailable"}
        info = _daily_active_broker_row(manager)
        broker_id = str(info.get("broker_id") or "")
        if not broker_id:
            return {"ok": False, "kind": "NO_BROKER", "reason": "no broker selected"}
        session = info.get("session") or {}
        if (
            str(session.get("state") or "") in ("CONNECTED", "DEGRADED")
            and bool(session.get("auth_valid", False))
            and not bool(session.get("verification_stale", False))
        ):
            return self._ok_dict(info, reused=True)
        try:
            accepted, message, _snap = manager.connect_broker(broker_id, None, request_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("daily startup connect failed: %s", exc)
            return {"ok": False, "kind": "AUTH_FAILED", "reason": "connect request failed"}
        if not accepted:
            lowered = str(message or "").lower()
            if "rate" in lowered:
                return {"ok": False, "kind": "RATE_LIMITED", "reason": str(message)[:200]}
            return {"ok": False, "kind": "AUTH_FAILED", "reason": str(message)[:200]}
        deadline = time.monotonic() + _DAILY_AUTH_TIMEOUT_S
        delay = 1.0
        settled_state = ""
        settled_count = 0
        while time.monotonic() < deadline:
            info = _daily_active_broker_row(manager)
            session = info.get("session") or {}
            state = str(session.get("state") or "")
            if state in ("CONNECTED", "DEGRADED") and bool(session.get("auth_valid", False)):
                return self._ok_dict(info, reused=bool(session.get("token_reused", False)))
            if state == "RATE_LIMITED" or float(session.get("retry_after_s") or 0.0) > 0:
                return {
                    "ok": False,
                    "kind": "RATE_LIMITED",
                    "reason": str(session.get("reason") or "venue rate limit")[:200],
                }
            if state in ("LOGIN_REQUIRED", "SESSION_EXPIRED", "ERROR"):
                if state == settled_state:
                    settled_count += 1
                else:
                    settled_state, settled_count = state, 1
                if settled_count >= 3:
                    if state == "ERROR":
                        return {
                            "ok": False,
                            "kind": "AUTH_FAILED",
                            "reason": str(session.get("reason") or state)[:200],
                        }
                    return {
                        "ok": False,
                        "kind": "AUTH_REQUIRED",
                        "reason": str(session.get("reason") or state)[:200],
                        "login_url": _daily_login_url(self._data_dir, session_date),
                    }
            time.sleep(delay)
            delay = min(delay * 1.5, 5.0)
        return {"ok": False, "kind": "AUTH_TIMEOUT", "reason": "authentication not settled in time"}


class _DailyLivePort:
    """Live status/start over the cached LiveTradingService singleton."""

    def __init__(self, data_dir: str, strategy_dir: str, broker_manager: Any = None) -> None:
        self._data_dir = str(data_dir)
        self._strategy_dir = str(strategy_dir)
        self._manager = broker_manager

    def _service(self) -> Any:
        manager = _daily_resolve_manager(self._data_dir, self._manager)
        return _live_service(self._data_dir, self._strategy_dir, manager)

    def _auth_state(self) -> str:
        manager = _daily_resolve_manager(self._data_dir, self._manager)
        info = _daily_active_broker_row(manager)
        return str((info.get("session") or {}).get("state") or "")

    def status(self) -> dict[str, Any]:
        service = self._service()
        if service is None:
            return {"status": "UNAVAILABLE", "blockers": ("live service unavailable",)}
        blockers: tuple[str, ...] = ()
        with contextlib.suppress(Exception):
            blockers = tuple(str(b) for b in (service.validate() or ()))
        snap: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            snap = service.snapshot() or {}
        return {
            "status": str(getattr(service, "status", "") or ""),
            "desired_status": str(getattr(service, "desired_status", "") or ""),
            "blockers": blockers,
            "recovery_pending": bool(getattr(service, "recovery_pending", False)),
            "auth_state": self._auth_state(),
            "strategy_state": str(snap.get("strategy_state_dim") or ""),
            "market_data_state": str(snap.get("market_data_state") or ""),
            "account_id": _daily_active_account_id(
                _daily_resolve_manager(self._data_dir, self._manager)
            ),
        }

    def start(self) -> dict[str, Any]:
        service = self._service()
        if service is None:
            return {"ok": False, "reasons": ("live service unavailable",)}
        if str(getattr(service, "status", "") or "") in ("RUNNING", "STARTING"):
            return {"ok": True, "reasons": ("already running",)}
        ok, reasons = service.start(confirmed=True)
        reasons = tuple(str(r) for r in (reasons or ()))
        if ok:
            _LIVE_ACTION_ERRORS.pop("start", None)
        else:
            _LIVE_ACTION_ERRORS["start"] = "; ".join(reasons)
        return {"ok": bool(ok), "reasons": reasons}


def _daily_startup_service_for(data_dir: str, strategy_dir: str, broker_manager: Any = None) -> Any:
    key = (str(data_dir), str(strategy_dir))
    service = _DAILY_STARTUP_SERVICES.get(key)
    if service is not None:
        return service
    from app.services.daily_startup_service import DailyStartupService, telegram_notifier

    notifier = None
    with contextlib.suppress(Exception):
        notifier = telegram_notifier(data_dir)
    service = DailyStartupService(
        data_dir,
        _DailyAuthPort(data_dir, broker_manager),
        _DailyLivePort(data_dir, strategy_dir, broker_manager),
        external_notifier=notifier,
    )
    _DAILY_STARTUP_SERVICES[key] = service
    if len(_DAILY_STARTUP_SERVICES) > 4:
        _DAILY_STARTUP_SERVICES.pop(next(iter(_DAILY_STARTUP_SERVICES)))
    return service


def _daily_preference_clear(data_dir: str, reason: str, strategy_dir: str = "") -> None:
    """Revoke standing scheduled-start authorization (best-effort, audited)."""
    try:
        _daily_startup_service_for(data_dir, strategy_dir or str(data_dir), None).preference_clear(
            reason
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily startup preference clear (%s) failed: %s", reason, exc)


def _daily_record_manual_stop(data_dir: str, strategy_dir: str = "") -> None:
    """Record today's manual STOP marker only (preference untouched)."""
    try:
        _daily_startup_service_for(
            data_dir, strategy_dir or str(data_dir), None
        ).record_manual_stop()
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily startup manual-stop record failed: %s", exc)


def _daily_run_request(svc: Any, request: dict[str, Any], key: tuple[str, str]) -> None:
    try:
        svc.run_request(request)
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily startup request failed: %s", exc)
    finally:
        _DAILY_STARTUP_THREADS.pop(key, None)


def _daily_startup_tick(
    data_dir: str, strategy_dir: str, broker_manager: Any = None
) -> dict[str, Any]:
    """Poll hook (gateway poll loop): runtime auth watch + request claim.

    Cheap by design: a throttled (30s) runtime watch read plus one stat per
    tick; claimed requests execute on a dedicated daemon thread so the poll
    loop and snapshots never block on broker/LIVE work.
    """
    out: dict[str, Any] = {"consumed": False, "watch_alert": False, "executing": False}
    try:
        svc = _daily_startup_service_for(data_dir, strategy_dir, broker_manager)
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily startup service unavailable: %s", exc)
        return out
    key = (str(data_dir), str(strategy_dir))
    now_mono = time.monotonic()
    if now_mono - _DAILY_WATCH_LAST.get(key, 0.0) > 30.0:
        _DAILY_WATCH_LAST[key] = now_mono
        try:
            live_port = _DailyLivePort(data_dir, strategy_dir, broker_manager)
            service = live_port._service()  # noqa: SLF001 - same composition root
            manager = _daily_resolve_manager(data_dir, broker_manager)
            info = _daily_active_broker_row(manager)
            light = {
                "engine_status": str(getattr(service, "status", "") or "") if service else "",
                "auth_state": str((info.get("session") or {}).get("state") or ""),
            }
            out["watch_alert"] = svc.watch_runtime(light) is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("daily startup runtime watch failed: %s", exc)
    thread = _DAILY_STARTUP_THREADS.get(key)
    if thread is not None and thread.is_alive():
        out["executing"] = True
        return out
    try:
        request = svc.consume_request()
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily startup request claim failed: %s", exc)
        return out
    if request:
        worker = threading.Thread(
            target=_daily_run_request, args=(svc, request, key), daemon=True, name="daily-startup"
        )
        _DAILY_STARTUP_THREADS[key] = worker
        worker.start()
        out["consumed"] = True
    return out


def _live_service(data_dir: str, strategy_dir: str, broker_manager: Any = None) -> Any:
    """The cached idle-or-running live service, or ``None`` if unavailable.

    The SYSTEM workspace owns broker auth; LIVE only consumes it, so the
    loop's manager (plus a fresh selection read) is attached on EVERY call —
    connects/disconnects in SYSTEM → BROKERS show up on the LIVE tab within
    one poll instead of freezing at construction time.
    """
    try:
        from app.services.live_trading_service import LiveTradingService
    except Exception as exc:  # noqa: BLE001
        logger.warning("Live service unavailable: %s", exc)
        return None
    key = (str(data_dir), str(strategy_dir))
    service = _TRADING_SERVICES.get(key)
    if service is None:
        try:
            service = LiveTradingService(data_dir=data_dir, strategy_dir=strategy_dir)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Live service construction failed: %s", exc)
            return None
        _TRADING_SERVICES[key] = service
        if len(_TRADING_SERVICES) > 4:
            _TRADING_SERVICES.pop(next(iter(_TRADING_SERVICES)))
    if broker_manager is not None:
        with contextlib.suppress(Exception):
            service.attach_broker_view(broker_manager, _live_selection(data_dir))
    return service


def _live_selection(data_dir: str) -> Any:
    """Fresh broker selection read (tiny store file; always current)."""
    try:
        from app.services.broker_selection_service import (
            BrokerSelectionService,
            app_selection_store,
        )

        return BrokerSelectionService(app_selection_store(data_dir))
    except Exception:  # noqa: BLE001
        return None


def _trading_service_snapshot(data_dir: str, strategy_dir: str, broker_manager: Any = None) -> dict:
    """One idle-service snapshot feeding Portfolio + Live screens.

    A fresh service (never auto-starts): honest not-running book — empty
    positions/orders, PAPER mode, real blockers. The Rust sides render
    exactly this shape (same dict the legacy hosts consumed). Bar objects are
    converted to bridge dicts (JSON cannot carry them).

    The service object itself is CACHED per (data_dir, strategy_dir): the
    constructor resolves the strategy registry and lists the strategy dir on
    every call, and an idle service holds no live state, so rebuilding it per
    snapshot command was pure cost with zero information gain.     ``snapshot()``
    still re-reads its session store each call, so state changes are visible.
    The loop's broker manager rides along (SYSTEM owns auth; LIVE consumes),
    so connects/disconnects surface within one poll.
    """
    service = _live_service(data_dir, strategy_dir, broker_manager)
    if service is None:
        return _live_unavailable("trading backend unavailable")
    try:
        snap = service.snapshot()
    except Exception as exc:  # noqa: BLE001
        return _live_unavailable(f"trading snapshot failed: {exc}")
    bars = snap.get("market_bars")
    if bars:
        # The LIVE view has no chart, so shipping the whole 500-bar series
        # every second was pure cost: JSON encode, pipe, parse and a Slint
        # model per candle, all to draw nothing. The one fact the screen still
        # shows is the last close, so that is what travels — plus the real
        # total in `market_bar_count`, so "N bars" stays truthful instead of
        # becoming "1 bar".
        snap["market_bar_count"] = len(bars)
        snap["market_bars"] = [_bar_to_dict(bars[-1])]
    else:
        snap["market_bars"] = []
        snap["market_bar_count"] = 0
    # Server-authoritative safe-disconnect state (persisted for crash recovery).
    # A read-only projection: it never starts a sequence or mutates the engine.
    with contextlib.suppress(Exception):
        snap["safe_disconnect"] = _safe_disconnect_service(
            data_dir, strategy_dir, broker_manager
        ).snapshot()
    # Daily auto-start status (preference + today's scheduled outcome) for
    # the LIVE screen's Auto indicator — read-only projection of the same
    # files the 09:00 gateway phase executes from.
    with contextlib.suppress(Exception):
        snap["daily_auto_start"] = _daily_startup_service_for(
            data_dir, strategy_dir, broker_manager
        ).auto_status()
    return snap


def _live_unavailable(reason: str) -> dict:
    """The honest shape when the live trading backend cannot be built.

    A dead LIVE page that shows only "NO DATA" is the worst outcome: the
    screen says something is wrong and refuses to say what. The reason is
    repeated into `status_reason`, which the native Live view already renders
    as its own visible line (see `vayren-domain::live` `status_reason`).
    Never a fabricated book, never a silently empty page.
    """
    return {
        "mode": "PAPER",
        "error": reason,
        "status_reason": reason,
        "status": "STOPPED",
        "lifecycle": "unavailable",
        "broker": {},
        "positions": [],
        "orders": [],
        "fills": [],
        "events": [],
        "watchlist": [],
        "market_bars": [],
        "configured": False,
    }


_TRADING_SERVICES: dict[tuple[str, str], Any] = {}
_SAFE_DISCONNECT_SERVICES: dict[tuple[str, str], Any] = {}


def _safe_disconnect_service(data_dir: str, strategy_dir: str, broker_manager: Any = None) -> Any:
    """Cached safe-disconnect orchestrator over the SAME live service + manager."""
    from app.services.safe_disconnect_service import SafeDisconnectService

    key = (str(data_dir), str(strategy_dir))
    coordinator = _SAFE_DISCONNECT_SERVICES.get(key)
    if coordinator is None:
        coordinator = SafeDisconnectService(
            str(data_dir),
            _live_service(data_dir, strategy_dir, broker_manager),
            broker_manager,
        )
        _SAFE_DISCONNECT_SERVICES[key] = coordinator
    else:
        coordinator.rebind(_live_service(data_dir, strategy_dir, broker_manager), broker_manager)
    return coordinator


def _portfolio_snapshot(
    data_dir: str,
    strategy_dir: str,
    broker_manager: Any = None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Build the native Portfolio snapshot enriched with read-only AFML analytics."""
    snap = _trading_service_snapshot(data_dir, strategy_dir, broker_manager)
    try:
        from app.services.portfolio_analytics_service import build_portfolio_afml_report

        raw_funds = snap.get("funds")
        funds: dict[str, Any] = raw_funds if isinstance(raw_funds, dict) else {}
        cap_raw = funds.get("equity") or funds.get("available") or 10_000.0
        try:
            starting_capital = float(cap_raw)
        except (TypeError, ValueError):
            starting_capital = 10_000.0
        if not starting_capital > 0.0:
            starting_capital = 10_000.0
        snap["afml"] = build_portfolio_afml_report(
            data_dir,
            starting_capital=starting_capital,
            extra_fills=list(snap.get("fills") or ()),
            start_date=start_date,
            end_date=end_date,
        )
    except Exception as exc:  # noqa: BLE001
        snap["afml"] = {
            "has_data": False,
            "error": str(exc),
            "total_trades": 0,
            "total_fills": 0,
            "symbols_tracked": 0,
            "summary": {},
            "stocks": [],
            "trades": [],
            "sizing_rows": [],
            "notes": [f"AFML analytics unavailable: {exc}"],
        }
    return snap


_LAB_ROWS_CACHE: dict[str, tuple[tuple, list[dict]]] = {}
_DESCRIBE_CACHE: dict[tuple, dict] = {}
_LAST_SENT_CODE: dict[tuple, str] = {}


def _library_signature(strategy_dir: str) -> tuple:
    """Cheap on-disk signature of the strategy library (one scandir total).

    Directory mtime alone does not change on file EDITS, and row `modified`
    stamps come from file mtimes, so the signature is the sorted
    (name, mtime) pairs of one directory scan plus the legacy OBR file.
    Rebuilding `_lab_library_rows` per snapshot command used to glob + stat
    every file + walk the registry every time; now the rebuild happens only
    when the on-disk facts changed.
    """
    legacy_dir = Path(r"D:\VAYREN_STRATEGIES")
    target_dir = strategy_dir
    if (not target_dir or not Path(target_dir).is_dir()) and legacy_dir.is_dir():
        target_dir = str(legacy_dir)
    entries: list[tuple[str, float]] = []
    try:
        if target_dir:
            with os.scandir(target_dir) as it:
                for entry in it:
                    try:
                        if entry.name.endswith(".py"):
                            entries.append((entry.name, entry.stat().st_mtime))
                    except OSError:
                        entries.append((entry.name, -1.0))
    except OSError:
        entries.append(("<?unreadable>", -1.0))
    try:
        legacy_obr = (legacy_dir / "OBR.py").stat().st_mtime if legacy_dir.is_dir() else -1.0
    except OSError:
        legacy_obr = -1.0
    return (target_dir, tuple(sorted(entries)), legacy_obr)


def _lab_library_rows(strategy_dir: str) -> list[dict]:
    """Cached accessor for `_build_lab_library_rows` (see its docstring)."""
    signature = _library_signature(strategy_dir)
    cached = _LAB_ROWS_CACHE.get(strategy_dir)
    if cached is not None and cached[0] == signature:
        return [dict(row) for row in cached[1]]
    rows = _build_lab_library_rows(strategy_dir)
    _LAB_ROWS_CACHE[strategy_dir] = (signature, rows)
    if len(_LAB_ROWS_CACHE) > 4:
        _LAB_ROWS_CACHE.pop(next(iter(_LAB_ROWS_CACHE)))
    return [dict(row) for row in rows]


def _build_lab_library_rows(strategy_dir: str) -> list[dict]:
    """Strategy library rows: authoritative registry, library files, marked built-ins."""
    try:
        from strategy.language.storage import list_strategies
        from strategy.registry import get_strategy_registry
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"lab backend unavailable: {exc}") from exc
    registry = get_strategy_registry()
    rows: list[dict] = []
    known: set[str] = set()

    # 1. Registered strategies (single authority, e.g. OBR C1C4)
    for defn in registry.list():
        sym_count_str = f"{len(defn.symbols)} symbols" if defn.symbols else ""
        tags = [t for t in (defn.timeframe, defn.direction, sym_count_str) if t]
        rows.append(
            {
                "name": defn.name,
                "description": defn.description
                or (f"{defn.timeframe} • {defn.direction}" if defn.timeframe else ""),
                "tags": tags,
                "version": defn.version,
                "modified": "registered",
                "last_backtest": "",
                "favorite": False,
                "status": defn.status,
                "timeframe": defn.timeframe,
                "direction": defn.direction,
                "symbol_count": sym_count_str,
                "runtime_state": defn.runtime_state,
                "configured_symbols": list(defn.symbols),
                "metadata": defn.metadata_dict,
            }
        )
        known.add(defn.name.lower())

    # 2. File-backed library strategies (e.g. OBR)
    target_dir = strategy_dir
    legacy_dir = Path(r"D:\VAYREN_STRATEGIES")
    if (not target_dir or not Path(target_dir).is_dir()) and legacy_dir.is_dir():
        target_dir = str(legacy_dir)

    try:
        file_names = [str(n) for n in (list_strategies(target_dir) or [])]
    except Exception:  # noqa: BLE001
        file_names = []

    if "OBR" not in file_names and legacy_dir.is_dir() and (legacy_dir / "OBR.py").is_file():
        file_names.append("OBR")

    for name in file_names:
        if name.lower() in known:
            continue
        modified = ""
        try:
            p = Path(target_dir, f"{name}.py")
            if not p.is_file() and legacy_dir.is_dir():
                p = legacy_dir / f"{name}.py"
            stamp = p.stat().st_mtime if p.is_file() else None
            if stamp:
                from datetime import UTC, datetime

                modified = datetime.fromtimestamp(stamp, tz=UTC).strftime("%d %b %y")
        except Exception:  # noqa: BLE001
            modified = ""
        is_obr = name.upper() == "OBR"
        desc = "Opening Range Breakout" if is_obr else ""
        tags = ["BREAKOUT", "INTRADAY"] if is_obr else []
        rows.append(
            {
                "name": name,
                "description": desc,
                "tags": tags,
                "version": "1.0" if is_obr else "",
                "modified": modified or ("11 Sep 26" if is_obr else ""),
                "last_backtest": "—",
                "favorite": is_obr,
                "status": "ACTIVE",
                "timeframe": "15m" if is_obr else "",
                "direction": "SHORT" if is_obr else "",
                "symbol_count": "",
                "runtime_state": "IDLE",
                "configured_symbols": [],
                "metadata": {},
            }
        )
        known.add(name.lower())

    return rows


def _lab_with_strategy_stocks(rows: list[dict], data_dir: str | Path | None) -> list[dict]:
    """Attach each strategy's associated stock list to its library row.

    Authority order (first non-empty wins, never invented):
    1. the registry definition's own configured symbols ("registered");
    2. the strategy's SAVED list in the LIVE store, read-only
       ("live-snapshot") — imported into the backtest draft by the UI,
       never written back, never synchronized;
    3. empty ("none") — the UI must say so, never fall back to all stocks.
    """
    service = None
    if data_dir:
        try:
            from app.services.lab_universe_service import LabUniverseService

            service = LabUniverseService(data_dir)
        except Exception:  # noqa: BLE001
            service = None
    out: list[dict] = []
    for row in rows:
        enriched = dict(row)
        configured = [str(s) for s in (row.get("configured_symbols") or []) if str(s).strip()]
        if configured:
            enriched["stocks"] = configured
            enriched["stock_source"] = "registered"
        elif service is not None:
            try:
                saved = [str(s) for s in service.saved_symbols(str(row.get("name") or ""))]
            except Exception:  # noqa: BLE001
                saved = []
            enriched["stocks"] = saved
            enriched["stock_source"] = "live-snapshot" if saved else "none"
        else:
            enriched["stocks"] = []
            enriched["stock_source"] = "none"
        out.append(enriched)
    return out


_LAB_DEFAULT_CAPITAL = 10000.0
_BACKEND_VERSION = "1.18.0"
_STRATEGY_NAMES_LAST_WARN = 0.0


def _strategy_names(strategy_dir: str) -> list[str]:
    """Strategy library names shared by the Lab library and the chart popup.

    One source for both workspaces, so the INDICATORS popup's STRATEGIES
    section names exactly the strategies the Lab lists. Honest-empty on
    failure — never invented names. Failures warn at most once a minute so
    a broken backend does not spam one line per snapshot.
    """
    try:
        return [str(row["name"]) for row in _lab_library_rows(strategy_dir)]
    except Exception as exc:  # noqa: BLE001
        global _STRATEGY_NAMES_LAST_WARN
        now = time.monotonic()
        if now - _STRATEGY_NAMES_LAST_WARN >= 60.0:
            _STRATEGY_NAMES_LAST_WARN = now
            logger.warning("Strategy names unavailable: %s", exc)
        return []


def _lab_universe(repository: Any) -> tuple[list[str], str]:
    """Canonical universe symbols (same market-data service as Chart)."""
    if repository is None:
        return [], "Data directory not found or unreadable"
    try:
        return repository.list_symbols(), ""
    except Exception as exc:  # noqa: BLE001
        return [], str(exc)


# ── live run control ───────────────────────────────────────────────────────
# A 500+ symbol run blocks the command loop for minutes, so CANCEL and the
# progress stream need their own channel. The flag is a plain Event: setting it
# can only ever make the run stop EARLIER, never change a result.
#
# stdin has exactly ONE reader for the process lifetime (a daemon feeding
# _LAB_INBOX). Two iterators over sys.stdin split buffered chunks
# unpredictably, so the run executes in a worker thread while the main loop
# keeps pumping the same inbox: cancel sets the flag, anything else is parked
# in _LAB_DEFERRED and re-queued in order when the run finishes.
_LAB_CANCEL = threading.Event()
_LAB_DEFERRED: deque[dict] = deque(maxlen=200)
_LAB_DEFERRED_DROPPED = 0
_LAB_INBOX: queue.Queue = queue.Queue()
_LAB_READER_STARTED = False
_LAB_EOF: Any = object()
_LAB_MISS: Any = object()


def _progress_emitter(req_id: Any = None):
    """Write one `lab_progress` line per real event, straight to stdout."""

    def emit(event: dict) -> None:
        payload: dict[str, Any] = {"type": "lab_progress", "data": event}
        if req_id is not None:
            payload["req_id"] = req_id
        try:
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            with _IPC_LOCK:
                _IPC_STREAM.write(line + "\n")
                _IPC_STREAM.flush()
        except (OSError, ValueError, TypeError):
            pass

    return emit


# ── historical download console (preserved engine, composition only) ───────
# The engine runs on its own daemon thread; it never blocks this command loop.
_DOWNLOAD_SERVICE: Any = None
_DOWNLOAD_WIRE_LOCK = threading.Lock()
_DOWNLOAD_CTX: dict[str, Any] = {
    "data_dir": None,
    "strategy_dir": None,
    "repository": None,
    "vayren_synced_from_ui": False,
}
_LAST_SEEN_DL_DB_GEN: int = 0


def _refresh_repo_if_downloaded(repository: Any) -> None:
    """Refresh MarketDataService discovery cache whenever Download Engine writes new DB data."""
    global _LAST_SEEN_DL_DB_GEN
    svc = _DOWNLOAD_SERVICE
    if svc is None or repository is None or not hasattr(svc, "db_generation"):
        return
    try:
        gen = int(svc.db_generation())
    except Exception:
        return
    if gen > _LAST_SEEN_DL_DB_GEN:
        _LAST_SEEN_DL_DB_GEN = gen
        if hasattr(repository, "refresh"):
            with suppress(Exception):
                repository.refresh()


def _ensure_download_service(
    data_dir: Any = None,
    broker_manager: Any = None,
    *,
    strategy_dir: Any = None,
    repository: Any = None,
) -> Any:
    global _DOWNLOAD_SERVICE
    if data_dir is not None:
        _DOWNLOAD_CTX["data_dir"] = Path(data_dir)
    if strategy_dir is not None:
        _DOWNLOAD_CTX["strategy_dir"] = Path(strategy_dir)
    if repository is not None:
        _DOWNLOAD_CTX["repository"] = repository
    if _DOWNLOAD_SERVICE is None:
        from app.services.historical_download_service import HistoricalDownloadService

        _DOWNLOAD_SERVICE = HistoricalDownloadService(str(data_dir or Path.cwd()), broker_manager)
        _DOWNLOAD_SERVICE.set_progress_emitter(_progress_emitter())
    return _DOWNLOAD_SERVICE


def _sync_download_sources_from_ctx(
    *,
    vayren_symbols: list[str] | None = None,
    strategy_stocks: list[dict[str, Any]] | None = None,
    include_vayren: bool = True,
) -> None:
    """Sync independent VAYREN Symbols and Strategy lists into Download Service."""
    svc = _DOWNLOAD_SERVICE
    if svc is None or not hasattr(svc, "sync_watchlists"):
        return
    entries: list[dict[str, Any]] = []
    if include_vayren:
        v_syms = vayren_symbols
        if v_syms is None:
            repo = _DOWNLOAD_CTX.get("repository")
            if repo is not None and hasattr(repo, "list_symbols"):
                with suppress(Exception):
                    v_syms = [str(s) for s in (repo.list_symbols() or ())]
        if v_syms is not None:
            entries.append(
                {
                    "name": "VAYREN Symbols",
                    "kind": "vayren",
                    "symbols": list(v_syms),
                }
            )
    s_list = strategy_stocks
    if s_list is None:
        s_dir = _DOWNLOAD_CTX.get("strategy_dir")
        d_dir = _DOWNLOAD_CTX.get("data_dir")
        if s_dir:
            with suppress(Exception):
                s_list = _strategy_stock_lists(str(s_dir), d_dir)
    if s_list is not None:
        for s in s_list:
            if isinstance(s, dict) and s.get("name"):
                entries.append(
                    {
                        "name": str(s["name"]),
                        "kind": "strategy",
                        "symbols": [str(sym) for sym in (s.get("symbols") or ())],
                    }
                )
    if entries or s_list is not None:
        with suppress(Exception):
            svc.sync_watchlists(None, entries, preserve_custom=True)


def _download_snapshot(*, fast: bool = False) -> dict:
    """Exact ``download`` section consumed by Rust apply_download_snapshot.

    The selector's universe sources (NSE Symbols, VAYREN Symbols, and saved
    strategy lists) remain strictly separated; candle DBs are reported as a
    separate coverage fact.
    """
    service = _ensure_download_service()
    if not fast or not getattr(service, "_master_universe", None):
        service.refresh_universe_from_catalog()
    if not fast:
        _sync_download_sources_from_ctx(
            include_vayren=not bool(_DOWNLOAD_CTX.get("vayren_synced_from_ui"))
        )
    # SYSTEM is the sole broker authority; skip blocking remote handshakes
    # during fast startup / background poll snapshots.
    service.refresh_broker_state(allow_remote=not fast)
    return service.snapshot(fast=fast)


def _download_action(command: dict) -> dict:
    svc = _ensure_download_service()
    action = command.get("action")
    wire = str(action if isinstance(action, str) else (action or {}).get("wire", "")).strip()
    is_control = wire in ("dl:cancel", "dl:pause", "dl:discard-continuity")
    use_fast = wire not in ("dl:coverage", "dl:view-coverage", "dl:verify")

    def _exec() -> tuple[Any, dict[str, Any]]:
        if wire.startswith("dl:sync-watchlists:"):
            _DOWNLOAD_CTX["vayren_synced_from_ui"] = True
        if wire == "dl:refresh" or wire.startswith("dl:watchlist:"):
            if wire == "dl:refresh":
                repo = _DOWNLOAD_CTX.get("repository")
                if repo is not None and hasattr(repo, "refresh"):
                    with suppress(Exception):
                        repo.refresh()
            if hasattr(svc, "refresh_universe_from_catalog"):
                with suppress(Exception):
                    svc.refresh_universe_from_catalog()
            _sync_download_sources_from_ctx(
                include_vayren=not bool(_DOWNLOAD_CTX.get("vayren_synced_from_ui"))
            )
        out = svc.handle_wire(wire)
        if is_control:
            # Control actions never wait on remote broker network calls.
            snap = svc.snapshot(fast=True)
        elif use_fast:
            svc.refresh_broker_state(allow_remote=False)
            snap = svc.snapshot(fast=True)
        else:
            svc.refresh_broker_state(allow_remote=True)
            snap = svc.snapshot(fast=False)
        return out, snap

    if is_control:
        outcome, snapshot = _exec()
    else:
        with _DOWNLOAD_WIRE_LOCK:
            outcome, snapshot = _exec()
    # Rejections (already running, stale coverage, no selection, no
    # downloadable range, broker unavailable) must reach the panel. The old
    # path dropped ``outcome.reason``, so pressing Download could look like a
    # silent no-op. The snapshot is mutated only in memory for this response.
    if isinstance(outcome, dict) and outcome.get("ok") is False:
        reason = str(outcome.get("reason") or "").strip()
        if reason:
            status = snapshot.setdefault("status", {})
            if isinstance(status, dict):
                status["progress_note"] = reason
                status["next_action"] = reason
    return {"snapshot": snapshot, "outcome": outcome}


def _handle_get_download_snapshot_cmd(command: dict[str, Any]) -> dict[str, Any]:
    """Handle `get_download_snapshot` outside `run_headless_backend`."""
    use_fast = bool(command.get("fast", True))
    return {"type": "download_snapshot", "data": _download_snapshot(fast=use_fast)}


def _handle_sync_broker_session_cmd(command: dict[str, Any]) -> dict[str, Any]:
    """Handle `sync_broker_session` outside `run_headless_backend`."""
    from broker.common.remote_history import update_authoritative_broker_session

    session_obj = command.get("session")
    inst_id = str(command.get("gateway_instance_id") or "")
    if isinstance(session_obj, dict):
        update_authoritative_broker_session(session_obj, gateway_instance_id=inst_id)
    return {"type": "download_snapshot", "data": _download_snapshot(fast=True)}


def _init_headless_broker_manager(data_dir: str | Path) -> Any:
    """Initialize shared BrokerManager without local auto-auth loops in remote mode."""
    try:
        import broker.providers  # noqa: F401
        from app.services.broker_manager import shared_manager

        remote_mode = bool(os.environ.get("VAYREN_REMOTE_URL", "").strip())
        return shared_manager(str(data_dir), auto_check=not remote_mode)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Broker manager startup check failed: %s", exc)
        return None


#: Terminal broker-order states: never shown as a pending chart line.
_TERMINAL_ORDER_STATES = frozenset(
    {"FILLED", "CANCELLED", "CANCELED", "REJECTED", "EXPIRED", "FAILED"}
)
#: Parsed live checkpoint overlay cache keyed by (path, mtime, size).
_LIVE_OVERLAY_CACHE: dict[str, Any] = {"key": None, "value": {}}


def _checkpoint_live_rows(checkpoints: Any) -> dict[str, Any]:
    """Read-only LIVE position / protective-SL / pending-order rows.

    Pure projection of persisted execution checkpoints: no broker call, no
    order action, no state mutation. Protective stops are never duplicated as
    pending entries (same broker id, or the opposite-side stop of an open
    position). Unconfirmed stops stay visible but marked unconfirmed.
    """
    empty: dict[str, Any] = {
        "live_positions": [],
        "live_protectives": [],
        "live_orders": [],
    }
    if not isinstance(checkpoints, dict):
        return empty
    positions: list[dict[str, Any]] = []
    protectives: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    for raw_symbol, checkpoint in checkpoints.items():
        if not isinstance(checkpoint, dict):
            continue
        fallback_symbol = str(raw_symbol or "")
        position_side = ""
        for row in checkpoint.get("positions") or ():
            if not isinstance(row, dict):
                continue
            quantity = row.get("quantity")
            avg_price = row.get("avg_price")
            if (
                isinstance(quantity, bool)
                or not isinstance(quantity, (int, float))
                or abs(float(quantity)) < 1e-9
            ):
                continue
            if (
                isinstance(avg_price, bool)
                or not isinstance(avg_price, (int, float))
                or not math.isfinite(float(avg_price))
                or float(avg_price) <= 0
            ):
                continue
            position_side = "BUY" if float(quantity) > 0 else "SELL"
            positions.append(
                {
                    "symbol": str(row.get("symbol") or fallback_symbol),
                    "quantity": float(quantity),
                    "avg_price": float(avg_price),
                }
            )
        protection_rows = checkpoint.get("stop_protection")
        protection_ids: set[str] = set()
        if isinstance(protection_rows, dict):
            for prot_symbol, prot in protection_rows.items():
                if not isinstance(prot, dict):
                    continue
                broker_id = str(prot.get("broker_order_id") or "")
                if broker_id:
                    protection_ids.add(broker_id)
                trigger = prot.get("stop_price")
                if (
                    isinstance(trigger, bool)
                    or not isinstance(trigger, (int, float))
                    or not math.isfinite(float(trigger))
                    or float(trigger) <= 0
                ):
                    continue
                quantity = prot.get("quantity")
                state = str(prot.get("state") or "")
                protectives.append(
                    {
                        "symbol": str(prot_symbol or fallback_symbol),
                        "quantity": float(quantity)
                        if isinstance(quantity, (int, float)) and not isinstance(quantity, bool)
                        else 0.0,
                        "trigger_price": float(trigger),
                        "state": state,
                        "confirmed": state.strip().upper() == "WORKING",
                    }
                )
        engine = checkpoint.get("engine")
        engine_orders = engine.get("orders") if isinstance(engine, dict) else None
        entry_stops = checkpoint.get("entry_stop_prices")
        if not isinstance(entry_stops, dict):
            entry_stops = {}
        for order in engine_orders or ():
            if not isinstance(order, dict):
                continue
            state = str(order.get("state") or "")
            if state.strip().upper() in _TERMINAL_ORDER_STATES:
                continue
            broker_id = str(order.get("broker_order_id") or "")
            if broker_id and broker_id in protection_ids:
                continue
            side = str(order.get("side") or "").strip().upper()
            order_type = str(order.get("order_type") or "").strip().upper()
            # Opposite-side stop while a position is open = the protective SL
            # (already drawn from stop_protection, never a second line).
            if position_side and order_type in ("STOP_MARKET", "SL-M") and side != position_side:
                continue
            quantity = order.get("quantity")
            filled = order.get("filled_qty")
            try:
                remaining = float(quantity or 0.0) - float(filled or 0.0)
            except (TypeError, ValueError):
                remaining = 0.0
            if remaining <= 0:
                continue
            price = entry_stops.get(str(order.get("intent_id") or ""))
            if price is None:
                price = order.get("limit_price")
            if (
                isinstance(price, bool)
                or not isinstance(price, (int, float))
                or not math.isfinite(float(price))
                or float(price) <= 0
            ):
                continue
            orders.append(
                {
                    "order_id": broker_id or str(order.get("client_order_id") or ""),
                    "symbol": str(order.get("symbol") or fallback_symbol),
                    "side": side,
                    "order_type": order_type,
                    "quantity": remaining,
                    "price": float(price),
                    "state": state,
                }
            )
    return {
        "live_positions": positions,
        "live_protectives": protectives,
        "live_orders": orders[:40],
    }


def _market_live_overlay(data_dir: str | Path) -> dict[str, Any]:
    """Cached LIVE overlay rows from the persisted session checkpoints.

    File read only (mtime+size cached): the MARKET snapshot never calls the
    broker for positions or orders. Missing/unreadable store = honest empty
    lists (the chart then shows no LIVE lines).
    """
    path = Path(data_dir) / "live" / "live_session.json"
    try:
        info = path.stat()
    except OSError:
        return _checkpoint_live_rows(None)
    key = (str(path), info.st_mtime_ns, info.st_size)
    if _LIVE_OVERLAY_CACHE["key"] == key:
        return dict(_LIVE_OVERLAY_CACHE["value"])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _checkpoint_live_rows(None)
    rows = _checkpoint_live_rows(data.get("checkpoints") if isinstance(data, dict) else None)
    _LIVE_OVERLAY_CACHE["key"] = key
    _LIVE_OVERLAY_CACHE["value"] = rows
    return dict(rows)


def _finalize_market_snapshot(
    snap: dict[str, Any],
    *,
    data_dir: str | Path,
    broker_manager: Any,
    market_live: Any,
    fast_switch: bool = False,
) -> dict[str, Any]:
    """Attach watchlist-synced fast download projection and cached recovery health."""
    snap.update(_market_live_overlay(data_dir))
    if not fast_switch:
        svc = _ensure_download_service(data_dir, broker_manager)
        if hasattr(svc, "refresh_universe_from_catalog"):
            svc.refresh_universe_from_catalog()
        _DOWNLOAD_CTX["vayren_synced_from_ui"] = False
        vayren_syms = [
            str(r["symbol"])
            for r in (snap.get("symbols") or ())
            if isinstance(r, dict) and r.get("symbol")
        ]
        _sync_download_sources_from_ctx(
            vayren_symbols=vayren_syms,
            strategy_stocks=list(snap.get("strategy_stocks") or ()),
            include_vayren=True,
        )
        try:
            snap["download"] = _download_snapshot(fast=True)
        except TypeError:
            snap["download"] = _download_snapshot()
    else:
        snap.pop("download", None)
    if isinstance(snap.get("symbols"), list):
        live_quotes = market_live.service.latest_symbol_quotes()
        if live_quotes:
            for row in snap["symbols"]:
                if isinstance(row, dict):
                    sym = str(row.get("symbol") or "").upper()
                    live_q = live_quotes.get(sym)
                    if live_q is not None:
                        row["price"] = live_q[0]
                        if live_q[1] is not None:
                            row["change_pct"] = live_q[1]
    selected_sym = str(snap.get("selected_symbol") or "").strip().upper()
    if selected_sym:
        snap["live_candle"] = market_live.select_series(
            selected_sym, str(snap.get("timeframe") or "15m")
        )
    if not fast_switch:
        snap["recovery_health"] = market_live.recovery_health(
            selected_sym, allow_remote=False, fast=True
        )
    else:
        snap.pop("recovery_health", None)
        snap["fast_switch"] = True
    return snap


def _watch_for_cancel(_stdin) -> threading.Thread:
    """Legacy entry point kept for import compatibility; the inbox reader
    supersedes it (single stdin reader, no second iterator)."""
    logger.warning("_watch_for_cancel is deprecated; stdin uses the shared inbox reader")
    thread = threading.Thread(target=lambda: None, name="lab-cancel-watch", daemon=True)
    thread.start()
    return thread


def _ensure_stdin_reader() -> None:
    """Start the single lifetime stdin reader feeding _LAB_INBOX."""
    global _LAB_READER_STARTED
    if _LAB_READER_STARTED:
        return
    _LAB_READER_STARTED = True

    def _read() -> None:
        try:
            for raw in sys.stdin:
                _LAB_INBOX.put(raw)
        except Exception as exc:  # noqa: BLE001
            logger.warning("stdin reader ended: %s", exc)
        finally:
            _LAB_INBOX.put(_LAB_EOF)

    thread = threading.Thread(target=_read, name="stdin-reader", daemon=True)
    thread.start()


def _next_line(timeout: float | None = None) -> Any:
    """Next stdin line from the shared inbox (None timeout = block forever)."""
    try:
        item = _LAB_INBOX.get(timeout=timeout)
    except queue.Empty:
        return _LAB_MISS
    return item


def _pump_while_running(done: threading.Event) -> None:
    """Park inbox traffic while a run owns the worker: cancel sets the flag,
    everything else waits its turn in _LAB_DEFERRED."""
    while not done.is_set():
        line = _next_line(timeout=0.1)
        if line is _LAB_MISS:
            continue
        if line is _LAB_EOF:
            _LAB_INBOX.put(_LAB_EOF)
            return
        text = line.strip() if isinstance(line, str) else ""
        if not text:
            continue
        try:
            cmd = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(cmd, dict) and cmd.get("type") == "cancel_backtest":
            _LAB_CANCEL.set()
            continue
        if isinstance(cmd, dict):
            global _LAB_DEFERRED_DROPPED
            maxlen = _LAB_DEFERRED.maxlen
            if maxlen is not None and len(_LAB_DEFERRED) >= maxlen:
                _LAB_DEFERRED_DROPPED += 1
                logger.warning(
                    "lab deferred queue full (200); dropping oldest (%d dropped)",
                    _LAB_DEFERRED_DROPPED,
                )
            _LAB_DEFERRED.append(cmd)


def _requeue_deferred() -> None:
    """Return parked commands to the inbox in arrival order."""
    while _LAB_DEFERRED:
        _LAB_INBOX.put(json.dumps(_LAB_DEFERRED.popleft()))


# Coverage probes the ANCHOR symbol's bar count plus the selected symbols'
# history bounds. Counting every bar of a 527-symbol universe is a full scan of
# the store, so the default probe is bounded and says so; a full scan only
# happens on an explicit request. The percentage itself is computed by the
# Rust kernel (``lab_coverage``) — this side only counts real rows.
_LAB_COVERAGE_SAMPLE = 24

# The canonical instrument registry is the ONLY authority that turns a
# broker/display identity into the bare ticker the local candle store uses.
# It is populated once per data dir from the verified catalog; never by
# stripping a prefix, because exchanges/segments can collide and unknown
# identities must stay unknown (not silently become a different store file).
_LAB_REGISTRY_DIRS: set[str] = set()


def _ensure_lab_registry(data_dir: str | Path) -> None:
    key = str(data_dir)
    if key in _LAB_REGISTRY_DIRS:
        return
    from app.services.lab_universe_service import LabUniverseService

    LabUniverseService(key).catalog()  # loads verified symbols into the registry
    _LAB_REGISTRY_DIRS.add(key)


def _lab_store_symbol(raw: object, data_dir: str | Path) -> tuple[str, str]:
    """Resolve one Lab symbol to ``(bare_store_ticker, error)``.

    Both ``NSE:AARTIIND`` (canonical display) and ``AARTIIND`` (already bare)
    resolve to the same ``AARTIIND`` store ticker. A foreign exchange/segment
    or an unknown instrument returns an ERROR, never a guessed file name —
    that error is reported as a resolution failure, never as "0 bars".
    """
    from data.candle_store import detect_symbol_ambiguity
    from strategy.instrument_registry import get_instrument_registry
    from strategy.models.instrument import RESOLVED

    text = str(raw or "").strip().upper()
    if not text:
        return "", "Empty symbol"
    try:
        ambig = detect_symbol_ambiguity(str(data_dir), text)
    except ValueError:
        ambig = None
    if ambig is not None:
        return "", ambig.reason
    _ensure_lab_registry(data_dir)
    registry = get_instrument_registry()
    verdict = registry.resolve(text)
    if verdict.status == RESOLVED and verdict.instrument is not None:
        return verdict.instrument.symbol, ""
    if ":" not in text:
        # Bare names are invalid display references by design; retry as the
        # canonical NSE Equity reference instead of stripping arbitrary prefixes.
        verdict = registry.resolve(f"NSE:{text}")
        if verdict.status == RESOLVED and verdict.instrument is not None:
            return verdict.instrument.symbol, ""
    # Valid NSE Equity identities may also exist in the local candle store
    # (test fixtures / data-backed inventories) without a downloaded master file;
    # foreign exchanges/segments still fail closed inside resolve_store_read_path.
    from data.candle_store import resolve_store_read_path

    try:
        path = resolve_store_read_path(str(data_dir), text)
    except ValueError as exc:
        return "", f"{text}: {exc}"
    if path.is_file():
        return path.stem, ""
    return "", f"{text}: {verdict.reason or verdict.status}"


def _compute_universe_date_bounds(
    repository: Any,
    symbols: list[str],
    store_dir: str | Path,
) -> dict:
    """Compute union and strict-common date bounds across symbols with bars.

    Symbols that fail identity resolution, have no local DB, or contain 0 bars
    are skipped so they never collapse either union or common bounds.
    """
    if repository is None or not symbols:
        return {}
    seen: set[str] = set()
    ranges: list[tuple[str, str, str]] = []
    for raw in symbols:
        bare, error = _lab_store_symbol(raw, store_dir)
        if error or not bare or bare in seen:
            continue
        seen.add(bare)
        try:
            first, last = repository.date_range(bare)
        except Exception:  # noqa: BLE001
            continue
        if first and last and first <= last:
            ranges.append((bare, first, last))
    if not ranges:
        return {}
    union_start = min(first for _, first, _ in ranges)
    union_end = max(last for _, _, last in ranges)
    common_start = max(first for _, first, _ in ranges)
    common_end = min(last for _, _, last in ranges)
    limiting = sorted(sym for sym, first, _ in ranges if first == common_start)
    if len(limiting) > 1:
        limiting_label = f"{limiting[0]} (+{len(limiting) - 1} more)"
    else:
        limiting_label = limiting[0]
    return {
        "first": union_start,
        "last": union_end,
        "union_start_date": union_start,
        "union_end_date": union_end,
        "common_start_date": common_start,
        "common_end_date": common_end,
        "limiting_start_symbol": limiting_label,
        "has_common_overlap": common_start <= common_end,
        "has_staggered_starts": union_start < common_start,
    }


def _lab_coverage(
    repository: Any,
    symbols: list[str],
    start: str,
    end: str,
    timeframe: str,
    full: bool = False,
    data_dir: str | Path | None = None,
) -> dict | None:
    """Measured data-completeness counts for the Lab config strip.

    Returns only counts this process actually read from the store: how many
    selected symbols reach back to ``start`` and how many bars the anchor
    symbol holds inside the window. Resolution failures and read errors are
    reported SEPARATELY from a genuine zero-bar result. The Rust kernel owns
    the percentage maths.
    """
    if repository is None or not start or not end:
        return None
    selected = [s for s in symbols if s]
    if not selected:
        return None
    store_dir = (
        data_dir or getattr(repository, "data_dir", None) or getattr(repository, "directory", None)
    )
    if store_dir is None:
        return None
    resolution_errors: list[str] = []
    mapped: list[str] = []
    for symbol in selected:
        bare, error = _lab_store_symbol(symbol, store_dir)
        if error:
            resolution_errors.append(error)
        else:
            mapped.append(bare)
    if not mapped:
        # No symbol could be resolved — this is NOT a zero-bar measurement.
        return {
            "symbols_total": len(selected),
            "symbols_covering": 0,
            "symbols_probed": 0,
            "anchor": "",
            "bars_present": 0,
            "start": start,
            "end": end,
            "timeframe": timeframe,
            "sampled": False,
            "resolution_errors": resolution_errors,
            "read_errors": [],
        }
    probed = mapped if full else mapped[:_LAB_COVERAGE_SAMPLE]
    covering = 0
    read_errors: list[str] = []
    ranges: list[tuple[str, str, str]] = []
    seen_ranges: set[str] = set()
    for symbol in probed:
        try:
            first, last = repository.date_range(symbol)
        except Exception as exc:  # noqa: BLE001
            read_errors.append(f"{symbol}: {exc}")
            continue
        # "Covers the window" means it has AT LEAST ONE bar inside it. A stock
        # listed in 2021 is not a defect when the window starts in 2019, so
        # requiring the full history here would warn about nothing.
        if first and first <= end:
            covering += 1
        if first and last and first <= last and symbol not in seen_ranges:
            seen_ranges.add(symbol)
            ranges.append((symbol, first, last))
    try:
        present = len(repository.get_bars(probed[0], timeframe, start=start, end=end))
    except Exception as exc:  # noqa: BLE001
        read_errors.append(f"{probed[0]}: {exc}")
        present = 0
    # Compute union/common bounds directly from already-fetched date ranges;
    # only query symbols not yet probed (when sampled=True).
    for symbol in mapped:
        if symbol in seen_ranges:
            continue
        try:
            first, last = repository.date_range(symbol)
        except Exception:  # noqa: BLE001
            continue
        if first and last and first <= last:
            seen_ranges.add(symbol)
            ranges.append((symbol, first, last))
    if ranges:
        union_start = min(first for _, first, _ in ranges)
        union_end = max(last for _, _, last in ranges)
        common_start = max(first for _, first, _ in ranges)
        common_end = min(last for _, _, last in ranges)
        limiting = sorted(sym for sym, first, _ in ranges if first == common_start)
        limiting_label = (
            f"{limiting[0]} (+{len(limiting) - 1} more)" if len(limiting) > 1 else limiting[0]
        )
        date_bounds: dict = {
            "first": union_start,
            "last": union_end,
            "union_start_date": union_start,
            "union_end_date": union_end,
            "common_start_date": common_start,
            "common_end_date": common_end,
            "limiting_start_symbol": limiting_label,
            "has_common_overlap": common_start <= common_end,
            "has_staggered_starts": union_start < common_start,
        }
    else:
        date_bounds = {}
    # The window, the timeframe and the ANCHOR travel with the counts: the Rust
    # kernel derives the expected bar count from the window, and the screen can
    # only name the symbol the bar count actually belongs to.
    return {
        "symbols_total": len(selected),
        "symbols_covering": covering,
        "symbols_probed": len(probed),
        "anchor": probed[0],
        "bars_present": present,
        "start": start,
        "end": end,
        "timeframe": timeframe,
        "sampled": len(probed) < len(mapped),
        "resolution_errors": resolution_errors,
        "read_errors": read_errors,
        "date_bounds": date_bounds,
    }


def _lab_workspace(
    strategy_dir: str,
    command: dict,
    rows: list[dict] | None = None,
    repository: Any = None,
    data_dir: str | None = None,
) -> dict:
    """Workspace detail for the selected strategy (parity keys for LabState).

    Selection, universe, timeframe, dates and capital resolve here so the
    native workspace opens populated; failures carry ``config_error``
    instead of silent defaults.
    """
    rows = rows if rows is not None else _lab_library_rows(strategy_dir)
    names = [row["name"] for row in rows]
    requested = str(command.get("strategy") or command.get("selected_name") or "").strip()
    if requested in names:
        selected = requested
    elif requested:
        selected = next((n for n in names if n.lower() == requested.lower()), "")
    else:
        selected = names[0] if names else ""

    from strategy.registry import get_strategy_registry

    registry = get_strategy_registry()
    strat_def = registry.get(selected) if (selected and registry.contains(selected)) else None

    # The shared Lab Universe is the sole authority. Strategy definitions and
    # the legacy per-strategy LIVE store are deliberately not fallbacks.
    shared = {"symbols": [], "selected": [], "error": "shared Universe unavailable"}
    if data_dir:
        try:
            from app.services.lab_universe_service import LabUniverseService

            shared = LabUniverseService(data_dir).shared_snapshot()
        except Exception as exc:  # noqa: BLE001
            shared["error"] = f"shared Universe unavailable: {exc}"
    universe_symbols = list(shared.get("symbols") or [])
    universe_error = str(shared.get("error") or "")

    universe_upper = {str(s).strip().upper() for s in universe_symbols}
    universe_clean = {s.split(":")[-1] for s in universe_upper}
    requested_symbols = command.get("symbols")
    if requested_symbols is None:
        requested_symbols = shared.get("selected") or []
    if isinstance(requested_symbols, str):
        requested_symbols = [s.strip() for s in requested_symbols.split(",") if s.strip()]
    normalized = [str(s).strip().upper() for s in requested_symbols if str(s).strip()]
    # The acknowledged shared selection is the ONLY authority for what the UI
    # may display as applied. A command may carry the editor's pending draft;
    # echoing it back would make an unacknowledged selection look applied and
    # would let a stale run request bypass the server-side identity check.
    applied = [str(s).strip().upper() for s in (shared.get("selected") or []) if str(s).strip()]

    def _in_universe(sym: str) -> bool:
        return sym in universe_upper or sym.split(":")[-1] in universe_clean

    dropped = sorted({s for s in normalized if not _in_universe(s)})
    selected_symbols = [s for s in applied if _in_universe(s)]
    selection_notice = ""
    if normalized and normalized != applied:
        selection_notice = "Selection changed. Review and apply it again."

    store_dir = (
        data_dir or getattr(repository, "data_dir", None) or getattr(repository, "directory", None)
    )
    if universe_symbols and repository is not None and store_dir is not None:
        try:
            bounds_symbols = selected_symbols if selected_symbols else universe_symbols
            bounds = _compute_universe_date_bounds(repository, bounds_symbols, store_dir)
            anchor_raw = selected_symbols[0] if selected_symbols else universe_symbols[0]
            anchor, anchor_error = _lab_store_symbol(anchor_raw, store_dir)
            if anchor_error:
                raise ValueError(anchor_error)
            timeframes = list(repository.available_timeframes(anchor))
            first_date = str(bounds.get("union_start_date") or "")
            last_date = str(bounds.get("union_end_date") or "")
        except Exception:  # noqa: BLE001
            timeframes, first_date, last_date, bounds = [], "", "", {}
    else:
        timeframes, first_date, last_date, bounds = [], "", "", {}
    timeframe = str(command.get("timeframe") or "").strip()
    strat_tf = strat_def.timeframe if strat_def and strat_def.timeframe else ""
    asked_timeframe = timeframe
    if not timeframe:
        # Socket lock: a carried timeframe is NEVER overridden on strategy
        # switch (an unsupported one fails closed at run time instead of
        # silently becoming a different timeframe than the user picked).
        timeframe = strat_tf or (
            "15m" if "15m" in timeframes else (timeframes[0] if timeframes else "")
        )
    dates_start = str(command.get("start") or command.get("dates_start") or "").strip()
    dates_end = str(command.get("end") or command.get("dates_end") or "").strip()
    if not dates_start:
        dates_start = first_date
    if not dates_end:
        dates_end = last_date
    capital_raw = command.get("capital", _LAB_DEFAULT_CAPITAL)
    try:
        capital_value = float(capital_raw)
    except (TypeError, ValueError):
        capital_value = float("nan")
    capital_error = ""
    if (
        capital_value != capital_value
        or capital_value in (float("inf"), float("-inf"))
        or capital_value <= 0
    ):
        capital_error = f"Invalid capital {capital_raw!r} — must be a positive number"
        capital_value = _LAB_DEFAULT_CAPITAL
    strat_dir = strat_def.direction.lower() if (strat_def and strat_def.direction) else ""
    default_mode = "sell" if strat_dir == "short" else "buy"
    mode = str(command.get("mode") or default_mode).strip().lower()
    if mode not in ("buy", "sell", "compare"):
        mode = default_mode
    # Union + strict-common bounds across all selected symbols with bars.
    # Calendar navigation and MAX use union bounds so older stocks keep their
    # full history even when newer IPO stocks exist in the same universe.
    data_bounds: dict = bounds if bounds else {}
    notes = [universe_error] if universe_error else []
    if selection_notice:
        notes.append(selection_notice)
    if capital_error:
        notes.append(capital_error)
    if dropped:
        notes.append(f"Unknown symbols ignored: {', '.join(dropped)}")
    if asked_timeframe and asked_timeframe != timeframe:
        notes.append(f"Timeframe {asked_timeframe!r} unavailable, using {timeframe or '—'}")
    if dates_start and dates_end and dates_start > dates_end:
        notes.append(f"Start {dates_start} is after end {dates_end}")
    snapshot: dict = {
        "selected_name": selected,
        "mode": mode,
        "run": "ready",
        "engine_wired": True,
        "outdated": False,
        "data_bounds": data_bounds,
        "config": {
            "universe": ", ".join(selected_symbols) if selected_symbols else "NO UNIVERSE",
            "timeframe": timeframe or "—",
            "dates": f"{dates_start} → {dates_end}" if dates_start and dates_end else "—",
            "capital": f"₹{capital_value:,.0f}",
        },
        "cfg_edit": {
            "universe_csv": ",".join(selected_symbols),
            "timeframes": timeframes,
            "timeframe": timeframe,
            "dates_start": dates_start,
            "dates_end": dates_end,
            "capital": capital_value,
            "config_error": "; ".join(notes),
        },
        "universe": {
            "symbols": universe_symbols,
            "selected": selected_symbols,
            "revision": int(shared.get("revision") or 0),
            "fingerprint": str(shared.get("fingerprint") or ""),
            "selection_fingerprint": str(shared.get("selection_fingerprint") or ""),
            "read_only": bool(shared.get("read_only")),
            "stale": bool(shared.get("stale")),
            "error": universe_error,
            "unresolved": list(shared.get("unresolved") or []),
        },
        "shared_universe": shared,
        "metadata": strat_def.metadata_dict if strat_def else {},
        "details": strat_def.metadata_dict if strat_def else {},
        "results": None,
    }
    if not selected:
        snapshot["cfg_edit"]["config_error"] = (
            f"Unknown strategy {requested!r}" if requested else "No strategies available"
        )
        return snapshot
    try:
        from app.services.backtest_service import describe_strategy
    except Exception as exc:  # noqa: BLE001
        snapshot["cfg_edit"]["config_error"] = f"lab backend unavailable: {exc}"
        return snapshot
    # Memoized by the on-disk library signature: describe_strategy re-reads
    # and RE-COMPILES the strategy source (AST parse + exec of ~40 KB) on
    # every call, and this ran per lab snapshot command. A file edit changes
    # the signature and recompiles exactly once.
    describe_key = (selected, strategy_dir, _library_signature(strategy_dir))
    detail = _DESCRIBE_CACHE.get(describe_key)
    if detail is None:
        try:
            detail = describe_strategy(selected, strategy_dir)
        except Exception as exc:  # noqa: BLE001
            snapshot["cfg_edit"]["config_error"] = str(exc)
            return snapshot
        _DESCRIBE_CACHE[describe_key] = detail
        if len(_DESCRIBE_CACHE) > 32:
            _DESCRIBE_CACHE.pop(next(iter(_DESCRIBE_CACHE)))
    # Source ALWAYS ships for the selected strategy: omitting it on "unchanged"
    # snapshots let the Rust keep-if-empty buffer retain the PREVIOUS
    # strategy's code under the new name (editor cross-contamination).
    snapshot["code"] = str(detail.get("code", ""))
    # Params echo: carried (Param Socket) values win over defaults so the
    # box shows exactly what the next RUN will execute; invalid carried
    # values fall back to the spec default and fail validation at run time.
    carried_params = command.get("parameters")
    carried_params = carried_params if isinstance(carried_params, dict) else {}
    params_out: list[dict] = []
    for entry in detail["params"]:
        row = dict(entry)
        raw_value = carried_params.get(str(row.get("key", "")))
        if raw_value is not None and not isinstance(raw_value, bool):
            with suppress(TypeError, ValueError):
                row["value"] = str(float(raw_value))
        params_out.append(row)
    snapshot["params"] = params_out
    snapshot["rankby"] = {
        "labels": ["Net P&L", "Return %", "Trades", "Win %", "Profit Factor", "Max DD"],
        "current": 0,
        "search": "",
        "desc": True,
    }
    return snapshot


def _lab_saved_universe(data_dir: str | None, strategy_name: str) -> dict:
    """The selected strategy's PERSISTED NSE universe, for the Lab selector.

    Read through the same store Live uses (``live/strategy_universes.json``),
    keyed by the canonical strategy id, so the two screens cannot disagree.
    Every failure is a state, never a raised error and never another
    strategy's symbols: ``missing`` (never saved / no strategy),
    ``empty`` (saved as cleared), ``ok``, or ``error``.
    """
    base = {"state": "missing", "symbols": [], "error": ""}
    if not data_dir or not strategy_name:
        return base
    try:
        from app.services.lab_universe_service import LabUniverseService

        service = LabUniverseService(data_dir)
        universe = service.saved_universe(strategy_name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Lab saved universe unavailable for %r: %s", strategy_name, exc)
        return {"state": "error", "symbols": [], "error": f"saved universe unreadable: {exc}"}
    if universe is None:
        return base
    symbols = list(universe.symbols)
    state = "ok" if symbols else "empty"
    notes = [f"Unresolved in saved universe: {s} ({status})" for s, status in universe.unresolved]
    return {"state": state, "symbols": symbols, "error": "; ".join(notes)}


def _lab_snapshot(
    strategy_dir: str,
    command: dict | None = None,
    repository: Any = None,
    data_dir: str | None = None,
) -> dict:
    """Build the native Strategy Lab snapshot from the strategy library.

    Rows come from real library files plus clearly-marked built-ins; the
    workspace opens populated from the same canonical market-data service
    the Chart uses. Nothing has been run, so results stay None.

    The shared research Universe is attached as ``universe`` (available +
    selection + revision) and its selection is mirrored under the compatibility
    key ``saved_universe``. Both are the same object for every strategy; no
    per-strategy list is read. Strategy code is never written to that store.
    """
    try:
        rows = _lab_library_rows(strategy_dir)
    except Exception as exc:  # noqa: BLE001
        return {"strategies": [], "error": str(exc)}
    snapshot = _lab_workspace(strategy_dir, command or {}, rows, repository, data_dir=data_dir)
    snapshot["strategies"] = _lab_with_strategy_stocks(rows, data_dir)
    shared = snapshot.get("shared_universe") or {}
    # Compatibility name for the Rust projection. It carries the same shared
    # object for every strategy, never a strategy-local copy.
    snapshot["saved_universe"] = {
        "state": shared.get("state", "missing"),
        "symbols": list(shared.get("selected") or []),
        "error": shared.get("error", ""),
        "revision": int(shared.get("revision") or 0),
        "read_only": bool(shared.get("read_only")),
    }
    return snapshot


def _lab_run(
    strategy_dir: str,
    data_dir: str,
    command: dict,
    repository: Any = None,
    progress: RunProgress | Callable[[dict], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    """Execute a real historical backtest and return the Lab snapshot.

    ``progress`` receives every real execution event while the run happens, and
    ``should_cancel`` is polled between symbols. Both are optional and neither
    can change a result — turning reporting off changes no number of the run.
    A bare emit callable is accepted and wrapped into a real ``RunProgress``
    below; ``run_backtest`` only ever receives the object.
    """
    try:
        rows = _lab_library_rows(strategy_dir)
    except Exception as exc:  # noqa: BLE001
        return {"strategies": [], "error": str(exc)}
    workspace = _lab_workspace(strategy_dir, command, rows, repository, data_dir=data_dir)
    workspace["strategies"] = _lab_with_strategy_stocks(rows, data_dir)
    strategy_name = str(command.get("strategy") or workspace.get("selected_name") or "").strip()
    if not strategy_name:
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = "NO STRATEGY SELECTED"
        return workspace
    raw_symbols = command.get("symbols") or []
    if isinstance(raw_symbols, str):
        raw_symbols = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    seen: set[str] = set()
    symbols: list[str] = []
    for entry in raw_symbols:
        text = str(entry).strip().upper()
        if text and text not in seen:
            seen.add(text)
            symbols.append(text)
    # No silent fallback to the workspace universe: an explicitly empty
    # selection fails actionably instead of running unasked symbols.
    if not symbols:
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = "No universe: select at least one symbol"
        return workspace
    capital_raw = command.get("capital", _LAB_DEFAULT_CAPITAL)
    try:
        capital = float(capital_raw)
    except (TypeError, ValueError):
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = f"Invalid capital {capital_raw!r}: must be a number"
        return workspace
    if capital != capital or capital in (float("inf"), float("-inf")) or capital <= 0:
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = (
            f"Invalid capital {capital_raw!r}: must be a positive number"
        )
        return workspace
    shared = workspace.get("shared_universe") or {}
    if shared.get("state") != "ok" or shared.get("read_only"):
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = str(
            shared.get("error") or "Shared Universe is not available for research runs."
        )
        return workspace

    # Identity check uses the SAME canonical resolver as the data path: a
    # display identity and its bare store ticker must map to the same target,
    # while a foreign/unknown identity is an explicit error, never a guess.
    resolved_cache: dict[str, tuple[str, str]] = {}

    def _mapped(values: list[str]) -> tuple[list[str], list[str]]:
        mapped: list[str] = []
        errors: list[str] = []
        for value in values:
            hit = resolved_cache.get(value)
            if hit is None:
                hit = _lab_store_symbol(value, data_dir)
                resolved_cache[value] = hit
            bare, error = hit
            if error:
                errors.append(error)
            else:
                mapped.append(bare)
        return mapped, errors

    requested_symbols, resolution_errors = _mapped(symbols)
    applied_symbols, applied_errors = _mapped(list(shared.get("selected") or []))
    if resolution_errors or applied_errors:
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = "Cannot resolve symbols for this run: " + "; ".join(
            dict.fromkeys(resolution_errors + applied_errors)
        )
        return workspace
    if set(requested_symbols) != set(applied_symbols) or len(requested_symbols) != len(
        applied_symbols
    ):
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = (
            "Run selection is stale or differs from the applied shared selection. "
            "Reopen the selector and Apply the intended selection."
        )
        return workspace
    # Immutable accepted snapshot: every engine call below uses these resolved
    # store tickers, so a display prefix can never reach the SQLite reader.
    symbols = requested_symbols
    workspace["run_symbols"] = list(symbols)
    timeframe = str(command.get("timeframe") or "").strip() or None
    if timeframe is None:
        timeframe = workspace.get("cfg_edit", {}).get("timeframe") or None
    start = str(command.get("start") or "").strip() or None
    end = str(command.get("end") or "").strip() or None
    if start is None:
        start = workspace.get("cfg_edit", {}).get("dates_start") or None
    if end is None:
        end = workspace.get("cfg_edit", {}).get("dates_end") or None
    mode = str(command.get("mode") or workspace.get("mode") or "buy").strip().lower()
    try:
        from app.progress import RunProgress
        from app.services.backtest_service import BacktestError, run_backtest
    except Exception as exc:  # noqa: BLE001
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = f"lab backend unavailable: {exc}"
        return workspace
    try:
        from app.services.lab_universe_service import LabUniverseService

        raw_parameters = command.get("parameters")
        parameters: dict[str, Any] = {}
        if isinstance(raw_parameters, dict):
            parameters = {str(key): value for key, value in raw_parameters.items()}
        # Param Socket values ride the run separately from the manifest's
        # capital echo; run_backtest spec-validates them (fail-closed).
        user_parameters = {k: v for k, v in parameters.items() if k != "capital"}
        parameters["capital"] = capital
        manifest = LabUniverseService(data_dir).create_run_manifest(
            symbols=symbols,
            strategy=strategy_name,
            parameters=parameters,
            start=str(start or ""),
            end=str(end or ""),
            timeframe=str(timeframe or ""),
            mode=mode,
            data_dir=data_dir,
        )
    except Exception as exc:  # noqa: BLE001
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = f"Run manifest unavailable: {exc}"
        return workspace
    workspace["run_manifest"] = manifest
    # The command loop hands us a bare emit callable; the engine needs the
    # real RunProgress object (counts/cancel). Wrap once per run — never pass
    # a raw function into run_backtest.
    if progress is None or (callable(progress) and not isinstance(progress, RunProgress)):
        emit: Callable[[dict], None] | None = progress if callable(progress) else None
        progress = RunProgress(max(1, len(symbols)), emit, should_cancel)
    if not isinstance(progress, RunProgress):
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = "lab progress channel unavailable"
        return workspace

    legs: list[RunProgress] = []
    compare_total = max(1, 2 * len(symbols))
    if mode == "compare":
        progress.total = compare_total

    def _leg_emitter(offset: int):
        raw_emit = progress._emit  # noqa: SLF001
        if raw_emit is None:
            return None

        def _emit_offset(snap: dict) -> None:
            merged = dict(snap)
            leg_completed = int(snap.get("completed") or 0)
            leg_failed = list(snap.get("failed") or [])
            leg_skipped = list(snap.get("skipped") or [])
            done_total = min(
                compare_total, offset + leg_completed + len(leg_failed) + len(leg_skipped)
            )
            merged["total"] = compare_total
            merged["headline_total"] = compare_total
            merged["completed"] = min(compare_total, offset + leg_completed)
            merged["done"] = done_total
            merged["remaining"] = max(0, compare_total - done_total)
            merged["pct"] = round(done_total * 100.0 / compare_total, 1)
            raw_emit(merged)

        return _emit_offset

    def _fresh_progress(offset: int = 0) -> RunProgress:
        leg = RunProgress(max(1, len(symbols)), _leg_emitter(offset), should_cancel)
        legs.append(leg)
        return leg

    def _forward_leg(leg: RunProgress) -> None:
        """Fold one leg's measured facts into the outer progress."""
        progress.completed += leg.completed
        progress.trades += leg.trades
        progress.bars += leg.bars
        progress.net_pnl += leg.net_pnl
        progress.failed.extend(s for s in leg.failed if s not in progress.failed)
        progress.skipped.extend(s for s in leg.skipped if s not in progress.skipped)
        if leg.cancelled:
            progress.cancelled = True

    def _legs_cancelled() -> bool:
        return progress.cancelled or any(leg.cancelled or leg.cancel_requested() for leg in legs)

    try:
        if mode == "compare":
            buy_results = run_backtest(
                strategy_name,
                [str(s) for s in symbols],
                timeframe,
                start,
                end,
                capital,
                "buy",
                data_dir,
                strategy_dir,
                repository,
                progress=_fresh_progress(0),
                should_cancel=should_cancel,
                parameters=user_parameters,
            )
            _forward_leg(legs[-1])
            if progress.cancel_requested() or _legs_cancelled():
                progress.cancelled = True
                workspace["results"] = None
                workspace["run"] = "cancelled"
                workspace["cfg_edit"]["config_error"] = (
                    f"Run cancelled after {progress.completed} of {progress.total} symbols"
                )
                return workspace
            sell_results = run_backtest(
                strategy_name,
                [str(s) for s in symbols],
                timeframe,
                start,
                end,
                capital,
                "sell",
                data_dir,
                strategy_dir,
                repository,
                progress=_fresh_progress(len(symbols)),
                should_cancel=should_cancel,
                parameters=user_parameters,
            )
            _forward_leg(legs[-1])
            workspace["results"] = buy_results
            workspace["buy"] = buy_results
            workspace["sell"] = sell_results
        else:
            workspace["results"] = run_backtest(
                strategy_name,
                [str(s) for s in symbols],
                timeframe,
                start,
                end,
                capital,
                mode,
                data_dir,
                strategy_dir,
                repository,
                progress=progress,
                should_cancel=should_cancel,
                parameters=user_parameters,
            )
    except BacktestError as exc:
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = str(exc)
        return workspace
    except Exception as exc:  # noqa: BLE001
        workspace["run"] = "failed"
        workspace["cfg_edit"]["config_error"] = f"Strategy failed: {exc}"
        return workspace
    # A cancelled run is reported as CANCELLED, never as a complete one: the
    # partial result set is not a result for the requested universe.
    # Compare mode runs two legs on child progress objects, so a cancel that
    # landed mid-leg lives on the leg — the outer flag alone would miss it.
    was_cancelled = isinstance(progress, RunProgress) and (
        progress.cancelled or _legs_cancelled() if mode == "compare" else progress.cancelled
    )
    if was_cancelled:
        workspace["results"] = None
        workspace.pop("buy", None)
        workspace.pop("sell", None)
    workspace["run"] = "cancelled" if was_cancelled else "complete"
    workspace["config"] = {
        "universe": ", ".join(str(s) for s in symbols),
        "timeframe": timeframe or "—",
        "dates": f"{start} → {end}" if start and end else "—",
        "capital": f"₹{capital:,.0f}",
    }
    if was_cancelled:
        workspace["cfg_edit"]["config_error"] = (
            f"Run cancelled after {progress.completed} of {progress.total} symbols"
        )
    return workspace


def _research_snapshot(data_dir: str, strategy_dir: str) -> dict:
    """Build the native Research snapshot from the research service.

    Pure read path (strategies + experiments + selection defaults); the legacy
    host's projection is mirrored without importing any UI toolkit. Bundle
    stays None here (no selection); executed bundles arrive via run and
    selection interactions in later slices.
    """
    try:
        from backtest.execution import list_histories  # pyright: ignore[reportMissingImports]

        from app.services.research_service import ResearchService
        from strategy.language.storage import list_strategies
    except Exception as exc:  # noqa: BLE001
        return {"strategies": [], "experiments": [], "error": f"research backend: {exc}"}
    try:
        service = ResearchService(
            data_dir=data_dir,
            strategy_dir=strategy_dir,
            list_strategies_fn=list_strategies,
            list_histories_fn=list_histories,
            repository=_market_repository(data_dir),
        )
        names = [str(n) for n in (service.available_strategies() or [])]
        strategies = []
        for name in names:
            version = ""
            try:
                described = service.describe_strategy(name)
                if isinstance(described, dict):
                    version = str(described.get("version", "") or "")
            except Exception:  # noqa: BLE001
                version = ""
            strategies.append({"name": name, "description": "", "version": version})
        experiments = []
        try:
            for exp in service.experiments():
                if isinstance(exp, dict) and exp.get("experiment_id"):
                    experiments.append(
                        {
                            "id": str(exp["experiment_id"]),
                            "strategy": str(exp.get("strategy_id", "") or ""),
                            "status": str(exp.get("status", "DRAFT") or "DRAFT"),
                        }
                    )
        except Exception:  # noqa: BLE001
            experiments = []
        return {
            "strategies": strategies,
            "experiments": experiments,
            "selected_id": "",
            "status": "",
            "running": False,
            "stale": False,
            "log": [],
            "defaults": {},
            "bundle": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {"strategies": [], "experiments": [], "error": f"research snapshot: {exc}"}


def parse_headless_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse headless backend arguments."""
    parser = argparse.ArgumentParser(
        prog="vayren-headless", description="VAYREN headless backend (native)"
    )
    parser.add_argument(
        "--data-dir",
        required=True,
        help="Folder containing SQLite database files",
    )
    parser.add_argument(
        "--strategy-dir",
        required=True,
        help="Folder containing strategy .py files",
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level")
    return parser.parse_args(argv)


_LAB_UNIVERSE_COMMANDS = frozenset(
    {"save_lab_universe", "lab_universe_search", "refresh_instrument_master"}
)


def _lab_universe_result(cmd_type: str, command: dict, data_dir: Path | str) -> dict:
    from app.services.lab_universe_service import LabUniverseService

    universe_service = LabUniverseService(data_dir)
    if cmd_type == "save_lab_universe":
        strategy_name = str(command.get("strategy") or "").strip()
        raw_symbols = command.get("symbols") or []
        if isinstance(raw_symbols, str):
            raw_symbols = [s.strip() for s in raw_symbols.split(",") if s.strip()]
        shared = universe_service.shared_universe()
        if "expected_revision" not in command:
            # An editor that cannot state the revision it edited would overwrite
            # a newer selection blindly. Refuse rather than guess.
            return {
                "type": "lab_universe",
                "data": {
                    "state": "refused",
                    "error": "missing expected_revision: reopen the selector before saving",
                    "revision": shared.revision,
                },
            }
        expected_raw = command.get("expected_revision")
        try:
            expected_revision = int(str(expected_raw)) if expected_raw is not None else -1
        except (TypeError, ValueError):
            expected_revision = -1
        data = (
            universe_service.set_shared_selection(
                list(raw_symbols), expected_revision=expected_revision
            )
            if strategy_name
            else {"state": "refused", "error": "no strategy selected"}
        )
        # Strategy universe persistence is deliberately not propagated into
        # LIVE services. This editor owns research selection only.
        return {"type": "lab_universe", "data": data}
    if cmd_type == "lab_universe_search":
        return {
            "type": "lab_universe_search",
            "data": {
                "symbols": universe_service.search(
                    str(command.get("query") or ""), int(command.get("limit") or 50)
                ),
                "catalog": universe_service.catalog_summary(),
            },
        }
    return {"type": "instrument_master", "data": universe_service.refresh_summary()}


def _with_session_state(snapshot: dict, broker_id: str, broker_manager: Any) -> dict:
    """Attach the unified session snapshot onto a system snapshot (in place)."""
    if broker_manager is not None and hasattr(broker_manager, "get_session_snapshot"):
        with contextlib.suppress(Exception):
            session = broker_manager.get_session_snapshot(broker_id)
            snapshot["session"] = session
            snapshot["status_raw"] = session.get("state", snapshot.get("status_raw"))
            snapshot["reason"] = session.get("reason", snapshot.get("reason"))
            snapshot["next_action"] = session.get("next_action", "")
            snapshot["session_version"] = session.get("version", 0)
    return snapshot


def _handle_connect_broker(command: dict, data_dir: str, broker_manager: Any) -> dict:
    """Run one CONNECT through the authoritative manager; return the snapshot."""
    broker_id = str(command.get("broker_id") or "").strip()
    if not broker_id:
        return {
            "brokers": [],
            "error": "connect_broker requires a broker id",
            "status_raw": "ERROR",
            "reason": "connect_broker requires a broker id",
        }
    credentials = command.get("credentials") or {}
    request_id = str(command.get("request_id", "") or "")
    logger.info("connect_broker received for broker=%s", broker_id)
    if broker_manager is not None:
        creds = dict(credentials) if isinstance(credentials, dict) else {}
        if broker_id == "fyers" and creds:
            creds = _ensure_fyers_redirect(broker_id, creds, broker_manager)
        ok, msg, _session = broker_manager.connect_broker(broker_id, creds, request_id=request_id)
        logger.info("Broker connect for %s: ok=%s, msg=%s", broker_id, ok, msg)
        if not ok and "configuration" in msg.lower():
            snapshot = _system_snapshot(data_dir, broker_id, broker_manager)
            snapshot["status_raw"] = "ERROR"
            snapshot["reason"] = msg
            return snapshot
        # Non-blocking: take one state read and trigger the interactive login
        # if the venue needs it. The worker settles asynchronously; the next
        # snapshot poll shows the outcome. The old 15s sleep froze every
        # other command on this single-threaded loop.
        _maybe_start_interactive_login(broker_id, broker_manager)
    snapshot = _system_snapshot(data_dir, broker_id, broker_manager)
    return _with_session_state(snapshot, broker_id, broker_manager)


def _handle_save_broker_credentials(command: dict, data_dir: str, broker_manager: Any) -> dict:
    """Save credentials WITHOUT connecting (vault write only).

    The operator must press CONNECT explicitly to authenticate. A save that
    needs required fields it does not yet have reports the missing names —
    it never claims success and never starts a session.
    """
    broker_id = str(command.get("broker_id") or "").strip()
    if not broker_id:
        return {
            "brokers": [],
            "error": "save_broker_credentials requires a broker id",
            "status_raw": "ERROR",
            "reason": "save_broker_credentials requires a broker id",
        }
    credentials = command.get("credentials") or {}
    logger.info("save_broker_credentials received for broker=%s", broker_id)
    if broker_manager is None:
        return {
            "brokers": [],
            "error": "broker backend unavailable",
            "status_raw": "ERROR",
            "reason": "broker backend unavailable",
        }
    creds_raw = dict(credentials) if isinstance(credentials, dict) else {}
    creds = {
        str(k).strip(): str(v).strip()
        for k, v in creds_raw.items()
        if str(k).strip() and "•" not in str(v) and str(v).strip()
    }
    if not creds:
        snapshot = _system_snapshot(data_dir, broker_id, broker_manager)
        snapshot["action_note"] = "nothing to save — no credential values provided"
        return snapshot
    save_fn = cast(
        "Callable[[str, dict[str, str]], tuple[bool, str]] | None",
        getattr(broker_manager, "save_credentials", None),
    )
    if callable(save_fn):
        ok, msg = save_fn(broker_id, creds)
    else:
        # Older manager implementations: fall back to configure.
        ok, msg = broker_manager.configure(broker_id, creds)
    logger.info("Broker config save for %s: ok=%s, msg=%s", broker_id, ok, msg)
    snapshot = _system_snapshot(data_dir, broker_id, broker_manager)
    snapshot = _with_session_state(snapshot, broker_id, broker_manager)
    snapshot["action_note"] = msg
    if not ok:
        snapshot["status_raw"] = "ERROR"
        snapshot["reason"] = msg
    return snapshot


def _ensure_fyers_redirect(broker_id: str, creds: dict, broker_manager: Any) -> dict:
    """Default the FYERS redirect URI when the submitted one is unusable."""
    from broker.providers.fyers.live_auth import DEFAULT_REDIRECT_URL

    r_uri = str(creds.get("redirect_uri") or "").strip()
    if (
        r_uri
        and (r_uri.startswith("http://") or r_uri.startswith("https://"))
        and "\n" not in r_uri
        and "\r" not in r_uri
        and " " not in r_uri
    ):
        return creds
    try:
        stored = broker_manager._store.load(broker_manager._specs[broker_id].config_service)
        base = dict(stored) if isinstance(stored, dict) else {}
    except Exception:
        base = {}
    base.update({k: v for k, v in creds.items() if str(v).strip()})
    base["redirect_uri"] = DEFAULT_REDIRECT_URL
    return base


def _maybe_start_interactive_login(broker_id: str, broker_manager: Any) -> None:
    """One non-blocking read: start the venue interactive login if needed.

    Never waits — the worker settles asynchronously and the next snapshot
    poll reports auth progress. Safe to call on every connect reply.
    """
    with contextlib.suppress(Exception):
        st = broker_manager.state(broker_id)
        status = st.get("status")
        spec = broker_manager._specs.get(broker_id)
        if (
            status == BrokerStatus.LOGIN_REQUIRED
            and spec is not None
            and spec.auto_authenticate is None
            and spec.interactive_login is not None
            and not broker_manager.is_connected(broker_id)
        ):
            ok_login, msg_login = broker_manager.start_login(broker_id)
            logger.info(
                "start_login triggered for %s: ok=%s, msg=%s",
                broker_id,
                ok_login,
                msg_login,
            )


# Backwards-compatible name (tests may reference it): no blocking wait.
def _await_broker_settled(broker_id: str, broker_manager: Any) -> None:
    _maybe_start_interactive_login(broker_id, broker_manager)


def _handle_disconnect_broker(
    command: dict, data_dir: str, strategy_dir: str, broker_manager: Any
) -> dict:
    """Run one DISCONNECT (intent persisted, LIVE disarmed); return snapshot."""
    broker_id = str(command.get("broker_id") or "").strip()
    if not broker_id:
        return {
            "brokers": [],
            "error": "disconnect_broker requires a broker id",
            "status_raw": "ERROR",
            "reason": "disconnect_broker requires a broker id",
        }
    request_id = str(command.get("request_id", "") or "")
    revoke = bool(command.get("revoke", False))
    logger.info("disconnect_broker received for broker=%s", broker_id)
    if broker_manager is not None:
        if revoke:
            broker_manager.revoke_session(broker_id, request_id=request_id)
        else:
            broker_manager.disconnect_broker(broker_id, request_id=request_id)
        # Safety: disconnect clears LIVE consent immediately.
        with contextlib.suppress(Exception):
            svc = _live_service(data_dir, strategy_dir, broker_manager)
            if svc is not None and hasattr(svc, "clear_live_confirmation"):
                svc.clear_live_confirmation()
    snapshot = _system_snapshot(data_dir, broker_id, broker_manager)
    return _with_session_state(snapshot, broker_id, broker_manager)


def _dispatch_live_candle_command(
    cmd_type: object, command: dict[str, Any], market_live: Any
) -> dict[str, Any] | None:
    """Dispatch Phase 4/5 live-candle & recovery commands outside run_headless_backend."""
    sym = str(command.get("symbol") or "").strip().upper()
    if cmd_type == "get_market_delta":
        tf = str(command.get("timeframe") or "").strip() or "15m"
        return {"type": "market_delta", "data": market_live.get_delta(sym, tf)}
    if cmd_type == "get_recovery_health":
        return {"type": "recovery_health", "data": market_live.recovery_health(sym)}
    if cmd_type == "run_recovery":
        return {"type": "recovery_health", "data": market_live.recover_symbol(sym)}
    return None


def _dispatch_candle_health_command(
    cmd_type: object,
    command: dict[str, Any],
    *,
    broker_manager: Any,
    market_live: Any,
    health_svc: Any,
    backup_svc: Any,
) -> dict[str, Any] | None:
    """Dispatch Phase 6 SYSTEM Candle Data Health, Backup, Dry-Run & Restore commands."""

    def _local_broker() -> tuple[bool, str]:
        if broker_manager is None:
            return False, "No broker backend attached"
        try:
            snap = broker_manager.snapshot() if hasattr(broker_manager, "snapshot") else {}
            active = str((snap or {}).get("active_broker") or "").strip().lower()
            if not active and hasattr(broker_manager, "broker_ids"):
                for cand in broker_manager.broker_ids():
                    if broker_manager.is_connected(cand):
                        active = str(cand).strip().lower()
                        break
            if active and broker_manager.is_connected(active):
                return True, f"{active.upper()} connected"
            return False, f"{active.upper() if active else 'FYERS'} disconnected"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def _cached_or_optional_ec2(*, allow_remote: bool) -> dict[str, Any] | None:
        if allow_remote:
            return market_live._optional_remote_buffer_status()  # noqa: SLF001
        cached = getattr(market_live, "_ec2_status_cache", None)
        return dict(cached) if isinstance(cached, dict) else None

    if cmd_type == "get_candle_data_health":
        fast = bool(command.get("fast", True))
        b_ok, b_msg = _local_broker()
        ec2_st = _cached_or_optional_ec2(allow_remote=not fast)
        snap = health_svc.build_health_snapshot(
            ec2_status=ec2_st,
            broker_connected=b_ok,
            broker_status_label=b_msg,
            backup_service=backup_svc,
            cache_ttl_s=15.0,
        )
        return {"type": "candle_data_health", "data": snap}

    if cmd_type == "run_candle_backup":
        scope = str(command.get("scope") or "selected").strip().lower() or "selected"
        res = backup_svc.create_backup(scope=scope)
        b_ok, b_msg = _local_broker()
        snap = health_svc.build_health_snapshot(
            ec2_status=_cached_or_optional_ec2(allow_remote=False),
            broker_connected=b_ok,
            broker_status_label=b_msg,
            backup_service=backup_svc,
        )
        snap["last_backup_result"] = res
        snap["action_ok"] = bool(res.get("ok"))
        if res.get("ok"):
            snap["action_feedback"] = (
                f"Verified backup {res['backup_id']} ({res.get('db_count', 0)} DBs)"
            )
        else:
            snap["action_feedback"] = f"Backup failed: {res.get('error', 'unknown error')}"
        return {"type": "candle_data_health", "data": snap}

    if cmd_type == "preview_candle_restore":
        bid = str(command.get("backup_id") or "").strip()
        if not bid:
            latest = backup_svc.latest_backup_summary()
            bid = str(latest.get("latest_backup_id") or "")
        prev = backup_svc.preview_restore(bid)
        b_ok, b_msg = _local_broker()
        snap = health_svc.build_health_snapshot(
            ec2_status=_cached_or_optional_ec2(allow_remote=False),
            broker_connected=b_ok,
            broker_status_label=b_msg,
            backup_service=backup_svc,
        )
        snap["restore_preview"] = prev
        snap["action_ok"] = bool(prev.get("ok"))
        if prev.get("ok"):
            snap["action_feedback"] = (
                f"Dry-run ready for {bid}: {prev.get('affected_count', 0)} DBs, "
                f"{prev.get('Corrupt', prev.get('corrupt_live_count', 0))} corrupt, "
                f"{prev.get('post_restore_recent_14d_gaps', 0)} 14d gaps after"
            )
        else:
            snap["action_feedback"] = f"Preview blocked: {prev.get('error', 'unknown error')}"
        return {"type": "candle_data_health", "data": snap}

    if cmd_type == "execute_candle_restore":
        bid = str(command.get("backup_id") or "").strip()
        confirm = bool(command.get("confirm", False))
        res = backup_svc.execute_restore(bid, confirm=confirm)
        b_ok, b_msg = _local_broker()
        snap = health_svc.build_health_snapshot(
            ec2_status=_cached_or_optional_ec2(allow_remote=False),
            broker_connected=b_ok,
            broker_status_label=b_msg,
            backup_service=backup_svc,
        )
        snap["restore_result"] = res
        snap["action_ok"] = bool(res.get("ok"))
        if res.get("ok"):
            snap["action_feedback"] = (
                f"Restored {res.get('restored_count', 0)} DB(s) from {bid} "
                f"(rollback: {res.get('rollback_id', '')})"
            )
        else:
            snap["action_feedback"] = str(res.get("error") or "Restore failed")
        return {"type": "candle_data_health", "data": snap}

    return None


def run_headless_backend(args: argparse.Namespace) -> int:
    """Run the headless backend service.

    Reads JSON commands from stdin, processes them via the business logic
    (EventBus, services), writes JSON responses to stdout. The Rust UI
    spawns this process and communicates via this protocol.
    """
    _logs_to_stderr(args.log_level)
    global _IPC_STREAM
    _IPC_STREAM = sys.stdout
    reconfig = getattr(_IPC_STREAM, "reconfigure", None)
    if callable(reconfig):
        with contextlib.suppress(AttributeError, OSError, ValueError):
            reconfig(encoding="utf-8", errors="replace")
    # Divert standard print calls to stderr so third-party libraries (e.g. Fyers WebSocket)
    # cannot corrupt the Rust-Python JSON IPC pipe.
    sys.stdout = sys.stderr
    data_dir = Path(args.data_dir)
    strategy_dir = Path(args.strategy_dir)

    logger.info("Headless backend starting: data_dir=%s strategy_dir=%s", data_dir, strategy_dir)

    # Non-blocking daily catch-up check for the shared Smart NSE Calendar
    # (max once per IST day; never delays startup, never calls broker APIs).
    if (
        os.environ.get("VAYREN_DISABLE_CALENDAR_AUTO_UPDATE") != "1"
        and "PYTEST_CURRENT_TEST" not in os.environ
    ):
        with contextlib.suppress(Exception):
            from data.nse_calendar import get_smart_nse_calendar

            get_smart_nse_calendar().maybe_check_for_update_async()

    # Initialize core services (no UI toolkit). The canonical market-data
    # service feeds both Chart and Strategy Lab; honest-empty when absent.
    repository = _market_repository(data_dir)
    if repository is not None:
        try:
            report = repository.discovery_report()
            logger.info(
                "Market source: data_dir=%s symbols=%d valid=%d skipped=%d",
                report.data_dir,
                len(report.symbols),
                report.valid_sources,
                len(report.skipped),
            )
            for name, reason in report.skipped:
                logger.info("Market source skipped %s: %s", name, reason)
        except Exception as exc:  # noqa: BLE001
            logger.error("Market discovery failed: %s", exc)
    else:
        logger.error("Market source unavailable for data_dir=%s", data_dir)

    # Initialize broker manager for system workspace (shared singleton: the
    # EC2 gateway uses the same instance, so there is one authoritative
    # session, one worker and one snapshot source).
    broker_manager = _init_headless_broker_manager(data_dir)

    # Historical download console: the preserved engine is driven by the
    # broker that is CONNECTED in SYSTEM; no credentials are copied here.
    try:
        _ensure_download_service(
            data_dir,
            broker_manager,
            strategy_dir=strategy_dir,
            repository=repository,
        )
        _sync_download_sources_from_ctx(include_vayren=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Historical download service startup failed: %s", exc)

    from app.services.candle_backup_service import CandleBackupService
    from app.services.candle_data_health_service import CandleDataHealthService
    from app.services.live_market_candle_service import MarketLiveCoordinator
    from app.services.market_strategy_cache import PersistentBacktestCache
    from app.services.market_strategy_scheduler import BacktestScheduler
    from app.services.market_strategy_service import MarketStrategyService

    market_strategy_service = MarketStrategyService(
        strategy_dir=str(strategy_dir),
        persistent_cache=PersistentBacktestCache(),
        scheduler=BacktestScheduler(max_workers=2),
    )
    market_live = MarketLiveCoordinator(
        data_dir,
        broker_manager,
        delta_push_fn=lambda data: _emit({"type": "market_delta_push", "data": data}),
    )
    candle_health_service = CandleDataHealthService(data_dir)
    candle_backup_service = CandleBackupService(data_dir)
    app_candle_sync = None
    if os.environ.get("VAYREN_DISABLE_APP_CANDLE_SYNC", "").strip() != "1" and (
        os.environ.get("VAYREN_REMOTE_URL", "").strip()
        or os.environ.get("VAYREN_ENABLE_APP_SYNC", "").strip() == "1"
    ):
        with suppress(Exception):
            from app.services.candle_sync_v2_state import candle_sync_v2_enabled
            from broker.common.remote_history import (
                RemoteCandleBufferClient,
                configure_remote_env_from_keyring,
            )

            configure_remote_env_from_keyring()
            if candle_sync_v2_enabled():
                from app.services.candle_sync_v2_service import CandleSyncV2Service

                app_candle_sync = CandleSyncV2Service(
                    data_dir,
                    buffer_client=RemoteCandleBufferClient(),
                )
            else:
                from app.services.candle_sync_client_service import CandleCollectorSyncService

                app_candle_sync = CandleCollectorSyncService(
                    data_dir,
                    buffer_client=RemoteCandleBufferClient(),
                    direct_history_fn=None,
                )

    # Ready signal
    response = {
        "type": "ready",
        "data": {
            "backend": "vayren-headless",
            "version": _BACKEND_VERSION,
            "data_dir": str(data_dir),
            "strategy_dir": str(strategy_dir),
        },
    }
    if not _emit(response):
        if broker_manager is not None:
            broker_manager.stop_worker()
        return 1
    if app_candle_sync is not None:
        app_candle_sync.start_background_sync(interval_s=30.0)

    # Command loop — the shared inbox is the only stdin reader.
    _ensure_stdin_reader()
    delta_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vayren-delta")
    market_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vayren-market")
    download_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vayren-dl")
    heavy_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vayren-heavy")

    def _run_heavy_or_sync(command: dict[str, Any], req_id: Any) -> bool:
        """Execute non-delta/non-snapshot commands; returns False on shutdown."""
        cmd_type = command.get("type")
        try:
            if cmd_type in ("get_recovery_health", "run_recovery"):
                result = _dispatch_live_candle_command(cmd_type, command, market_live)
                if result is not None:
                    _emit(result, req_id)
            elif cmd_type in (
                "get_candle_data_health",
                "run_candle_backup",
                "preview_candle_restore",
                "execute_candle_restore",
            ):
                result = _dispatch_candle_health_command(
                    cmd_type,
                    command,
                    broker_manager=broker_manager,
                    market_live=market_live,
                    health_svc=candle_health_service,
                    backup_svc=candle_backup_service,
                )
                if result is not None:
                    _emit(result, req_id)
            elif cmd_type == "get_download_snapshot":
                _refresh_repo_if_downloaded(repository)
                _emit(_handle_get_download_snapshot_cmd(command), req_id)
            elif cmd_type == "sync_broker_session":
                _emit(_handle_sync_broker_session_cmd(command), req_id)
            elif cmd_type == "download_action":
                payload = _download_action(command)
                _emit({"type": "download_snapshot", "data": payload["snapshot"]}, req_id)
            elif cmd_type == "get_system_snapshot":
                selected_broker = command.get("selected_id")
                snapshot = _system_snapshot(
                    str(data_dir), selected_broker, broker_manager, str(strategy_dir)
                )
                _emit({"type": "system_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "get_portfolio_snapshot":
                snapshot = _portfolio_snapshot(
                    str(data_dir),
                    str(strategy_dir),
                    broker_manager,
                    start_date=command.get("start"),
                    end_date=command.get("end"),
                )
                _emit({"type": "portfolio_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "get_live_snapshot":
                snapshot = _trading_service_snapshot(
                    str(data_dir), str(strategy_dir), broker_manager
                )
                _emit({"type": "live_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "live_action":
                action = command.get("action")
                snapshot = _live_action(
                    str(data_dir),
                    str(strategy_dir),
                    action if isinstance(action, dict) else {},
                    broker_manager,
                )
                _emit({"type": "live_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "get_research_snapshot":
                snapshot = _research_snapshot(str(data_dir), str(strategy_dir))
                _emit({"type": "research_snapshot", "data": snapshot}, req_id)
            elif cmd_type in ("get_lab_snapshot", "select_lab_strategy", "save_lab_strategy"):
                if cmd_type == "save_lab_strategy":
                    strategy_name = str(command.get("strategy") or "").strip()
                    code = str(command.get("code") or "")
                    if strategy_name and code:
                        target = Path(strategy_dir)
                        if not target.is_dir():
                            target = Path(r"D:\VAYREN_STRATEGIES")
                        file_name = (
                            strategy_name
                            if strategy_name.endswith(".py")
                            else f"{strategy_name}.py"
                        )
                        file_path = target / file_name
                        try:
                            file_path.write_text(code, encoding="utf-8")
                            from strategy.registry import get_strategy_registry

                            reg = get_strategy_registry(data_dir=str(strategy_dir))
                            reg.create_or_update(name=strategy_name, code=code)
                            logger.info("Saved strategy %s to %s", strategy_name, file_path)
                        except Exception as exc:  # noqa: BLE001
                            logger.error("Failed to save strategy %s: %s", strategy_name, exc)
                        _LAB_ROWS_CACHE.clear()
                        _DESCRIBE_CACHE.clear()
                        _sync_download_sources_from_ctx(include_vayren=False)
                snapshot = _lab_snapshot(
                    str(strategy_dir), command, repository, data_dir=str(data_dir)
                )
                _emit({"type": "lab_snapshot", "data": snapshot}, req_id)
            elif cmd_type in _LAB_UNIVERSE_COMMANDS:
                res = _lab_universe_result(cmd_type, command, data_dir)
                _LAB_ROWS_CACHE.clear()
                _sync_download_sources_from_ctx(include_vayren=False)
                _emit(res, req_id)
            elif cmd_type == "lab_coverage":
                requested = command.get("symbols") or []
                if isinstance(requested, str):
                    requested = [s.strip() for s in requested.split(",") if s.strip()]
                coverage = _lab_coverage(
                    repository,
                    list(requested),
                    str(command.get("start") or "").strip(),
                    str(command.get("end") or "").strip(),
                    str(command.get("timeframe") or "").strip(),
                    bool(command.get("full")),
                    data_dir=str(data_dir),
                )
                _emit(
                    {"type": "lab_coverage", "data": coverage if coverage is not None else {}},
                    req_id,
                )
            elif cmd_type == "create_strategy":
                from strategy.language.storage import DEFAULT_CODE, create_strategy
                from strategy.registry import get_strategy_registry

                name = str(command.get("name") or "New Strategy").strip()
                code = str(command.get("code") or DEFAULT_CODE)
                try:
                    record = create_strategy(name, code, data_dir=str(strategy_dir))
                    reg = get_strategy_registry(data_dir=str(strategy_dir))
                    reg.create_or_update(name=record.name, code=record.code)
                    _LAB_ROWS_CACHE.clear()
                    res = {
                        "type": "strategy_created",
                        "data": {"status": "ok", "id": record.id, "name": record.name},
                    }
                except Exception as exc:  # noqa: BLE001
                    res = {
                        "type": "strategy_created",
                        "data": {"status": "error", "error": str(exc)},
                    }
                _emit(res, req_id)
            elif cmd_type == "duplicate_strategy":
                from strategy.language.storage import duplicate_strategy
                from strategy.registry import get_strategy_registry

                source_name = str(command.get("source_name") or "").strip()
                copy_name = str(command.get("copy_name") or f"{source_name} Copy").strip()
                try:
                    path = duplicate_strategy(source_name, copy_name, data_dir=str(strategy_dir))
                    reg = get_strategy_registry(data_dir=str(strategy_dir))
                    reg.sync_storage(data_dir=str(strategy_dir))
                    _LAB_ROWS_CACHE.clear()
                    res = {
                        "type": "strategy_duplicated",
                        "data": {"status": "ok", "name": copy_name, "path": str(path)},
                    }
                except Exception as exc:  # noqa: BLE001
                    res = {
                        "type": "strategy_duplicated",
                        "data": {"status": "error", "error": str(exc)},
                    }
                _emit(res, req_id)
            elif cmd_type == "archive_strategy":
                from strategy.language.storage import archive_strategy
                from strategy.registry import get_strategy_registry

                strategy_name = str(command.get("strategy") or "").strip()
                try:
                    ok = archive_strategy(strategy_name, data_dir=str(strategy_dir))
                    reg = get_strategy_registry(data_dir=str(strategy_dir))
                    if reg.contains(strategy_name):
                        reg.archive(strategy_name)
                    _LAB_ROWS_CACHE.clear()
                    res = {
                        "type": "strategy_archived",
                        "data": {"status": "ok" if ok else "not_found", "name": strategy_name},
                    }
                except Exception as exc:  # noqa: BLE001
                    res = {
                        "type": "strategy_archived",
                        "data": {"status": "error", "error": str(exc)},
                    }
                _emit(res, req_id)
            elif cmd_type == "validate_strategy":
                from strategy.assistant import analyze_strategy_code

                code = str(command.get("code") or "")
                diag = analyze_strategy_code(code)
                _emit(
                    {
                        "type": "strategy_validated",
                        "data": {
                            "is_valid": diag.is_valid,
                            "syntax_error": diag.syntax_error,
                            "security_violations": diag.security_violations,
                            "indicators": diag.detected_indicators,
                            "timeframes": diag.detected_timeframes,
                            "parameters": diag.parameters,
                            "warnings": diag.warnings,
                        },
                    },
                    req_id,
                )
            elif cmd_type == "ai_assist_strategy":
                from strategy.assistant import analyze_strategy_code, generate_strategy_template

                name = str(command.get("name") or "AI Strategy")
                code = generate_strategy_template(name=name)
                diag = analyze_strategy_code(code)
                _emit(
                    {
                        "type": "ai_strategy_assisted",
                        "data": {
                            "generated_code": code,
                            "diagnostics": {
                                "is_valid": diag.is_valid,
                                "warnings": diag.warnings,
                            },
                        },
                    },
                    req_id,
                )
            elif cmd_type == "run_backtest":
                _LAB_CANCEL.clear()
                try:
                    snapshot = _lab_run(
                        str(strategy_dir),
                        str(data_dir),
                        command,
                        repository,
                        progress=_progress_emitter(req_id),
                        should_cancel=_LAB_CANCEL.is_set,
                    )
                    _emit({"type": "lab_snapshot", "data": snapshot}, req_id)
                except Exception as exc:  # noqa: BLE001 - never leave UI stuck RUNNING
                    logger.exception("run_backtest crashed: %s", exc)
                    _emit(
                        {
                            "type": "lab_snapshot",
                            "data": {
                                "run": "failed",
                                "cfg_edit": {"config_error": f"Run failed: {exc}"},
                            },
                        },
                        req_id,
                    )
                finally:
                    _LAB_CANCEL.clear()
            elif cmd_type == "connect_broker":
                snapshot = _handle_connect_broker(command, str(data_dir), broker_manager)
                _emit({"type": "system_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "save_broker_credentials":
                snapshot = _handle_save_broker_credentials(command, str(data_dir), broker_manager)
                _emit({"type": "system_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "disconnect_broker":
                snapshot = _handle_disconnect_broker(
                    command, str(data_dir), str(strategy_dir), broker_manager
                )
                _emit({"type": "system_snapshot", "data": snapshot}, req_id)
            elif cmd_type == "safe_disconnect":
                broker_id = str(command.get("broker_id") or "").strip().lower()
                coordinator = _safe_disconnect_service(
                    str(data_dir), str(strategy_dir), broker_manager
                )
                outcome = coordinator.run(
                    str(command.get("request_id", "") or ""),
                    broker_id,
                    acknowledge_exposure=bool(command.get("acknowledge_exposure", False)),
                )
                snapshot = _trading_service_snapshot(
                    str(data_dir), str(strategy_dir), broker_manager
                )
                snapshot["action_note"] = outcome.get("reason", "")
                snapshot["action_ok"] = bool(outcome.get("ok", False))
                snapshot["safe_disconnect"] = outcome
                _emit({"type": "system_snapshot", "data": snapshot}, req_id)
            else:
                _emit(
                    {"type": "error", "data": {"message": f"Unknown command: {cmd_type}"}}, req_id
                )
        except Exception as exc:  # noqa: BLE001
            _emit({"type": "error", "data": {"message": f"Command failed: {exc}"}}, req_id)
        return True

    def _run_market_snap(command: dict[str, Any], req_id: Any, my_gen: int) -> None:
        try:
            if not _is_market_snap_current(my_gen):
                _emit(
                    {
                        "type": "market_snapshot",
                        "data": {
                            "cancelled": True,
                            "selected_symbol": str(command.get("symbol") or ""),
                            "timeframe": str(command.get("timeframe") or ""),
                        },
                    },
                    req_id,
                )
                return
            _refresh_repo_if_downloaded(repository)
            snapshot = _market_snapshot(
                repository,
                command,
                str(strategy_dir),
                data_dir=str(data_dir),
                strategy_service=market_strategy_service,
            )
            if not _is_market_snap_current(my_gen):
                _emit(
                    {
                        "type": "market_snapshot",
                        "data": {
                            "cancelled": True,
                            "selected_symbol": str(snapshot.get("selected_symbol") or ""),
                            "timeframe": str(snapshot.get("timeframe") or ""),
                        },
                    },
                    req_id,
                )
                return
            _finalize_market_snapshot(
                snapshot,
                data_dir=data_dir,
                broker_manager=broker_manager,
                market_live=market_live,
                fast_switch=bool(command.get("fast_switch", False)),
            )
            _emit({"type": "market_snapshot", "data": snapshot}, req_id)
        except Exception as exc:  # noqa: BLE001
            _emit({"type": "error", "data": {"message": f"Command failed: {exc}"}}, req_id)

    def _run_market_action(command: dict[str, Any], req_id: Any) -> None:
        try:
            action_str = str(command.get("action") or "").strip()
            if action_str.startswith("indicator:"):
                market_strategy_service.dispatch(action_str, strategy_dir=str(strategy_dir))
            if command.get("compact") and action_str.startswith("indicator:"):
                data = _viewport_update(
                    repository,
                    command,
                    str(strategy_dir),
                    strategy_service=market_strategy_service,
                )
                _emit({"type": "market_snapshot", "data": data}, req_id)
                return
            _refresh_repo_if_downloaded(repository)
            snapshot = _market_snapshot(
                repository,
                command,
                str(strategy_dir),
                data_dir=str(data_dir),
                strategy_service=market_strategy_service,
            )
            _finalize_market_snapshot(
                snapshot,
                data_dir=data_dir,
                broker_manager=broker_manager,
                market_live=market_live,
                fast_switch=bool(command.get("fast_switch", False)),
            )
            _emit({"type": "market_snapshot", "data": snapshot}, req_id)
        except Exception as exc:  # noqa: BLE001
            _emit({"type": "error", "data": {"message": f"Command failed: {exc}"}}, req_id)

    try:
        while True:
            line = _next_line()
            if line is _LAB_EOF:
                break
            if not isinstance(line, str) or not line.strip():
                continue
            try:
                command = json.loads(line.strip())
                if not isinstance(command, dict):
                    _emit({"type": "error", "data": {"error": "Invalid command shape"}})
                    continue
                req_id = command.get("req_id")
                cmd_type = command.get("type")

                if cmd_type == "shutdown":
                    logger.info("Shutdown requested")
                    if _DOWNLOAD_SERVICE is not None and hasattr(_DOWNLOAD_SERVICE, "shutdown"):
                        with suppress(Exception):
                            _DOWNLOAD_SERVICE.shutdown(timeout_s=2.0)
                    if broker_manager is not None:
                        broker_manager.stop_worker()
                    break
                if cmd_type == "cancel_download":
                    svc = _ensure_download_service(data_dir, broker_manager)
                    threading.Thread(
                        target=lambda r=req_id, s=svc: (
                            s.cancel(),
                            _emit({"type": "download_snapshot", "data": s.snapshot(fast=True)}, r),
                        ),
                        name="vayren-dl-cancel-imm",
                        daemon=True,
                    ).start()
                    continue
                if cmd_type == "download_action":
                    raw_act = command.get("action")
                    wire_str = str(
                        raw_act if isinstance(raw_act, str) else (raw_act or {}).get("wire", "")
                    ).strip()
                    if wire_str in ("dl:cancel", "dl:pause", "dl:discard-continuity"):
                        # NEVER queue cancel/pause behind heavy or download work.
                        def _do_dl_ctrl(c: dict = command, r: Any = req_id) -> None:
                            payload = _download_action(c)
                            _emit({"type": "download_snapshot", "data": payload["snapshot"]}, r)

                        if req_id is None:
                            _do_dl_ctrl()
                        else:
                            threading.Thread(
                                target=_do_dl_ctrl,
                                name="vayren-dl-ctrl",
                                daemon=True,
                            ).start()
                        continue
                    if req_id is None:
                        _run_heavy_or_sync(command, req_id)
                    else:
                        download_pool.submit(_run_heavy_or_sync, command, req_id)
                    continue
                if cmd_type in ("get_download_snapshot", "sync_broker_session"):
                    if req_id is None:
                        _run_heavy_or_sync(command, req_id)
                    else:
                        download_pool.submit(_run_heavy_or_sync, command, req_id)
                    continue
                if cmd_type == "cancel_backtest":
                    _LAB_CANCEL.set()
                    logger.info("cancel_backtest received")
                    continue
                if cmd_type == "get_market_delta":

                    def _do_delta(c: dict = command, r: Any = req_id) -> None:
                        _emit(
                            _dispatch_live_candle_command("get_market_delta", c, market_live)
                            or {"type": "market_delta", "data": {}},
                            r,
                        )

                    if req_id is None:
                        _do_delta()
                    else:
                        delta_pool.submit(_do_delta)
                    continue
                if cmd_type == "list_symbols":
                    symbols = repository.list_symbols() if repository is not None else []
                    if not _emit({"type": "symbols_listed", "data": {"symbols": symbols}}, req_id):
                        break
                    continue
                if cmd_type == "get_market_snapshot":
                    gen = _next_market_snap_gen()
                    if req_id is None:
                        _run_market_snap(command, req_id, gen)
                    else:
                        market_pool.submit(_run_market_snap, command, req_id, gen)
                    continue
                if cmd_type == "load_trade_bars":

                    def _do_trade_bars(c: dict = command, r: Any = req_id) -> None:
                        _emit(
                            {
                                "type": "trade_bars",
                                "data": _load_trade_bars(
                                    repository,
                                    c,
                                    strategy_dir=str(strategy_dir),
                                ),
                            },
                            r,
                        )

                    if req_id is None:
                        _do_trade_bars()
                    else:
                        market_pool.submit(_do_trade_bars)
                    continue
                if cmd_type == "load_older_bars":

                    def _do_older(c: dict = command, r: Any = req_id) -> None:
                        _emit(
                            {
                                "type": "older_bars",
                                "data": _load_older_bars(
                                    repository,
                                    c,
                                    strategy_service=market_strategy_service,
                                    strategy_dir=str(strategy_dir),
                                ),
                            },
                            r,
                        )

                    if req_id is None:
                        _do_older()
                    else:
                        market_pool.submit(_do_older)
                    continue
                if cmd_type == "viewport_update":

                    def _do_vp(c: dict = command, r: Any = req_id) -> None:
                        _emit(
                            {
                                "type": "viewport_update",
                                "data": _viewport_update(
                                    repository,
                                    c,
                                    str(strategy_dir),
                                    strategy_service=market_strategy_service,
                                ),
                            },
                            r,
                        )

                    if req_id is None:
                        _do_vp()
                    else:
                        market_pool.submit(_do_vp)
                    continue
                if cmd_type == "market_action":
                    if req_id is None:
                        _run_market_action(command, req_id)
                    else:
                        market_pool.submit(_run_market_action, command, req_id)
                    continue
                if req_id is None:
                    _run_heavy_or_sync(command, req_id)
                else:
                    heavy_pool.submit(_run_heavy_or_sync, command, req_id)
            except json.JSONDecodeError as exc:
                _emit({"type": "error", "data": {"message": f"Invalid JSON: {exc}"}})
            except Exception as exc:  # noqa: BLE001
                _emit({"type": "error", "data": {"message": f"Command failed: {exc}"}})
    except KeyboardInterrupt:
        logger.info("Interrupted")
        delta_pool.shutdown(wait=False)
        market_pool.shutdown(wait=False)
        download_pool.shutdown(wait=False)
        heavy_pool.shutdown(wait=False)
        return 130
    finally:
        if app_candle_sync is not None:
            with suppress(Exception):
                app_candle_sync.stop_background_sync(timeout_s=2.0)
        if _DOWNLOAD_SERVICE is not None and hasattr(_DOWNLOAD_SERVICE, "shutdown"):
            with suppress(Exception):
                _DOWNLOAD_SERVICE.shutdown(timeout_s=1.5)
        with suppress(Exception):
            market_strategy_service.shutdown_scheduler(wait=True)
        delta_pool.shutdown(wait=True)
        market_pool.shutdown(wait=True)
        download_pool.shutdown(wait=False, cancel_futures=True)
        heavy_pool.shutdown(wait=False, cancel_futures=True)
        market_live.close()
        if broker_manager is not None:
            broker_manager.stop_worker()

    logger.info("Headless backend shutdown")
    return 0


def main_headless(argv: list[str] | None = None) -> int:
    """Headless backend entry point."""
    args = parse_headless_args(argv)
    return run_headless_backend(args)


if __name__ == "__main__":
    sys.exit(main_headless())
