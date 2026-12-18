"""Shared limit-entry fill model: paper trading and backtesting must agree."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.backtesting.engine import _PendingOrder, _process_pending_order_bar
from app.backtesting.schemas import BacktestConfig
from app.execution.fill_model import (
    bar_limit_fill_price,
    executable_reference_price,
    marketable_limit_fill_price,
    select_planned_entry_price,
)
from app.market_data.normalizer import NormalizedCandle
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.risk.schemas import RiskConfig
from app.services.strategy_monitor import StrategyMonitorService
from tests._market_stubs import StaticTickerRest
from tests.test_pre_soak_remediation import _btc_product, _make_valid_setup

T0 = datetime(2026, 9, 5, 9, 0, tzinfo=timezone.utc)


# --- Pure fill rules -----------------------------------------------------------


@pytest.mark.parametrize(
    ("direction", "limit", "market", "expected"),
    [
        ("LONG", "100", "101", None),  # buy limit below market: not reached
        ("LONG", "100", "100", "100"),  # at the limit
        ("LONG", "100", "99", "99"),  # through the limit: fill at market, not limit
        ("SHORT", "100", "99", None),
        ("SHORT", "100", "100", "100"),
        ("SHORT", "100", "101", "101"),
    ],
)
def test_marketable_limit_fill_price(direction: str, limit: str, market: str, expected: str | None) -> None:
    got = marketable_limit_fill_price(direction, Decimal(limit), Decimal(market))  # type: ignore[arg-type]
    assert got == (Decimal(expected) if expected is not None else None)


def test_bar_limit_fill_gap_fills_at_open_and_touch_fills_at_limit() -> None:
    # Gap down through a buy limit: fill at the open (better than the limit).
    assert bar_limit_fill_price(
        "LONG", Decimal("100"), bar_open=Decimal("98"), bar_low=Decimal("97"), bar_high=Decimal("99")
    ) == Decimal("98")
    # Opens above, trades down through the limit: fill at the limit.
    assert bar_limit_fill_price(
        "LONG", Decimal("100"), bar_open=Decimal("102"), bar_low=Decimal("99"), bar_high=Decimal("103")
    ) == Decimal("100")
    # Never reaches the limit.
    assert bar_limit_fill_price(
        "LONG", Decimal("100"), bar_open=Decimal("102"), bar_low=Decimal("101"), bar_high=Decimal("103")
    ) is None
    assert bar_limit_fill_price(
        "SHORT", Decimal("100"), bar_open=Decimal("103"), bar_low=Decimal("101"), bar_high=Decimal("104")
    ) == Decimal("103")


def test_executable_reference_price_uses_side_quote_then_last() -> None:
    assert executable_reference_price("LONG", best_bid=99.0, best_ask=101.0, last_price=100.0) == Decimal("101.0")
    assert executable_reference_price("SHORT", best_bid=99.0, best_ask=101.0, last_price=100.0) == Decimal("99.0")
    assert executable_reference_price("LONG", best_bid=None, best_ask=None, last_price=100.0) == Decimal("100.0")
    assert executable_reference_price("LONG", best_bid=None, best_ask=0.0, last_price=None) is None


# --- Paper engine ----------------------------------------------------------------


def _paper() -> PaperTradingService:
    return PaperTradingService(
        risk_config=RiskConfig(max_exposure_per_instrument_pct=Decimal("0.80")),
        paper_config=PaperTradingConfig(
            slippage_bps=Decimal("5"),
            auto_execute_signals=True,
        ),
        utc_now_fn=lambda: T0,
    )


def _exec(paper: PaperTradingService, *, key: str, market: Decimal | None):
    setup = _make_valid_setup(ts=T0)
    limit = Decimal(str(select_planned_entry_price(setup)))
    return limit, paper.execute_proposal(
        idempotency_key=key,
        symbol="BTCUSD",
        direction="LONG",
        entry_price=limit,
        stop_loss=Decimal("49500"),
        targets=[{"label": "tp_1", "price": "51000"}],
        product=_btc_product(),
        market_price=market,
    )


def test_paper_long_does_not_fill_while_market_is_above_limit() -> None:
    paper = _paper()
    limit, outcome = _exec(paper, key="above", market=Decimal("50400"))
    assert limit == Decimal("50050.0")
    assert outcome.executed is False
    assert "not reached" in outcome.message
    assert paper.list_positions()[1] == 0


def test_paper_long_fills_at_market_price_not_stale_midpoint() -> None:
    paper = _paper()
    limit, outcome = _exec(paper, key="through", market=Decimal("50010"))
    assert outcome.executed is True
    fill = outcome.fills[0]
    # Base is the live price (better than the 50050 limit); slippage is adverse.
    assert fill.base_price == Decimal("50010")
    assert fill.fill_price > fill.base_price
    assert outcome.order is not None and outcome.order.limit_price == limit


def test_paper_and_backtest_produce_identical_base_fill_for_same_price() -> None:
    """Same setup, same executable price (bar open gapping through the limit)."""
    setup = _make_valid_setup(ts=T0)
    limit_f = select_planned_entry_price(setup)
    gap_open = 50010.0

    _, paper_outcome = _exec(_paper(), key="consistency", market=Decimal(str(gap_open)))
    paper_base = paper_outcome.fills[0].base_price

    order = _PendingOrder(
        journal_id="j1",
        setup=setup,
        planned_entry_price=limit_f,
        stop_loss=49500.0,
        target_label="tp_1",
        target_price=51000.0,
    )
    bar = NormalizedCandle(
        symbol="BTCUSD",
        resolution="15m",
        timestamp=T0 + timedelta(minutes=15),
        close_time=T0 + timedelta(minutes=30),
        open=gap_open,
        high=50200.0,
        low=49990.0,
        close=50150.0,
        volume=10.0,
        is_complete=True,
        is_future=False,
    )
    _, position, closed = _process_pending_order_bar(order, bar, config=BacktestConfig(slippage_bps=5.0, tick_size=0.5))
    assert closed is None and position is not None
    # Same contract tick and 5 bps adverse slippage on the same base price.
    assert position.entry_fill_price == paper_outcome.fills[0].fill_price
    assert paper_base == Decimal(str(gap_open))


# --- Strategy monitor ------------------------------------------------------------


class _Md:
    def __init__(self, rest: object) -> None:
        self._eligible_products = {"BTCUSD": _btc_product()}
        self.rest_client = rest


class _FailingRest:
    async def get_ticker(self, symbol: str):  # noqa: ANN201
        raise RuntimeError("exchange down")


@pytest.mark.asyncio
async def test_monitor_skips_fill_when_live_price_unavailable() -> None:
    paper = _paper()
    monitor = StrategyMonitorService(
        market_data_service=_Md(_FailingRest()),  # type: ignore[arg-type]
        paper_trading_service=paper,
    )
    await monitor._handle_accepted_signal(
        setup=_make_valid_setup(ts=T0), eval_key="k" * 64, evaluation_id=None, resolution="15m"
    )
    assert monitor._paper_executions_total == 0
    assert monitor._paper_rejections_total == 1
    assert "Live price unavailable" in (monitor._last_error or "")
    assert paper.list_positions()[1] == 0


@pytest.mark.asyncio
async def test_monitor_fills_only_at_live_executable_price() -> None:
    paper = _paper()
    rest = StaticTickerRest(50020.0)
    monitor = StrategyMonitorService(
        market_data_service=_Md(rest),  # type: ignore[arg-type]
        paper_trading_service=paper,
    )
    await monitor._handle_accepted_signal(
        setup=_make_valid_setup(ts=T0), eval_key="m" * 64, evaluation_id=None, resolution="15m"
    )
    assert rest.calls == ["BTCUSD"]
    assert monitor._paper_executions_total == 1
    fills, _ = paper.list_fills()
    assert fills[0].base_price == Decimal("50020.0")
