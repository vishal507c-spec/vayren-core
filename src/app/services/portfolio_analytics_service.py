"""AFML-guided post-trade portfolio analytics & execution ledger service.

Read-only aggregation over persisted execution journals (``<data_dir>/live/*/journal.jsonl``),
live session fills, and local OHLCV bars (``MarketDataService``). Never fabricates missing
inputs: unavailable microstructure fields (e.g., Level-2 spread, permanent market impact, or
post-fill drift without bars) are emitted as ``None`` so the UI marks them ``N/A``.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_IST = timezone(timedelta(hours=5, minutes=30))
_EULER_GAMMA = 0.5772156649015329
_TRADING_DAYS_PER_YEAR = 252.0
_MAX_CURVE_POINTS = 64


@dataclass(frozen=True)
class ExecutedFill:
    fill_id: str
    client_order_id: str
    intent_id: str
    symbol: str
    side: str
    qty: float
    price: float
    ts: str
    commission: float = 0.0
    planned_price: float | None = None
    expected_sl: float | None = None
    submitted_ts: str = ""
    order_type: str = ""
    strategy: str = ""
    source: str = "journal"


@dataclass(frozen=True)
class RoundTripTrade:
    trade_id: int
    symbol: str
    side: str
    qty: float
    entry_ts: str
    exit_ts: str
    entry_px: float
    exit_px: float
    planned_entry_px: float | None
    expected_sl: float | None
    entry_slippage_pts: float | None
    entry_slippage_bps: float | None
    entry_slippage_inr: float | None
    entry_delay_ms: float | None
    commission: float
    gross_pnl: float
    net_pnl: float
    return_pct: float
    risk_1r_inr: float | None
    r_multiple: float | None
    bars_held: int | None
    reason: str
    strategy: str
    drift_bps: dict[str, float | None] = field(default_factory=dict)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam-style inverse standard normal CDF for DSR benchmark (0 < p < 1)."""
    p = min(1.0 - 1e-12, max(1e-12, p))
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    q = p - 0.5
    r = q * q
    return ((((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q) / (
        ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
    )


def _sample_moments(values: list[float]) -> tuple[float, float, float, float] | None:
    """Return ``(mean, std, skewness, kurtosis)`` (Pearson kurtosis, normal=3.0)."""
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    if not math.isfinite(var) or var <= 1e-18:
        return None
    std = math.sqrt(var)
    if n < 3:
        return mean, std, 0.0, 3.0
    m3 = sum(((v - mean) / std) ** 3 for v in values) / n
    m4 = sum(((v - mean) / std) ** 4 for v in values) / n
    return mean, std, m3, max(1.0, m4)


def compute_psr(
    returns: list[float], benchmark_sr: float = 0.0
) -> tuple[float | None, float | None]:
    """López de Prado Probabilistic Sharpe Ratio ``(sharpe_per_obs, psr_prob_0_to_1)``."""
    n = len(returns)
    if n < 5:
        return None, None
    moments = _sample_moments(returns)
    if moments is None:
        return None, None
    mean, std, skew, kurt = moments
    sr = mean / std
    denom_sq = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr * sr)
    if not math.isfinite(denom_sq) or denom_sq <= 1e-12:
        return sr, None
    z = (sr - benchmark_sr) * math.sqrt(n - 1) / math.sqrt(denom_sq)
    return sr, _norm_cdf(z)


def compute_dsr(
    returns: list[float],
    num_trials: int,
    trial_sr_std: float | None = None,
) -> float | None:
    """López de Prado Deflated Sharpe Ratio probability in ``[0, 1]``."""
    n = len(returns)
    if n < 5 or num_trials < 2:
        return None
    moments = _sample_moments(returns)
    if moments is None:
        return None
    _, std_ret, _, _ = moments
    sr_std = (
        trial_sr_std
        if (trial_sr_std is not None and trial_sr_std > 1e-9)
        else (1.0 / math.sqrt(max(2, n - 1)))
    )
    if not math.isfinite(std_ret) or sr_std <= 0.0:
        return None
    z1 = _norm_ppf(1.0 - 1.0 / num_trials)
    z2 = _norm_ppf(1.0 - 1.0 / (num_trials * math.e))
    sr_star = sr_std * ((1.0 - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2)
    _, dsr_prob = compute_psr(returns, benchmark_sr=sr_star)
    return dsr_prob


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _norm_symbol(raw: Any) -> str:
    sym = str(raw or "").strip().upper()
    if sym.startswith("NSE:"):
        sym = sym[4:]
    for suffix in ("-EQ", "-BE", "-BZ", "-SM", "-ST"):
        if sym.endswith(suffix):
            sym = sym[: -len(suffix)]
            break
    return sym


def _parse_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    iso = text.replace("Z", "+00:00")
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(_IST) if dt.tzinfo else dt.replace(tzinfo=_IST)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        with contextlib.suppress(ValueError):
            return datetime.strptime(text[:19], fmt).replace(tzinfo=_IST)
    return None


def _fmt_ist(dt: datetime | None, fallback: str) -> str:
    if dt is None:
        return fallback
    return dt.astimezone(_IST).strftime("%Y-%m-%d %H:%M:%S")


def _downsample(values: list[float], max_points: int = _MAX_CURVE_POINTS) -> list[float]:
    if len(values) <= max_points:
        return [round(v, 4) for v in values]
    step = (len(values) - 1) / (max_points - 1)
    return [round(values[round(i * step)], 4) for i in range(max_points)]


def _in_date_range(ts: str, start: str | None, end: str | None) -> bool:
    day = ts[:10] if len(ts) >= 10 else ""
    if not day:
        return not start and not end
    if start and day < start[:10]:
        return False
    return not (end and day > end[:10])


def _load_fills_from_journals(
    data_dir: Path,
    extra_fills: list[dict[str, Any]] | None = None,
) -> list[ExecutedFill]:
    """Read all persisted ``journal.jsonl`` files under ``<data_dir>/live/`` read-only."""
    fills: list[ExecutedFill] = []
    seen_ids: set[str] = set()
    live_root = data_dir / "live"
    journal_paths: list[Path] = []
    if live_root.is_dir():
        journal_paths.extend(sorted(live_root.glob("*/journal.jsonl")))
        direct = live_root / "journal.jsonl"
        if direct.is_file():
            journal_paths.append(direct)

    for jpath in journal_paths:
        planned: dict[str, dict[str, Any]] = {}
        submitted: dict[str, dict[str, Any]] = {}
        signals: dict[str, str] = {}
        try:
            with jpath.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    kind = str(rec.get("kind") or "").upper()
                    cid = str(rec.get("client_order_id") or "").strip()
                    iid = str(rec.get("intent_id") or "").strip()
                    if kind == "SIGNAL_GENERATED":
                        strat = str(rec.get("strategy_id") or "").strip()
                        if strat:
                            signals[str(rec.get("signal_id") or "default")] = strat
                    elif kind == "ORDER_PLANNED":
                        if cid:
                            planned[cid] = rec
                        if iid:
                            planned[f"intent:{iid}"] = rec
                    elif kind == "ORDER_SUBMITTED":
                        if cid:
                            submitted[cid] = rec
                    elif kind == "FILL":
                        sym = _norm_symbol(rec.get("symbol"))
                        qty = _safe_float(rec.get("fill_qty")) or _safe_float(rec.get("quantity"))
                        px = _safe_float(rec.get("fill_price")) or _safe_float(rec.get("price"))
                        if not sym or not qty or qty <= 0.0 or not px or px <= 0.0:
                            continue
                        fid = str(rec.get("fill_id") or "").strip()
                        dedup = fid or f"{cid}:{rec.get('ts', '')}:{qty}:{px}"
                        if dedup in seen_ids:
                            continue
                        seen_ids.add(dedup)
                        plan = planned.get(cid) or planned.get(f"intent:{iid}") or {}
                        sub = submitted.get(cid) or {}
                        side = str(
                            rec.get("side") or plan.get("side") or sub.get("side") or ""
                        ).upper()
                        if side not in ("BUY", "SELL"):
                            side = "BUY" if side == "LONG" else "SELL" if side == "SHORT" else ""
                        if not side:
                            continue
                        trig = _safe_float(plan.get("trigger_price")) or _safe_float(
                            sub.get("trigger_price")
                        )
                        exp_sl = _safe_float(plan.get("expected_sl"))
                        strat = str(
                            rec.get("strategy")
                            or plan.get("strategy")
                            or next(iter(signals.values()), "")
                        ).strip()
                        fills.append(
                            ExecutedFill(
                                fill_id=dedup,
                                client_order_id=cid,
                                intent_id=iid,
                                symbol=sym,
                                side=side,
                                qty=qty,
                                price=px,
                                ts=str(rec.get("ts") or rec.get("timestamp") or ""),
                                commission=_safe_float(rec.get("commission")) or 0.0,
                                planned_price=trig,
                                expected_sl=exp_sl,
                                submitted_ts=str(sub.get("ts") or ""),
                                order_type=str(
                                    plan.get("order_type") or sub.get("order_type") or ""
                                ),
                                strategy=strat,
                                source="journal",
                            )
                        )
        except OSError:
            continue

    for raw in extra_fills or ():
        if not isinstance(raw, dict):
            continue
        sym = _norm_symbol(raw.get("symbol"))
        qty = _safe_float(raw.get("quantity")) or _safe_float(raw.get("fill_qty"))
        px = _safe_float(raw.get("price")) or _safe_float(raw.get("fill_price"))
        side = str(raw.get("side") or "").strip().upper()
        if side == "LONG":
            side = "BUY"
        elif side == "SHORT":
            side = "SELL"
        if not sym or side not in ("BUY", "SELL") or not qty or qty <= 0.0 or not px or px <= 0.0:
            continue
        oid = str(raw.get("order_id") or raw.get("client_order_id") or "").strip()
        ts = str(raw.get("time") or raw.get("timestamp") or "")
        fid = str(raw.get("fill_id") or "").strip() or f"{oid}:{ts}:{qty}:{px}"
        if fid in seen_ids:
            continue
        seen_ids.add(fid)
        fills.append(
            ExecutedFill(
                fill_id=fid,
                client_order_id=oid,
                intent_id=str(raw.get("intent_id") or ""),
                symbol=sym,
                side=side,
                qty=qty,
                price=px,
                ts=ts,
                commission=_safe_float(raw.get("commission")) or 0.0,
                planned_price=_safe_float(raw.get("planned_price"))
                or _safe_float(raw.get("trigger_price")),
                expected_sl=_safe_float(raw.get("expected_sl")),
                strategy=str(raw.get("strategy") or "").strip(),
                source="live_snapshot",
            )
        )

    fills.sort(key=lambda f: (_parse_ts(f.ts) or datetime.min.replace(tzinfo=_IST), f.fill_id))
    return fills


def _pair_round_trips(fills: list[ExecutedFill]) -> list[RoundTripTrade]:
    """Deterministic FIFO matching of fills into closed round-trip trades."""
    lots_by_symbol: dict[str, list[dict[str, Any]]] = {}
    trades: list[RoundTripTrade] = []
    next_id = 1

    for fill in fills:
        queue = lots_by_symbol.setdefault(fill.symbol, [])
        remaining = fill.qty
        fill_dt = _parse_ts(fill.ts)
        sub_dt = _parse_ts(fill.submitted_ts)
        delay_ms: float | None = None
        if fill_dt is not None and sub_dt is not None:
            diff_ms = (fill_dt - sub_dt).total_seconds() * 1000.0
            if diff_ms >= 0.0 and math.isfinite(diff_ms):
                delay_ms = diff_ms

        while remaining > 1e-9 and queue and queue[0]["side"] != fill.side:
            open_lot = queue[0]
            matched = min(remaining, open_lot["qty"])
            is_long = open_lot["side"] == "BUY"
            dir_sign = 1.0 if is_long else -1.0
            entry_px = open_lot["price"]
            exit_px = fill.price
            gross_pnl = (exit_px - entry_px) * dir_sign * matched
            comm_share = open_lot["commission"] * (
                matched / open_lot["orig_qty"]
            ) + fill.commission * (matched / fill.qty)
            net_pnl = gross_pnl - comm_share
            notional = entry_px * matched
            ret_pct = (net_pnl / notional * 100.0) if notional > 0.0 else 0.0

            planned_px: float | None = open_lot["planned_price"]
            slip_pts: float | None = None
            slip_bps: float | None = None
            slip_inr: float | None = None
            if planned_px is not None and planned_px > 0.0:
                # Positive = price improvement vs planned/arrival price; negative = adverse cost.
                pts = (float(planned_px) - entry_px) * dir_sign
                slip_pts = pts
                slip_bps = (pts / float(planned_px)) * 10_000.0
                slip_inr = pts * matched

            exp_sl: float | None = open_lot["expected_sl"]
            risk_1r: float | None = None
            r_mult: float | None = None
            if exp_sl is not None:
                risk_pts = abs(entry_px - exp_sl)
                if risk_pts > 1e-9:
                    risk_1r = risk_pts * matched
                    r_mult = net_pnl / risk_1r

            reason = "SL" if fill.intent_id.startswith("sl:") else "SIGNAL"
            trades.append(
                RoundTripTrade(
                    trade_id=next_id,
                    symbol=fill.symbol,
                    side="LONG" if is_long else "SHORT",
                    qty=matched,
                    entry_ts=_fmt_ist(_parse_ts(open_lot["ts"]), open_lot["ts"]),
                    exit_ts=_fmt_ist(fill_dt, fill.ts),
                    entry_px=entry_px,
                    exit_px=exit_px,
                    planned_entry_px=planned_px,
                    expected_sl=exp_sl,
                    entry_slippage_pts=slip_pts,
                    entry_slippage_bps=slip_bps,
                    entry_slippage_inr=slip_inr,
                    entry_delay_ms=open_lot["delay_ms"],
                    commission=comm_share,
                    gross_pnl=gross_pnl,
                    net_pnl=net_pnl,
                    return_pct=ret_pct,
                    risk_1r_inr=risk_1r,
                    r_multiple=r_mult,
                    bars_held=None,
                    reason=reason,
                    strategy=open_lot["strategy"] or fill.strategy,
                )
            )
            next_id += 1
            remaining -= matched
            open_lot["qty"] -= matched
            if open_lot["qty"] <= 1e-9:
                queue.pop(0)

        if remaining > 1e-9:
            queue.append(
                {
                    "side": fill.side,
                    "qty": remaining,
                    "orig_qty": fill.qty,
                    "price": fill.price,
                    "ts": fill.ts,
                    "commission": fill.commission,
                    "planned_price": fill.planned_price,
                    "expected_sl": fill.expected_sl,
                    "delay_ms": delay_ms,
                    "strategy": fill.strategy,
                }
            )
    return trades


def _find_symbol_db(data_dir: Path, symbol: str) -> Path | None:
    sym = _norm_symbol(symbol)
    for base in (data_dir / "market", data_dir):
        if not base.is_dir():
            continue
        for candidate in (base / f"{sym}.db", base / f"NSE_{sym}.db"):
            if candidate.is_file():
                return candidate
    return None


def _load_recent_bars(data_dir: Path, symbol: str, limit: int = 260) -> list[tuple[str, float]]:
    db = _find_symbol_db(data_dir, symbol)
    if db is None:
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT candle_time, close FROM ohlcv ORDER BY candle_time DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    rows.reverse()
    return [(str(r[0]), float(r[1])) for r in rows if r[1] and float(r[1]) > 0.0]


def _symbol_daily_vol_pct(data_dir: Path, symbol: str) -> float | None:
    """Annualized volatility (%) from local daily close series (read-only)."""
    bars = _load_recent_bars(data_dir, symbol, limit=500)
    if len(bars) < 20:
        return None
    daily_close: dict[str, float] = {}
    for ts, close in bars:
        if len(ts) >= 10:
            daily_close[ts[:10]] = close
    ordered = [daily_close[k] for k in sorted(daily_close)]
    if len(ordered) < 10:
        return None
    log_rets = [
        math.log(ordered[i] / ordered[i - 1])
        for i in range(1, len(ordered))
        if ordered[i - 1] > 0.0 and ordered[i] > 0.0
    ]
    if len(log_rets) < 8:
        return None
    std = statistics.stdev(log_rets)
    vol = std * math.sqrt(_TRADING_DAYS_PER_YEAR) * 100.0
    return vol if math.isfinite(vol) and vol > 0.0 else None


def _post_fill_drift_for_symbol(
    data_dir: Path,
    symbol: str,
    sym_trades: list[RoundTripTrade],
) -> dict[str, float | None]:
    """Compute honest post-entry drift (bps) across available bar offsets (+1..+4 bars)."""
    horizons: tuple[str, ...] = ("+1b", "+2b", "+4b", "+8b")
    empty: dict[str, float | None] = dict.fromkeys(horizons)
    if not sym_trades:
        return empty
    db = _find_symbol_db(data_dir, symbol)
    if db is None:
        return empty
    min_day = min(t.entry_ts[:10] for t in sym_trades if len(t.entry_ts) >= 10)
    trade_dts = [
        dt
        for t in sym_trades
        if (dt := (_parse_ts(t.exit_ts) or _parse_ts(t.entry_ts))) is not None
    ]
    if not trade_dts:
        return empty
    max_dt = max(trade_dts)
    end_day = (max_dt + timedelta(days=5)).strftime("%Y-%m-%d")
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT candle_time, close FROM ohlcv WHERE candle_time >= ? AND candle_time <= ?"
                " ORDER BY candle_time ASC",
                (min_day, end_day + " 23:59:59"),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return empty
    if not rows:
        return empty
    bar_times = [str(r[0])[:16] for r in rows]
    bar_closes = [float(r[1]) for r in rows]
    buckets: dict[str, list[float]] = {h: [] for h in horizons}
    offsets = {"+1b": 1, "+2b": 2, "+4b": 4, "+8b": 8}

    for tr in sym_trades:
        key = tr.entry_ts[:16]
        idx = next((i for i, bt in enumerate(bar_times) if bt >= key), None)
        if idx is None or tr.entry_px <= 0.0:
            continue
        dir_sign = 1.0 if tr.side == "LONG" else -1.0
        for label, off in offsets.items():
            if idx + off < len(bar_closes):
                drift = ((bar_closes[idx + off] - tr.entry_px) * dir_sign / tr.entry_px) * 10_000.0
                if math.isfinite(drift):
                    buckets[label].append(drift)
    return {label: (sum(vals) / len(vals)) if vals else None for label, vals in buckets.items()}


def _drawdown_and_tuw(pnls: list[float], starting_capital: float) -> tuple[float | None, int]:
    """Max drawdown % (bounded 0..100) and longest underwater streak (trades)."""
    if not pnls or starting_capital <= 0.0:
        return None, 0
    eq = starting_capital
    peak = starting_capital
    max_dd = 0.0
    tuw = 0
    max_tuw = 0
    for pnl in pnls:
        eq = max(0.0, eq + pnl)
        if eq >= peak:
            peak = eq
            tuw = 0
        else:
            tuw += 1
            if tuw > max_tuw:
                max_tuw = tuw
            if peak > 0.0:
                dd = (peak - eq) / peak * 100.0
                if dd > max_dd:
                    max_dd = dd
    return min(100.0, max(0.0, max_dd)), max_tuw


def _information_ratio(trades: list[RoundTripTrade], starting_capital: float) -> float | None:
    """Annualized daily Information Ratio (mean daily return / daily std * sqrt(252))."""
    if starting_capital <= 0.0:
        return None
    by_day: dict[str, float] = {}
    for tr in trades:
        day = tr.exit_ts[:10] if len(tr.exit_ts) >= 10 else ""
        if day:
            by_day[day] = by_day.get(day, 0.0) + tr.net_pnl / starting_capital
    if len(by_day) < 3:
        return None
    rets = list(by_day.values())
    std = statistics.stdev(rets)
    if not math.isfinite(std) or std <= 1e-12:
        return None
    return (statistics.mean(rets) / std) * math.sqrt(_TRADING_DAYS_PER_YEAR)


def build_portfolio_afml_report(
    data_dir: Path | str,
    *,
    starting_capital: float = 10_000.0,
    extra_fills: list[dict[str, Any]] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Build the complete AFML-guided read-only portfolio analytics payload."""
    root = Path(data_dir)
    all_fills = _load_fills_from_journals(root, extra_fills=extra_fills)
    all_trades = _pair_round_trips(all_fills)
    trades = [t for t in all_trades if _in_date_range(t.exit_ts, start_date, end_date)]
    cap = float(starting_capital) if starting_capital and starting_capital > 0 else 10_000.0

    if not trades:
        return {
            "has_data": False,
            "data_source": "journal+live",
            "starting_capital": cap,
            "date_from": start_date or "",
            "date_to": end_date or "",
            "total_trades": 0,
            "total_fills": len(all_fills),
            "symbols_tracked": 0,
            "summary": {
                "net_realized_pnl": None,
                "impl_shortfall_bps": None,
                "impl_shortfall_inr": None,
                "psr_sharpe": None,
                "psr_confidence": None,
                "dsr_confidence": None,
                "information_ratio": None,
                "avg_risk_1r_inr": None,
                "post_fill_drift_bps": None,
                "execution_efficiency_pct": None,
                "max_drawdown_pct": None,
                "max_tuw_trades": 0,
                "avg_delay_ms": None,
                "total_commission": None,
                "wins": 0,
                "losses": 0,
                "win_rate_pct": None,
                "slippage_trades": 0,
                "drift_curve": [],
                "drift_labels": ["+1b", "+2b", "+4b", "+8b"],
            },
            "stocks": [],
            "trades": [],
            "sizing_rows": [],
            "notes": [
                "No executed round-trip trades found in live execution journals or session fills.",
                "Metrics remain N/A until real fills are recorded (zero mock data).",
            ],
        }

    # Group by symbol.
    by_sym: dict[str, list[RoundTripTrade]] = {}
    for tr in trades:
        by_sym.setdefault(tr.symbol, []).append(tr)

    sym_vols: dict[str, float | None] = {
        sym: _symbol_daily_vol_pct(root, sym) for sym in sorted(by_sym)
    }
    inv_vol_sum = sum(1.0 / v for v in sym_vols.values() if v is not None and v > 0.0)

    stock_rows: list[dict[str, Any]] = []
    sizing_rows: list[dict[str, Any]] = []
    sym_trial_srs: list[float] = []

    for sym, sym_trades in sorted(by_sym.items()):
        rets = [t.return_pct / 100.0 for t in sym_trades]
        sr_obs, psr_prob = compute_psr(rets)
        if sr_obs is not None:
            sym_trial_srs.append(sr_obs)
        pnls = [t.net_pnl for t in sym_trades]
        net_pnl = sum(pnls)
        slip_pts_vals = [
            t.entry_slippage_pts for t in sym_trades if t.entry_slippage_pts is not None
        ]
        slip_bps_vals = [
            t.entry_slippage_bps for t in sym_trades if t.entry_slippage_bps is not None
        ]
        slip_inr_vals = [
            t.entry_slippage_inr for t in sym_trades if t.entry_slippage_inr is not None
        ]
        delay_vals = [t.entry_delay_ms for t in sym_trades if t.entry_delay_ms is not None]
        risk_vals = [t.risk_1r_inr for t in sym_trades if t.risk_1r_inr is not None]
        wins = sum(1 for p in pnls if p > 0.0)
        losses = sum(1 for p in pnls if p < 0.0)
        avg_slip_pts = (sum(slip_pts_vals) / len(slip_pts_vals)) if slip_pts_vals else None
        avg_slip_bps = (sum(slip_bps_vals) / len(slip_bps_vals)) if slip_bps_vals else None
        total_slip_inr = sum(slip_inr_vals) if slip_inr_vals else None
        avg_delay_ms = (sum(delay_vals) / len(delay_vals)) if delay_vals else None
        avg_risk_1r = (sum(risk_vals) / len(risk_vals)) if risk_vals else None
        avg_qty = sum(t.qty for t in sym_trades) / len(sym_trades)
        sigma = sym_vols.get(sym)
        inv_vol_w = (
            ((1.0 / sigma) / inv_vol_sum * 100.0)
            if (sigma is not None and sigma > 0.0 and inv_vol_sum > 0.0)
            else None
        )
        drift_map = _post_fill_drift_for_symbol(root, sym, sym_trades)
        drift_primary = drift_map.get("+2b")
        if drift_primary is None:
            drift_primary = next((v for v in drift_map.values() if v is not None), None)
        dd_pct, tuw = _drawdown_and_tuw(pnls, cap)
        comm_total = sum(t.commission for t in sym_trades)
        eff = (
            max(0.0, min(100.0, 100.0 + avg_slip_bps / 100.0)) if avg_slip_bps is not None else None
        )
        eq_curve: list[float] = [0.0]
        cum = 0.0
        for p in pnls:
            cum += p
            eq_curve.append(cum)
        ir = _information_ratio(sym_trades, cap)

        stock_rows.append(
            {
                "symbol": sym,
                "trades": len(sym_trades),
                "wins": wins,
                "losses": losses,
                "win_rate_pct": (wins / len(sym_trades) * 100.0),
                "avg_risk_1r_inr": avg_risk_1r,
                "avg_qty": avg_qty,
                "sigma_vol_pct": sigma,
                "inv_vol_weight_pct": inv_vol_w,
                "slippage_pts": avg_slip_pts,
                "slippage_bps": avg_slip_bps,
                "slippage_inr": total_slip_inr,
                "avg_delay_ms": avg_delay_ms,
                "commission_inr": comm_total,
                "drift_bps": drift_primary,
                "drift_map": drift_map,
                "sharpe": sr_obs,
                "psr_prob": psr_prob,
                "information_ratio": ir,
                "exec_efficiency_pct": eff,
                "max_drawdown_pct": dd_pct,
                "max_tuw_trades": tuw,
                "net_realized_pnl": net_pnl,
                "equity_curve": _downsample(eq_curve),
            }
        )
        sizing_rows.append(
            {
                "symbol": sym,
                "sigma_vol_pct": sigma,
                "inv_vol_weight_pct": inv_vol_w,
                "avg_risk_1r_inr": avg_risk_1r,
                "avg_qty": avg_qty,
                "max_drawdown_pct": dd_pct,
                "max_tuw_trades": tuw,
                "net_realized_pnl": net_pnl,
            }
        )

    stock_rows.sort(key=lambda r: float(r["net_realized_pnl"]), reverse=True)
    sizing_rows.sort(
        key=lambda r: (
            r["inv_vol_weight_pct"] if r["inv_vol_weight_pct"] is not None else -1.0,
            r["net_realized_pnl"],
        ),
        reverse=True,
    )

    all_rets = [t.return_pct / 100.0 for t in trades]
    all_pnls = [t.net_pnl for t in trades]
    sr_all, psr_all = compute_psr(all_rets)
    trial_sr_std = statistics.stdev(sym_trial_srs) if len(sym_trial_srs) >= 2 else None
    dsr_all = compute_dsr(all_rets, num_trials=max(1, len(by_sym)), trial_sr_std=trial_sr_std)
    ir_all = _information_ratio(trades, cap)
    dd_all, tuw_all = _drawdown_and_tuw(all_pnls, cap)

    all_slip_bps = [t.entry_slippage_bps for t in trades if t.entry_slippage_bps is not None]
    all_slip_inr = [t.entry_slippage_inr for t in trades if t.entry_slippage_inr is not None]
    all_delays = [t.entry_delay_ms for t in trades if t.entry_delay_ms is not None]
    all_risks = [t.risk_1r_inr for t in trades if t.risk_1r_inr is not None]
    avg_is_bps = (sum(all_slip_bps) / len(all_slip_bps)) if all_slip_bps else None
    total_is_inr = sum(all_slip_inr) if all_slip_inr else None
    exec_eff = max(0.0, min(100.0, 100.0 + avg_is_bps / 100.0)) if avg_is_bps is not None else None
    wins_all = sum(1 for p in all_pnls if p > 0.0)
    losses_all = sum(1 for p in all_pnls if p < 0.0)
    total_comm = sum(t.commission for t in trades)

    drift_labels = ["+1b", "+2b", "+4b", "+8b"]
    drift_curve: list[float] = []
    has_any_drift = False
    for lbl in drift_labels:
        vals = [
            float(r["drift_map"][lbl]) for r in stock_rows if r["drift_map"].get(lbl) is not None
        ]
        if vals:
            has_any_drift = True
            drift_curve.append(round(sum(vals) / len(vals), 3))
        else:
            drift_curve.append(0.0)
    primary_drift = None
    if has_any_drift:
        vals_2b = [
            float(r["drift_map"]["+2b"])
            for r in stock_rows
            if r["drift_map"].get("+2b") is not None
        ]
        primary_drift = (sum(vals_2b) / len(vals_2b)) if vals_2b else drift_curve[0]

    serialized_trades = [
        {
            "trade_id": t.trade_id,
            "symbol": t.symbol,
            "side": t.side,
            "qty": t.qty,
            "entry_ts": t.entry_ts,
            "exit_ts": t.exit_ts,
            "entry_px": t.entry_px,
            "exit_px": t.exit_px,
            "planned_entry_px": t.planned_entry_px,
            "expected_sl": t.expected_sl,
            "entry_slippage_pts": t.entry_slippage_pts,
            "entry_slippage_bps": t.entry_slippage_bps,
            "entry_slippage_inr": t.entry_slippage_inr,
            "entry_delay_ms": t.entry_delay_ms,
            "commission": t.commission,
            "net_pnl": t.net_pnl,
            "risk_1r_inr": t.risk_1r_inr,
            "r_multiple": t.r_multiple,
            "reason": t.reason,
            "strategy": t.strategy,
        }
        for t in reversed(trades)
    ]

    return {
        "has_data": True,
        "data_source": "journal+live",
        "starting_capital": cap,
        "date_from": trades[0].entry_ts[:10] if trades else (start_date or ""),
        "date_to": trades[-1].exit_ts[:10] if trades else (end_date or ""),
        "total_trades": len(trades),
        "total_fills": len(all_fills),
        "symbols_tracked": len(stock_rows),
        "summary": {
            "net_realized_pnl": sum(all_pnls),
            "impl_shortfall_bps": avg_is_bps,
            "impl_shortfall_inr": total_is_inr,
            "psr_sharpe": sr_all,
            "psr_confidence": psr_all,
            "dsr_confidence": dsr_all,
            "information_ratio": ir_all,
            "avg_risk_1r_inr": (sum(all_risks) / len(all_risks)) if all_risks else None,
            "post_fill_drift_bps": primary_drift,
            "execution_efficiency_pct": exec_eff,
            "max_drawdown_pct": dd_all,
            "max_tuw_trades": tuw_all,
            "avg_delay_ms": (sum(all_delays) / len(all_delays)) if all_delays else None,
            "total_commission": total_comm,
            "wins": wins_all,
            "losses": losses_all,
            "win_rate_pct": wins_all / len(trades) * 100.0,
            "slippage_trades": len(all_slip_bps),
            "drift_curve": drift_curve if has_any_drift else [],
            "drift_labels": drift_labels,
        },
        "stocks": stock_rows,
        "trades": serialized_trades,
        "sizing_rows": sizing_rows,
        "notes": [
            "Read-only AFML analytics over real execution journals and local OHLCV bars.",
            "Level-2 spread, permanent market impact, and VPIN are marked N/A (not recorded).",
        ],
    }
