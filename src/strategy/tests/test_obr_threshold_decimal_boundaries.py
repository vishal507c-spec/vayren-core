"""OBR C1C4 decimal threshold boundary, parameter round-trip, and zero-vs-default comparison."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from strategy.models.parameters import StrategyParameters
from strategy.obr_c1c4_engine import (
    Bar as EngineBar,
)
from strategy.obr_c1c4_engine import (
    OBREngine,
    Strategy,
    StrategyConfig,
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
        (0.351, 0.450, False),  # IEEE-754: (4.5 / 1000.0) * 100.0 == 0.44999999999999996 < 0.45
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
