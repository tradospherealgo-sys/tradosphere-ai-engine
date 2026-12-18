"""Shared test doubles for live public market prices (no network)."""

from __future__ import annotations

from typing import Any

from app.exchange.schemas import DeltaTicker, OptionTickerQuotes


def ticker_at(symbol: str, price: float) -> DeltaTicker:
    """A public ticker whose bid, ask and last trade all sit at ``price``."""
    return DeltaTicker(
        symbol=symbol,
        close=price,
        mark_price=price,
        quotes=OptionTickerQuotes(best_bid=price, best_ask=price),
    )


def ticker_response_json(symbol: str, price: float) -> dict[str, Any]:
    """Delta ``GET /v2/tickers/{symbol}`` envelope at ``price``."""
    return {
        "success": True,
        "result": {
            "symbol": symbol,
            "close": price,
            "mark_price": price,
            "quotes": {"best_bid": price, "best_ask": price},
        },
    }


class StaticTickerRest:
    """Minimal stand-in for ``DeltaRestClient.get_ticker`` at a fixed price."""

    def __init__(self, price: float) -> None:
        self.price = price
        self.calls: list[str] = []

    async def get_ticker(self, symbol: str) -> DeltaTicker:
        self.calls.append(symbol)
        return ticker_at(symbol, self.price)
