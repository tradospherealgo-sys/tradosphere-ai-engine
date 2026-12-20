"""Read-only HTTP surface for Tradosphere Core Intelligence.

Authentication and rate-limiting are enforced by the application-level
`_security_boundary` middleware in `app/main.py` — the same path every other
protected router goes through. This router performs NO order placement and
cannot bypass risk controls.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.intelligence.schemas import IntelligenceReport
from app.intelligence.service import SUPPORTED_TIMEFRAMES, CandleFetchError, build_report
from app.market_data.normalizer import SupportedResolution

router = APIRouter(tags=["intelligence"])

_SUPPORTED_TFS = SUPPORTED_TIMEFRAMES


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


@router.get(
    "/intelligence/report",
    response_model=IntelligenceReport,
    responses={
        400: {"description": "primary_timeframe outside supported set, or empty symbol"},
        502: {"description": "candle buffer read failed (candle_fetch_failed:<tf>:...)"},
        503: {"description": "market data service / stream manager unavailable"},
    },
)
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

    live_svc = getattr(request.app.state, "live_order_flow_service", None)
    try:
        return build_report(stream, live_svc, symbol_clean, primary_timeframe)
    except CandleFetchError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
