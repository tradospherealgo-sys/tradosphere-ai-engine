"""Read-only strategy annotation adapter (Task 27A-F).

Attaches a compact *advisory* summary of the fused intelligence report to each
strategy evaluation.  Safety contract (enforced by tests):

* The adapter is a pure observer.  Nothing in the acceptance, risk, alert or
  paper-execution path reads an annotation; it can neither create nor veto,
  resize or accelerate a trade.
* It never raises into the caller: any failure yields an ``unavailable``
  annotation.
* It performs no I/O beyond reading in-memory buffers (see ``service.build_report``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.intelligence.schemas import IntelligenceReport
from app.intelligence.service import build_report
from app.market_data.normalizer import SupportedResolution

Alignment = Literal["supports", "conflicts", "neutral", "unavailable"]

ADVISORY_NOTE = (
    "Advisory annotation only. It does not influence signal acceptance, risk checks or "
    "paper/live execution and is not a calibrated probability."
)


class IntelligenceAnnotation(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    trigger_timeframe: str
    annotated_at: datetime
    setup_direction: str
    alignment: Alignment
    intelligence_bias: str | None = None
    regime: str | None = None
    data_quality_ok: bool | None = None
    no_trade_reasons: list[str] = Field(default_factory=list)
    bullish_evidence_count: int = 0
    bearish_evidence_count: int = 0
    conflicting_evidence_count: int = 0
    order_flow_trade_prints_available: dict[str, bool] = Field(default_factory=dict)
    error: str | None = None
    advisory_only: Literal[True] = True
    note: str = ADVISORY_NOTE


def _alignment(direction: str, bias: str, data_ok: bool) -> Alignment:
    if not data_ok:
        return "unavailable"
    if direction not in ("LONG", "SHORT") or bias not in ("bullish", "bearish"):
        return "neutral"
    if (direction == "LONG") == (bias == "bullish"):
        return "supports"
    return "conflicts"


def annotate_setup(
    symbol: str, trigger_timeframe: str, setup_direction: str, report: IntelligenceReport,
    now: datetime | None = None,
) -> IntelligenceAnnotation:
    return IntelligenceAnnotation(
        symbol=symbol,
        trigger_timeframe=trigger_timeframe,
        annotated_at=now or datetime.now(timezone.utc),
        setup_direction=setup_direction,
        alignment=_alignment(setup_direction, report.directional_bias, report.data_quality_ok),
        intelligence_bias=report.directional_bias,
        regime=report.regime,
        data_quality_ok=report.data_quality_ok,
        no_trade_reasons=list(report.no_trade_reasons),
        bullish_evidence_count=len(report.bullish_evidence),
        bearish_evidence_count=len(report.bearish_evidence),
        conflicting_evidence_count=len(report.conflicting_evidence),
        order_flow_trade_prints_available={
            tf: r.availability.trade_prints for tf, r in report.order_flow.items()
        },
    )


class IntelligenceAnnotator:
    """Builds annotations from lazily resolved stream manager / live order-flow service."""

    def __init__(
        self,
        stream_provider: Callable[[], Any],
        live_order_flow_provider: Callable[[], Any] = lambda: None,
    ) -> None:
        self._stream = stream_provider
        self._live = live_order_flow_provider

    def annotate(
        self, symbol: str, trigger_timeframe: SupportedResolution, setup_direction: str
    ) -> IntelligenceAnnotation:
        now = datetime.now(timezone.utc)
        try:
            report = build_report(self._stream(), self._live(), symbol, trigger_timeframe, now)
            return annotate_setup(symbol, trigger_timeframe, setup_direction, report, now)
        except Exception as exc:  # observer must never disturb the strategy path
            return IntelligenceAnnotation(
                symbol=symbol, trigger_timeframe=trigger_timeframe, annotated_at=now,
                setup_direction=setup_direction, alignment="unavailable", error=type(exc).__name__,
            )
