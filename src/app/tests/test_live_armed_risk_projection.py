"""Watchlist risk must appear on the OBR break-candle close, before the fill.

The engine deliberately only ARMS the pending SLM on the break candle; it
sets ``entryPrice``/``slPrice`` on a later bar when the SLM fills. The
watchlist projection is allowed to show the planned levels from the arming
bar, but execution facts must always win once they exist. This test drives a
real OBR engine and asserts both phases without changing any trigger rule.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from app.services.live_trading_service import LiveTradingService  # noqa: E402
from market import Bar  # noqa: E402
from strategy.language.compiler import compile_strategy  # noqa: E402
from strategy.models.parameters import StrategyParameters  # noqa: E402
from strategy.models.state import StrategyState  # noqa: E402
from strategy.obr_c1c4_engine import Strategy as ObrC1C4Strategy  # noqa: E402
from strategy.obr_source import OBR_C1C4_SOURCE  # noqa: E402
from strategy.registry import OBR_C1C4_SPECS  # noqa: E402
from strategy.runtime import BarView  # noqa: E402

_IST = timezone(timedelta(hours=5, minutes=30))
_SYMBOL = "NSE:TEST"
_SELL_SLIPPAGE_PCT = 0.5


def _params() -> StrategyParameters:
    values = {spec.key: spec.default for spec in OBR_C1C4_SPECS}
    values["sellSlippagePct"] = _SELL_SLIPPAGE_PCT
    return StrategyParameters(values)


def _bar(ts: str, o: float, h: float, low: float, c: float) -> Bar:
    return Bar(
        symbol=_SYMBOL,
        open=o,
        high=h,
        low=low,
        close=c,
        volume=1000,
        timestamp=ts,
        bar_size="30m",
    )


def _feed(logic, bars: list[Bar], window: list[Bar] | None = None) -> list[Bar]:
    window = list(window or [])
    for bar in bars:
        window.append(bar)
        view = BarView(
            bars=tuple(window),
            index=len(window) - 1,
            params=_params(),
            state=StrategyState(),
        )
        logic.on_bar(view)
    return window


def _day_bars() -> list[Bar]:
    return [
        _bar("2026-11-20 15:15:00", 100.0, 100.5, 99.5, 100.0),
        _bar("2026-11-23 09:15:00", 100.0, 101.0, 99.0, 100.0),
        _bar("2026-11-23 09:45:00", 100.0, 100.5, 99.5, 100.0),
        _bar("2026-11-23 10:15:00", 100.0, 100.8, 99.2, 100.0),
        _bar("2026-11-23 10:45:00", 100.0, 100.6, 98.5, 99.0),  # break: arms only
        _bar("2026-11-23 11:15:00", 99.0, 100.0, 98.0, 99.5),  # next bar: fills
    ]


def _service(tmp_path: Path, engine: object) -> LiveTradingService:
    service = LiveTradingService(data_dir=tmp_path)
    service._refresh_risk_capital(None)
    assert service._risk_capital is not None
    service._sessions[_SYMBOL] = SimpleNamespace(  # type: ignore[assignment]
        ledger=SimpleNamespace(
            position=lambda _symbol: SimpleNamespace(flat=True, quantity=0, avg_price=0.0)
        ),
        _contexts={
            _SYMBOL: SimpleNamespace(logic=SimpleNamespace(engine=engine)),
        },
    )
    return service


def test_risk_projection_switches_from_planned_to_execution_levels(tmp_path: Path) -> None:
    logic = compile_strategy(OBR_C1C4_SOURCE).create_logic(_params(), owner_id="test")
    engine = cast(ObrC1C4Strategy, logic).engine

    window = _feed(logic, _day_bars()[:-1])  # stop on the 10:45 break candle
    assert engine.ccSellSet is True
    assert engine.ccSellLow == pytest.approx(98.5)
    assert engine.entryPrice is None
    assert engine.slPrice is None
    assert engine.isIdle()

    # The projection validates REF against "today". Replayed bars are
    # historical, so align the engine day key with the projection clock only
    # for the projection read, then restore it before feeding the next bar.
    replay_day = engine.prev_date_key
    engine.prev_date_key = datetime.now(_IST).date()

    service = _service(tmp_path, engine)
    armed_row = service._universe_quotes((_SYMBOL,))[0]

    planned_entry = 98.5 * (1 - _SELL_SLIPPAGE_PCT / 100)
    planned_stop = 100.8  # REF high
    assert armed_row["entry_price"] == pytest.approx(planned_entry)
    assert armed_row["stop_price"] == pytest.approx(planned_stop)
    assert armed_row["risk_per_share"] == pytest.approx(abs(planned_stop - planned_entry))
    # No execution facts existed on the arming bar.
    assert engine.entryPrice is None and engine.slPrice is None

    engine.prev_date_key = replay_day
    _feed(logic, _day_bars()[5:], window)  # low <= ccSellLow -> pending SLM fills
    assert engine.isShort()
    assert engine.entryPrice == pytest.approx(planned_entry)
    assert engine.slPrice == pytest.approx(planned_stop)

    # Clear the armed fields: the row must now read execution facts only.
    engine.ccSellSet = False
    engine.ccSellLow = None
    engine.prev_date_key = datetime.now(_IST).date()
    filled_row = service._universe_quotes((_SYMBOL,))[0]
    assert filled_row["entry_price"] == pytest.approx(engine.entryPrice)
    assert filled_row["stop_price"] == pytest.approx(engine.slPrice)
    assert filled_row["risk_per_share"] == pytest.approx(
        abs(cast(float, engine.slPrice) - cast(float, engine.entryPrice))
    )
    assert filled_row["risk_per_share"] == armed_row["risk_per_share"]
