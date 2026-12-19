"""Read-only HTTP surface for Tradosphere Core Intelligence.

Authentication and rate-limiting are enforced by the application-level
`_security_boundary` middleware in `app/main.py` — the same path every other
protected router goes through. This router performs NO order placement and
cannot bypass risk controls.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import cast

from fastapi import APIRouter, HTTPException, Query, Request

from app.intelligence.fusion import build_intelligence
from app.intelligence.schemas import IntelligenceReport, OrderFlowReport
from app.market_data.normalizer import NormalizedCandle, SupportedResolution

router = APIRouter(tags=["intelligence"])

_SUPPORTED_TFS: tuple[SupportedResolution, ...] = ("4h", "1h", "15m", "5m")


def _service_from_request(request: Request):
    service = getattr(request.app.state, "market_data_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="market_data_service_unavailable")
    stream = getattr(service, "stream_manager", None)
    if stream is None or not hasattr(stream, "get_confirmed_candles"):
        raise HTTPException(
            status_code=503, detail="market_data_stream_manager_unavailable"
        )
    return service, stream


@router.get("/intelligence/report", response_model=IntelligenceReport)
async def intelligence_report(
    request: Request,
    symbol: str = Query(..., min_length=1, max_length=64),
    primary_timeframe: SupportedResolution = Query("15m"),
) -> IntelligenceReport:
    # H8: primary_timeframe must be inside the configured collection.
    if primary_timeframe not in _SUPPORTED_TFS:
        raise HTTPException(
            status_code=400,
            detail=f"primary_timeframe must be one of {_SUPPORTED_TFS}",
        )

    _service, stream = _service_from_request(request)
    symbol_clean = symbol.strip()
    if not symbol_clean:
        raise HTTPException(status_code=400, detail="symbol_required")

    candles_by_tf: dict[SupportedResolution, list[NormalizedCandle]] = {}
    for tf in _SUPPORTED_TFS:
        try:
            buffered = stream.get_confirmed_candles(symbol_clean, tf)
        except Exception as exc:  # pragma: no cover - defensive
            raise HTTPException(status_code=502, detail=f"candle_fetch_failed:{tf}:{exc}")
        candles_by_tf[tf] = list(cast(list, buffered) or [])

    # Task 25A: pull live Delta order-flow evidence into the fusion layer
    # when the live feed is wired. Falls back to the unavailable-report
    # path inside build_intelligence otherwise — never fabricated.
    now = datetime.now(timezone.utc)
    order_flow_by_tf: dict[SupportedResolution, OrderFlowReport] | None = None
    live_svc = getattr(request.app.state, "live_order_flow_service", None)
    if live_svc is not None:
        order_flow_by_tf = {
            tf: live_svc.report(symbol_clean, timeframe=tf, now=now)
            for tf in _SUPPORTED_TFS
        }

    return build_intelligence(
        instrument=symbol_clean,
        primary_timeframe=primary_timeframe,
        candles_by_tf=candles_by_tf,
        order_flow_by_tf=order_flow_by_tf,
        now=now,
    )
