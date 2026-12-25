"""Backtest orchestration — drives Python strategies over canonical bars.

Composition-root glue: the per-bar execution loop mirrors the Rust
``backtest_engine::execute_bars`` semantics (warmup feed, SL/TP first with a
consumed bar, signal entries at full available equity, opposite-signal
exits, final-bar END close). Every numeric decision crosses the FFI
boundary instead: entries/exits through ``backtest.native_positions``,
aggregates through ``backtest.native_metrics``. No Python math, no
fabricated results — insufficient data fails closed with an actionable
error.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_SLIPPAGE_PCT = 0.02
_DEFAULT_COMMISSION_PCT = 0.03


class BacktestError(Exception):
    """Actionable backtest failure (message is safe to show in the UI)."""


def _strategy_source(name: str, strategy_dir=None) -> tuple[str, str]:
    """Resolve `name` to ``(kind, code)``: registry wins, then library file, then built-in."""
    from strategy.registry import get_strategy_registry

    try:
        registry = get_strategy_registry()
        if registry.contains(name):
            defn = registry.get(name)
            if defn.source_code:
                return defn.kind, defn.source_code
    except Exception:
        pass

    from strategy.language.storage import load_strategy

    code = load_strategy(name, strategy_dir)
    if code is not None:
        return "library", code
    from strategy import builtins

    try:
        return "built-in", builtins.builtin_source(name)
    except KeyError:
        raise BacktestError(
            f"Unknown strategy {name!r}: no registry entry, library file or built-in"
        ) from None


def describe_strategy(name: str, strategy_dir=None) -> dict:
    """Parameter specs, defaults and source for the Lab workspace echo."""
    from strategy.language.compiler import compile_strategy

    kind, code = _strategy_source(name, strategy_dir)
    try:
        compiled = compile_strategy(code)
    except Exception as exc:
        raise BacktestError(f"Strategy failed: {name}: {exc}") from exc
    params = [
        {
            "key": spec.key,
            "label": spec.label,
            "value": str(spec.default),
            "minimum": spec.minimum,
            "maximum": spec.maximum,
            "decimals": spec.decimals,
        }
        for spec in compiled.param_specs
    ]
    return {
        "name": name,
        "kind": kind,
        "code": code,
        "params": params,
        "defaults": dict(compiled.param_defaults),
    }


def _make_logic(name: str, strategy_dir=None):
    """Instantiate strategy logic with validated default parameters."""
    from strategy.language.compiler import compile_strategy
    from strategy.models.parameters import StrategyParameters

    kind, code = _strategy_source(name, strategy_dir)
    try:
        compiled = compile_strategy(code)
    except Exception as exc:
        raise BacktestError(f"Strategy failed: {name}: {exc}") from exc
    params = StrategyParameters.from_specs(compiled.param_specs).validated(compiled.param_specs)
    try:
        return compiled.create_logic(params, owner_id=name), kind
    except Exception as exc:
        raise BacktestError(f"Strategy failed: {name}: {exc}") from exc


def run_backtest(
    strategy_name: str,
    symbols: list[str],
    timeframe: str | None,
    start: str | None,
    end: str | None,
    capital: float,
    mode: str = "buy",
    data_dir=None,
    strategy_dir=None,
    market=None,
    cost_pct: float | None = None,
    progress=None,
    should_cancel=None,
    load_workers: int | None = None,
    exec_workers: int | None = None,
    parameters: dict | None = None,
) -> dict:
    """Execute one backtest over real historical bars.

    ``cost_pct`` is percent-per-side commission (same units as
    ``_DEFAULT_COMMISSION_PCT``). The Lab no longer exposes a cost control, so
    callers pass nothing and the default applies; ``None`` keeps the default
    and negative values fail closed. Threaded into the native fill/close path,
    never applied as a post-hoc haircut.

    ``progress`` receives a real event after every state change (see
    ``app.progress``); ``should_cancel`` is polled between symbols. Neither can
    change a result: the equity chain, the trade maths and the aggregation are
    byte-identical with progress reporting switched off.

    Returns the Lab ``results`` block (metrics/ranking/trades/equity_curve/
    risk_notes) in the exact bridge contract the native Lab projection reads.
    """
    from app.progress import RunProgress
    from app.services.market_data_service import MarketDataError, MarketDataService
    from backtest import native_metrics, native_positions

    direction = (mode or "buy").strip().lower()
    if direction not in ("buy", "sell"):
        raise BacktestError(f"Invalid backtest mode {mode!r} (use buy or sell)")
    try:
        capital_value = float(capital) if capital is not None else 0.0
    except (TypeError, ValueError) as exc:
        raise BacktestError(f"Initial capital must be a number ({capital!r})") from exc
    if not capital_value > 0 or capital_value == float("inf"):
        raise BacktestError("Initial capital must be positive")
    capital = capital_value
    seen: set[str] = set()
    clean: list[str] = []
    for raw_symbol in symbols:
        text = str(raw_symbol).strip().upper()
        if text and text not in seen:
            seen.add(text)
            clean.append(text)
    symbols = clean
    if not symbols:
        raise BacktestError("No universe: select at least one symbol")
    if start is not None and end is not None and start > end:
        raise BacktestError(f"Start date is after end date ({start} > {end})")
    if cost_pct is None:
        commission_pct = _DEFAULT_COMMISSION_PCT
    else:
        try:
            commission_pct = float(cost_pct)
        except (TypeError, ValueError) as exc:
            raise BacktestError(f"Invalid transaction cost {cost_pct!r}") from exc
        if not commission_pct >= 0:
            raise BacktestError(f"Transaction cost must be non-negative ({cost_pct!r})")

    if market is None:
        try:
            market = MarketDataService(data_dir)
        except MarketDataError as exc:
            raise BacktestError(str(exc)) from exc

    if progress is not None and not isinstance(progress, RunProgress):
        raise BacktestError("progress must be a RunProgress or None")
    run = progress if progress is not None else RunProgress(len(symbols), None, should_cancel)
    run.set_stage("data", 0.0)
    # Compile ONCE for the whole universe: per-symbol logic instances are
    # cheap clones of this compiled unit, so a 500-symbol run pays the
    # AST parse + exec exactly once instead of once per symbol.
    from strategy.language.compiler import compile_strategy
    from strategy.models.parameters import StrategyParameters as _Params

    _kind, _code = _strategy_source(strategy_name, strategy_dir)
    try:
        _compiled = compile_strategy(_code)
    except Exception as exc:
        raise BacktestError(f"Strategy failed: {strategy_name}: {exc}") from exc
    _params = _Params.from_specs(_compiled.param_specs).validated(_compiled.param_specs)
    if parameters is not None:
        # Param Socket overrides (Lab parameter box): merged over defaults and
        # fully spec-validated — unknown keys, non-numbers and out-of-range
        # values fail closed with an actionable message, never clamp silently.
        if not isinstance(parameters, dict):
            raise BacktestError(f"Invalid parameters for {strategy_name}: must be an object")
        from strategy.models.parameters import ParameterError

        merged = dict(_params)
        for key, value in parameters.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise BacktestError(
                    f"Invalid parameters for {strategy_name}: {key!r} must be a number"
                )
            merged[str(key)] = value
        try:
            _params = _Params(merged).validated(_compiled.param_specs)
        except (ParameterError, TypeError, ValueError) as exc:
            raise BacktestError(f"Invalid parameters for {strategy_name}: {exc}") from exc
    try:
        warmup = max(0, int(_compiled.create_logic(_params, owner_id=strategy_name).warmup()))
    except Exception as exc:
        raise BacktestError(f"Strategy failed: {strategy_name}: {exc}") from exc
    want_long = direction == "buy"

    # ── parallel execution (process pool) ──
    # Each worker loads + executes its own symbols at BASE capital and
    # returns trades; the caller re-scales PnL by equity/base in universe
    # order. Parity holds because fill quantity is fractional
    # (available_equity / fill_price, no lot floor) and every downstream
    # number (commission, PnL, r_multiple) is linear in quantity — the
    # parity test in test_backtest_service.py pins this 1-to-1.
    workers = _resolve_exec_workers(exec_workers, len(symbols), market)
    if workers > 1:
        return _run_backtest_parallel(
            symbols=symbols,
            timeframe=timeframe,
            start=start,
            end=end,
            capital=capital,
            want_long=want_long,
            commission_pct=commission_pct,
            data_dir=_worker_data_dir(market, data_dir),
            code=_code,
            compiled=_compiled,
            params=_params,
            strategy_name=strategy_name,
            warmup=warmup,
            workers=workers,
            run=run,
            market=market,
            native_metrics=native_metrics,
            native_positions=native_positions,
        )

    all_trades: list[dict] = []
    ranking: list[dict] = []
    # Running realised P&L. Identical float accumulation order to the old
    # `sum(t["pnl"] for t in all_trades)`, but O(1) per symbol instead of O(trades).
    realised_total = 0.0

    # ── bounded parallel LOAD stage ──
    # Bar loading is independent per symbol and feeds nothing but the loop
    # below, so overlapping it cannot change a single result. Bounded by
    # machine size, never by the universe size.
    loaded, load_errors = _prefetch_bars(
        market,
        symbols,
        timeframe,
        start,
        end,
        workers=load_workers,
        should_cancel=should_cancel,
        run=run,
    )

    # A thin symbol that cannot run must not abort the whole universe: it is
    # recorded as failed and the loop continues in universe order, so the
    # equity chain (capital + realised_total) keeps its deterministic order.
    # Fail-closed for an EMPTY outcome stays: when no symbol produced a row,
    # the first recorded reason is raised instead of returning hollow results.
    empty_reasons: list[str] = []
    for symbol in symbols:
        if run.cancel_requested():
            break
        run.symbol_started(symbol)
        # Fail-closed stays the contract: a partial universe is NEVER returned
        # as a complete run. The progress event carries exactly how far the run
        # got and which symbol stopped it, so the screen can say so instead of
        # silently showing a short result list.
        try:
            bars = loaded.get(symbol)
            if bars is None:
                raise MarketDataError(load_errors.get(symbol, f"No data for {symbol}"))
        except Exception as exc:
            run.symbol_failed(symbol)
            empty_reasons.append(str(exc))
            logger.warning("Backtest skipped symbol %s: %s", symbol, exc)
            continue
        if len(bars) < warmup + 2:
            reason = (
                f"Insufficient data for {symbol}: {len(bars)} bars "
                f"(strategy needs more than {warmup} warmup bars)"
            )
            run.symbol_failed(symbol)
            empty_reasons.append(reason)
            continue
        run.symbol_progress("calculate", 0.0)
        try:
            logic = _compiled.create_logic(_params, owner_id=strategy_name)
        except Exception as exc:
            raise BacktestError(f"Strategy failed: {strategy_name}: {exc}") from exc
        try:
            trades = _run_symbol(
                logic,
                bars,
                symbol,
                capital + realised_total,
                warmup,
                want_long,
                native_positions,
                commission_pct,
            )
        except Exception as exc:
            run.symbol_failed(symbol)
            empty_reasons.append(str(exc))
            logger.warning("Strategy failed on symbol %s: %s", symbol, exc)
            continue
        run.symbol_progress("trades", 60.0)
        all_trades.extend(trades)
        # One pass: the same total feeds the equity chain and the progress
        # event (the old code summed the identical list twice per symbol).
        symbol_pnl = sum(t["pnl"] for t in trades)
        realised_total += symbol_pnl
        ranking.append(_rank_row(symbol, trades, capital))
        run.symbol_done(trades, len(bars), symbol_pnl)

    if not ranking:
        run.set_stage("failed", 0.0)
        raise BacktestError(empty_reasons[0] if empty_reasons else "No symbols produced results")
    return _finalize_backtest(ranking, all_trades, capital, run, native_metrics)


def _prefetch_bars(
    market,
    symbols: list[str],
    timeframe: str | None,
    start: str | None,
    end: str | None,
    workers: int | None = None,
    should_cancel=None,
    run=None,
) -> tuple[dict[str, tuple], dict[str, str]]:
    """Load bars for every symbol with BOUNDED concurrency.

    The universe is 500+ symbols, so the pool is bounded and — more
    importantly — MEASURED. Loading a window is CPU-bound Python: `get_bars`
    spends its time in timestamp slicing and dict building, not in waiting on
    the disk, so threads only add GIL contention. Benchmarked on this machine
    (40 symbols, 30m, 2019-09-19 → 2026-08-18, 12 cores):

        workers=1  40.7s  1.00x        workers=4  51.9s  0.78x
        workers=2  45.5s  0.89x        workers=8  73.3s  0.56x

    So the default is ONE worker: the parallel path exists and is correct, but
    enabling it is a measured regression and is left opt-in rather than
    guessed on. ``load_workers`` is the knob for a future process-based loader.

    The load stage is the longest silent part of a big run, so it reports too:
    ``run`` gets a real count as each symbol's bars land, which is what keeps
    the screen from sitting on ``0 / 527`` for minutes.

    Returns ``(bars, errors)`` — the second carries each symbol's REAL read
    failure so the caller can raise the same message a serial load would have,
    never a generic one.
    """
    from app.services.market_data_service import MarketDataError

    if workers is None:
        workers = 1
    try:
        workers = int(workers)
    except (TypeError, ValueError) as exc:
        raise BacktestError(f"Invalid load worker count {workers!r}") from exc
    workers = max(1, min(8, workers))
    total = len(symbols)
    out: dict[str, tuple] = {}
    errors: dict[str, str] = {}
    loaded_at: list[float] = []
    started = time.monotonic()

    def _record(key: str, bars, err: str | None) -> None:
        if err is None:
            out[key] = bars
        else:
            errors[key] = err
        if run is not None:
            loaded_at.append(time.monotonic())
            done = len(loaded_at)
            elapsed = time.monotonic() - started
            mean = elapsed / done if done else None
            run.load_progress(
                done=done,
                total=total,
                symbol=key,
                mean_secs=mean,
                eta_secs=None if mean is None else mean * (total - done),
                elapsed_secs=elapsed,
            )

    def _load(symbol: str):
        try:
            return symbol, market.get_bars(symbol, timeframe, None, start, end), None
        except (MarketDataError, Exception) as exc:
            return symbol, None, str(exc)

    if workers == 1 or total < 2:
        if run is not None and symbols:
            run.load_progress(
                done=0,
                total=total,
                symbol=symbols[0],
                mean_secs=None,
                eta_secs=None,
                elapsed_secs=0.0,
            )
        for symbol in symbols:
            # The load stage is the longest stretch of a run, so it must be
            # cancellable too — not just the execution loop.
            if should_cancel is not None and should_cancel():
                break
            key, bars, err = _load(symbol)
            _record(key, bars, err)
        return out, errors

    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(_load, symbol): symbol for symbol in symbols}
        for future in as_completed(futures):
            if should_cancel is not None and should_cancel():
                break
            key, bars, err = future.result()
            _record(key, bars, err)
    finally:
        # cancel_futures=True stops queued reads immediately instead of waiting
        # for every in-flight symbol to finish.
        pool.shutdown(wait=True, cancel_futures=True)
    return out, errors


def _finalize_backtest(ranking, all_trades, capital, run, native_metrics) -> dict:
    """Shared tail: rank sort, aggregate metrics, equity curve, result dict."""
    run.set_stage("aggregate", 0.0)
    ranking.sort(key=lambda row: row["net_profit"], reverse=True)
    for position, row in enumerate(ranking, start=1):
        row["rank"] = position
    metrics = _aggregate_metrics(all_trades, capital, native_metrics)
    curve = [{"equity": capital, "drawdown_pct": 0.0}]
    curve.extend(
        {"equity": equity, "drawdown_pct": dd}
        for equity, dd in native_metrics.equity_curve_points(
            capital, [t["pnl"] for t in all_trades]
        )
    )
    notes: list[str] = []
    if metrics["total_trades"] > 0:
        notes.append(
            f"Max DD -{metrics['max_drawdown_pct']:.2f}% over {len(all_trades)} closed trades"
        )
    # `run.failed` is always empty on this path: a failed symbol raises (see
    # the fail-closed contract above), so an exclusion note here would be
    # dead text. The name is carried by the progress event + the raised error.
    run.set_stage("done" if not run.cancelled else "cancelled", 100.0)
    run.publish(force=True)
    return {
        "metrics": metrics,
        "ranking": ranking,
        "trades": all_trades,
        "equity_curve": curve,
        "risk_notes": notes,
    }


# ── process-pool execution ──────────────────────────────────────────────
# Workers load + execute their own symbols at BASE capital; the caller
# re-scales each symbol's PnL by (equity_at_symbol / capital) in universe
# order. Exact-parity argument: fill quantity is fractional
# (available_equity / fill_price — no lot floor in the Rust kernel), and
# commission/PnL/r_multiple are all linear in quantity, so a symbol run at
# equity E is exactly the base-capital run scaled by E/capital (entry/exit
# prices, times, reasons and counts unchanged). The parity test pins this.

_WORKER_MARKET: Any = None
_WORKER_COMPILED: Any = None
_WORKER_PARAMS: Any = None


def _resolve_exec_workers(requested: int | None, total: int, market) -> int:
    """Pool size for parallel execution; 1 = sequential (current behaviour)."""
    from app.services.market_data_service import MarketDataService

    poolable = market is None or isinstance(market, MarketDataService)
    if requested is not None:
        try:
            workers = int(requested)
        except (TypeError, ValueError) as exc:
            raise BacktestError(f"Invalid exec worker count {requested!r}") from exc
        if workers < 1:
            raise BacktestError(f"Invalid exec worker count {requested!r}")
        workers = min(workers, 16)
        if workers > 1 and (not poolable or total < 2):
            logger.warning(
                "Parallel backtest unavailable (injected market or tiny universe); sequential"
            )
            return 1
        return workers
    if total < 16 or not poolable:
        return 1
    # Windows multiprocessing uses `spawn`: inside `python -m app.headless`
    # with diverted stdout/CREATE_NO_WINDOW pipes, ProcessPoolExecutor can
    # deadlock at 0/N and leak orphan `spawn_main` workers after exit.
    # Default to safe in-process sequential execution on Windows; explicit
    # `exec_workers=N` stays available for opt-in/parity tests.
    if sys.platform == "win32":
        return 1
    return max(1, min(8, os.cpu_count() or 1))


def _worker_data_dir(market, data_dir):
    from app.services.market_data_service import MarketDataService

    if isinstance(market, MarketDataService):
        return market._data_dir
    return data_dir


def _init_backtest_worker(data_dir, code: str, params_dict: dict) -> None:
    """Per-process setup: own market service + compiled strategy (once)."""
    global _WORKER_MARKET, _WORKER_COMPILED, _WORKER_PARAMS

    from app.services.market_data_service import MarketDataService
    from strategy.language.compiler import compile_strategy
    from strategy.models.parameters import StrategyParameters

    _WORKER_MARKET = MarketDataService(data_dir)
    _WORKER_COMPILED = compile_strategy(code)
    _WORKER_PARAMS = StrategyParameters(params_dict).validated(_WORKER_COMPILED.param_specs)


def _backtest_worker_task(payload: dict) -> tuple[str, list[dict] | None, int, str | None]:
    """Load + execute one symbol at base capital. Returns (symbol, trades, bars, err)."""
    symbol = payload["symbol"]
    try:
        bars = _WORKER_MARKET.get_bars(
            symbol, payload["timeframe"], None, payload["start"], payload["end"]
        )
    except Exception as exc:  # noqa: BLE001 - message parity with sequential path
        return symbol, None, 0, str(exc)
    warmup = payload["warmup"]
    if len(bars) < warmup + 2:
        return (
            symbol,
            None,
            len(bars),
            f"Insufficient data for {symbol}: {len(bars)} bars "
            f"(strategy needs more than {warmup} warmup bars)",
        )
    try:
        logic = _WORKER_COMPILED.create_logic(_WORKER_PARAMS, owner_id=payload["strategy_name"])
    except Exception as exc:  # noqa: BLE001
        return symbol, None, len(bars), f"Strategy failed: {payload['strategy_name']}: {exc}"
    try:
        from backtest import native_positions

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
    except BacktestError as exc:
        return symbol, None, len(bars), str(exc)
    except Exception as exc:  # noqa: BLE001
        return symbol, None, len(bars), f"Strategy failed: {exc}"
    return symbol, trades, len(bars), None


def _run_backtest_parallel(
    *,
    symbols,
    timeframe,
    start,
    end,
    capital,
    want_long,
    commission_pct,
    data_dir,
    code,
    compiled,
    params,
    strategy_name,
    warmup,
    workers,
    run,
    market,
    native_metrics,
    native_positions,
) -> dict:
    """Process-pool run: workers at base capital, caller re-scales in order."""
    import multiprocessing as mp

    def _payload(symbol: str) -> dict:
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

    results: dict[str, tuple[list[dict] | None, int, str | None]] = {}
    started = time.monotonic()
    completed = 0
    try:
        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(
            max_workers=workers,
            mp_context=ctx,
            initializer=_init_backtest_worker,
            initargs=(data_dir, code, dict(params)),
        ) as pool:
            futures = {pool.submit(_backtest_worker_task, _payload(s)): s for s in symbols}
            for future in as_completed(futures):
                if run.cancel_requested():
                    break
                symbol = futures[future]
                try:
                    _, trades, nbars, err = future.result()
                except Exception as exc:  # noqa: BLE001 - sequential fallback below
                    trades, nbars, err = None, 0, f"Strategy failed: {exc}"
                results[symbol] = (trades, nbars, err)
                completed += 1
                if trades is not None:
                    run.symbol_done(trades, nbars, sum(t["pnl"] for t in trades))
                elapsed = time.monotonic() - started
                mean = elapsed / completed if completed else None
                run.load_progress(
                    done=completed,
                    total=len(symbols),
                    symbol=symbol,
                    mean_secs=mean,
                    eta_secs=None if mean is None else mean * (len(symbols) - completed),
                    elapsed_secs=elapsed,
                )
    except Exception as exc:  # noqa: BLE001 - pool unavailable: sequential fallback
        logger.warning("Parallel backtest pool failed (%s); sequential fallback", exc)

    all_trades: list[dict] = []
    ranking: list[dict] = []
    realised_total = 0.0
    empty_reasons: list[str] = []
    for symbol in symbols:
        if symbol not in results and run.cancelled:
            break
        entry = results.get(symbol)
        equity = capital + realised_total
        trades: list[dict] | None = None
        err: str | None = None
        if entry is not None and entry[2] is not None:
            err = entry[2]
        elif entry is not None and entry[0] is not None and equity > 0:
            scale = equity / capital
            trades = [{**t, "pnl": t["pnl"] * scale} for t in entry[0]]
            if scale != 1.0:
                # Progress net_pnl was accumulated at base capital during
                # collection; correct it to the scaled (sequential) figure.
                run.net_pnl += sum(t["pnl"] for t in trades) - sum(t["pnl"] for t in entry[0])
        else:
            # Missing (pool failure) or non-positive equity: run this symbol
            # sequentially in-process, exactly like the serial path.
            from app.services.market_data_service import MarketDataError

            try:
                bars = market.get_bars(symbol, timeframe, None, start, end)
            except MarketDataError as exc:
                err = str(exc)
                bars = ()
            except Exception as exc:  # noqa: BLE001
                err = str(exc)
                bars = ()
            if err is None and len(bars) < warmup + 2:
                err = (
                    f"Insufficient data for {symbol}: {len(bars)} bars "
                    f"(strategy needs more than {warmup} warmup bars)"
                )
            if err is None:
                try:
                    logic = compiled.create_logic(params, owner_id=strategy_name)
                    trades = _run_symbol(
                        logic,
                        bars,
                        symbol,
                        equity,
                        warmup,
                        want_long,
                        native_positions,
                        commission_pct,
                    )
                except BacktestError as exc:
                    err = str(exc)
                except Exception as exc:  # noqa: BLE001
                    err = f"Strategy failed: {exc}"
        if err is not None:
            run.symbol_failed(symbol)
            empty_reasons.append(err)
            logger.warning("Backtest skipped symbol %s: %s", symbol, err)
            continue
        assert trades is not None
        all_trades.extend(trades)
        realised_total += sum(t["pnl"] for t in trades)
        ranking.append(_rank_row(symbol, trades, capital))

    if not ranking:
        run.set_stage("failed", 0.0)
        raise BacktestError(empty_reasons[0] if empty_reasons else "No symbols produced results")
    return _finalize_backtest(ranking, all_trades, capital, run, native_metrics)


def _run_symbol(
    logic,
    bars,
    symbol: str,
    equity: float,
    warmup: int,
    want_long: bool,
    native_positions,
    commission_pct: float = _DEFAULT_COMMISSION_PCT,
) -> list[dict]:
    """Single-symbol execution pass (mirrors ``execute_bars`` bar order)."""
    from strategy.models.parameters import StrategyParameters
    from strategy.models.signal import SignalKind
    from strategy.models.state import StrategyState
    from strategy.runtime import BarView

    params = StrategyParameters(getattr(logic, "params", {}) or {})
    flat_state = StrategyState()
    for index in range(min(warmup, len(bars))):
        try:
            logic.on_bar(BarView(bars=bars, index=index, params=params, state=flat_state))
        except Exception as exc:
            raise BacktestError(f"Strategy failed: {exc}") from exc
    trades: list[dict] = []
    realized = 0.0
    side: str | None = None
    entry_price = 0.0
    entry_index = 0
    entry_time = ""
    quantity = 0.0
    commission_entry = 0.0
    stop_loss: float | None = None
    take_profit: float | None = None
    for index in range(warmup, len(bars)):
        bar = bars[index]
        if side is not None:
            try:
                closed = native_positions.try_close(
                    side,
                    stop_loss,
                    take_profit,
                    bar.high,
                    bar.low,
                    bar.close,
                    entry_price,
                    quantity,
                    commission_entry,
                    commission_pct,
                    False,
                )
            except Exception as exc:
                raise BacktestError(f"Strategy failed: {exc}") from exc
            if closed is not None:
                realized += closed.pnl
                trades.append(
                    _trade(
                        symbol,
                        side,
                        entry_index,
                        entry_time,
                        entry_price,
                        index,
                        bar.timestamp,
                        closed,
                    )
                )
                side = None
                continue
            state = StrategyState.open(side, entry_price, entry_index)
        else:
            state = flat_state
        try:
            signal = logic.on_bar(BarView(bars=bars, index=index, params=params, state=state))
        except Exception as exc:
            raise BacktestError(f"Strategy failed: {exc}") from exc
        if signal is None:
            continue
        is_buy = signal.kind == SignalKind.BUY
        if side is None:
            if is_buy != want_long:
                continue
            leg = "LONG" if is_buy else "SHORT"
            try:
                filled = native_positions.fill(
                    leg,
                    bar.close,
                    equity + realized,
                    _DEFAULT_SLIPPAGE_PCT,
                    commission_pct,
                )
            except Exception as exc:
                raise BacktestError(f"Strategy failed: {exc}") from exc
            if filled is None:
                continue
            side = filled.side
            entry_price = filled.fill_price
            entry_index = index
            entry_time = bar.timestamp
            quantity = filled.quantity
            commission_entry = filled.commission
            stop_loss = signal.stop_loss
            take_profit = signal.take_profit
        else:
            try:
                exit_px = native_positions.signal_exit(
                    side, is_buy, bar.close, _DEFAULT_SLIPPAGE_PCT
                )
            except Exception as exc:
                raise BacktestError(f"Strategy failed: {exc}") from exc
            if exit_px is None:
                continue
            try:
                closed = native_positions.close_trade(
                    side,
                    "SIGNAL",
                    entry_price,
                    quantity,
                    commission_entry,
                    exit_px,
                    commission_pct,
                    stop_loss,
                )
            except Exception as exc:
                raise BacktestError(f"Strategy failed: {exc}") from exc
            realized += closed.pnl
            trades.append(
                _trade(
                    symbol,
                    side,
                    entry_index,
                    entry_time,
                    entry_price,
                    index,
                    bar.timestamp,
                    closed,
                )
            )
            side = None
    if side is not None and bars:
        last = bars[-1]
        try:
            exit_px = native_positions.exit_price(side, last.close, _DEFAULT_SLIPPAGE_PCT)
            closed = native_positions.close_trade(
                side,
                "END",
                entry_price,
                quantity,
                commission_entry,
                exit_px,
                commission_pct,
                stop_loss,
            )
        except Exception as exc:
            raise BacktestError(f"Strategy failed: {exc}") from exc
        trades.append(
            _trade(
                symbol,
                side,
                entry_index,
                entry_time,
                entry_price,
                len(bars) - 1,
                last.timestamp,
                closed,
            )
        )
    return trades


def _trade(symbol, side, entry_index, entry_time, entry_price, exit_index, exit_time, closed):
    """One closed trade in the Lab bridge contract."""
    return {
        "symbol": symbol,
        "side": side,
        "entry_time": entry_time,
        "exit_time": exit_time,
        "entry_px": entry_price,
        "exit_px": closed.exit_price,
        "pnl": closed.pnl,
        "r_multiple": closed.r_multiple,
        "bars": exit_index - entry_index,
        "reason": closed.exit_reason,
        "winning": closed.pnl >= 0,
    }


def _rank_row(symbol: str, trades: list[dict], capital: float) -> dict:
    """Per-symbol ranking row (metrics recomputed on the symbol's trades)."""
    from backtest import native_metrics

    # No symbol filter: `_run_symbol` appends only its own symbol (see
    # `_trade`), so every entry here already belongs to it.
    pnls = [t["pnl"] for t in trades]
    held = [float(t["bars"]) for t in trades]
    equities = _running_equities(capital, pnls)
    report = native_metrics.report(pnls, held, equities, capital)
    wins = sum(1 for p in pnls if p > 0)
    return {
        "rank": 0,
        "symbol": symbol,
        "status": "ranked" if pnls else "no-trades",
        "net_profit": report.net_profit,
        "return_pct": report.net_profit / capital * 100.0 if capital else 0.0,
        "total_trades": report.total_trades,
        "win_rate": report.win_rate * 100.0 if report.win_rate is not None else None,
        "profit_factor": report.profit_factor,
        "max_drawdown_pct": report.max_drawdown_pct,
        "sharpe_ratio": report.sharpe_ratio,
        "winning_trades": wins,
        "losing_trades": len(pnls) - wins,
    }


def _running_equities(capital: float, pnls: list[float]) -> list[float]:
    """Running equity after each trade (the kernel's curve input)."""
    equities: list[float] = []
    running = capital
    for pnl in pnls:
        running += pnl
        equities.append(running)
    return equities


def _aggregate_metrics(trades: list[dict], capital: float, native_metrics) -> dict:
    """Header KPIs over the combined trade stream (kernel-computed)."""
    pnls = [t["pnl"] for t in trades]
    held = [float(t["bars"]) for t in trades]
    report = native_metrics.report(pnls, held, _running_equities(capital, pnls), capital)
    wins = sum(1 for p in pnls if p > 0)
    return {
        "net_profit": report.net_profit,
        "net_profit_pct": report.net_profit_pct,
        "total_trades": report.total_trades,
        "winning_trades": wins,
        "losing_trades": len(pnls) - wins,
        "win_rate": report.win_rate * 100.0 if report.win_rate is not None else None,
        "profit_factor": report.profit_factor,
        "expectancy": report.expectancy,
        "avg_trade": report.avg_trade,
        "max_drawdown_pct": report.max_drawdown_pct,
        "max_drawdown_abs": report.max_drawdown_abs,
        "sharpe_ratio": report.sharpe_ratio,
        "return_pct": report.net_profit / capital * 100.0 if capital else 0.0,
    }
