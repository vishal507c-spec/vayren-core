"""Windows-safe dedicated subprocess worker pool for multi-stock backtests.

Avoids ``multiprocessing.spawn`` (which can deadlock or leak orphans inside
``python -m app.headless`` under diverted pipes on Windows). Each worker is a
tiny standalone Python process importing only market-data, strategy-compiler,
and native-position modules, communicating over dedicated binary length-prefixed
stdin/stdout pipes with ``stderr=DEVNULL`` and ``CREATE_NO_WINDOW``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import pickle
import queue
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_FRAME_HDR = struct.Struct("<I")
_CREATE_NO_WINDOW = 0x0800_0000


def _write_frame(stream: Any, obj: Any) -> None:
    payload = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(_FRAME_HDR.pack(len(payload)))
    stream.write(payload)
    stream.flush()


def _read_exact(stream: Any, size: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks) if len(chunks) > 1 else chunks[0]


def _read_frame(stream: Any) -> Any:
    hdr = _read_exact(stream, _FRAME_HDR.size)
    if hdr is None:
        return None
    (size,) = _FRAME_HDR.unpack(hdr)
    if size == 0:
        return None
    body = _read_exact(stream, size)
    if body is None:
        return None
    return pickle.loads(body)  # private anonymous pipe to own child worker


def _worker_main() -> int:
    """Child worker loop: init once, execute assigned symbols, discard bars."""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    init_msg = _read_frame(stdin)
    if not isinstance(init_msg, tuple) or len(init_msg) != 4 or init_msg[0] != "INIT":
        return 1
    _, data_dir, code, params_dict = init_msg

    from app.services.backtest_service import (
        BacktestError,
        _count_tested_days,
        _extract_no_trade_days,
        _rank_row,
        _run_symbol,
    )
    from app.services.market_data_service import MarketDataService
    from backtest import native_positions
    from strategy.language.compiler import compile_strategy
    from strategy.models.parameters import StrategyParameters

    try:
        market = MarketDataService(data_dir)
        compiled = compile_strategy(code)
        params = StrategyParameters(params_dict).validated(compiled.param_specs)
    except Exception as exc:  # noqa: BLE001
        _write_frame(stdout, ("INIT_ERR", str(exc)))
        return 2

    _write_frame(stdout, ("READY",))

    while True:
        msg = _read_frame(stdin)
        if msg is None or (isinstance(msg, tuple) and msg and msg[0] == "STOP"):
            break
        if not isinstance(msg, tuple) or msg[0] != "RUN":
            continue
        payload = msg[1]
        symbol = payload["symbol"]
        try:
            bars = market.get_bars(
                symbol, payload["timeframe"], None, payload["start"], payload["end"]
            )
        except Exception as exc:  # noqa: BLE001
            _write_frame(stdout, ("RES", symbol, None, 0, str(exc), 0, 0, None))
            continue
        nbars = len(bars)
        tested_days = _count_tested_days(bars)
        warmup = payload["warmup"]
        if nbars < warmup + 2:
            # Drop per-symbol RAM immediately (disk .vbc cache handles repeats).
            with market._cache_lock:
                market._bars_cache.clear()
                market._bars_cache_rows = 0
            _write_frame(
                stdout,
                (
                    "RES",
                    symbol,
                    None,
                    nbars,
                    f"Insufficient data for {symbol}: {nbars} bars "
                    f"(strategy needs more than {warmup} warmup bars)",
                    tested_days,
                    0,
                    None,
                ),
            )
            continue
        try:
            logic = compiled.create_logic(params, owner_id=payload["strategy_name"])
            trades = _run_symbol(
                logic,
                bars,
                symbol,
                payload["capital"],
                warmup,
                payload["want_long"],
                native_positions,
                payload["commission_pct"],
            )
            nt_days = _extract_no_trade_days(logic)
            rank_row = _rank_row(
                symbol,
                trades,
                payload["capital"],
                commission_pct=payload["commission_pct"],
                total_tested_days=tested_days,
                no_trade_days=nt_days,
            )
            err: str | None = None
        except BacktestError as exc:
            trades, nt_days, rank_row, err = None, 0, None, str(exc)
        except Exception as exc:  # noqa: BLE001
            trades, nt_days, rank_row, err = None, 0, None, f"Strategy failed: {exc}"
        finally:
            del bars
            # Bound worker RSS to ~1 symbol of bars at a time.
            with market._cache_lock:
                market._bars_cache.clear()
                market._bars_cache_rows = 0
        _write_frame(stdout, ("RES", symbol, trades, nbars, err, tested_days, nt_days, rank_row))
    return 0


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if src_dir not in parts:
        parts.insert(0, src_dir)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def run_subprocess_pool(
    *,
    symbols: list[str],
    timeframe: str | None,
    start: str | None,
    end: str | None,
    capital: float,
    want_long: bool,
    commission_pct: float,
    data_dir: Any,
    code: str,
    params_dict: dict[str, Any],
    strategy_name: str,
    warmup: int,
    workers: int,
    run: Any,
) -> dict[str, tuple[list[dict] | None, int, str | None, int, int, dict | None]]:
    """Execute ``symbols`` dynamically across ``workers`` isolated subprocesses."""
    pool_size = max(1, min(workers, len(symbols)))
    creationflags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = _worker_env()
    procs: list[subprocess.Popen[bytes]] = []
    events: queue.Queue[tuple[int, Any]] = queue.Queue()
    readers: list[threading.Thread] = []

    def _reader(idx: int, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        assert stream is not None
        while True:
            try:
                msg = _read_frame(stream)
            except Exception as exc:  # noqa: BLE001
                events.put((idx, ("EOF", str(exc))))
                return
            if msg is None:
                events.put((idx, ("EOF", "worker closed pipe")))
                return
            events.put((idx, msg))

    def _send(idx: int, obj: Any) -> bool:
        proc = procs[idx]
        if proc.stdin is None or proc.poll() is not None:
            return False
        try:
            _write_frame(proc.stdin, obj)
            return True
        except OSError:
            return False

    def _payload(symbol: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "start": start,
            "end": end,
            "capital": capital,
            "want_long": want_long,
            "commission_pct": commission_pct,
            "warmup": warmup,
            "strategy_name": strategy_name,
        }

    results: dict[str, tuple[list[dict] | None, int, str | None, int, int, dict | None]] = {}
    pending = list(symbols)
    next_idx = 0
    in_flight: dict[int, str] = {}
    dead: set[int] = set()
    started = time.monotonic()
    completed = 0

    try:
        for idx in range(pool_size):
            proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "app.services._backtest_pool"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                env=env,
                creationflags=creationflags,
            )
            procs.append(proc)
            t = threading.Thread(target=_reader, args=(idx, proc), daemon=True)
            t.start()
            readers.append(t)
            _send(idx, ("INIT", str(data_dir), code, params_dict))

        # Dynamic dispatch: feed every READY worker immediately until queue
        # empties or cancellation fires.
        active = pool_size
        while active > 0 and (in_flight or next_idx < len(pending)):
            if run.cancel_requested():
                break
            try:
                idx, msg = events.get(timeout=0.1)
            except queue.Empty:
                continue
            tag = msg[0] if isinstance(msg, tuple) and msg else ""
            if tag == "READY":
                if next_idx < len(pending) and not run.cancel_requested():
                    sym = pending[next_idx]
                    next_idx += 1
                    if _send(idx, ("RUN", _payload(sym))):
                        in_flight[idx] = sym
                    else:
                        pending.append(sym)
                        dead.add(idx)
                        active -= 1
                else:
                    _send(idx, ("STOP",))
                    dead.add(idx)
                    active -= 1
            elif tag == "RES":
                _, sym, trades, nbars, err, tested_days, nt_days, rank_row = msg
                in_flight.pop(idx, None)
                results[sym] = (trades, nbars, err, tested_days, nt_days, rank_row)
                completed += 1
                if trades is not None:
                    run.symbol_done(trades, nbars, sum(t["pnl"] for t in trades))
                else:
                    run.symbol_failed(sym)
                if next_idx < len(pending) and not run.cancel_requested():
                    nxt = pending[next_idx]
                    next_idx += 1
                    if _send(idx, ("RUN", _payload(nxt))):
                        in_flight[idx] = nxt
                    else:
                        pending.append(nxt)
                        dead.add(idx)
                        active -= 1
                else:
                    _send(idx, ("STOP",))
                    dead.add(idx)
                    active -= 1
            elif tag in ("INIT_ERR", "EOF"):
                if tag == "INIT_ERR":
                    logger.warning("Backtest worker %d init failed: %s", idx, msg[1])
                stuck = in_flight.pop(idx, None)
                if stuck is not None and stuck not in results:
                    # Caller falls back sequentially for missing symbols.
                    logger.warning(
                        "Backtest worker %d exited mid-symbol %s (%s)", idx, stuck, msg[1]
                    )
                if idx not in dead:
                    dead.add(idx)
                    active -= 1
    finally:
        for idx, proc in enumerate(procs):
            if proc.poll() is None and idx not in dead:
                _send(idx, ("STOP",))
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
        deadline = time.monotonic() + 2.0
        for proc in procs:
            if proc.poll() is None:
                rem = max(0.0, deadline - time.monotonic())
                try:
                    proc.wait(timeout=rem)
                except subprocess.TimeoutExpired:
                    proc.terminate()
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
        _ = started
        _ = completed
    return results


if __name__ == "__main__":
    raise SystemExit(_worker_main())
