"""Tradosphere Core Intelligence package (Milestone 1).

Deterministic, explainable OHLCV-based market-intelligence engines:
    - smc: Smart Money Concepts (BOS, CHoCH, order blocks, FVG, liquidity).
    - market_structure: HH/HL/LH/LL classification and regime detection.
    - volume: Volume profile, POC/VAH/VAL, HVN/LVN, RVOL, anomalies.
    - order_flow: Trade-print / book-depth adapter with explicit availability flags.
    - fusion: Combines the four engines into structured, auditable intelligence.

No lookahead. No live execution. Order-flow signals are marked unavailable
until genuine trade-print / order-book data is wired through the adapter.
"""

from app.intelligence import fusion, market_structure, order_flow, smc, volume  # noqa: F401

__all__ = ["smc", "market_structure", "volume", "order_flow", "fusion"]
