"""Regression tests: OBR C1C4 must preserve VAYREN OS v5.3.0 exactly.

Reference: attached ``vayren (2).py`` (VAYREN OS v5.3.0).
Covers the snapshot/day-reset bug (C1 capture), SELL-only execution,
break-candle-armed pending SLM fill on a subsequent bar (no same-bar fill),
MetaLabel PASS/FAIL gating (failsafe on missing data), ref_high
invalidation, and original constants.
"""

from __future__ import annotations

from datetime import date
from typing import cast

import pytest

from market import Bar
from strategy.language.compiler import compile_strategy
from strategy.models.parameters import StrategyParameters
from strategy.models.plot_event import MarkerType
from strategy.models.state import StrategyState
from strategy.obr_c1c4_engine import Bar as EngineBar
from strategy.obr_c1c4_engine import OBREngine
from strategy.obr_c1c4_engine import Strategy as ObrC1C4Strategy
from strategy.obr_c1c4_engine import StrategyConfig as EngineConfig
from strategy.obr_source import OBR_C1C4_SOURCE
from strategy.registry import OBR_C1C4_SPECS, OBR_C1C4_SYMBOLS
from strategy.runtime import BarView


def _params() -> StrategyParameters:
    return StrategyParameters({s.key: s.default for s in OBR_C1C4_SPECS})


def _logic():
    return compile_strategy(OBR_C1C4_SOURCE).create_logic(_params(), owner_id="test")


def _bar(ts: str, o: float, h: float, lo: float, c: float) -> Bar:
    return Bar(
        symbol="NSE:TEST",
        open=o,
        high=h,
        low=lo,
        close=c,
        volume=1000,
        timestamp=ts,
        bar_size="30m",
    )


def _feed(logic, bars: list[Bar]):
    window: list[Bar] = []
    signals = []
    for b in bars:
        window.append(b)
        view = BarView(
            bars=tuple(window),
            index=len(window) - 1,
            params=_params(),
            state=StrategyState(),
        )
        sig = logic.on_bar(view)
        if sig is not None:
            signals.append((b.timestamp, sig))
    return signals


def _day_bars(c1_high=101.0, c1_low=99.0, break_low=98.5, break_high=100.6):
    return [
        _bar("2026-11-20 15:15:00", 100.0, 100.5, 99.5, 100.0),
        _bar("2026-11-23 09:15:00", 100.0, c1_high, c1_low, 100.0),
        _bar("2026-11-23 09:45:00", 100.0, 100.5, 99.5, 100.0),
        _bar("2026-11-23 10:15:00", 100.0, 100.8, 99.2, 100.0),
        _bar(
            "2026-11-23 10:45:00",
            100.0,
            break_high,
            break_low,
            min(max(99.0, break_low), break_high),
        ),
        _bar("2026-11-23 11:15:00", 99.0, 100.0, 98.0, 99.5),
    ]


def test_original_constants_preserved():
    cfg = compile_strategy(OBR_C1C4_SOURCE).strategy_class(_params()).cfg
    assert cfg.refIndex == 3
    assert cfg.c1ThresholdPct == pytest.approx(0.35)
    assert cfg.c4ThresholdPct == pytest.approx(0.45)
    assert cfg.exitHour == 15 and cfg.exitMinute == 15
    assert cfg.entryMode == "SELL"
    assert OBR_C1C4_SYMBOLS[0] == "NSE:KAYNES"
    assert len(OBR_C1C4_SYMBOLS) == 22


def test_c1_captured_even_when_day_preseeded_by_snapshot():
    """The old snapshot path pre-seeded prev_date_key before the first
    candle, skipping C1 capture and forcing MetaLabel FAIL all day."""
    logic = _logic()
    eng = cast(ObrC1C4Strategy, logic).engine
    eng.prev_date_key = date(2026, 11, 23)
    eng.candleCount = 0
    eng.c1High = None
    eng.c1Low = None
    bars = _day_bars()
    signals = _feed(logic, bars)
    assert eng.c1High == pytest.approx(101.0)
    assert eng.c1Low == pytest.approx(99.0)
    assert eng.metaLabelPass is True
    # Pending SLM armed on the 10:45 break candle fills on the NEXT bar.
    assert any(ts.startswith("2026-11-23 11:15") for ts, _ in signals)


def test_break_candle_arms_pending_sell_without_same_bar_entry():
    """(1) Break candle only arms the pending SLM SELL - no fill on itself."""
    logic = _logic()
    eng = cast(ObrC1C4Strategy, logic).engine
    signals = _feed(logic, _day_bars()[:-1])  # through the 10:45 break candle
    assert eng.ccSellSet is True
    assert eng.ccSellLow == pytest.approx(98.5)  # break candle low = SLM trigger
    assert eng.ccSellBar == 4
    assert eng.firstBreakDone is True
    assert eng.ccInvalidated is False
    assert eng.isIdle()
    assert eng.entryEventNow is False
    assert not any(ts.startswith("2026-11-23") for ts, _ in signals)


def test_subsequent_bar_hitting_cc_sell_low_fills_short_at_trigger():
    """(2) A later bar with low <= ccSellLow fills SHORT at the trigger."""
    logic = _logic()
    signals = _feed(logic, _day_bars())
    eng = cast(ObrC1C4Strategy, logic).engine
    today = [(ts, s) for ts, s in signals if ts.startswith("2026-11-23")]
    assert len(today) == 1
    ts, sig = today[0]
    assert ts == "2026-11-23 11:15:00"  # subsequent bar, NOT the break candle
    assert str(sig.kind).endswith("SELL")
    assert sig.price == pytest.approx(98.5)  # ccSellLow via _sell_entry_price
    assert sig.stop_loss == pytest.approx(100.8)  # reference high
    assert eng.isShort()
    assert eng.entryPrice == pytest.approx(98.5)
    assert eng.slPrice == pytest.approx(100.8)


def test_post_break_ref_high_touch_before_fill_cancels_pending_sell():
    """(3) high >= refHigh is checked BEFORE the fill: a bar hitting BOTH
    refHigh (exactly) and ccSellLow cancels the pending SELL, no entry."""
    logic = _logic()
    eng = cast(ObrC1C4Strategy, logic).engine
    bars = _day_bars()
    bars[-1] = _bar("2026-11-23 11:15:00", 99.0, 100.8, 98.0, 99.5)  # both touches
    signals = _feed(logic, bars)
    assert not any(ts.startswith("2026-11-23") for ts, _ in signals)
    assert eng.ccSellSet is False
    assert eng.ccInvalidated is True
    assert eng.dayDone is True
    assert eng.isIdle()
    assert eng.entryEventNow is False


def test_metalabel_fail_blocks_signal():
    logic = _logic()
    signals = _feed(logic, _day_bars(c1_high=100.1, c1_low=99.9))
    assert cast(ObrC1C4Strategy, logic).engine.metaLabelPass is False
    assert not any(ts.startswith("2026-11-23") for ts, _ in signals)


def test_missing_prev_day_close_fails_metalabel_and_blocks_entry():
    """(4a) No previous-day bar -> prevDayClose missing -> FAILSAFE False."""
    logic = _logic()
    eng = cast(ObrC1C4Strategy, logic).engine
    signals = _feed(logic, _day_bars()[1:])  # drop the prev-day bar
    assert eng.prevDayClose is None
    assert eng.metaLabelPass is False
    assert eng.isIdle()
    assert not any(ts.startswith("2026-11-23") for ts, _ in signals)


def test_missing_c1_or_c4_fails_metalabel_and_blocks_entry():
    """(4b) C4 not yet computed stays False; missing C1 at C4 -> FAILSAFE."""
    eng = OBREngine(EngineConfig())
    day = date(2026, 11, 23)
    bars = [
        EngineBar(0, "2026-11-20 15:15:00", 100.0, 100.5, 99.5, 100.0, 1000.0, date(2026, 11, 20)),
        EngineBar(1, "2026-11-23 09:15:00", 100.0, 101.0, 99.0, 100.0, 1000.0, day),  # C1
        EngineBar(2, "2026-11-23 09:45:00", 100.0, 100.5, 99.5, 100.0, 1000.0, day),
        EngineBar(3, "2026-11-23 10:15:00", 100.0, 100.8, 99.2, 100.0, 1000.0, day),  # REF
    ]
    for b in bars:
        eng.process_bar(b)
    # C4 (candleCount==3) not computed yet -> must NOT approve.
    assert eng.metaLabelPass is False
    # Simulate C1 data lost before the C4 bar (incomplete feed).
    eng.c1High = None
    eng.c1Low = None
    eng.process_bar(
        EngineBar(4, "2026-11-23 10:45:00", 100.0, 100.6, 98.5, 99.0, 1000.0, day)
    )  # C4 + break candle (arms pending)
    assert eng.metaLabelPass is False
    assert eng.ccSellSet is True
    eng.process_bar(
        EngineBar(5, "2026-11-23 11:15:00", 99.0, 100.0, 98.0, 99.5, 1000.0, day)
    )  # low <= ccSellLow, but MetaLabel FAIL blocks the fill
    assert eng.metaLabelPass is False
    assert eng.isIdle()
    assert eng.entryEventNow is False


def test_up_touch_blocks_day_no_long_entry():
    logic = _logic()
    signals = _feed(logic, _day_bars(break_low=99.5, break_high=101.5))
    assert not any(ts.startswith("2026-11-23") for ts, _ in signals)
    assert cast(ObrC1C4Strategy, logic).engine.dayDone is True
    assert all(not str(s.kind).endswith("BUY") for _, s in signals)


def test_ref_high_after_entry_triggers_sl_exit_not_new_entry():
    """Once the short is open, a ref_high re-touch is the SL exit (original
    StopManagementEngine SL=ref_high), never a second entry signal."""
    logic = _logic()
    bars = _day_bars()
    bars.append(_bar("2026-11-23 11:45:00", 99.5, 100.9, 99.0, 100.0))
    signals = _feed(logic, bars)
    eng = cast(ObrC1C4Strategy, logic).engine
    assert eng.dayDone is True
    assert len(eng.trades) >= 1  # SL exit recorded by the engine
    # exactly one SELL entry (the pending fill bar); no re-entry
    assert (
        sum(1 for ts, s in signals if ts.startswith("2026-11-23") and str(s.kind).endswith("SELL"))
        == 1
    )


def test_obr_adapter_skips_base_history_bookkeeping_in_lab_runs():
    """OBR logic uses its own engine state; base deques/timestamps stay empty
    in Lab runs (plot disabled) instead of churning per bar."""
    logic = _logic()
    _feed(logic, _day_bars())
    strat = cast(ObrC1C4Strategy, logic)
    assert strat.maintain_history is False
    assert len(strat.closes) == 0
    assert len(strat.highs) == 0
    assert strat._bar_timestamps == {}


def _logic_plot() -> ObrC1C4Strategy:
    logic = cast(ObrC1C4Strategy, _logic())
    logic.set_plot_enabled(True)
    return logic


def test_sl_hit_day_emits_only_pink_sl_marker_no_invalidation():
    """A completed trade day never gains an invalidation marker afterwards.

    Timeline: SELL SLM fills 11:15 -> SL hit at REF HIGH 11:45 -> a later bar
    touches REF HIGH again. The pending SLM is gone (cleared on fill) and the
    day is done, so exactly one CIRCLE_X exit_sl marker is emitted and no
    invalidation marker (engine state + visual defense).
    """
    logic = _logic_plot()
    eng = cast(ObrC1C4Strategy, logic).engine
    bars = _day_bars()
    bars.append(_bar("2026-11-23 11:45:00", 99.5, 100.9, 99.0, 100.0))  # SL hit
    bars.append(_bar("2026-11-23 12:15:00", 100.0, 101.0, 99.5, 100.5))  # re-touch
    _feed(logic, bars)
    events = logic.get_plot_events()
    semantics = [e.semantic_style for e in events]
    assert semantics.count("exit_sl") == 1
    assert "invalidation" not in semantics
    sl = next(e for e in events if e.semantic_style == "exit_sl")
    assert sl.marker_type == MarkerType.CIRCLE_X
    assert sl.price == pytest.approx(100.8)  # exact REF HIGH, the real SL
    # The SLM is no longer pending and the day never re-invalidates.
    assert eng.ccSellSet is False
    assert eng.ccInvalidated is False


def test_genuine_no_trade_invalidation_day_still_emits_single_yellow_marker():
    """No break, REF HIGH touched (like 15 Dec): one invalidation marker."""
    logic = _logic_plot()
    bars = _day_bars(break_low=99.5, break_high=101.5)  # touches REF HIGH
    _feed(logic, bars)
    events = logic.get_plot_events()
    invalidation = [e for e in events if e.semantic_style == "invalidation"]
    assert len(invalidation) == 1
    assert invalidation[0].marker_type == MarkerType.CIRCLE_X
    assert invalidation[0].price == pytest.approx(100.8)  # REF HIGH
    assert not any(e.semantic_style == "exit_sl" for e in events)
