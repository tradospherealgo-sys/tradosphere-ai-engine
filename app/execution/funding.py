"""Delta Exchange perpetual funding-rate accounting shared by paper trading and backtesting.

Verified against Delta Exchange India public specifications & live API responses:
- Applicable instruments: ``perpetual`` (``perpetual_futures``) only. Options, dated
  futures, and spot settle zero funding.
- Unit convention: Delta ``/v2/tickers``, WebSocket ``funding_rate`` (``fr``), and
  ``/v2/history/candles`` (``FUNDING:{symbol}``) return the periodic rate in
  **percentage** (e.g., ``0.01`` = ``0.01%`` = ``0.0001`` decimal fraction).
- Sign convention:
  * ``funding_rate > 0``: LONG positions pay, SHORT positions receive.
  * ``funding_rate < 0``: SHORT positions pay, LONG positions receive.
- Settlement cadence: UTC interval boundaries aligned to ``rate_exchange_interval``
  seconds from ``product_specs`` (default ``28800`` s = 8 hours: 00:00Z, 08:00Z, 16:00Z).
- Cashflow formula:
  ``signed_cashflow = side_sign * remaining_quantity * contract_value * mark_price * (funding_rate_pct / 100)``
  where ``side_sign = -1`` for ``LONG`` and ``+1`` for ``SHORT``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

DEFAULT_FUNDING_INTERVAL_SECONDS = 28800
_ZERO = Decimal("0")
_ONE_HUNDRED = Decimal("100")
_QUANT_10 = Decimal("0.0000000001")


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_funding_interval_seconds(
    product_specs: dict[str, object] | None,
    *,
    fallback: int = DEFAULT_FUNDING_INTERVAL_SECONDS,
) -> int:
    """Return Delta perpetual ``rate_exchange_interval`` in seconds (default 28800)."""
    if isinstance(product_specs, dict):
        raw = product_specs.get("rate_exchange_interval")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = int(raw)
            if val > 0:
                return val
    return fallback


def iter_funding_boundaries(
    *,
    window_start: datetime,
    window_end: datetime,
    interval_seconds: int = DEFAULT_FUNDING_INTERVAL_SECONDS,
    include_end: bool = True,
) -> list[datetime]:
    """Return UTC funding settlement timestamps crossed in ``(window_start, window_end]``.

    When ``include_end`` is ``False`` (e.g., an intrabar SL/TP exit closed the position
    before ``window_end``), returns boundaries strictly in ``(window_start, window_end)``.
    """
    if interval_seconds <= 0:
        return []
    start_s = int(_ensure_utc(window_start).timestamp())
    end_s = int(_ensure_utc(window_end).timestamp())
    if end_s <= start_s:
        return []

    first_boundary = ((start_s // interval_seconds) + 1) * interval_seconds
    limit_s = end_s if include_end else end_s - 1
    if first_boundary > limit_s:
        return []

    return [
        datetime.fromtimestamp(ts, tz=timezone.utc)
        for ts in range(first_boundary, limit_s + 1, interval_seconds)
    ]


def calculate_funding_cashflow(
    *,
    side: Literal["LONG", "SHORT"],
    instrument_kind: str,
    quantity: Decimal,
    contract_value: Decimal,
    mark_price: Decimal,
    funding_rate_pct: Decimal,
) -> Decimal:
    """Compute signed funding cashflow in quote/settlement currency (+ credit, - debit).

    Returns ``Decimal("0")`` for non-perpetual instruments, non-positive quantities,
    or zero rates.
    """
    if instrument_kind.strip().lower() != "perpetual":
        return _ZERO
    if quantity <= _ZERO or contract_value <= _ZERO or mark_price <= _ZERO:
        return _ZERO
    if funding_rate_pct == _ZERO:
        return _ZERO

    side_sign = Decimal("-1") if side == "LONG" else Decimal("1")
    rate_fraction = funding_rate_pct / _ONE_HUNDRED
    notional = quantity * contract_value * mark_price
    return (side_sign * notional * rate_fraction).quantize(_QUANT_10, rounding=ROUND_HALF_UP)
