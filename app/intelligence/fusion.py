"""Tradosphere Intelligence Fusion Layer.

Consumes outputs from SMC, Market Structure, Volume, and Order Flow and
produces a structured, auditable IntelligenceReport.

Scoring (H2):
    Replaces single uncalibrated `confidence_score` with three measures:
      - directional_score in [-1, 1]
      - evidence_strength in [0, 1]
      - conflict_ratio in [0, 1]
    None is a calibrated probability.

Evidence deduplication (H3, H4):
    - Each item is keyed by an event id; no item contributes twice to the
      same bucket.
    - Regime vs CHoCH vs BOS are counted as ONE structural signal per
      timeframe (CHoCH wins; else BOS; else plain regime label).
    - The synthetic "bull_bear_evidence_both_present" conflict is removed;
      the presence of both bullish and bearish lists is self-evident.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone

from app.intelligence.market_structure import align_timeframes, build_snapshot
from app.intelligence.order_flow import build_order_flow_report
from app.intelligence.schemas import (
    Bias,
    IntelligenceReport,
    IntelligenceScores,
    MarketStructureSnapshot,
    OrderFlowReport,
    SetupCandidate,
    SMCReport,
    VolumeReport,
)
from app.intelligence.smc import build_smc_report
from app.intelligence.volume import build_volume_report
from app.market_data.normalizer import NormalizedCandle, SupportedResolution

# Per-timeframe maximum staleness defaults (seconds). Values mirror candle
# duration × 3 so "stale" means ~3 missed bars.
_TF_STALENESS_SECONDS: dict[SupportedResolution, float] = {
    "5m": 900.0,
    "15m": 2700.0,
    "1h": 10800.0,
    "4h": 43200.0,
}

_EVIDENCE_SATURATION = 8  # saturation constant K for evidence_strength

SCORES_METHODOLOGY = (
    "directional_score = (bullish - bearish) / max(bullish + bearish, 1); "
    "evidence_strength = min(1, (bullish + bearish) / K), K = "
    f"{_EVIDENCE_SATURATION}; "
    "conflict_ratio = conflicts / max(bullish + bearish + conflicts, 1). "
    "NONE of these is a calibrated probability. Out-of-sample calibration is "
    "required before any of them may be interpreted as an expected win rate."
)


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 9)


def _collect_evidence(
    structure: dict[SupportedResolution, MarketStructureSnapshot],
    smc: dict[SupportedResolution, SMCReport],
    volume: dict[SupportedResolution, VolumeReport],
    order_flow: dict[SupportedResolution, OrderFlowReport],
) -> tuple[list[str], list[str], list[str]]:
    bullish: list[str] = []
    bearish: list[str] = []
    conflicts: list[str] = []
    bull_keys: set[str] = set()
    bear_keys: set[str] = set()

    def add_bull(tag: str, key: str) -> None:
        if key in bull_keys:
            return
        bull_keys.add(key)
        bullish.append(tag)

    def add_bear(tag: str, key: str) -> None:
        if key in bear_keys:
            return
        bear_keys.add(key)
        bearish.append(tag)

    # Structural evidence: ONE signal per timeframe (H4).
    for tf, snap in structure.items():
        chosen: str | None = None
        direction: str | None = None
        if snap.last_choch is not None:
            chosen = f"choch:{snap.last_choch.event_id}"
            direction = snap.last_choch.direction
        elif snap.last_bos is not None:
            chosen = f"bos:{snap.last_bos.event_id}"
            direction = snap.last_bos.direction
        elif snap.regime in ("bullish", "bearish"):
            chosen = f"regime:{tf}"
            direction = snap.regime
        if chosen and direction == "bullish":
            add_bull(f"structure[{tf}]=bullish", chosen)
        elif chosen and direction == "bearish":
            add_bear(f"structure[{tf}]=bearish", chosen)

    for tf, rep in smc.items():
        for sweep in rep.liquidity_sweeps[-3:]:
            key = f"sweep:{tf}:{sweep.sweep_candle_timestamp.isoformat()}"
            tag = f"sweep[{tf}]={sweep.direction}"
            if sweep.direction == "bullish":
                add_bull(tag, key)
            else:
                add_bear(tag, key)
        for ob in rep.order_blocks:
            if ob.invalidated or ob.mitigated:
                continue
            key = f"ob:{ob.block_id}"
            tag = f"order_block[{tf}]={ob.direction}"
            if ob.direction == "bullish":
                add_bull(tag, key)
            else:
                add_bear(tag, key)

    for tf, rep in volume.items():
        snap = structure.get(tf)
        if snap is None:
            continue
        if rep.volume_expansion == "expanding":
            key = f"vol_expand:{tf}"
            if snap.regime == "bullish":
                add_bull(f"volume_expanding[{tf}]_regime_bull", key)
            elif snap.regime == "bearish":
                add_bear(f"volume_expanding[{tf}]_regime_bear", key)
        elif rep.volume_expansion == "contracting":
            if snap.regime == "bullish":
                conflicts.append(f"volume_contracting_while_bull[{tf}]")
            elif snap.regime == "bearish":
                conflicts.append(f"volume_contracting_while_bear[{tf}]")

    # Order flow (Task 27A): per-timeframe reports are measured over NESTED,
    # overlapping trailing windows of one trade tape, so they are not
    # independent observations.  Reports with an identical measurement
    # fingerprint (same buy/sell/delta/cvd/book values) are the SAME underlying
    # evidence and are counted ONCE, tagged with every timeframe that carries
    # it.  Reports with genuinely different measurements (different windows
    # that disagree or agree on different numbers) remain separate evidence, so
    # legitimate multi-horizon agreement is preserved.  Unavailable / partial
    # reports (no trade prints, insufficient history) contribute nothing.
    groups: dict[tuple, tuple[str, list[str]]] = {}
    for tf, rep in order_flow.items():
        if rep.aggressive_pressure not in ("buy", "sell"):
            continue
        if not rep.availability.trade_prints or rep.delta is None:
            continue  # missing evidence is never positive confirmation
        fp = (
            rep.aggressive_pressure,
            _r(rep.buy_volume), _r(rep.sell_volume), _r(rep.delta), _r(rep.cvd),
            _r(rep.book_imbalance),
        )
        groups.setdefault(fp, (rep.aggressive_pressure, []))[1].append(tf)
    for fp, (pressure, tfs) in groups.items():
        label = "+".join(tfs)
        key = f"of:{fp}"
        if pressure == "buy":
            add_bull(f"of_pressure[{label}]=buy", key)
        else:
            add_bear(f"of_pressure[{label}]=sell", key)

    return bullish, bearish, conflicts


def _compute_scores(bullish: int, bearish: int, conflicts: int) -> IntelligenceScores:
    directed_total = max(bullish + bearish, 1)
    full_total = max(bullish + bearish + conflicts, 1)
    directional = (bullish - bearish) / directed_total if bullish + bearish > 0 else 0.0
    strength = min(1.0, (bullish + bearish) / _EVIDENCE_SATURATION)
    conflict_r = conflicts / full_total
    return IntelligenceScores(
        directional_score=max(-1.0, min(1.0, directional)),
        evidence_strength=strength,
        conflict_ratio=conflict_r,
        methodology=SCORES_METHODOLOGY,
    )


def _derive_bias(bullish: int, bearish: int) -> Bias:
    if bullish > 0 and bearish == 0:
        return "bullish"
    if bearish > 0 and bullish == 0:
        return "bearish"
    if bullish == 0 and bearish == 0:
        return "undetermined"
    return "mixed"


def _per_tf_freshness(
    candles_by_tf: dict[SupportedResolution, Sequence[NormalizedCandle]],
    now: datetime,
) -> dict[SupportedResolution, float]:
    out: dict[SupportedResolution, float] = {}
    for tf, cs in candles_by_tf.items():
        if not cs:
            continue
        out[tf] = (now - cs[-1].close_time).total_seconds()
    return out


def _derive_setup_candidates(
    primary_tf: SupportedResolution,
    structure: MarketStructureSnapshot | None,
    smc_report: SMCReport | None,
    bias: Bias,
) -> tuple[list[SetupCandidate], list[str]]:
    candidates: list[SetupCandidate] = []
    invalidations: list[str] = []
    if structure is None or smc_report is None:
        return candidates, invalidations
    if bias not in ("bullish", "bearish"):
        return candidates, invalidations

    direction = "bullish" if bias == "bullish" else "bearish"
    # B3 fix: exclude BOTH mitigated AND invalidated order blocks.
    unmitigated = [
        ob
        for ob in smc_report.order_blocks
        if ob.direction == direction and not ob.invalidated and not ob.mitigated
    ]
    if not unmitigated:
        return candidates, invalidations
    ob = unmitigated[-1]
    inval = ob.zone_low if direction == "bullish" else ob.zone_high
    invalidations.append(f"close_beyond_order_block[{primary_tf}]@{inval:.6f}")
    candidates.append(
        SetupCandidate(
            direction=direction,  # type: ignore[arg-type]
            rationale=[
                f"structure[{primary_tf}]={structure.regime}",
                f"unmitigated_order_block[{primary_tf}]",
            ],
            entry_hint_low=ob.zone_low,
            entry_hint_high=ob.zone_high,
            invalidation_price=inval,
            anchor_event_id=ob.break_event_id,
        )
    )
    return candidates, invalidations


def build_intelligence(
    instrument: str,
    primary_timeframe: SupportedResolution,
    candles_by_tf: dict[SupportedResolution, Sequence[NormalizedCandle]],
    *,
    order_flow_by_tf: dict[SupportedResolution, OrderFlowReport] | None = None,
    min_candles_per_tf: int = 30,
    per_tf_staleness_seconds: dict[SupportedResolution, float] | None = None,
    now: datetime | None = None,
) -> IntelligenceReport:
    """Build the fused intelligence report."""
    now = now or datetime.now(timezone.utc)
    quality_issues: list[str] = []
    no_trade: list[str] = []
    tf_staleness = {**_TF_STALENESS_SECONDS, **(per_tf_staleness_seconds or {})}

    smc_by_tf: dict[SupportedResolution, SMCReport] = {}
    structure_by_tf: dict[SupportedResolution, MarketStructureSnapshot] = {}
    volume_by_tf: dict[SupportedResolution, VolumeReport] = {}
    of_by_tf: dict[SupportedResolution, OrderFlowReport] = {}

    for tf, candles in candles_by_tf.items():
        if not candles or len(candles) < min_candles_per_tf:
            quality_issues.append(
                f"insufficient_candles[{tf}]={len(candles) if candles else 0}"
            )
            continue
        smc_rep = build_smc_report(candles, timeframe=tf)
        smc_by_tf[tf] = smc_rep
        structure_by_tf[tf] = build_snapshot(
            smc_rep.swings, smc_rep.structure_events, timeframe=tf
        )
        volume_by_tf[tf] = build_volume_report(candles, timeframe=tf)
        if order_flow_by_tf and tf in order_flow_by_tf:
            of_by_tf[tf] = order_flow_by_tf[tf]
        else:
            of_by_tf[tf] = build_order_flow_report(timeframe=tf)

    per_tf_fresh = _per_tf_freshness(candles_by_tf, now)
    overall_fresh: float | None = None
    data_ok = True

    if not per_tf_fresh:
        data_ok = False
        quality_issues.append("no_candles_available")
    else:
        for tf, age in per_tf_fresh.items():
            # H5 future-candle detection:
            if age < 0:
                data_ok = False
                quality_issues.append(f"future_dated_candle[{tf}]={age:.0f}")
            elif age > tf_staleness.get(tf, 3600.0):
                data_ok = False
                quality_issues.append(f"stale_data[{tf}]_seconds={age:.0f}")
        overall_fresh = min(per_tf_fresh.values())

    if primary_timeframe not in smc_by_tf:
        data_ok = False
        quality_issues.append(f"primary_timeframe_not_available:{primary_timeframe}")

    bullish, bearish, conflicts = _collect_evidence(
        structure_by_tf, smc_by_tf, volume_by_tf, of_by_tf
    )
    bias = _derive_bias(len(bullish), len(bearish))
    regime = (
        structure_by_tf[primary_timeframe].regime
        if primary_timeframe in structure_by_tf
        else "undetermined"
    )
    alignment = align_timeframes(structure_by_tf)
    if alignment == "mixed":
        conflicts.append("multi_timeframe_structure_mixed")

    scores = _compute_scores(len(bullish), len(bearish), len(conflicts))

    candidates: list[SetupCandidate] = []
    invalidations: list[str] = []
    if data_ok:
        candidates, invalidations = _derive_setup_candidates(
            primary_timeframe,
            structure_by_tf.get(primary_timeframe),
            smc_by_tf.get(primary_timeframe),
            bias,
        )
    else:
        no_trade.append("data_quality_gate_failed")
    if bias == "undetermined":
        no_trade.append("no_directional_bias")
    if alignment == "mixed":
        no_trade.append("multi_timeframe_conflict")

    return IntelligenceReport(
        instrument=instrument,
        primary_timeframe=primary_timeframe,
        generated_at=now,
        regime=regime,
        directional_bias=bias,
        structure=structure_by_tf,
        smc=smc_by_tf,
        volume=volume_by_tf,
        order_flow=of_by_tf,
        bullish_evidence=bullish,
        bearish_evidence=bearish,
        conflicting_evidence=conflicts,
        signal_freshness_seconds=overall_fresh,
        per_timeframe_freshness_seconds=per_tf_fresh,
        data_quality_ok=data_ok,
        data_quality_issues=quality_issues,
        setup_candidates=candidates,
        invalidation_conditions=invalidations,
        no_trade_reasons=no_trade,
        scores=scores,
    )
