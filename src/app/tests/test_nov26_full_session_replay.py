"""End-to-end 22-symbol 26 Nov 2026 safe replay across Strategy, Execution, FYERS & App.

Replays the recorded 26 Nov 2026 candles (plus 25 Nov close context) for all 22
configured OBR C1C4 symbols through real ``ObrC1C4Strategy`` + ``LiveSession`` +
``FyersSessionAdapter`` over an in-memory fake FYERS venue (zero real orders):

- Preserves exact production capital (₹171.60), risk formula (4x * 0.15% = ₹1.0296),
  OBR C1C4 v5.3 rules (SELL-only, MetaLabel, Ref High SL), and uncapped risk policy.
- Verifies NSE:IFCI (qty=1), NSE:SAGILITY (qty=2), and NSE:VIKRAN (qty=2) SELL entries ->
  canonical BUY SL-M -> WS ack -> EOD 15:15 sweep -> SL cancelled & reconciliation CLEAN.
- Verifies NSE:ZEEL deferred SLM fill (arms 10:45, fills 11:45; no same-bar
  round trip), 5 budget-blocked signals (incl. NSE:NOCIL; AVANTIFEED's pending
  SLM is invalidated by a ref-high touch before it ever fills),
  12 no-signal symbols, and non-regression against max_order_qty=1.0 coupling.
- Verifies mid-day restart recovery & explicit operator consent gate (never auto-arms).
"""

from __future__ import annotations

import datetime
import json
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.services.live_trading_service import LiveTradingService
from broker.order_tag import tag_registry, to_broker_tag
from broker.providers.fyers.session_adapter import FyersSessionAdapter
from execution.events import CandleEvent
from execution.modes import ExecutionMode, ModeGates
from execution.runtime.session import LiveSession, SessionConfig
from risk import RiskPolicy
from strategy import StrategyParameters
from strategy.obr_c1c4_engine import Strategy as ObrC1C4Strategy

IST = ZoneInfo("Asia/Kolkata")

_ALL_LIVE_GATES = ModeGates(
    live_trading_enabled=True,
    broker_live_enabled=True,
    account_confirmed=True,
    risk_limits_valid=True,
    kill_switch_off=True,
)

# Recorded checkpoint bars: last prior-day bar (prevDayClose context) + all 13 bars of 26 Nov 2026.
_NOV26_BARS_BY_SYMBOL: dict[str, tuple[tuple[str, float, float, float, float, int], ...]] = {
    "NSE:DREDGECORP": (
        ("2026-11-25 15:45:00", 786.8, 791.0, 785.0, 791.0, 0),
        ("2026-11-26 09:15:00", 788.0, 795.0, 784.3, 785.3, 14216),
        ("2026-11-26 09:45:00", 785.3, 790.0, 784.0, 787.8, 2298),
        ("2026-11-26 10:15:00", 787.8, 788.3, 783.0, 787.2, 2646),
        ("2026-11-26 10:45:00", 786.95, 787.9, 784.05, 784.1, 2497),
        ("2026-11-26 11:15:00", 784.05, 784.25, 780.0, 783.95, 4267),
        ("2026-11-26 11:45:00", 783.95, 786.8, 782.15, 784.75, 7869),
        ("2026-11-26 12:15:00", 784.75, 784.75, 782.0, 782.0, 2403),
        ("2026-11-26 12:45:00", 782.0, 785.9, 781.5, 782.0, 1944),
        ("2026-11-26 13:15:00", 782.0, 783.35, 782.0, 782.45, 2415),
        ("2026-11-26 13:45:00", 782.0, 783.75, 782.0, 783.0, 625),
        ("2026-11-26 14:15:00", 782.3, 784.3, 782.3, 783.45, 1977),
        ("2026-11-26 14:45:00", 783.45, 783.85, 780.0, 780.0, 5344),
        ("2026-11-26 15:15:00", 780.05, 780.05, 775.25, 775.55, 4091),
    ),
    "NSE:WAAREERTL": (
        ("2026-11-25 15:15:00", 674.5, 675.1, 673.0, 675.1, 6546),
        ("2026-11-26 09:15:00", 677.0, 682.35, 670.0, 678.7, 13705),
        ("2026-11-26 09:45:00", 678.7, 681.25, 677.1, 680.45, 10329),
        ("2026-11-26 10:15:00", 680.5, 682.7, 679.05, 682.7, 5637),
        ("2026-11-26 10:45:00", 682.7, 683.9, 681.5, 682.5, 5018),
        ("2026-11-26 11:15:00", 682.5, 682.8, 680.75, 681.35, 3300),
        ("2026-11-26 11:45:00", 681.35, 682.75, 680.7, 681.5, 3674),
        ("2026-11-26 12:15:00", 682.0, 682.0, 681.0, 681.6, 1559),
        ("2026-11-26 12:45:00", 681.5, 683.5, 681.05, 682.05, 3084),
        ("2026-11-26 13:15:00", 682.2, 683.45, 682.05, 682.8, 1242),
        ("2026-11-26 13:45:00", 682.7, 683.2, 681.05, 681.9, 2266),
        ("2026-11-26 14:15:00", 681.7, 684.5, 679.6, 682.45, 8602),
        ("2026-11-26 14:45:00", 682.95, 689.0, 682.25, 689.0, 13083),
        ("2026-11-26 15:15:00", 689.0, 689.75, 688.2, 689.25, 4317),
    ),
    "NSE:KEC": (
        ("2026-11-25 15:45:00", 297.65, 297.65, 297.3, 297.5, 0),
        ("2026-11-26 09:15:00", 298.2, 302.5, 297.55, 301.3, 180394),
        ("2026-11-26 09:45:00", 301.4, 301.45, 299.55, 299.55, 71517),
        ("2026-11-26 10:15:00", 299.8, 301.45, 299.5, 301.4, 70005),
        ("2026-11-26 10:45:00", 301.4, 302.0, 301.1, 301.1, 41732),
        ("2026-11-26 11:15:00", 301.1, 301.6, 299.8, 300.1, 24387),
        ("2026-11-26 11:45:00", 300.1, 300.6, 300.0, 300.05, 10172),
        ("2026-11-26 12:15:00", 300.0, 300.5, 299.5, 299.7, 18243),
        ("2026-11-26 12:45:00", 299.55, 299.7, 298.1, 298.1, 33446),
        ("2026-11-26 13:15:00", 298.25, 298.45, 297.5, 297.7, 32594),
        ("2026-11-26 13:45:00", 297.7, 298.05, 296.35, 297.0, 44442),
        ("2026-11-26 14:15:00", 297.2, 297.75, 296.75, 297.7, 36417),
        ("2026-11-26 14:45:00", 297.5, 298.3, 297.3, 297.6, 99931),
        ("2026-11-26 15:15:00", 297.6, 297.85, 296.5, 296.85, 45814),
    ),
    "NSE:KAYNES": (
        ("2026-11-25 15:45:00", 2698.0, 2698.0, 2698.0, 2698.0, 2143),
        ("2026-11-26 09:15:00", 2720.0, 2720.0, 2691.2, 2702.0, 211136),
        ("2026-11-26 09:45:00", 2702.5, 2708.5, 2696.0, 2696.0, 70824),
        ("2026-11-26 10:15:00", 2696.5, 2721.4, 2696.1, 2713.5, 87053),
        ("2026-11-26 10:45:00", 2713.5, 2716.0, 2702.0, 2711.8, 47570),
        ("2026-11-26 11:15:00", 2711.8, 2713.0, 2702.0, 2702.4, 24806),
        ("2026-11-26 11:45:00", 2702.4, 2707.5, 2693.0, 2694.0, 45930),
        ("2026-11-26 12:15:00", 2694.0, 2697.0, 2685.0, 2694.2, 58914),
        ("2026-11-26 12:45:00", 2693.0, 2709.2, 2690.0, 2690.7, 74414),
        ("2026-11-26 13:15:00", 2691.9, 2696.7, 2686.6, 2693.1, 25804),
        ("2026-11-26 13:45:00", 2693.2, 2694.4, 2675.1, 2680.1, 63929),
        ("2026-11-26 14:15:00", 2680.0, 2689.6, 2678.0, 2685.0, 37000),
        ("2026-11-26 14:45:00", 2685.0, 2714.0, 2685.0, 2703.6, 152201),
        ("2026-11-26 15:15:00", 2705.0, 2705.0, 2703.3, 2703.3, 2755),
    ),
    "NSE:AVANTIFEED": (
        ("2026-11-25 15:45:00", 697.5, 697.5, 695.5, 695.5, 3),
        ("2026-11-26 09:15:00", 695.75, 703.5, 694.05, 700.45, 46906),
        ("2026-11-26 09:45:00", 700.45, 707.0, 700.0, 704.65, 18839),
        ("2026-11-26 10:15:00", 705.2, 706.1, 701.75, 705.55, 7640),
        ("2026-11-26 10:45:00", 705.35, 705.45, 702.0, 702.95, 5920),
        ("2026-11-26 11:15:00", 702.95, 704.3, 701.5, 703.55, 5429),
        ("2026-11-26 11:45:00", 703.55, 705.6, 703.45, 704.05, 5828),
        ("2026-11-26 12:15:00", 704.05, 705.85, 703.15, 703.15, 4357),
        ("2026-11-26 12:45:00", 703.15, 707.2, 702.1, 702.4, 7059),
        ("2026-11-26 13:15:00", 702.4, 704.45, 701.6, 702.85, 5932),
        ("2026-11-26 13:45:00", 702.85, 702.95, 699.3, 701.75, 15266),
        ("2026-11-26 14:15:00", 701.75, 703.1, 701.1, 702.45, 12331),
        ("2026-11-26 14:45:00", 702.45, 703.55, 701.4, 702.1, 12114),
        ("2026-11-26 15:15:00", 702.1, 703.5, 701.0, 703.0, 11857),
    ),
    "NSE:ROUTE": (
        ("2026-11-25 15:15:00", 412.3, 413.15, 410.0, 410.25, 17129),
        ("2026-11-26 09:15:00", 412.25, 414.35, 410.0, 412.35, 20263),
        ("2026-11-26 09:45:00", 413.0, 415.5, 412.05, 413.95, 9235),
        ("2026-11-26 10:15:00", 413.7, 414.55, 413.05, 413.6, 7265),
        ("2026-11-26 10:45:00", 414.45, 414.75, 413.5, 413.8, 3020),
        ("2026-11-26 11:15:00", 413.8, 413.85, 409.1, 410.1, 23085),
        ("2026-11-26 11:45:00", 410.55, 411.85, 410.15, 411.0, 2636),
        ("2026-11-26 12:15:00", 411.3, 411.6, 410.55, 410.9, 3789),
        ("2026-11-26 12:45:00", 410.65, 411.55, 410.65, 410.7, 1718),
        ("2026-11-26 13:15:00", 410.95, 411.15, 410.05, 410.2, 7165),
        ("2026-11-26 13:45:00", 410.45, 411.0, 409.3, 410.45, 7229),
        ("2026-11-26 14:15:00", 410.25, 411.0, 409.8, 410.35, 5951),
        ("2026-11-26 14:45:00", 410.7, 413.95, 410.3, 413.9, 17884),
        ("2026-11-26 15:15:00", 413.9, 415.0, 412.5, 415.0, 17781),
    ),
    "NSE:RAILTEL": (
        ("2026-11-25 15:45:00", 242.37, 242.37, 241.75, 241.95, 10),
        ("2026-11-26 09:15:00", 242.17, 246.69, 240.92, 244.41, 130322),
        ("2026-11-26 09:45:00", 244.41, 245.77, 243.64, 244.55, 43837),
        ("2026-11-26 10:15:00", 244.55, 244.78, 243.41, 244.35, 37977),
        ("2026-11-26 10:45:00", 244.29, 244.3, 243.08, 243.16, 18389),
        ("2026-11-26 11:15:00", 243.16, 243.26, 242.53, 242.8, 11519),
        ("2026-11-26 11:45:00", 242.8, 243.48, 242.0, 242.6, 35849),
        ("2026-11-26 12:15:00", 242.6, 244.0, 242.47, 242.99, 35930),
        ("2026-11-26 12:45:00", 243.0, 243.36, 242.5, 242.74, 8252),
        ("2026-11-26 13:15:00", 242.9, 243.34, 242.53, 242.76, 12726),
        ("2026-11-26 13:45:00", 242.76, 243.05, 241.74, 241.93, 15693),
        ("2026-11-26 14:15:00", 241.93, 247.0, 241.91, 246.1, 191220),
        ("2026-11-26 14:45:00", 246.31, 247.75, 245.5, 246.8, 132967),
        ("2026-11-26 15:15:00", 246.75, 246.97, 245.5, 246.7, 57329),
    ),
    "NSE:SCI": (
        ("2026-11-25 15:45:00", 253.77, 253.77, 252.5, 253.0, 0),
        ("2026-11-26 09:15:00", 252.89, 255.48, 252.53, 253.68, 289856),
        ("2026-11-26 09:45:00", 253.68, 255.1, 253.25, 254.05, 109995),
        ("2026-11-26 10:15:00", 253.87, 254.8, 253.42, 254.6, 49525),
        ("2026-11-26 10:45:00", 254.59, 254.6, 254.0, 254.21, 38553),
        ("2026-11-26 11:15:00", 254.21, 254.25, 253.53, 253.55, 27690),
        ("2026-11-26 11:45:00", 253.55, 253.9, 253.54, 253.81, 32698),
        ("2026-11-26 12:15:00", 253.81, 253.89, 253.18, 253.61, 35744),
        ("2026-11-26 12:45:00", 253.73, 253.84, 253.6, 253.75, 6747),
        ("2026-11-26 13:15:00", 253.75, 253.9, 251.97, 252.4, 110710),
        ("2026-11-26 13:45:00", 252.4, 252.45, 251.86, 252.17, 36400),
        ("2026-11-26 14:15:00", 252.08, 252.8, 251.28, 252.66, 58149),
        ("2026-11-26 14:45:00", 252.66, 252.9, 251.61, 251.8, 140862),
        ("2026-11-26 15:15:00", 251.75, 252.4, 251.61, 252.25, 48768),
    ),
    "NSE:MOIL": (
        ("2026-11-25 15:45:00", 211.98, 212.0, 211.98, 212.0, 0),
        ("2026-11-26 09:15:00", 211.98, 215.5, 211.38, 214.95, 53046),
        ("2026-11-26 09:45:00", 214.95, 215.8, 214.19, 214.3, 27786),
        ("2026-11-26 10:15:00", 214.3, 215.2, 214.25, 214.97, 15618),
        ("2026-11-26 10:45:00", 214.93, 214.99, 214.11, 214.27, 11053),
        ("2026-11-26 11:15:00", 214.27, 214.48, 213.53, 213.72, 19790),
        ("2026-11-26 11:45:00", 213.72, 213.99, 213.2, 213.77, 9708),
        ("2026-11-26 12:15:00", 213.77, 214.0, 213.63, 213.88, 14318),
        ("2026-11-26 12:45:00", 213.64, 214.44, 213.53, 213.89, 36136),
        ("2026-11-26 13:15:00", 214.0, 214.46, 213.36, 213.62, 11397),
        ("2026-11-26 13:45:00", 213.62, 213.63, 213.12, 213.41, 9200),
        ("2026-11-26 14:15:00", 213.32, 214.0, 213.04, 213.98, 10942),
        ("2026-11-26 14:45:00", 213.98, 214.71, 213.65, 213.82, 28288),
        ("2026-11-26 15:15:00", 213.95, 214.0, 213.13, 213.13, 19687),
    ),
    "NSE:CRAMC": (
        ("2026-11-25 15:45:00", 226.46, 226.53, 226.46, 226.53, 0),
        ("2026-11-26 09:15:00", 226.53, 229.3, 226.2, 228.34, 21618),
        ("2026-11-26 09:45:00", 228.34, 228.97, 228.3, 228.61, 4135),
        ("2026-11-26 10:15:00", 228.61, 229.95, 228.61, 229.6, 7406),
        ("2026-11-26 10:45:00", 229.6, 229.77, 228.56, 228.77, 6233),
        ("2026-11-26 11:15:00", 228.77, 229.09, 228.25, 228.47, 4840),
        ("2026-11-26 11:45:00", 228.47, 228.9, 226.0, 226.48, 73967),
        ("2026-11-26 12:15:00", 226.48, 227.18, 226.12, 226.67, 4630),
        ("2026-11-26 12:45:00", 226.74, 226.87, 226.3, 226.5, 4072),
        ("2026-11-26 13:15:00", 226.5, 226.65, 225.81, 226.35, 17778),
        ("2026-11-26 13:45:00", 226.4, 226.79, 226.08, 226.3, 3375),
        ("2026-11-26 14:15:00", 226.3, 226.93, 226.0, 226.66, 3910),
        ("2026-11-26 14:45:00", 226.87, 227.39, 226.26, 226.31, 8098),
        ("2026-11-26 15:15:00", 226.32, 227.0, 226.0, 226.23, 6442),
    ),
    "NSE:LXCHEM": (
        ("2026-11-25 15:45:00", 154.26, 154.26, 153.25, 154.26, 0),
        ("2026-11-26 09:15:00", 153.8, 154.67, 153.0, 153.88, 46104),
        ("2026-11-26 09:45:00", 153.88, 154.03, 153.41, 153.5, 13968),
        ("2026-11-26 10:15:00", 153.5, 153.85, 152.42, 152.54, 25039),
        ("2026-11-26 10:45:00", 152.7, 152.96, 152.53, 152.55, 23104),
        ("2026-11-26 11:15:00", 152.55, 152.67, 152.0, 152.11, 14422),
        ("2026-11-26 11:45:00", 152.11, 152.25, 151.75, 151.77, 12995),
        ("2026-11-26 12:15:00", 151.77, 151.77, 151.4, 151.41, 9170),
        ("2026-11-26 12:45:00", 151.41, 151.65, 151.15, 151.16, 5553),
        ("2026-11-26 13:15:00", 151.23, 151.46, 151.06, 151.16, 7044),
        ("2026-11-26 13:45:00", 151.18, 151.29, 150.72, 151.2, 10686),
        ("2026-11-26 14:15:00", 151.1, 151.63, 150.97, 151.24, 15573),
        ("2026-11-26 14:45:00", 151.46, 151.89, 151.01, 151.35, 31937),
        ("2026-11-26 15:15:00", 151.36, 151.39, 150.8, 151.0, 22483),
    ),
    "NSE:NOCIL": (
        ("2026-11-25 15:15:00", 135.18, 135.3, 135.0, 135.0, 11177),
        ("2026-11-26 09:15:00", 134.5, 136.48, 134.49, 135.47, 30460),
        ("2026-11-26 09:45:00", 135.37, 135.97, 135.02, 135.58, 9799),
        ("2026-11-26 10:15:00", 135.68, 136.11, 135.24, 135.65, 16503),
        ("2026-11-26 10:45:00", 135.69, 135.75, 134.6, 135.06, 29151),
        ("2026-11-26 11:15:00", 135.04, 135.2, 134.72, 135.11, 10580),
        ("2026-11-26 11:45:00", 134.97, 135.41, 134.8, 135.4, 6797),
        ("2026-11-26 12:15:00", 135.22, 135.35, 135.01, 135.28, 3014),
        ("2026-11-26 12:45:00", 135.28, 135.37, 134.91, 134.98, 6455),
        ("2026-11-26 13:15:00", 134.98, 135.29, 134.55, 134.76, 10104),
        ("2026-11-26 13:45:00", 134.81, 135.29, 134.75, 135.15, 8815),
        ("2026-11-26 14:15:00", 135.0, 135.5, 134.94, 135.1, 9917),
        ("2026-11-26 14:45:00", 135.11, 135.5, 135.05, 135.4, 24098),
        ("2026-11-26 15:15:00", 135.39, 135.46, 135.06, 135.2, 9661),
    ),
    "NSE:DAMCAPITAL": (
        ("2026-11-25 15:45:00", 147.55, 148.2, 145.89, 145.89, 0),
        ("2026-11-26 09:15:00", 145.89, 151.55, 145.89, 151.25, 70597),
        ("2026-11-26 09:45:00", 151.25, 151.3, 150.0, 150.01, 48105),
        ("2026-11-26 10:15:00", 150.01, 151.96, 150.0, 151.39, 47389),
        ("2026-11-26 10:45:00", 151.35, 151.59, 151.0, 151.11, 32274),
        ("2026-11-26 11:15:00", 151.11, 151.94, 150.51, 151.1, 27605),
        ("2026-11-26 11:45:00", 151.1, 151.37, 150.34, 151.37, 6960),
        ("2026-11-26 12:15:00", 151.37, 151.7, 151.03, 151.13, 14449),
        ("2026-11-26 12:45:00", 151.18, 151.4, 151.0, 151.0, 11630),
        ("2026-11-26 13:15:00", 151.0, 151.24, 150.5, 150.5, 13774),
        ("2026-11-26 13:45:00", 150.6, 150.6, 149.7, 149.97, 26020),
        ("2026-11-26 14:15:00", 149.81, 150.29, 149.54, 150.18, 11231),
        ("2026-11-26 14:45:00", 150.06, 150.35, 148.1, 148.43, 26844),
        ("2026-11-26 15:15:00", 148.44, 150.0, 147.84, 149.9, 119714),
    ),
    "NSE:JSWCEMENT": (
        ("2026-11-25 15:45:00", 126.88, 127.86, 126.88, 127.86, 0),
        ("2026-11-26 09:15:00", 127.05, 127.05, 125.59, 125.77, 113064),
        ("2026-11-26 09:45:00", 125.75, 126.21, 125.73, 125.96, 29691),
        ("2026-11-26 10:15:00", 125.88, 125.99, 125.42, 125.67, 61209),
        ("2026-11-26 10:45:00", 125.78, 126.28, 125.6, 125.75, 24053),
        ("2026-11-26 11:15:00", 125.75, 125.88, 125.6, 125.75, 19283),
        ("2026-11-26 11:45:00", 125.76, 125.92, 125.67, 125.82, 19317),
        ("2026-11-26 12:15:00", 125.82, 125.83, 125.53, 125.59, 18665),
        ("2026-11-26 12:45:00", 125.63, 125.65, 124.99, 125.54, 65466),
        ("2026-11-26 13:15:00", 125.47, 125.62, 125.25, 125.4, 23083),
        ("2026-11-26 13:45:00", 125.38, 125.38, 124.98, 125.06, 26938),
        ("2026-11-26 14:15:00", 125.06, 125.55, 125.05, 125.45, 23570),
        ("2026-11-26 14:45:00", 125.45, 125.76, 125.2, 125.53, 86449),
        ("2026-11-26 15:15:00", 125.53, 125.72, 125.38, 125.7, 47288),
    ),
    "NSE:TEXRAIL": (
        ("2026-11-25 15:45:00", 112.58, 112.58, 111.91, 112.58, 8394),
        ("2026-11-26 09:15:00", 112.8, 116.12, 112.8, 115.53, 1159977),
        ("2026-11-26 09:45:00", 115.61, 116.25, 115.04, 116.12, 472159),
        ("2026-11-26 10:15:00", 116.01, 117.4, 115.52, 116.51, 961767),
        ("2026-11-26 10:45:00", 116.51, 117.26, 115.64, 117.07, 404596),
        ("2026-11-26 11:15:00", 117.07, 117.87, 116.7, 117.24, 564782),
        ("2026-11-26 11:45:00", 117.22, 117.45, 116.92, 117.37, 185705),
        ("2026-11-26 12:15:00", 117.37, 117.4, 117.1, 117.2, 88480),
        ("2026-11-26 12:45:00", 117.29, 118.8, 117.06, 118.3, 575492),
        ("2026-11-26 13:15:00", 118.3, 118.6, 117.62, 117.75, 241991),
        ("2026-11-26 13:45:00", 117.75, 117.99, 117.5, 117.57, 135779),
        ("2026-11-26 14:15:00", 117.55, 118.28, 117.43, 118.28, 169534),
        ("2026-11-26 14:45:00", 118.28, 118.29, 117.71, 117.94, 352952),
        ("2026-11-26 15:15:00", 117.94, 118.1, 117.76, 117.9, 202425),
    ),
    "NSE:ZEEL": (
        ("2026-11-25 15:45:00", 67.21, 67.21, 66.9, 67.2, 29942),
        ("2026-11-26 09:15:00", 66.22, 66.62, 64.87, 66.16, 3757122),
        ("2026-11-26 09:45:00", 66.15, 66.38, 66.01, 66.01, 563203),
        ("2026-11-26 10:15:00", 66.02, 66.17, 65.95, 66.12, 487489),
        ("2026-11-26 10:45:00", 66.1, 66.17, 65.75, 65.85, 820923),
        ("2026-11-26 11:15:00", 65.88, 65.9, 65.77, 65.77, 315110),
        ("2026-11-26 11:45:00", 65.78, 65.9, 65.65, 65.73, 813384),
        ("2026-11-26 12:15:00", 65.75, 66.04, 65.71, 65.87, 373418),
        ("2026-11-26 12:45:00", 65.86, 65.98, 65.81, 65.85, 168586),
        ("2026-11-26 13:15:00", 65.83, 65.96, 65.83, 65.9, 206843),
        ("2026-11-26 13:45:00", 65.87, 65.94, 65.54, 65.83, 434003),
        ("2026-11-26 14:15:00", 65.8, 66.04, 65.8, 65.93, 374931),
        ("2026-11-26 14:45:00", 65.93, 66.3, 65.85, 66.17, 1033405),
        ("2026-11-26 15:15:00", 66.15, 66.18, 65.67, 65.84, 721694),
    ),
    "NSE:VIKRAN": (
        ("2026-11-25 15:45:00", 50.6, 50.77, 50.5, 50.77, 7150),
        ("2026-11-26 09:15:00", 50.55, 50.55, 47.79, 49.24, 779823),
        ("2026-11-26 09:45:00", 49.24, 49.73, 49.15, 49.53, 195686),
        ("2026-11-26 10:15:00", 49.53, 49.77, 49.51, 49.76, 93101),
        ("2026-11-26 10:45:00", 49.71, 49.76, 49.36, 49.51, 68102),
        ("2026-11-26 11:15:00", 49.51, 49.52, 49.26, 49.4, 48064),
        ("2026-11-26 11:45:00", 49.4, 49.49, 49.29, 49.49, 17095),
        ("2026-11-26 12:15:00", 49.49, 49.55, 49.38, 49.44, 16374),
        ("2026-11-26 12:45:00", 49.44, 49.52, 49.3, 49.34, 29459),
        ("2026-11-26 13:15:00", 49.34, 49.45, 49.16, 49.26, 37135),
        ("2026-11-26 13:45:00", 49.26, 49.4, 49.16, 49.16, 40387),
        ("2026-11-26 14:15:00", 49.24, 49.32, 49.15, 49.28, 41088),
        ("2026-11-26 14:45:00", 49.29, 49.48, 49.15, 49.2, 141016),
        ("2026-11-26 15:15:00", 49.2, 49.23, 49.0, 49.12, 113422),
    ),
    "NSE:IFCI": (
        ("2026-11-25 15:45:00", 57.67, 58.05, 57.47, 58.05, 316),
        ("2026-11-26 09:15:00", 58.05, 58.84, 57.65, 58.39, 2618756),
        ("2026-11-26 09:45:00", 58.34, 58.5, 58.18, 58.2, 758253),
        ("2026-11-26 10:15:00", 58.2, 58.4, 58.05, 58.14, 446343),
        ("2026-11-26 10:45:00", 58.14, 58.2, 57.8, 57.87, 510353),
        ("2026-11-26 11:15:00", 57.89, 57.91, 57.7, 57.81, 413956),
        ("2026-11-26 11:45:00", 57.78, 57.95, 57.75, 57.86, 189901),
        ("2026-11-26 12:15:00", 57.87, 57.9, 57.72, 57.73, 216191),
        ("2026-11-26 12:45:00", 57.73, 57.8, 57.61, 57.61, 376787),
        ("2026-11-26 13:15:00", 57.65, 57.79, 57.5, 57.57, 414069),
        ("2026-11-26 13:45:00", 57.57, 57.58, 57.26, 57.27, 593701),
        ("2026-11-26 14:15:00", 57.28, 57.66, 57.27, 57.66, 360515),
        ("2026-11-26 14:45:00", 57.65, 57.82, 57.45, 57.48, 935288),
        ("2026-11-26 15:15:00", 57.45, 57.5, 56.86, 57.37, 1020309),
    ),
    "NSE:DCW": (
        ("2026-11-25 15:45:00", 45.67, 45.67, 45.49, 45.67, 0),
        ("2026-11-26 09:15:00", 45.55, 46.1, 45.43, 45.83, 45109),
        ("2026-11-26 09:45:00", 45.83, 46.54, 45.83, 46.35, 107490),
        ("2026-11-26 10:15:00", 46.36, 46.5, 46.3, 46.44, 62441),
        ("2026-11-26 10:45:00", 46.44, 46.53, 46.35, 46.46, 34078),
        ("2026-11-26 11:15:00", 46.46, 46.65, 46.08, 46.3, 73429),
        ("2026-11-26 11:45:00", 46.25, 46.67, 46.25, 46.61, 114338),
        ("2026-11-26 12:15:00", 46.61, 46.69, 46.27, 46.36, 39156),
        ("2026-11-26 12:45:00", 46.34, 46.41, 46.21, 46.25, 15322),
        ("2026-11-26 13:15:00", 46.32, 46.77, 46.32, 46.6, 53450),
        ("2026-11-26 13:45:00", 46.62, 46.62, 46.41, 46.57, 29908),
        ("2026-11-26 14:15:00", 46.57, 46.65, 46.5, 46.56, 6798),
        ("2026-11-26 14:45:00", 46.56, 46.6, 46.4, 46.54, 62718),
        ("2026-11-26 15:15:00", 46.57, 46.8, 46.37, 46.37, 85240),
    ),
    "NSE:SAGILITY": (
        ("2026-11-25 15:45:00", 45.87, 45.87, 45.87, 45.87, 33570),
        ("2026-11-26 09:15:00", 46.18, 46.55, 46.08, 46.48, 6993695),
        ("2026-11-26 09:45:00", 46.44, 46.6, 46.42, 46.56, 1978549),
        ("2026-11-26 10:15:00", 46.62, 46.82, 46.48, 46.68, 4019421),
        ("2026-11-26 10:45:00", 46.68, 46.71, 46.46, 46.51, 1125092),
        ("2026-11-26 11:15:00", 46.51, 46.62, 46.42, 46.58, 1531840),
        ("2026-11-26 11:45:00", 46.6, 46.78, 46.58, 46.73, 1872185),
        ("2026-11-26 12:15:00", 46.73, 46.98, 46.73, 46.78, 2859092),
        ("2026-11-26 12:45:00", 46.78, 46.83, 46.29, 46.29, 3724149),
        ("2026-11-26 13:15:00", 46.29, 46.45, 46.01, 46.39, 3749039),
        ("2026-11-26 13:45:00", 46.39, 46.68, 46.29, 46.61, 2586943),
        ("2026-11-26 14:15:00", 46.6, 46.8, 46.55, 46.58, 1720705),
        ("2026-11-26 14:45:00", 46.58, 46.74, 46.55, 46.6, 3814416),
        ("2026-11-26 15:15:00", 46.6, 46.6, 46.6, 46.6, 189627),
    ),
    "NSE:JINDWORLD": (
        ("2026-11-25 15:45:00", 37.48, 37.48, 37.32, 37.32, 0),
        ("2026-11-26 09:15:00", 37.48, 37.66, 36.98, 37.18, 105265),
        ("2026-11-26 09:45:00", 37.18, 37.44, 36.88, 37.23, 109195),
        ("2026-11-26 10:15:00", 37.23, 37.33, 37.0, 37.13, 27091),
        ("2026-11-26 10:45:00", 37.12, 37.15, 37.0, 37.08, 25416),
        ("2026-11-26 11:15:00", 37.08, 37.15, 37.03, 37.1, 15432),
        ("2026-11-26 11:45:00", 37.1, 37.15, 36.91, 37.0, 29818),
        ("2026-11-26 12:15:00", 37.0, 37.03, 36.91, 36.92, 43655),
        ("2026-11-26 12:45:00", 36.96, 36.99, 36.8, 36.88, 27838),
        ("2026-11-26 13:15:00", 36.76, 36.94, 36.5, 36.68, 80536),
        ("2026-11-26 13:45:00", 36.68, 36.84, 36.66, 36.73, 31442),
        ("2026-11-26 14:15:00", 36.82, 36.82, 36.49, 36.65, 65412),
        ("2026-11-26 14:45:00", 36.65, 36.99, 36.61, 36.81, 54614),
        ("2026-11-26 15:15:00", 36.81, 36.9, 36.79, 36.79, 36382),
    ),
    "NSE:NETWEB": (
        ("2026-11-25 15:45:00", 4010.8, 4040.0, 3992.0, 4040.0, 4),
        ("2026-11-26 09:15:00", 4025.2, 4119.0, 4025.2, 4052.3, 194836),
        ("2026-11-26 09:45:00", 4052.8, 4070.5, 4049.0, 4056.0, 46254),
        ("2026-11-26 10:15:00", 4056.0, 4088.7, 4055.0, 4063.6, 44271),
        ("2026-11-26 10:45:00", 4065.9, 4067.0, 4050.0, 4057.3, 18018),
        ("2026-11-26 11:15:00", 4057.3, 4057.3, 4042.3, 4042.3, 15027),
        ("2026-11-26 11:45:00", 4042.3, 4055.4, 4040.3, 4047.8, 14971),
        ("2026-11-26 12:15:00", 4047.8, 4048.7, 4040.3, 4044.0, 9137),
        ("2026-11-26 12:45:00", 4044.0, 4044.0, 4030.8, 4032.4, 21168),
        ("2026-11-26 13:15:00", 4032.6, 4059.9, 4030.1, 4052.0, 24727),
        ("2026-11-26 13:45:00", 4052.0, 4068.0, 4049.0, 4060.0, 24058),
        ("2026-11-26 14:15:00", 4060.0, 4064.8, 4035.3, 4064.8, 35052),
        ("2026-11-26 14:45:00", 4062.9, 4066.0, 4044.9, 4060.1, 55209),
        ("2026-11-26 15:15:00", 4062.0, 4074.4, 4046.2, 4055.0, 43724),
    ),
}

_SYMBOLS: tuple[str, ...] = tuple(_NOV26_BARS_BY_SYMBOL.keys())


class _ReplayOrderSocket:
    """In-memory FYERS Order WS stand-in."""

    def __init__(
        self,
        access_token: str = "",
        on_orders: Any = None,
        on_trades: Any = None,
        on_error: Any = None,
        on_connect: Any = None,
        on_close: Any = None,
        **_kwargs: Any,
    ) -> None:
        self.access_token = access_token
        self.on_orders = on_orders
        self.on_trades = on_trades
        self.on_error = on_error
        self.on_connect = on_connect
        self.on_close = on_close

    def connect(self) -> None:
        if self.on_connect:
            self.on_connect()

    def subscribe(self, data_type: str = "") -> None:
        _ = data_type

    def close_connection(self) -> None:
        if self.on_close:
            self.on_close()


class _ReplayFyersTransport:
    """Fake FYERS v3 venue capturing all REST requests and broadcasting WS updates."""

    def __init__(self, *, available_funds: float = 171.60) -> None:
        self.available_funds = available_funds
        self.seq = 0
        self.placed_payloads: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []
        self.order_book: list[dict[str, Any]] = []
        self.net_positions: list[dict[str, Any]] = []
        self.sockets: list[_ReplayOrderSocket] = []

    def socket_factory(self, **kwargs: Any) -> _ReplayOrderSocket:
        sock = _ReplayOrderSocket(**kwargs)
        self.sockets.append(sock)
        return sock

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        _ = headers
        if "profile" in url:
            return {"s": "ok", "code": 200, "data": {"fy_id": "XV29244", "name": "Replay"}}
        if "funds" in url:
            return {
                "s": "ok",
                "code": 200,
                "fund_limit": [
                    {"id": 10, "title": "Available Balance", "equityAmount": self.available_funds},
                    {"id": 1, "title": "Total Balance", "equityAmount": self.available_funds},
                ],
            }
        if "positions" in url:
            return {"s": "ok", "code": 200, "netPositions": list(self.net_positions)}
        if "orders" in url:
            return {"s": "ok", "code": 200, "orderBook": list(self.order_book)}
        return {"s": "ok", "code": 200}

    def post_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = headers
        if "margin" in url:
            return {
                "s": "ok",
                "code": 200,
                "data": {"margin_avail": self.available_funds, "margin_new_order": 11.49},
            }
        self.placed_payloads.append(dict(payload))
        self.seq += 1
        oid = f"26112699{1000 + self.seq}"
        row = {
            "id": oid,
            "symbol": payload["symbol"],
            "side": payload["side"],
            "qty": payload["qty"],
            "filledQty": 0,
            "type": payload["type"],
            "limitPrice": payload.get("limitPrice", 0.0),
            "stopPrice": payload.get("stopPrice", 0.0),
            "productType": payload["productType"],
            "status": 6,
            "orderTag": f"1:{payload.get('orderTag', '')}",
            "orderDateTime": "26-Nov-2026 11:15:04",
        }
        self.order_book.append(row)
        return {"s": "ok", "code": 1101, "message": "OK", "id": oid}

    def put_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = url, payload, headers
        return {"s": "ok", "code": 200}

    def delete_json(
        self, url: str, payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _ = url, headers
        oid = str((payload or {}).get("id", "") or "")
        self.cancelled_ids.append(oid)
        for row in self.order_book:
            if str(row.get("id")) == oid:
                row["status"] = 1
        return {"s": "ok", "code": 200, "id": oid, "message": "Cancelled"}

    def emit_order_update(
        self, order_id: str, *, status: int, fill_qty: int = 0, fill_price: float = 0.0
    ) -> None:
        row = next(r for r in self.order_book if str(r["id"]) == order_id)
        prev_filled = int(row.get("filledQty", 0) or 0)
        delta_qty = max(0, int(fill_qty) - prev_filled)
        row["status"] = status
        if fill_qty > 0:
            row["filledQty"] = fill_qty
            row["tradedPrice"] = fill_price
        sym = str(row["symbol"])
        if delta_qty > 0:
            net_delta = delta_qty * int(row["side"])
            pos = next((p for p in self.net_positions if p["symbol"] == sym), None)
            if pos is None:
                self.net_positions.append(
                    {"symbol": sym, "netQty": net_delta, "qty": abs(net_delta)}
                )
            else:
                new_net = int(pos["netQty"]) + net_delta
                pos["netQty"] = new_net
                pos["qty"] = abs(new_net)
        if not self.sockets:
            return
        sock = self.sockets[-1]
        if sock.on_orders is not None:
            sock.on_orders({"orders": dict(row)})
        if delta_qty > 0 and sock.on_trades is not None:
            sock.on_trades(
                {
                    "trades": {
                        "orderNumber": order_id,
                        "tradeNumber": f"TRD-{order_id}",
                        "symbol": sym,
                        "side": row["side"],
                        "tradedQty": delta_qty,
                        "tradePrice": fill_price,
                        "orderTag": row["orderTag"],
                    }
                }
            )


class _FeedQueue:
    capabilities = ("candles", "candle-close")

    def __init__(self) -> None:
        self._items: list[CandleEvent] = []

    def open(self, symbols: tuple[str, ...], timeframe: str) -> None:
        _ = symbols, timeframe

    def feed(self, candle: CandleEvent) -> None:
        self._items.append(candle)

    def poll(self) -> tuple[CandleEvent, ...]:
        drained = tuple(self._items)
        self._items.clear()
        return drained


def _build_adapter(transport: _ReplayFyersTransport) -> FyersSessionAdapter:
    adapter = FyersSessionAdapter(
        app_id="REPLAY01",
        access_token="TOKEN01",
        transport=transport,
        order_socket_factory=transport.socket_factory,
        enable_order_ws=True,
    )
    adapter.connect()
    return adapter


def _to_warmup(symbol: str) -> tuple[Any, ...]:
    """Previous-day close bar delivered via historical warmup (not live feed)."""
    from market import Bar

    ts, o, h, low, c, v = _NOV26_BARS_BY_SYMBOL[symbol][0]
    return (
        Bar(
            symbol=symbol,
            timestamp=ts,
            open=o,
            high=h,
            low=low,
            close=c,
            volume=v,
            bar_size="30m",
        ),
    )


def _to_events(symbol: str) -> list[CandleEvent]:
    return [
        CandleEvent(
            symbol=symbol,
            timestamp=ts,
            seq=idx + 1,
            source="replay",
            open=o,
            high=h,
            low=low,
            close=c,
            volume=v,
            timeframe="30m",
            is_closed=True,
        )
        for idx, (ts, o, h, low, c, v) in enumerate(_NOV26_BARS_BY_SYMBOL[symbol][1:])
    ]


def _obr_live() -> Any:
    inst = ObrC1C4Strategy()
    inst.SUPPORTS_LIVE = True  # type: ignore[attr-defined]
    return inst


def _make_session(
    symbol: str,
    feed: _FeedQueue,
    *,
    shared: tuple[str, ...],
) -> LiveSession:
    session = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=_ALL_LIVE_GATES,
            journal_path=None,
            memory_path=None,
            adapter_name="fyers",
            shared_account_symbols=shared,
        ),
        feed,  # type: ignore[arg-type]
        RiskPolicy(max_order_qty=None, max_position_qty=None),
        request_id=f"replay-{symbol}",
    )
    session.register_strategy("obr-c1c4", "1", _obr_live, StrategyParameters({}))
    report = session.start((symbol,), "30m", {"obr-c1c4": _to_warmup(symbol)})
    assert report.ready, f"Failed to start {symbol}: {report.reasons}"
    session.arm("replay operator confirmation")
    return session


def _journal_kinds(session: LiveSession) -> list[str]:
    return [e.kind for e in session.journal.entries]


def test_nov26_all_22_symbols_full_day_replay_and_sl_protection(monkeypatch: Any) -> None:
    """Replay all 22 configured symbols on 26 Nov candles; verify every symbol outcome."""
    transport = _ReplayFyersTransport(available_funds=171.60)
    adapter = _build_adapter(transport)
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-11-26")
    monkeypatch.setattr(
        "broker.providers.fyers.live_market_data.is_nse_market_open",
        lambda *_a, **_kw: True,
    )

    feeds = {sym: _FeedQueue() for sym in _SYMBOLS}
    sessions = {
        sym: _make_session(
            sym,
            feeds[sym],
            shared=tuple(other for other in _SYMBOLS if other != sym),
        )
        for sym in _SYMBOLS
    }
    bars = {sym: _to_events(sym) for sym in _SYMBOLS}

    # Replay chronologically: 09:15..14:45 IST bars (prior close loaded via warmup)
    entry_fills_done: set[str] = set()
    sl_acked: set[str] = set()
    entry_fill_prices = {
        "NSE:IFCI-EQ": 57.89,
        "NSE:SAGILITY-EQ": 46.46,
        "NSE:VIKRAN-EQ": 49.40,
    }
    sym_from_venue = {
        "NSE:IFCI-EQ": "NSE:IFCI",
        "NSE:SAGILITY-EQ": "NSE:SAGILITY",
        "NSE:VIKRAN-EQ": "NSE:VIKRAN",
        "NSE:ZEEL-EQ": "NSE:ZEEL",
    }
    for bar_idx in range(12):
        now = time.time()
        for sym in _SYMBOLS:
            feeds[sym].feed(bars[sym][bar_idx])
            sessions[sym].step(now)
        # Fill each newly placed SELL entry (now broker-side SL-M type 3,
        # placed at break-candle close) and acknowledge its canonical BUY SL-M.
        new_entries = [
            row
            for row in list(transport.order_book)
            if int(row.get("side", 0)) == -1 and str(row["id"]) not in entry_fills_done
        ]
        for row in new_entries:
            oid = str(row["id"])
            vsym = str(row["symbol"])
            csym = sym_from_venue[vsym]
            fill_qty = int(row["qty"])
            fill_px = entry_fill_prices.get(vsym, float(bars[csym][bar_idx].close))
            transport.emit_order_update(oid, status=2, fill_qty=fill_qty, fill_price=fill_px)
            entry_fills_done.add(oid)
            sessions[csym].step(time.time())
        for row in list(transport.order_book):
            oid = str(row["id"])
            if (
                int(row.get("type", 0)) == 3
                and int(row.get("side", 0)) == 1
                and oid not in sl_acked
            ):
                csym = sym_from_venue[str(row["symbol"])]
                transport.emit_order_update(oid, status=6)
                sl_acked.add(oid)
                sessions[csym].step(time.time())

    # 1. IFCI (qty=1), SAGILITY (qty=2), & VIKRAN (qty=2) placed entry + protective BUY SL-M cleanly
    entries_by_sym = {
        r["symbol"]: r for r in transport.placed_payloads if int(r.get("side", 0)) == -1
    }
    sls_by_sym = {r["symbol"]: r for r in transport.placed_payloads if int(r.get("type", 0)) == 3}
    assert set(entries_by_sym.keys()) == {
        "NSE:IFCI-EQ",
        "NSE:SAGILITY-EQ",
        "NSE:VIKRAN-EQ",
        "NSE:ZEEL-EQ",
    }
    assert set(sls_by_sym.keys()) == {
        "NSE:IFCI-EQ",
        "NSE:SAGILITY-EQ",
        "NSE:VIKRAN-EQ",
        "NSE:ZEEL-EQ",
    }

    assert entries_by_sym["NSE:IFCI-EQ"]["qty"] == 1
    # v5.3.0 SLM entry: STOP_MARKET (type 3) at break close, trigger in
    # stopPrice, limitPrice must be 0.0 per FYERS stop-order contract.
    assert entries_by_sym["NSE:IFCI-EQ"]["type"] == 3
    assert entries_by_sym["NSE:IFCI-EQ"]["stopPrice"] == 57.8
    assert entries_by_sym["NSE:IFCI-EQ"]["limitPrice"] == 0.0
    assert sls_by_sym["NSE:IFCI-EQ"]["qty"] == 1
    assert sls_by_sym["NSE:IFCI-EQ"]["stopPrice"] == 58.40

    assert entries_by_sym["NSE:SAGILITY-EQ"]["qty"] == 2
    assert sls_by_sym["NSE:SAGILITY-EQ"]["qty"] == 2
    assert sls_by_sym["NSE:SAGILITY-EQ"]["stopPrice"] == 46.82

    assert entries_by_sym["NSE:VIKRAN-EQ"]["qty"] == 2
    assert sls_by_sym["NSE:VIKRAN-EQ"]["qty"] == 2
    assert sls_by_sym["NSE:VIKRAN-EQ"]["stopPrice"] == 49.77

    # ZEEL: budget 1.0296 / (66.17 - 65.75) = 2.45 -> qty 2, trigger = break low.
    assert entries_by_sym["NSE:ZEEL-EQ"]["qty"] == 2
    assert entries_by_sym["NSE:ZEEL-EQ"]["type"] == 3
    assert entries_by_sym["NSE:ZEEL-EQ"]["stopPrice"] == 65.75
    assert entries_by_sym["NSE:ZEEL-EQ"]["limitPrice"] == 0.0
    assert sls_by_sym["NSE:ZEEL-EQ"]["qty"] == 2
    assert sls_by_sym["NSE:ZEEL-EQ"]["stopPrice"] == 66.17

    for csym in ("NSE:IFCI", "NSE:SAGILITY", "NSE:VIKRAN", "NSE:ZEEL"):
        kinds = _journal_kinds(sessions[csym])
        assert "SIGNAL_GENERATED" in kinds, csym
        assert "RISK_VALIDATED" in kinds, csym
        assert "RISK_APPROVED" in kinds, csym
        assert "ORDER_SUBMITTED" in kinds, csym
        assert "RISK_DENIED" not in kinds, csym
        assert sessions[csym]._stop_protection[csym]["state"] == "WORKING", csym
        assert sessions[csym]._sl_attention == set(), csym

    # Cross-session reconciliation stays CLEAN across all 22 sibling sessions
    for sym, sess in sessions.items():
        recon = sess.reconcile_now()
        assert not recon.blocks_live, f"{sym} blocked reconciliation: {recon.verdict().reasons}"

    # 3. Five signals blocked by ₹1.0296 per-trade budget at ₹171.60 available funds
    # (AVANTIFEED is NOT one of them any more: its pending SLM never fills -
    # a later bar touches ref_high first and invalidates it, see section 4.)
    for sym in (
        "NSE:RAILTEL",
        "NSE:CRAMC",
        "NSE:DREDGECORP",
        "NSE:KAYNES",
        "NSE:NOCIL",
    ):
        kinds = _journal_kinds(sessions[sym])
        assert "SIGNAL_GENERATED" in kinds, sym
        denied = [
            e.payload["reasons"] for e in sessions[sym].journal.entries if e.kind == "RISK_DENIED"
        ]
        assert denied and ["RISK_BUDGET_TOO_SMALL_FOR_ONE_SHARE"] in denied, sym

    # 4. ZEEL deferred fill: 10:45 break arms SLM @ 65.75 (H=66.17 == RefH does
    # NOT break it: break needs H > RefH); 11:15 low 65.77 misses the trigger;
    # 11:45 low 65.65 fills - no same-bar entry+SL round trip is suppressed
    # because the entry itself is deferred to a subsequent bar.
    assert "SIGNAL_GENERATED" in _journal_kinds(sessions["NSE:ZEEL"])
    # AVANTIFEED: pending SLM armed on the break candle, then a subsequent bar
    # touches ref_high before any bar reaches the trigger -> cancelled, no signal.
    assert "SIGNAL_GENERATED" not in _journal_kinds(sessions["NSE:AVANTIFEED"])

    # 5. Remaining 12 symbols produce zero signals and zero orders
    for sym in (
        "NSE:WAAREERTL",
        "NSE:KEC",
        "NSE:ROUTE",
        "NSE:SCI",
        "NSE:MOIL",
        "NSE:LXCHEM",
        "NSE:DAMCAPITAL",
        "NSE:JSWCEMENT",
        "NSE:TEXRAIL",
        "NSE:DCW",
        "NSE:JINDWORLD",
        "NSE:NETWEB",
    ):
        assert "SIGNAL_GENERATED" not in _journal_kinds(sessions[sym]), sym

    # 6. 15:15 IST candle triggers OBR time-exit for all 4 open shorts -> flatten & cancel SL
    now = time.time()
    for sym in _SYMBOLS:
        feeds[sym].feed(bars[sym][12])
        sessions[sym].step(now)
    exit_reqs = {
        r["symbol"]: r
        for r in transport.placed_payloads
        if int(r.get("type", 0)) in (1, 2) and int(r.get("side", 0)) == 1
    }
    assert set(exit_reqs.keys()) == {
        "NSE:IFCI-EQ",
        "NSE:SAGILITY-EQ",
        "NSE:VIKRAN-EQ",
        "NSE:ZEEL-EQ",
    }
    assert exit_reqs["NSE:IFCI-EQ"]["qty"] == 1
    assert exit_reqs["NSE:SAGILITY-EQ"]["qty"] == 2
    assert exit_reqs["NSE:VIKRAN-EQ"]["qty"] == 2
    assert exit_reqs["NSE:ZEEL-EQ"]["qty"] == 2

    sl_oids = {
        str(r["id"])
        for r in transport.order_book
        if int(r.get("type", 0)) == 3 and int(r.get("side", 0)) == 1
    }
    for row in list(transport.order_book):
        if int(row.get("type", 0)) in (1, 2) and int(row.get("side", 0)) == 1:
            csym = sym_from_venue[str(row["symbol"])]
            transport.emit_order_update(
                str(row["id"]),
                status=2,
                fill_qty=int(row["qty"]),
                fill_price=float(bars[csym][12].close),
            )
            sessions[csym].step(time.time())
    # Bounded settle: deferred SL clears retry on following steps (real
    # ticks keep arriving in production). Step each traded session up to
    # 3 more times so ack/cancel evidence can land deterministically.
    for _ in range(3):
        for csym in ("NSE:IFCI", "NSE:SAGILITY", "NSE:VIKRAN", "NSE:ZEEL"):
            sessions[csym].step(time.time())
    assert sl_oids.issubset(set(transport.cancelled_ids))
    for csym in ("NSE:IFCI", "NSE:SAGILITY", "NSE:VIKRAN", "NSE:ZEEL"):
        assert sessions[csym].ledger.position(csym).flat
        assert sessions[csym]._stop_protection == {}
        assert "SL_CLEARED" in _journal_kinds(sessions[csym])


def test_nov26_midday_restart_requires_consent_and_adopts_open_ifci_sl(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Mid-day restart holds consent gate (AWAITING_OPERATOR) and adopts/re-arms IFCI SL."""
    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    persisted = {
        "config": {
            "strategy_name": "OBR C1C4",
            "symbols": list(_SYMBOLS),
            "timeframe": "30m",
            "mode": "LIVE",
            "quantity": 1.0,
            "capital": 171.60,
        },
        "desired_state": {
            "status": "RUNNING",
            "armed": True,
            "mode": "LIVE",
            "strategy_name": "OBR C1C4",
            "symbols": list(_SYMBOLS),
            "timeframe": "30m",
        },
        "session_timing": {"status": "RUNNING"},
    }
    (live_dir / "live_session.json").write_text(json.dumps(persisted), encoding="utf-8")

    svc = LiveTradingService(data_dir=tmp_path)
    recovery = svc.recovery_status()
    assert svc.status == "STOPPED"
    assert svc.armed is False
    assert svc.is_live_confirmed() is False
    assert recovery["phase"] == "AWAITING_OPERATOR"
    assert recovery["operator_authorization_required"] is True

    # Mid-day session recovery on NSE:IFCI after 12:18 IST restart
    transport = _ReplayFyersTransport(available_funds=171.60)
    adapter = _build_adapter(transport)
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    monkeypatch.setattr("execution.runtime.session.ist_session_date", lambda: "2026-11-26")
    monkeypatch.setattr(
        "broker.providers.fyers.live_market_data.is_nse_market_open",
        lambda *_a, **_kw: True,
    )

    feed1 = _FeedQueue()
    s1 = _make_session("NSE:IFCI", feed1, shared=())
    for b in _to_events("NSE:IFCI")[:5]:  # morning bars up to 11:45
        feed1.feed(b)
        s1.step(time.time())
    transport.emit_order_update(
        str(transport.order_book[0]["id"]), status=2, fill_qty=1, fill_price=57.89
    )
    s1.step(time.time())
    assert len(transport.placed_payloads) == 2
    cp = s1.checkpoint()

    # Restart with working SL present -> adopts cleanly without duplicate SL
    adapter2 = _build_adapter(transport)
    for cid, oid in adapter._seen_client_ids.items():
        adapter2._seen_client_ids[cid] = oid
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter2, ExecutionMode.LIVE, ()),
    )
    s2 = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=_ALL_LIVE_GATES,
            journal_path=None,
            memory_path=None,
            adapter_name="fyers",
        ),
        _FeedQueue(),  # type: ignore[arg-type]
        RiskPolicy(max_order_qty=None, max_position_qty=None),
    )
    s2.register_strategy("obr-c1c4", "1", _obr_live, StrategyParameters({}))
    s2.recover(cp)
    assert s2.start(("NSE:IFCI",), "30m").ready
    assert not s2.reconciliation.blocks_live
    assert len(transport.placed_payloads) == 2
    assert s2._stop_protection["NSE:IFCI"]["state"] == "WORKING"

    # Restart with SL absent/cancelled on FYERS -> re-arms BUY SL-M @ 58.40
    transport.order_book[1]["status"] = 1
    adapter3 = _build_adapter(transport)
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter3, ExecutionMode.LIVE, ()),
    )
    s3 = LiveSession(
        SessionConfig(
            mode=ExecutionMode.LIVE,
            gates=_ALL_LIVE_GATES,
            journal_path=None,
            memory_path=None,
            adapter_name="fyers",
        ),
        _FeedQueue(),  # type: ignore[arg-type]
        RiskPolicy(max_order_qty=None, max_position_qty=None),
    )
    s3.register_strategy("obr-c1c4", "1", _obr_live, StrategyParameters({}))
    s3.recover(cp)
    assert s3.start(("NSE:IFCI",), "30m").ready
    assert len(transport.placed_payloads) == 3
    rearmed = transport.placed_payloads[2]
    assert rearmed["symbol"] == "NSE:IFCI-EQ"
    assert rearmed["side"] == 1
    assert rearmed["type"] == 3
    assert rearmed["stopPrice"] == 58.40


def test_nov26_nocil_late_recovery_catchup_expires_post_close(monkeypatch: Any) -> None:
    """NSE:NOCIL catch-up replay at 20:59 IST detects 10:45 SELL and expires safely."""
    transport = _ReplayFyersTransport(available_funds=171.60)
    adapter = _build_adapter(transport)
    monkeypatch.setattr(
        "execution.runtime.session.resolve_broker",
        lambda *_a, **_kw: (adapter, ExecutionMode.LIVE, ()),
    )
    monkeypatch.setattr(
        "broker.providers.fyers.live_market_data.is_nse_market_open",
        lambda *_a, **_kw: True,
    )
    from market import Bar as MktBar

    s = _make_session("NSE:NOCIL", _FeedQueue(), shared=())
    bars = tuple(
        MktBar(
            symbol="NSE:NOCIL",
            timestamp=ts,
            open=o,
            high=h,
            low=low,
            close=c,
            volume=v,
            bar_size="30m",
        )
        for ts, o, h, low, c, v in _NOV26_BARS_BY_SYMBOL["NSE:NOCIL"]
    )
    late_epoch = datetime.datetime(2026, 11, 26, 20, 59, 54, tzinfo=IST).timestamp()
    s.catchup_session_candles(bars, now_epoch=late_epoch, current_quote=135.2)

    kinds = _journal_kinds(s)
    assert "RECOVERED_SIGNAL_DETECTED" in kinds
    assert "SIGNAL_EXPIRED" in kinds
    assert transport.placed_payloads == []
    _ = to_broker_tag, tag_registry
