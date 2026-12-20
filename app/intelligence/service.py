"""Read-only assembly of the fused intelligence report (shared by the HTTP API and
the strategy-annotation adapter).  Performs no I/O beyond reading in-memory
candle buffers and the live order-flow service; it cannot place orders.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast

from app.intelligence.fusion import build_intelligence
from app.intelligence.schemas import IntelligenceReport, OrderFlowReport
from app.market_data.normalizer import NormalizedCandle, SupportedResolution

SUPPORTED_TIMEFRAMES: tuple[SupportedResolution, ...] = ("4h", "1h", "15m", "5m")


class CandleFetchError(RuntimeError):
    def __init__(self, timeframe: str, cause: Exception) -> None:
        super().__init__(f"candle_fetch_failed:{timeframe}:{cause}")
        self.timeframe = timeframe


def build_report(
    stream: Any,
    live_order_flow: Any | None,
    symbol: str,
    primary_timeframe: SupportedResolution = "15m",
    now: datetime | None = None,
) -> IntelligenceReport:
    now = now or datetime.now(timezone.utc)
    candles_by_tf: dict[SupportedResolution, list[NormalizedCandle]] = {}
    for tf in SUPPORTED_TIMEFRAMES:
        try:
            buffered = stream.get_confirmed_candles(symbol, tf)
        except Exception as exc:
            raise CandleFetchError(tf, exc) from exc
        candles_by_tf[tf] = list(cast(list, buffered) or [])
    order_flow_by_tf: dict[SupportedResolution, OrderFlowReport] | None = None
    if live_order_flow is not None:
        order_flow_by_tf = {
            tf: live_order_flow.report(symbol, timeframe=tf, now=now) for tf in SUPPORTED_TIMEFRAMES
        }
    return build_intelligence(
        instrument=symbol,
        primary_timeframe=primary_timeframe,
        candles_by_tf=candles_by_tf,
        order_flow_by_tf=order_flow_by_tf,
        now=now,
    )
