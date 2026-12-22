"""Focused tests for universal read-only MARKET strategy plotting architecture."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from market import Bar
from strategy.manifest import (
    SUPPORTED_PLOT_CAPABILITIES,
    ManifestValidationError,
    StrategyManifest,
    build_strategy_manifest,
)
from strategy.market_runtime import (
    FORBIDDEN_MARKET_ORDER_APIS,
    NO_EVENTS,
    PLOT_ERROR,
    PLOTS_RENDERED,
    STRATEGY_ERROR,
    STRATEGY_NOT_SELECTED,
    TIMEFRAME_UNSUPPORTED,
    WARMING_UP,
    ZERO_EVENT_MESSAGE,
    MarketStrategyRuntime,
    _strategy_performance,
)
from strategy.models.definition import StrategyDefinition
from strategy.models.parameters import StrategyParameters
from strategy.models.plot_event import (
    PLOT_EVENT_SCHEMA_VERSION,
    MarkerType,
    PlotEvent,
    PlotType,
    PlotValidationError,
    make_event_id,
)
from strategy.plot_bus import PlotCompiler, PlotEventBus
from strategy.registry import StrategyRegistry, get_strategy_registry, reset_strategy_registry
from strategy.runtime import StrategyRuntime
from strategy.strategies.base import PythonStrategy

DUMMY_STRATEGY_SOURCE = """
from strategy.models.plot_event import MarkerType
from strategy.strategies.base import PythonStrategy


class DummyStrategy(PythonStrategy):
    MARKET_TIMEFRAMES = ("30m", "15m")
    PLOT_CAPABILITIES = ("MARKER", "RAY", "LINE", "TEXT")
    DETERMINISTIC = True

    def warmup(self):
        return 0

    def on_bar_logic(self, view):
        if view.index == 2:
            bar = view.bar
            self.plot_marker(
                view.index,
                float(bar.high),
                MarkerType.UP_ARROW,
                plot_id="dummy_marker",
                text="DM",
                semantic_style="entry_buy",
            )
            self.plot_ray(
                view.index,
                float(bar.low),
                plot_id="dummy_ray",
                extend_bars=4,
                semantic_style="reference_low",
                label="DRAY",
            )
            self.plot_line(
                0,
                float(view.bars[0].close),
                view.index,
                float(bar.close),
                plot_id="dummy_line",
                semantic_style="line",
                label="DLINE",
            )
            self.plot_text(
                view.index,
                float(bar.close),
                "DUMMY TXT",
                plot_id="dummy_text",
                semantic_style="text",
            )
        return None
"""

SILENT_STRATEGY_SOURCE = """
from strategy.strategies.base import PythonStrategy


class SilentStrategy(PythonStrategy):
    MARKET_TIMEFRAMES = ("30m",)
    PLOT_CAPABILITIES = ("MARKER",)

    def warmup(self):
        return 0

    def on_bar_logic(self, view):
        return None
"""

RAISING_STRATEGY_SOURCE = """
from strategy.strategies.base import PythonStrategy


class RaisingStrategy(PythonStrategy):
    MARKET_TIMEFRAMES = ("30m",)
    PLOT_CAPABILITIES = ("MARKER",)

    def warmup(self):
        return 0

    def on_bar_logic(self, view):
        if view.index == 1:
            raise RuntimeError("boom inside bar logic")
        return None
"""

LEAKY_STRATEGY_SOURCE = """
from strategy.strategies.base import PythonStrategy


class LeakyStrategy(PythonStrategy):
    MARKET_TIMEFRAMES = ("30m",)
    PLOT_CAPABILITIES = ("MARKER",)

    def warmup(self):
        return 0

    def on_bar_logic(self, view):
        if view.index == 0:
            # Must raise IndexError because future bars are masked by BarView
            _ = view[1]
        return None
"""

WARMUP_STRATEGY_SOURCE = """
from strategy.models.plot_event import MarkerType
from strategy.strategies.base import PythonStrategy


class WarmupStrategy(PythonStrategy):
    MARKET_TIMEFRAMES = ("30m",)
    PLOT_CAPABILITIES = ("MARKER",)
    REQUIRED_WARMUP_BARS = 5

    def warmup(self):
        return 5

    def on_bar_logic(self, view):
        self.plot_marker(
            view.index,
            float(view.bar.close),
            MarkerType.DOT,
            plot_id=f"w_{view.index}",
        )
        return None
"""

# Text encodes the number of `on_bar_logic` calls at the time the bar was
# processed. Replaying history therefore REWRITES earlier texts; a true
# incremental append leaves every prefix text byte-identical.
COUNTING_STRATEGY_SOURCE = """
from strategy.models.plot_event import MarkerType
from strategy.strategies.base import PythonStrategy


class CountingStrategy(PythonStrategy):
    MARKET_TIMEFRAMES = ("30m",)
    PLOT_CAPABILITIES = ("MARKER",)
    bars_seen = 0

    def warmup(self):
        return 0

    def on_bar_logic(self, view):
        type(self).bars_seen += 1
        self.plot_marker(
            view.index,
            float(view.bar.close),
            MarkerType.DOT,
            plot_id=f"c_{view.index}",
            text=f"{view.index}:{type(self).bars_seen}",
        )
        return None
"""


def _make_30m_bars(
    symbol: str = "TEXRAIL",
    days: int = 2,
    timeframe: str = "30m",
) -> tuple[Bar, ...]:
    """Create valid deterministic 30m session bars with an OBR C1C4 setup on day 0."""
    bars: list[Bar] = []
    start_day = datetime(2026, 1, 5, 9, 15)
    for day_idx in range(days):
        day_base = start_day + timedelta(days=day_idx)
        for slot in range(12):  # 09:15 .. 14:45 -> 12 bars per day
            ts = (day_base + timedelta(minutes=30 * slot)).strftime("%Y-%m-%d %H:%M:%S")
            if day_idx == 0:
                if slot == 2:  # refIndex=3 candle (10:15)
                    o, h, low, c = 104.0, 106.0, 100.0, 102.0
                elif slot == 3:  # break low candle -> triggers SELL SLM
                    o, h, low, c = 101.5, 102.5, 99.0, 99.5
                elif slot == 4:
                    o, h, low, c = 99.5, 101.0, 98.0, 98.5
                else:
                    o, h, low, c = 102.0, 103.5, 101.0, 102.5
            else:
                # Day 1 hits refHigh quickly after ref candle -> invalidation + NO TRADE
                if slot == 2:
                    o, h, low, c = 100.0, 101.0, 99.0, 100.0
                elif slot == 3:
                    o, h, low, c = 100.5, 103.0, 100.0, 102.5
                else:
                    o, h, low, c = 100.0, 100.8, 99.2, 100.2
            bars.append(
                Bar(
                    symbol=symbol,
                    open=o,
                    high=h,
                    low=low,
                    close=c,
                    volume=10_000 + slot * 500,
                    timestamp=ts,
                    bar_size=timeframe,
                    source="sqlite",
                )
            )
    return tuple(bars)


def test_1_strategy_registry_discovery() -> None:
    reset_strategy_registry()
    reg = get_strategy_registry()
    manifests = reg.market_manifests()
    ids = [m.strategy_id for m in manifests]
    assert "obr-c1c4" in ids
    obr_manifest = reg.get_manifest("OBR C1C4")
    assert obr_manifest.display_name == "OBR C1C4"
    assert obr_manifest.market_visualization_supported is True
    assert "RAY" in obr_manifest.plot_capabilities
    assert "MARKER" in obr_manifest.plot_capabilities
    reset_strategy_registry()


def test_2_manifest_validation_and_live_preservation() -> None:
    reset_strategy_registry()
    reg = get_strategy_registry()
    defn = reg.get("obr-c1c4")
    # Preserve StrategyDefinition.supported_timeframes == () for LIVE compatibility!
    assert defn.supported_timeframes == ()
    manifest = reg.get_manifest("obr-c1c4")
    assert manifest.supported_timeframes == ("30m",)
    assert manifest.live_execution_supported is True
    assert manifest.supports_timeframe("30m") is True
    assert manifest.supports_timeframe("15m") is False

    with pytest.raises(ManifestValidationError):
        StrategyManifest(
            strategy_id="",
            display_name="Bad",
            strategy_version="1.0",
            plot_capabilities=("MARKER",),
        )
    with pytest.raises(ManifestValidationError):
        StrategyManifest(
            strategy_id="bad-cap",
            display_name="Bad",
            strategy_version="1.0",
            plot_capabilities=("NOT_A_CAP",),  # type: ignore[arg-type]
        )
    with pytest.raises(ManifestValidationError):
        StrategyManifest(
            strategy_id="bad-warmup",
            display_name="Bad",
            strategy_version="1.0",
            required_warmup_bars=-1,
        )
    with pytest.raises(ManifestValidationError):
        StrategyManifest(
            strategy_id="viz-no-cap",
            display_name="VizNoCap",
            strategy_version="1.0",
            plot_capabilities=(),
            market_visualization_supported=True,
        )

    class NoViz(PythonStrategy):
        MARKET_VISUALIZATION_SUPPORTED = False

        def on_bar_logic(self, view):
            _ = view
            return None

    m_noviz = build_strategy_manifest(
        StrategyDefinition(
            id="noviz",
            name="NoViz",
            version="1.0",
            kind="k",
            params=StrategyParameters({}),
        ),
        NoViz,
    )
    assert m_noviz.market_visualization_supported is False
    reset_strategy_registry()


def test_3_plotevent_schema_and_all_kinds() -> None:
    evt = PlotEvent(
        event_id="obr-c1c4:2:ref_high:deadbeef",
        run_id="run_01",
        strategy_id="obr-c1c4",
        strategy_version="1.0",
        instance_id="obr-c1c4:TEXRAIL:30m",
        source_strategy="OBR C1C4",
        plot_id="ref_high",
        plot_type=PlotType.RAY,
        symbol="TEXRAIL",
        timeframe="30m",
        timestamp="2026-01-05 10:15:00",
        bar_index=2,
        start_bar=2,
        price=106.0,
        start_price=106.0,
        label="REF H",
        semantic_style="reference_high",
        visibility=True,
        source="market_runtime",
        sequence_number=1,
    )
    assert evt.schema_version == PLOT_EVENT_SCHEMA_VERSION
    assert evt.event_kind == "RAY"
    assert evt.price2 is None

    rebuilt = PlotEvent.from_dict(evt.to_dict())
    assert rebuilt == evt

    zone_evt = PlotEvent(
        event_id="z:1",
        source_strategy="S",
        plot_id="z",
        plot_type=PlotType.ZONE,
        start_bar=1,
        end_bar=3,
        start_price=99.0,
        end_price=105.0,
    )
    assert zone_evt.event_kind == "ZONE"
    assert zone_evt.price2 == 105.0

    text_evt = PlotEvent(
        event_id="t:1",
        source_strategy="S",
        plot_id="t",
        plot_type=PlotType.TEXT,
        bar_index=1,
        price=101.0,
        text="NOTE",
    )
    assert text_evt.event_kind == "TEXT"

    sig_evt = PlotEvent(
        event_id="sig:1",
        source_strategy="S",
        plot_id="sig",
        plot_type=PlotType.SIGNAL,
        bar_index=1,
        price=101.0,
        marker_type=MarkerType.UP_ARROW,
    )
    assert sig_evt.event_kind == "SIGNAL"

    with pytest.raises(PlotValidationError):
        PlotEvent(
            event_id="bad:kind",
            source_strategy="S",
            plot_id="k",
            plot_type=PlotType.TEXT,
            bar_index=1,
            price=float("nan"),
            text="X",
        )
    with pytest.raises(PlotValidationError):
        PlotEvent(
            event_id="bad:event_kind",
            source_strategy="S",
            plot_id="k",
            plot_type=PlotType.MARKER,
            event_kind="INVALID",
            bar_index=1,
            price=100.0,
            marker_type=MarkerType.DOT,
        )


def test_4_and_5_stable_event_ids_and_deduplication() -> None:
    id1 = make_event_id("OBR C1C4", "TEXRAIL", "30m", 2, "ref_high")
    id2 = make_event_id("OBR C1C4", "TEXRAIL", "30m", 2, "ref_high")
    assert id1 == id2
    assert id1 != make_event_id("OBR C1C4", "TEXRAIL", "15m", 2, "ref_high")

    bus = PlotEventBus()
    e1 = PlotEvent(
        event_id=id1,
        source_strategy="OBR C1C4",
        plot_id="ref_high",
        plot_type=PlotType.RAY,
        symbol="TEXRAIL",
        timeframe="30m",
        timestamp="2026-01-05 10:15:00",
        start_bar=2,
        start_price=106.0,
    )
    dup = PlotEvent.from_dict(e1.to_dict())
    collected = bus.collect([e1, dup], symbol="TEXRAIL", timeframe="30m")
    assert len(collected) == 1
    assert bus.duplicates_removed == 1

    updated = e1.with_update(start_price=107.0)
    assert bus.update(updated, expected_symbol="TEXRAIL", expected_timeframe="30m") is True
    assert len(bus.events()) == 1
    assert bus.events()[0].price == 107.0
    assert bus.remove(id1) is True
    assert bus.events() == ()


def test_6_7_8_context_changes_clear_old_plots() -> None:
    bus = PlotEventBus()
    evt = PlotEvent(
        event_id="OBR C1C4:0:m:1",
        source_strategy="OBR C1C4",
        plot_id="m",
        plot_type=PlotType.MARKER,
        marker_type=MarkerType.DOT,
        symbol="TEXRAIL",
        timeframe="30m",
        timestamp="2026-01-05 09:15:00",
        bar_index=0,
        price=102.0,
    )
    bus.collect([evt], symbol="TEXRAIL", timeframe="30m", strategy_id="obr-c1c4")
    assert len(bus.events()) == 1

    # Symbol change clears old plots
    assert bus.set_context(symbol="INFY") is True
    assert bus.events() == ()

    bus.collect([evt], symbol="TEXRAIL", timeframe="30m", strategy_id="obr-c1c4")
    assert bus.set_context(timeframe="15m") is True
    assert bus.events() == ()

    bus.collect([evt], symbol="TEXRAIL", timeframe="30m", strategy_id="obr-c1c4")
    assert bus.set_context(strategy_id="other") is True
    assert bus.events() == ()

    bus.collect([evt], symbol="TEXRAIL", timeframe="30m", strategy_id="obr-c1c4")
    assert bus.set_context(date_range=("2026-01-06 09:15:00", "2026-01-06 15:15:00")) is True
    assert bus.events() == ()


def test_9_timestamp_alignment_and_incomplete_bar_handling() -> None:
    bars = _make_30m_bars(days=1)
    bus = PlotEventBus()
    bad_ts = PlotEvent(
        event_id="S:0:m:badts",
        source_strategy="S",
        plot_id="m",
        plot_type=PlotType.MARKER,
        marker_type=MarkerType.DOT,
        symbol="TEXRAIL",
        timeframe="30m",
        timestamp="2026-01-05 11:15:00",  # mismatches bar 0
        bar_index=0,
        price=102.0,
    )
    with pytest.raises(PlotValidationError):
        bus.add(
            bad_ts,
            expected_symbol="TEXRAIL",
            expected_timeframe="30m",
            bar_timestamps=[b.timestamp for b in bars],
        )

    reg = StrategyRegistry()
    reg.create_or_update("DummyStrategy", DUMMY_STRATEGY_SOURCE, timeframe="30m")
    rt = MarketStrategyRuntime(registry=reg)

    # Incomplete trailing bar must be ignored by default
    incomplete = Bar(
        symbol="TEXRAIL",
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=100,
        timestamp="2026-01-05 15:45:00",
        bar_size="30m",
        source="incomplete",
    )
    res = rt.run("dummy-strategy", "TEXRAIL", "30m", (*bars, incomplete))
    assert res.status == PLOTS_RENDERED
    assert res.data_status == f"READY ({len(bars)} bars)"

    # Out-of-order bars must fail closed cleanly with PLOT_ERROR
    unsorted = (bars[2], bars[0], bars[1])
    bad_order = rt.run("dummy-strategy", "TEXRAIL", "30m", unsorted)
    assert bad_order.status == PLOT_ERROR


def test_10_no_future_data_leakage_and_timeframe_enforcement() -> None:
    bars = _make_30m_bars(days=1)
    reg = StrategyRegistry()
    reg.create_or_update("LeakyStrategy", LEAKY_STRATEGY_SOURCE, timeframe="30m")
    rt = MarketStrategyRuntime(registry=reg)
    res = rt.run("leaky-strategy", "TEXRAIL", "30m", bars)
    assert res.status == STRATEGY_ERROR
    assert "lookahead is forbidden" in res.last_error

    # Truncated tail must produce identical events for earlier bars
    reg2 = StrategyRegistry()
    reg2.create_or_update("DummyStrategy", DUMMY_STRATEGY_SOURCE, timeframe="30m")
    rt2 = MarketStrategyRuntime(registry=reg2)
    full_res = rt2.run("dummy-strategy", "TEXRAIL", "30m", bars)
    prefix_res = rt2.run("dummy-strategy", "TEXRAIL", "30m", bars[:5])
    assert [e.event_id for e in full_res.events] == [e.event_id for e in prefix_res.events]

    # Unsupported timeframe never mixes 15m data into 30m OBR C1C4
    reset_strategy_registry()
    obr_rt = MarketStrategyRuntime(registry=get_strategy_registry())
    bars_15m = _make_30m_bars(days=1, timeframe="15m")
    tf_res = obr_rt.run("obr-c1c4", "TEXRAIL", "15m", bars_15m)
    assert tf_res.status == TIMEFRAME_UNSUPPORTED
    assert tf_res.events_generated == 0
    reset_strategy_registry()


def test_11_obr_produces_plotevents_preserving_trading_signals() -> None:
    reset_strategy_registry()
    reg = get_strategy_registry()
    # Prev-day bar supplies prevDayClose (MetaLabel failsafe needs it).
    prev_bar = Bar(
        symbol="TEXRAIL",
        open=100.0,
        high=100.5,
        low=99.5,
        close=100.0,
        volume=10_000,
        timestamp="2026-01-02 15:15:00",
        bar_size="30m",
        source="sqlite",
    )
    bars = (prev_bar, *_make_30m_bars(days=2, timeframe="30m"))

    # Compare standard StrategyRuntime signals against MarketStrategyRuntime plots
    defn = reg.get("obr-c1c4")
    lab_logic = reg.create_logic("obr-c1c4", plot_enabled=False)
    lab_signals = StrategyRuntime(lab_logic, defn.params).run(bars)
    assert len(lab_signals) >= 1

    rt = MarketStrategyRuntime(registry=reg)
    res = rt.run("obr-c1c4", "TEXRAIL", "30m", bars)
    assert res.status == PLOTS_RENDERED
    assert res.events_generated > 0
    plot_ids = {e.plot_id for e in res.events}
    assert "ref_high" in plot_ids
    assert "ref_low" in plot_ids
    assert any(pid.startswith("sell_") for pid in plot_ids)
    assert any(pid.startswith("invalidated_") or pid.startswith("no_trade_") for pid in plot_ids)
    assert res.compiled.strategy_rays
    assert res.compiled.strategy_markers
    assert all(e.schema_version == PLOT_EVENT_SCHEMA_VERSION for e in res.events)
    assert all(e.strategy_id == "obr-c1c4" for e in res.events)

    # Re-running identically produces the exact same run_id and event IDs
    res2 = rt.run("obr-c1c4", "TEXRAIL", "30m", bars)
    assert res2.run_record is not None and res.run_record is not None
    assert res2.run_record.run_id == res.run_record.run_id
    assert [e.event_id for e in res2.events] == [e.event_id for e in res.events]
    reset_strategy_registry()


def test_no_trade_marker_carries_pill_label_and_invalidation_does_not() -> None:
    """NO TRADE carries semantic_style=no_trade; invalidation stays bare.

    The shared MARKET chart renders the no_trade semantic (legacy key:
    kind CIRCLE_X + text "NO TRADE") as its uniform glyph-only golden
    circled-cross, so the OBR no-trade event must keep that exact text
    while the invalidation marker remains glyph-only at its own bar.
    """

    def _bar(ts: str, o: float, h: float, low: float, c: float) -> Bar:
        return Bar(
            symbol="TEXRAIL",
            open=o,
            high=h,
            low=low,
            close=c,
            volume=10_000,
            timestamp=ts,
            bar_size="30m",
            source="sqlite",
        )

    reset_strategy_registry()
    bars: list[Bar] = [_bar("2026-01-02 15:15:00", 100.0, 100.5, 99.5, 100.0)]
    # Flat day (nothing breaks the 10:15 ref range): idle at the 15:15
    # exit bar -> NO TRADE.
    day0 = datetime(2026, 1, 5, 9, 15)
    for slot in range(13):
        ts = (day0 + timedelta(minutes=30 * slot)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append(_bar(ts, 100.0, 101.0, 99.0, 100.0))
    # Next day breaks above refHigh -> invalidation, day blocked.
    day1 = datetime(2026, 1, 6, 9, 15)
    for slot in range(13):
        ts = (day1 + timedelta(minutes=30 * slot)).strftime("%Y-%m-%d %H:%M:%S")
        if slot == 3:
            bars.append(_bar(ts, 100.5, 103.0, 100.0, 102.5))
        else:
            bars.append(_bar(ts, 100.0, 101.0, 99.0, 100.0))

    rt = MarketStrategyRuntime(registry=get_strategy_registry())
    res = rt.run("obr-c1c4", "TEXRAIL", "30m", tuple(bars))
    assert res.status == PLOTS_RENDERED
    markers = res.compiled.strategy_markers
    no_trade = [m for m in markers if m["semantic_style"] == "no_trade"]
    assert no_trade, "flat day must emit a no_trade marker"
    assert all(m["kind"] == "CIRCLE_X" for m in no_trade)
    assert all(m["text"] == "NO TRADE" for m in no_trade)
    invalidated = [m for m in markers if m["semantic_style"] == "invalidation"]
    assert invalidated, "refHigh break day must emit an invalidation marker"
    assert all(m["kind"] == "CIRCLE_X" and m["text"] == "" for m in invalidated)
    reset_strategy_registry()


def test_13_dummy_strategy_pipeline_and_capabilities() -> None:
    bars = _make_30m_bars(days=1)
    reg = StrategyRegistry()
    reg.create_or_update("DummyStrategy", DUMMY_STRATEGY_SOURCE, timeframe="30m")
    rt = MarketStrategyRuntime(registry=reg)
    res = rt.run("dummy-strategy", "TEXRAIL", "30m", bars)
    assert res.status == PLOTS_RENDERED
    kinds = {e.event_kind for e in res.events}
    assert kinds == {"MARKER", "RAY", "LINE", "TEXT"}
    assert len(res.compiled.strategy_markers) == 1
    assert len(res.compiled.strategy_rays) == 1
    assert len(res.compiled.strategy_lines) == 1
    assert len(res.compiled.strategy_text) == 1
    assert res.compiled.plot_segments
    assert res.compiled.markers

    # All declared manifest capabilities valid
    assert set(kinds) <= set(SUPPORTED_PLOT_CAPABILITIES)

    # Visible range filter trims off-screen elements
    compiled_tail = PlotCompiler().compile(
        res.events,
        visible_start=8,
        visible_end=11,
        total_bars=len(bars),
    )
    assert compiled_tail.rendered_event_count == 0


def test_15_16_17_read_only_exception_warmup_and_zero_events() -> None:
    bars = _make_30m_bars(days=1)
    reg = StrategyRegistry()
    reg.create_or_update("SilentStrategy", SILENT_STRATEGY_SOURCE, timeframe="30m")
    reg.create_or_update("RaisingStrategy", RAISING_STRATEGY_SOURCE, timeframe="30m")
    reg.create_or_update("WarmupStrategy", WARMUP_STRATEGY_SOURCE, timeframe="30m")

    rt = MarketStrategyRuntime(registry=reg)
    assert rt.read_only is True
    for forbidden in FORBIDDEN_MARKET_ORDER_APIS:
        assert not hasattr(rt, forbidden)

    not_selected = rt.run(None, "TEXRAIL", "30m", bars)
    assert not_selected.status == STRATEGY_NOT_SELECTED

    silent = rt.run("silent-strategy", "TEXRAIL", "30m", bars)
    assert silent.status == NO_EVENTS
    assert silent.message == ZERO_EVENT_MESSAGE
    assert silent.events_generated == 0
    assert silent.run_record is not None
    assert silent.run_record.status == NO_EVENTS

    raising = rt.run("raising-strategy", "TEXRAIL", "30m", bars)
    assert raising.status == STRATEGY_ERROR
    assert "boom inside bar logic" in raising.last_error
    assert raising.run_record is not None
    assert raising.run_record.error_count == 1

    warming = rt.run("warmup-strategy", "TEXRAIL", "30m", bars[:3])
    assert warming.status == WARMING_UP
    assert warming.events_generated == 0


def _counting_runtime() -> tuple[MarketStrategyRuntime, str]:
    reg = StrategyRegistry()
    reg.create_or_update("CountingStrategy", COUNTING_STRATEGY_SOURCE, timeframe="30m")
    return MarketStrategyRuntime(registry=reg), "counting-strategy"


def test_14_identical_snapshot_reuses_session_without_replaying_bars() -> None:
    bars = _make_30m_bars(days=1)
    rt, sid = _counting_runtime()
    first = rt.run(sid, "TEXRAIL", "30m", bars)
    assert first.status == PLOTS_RENDERED
    texts = [m["text"] for m in first.compiled.strategy_markers]
    expected = [f"{index}:{index + 1}" for index in range(len(bars))]
    assert texts == expected, "fresh run processes every bar exactly once"

    second = rt.run(sid, "TEXRAIL", "30m", bars)
    assert [m["text"] for m in second.compiled.strategy_markers] == texts
    assert [e.event_id for e in second.events] == [e.event_id for e in first.events]
    assert second.run_record is not None and first.run_record is not None
    assert second.run_record.run_id == first.run_record.run_id


def test_14b_appended_closed_candle_replays_only_the_new_bar() -> None:
    bars = _make_30m_bars(days=2)
    rt, sid = _counting_runtime()
    first = rt.run(sid, "TEXRAIL", "30m", bars[:-1])
    prefix = [m["text"] for m in first.compiled.strategy_markers]
    assert len(prefix) == len(bars) - 1

    second = rt.run(sid, "TEXRAIL", "30m", bars)
    texts = [m["text"] for m in second.compiled.strategy_markers]
    assert texts[: len(prefix)] == prefix, "consumed history must not replay"
    assert len(texts) == len(bars)
    assert texts[-1] == f"{len(bars) - 1}:{len(bars)}", "only the appended bar ran"
    assert len({e.event_id for e in second.events}) == len(bars)


def test_14c_truncation_and_reorder_rebuild_instead_of_reusing() -> None:
    bars = _make_30m_bars(days=1)
    rt, sid = _counting_runtime()
    full = rt.run(sid, "TEXRAIL", "30m", bars)
    full_first_text = full.compiled.strategy_markers[0]["text"]

    truncated = rt.run(sid, "TEXRAIL", "30m", bars[:5])
    assert truncated.status == PLOTS_RENDERED
    assert len(truncated.compiled.strategy_markers) == 5
    assert truncated.compiled.strategy_markers[0]["text"] != full_first_text, "rebuild ran history"

    reordered = rt.run(sid, "TEXRAIL", "30m", (bars[2], bars[0], bars[1]))
    assert reordered.status == PLOT_ERROR
    assert reordered.events == ()

    again = rt.run(sid, "TEXRAIL", "30m", bars)
    assert len(again.events) == len(bars)
    assert len({e.event_id for e in again.events}) == len(again.events)


def test_14d_symbol_and_timeframe_changes_use_distinct_sessions() -> None:
    bars = _make_30m_bars(days=1)
    rt, sid = _counting_runtime()
    tex = rt.run(sid, "TEXRAIL", "30m", bars)
    infy_bars = _make_30m_bars(symbol="INFY", days=1)
    infy = rt.run(sid, "INFY", "30m", infy_bars)
    assert infy.status == PLOTS_RENDERED
    assert all(e.symbol == "INFY" for e in infy.events)
    assert infy.compiled.strategy_markers[0]["text"] == f"0:{len(bars) + 1}", "new key rebuilds"

    tex_again = rt.run(sid, "TEXRAIL", "30m", bars)
    assert [m["text"] for m in tex_again.compiled.strategy_markers] == [
        m["text"] for m in tex.compiled.strategy_markers
    ], "the original session was retained untouched"

    # A timeframe-capable strategy uses a distinct 15m session, never mixing
    # its bar indices into the 30m session.
    rt.registry.create_or_update("DummyStrategy", DUMMY_STRATEGY_SOURCE, timeframe="30m")
    fifteen_bars = _make_30m_bars(days=1, timeframe="15m")
    fifteen = rt.run("dummy-strategy", "TEXRAIL", "15m", fifteen_bars)
    assert fifteen.status == PLOTS_RENDERED
    assert all(e.timeframe == "15m" for e in fifteen.events)
    thirty = rt.run("dummy-strategy", "TEXRAIL", "30m", _make_30m_bars(days=1))
    assert thirty.status == PLOTS_RENDERED
    assert all(e.timeframe == "30m" for e in thirty.events)


def test_strategy_performance_reuses_authoritative_trade_records() -> None:
    """The table is derived from the strategy's own records, never recomputed.

    Point P&L, win/loss counts, profit factor, expectancy and losing streaks
    come straight off engine trade records; no-trade days are counted
    separately and units stay points (never rupees or percentages mixed in).
    """
    from types import SimpleNamespace

    rows = [
        SimpleNamespace(day_points=1.0, day_type=0, direction=2, exit_time="2026-01-05"),
        SimpleNamespace(day_points=-0.5, day_type=3, direction=2, exit_time="2026-01-06"),
        SimpleNamespace(day_points=-0.5, day_type=3, direction=2, exit_time="2026-01-07"),
        SimpleNamespace(day_points=0.6, day_type=2, direction=2, exit_time="2026-01-08"),
        SimpleNamespace(day_points=0.0, day_type=-1, direction=0, exit_time="2026-01-09 15:15:00"),
    ]
    logic = SimpleNamespace(engine=SimpleNamespace(trades=rows))
    bars = [
        SimpleNamespace(timestamp="2026-01-05 09:15:00"),
        SimpleNamespace(timestamp="2026-01-05 15:15:00"),
        SimpleNamespace(timestamp="2026-01-06 09:15:00"),
        SimpleNamespace(timestamp="2026-01-07 09:15:00"),
        SimpleNamespace(timestamp="2026-01-08 09:15:00"),
        SimpleNamespace(timestamp="2026-01-09 09:15:00"),
        SimpleNamespace(timestamp="2026-01-12 09:15:00"),
        SimpleNamespace(timestamp="2026-01-13 09:15:00"),
    ]
    perf = _strategy_performance(logic, "OBR C1C4", (), bars=bars)
    assert perf is not None
    assert perf["name"] == "OBR C1C4"
    assert perf["direction"] == "SELL"
    assert perf["profit"] == pytest.approx(1.6)
    assert perf["loss"] == pytest.approx(-1.0)
    assert (perf["wins"], perf["losses"]) == (2, 2)
    assert perf["win_pct"] == pytest.approx(50.0)
    assert perf["profit_factor"] == pytest.approx(1.6)
    assert perf["expectancy"] == pytest.approx(0.15)
    assert perf["current_losing_streak"] == 0
    assert perf["max_losing_streak"] == 2
    assert perf["days"] == 5
    assert perf["no_trade_days"] == 1
    # Total tested days comes from evaluated bars, not trading records:
    # 7 unique bar dates (5 traded/no-trade + 2 evaluated-only days).
    assert perf["total_tested_days"] == 7


def test_strategy_performance_is_none_without_trade_records() -> None:
    from types import SimpleNamespace

    assert _strategy_performance(SimpleNamespace(), "OBR", ()) is None
    empty_logic = SimpleNamespace(engine=SimpleNamespace(trades=[]))
    assert _strategy_performance(empty_logic, "OBR", ()) is None
