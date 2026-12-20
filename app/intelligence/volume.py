"""Volume intelligence engine.

Builds an approximate volume-at-price profile from OHLCV candles, together
with POC, VAH, VAL, HVN/LVN, RVOL, anomaly flags, and direction-agnostic
volume expansion (renamed from "confirmation" per audit M6 — fusion is the
place to reconcile expansion against regime).

Price-allocation methodology (OHLCV only):
    Each candle's volume is distributed UNIFORMLY across the bins its
    [low, high] range covers. Approximation, not exact tape.

Value area:
    70% of total volume, expanded outward from POC one bin at a time, each
    step choosing the higher-volume neighbor. Differs from strict TPO pair-
    expansion but is deterministic and documented.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from statistics import mean, pstdev
from typing import Literal

from app.intelligence.schemas import VolumeNode, VolumeProfile, VolumeReport
from app.market_data.normalizer import NormalizedCandle, SupportedResolution


def build_profile_from_candles(
    candles: Sequence[NormalizedCandle],
    *,
    bin_count: int = 24,
    value_area_pct: float = 0.70,
) -> VolumeProfile:
    if bin_count < 2:
        raise ValueError("bin_count must be >= 2")
    if not (0.0 < value_area_pct < 1.0):
        raise ValueError("value_area_pct must be in (0, 1)")
    if not candles:
        return VolumeProfile(method="ohlcv_uniform", bin_count=bin_count, nodes=[])

    lo = min(c.low for c in candles)
    hi = max(c.high for c in candles)
    if hi <= lo:
        return VolumeProfile(method="ohlcv_uniform", bin_count=bin_count, nodes=[])

    width = (hi - lo) / bin_count
    bins = [0.0] * bin_count

    for c in candles:
        if c.volume <= 0 or c.high <= c.low:
            continue
        start_bin = max(0, int((c.low - lo) / width))
        end_bin = min(bin_count - 1, int((c.high - lo) / width))
        span = end_bin - start_bin + 1
        if span <= 0:
            continue
        share = c.volume / span
        for b in range(start_bin, end_bin + 1):
            bins[b] += share

    nodes = [
        VolumeNode(
            price_low=lo + i * width,
            price_high=lo + (i + 1) * width,
            volume=bins[i],
        )
        for i in range(bin_count)
    ]
    total = sum(bins)
    if total <= 0:
        return VolumeProfile(method="ohlcv_uniform", bin_count=bin_count, nodes=nodes)

    poc_idx = max(range(bin_count), key=lambda i: bins[i])
    target = total * value_area_pct
    covered = bins[poc_idx]
    lo_i = hi_i = poc_idx
    while covered < target and (lo_i > 0 or hi_i < bin_count - 1):
        left = bins[lo_i - 1] if lo_i > 0 else -1.0
        right = bins[hi_i + 1] if hi_i < bin_count - 1 else -1.0
        if right >= left and hi_i < bin_count - 1:
            hi_i += 1
            covered += bins[hi_i]
        elif lo_i > 0:
            lo_i -= 1
            covered += bins[lo_i]
        else:
            break

    val = nodes[lo_i].price_low
    vah = nodes[hi_i].price_high
    poc = (nodes[poc_idx].price_low + nodes[poc_idx].price_high) / 2.0

    avg = mean(bins)
    sd = pstdev(bins) if len(bins) > 1 else 0.0
    hvn = [n for n, v in zip(nodes, bins) if v >= avg + sd and v > 0]
    lvn = [n for n, v in zip(nodes, bins) if v <= max(0.0, avg - sd)]

    return VolumeProfile(
        method="ohlcv_uniform",
        bin_count=bin_count,
        nodes=nodes,
        poc=poc,
        vah=vah,
        val=val,
        hvn=hvn,
        lvn=lvn,
        total_volume=total,
        value_area_volume=covered,
    )


def compute_rvol(
    candles: Sequence[NormalizedCandle], *, lookback: int = 20
) -> float | None:
    if len(candles) < lookback + 1:
        return None
    prior = [c.volume for c in candles[-lookback - 1 : -1]]
    base = mean(prior) if prior else 0.0
    if base <= 0:
        return None
    return candles[-1].volume / base


def detect_anomalies(
    candles: Sequence[NormalizedCandle],
    *,
    lookback: int = 50,
    z_threshold: float = 2.5,
) -> list[datetime]:
    out: list[datetime] = []
    if len(candles) < lookback + 1:
        return out
    for i in range(lookback, len(candles)):
        window = [c.volume for c in candles[i - lookback : i]]
        m = mean(window)
        s = pstdev(window)
        if s <= 0:
            # Degenerate flat-volume window: flag only an unambiguous spike
            # (current bar strictly greater than the constant baseline).
            if m > 0 and candles[i].volume > m:
                out.append(candles[i].timestamp)
            continue
        z = (candles[i].volume - m) / s
        if z >= z_threshold:
            out.append(candles[i].timestamp)
    return out


def classify_volume_expansion(
    candles: Sequence[NormalizedCandle],
    *,
    lookback: int = 10,
) -> Literal["expanding", "contracting", "neutral", "insufficient"]:
    """Direction-agnostic: is recent-window mean volume above prior-window mean?

    Returns `insufficient` if there isn't enough history for BOTH windows.
    """
    if len(candles) < 2 * lookback:
        return "insufficient"
    recent_vol = mean(c.volume for c in candles[-lookback:])
    prior_vol = mean(c.volume for c in candles[-2 * lookback : -lookback])
    if prior_vol <= 0:
        return "insufficient"
    if recent_vol > prior_vol * 1.05:
        return "expanding"
    if recent_vol < prior_vol * 0.95:
        return "contracting"
    return "neutral"


def build_volume_report(
    candles: Sequence[NormalizedCandle],
    *,
    timeframe: SupportedResolution,
    bin_count: int = 24,
    rvol_lookback: int = 20,
) -> VolumeReport:
    notes: list[str] = []
    profile = build_profile_from_candles(candles, bin_count=bin_count)
    rvol = compute_rvol(candles, lookback=rvol_lookback)
    anomalies = detect_anomalies(candles)
    expansion = classify_volume_expansion(candles)
    if profile.total_volume <= 0:
        notes.append("zero_total_volume")
    notes.append("profile_methodology:ohlcv_uniform_allocation_approximation")
    notes.append("value_area_algorithm:single_bin_higher_neighbor_expansion")
    notes.append("hvn_lvn_threshold:mean_plus_minus_stdev")
    return VolumeReport(
        timeframe=timeframe,
        profile=profile,
        rvol=rvol,
        rvol_lookback=rvol_lookback,
        anomalies=anomalies,
        volume_expansion=expansion,
        notes=notes,
    )
