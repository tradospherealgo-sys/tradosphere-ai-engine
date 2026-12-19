"""Market-structure engine: HH / HL / LH / LL and regime classification.

Based on confirmed pivots from app.strategy.swings; causal ordering only.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from app.intelligence.schemas import (
    MarketStructureLabel,
    MarketStructureSnapshot,
    Regime,
    StructureEvent,
)
from app.market_data.normalizer import SupportedResolution
from app.strategy.schemas import SwingPoint


def label_swings(swings: Sequence[SwingPoint]) -> list[MarketStructureLabel]:
    """Label each swing HH/HL/LH/LL relative to its most recent same-kind peer."""
    ordered = sorted(swings, key=lambda s: s.bar_index)
    labels: list[MarketStructureLabel] = []
    last_high: SwingPoint | None = None
    last_low: SwingPoint | None = None

    for s in ordered:
        if s.kind == "high":
            if last_high is None:
                labels.append(MarketStructureLabel(swing=s, label="initial"))
            else:
                labels.append(
                    MarketStructureLabel(
                        swing=s, label="HH" if s.price > last_high.price else "LH"
                    )
                )
            last_high = s
        else:
            if last_low is None:
                labels.append(MarketStructureLabel(swing=s, label="initial"))
            else:
                labels.append(
                    MarketStructureLabel(
                        swing=s, label="HL" if s.price > last_low.price else "LL"
                    )
                )
            last_low = s
    return labels


def classify_regime(
    labels: Sequence[MarketStructureLabel],
    events: Sequence[StructureEvent],
    *,
    recent_n: int = 4,
) -> Regime:
    """Classify the current regime.

    Rules (deterministic, no probability):
        - If no labels or too few confirmed non-initial labels: undetermined.
        - If the most recent structural event is a CHoCH: regime follows it.
        - Else if BOS events agree in direction and recent HH/HL dominate:
          bullish. Mirror: bearish.
        - Else ranging.
    """
    non_initial = [lb for lb in labels if lb.label != "initial"]
    if len(non_initial) < 2:
        return "undetermined"

    if events:
        last = events[-1]
        if last.kind == "CHoCH":
            return "bullish" if last.direction == "bullish" else "bearish"

    tail = non_initial[-recent_n:]
    bullish_tags = sum(1 for lb in tail if lb.label in ("HH", "HL"))
    bearish_tags = sum(1 for lb in tail if lb.label in ("LL", "LH"))

    if bullish_tags >= 2 and bearish_tags == 0:
        return "bullish"
    if bearish_tags >= 2 and bullish_tags == 0:
        return "bearish"
    if events:
        last_dir = events[-1].direction
        if bullish_tags == bearish_tags:
            return "ranging"
        return "bullish" if bullish_tags > bearish_tags and last_dir == "bullish" else (
            "bearish" if bearish_tags > bullish_tags and last_dir == "bearish" else "ranging"
        )
    return "ranging"


def build_snapshot(
    swings: Sequence[SwingPoint],
    events: Sequence[StructureEvent],
    *,
    timeframe: SupportedResolution,
) -> MarketStructureSnapshot:
    labels = label_swings(swings)
    regime = classify_regime(labels, events)
    last_bos = next((e for e in reversed(events) if e.kind == "BOS"), None)
    last_choch = next((e for e in reversed(events) if e.kind == "CHoCH"), None)
    notes: list[str] = []
    if not swings:
        notes.append("no_confirmed_swings")
    if not events:
        notes.append("no_structural_events")
    return MarketStructureSnapshot(
        timeframe=timeframe,
        regime=regime,
        labels=labels,
        last_bos=last_bos,
        last_choch=last_choch,
        notes=notes,
    )


def align_timeframes(
    snapshots: dict[SupportedResolution, MarketStructureSnapshot],
) -> Literal["bullish", "bearish", "mixed", "undetermined"]:
    """Determine multi-timeframe alignment by majority of non-ranging regimes."""
    regimes = [s.regime for s in snapshots.values()]
    if not regimes or all(r == "undetermined" for r in regimes):
        return "undetermined"
    bull = sum(1 for r in regimes if r == "bullish")
    bear = sum(1 for r in regimes if r == "bearish")
    if bull > 0 and bear == 0:
        return "bullish"
    if bear > 0 and bull == 0:
        return "bearish"
    if bull == 0 and bear == 0:
        return "undetermined"
    return "mixed"
