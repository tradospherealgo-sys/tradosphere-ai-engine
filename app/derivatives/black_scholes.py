"""Pure-Python European Black-Scholes pricing and Greeks engine.

Conventions:
- ``iv`` must be annualized decimal volatility (e.g. 0.65 for 65% annualized IV).
- ``time_to_expiry_years`` is in ACT/365 calendar years (seconds / 31_536_000).
- ``theta_per_day`` divides annual theta by 365.0.
- ``vega_per_1pct`` and ``rho_per_1pct`` report price sensitivity per +1 percentage point
  change (i.e. +0.01 in decimal volatility or risk-free rate).
- Missing or non-positive verified inputs return ``calculation_status="insufficient_inputs"``
  with ``None`` values; values are never fabricated.
"""

from __future__ import annotations

import math
from typing import Literal

from app.derivatives.schemas import OptionGreeksSnapshot

SECONDS_PER_YEAR = 365.0 * 24.0 * 3600.0
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_SQRT_2 = math.sqrt(2.0)


def norm_pdf(x: float) -> float:
    """Standard normal probability density function."""
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def compute_black_scholes_greeks(
    *,
    option_type: Literal["call", "put"],
    spot: float | None,
    strike: float | None,
    time_to_expiry_years: float | None,
    iv: float | None,
    risk_free_rate: float = 0.0,
) -> OptionGreeksSnapshot:
    """Calculate European Black-Scholes price and first/second-order Greeks.

    Returns an insufficient-inputs snapshot with all numerical outputs set to ``None``
    whenever any mandatory market input is absent, non-finite, or non-positive.
    """
    missing: list[str] = []
    if spot is None or not math.isfinite(spot) or spot <= 0.0:
        missing.append("spot_price")
    if strike is None or not math.isfinite(strike) or strike <= 0.0:
        missing.append("strike_price")
    if (
        time_to_expiry_years is None
        or not math.isfinite(time_to_expiry_years)
        or time_to_expiry_years <= 0.0
    ):
        missing.append("time_to_expiry")
    if iv is None or not math.isfinite(iv) or iv <= 0.0:
        missing.append("implied_volatility")
    if not math.isfinite(risk_free_rate):
        missing.append("risk_free_rate")

    if missing:
        return OptionGreeksSnapshot(
            risk_free_rate=risk_free_rate if math.isfinite(risk_free_rate) else None,
            calculation_status="insufficient_inputs",
            missing_inputs=missing,
        )

    assert spot is not None and strike is not None and time_to_expiry_years is not None and iv is not None
    sqrt_t = math.sqrt(time_to_expiry_years)
    vol_sqrt_t = iv * sqrt_t
    if vol_sqrt_t <= 0.0:
        return OptionGreeksSnapshot(
            risk_free_rate=risk_free_rate,
            calculation_status="insufficient_inputs",
            missing_inputs=["implied_volatility"],
        )

    d1 = (math.log(spot / strike) + (risk_free_rate + 0.5 * iv * iv) * time_to_expiry_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    pdf_d1 = norm_pdf(d1)
    disc = math.exp(-risk_free_rate * time_to_expiry_years)

    if option_type == "call":
        cdf_d1 = norm_cdf(d1)
        cdf_d2 = norm_cdf(d2)
        price = spot * cdf_d1 - strike * disc * cdf_d2
        delta = cdf_d1
        annual_theta = (
            -(spot * pdf_d1 * iv) / (2.0 * sqrt_t)
            - risk_free_rate * strike * disc * cdf_d2
        )
        rho = strike * time_to_expiry_years * disc * cdf_d2 / 100.0
    else:
        cdf_neg_d1 = norm_cdf(-d1)
        cdf_neg_d2 = norm_cdf(-d2)
        price = strike * disc * cdf_neg_d2 - spot * cdf_neg_d1
        delta = norm_cdf(d1) - 1.0
        annual_theta = (
            -(spot * pdf_d1 * iv) / (2.0 * sqrt_t)
            + risk_free_rate * strike * disc * cdf_neg_d2
        )
        rho = -strike * time_to_expiry_years * disc * cdf_neg_d2 / 100.0

    gamma = pdf_d1 / (spot * vol_sqrt_t)
    vega_per_1pct = (spot * pdf_d1 * sqrt_t) / 100.0
    theta_per_day = annual_theta / 365.0

    computed_values = (price, delta, gamma, theta_per_day, vega_per_1pct, rho)
    if not all(math.isfinite(val) for val in computed_values):
        return OptionGreeksSnapshot(
            risk_free_rate=risk_free_rate,
            calculation_status="insufficient_inputs",
            missing_inputs=["numerical_stability"],
        )

    return OptionGreeksSnapshot(
        theoretical_price=price,
        delta=delta,
        gamma=gamma,
        theta_per_day=theta_per_day,
        vega_per_1pct=vega_per_1pct,
        rho_per_1pct=rho,
        spot_used=spot,
        iv_used=iv,
        risk_free_rate=risk_free_rate,
        time_to_expiry_years=time_to_expiry_years,
        calculation_status="computed",
        missing_inputs=[],
    )


def solve_implied_volatility(
    *,
    option_type: Literal["call", "put"],
    market_price: float | None,
    spot: float | None,
    strike: float | None,
    time_to_expiry_years: float | None,
    risk_free_rate: float = 0.0,
    min_vol: float = 0.0005,
    max_vol: float = 8.0,
    tolerance: float = 1e-7,
    max_iterations: int = 100,
) -> float | None:
    """Solve European Black-Scholes implied volatility using safeguarded Newton-Raphson + bisection.

    Returns None when market_price violates no-arbitrage bounds, inputs are invalid/expired,
    or the solver cannot converge cleanly within bounds.
    """
    if (
        market_price is None
        or spot is None
        or strike is None
        or time_to_expiry_years is None
        or not all(
            math.isfinite(v) and v > 0.0
            for v in (
                market_price,
                spot,
                strike,
                time_to_expiry_years,
                min_vol,
                max_vol,
                tolerance,
            )
        )
        or min_vol >= max_vol
        or max_iterations < 1
        or not math.isfinite(risk_free_rate)
    ):
        return None

    disc = math.exp(-risk_free_rate * time_to_expiry_years)
    intrinsic = (
        max(0.0, spot - strike * disc)
        if option_type == "call"
        else max(0.0, strike * disc - spot)
    )
    upper_bound = spot if option_type == "call" else strike * disc
    if market_price <= intrinsic + 1e-9 or market_price >= upper_bound - 1e-9:
        return None

    low = min_vol
    high = max_vol
    low_snap = compute_black_scholes_greeks(
        option_type=option_type,
        spot=spot,
        strike=strike,
        time_to_expiry_years=time_to_expiry_years,
        iv=low,
        risk_free_rate=risk_free_rate,
    )
    high_snap = compute_black_scholes_greeks(
        option_type=option_type,
        spot=spot,
        strike=strike,
        time_to_expiry_years=time_to_expiry_years,
        iv=high,
        risk_free_rate=risk_free_rate,
    )
    if (
        low_snap.theoretical_price is None
        or high_snap.theoretical_price is None
        or market_price < low_snap.theoretical_price - 1e-12
        or market_price > high_snap.theoretical_price + 1e-12
    ):
        return None

    if abs(low_snap.theoretical_price - market_price) <= tolerance:
        return low
    if abs(high_snap.theoretical_price - market_price) <= tolerance:
        return high

    # Brenner-Subrahmanyam ATM seed clamped inside verified bracket
    sqrt_t = math.sqrt(time_to_expiry_years)
    seed = math.sqrt(2.0 * math.pi / time_to_expiry_years) * (market_price / spot)
    vol = seed if (math.isfinite(seed) and low < seed < high) else 0.5 * (low + high)

    for _ in range(max_iterations):
        snap = compute_black_scholes_greeks(
            option_type=option_type,
            spot=spot,
            strike=strike,
            time_to_expiry_years=time_to_expiry_years,
            iv=vol,
            risk_free_rate=risk_free_rate,
        )
        if snap.theoretical_price is None:
            return None

        diff = snap.theoretical_price - market_price
        if abs(diff) <= tolerance or (high - low) <= tolerance:
            return vol

        if diff > 0.0:
            high = vol
        else:
            low = vol

        # Exact BS vega = vega_per_1pct * 100.0
        vega = (snap.vega_per_1pct * 100.0) if snap.vega_per_1pct is not None else 0.0
        if vega > 1e-12:
            newton_next = vol - (diff / vega)
            if math.isfinite(newton_next) and low < newton_next < high:
                vol = newton_next
                continue
        vol = 0.5 * (low + high)

    final_snap = compute_black_scholes_greeks(
        option_type=option_type,
        spot=spot,
        strike=strike,
        time_to_expiry_years=time_to_expiry_years,
        iv=vol,
        risk_free_rate=risk_free_rate,
    )
    if final_snap.theoretical_price is None:
        return None
    if abs(final_snap.theoretical_price - market_price) <= max(tolerance, 1e-5 * market_price):
        return vol
    return None
