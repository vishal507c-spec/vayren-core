"""OBR C1C4 decimal threshold boundary, parameter round-trip, and zero-vs-default comparison."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from strategy.models.parameters import StrategyParameters
from strategy.obr_c1c4_engine import (
    Bar as EngineBar,
)
from strategy.obr_c1c4_engine import (
    OBREngine,
    Strategy,
    StrategyConfig,
    exact_range_pct,
    meets_range_threshold_pct,
)
from strategy.registry import OBR_C1C4_SPECS

IST = timezone(timedelta(hours=5, minutes=30))


def _bar(
    idx: int, day: datetime, hh: int, mm: int, op: float, hi: float, lo: float, cl: float
) -> EngineBar:
    ts = day.replace(hour=hh, minute=mm, second=0, microsecond=0, tzinfo=IST)
    return EngineBar(bar_index=idx, ts=ts, open=op, high=hi, low=lo, close=cl, volume=10_000.0)


def _synthetic_day(
    start_idx: int, day: datetime, *, c1_pct: float, c4_pct: float
) -> list[EngineBar]:
    """Build 7 synthetic 30m bars (09:15..15:15 IST) with exact C1/C4 % ranges vs prevClose=1000."""
    base = 1000.0
    c1_range = base * (c1_pct / 100.0)
    c4_range = base * (c4_pct / 100.0)
    return [
        _bar(start_idx + 0, day, 9, 15, base, base + c1_range, base, base + 0.5),  # C1
        _bar(start_idx + 1, day, 9, 45, base, base + 1.0, base - 1.0, base),  # C2
        _bar(start_idx + 2, day, 10, 15, base, base + 20.0, base - 2.0, base),  # C3 REF (High=1020)
        _bar(start_idx + 3, day, 10, 45, base + c4_range, base + c4_range, base, base + 0.2),  # C4
        _bar(start_idx + 4, day, 11, 15, base - 0.1, base + 0.5, base - 5.0, base - 4.0),  # C5
        _bar(start_idx + 5, day, 11, 45, base - 4.0, base - 3.0, base - 6.0, base - 5.0),  # C6
        _bar(start_idx + 6, day, 15, 15, base - 5.0, base - 4.0, base - 6.0, base - 4.5),  # EOD
    ]


def _run_engine(days: list[tuple[datetime, float, float]], cfg: StrategyConfig) -> OBREngine:
    eng = OBREngine(cfg)
    # Seed prior session close = 1000.0 for deterministic metaLabelPass calculation.
    seed_day = days[0][0] - timedelta(days=1)
    eng.process_bar(_bar(0, seed_day, 15, 15, 1000.0, 1001.0, 999.0, 1000.0))
    idx = 1
    for day, c1_pct, c4_pct in days:
        for b in _synthetic_day(idx, day, c1_pct=c1_pct, c4_pct=c4_pct):
            eng.process_bar(b)
            idx += 1
    return eng


@pytest.mark.parametrize(
    ("c1_pct", "c4_pct", "expected_pass"),
    [
        (0.349, 0.451, False),
        (0.350, 0.451, True),
        (0.351, 0.451, True),
        (0.351, 0.449, False),
        # Updated from legacy IEEE-754 False: (4.5 / 1000.0) * 100.0 was
        # 0.44999999999999996 < 0.45 in binary float64. Exact decimal math
        # requires 0.450000% >= 0.45% -> PASS.
        (0.351, 0.450, True),
        (0.351, 0.451, True),
    ],
)
def test_obr_c1_c4_exact_threshold_boundaries(
    c1_pct: float, c4_pct: float, expected_pass: bool
) -> None:
    cfg = StrategyConfig(refIndex=3, c1ThresholdPct=0.35, c4ThresholdPct=0.45, useCalendar=False)
    eng = _run_engine([(datetime(2026, 6, 15), c1_pct, c4_pct)], cfg)
    assert eng.metaLabelPass is expected_pass, (
        f"c1={c1_pct}% c4={c4_pct}% expected={expected_pass} got={eng.metaLabelPass}"
    )


def test_correct_thresholds_vs_zero_thresholds_diverges_on_borderline_days() -> None:
    # Day 1 passes 0.35/0.45; Days 2 & 3 only pass if thresholds are corrupted to 0.0/0.0.
    start = datetime(2026, 6, 15)
    schedule = [
        (start, 0.50, 0.60),
        (start + timedelta(days=1), 0.10, 0.60),
        (start + timedelta(days=2), 0.50, 0.15),
    ]
    eng_default = _run_engine(
        schedule,
        StrategyConfig(c1ThresholdPct=0.35, c4ThresholdPct=0.45, useCalendar=False),
    )
    eng_zero = _run_engine(
        schedule,
        StrategyConfig(c1ThresholdPct=0.0, c4ThresholdPct=0.0, useCalendar=False),
    )
    assert (
        eng_default.trades != eng_zero.trades or eng_default.metaLabelPass != eng_zero.metaLabelPass
    )


@pytest.mark.parametrize("val", [0, 0.01, 0.05, 0.10, 0.35, 0.45, 0.75, 1.25, 2.555, 5.00])
def test_all_requested_decimal_values_survive_validation_and_slippage(val: float) -> None:
    raw = {spec.key: spec.default for spec in OBR_C1C4_SPECS}
    raw.update(
        {
            "c1ThresholdPct": val,
            "c4ThresholdPct": val,
            "buySlippagePct": val,
            "sellSlippagePct": val,
            "slSlippagePct": val,
            "commissionPct": val,
        }
    )
    validated = StrategyParameters(raw).validated(OBR_C1C4_SPECS)
    for k in (
        "c1ThresholdPct",
        "c4ThresholdPct",
        "buySlippagePct",
        "sellSlippagePct",
        "slSlippagePct",
        "commissionPct",
    ):
        assert validated[k] == pytest.approx(float(val), abs=1e-9)
    assert validated["refIndex"] == 3.0
    assert validated["exitHour"] == 15.0
    assert validated["exitMinute"] == 15.0
    assert validated["extendBars"] == 5.0


def test_registry_defaults_and_explicit_zero_preservation() -> None:
    reg_specs = {s.key: s for s in OBR_C1C4_SPECS}
    eng_specs = {s.key: s for s in Strategy.param_specs()}
    for specs in (reg_specs, eng_specs):
        assert specs["c1ThresholdPct"].default == 0.35
        assert specs["c1ThresholdPct"].decimals == 3
        assert specs["c4ThresholdPct"].default == 0.45
        assert specs["c4ThresholdPct"].decimals == 3
    base = {s.key: s.default for s in reg_specs.values()}
    base["c1ThresholdPct"] = 0.0
    base["c4ThresholdPct"] = 0.0
    validated = StrategyParameters(base).validated(tuple(reg_specs.values()))
    assert validated["c1ThresholdPct"] == 0.0
    assert validated["c4ThresholdPct"] == 0.0


@pytest.mark.parametrize(
    ("c1_pct", "expected"),
    [
        ("0.340000", False),
        ("0.349000", False),
        ("0.349999", False),
        ("0.350000", True),
        ("0.350001", True),
        ("0.351000", True),
        ("0.360000", True),
    ],
)
def test_phase3_exact_c1_boundary_matrix_engine_and_helper(c1_pct: str, expected: bool) -> None:
    # Use prev_close=1_000_000 so 0.349999% -> exact 3499.99 range without rounding.
    pc = Decimal("1000000")
    c1_range = (pc * Decimal(c1_pct)) / Decimal(100)
    c4_range = (pc * Decimal("0.500000")) / Decimal(100)
    assert meets_range_threshold_pct(pc + c1_range, pc, pc, "0.35") is expected
    assert exact_range_pct(pc + c1_range, pc, pc) == Decimal(c1_pct)
    assert meets_range_threshold_pct(float(pc + c1_range), float(pc), float(pc), 0.35) is expected

    # Identical decision inside OBREngine (Backtest / Strategy Lab / LIVE engine)
    cfg = StrategyConfig(refIndex=3, c1ThresholdPct=0.35, c4ThresholdPct=0.45, useCalendar=False)
    eng = OBREngine(cfg)
    seed_day = datetime(2026, 12, 23)
    day = datetime(2026, 12, 24)
    pc_f = float(pc)
    eng.process_bar(_bar(0, seed_day, 15, 15, pc_f, pc_f + 1.0, pc_f - 1.0, pc_f))
    bars = [
        _bar(1, day, 9, 15, pc_f, float(pc + c1_range), pc_f, pc_f),
        _bar(2, day, 9, 45, pc_f, pc_f + 10.0, pc_f - 10.0, pc_f),
        _bar(3, day, 10, 15, pc_f, pc_f + 20.0, pc_f - 10.0, pc_f),
        _bar(4, day, 10, 45, pc_f, float(pc + c4_range), pc_f, pc_f),
    ]
    for b in bars:
        eng.process_bar(b)
    assert eng.metaLabelPass is expected


@pytest.mark.parametrize(
    ("c4_pct", "expected"),
    [
        ("0.440000", False),
        ("0.449000", False),
        ("0.449999", False),
        ("0.450000", True),
        ("0.450001", True),
        ("0.451000", True),
        ("0.460000", True),
    ],
)
def test_phase3_exact_c4_boundary_matrix_engine_and_helper(c4_pct: str, expected: bool) -> None:
    pc = Decimal("1000000")
    c1_range = (pc * Decimal("0.500000")) / Decimal(100)
    c4_range = (pc * Decimal(c4_pct)) / Decimal(100)
    assert meets_range_threshold_pct(pc + c4_range, pc, pc, "0.45") is expected
    assert exact_range_pct(pc + c4_range, pc, pc) == Decimal(c4_pct)
    assert meets_range_threshold_pct(float(pc + c4_range), float(pc), float(pc), 0.45) is expected

    cfg = StrategyConfig(refIndex=3, c1ThresholdPct=0.35, c4ThresholdPct=0.45, useCalendar=False)
    eng = OBREngine(cfg)
    seed_day = datetime(2026, 12, 23)
    day = datetime(2026, 12, 24)
    pc_f = float(pc)
    eng.process_bar(_bar(0, seed_day, 15, 15, pc_f, pc_f + 1.0, pc_f - 1.0, pc_f))
    for b in (
        _bar(1, day, 9, 15, pc_f, float(pc + c1_range), pc_f, pc_f),
        _bar(2, day, 9, 45, pc_f, pc_f + 10.0, pc_f - 10.0, pc_f),
        _bar(3, day, 10, 15, pc_f, pc_f + 20.0, pc_f - 10.0, pc_f),
        _bar(4, day, 10, 45, pc_f, float(pc + c4_range), pc_f, pc_f),
    ):
        eng.process_bar(b)
    assert eng.metaLabelPass is expected


def test_phase3_confirmed_examples_ticks_invalid_inputs_and_replay_consistency() -> None:
    # Confirmed Example 1: float64 gave 0.3499999999999943% (< 0.35%)
    assert ((100.35 - 100.00) / 100.00) * 100.0 < 0.35
    assert meets_range_threshold_pct(100.35, 100.00, 100.00, 0.35) is True
    # Confirmed Example 2: float64 gave 0.44999999999999996% (< 0.45%)
    assert ((502.25 - 500.00) / 500.00) * 100.0 < 0.45
    assert meets_range_threshold_pct(502.25, 500.00, 500.00, 0.45) is True

    # Multiple price ranges & NSE 0.05 / 0.01 ticks verified against independent Decimal math
    cases = [
        (46.20, 46.20, 46.40, 0.35),
        (625.35, 623.15, 625.35, 0.35),
        (706.80, 703.60, 706.80, 0.45),
        (1000.00, 1000.00, 1003.50, 0.35),
        (1000.00, 1000.00, 1004.50, 0.45),
        (200.00, 199.30, 200.00, 0.35),
        (200.00, 199.10, 200.00, 0.45),
        (333.33, 333.33, 334.50, 0.35),
        (50.00, 50.00, 50.17, 0.35),
        (50.00, 50.00, 50.18, 0.35),
    ]
    for pc, lo, hi, thr in cases:
        indep = (Decimal(str(hi)) - Decimal(str(lo))) * Decimal(100) >= Decimal(str(pc)) * Decimal(
            str(thr)
        )
        assert meets_range_threshold_pct(hi, lo, pc, thr) is indep

    # Invalid / missing / non-finite / negative inputs fail closed
    assert meets_range_threshold_pct(None, 100.0, 100.0, 0.35) is False
    assert meets_range_threshold_pct(101.0, None, 100.0, 0.35) is False
    assert meets_range_threshold_pct(101.0, 100.0, None, 0.35) is False
    assert meets_range_threshold_pct(101.0, 100.0, 100.0, None) is False
    assert meets_range_threshold_pct(float("nan"), 100.0, 100.0, 0.35) is False
    assert meets_range_threshold_pct(float("inf"), 100.0, 100.0, 0.35) is False
    assert meets_range_threshold_pct(101.0, 100.0, 0.0, 0.35) is False
    assert meets_range_threshold_pct(101.0, 100.0, -100.0, 0.35) is False
    assert meets_range_threshold_pct(99.0, 100.0, 100.0, 0.35) is False
    assert meets_range_threshold_pct(101.0, 100.0, 100.0, -0.1) is False
    assert meets_range_threshold_pct(True, 100.0, 100.0, 0.35) is False

    # Identical decision across normal run, fresh replay, and Strategy Lab recalculation
    day = datetime(2026, 12, 24)
    seed_day = datetime(2026, 12, 23)
    seq = [
        _bar(0, seed_day, 15, 15, 100.0, 100.5, 99.5, 100.0),
        _bar(1, day, 9, 15, 100.0, 100.35, 100.00, 100.20),
        _bar(2, day, 9, 45, 100.20, 100.50, 99.90, 100.10),
        _bar(3, day, 10, 15, 100.10, 100.80, 99.80, 100.00),
        _bar(4, day, 10, 45, 100.00, 100.45, 100.00, 100.10),
    ]
    cfg = StrategyConfig(refIndex=3, c1ThresholdPct=0.35, c4ThresholdPct=0.45, useCalendar=False)
    e1 = OBREngine(cfg)
    e2 = OBREngine(cfg)
    e1.run(seq)
    for b in seq:
        e2.process_bar(b)
    assert e1.metaLabelPass is True and e2.metaLabelPass is True
    assert e1.refHigh == e2.refHigh and e1.refLow == e2.refLow

    # User-configured higher threshold is respected (never overridden by 0.35/0.45)
    e_hi = OBREngine(
        StrategyConfig(refIndex=3, c1ThresholdPct=0.351, c4ThresholdPct=0.45, useCalendar=False)
    )
    e_hi.run(seq)
    assert e_hi.metaLabelPass is False
