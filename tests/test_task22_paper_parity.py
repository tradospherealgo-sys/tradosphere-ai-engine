"""P2-09 guard: the in-memory and database paper paths must produce identical results.

The paper engine keeps two implementations (memory fallback and PostgreSQL). Until they
are merged, this drives one scripted session through both and compares every
account, position and fill figure, so any drift between the copies fails the build.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig

from app.database.session import DatabaseManager
from app.exchange.schemas import DeltaProduct
from app.paper_trading.service import PaperTradingService
from app.paper_trading.schemas import PaperTradingConfig
from app.risk.schemas import RiskConfig

T0 = datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc)


def _product(pid: int, symbol: str, cv: str, tick: str) -> DeltaProduct:
    return DeltaProduct.model_validate({
        "id": pid, "symbol": symbol, "contract_type": "perpetual_futures", "state": "live",
        "trading_status": "operational", "tick_size": tick, "contract_value": cv,
        "underlying_asset": {"symbol": symbol.replace("USD", "")},
    })


BTC = _product(1, "BTCUSD", "0.001", "0.5")
ETH = _product(2, "ETHUSD", "0.01", "0.05")


def _service(db: DatabaseManager | None, clock: dict) -> PaperTradingService:
    return PaperTradingService(
        database_manager=db,
        risk_config=RiskConfig(risk_per_trade_pct=Decimal("0.01"),
                               max_exposure_per_instrument_pct=Decimal("0.60")),
        paper_config=PaperTradingConfig(starting_balance=Decimal("25000"), fee_rate=Decimal("0.0005"),
                                        slippage_bps=Decimal("2"), partial_exit_ratio=Decimal("0.5"),
                                        move_stop_to_breakeven_after_tp1=True),
        utc_now_fn=lambda: clock["now"],
    )


def _bar(svc, clock, symbol, minutes, o, h, low, c):
    clock["now"] = T0 + timedelta(minutes=minutes)
    return svc.process_market_bar(symbol=symbol, open_price=Decimal(o), high_price=Decimal(h),
                                  low_price=Decimal(low), close_price=Decimal(c),
                                  bar_timestamp=clock["now"])


def _session(svc: PaperTradingService, clock: dict) -> list:
    log = []
    clock["now"] = T0
    log.append(svc.execute_proposal(
        idempotency_key="p-btc-long", symbol="BTCUSD", direction="LONG",
        entry_price=Decimal("60000"), stop_loss=Decimal("59400"),
        targets=[{"label": "tp_1", "price": "60900"}, {"label": "tp_2", "price": "61800"}],
        product=BTC).executed)
    clock["now"] = T0 + timedelta(minutes=6)  # after the 5-minute trade cooldown
    log.append(svc.execute_proposal(
        idempotency_key="p-eth-short", symbol="ETHUSD", direction="SHORT",
        entry_price=Decimal("3000"), stop_loss=Decimal("3045"),
        targets=[{"label": "tp_1", "price": "2932.5"}], product=ETH).executed)
    # replay must be idempotent on both paths
    log.append(svc.execute_proposal(
        idempotency_key="p-btc-long", symbol="BTCUSD", direction="LONG",
        entry_price=Decimal("60000"), stop_loss=Decimal("59400"),
        targets=[{"label": "tp_1", "price": "60900"}], product=BTC).idempotent_replay)
    _bar(svc, clock, "BTCUSD", 15, "60010", "60950", "59990", "60920")   # TP1, stop -> breakeven
    _bar(svc, clock, "ETHUSD", 15, "3001", "3002", "2990", "2995")       # nothing
    _bar(svc, clock, "ETHUSD", 30, "3070", "3080", "3060", "3075")       # gap through the stop
    _bar(svc, clock, "BTCUSD", 30, "60920", "61900", "60800", "61850")   # TP2 closes the rest
    clock["now"] = T0 + timedelta(minutes=45)
    log.append(svc.execute_proposal(
        idempotency_key="p-btc-short", symbol="BTCUSD", direction="SHORT",
        entry_price=Decimal("61800"), stop_loss=Decimal("62400"),
        targets=[{"label": "tp_1", "price": "60600"}], product=BTC).executed)
    _bar(svc, clock, "BTCUSD", 60, "61790", "61900", "61500", "61600")   # mark only
    open_pos, _ = svc.list_positions(status="OPEN")
    for p in open_pos:
        svc.close_position(position_id=p.id, exit_price=Decimal("61550"), reason="MANUAL_CLOSE")
    return log


def _fingerprint(svc: PaperTradingService) -> dict:
    acct = svc.get_account_summary()
    positions, _ = svc.list_positions(limit=50, offset=0)
    fills, _ = svc.list_fills(limit=200, offset=0)
    pos_fp = sorted(
        (p.idempotency_key, p.side, p.status, p.initial_quantity, p.remaining_quantity,
         p.entry_price, p.stop_loss, p.realized_pnl, p.funding_pnl, p.fees_paid, p.slippage_paid,
         p.exit_reason, p.realized_r)
        for p in positions)
    fill_fp = sorted((f.fill_role, f.side, f.base_price, f.fill_price, f.quantity, f.fee_amount,
                      f.slippage_amount, f.realized_pnl, f.reason) for f in fills)
    return {
        "account": (acct.cash_balance, acct.equity, acct.realized_pnl, acct.total_funding_pnl,
                    acct.total_fees_paid, acct.total_slippage_paid, acct.daily_realized_pnl,
                    acct.open_positions_count),
        "positions": pos_fp,
        "fills": fill_fp,
    }


def test_memory_and_database_paper_paths_agree(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'parity.db').as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    try:
        mem_clock, db_clock = {"now": T0}, {"now": T0}
        mem = _service(None, mem_clock)
        dbs = _service(db, db_clock)
        assert _session(mem, mem_clock) == _session(dbs, db_clock) == [True, True, True, True]
        a, b = _fingerprint(mem), _fingerprint(dbs)
        assert a["account"] == b["account"]
        assert a["positions"] == b["positions"]
        assert a["fills"] == b["fills"]
        assert len(a["positions"]) == 3 and all(p[2] == "CLOSED" for p in a["positions"])
        assert sorted(p[11] for p in a["positions"]) == ["MANUAL_CLOSE", "STOP_LOSS", "TARGET_TP_2"]
        stop_fill = next(f for f in a["fills"] if f[8] == "STOP_LOSS")
        assert stop_fill[2] == Decimal("3070")  # gap-through stop fills at the open, not 3045
    finally:
        db.close()


def test_memory_and_database_funding_settlement_agree(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'funding_parity.db').as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    try:
        t_start = datetime(2026, 8, 3, 15, 45, tzinfo=timezone.utc)
        mem_clock, db_clock = {"now": t_start}, {"now": t_start}
        mem = _service(None, mem_clock)
        dbs = _service(db, db_clock)
        for svc in (mem, dbs):
            out = svc.execute_proposal(
                idempotency_key="fp-1", symbol="BTCUSD", direction="LONG",
                entry_price=Decimal("60000"), stop_loss=Decimal("59400"),
                targets=[{"label": "tp_1", "price": "62000"}], product=BTC,
            )
            assert out.executed is True
        for svc, clk in ((mem, mem_clock), (dbs, db_clock)):
            clk["now"] = datetime(2026, 8, 3, 16, 0, tzinfo=timezone.utc)
            svc.process_market_bar(
                symbol="BTCUSD", open_price=Decimal("60000"), high_price=Decimal("60200"),
                low_price=Decimal("59900"), close_price=Decimal("60100"),
                bar_timestamp=clk["now"], bar_open_time=t_start,
                funding_rate_pct=Decimal("0.01"), mark_price=Decimal("60000"),
            )
        a, b = _fingerprint(mem), _fingerprint(dbs)
        assert a["account"] == b["account"]
        assert a["positions"] == b["positions"]
        assert a["account"][3] < Decimal("0")  # total_funding_pnl paid by LONG
    finally:
        db.close()
