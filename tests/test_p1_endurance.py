"""Comprehensive regression tests for Task 18 P1 Endurance, Retention, Backtesting, and Reliability."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from app.ai.service import _sanitize_text
from app.alerts.service import AlertService
from app.backtesting.analytics import compute_backtest_metrics
from app.backtesting.historical_data import _fetch_chunked_raw_candles
from app.backtesting.schemas import (
    BacktestConfig,
    BacktestResult,
    HistoricalDataset,
    HistoricalDataValidationReport,
)
from app.backtesting.validation import evaluate_overfitting_risk
from app.config import Settings
from app.core.logging import redact_secrets
from app.core.telemetry import SystemTelemetryService
from app.database.models import (
    BacktestRunRecord,
    CandleRecord,
    InstrumentRecord,
    KnowledgeDocumentRecord,
    PaperAccountRecord,
    PaperFillRecord,
    PaperOrderRecord,
    PaperPositionRecord,
    RiskEventRecord,
    SoakHealthSnapshotRecord,
    StrategyConfigRecord,
    StrategyDefinitionRecord,
    StrategyEvaluationRecord,
    SystemAlertRecord,
    TradeFillRecord,
    TradeJournalRecord,
)
from app.database.repositories import (
    BacktestRepository,
    MarketDataRepository,
    StrategyRepository,
)
from app.database.session import DatabaseManager
from app.derivatives.options_analytics import OptionsAnalyticsService
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.delta_ws import DeltaPublicWsClient
from app.exchange.schemas import DeltaProduct, InstrumentKind
from app.main import create_app
from app.market_data.candle_stream import CandleStreamManager
from app.market_data.normalizer import (
    NormalizedCandle,
    NormalizedCandleSeries,
    NormalizedWsCandle,
    RESOLUTION_SECONDS,
)
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.rag.schemas import KnowledgeDocumentInput
from app.rag.service import RagService
from app.risk.schemas import RiskConfig
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService
from app.strategy.schemas import (
    ConfluenceEvidence,
    DailyCandle,
    DailyPivotLevels,
    DataQualityReport,
    EntryZone,
    MultiTimeframeEmaAlignment,
    StrategyConfig,
    TargetLevel,
    TimeframeEmaState,
    TradeSetup,
)
from tests.test_delta_ws import FakeWebSocket, _ws_candle_json


def _upgrade_sqlite(tmp_path: Path, name: str) -> tuple[str, DatabaseManager]:
    db_path = tmp_path / name
    db_url = f"sqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    return db_url, db


def _make_candle(
    symbol: str,
    resolution: str,
    open_dt: datetime,
    *,
    open_px: float = 50000.0,
    high_px: float = 50100.0,
    low_px: float = 49900.0,
    close_px: float = 50050.0,
    volume: float = 100.0,
    is_complete: bool = True,
) -> NormalizedCandle:
    delta = timedelta(seconds=RESOLUTION_SECONDS[resolution])  # type: ignore[index]
    return NormalizedCandle(
        symbol=symbol,
        resolution=resolution,  # type: ignore[arg-type]
        timestamp=open_dt,
        close_time=open_dt + delta,
        open=open_px,
        high=high_px,
        low=low_px,
        close=close_px,
        volume=volume,
        is_complete=is_complete,
        is_future=False,
    )


def _make_ws_candle(
    symbol: str,
    resolution: str,
    open_dt: datetime,
    *,
    update_offset_s: int = 5,
    close_px: float = 50050.0,
) -> NormalizedWsCandle:
    delta = timedelta(seconds=RESOLUTION_SECONDS[resolution])  # type: ignore[index]
    cst_us = int(open_dt.timestamp()) * 1_000_000
    return NormalizedWsCandle(
        symbol=symbol,
        resolution=resolution,  # type: ignore[arg-type]
        timestamp=open_dt,
        close_time=open_dt + delta,
        update_timestamp=open_dt + timedelta(seconds=update_offset_s),
        candle_start_us=cst_us,
        update_timestamp_us=cst_us + (update_offset_s * 1_000_000),
        open=50000.0,
        high=50100.0,
        low=49900.0,
        close=close_px,
        volume=25.0,
    )


# ---------------------------------------------------------------------------
# Phase 1: WS persistence batching, unchanged/duplicate skip, backpressure & shutdown flush
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase1_ws_persistence_batching_dedup_backpressure_and_shutdown_flush(
    tmp_path: Path,
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "phase1_batch.db")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "id": 1,
                            "symbol": "BTCUSD",
                            "contract_type": "perpetual_futures",
                            "state": "live",
                            "trading_status": "operational",
                            "tick_size": "0.5",
                            "contract_value": "0.001",
                            "underlying_asset": {"symbol": "BTC"},
                        }
                    ],
                    "meta": {"after": None},
                },
            )
        return httpx.Response(200, json={"success": True, "result": []})

    http = httpx.AsyncClient(base_url="https://mock.delta", transport=httpx.MockTransport(handler))
    rest = DeltaRestClient(base_url="https://mock.delta", client=http)
    ws = DeltaPublicWsClient(
        connect_fn=lambda _: asyncio.sleep(0, result=FakeWebSocket([])),  # type: ignore[arg-type]
        heartbeat_interval=30.0,
        pong_timeout=10.0,
    )
    settings = Settings(
        _env_file=None,
        market_data_enabled=True,
        market_data_daily_enabled=False,
        market_data_symbols=["BTCUSD"],
        market_data_resolutions=["5m"],
        market_data_ws_persist_batch_size=3,
        market_data_ws_persist_flush_interval_seconds=10.0,
        market_data_ws_persist_queue_size=16,
        database_enabled=True,
        database_url=db_url,
    )
    service = MarketDataService(
        settings=settings, rest_client=rest, ws_client=ws, database_manager=db
    )

    try:
        base_dt = datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc)
        # 1. Multiple ticks in the same bucket coalesce into 1 pending row
        c1 = _make_ws_candle("BTCUSD", "5m", base_dt, update_offset_s=1, close_px=50010.0)
        c1_unchanged = _make_ws_candle("BTCUSD", "5m", base_dt, update_offset_s=2, close_px=50010.0)
        c1_updated = _make_ws_candle("BTCUSD", "5m", base_dt, update_offset_s=3, close_px=50025.0)
        assert service._enqueue_ws_candle(c1) is True
        assert service._enqueue_ws_candle(c1_unchanged) is False
        assert service._enqueue_ws_candle(c1_updated) is True

        health = service.get_health_status()
        assert health.persistence.queue_depth == 1
        assert health.persistence.skipped_unchanged == 1
        assert health.persistence.coalesced_updates == 1

        flushed = await service.flush_pending_persistence()
        assert flushed == 1
        health_after = service.get_health_status()
        assert health_after.persistence.queue_depth == 0
        assert health_after.persistence.total_batches == 1
        assert health_after.persistence.last_batch_size == 1
        assert health_after.persistence.last_flush_latency_ms is not None

        # Re-enqueuing unchanged OHLCV after DB flush is skipped
        c1_repeat = _make_ws_candle("BTCUSD", "5m", base_dt, update_offset_s=4, close_px=50025.0)
        assert service._enqueue_ws_candle(c1_repeat) is False
        assert service.get_health_status().persistence.skipped_unchanged == 2

        # 2. Exceeding queue_capacity=16 triggers explicit bounded backpressure & drop metric
        for i in range(1, 22):
            dt = base_dt + timedelta(minutes=5 * i)
            service._enqueue_ws_candle(
                _make_ws_candle("BTCUSD", "5m", dt, close_px=50000.0 + i)
            )
        hp = service.get_health_status().persistence
        assert hp.queue_depth == 16
        assert hp.dropped_events == 5

        # 3. Finalized confirmed candles bypass lossy provisional queue directly
        conf = _make_candle("BTCUSD", "5m", base_dt + timedelta(minutes=200), is_complete=True)
        await service._persist_confirmed_candles(
            symbol="BTCUSD", resolution="5m", candles=[conf], source="delta_rest"
        )

        # 4. Graceful shutdown flushes remaining buffered items cleanly before closing DB
        await service.stop()
        with db.session() as sess:
            rows, total = MarketDataRepository.get_candles(
                sess, symbol="BTCUSD", resolution="5m", include_provisional=True, limit=100
            )
            assert total == 18  # c1 + 16 latest provisional buckets + 1 confirmed
            assert any(r.open_time == conf.timestamp and r.is_complete for r in rows)
    finally:
        await http.aclose()
        db.close()


# ---------------------------------------------------------------------------
# Phase 2: Safe batched retention & protection of audit/financial tables
# ---------------------------------------------------------------------------


def test_phase2_retention_cleanup_batched_and_preserves_protected_audit_tables(
    tmp_path: Path,
) -> None:
    _, db = _upgrade_sqlite(tmp_path, "phase2_retention.db")
    try:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        recent_dt = now - timedelta(hours=1)

        cfg = StrategyConfig()
        setup_ok = TradeSetup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            setup_timestamp=old_dt,
            relevant_timeframe="15m",
            direction="LONG",
            entry_zone=EntryZone(low=49900.0, high=50100.0, reference_price=50000.0),
            stop_loss=49500.0,
            targets=[TargetLevel(label="tp1", price=51000.0, risk_reward=2.0)],
            risk_reward=2.0,
            is_underlying_only=True,
            data_quality=DataQualityReport(is_valid=True, evaluation_time=old_dt),
            evidence=None,
        )
        setup_no_trade_unlinked = TradeSetup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            setup_timestamp=old_dt,
            relevant_timeframe="5m",
            direction="NO_TRADE",
            is_underlying_only=True,
            data_quality=DataQualityReport(is_valid=True, evaluation_time=old_dt),
            rejection_reasons=["No sweep detected"],
        )
        setup_no_trade_journaled = TradeSetup(
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            setup_timestamp=old_dt + timedelta(minutes=5),
            relevant_timeframe="5m",
            direction="NO_TRADE",
            is_underlying_only=True,
            data_quality=DataQualityReport(is_valid=True, evaluation_time=old_dt),
            rejection_reasons=["Linked to journal audit"],
        )

        with db.session() as sess:
            inst = MarketDataRepository.upsert_instrument(
                sess, symbol="BTCUSD", instrument_kind=InstrumentKind.PERPETUAL
            )
            strat, scfg = StrategyRepository.ensure_strategy_and_config(
                sess, name="tradosphere_mtf_liquidity_sweep", version="1.0.0", config=cfg
            )
            # Old + fresh soak snapshots
            sess.add(
                SoakHealthSnapshotRecord(
                    recorded_at=old_dt,
                    uptime_seconds=Decimal("100"),
                    rss_mb=Decimal("120"),
                    cpu_pct=Decimal("2"),
                    ws_status="connected",
                    ws_reconnects=0,
                    db_status="connected",
                    db_failed_writes=0,
                    pending_candles=0,
                    missing_candles=0,
                    open_paper_positions=0,
                    ws_queue_depth=0,
                    worker_states_json={},
                )
            )
            sess.add(
                SoakHealthSnapshotRecord(
                    recorded_at=recent_dt,
                    uptime_seconds=Decimal("200"),
                    rss_mb=Decimal("121"),
                    cpu_pct=Decimal("2"),
                    ws_status="connected",
                    ws_reconnects=0,
                    db_status="connected",
                    db_failed_writes=0,
                    pending_candles=0,
                    missing_candles=0,
                    open_paper_positions=0,
                    ws_queue_depth=0,
                    worker_states_json={},
                )
            )
            # Old RESOLVED alert vs old ACTIVE alert
            sess.add(
                SystemAlertRecord(
                    alert_key="old:resolved",
                    category="WORKER",
                    severity="WARNING",
                    title="Old resolved",
                    message="Done",
                    status="RESOLVED",
                    first_seen_at=old_dt,
                    last_seen_at=old_dt,
                    resolved_at=old_dt,
                )
            )
            sess.add(
                SystemAlertRecord(
                    alert_key="old:active",
                    category="WORKER",
                    severity="ERROR",
                    title="Still active",
                    message="Active alert stays",
                    status="ACTIVE",
                    first_seen_at=old_dt,
                    last_seen_at=old_dt,
                )
            )
            # Old provisional candle (should delete) vs old confirmed candle (MUST preserve)
            sess.add(
                CandleRecord(
                    instrument_id=inst.id,
                    resolution="5m",
                    open_time=old_dt.replace(minute=0, second=0, microsecond=0),
                    close_time=old_dt.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=5),
                    open=Decimal("100"),
                    high=Decimal("101"),
                    low=Decimal("99"),
                    close=Decimal("100"),
                    volume=Decimal("1"),
                    is_complete=False,
                    is_provisional=True,
                    is_future=False,
                    source="delta_ws",
                    ingested_at=old_dt,
                    updated_at=old_dt,
                )
            )
            sess.add(
                CandleRecord(
                    instrument_id=inst.id,
                    resolution="5m",
                    open_time=old_dt.replace(minute=5, second=0, microsecond=0),
                    close_time=old_dt.replace(minute=5, second=0, microsecond=0) + timedelta(minutes=5),
                    open=Decimal("100"),
                    high=Decimal("102"),
                    low=Decimal("99"),
                    close=Decimal("101"),
                    volume=Decimal("10"),
                    is_complete=True,
                    is_provisional=False,
                    is_future=False,
                    source="delta_rest",
                    ingested_at=old_dt,
                    updated_at=old_dt,
                )
            )
            # Evaluations: unlinked NO_TRADE (delete) vs journaled NO_TRADE (preserve) vs LONG (preserve)
            StrategyRepository.record_evaluation(
                sess,
                setup_no_trade_unlinked,
                strategy_config=cfg,
                evaluation_key="unlinked-no-trade-old",
            )
            ev_journaled = StrategyRepository.record_evaluation(
                sess,
                setup_no_trade_journaled,
                strategy_config=cfg,
                evaluation_key="journaled-no-trade-old",
            )
            ev_long = StrategyRepository.record_evaluation(
                sess,
                setup_ok,
                strategy_config=cfg,
                evaluation_key="long-old",
            )
            sess.add(
                TradeJournalRecord(
                    idempotency_key="journal-protect-no-trade",
                    evaluation_id=ev_journaled.id,
                    strategy_id=strat.id,
                    strategy_config_id=scfg.id,
                    instrument_id=inst.id,
                    execution_mode="paper",
                    journal_code="JRN-PROTECT",
                    timeframe="5m",
                    signal_timestamp=old_dt,
                    direction="NO_TRADE",
                    execution_status="REJECTED_BY_STRATEGY",
                    outcome="NO_TRADE",
                )
            )
            acc = PaperAccountRecord(
                account_key="default",
                starting_balance=Decimal("10000"),
                cash_balance=Decimal("10000"),
            )
            sess.add(acc)
            sess.flush()
            pos = PaperPositionRecord(
                idempotency_key="pos-protect",
                account_id=acc.id,
                instrument_id=inst.id,
                evaluation_id=ev_long.id,
                symbol="BTCUSD",
                underlying_symbol="BTC",
                instrument_kind="perpetual",
                side="LONG",
                status="CLOSED",
                initial_quantity=Decimal("1"),
                remaining_quantity=Decimal("0"),
                contract_value=Decimal("0.001"),
                tick_size=Decimal("0.5"),
                entry_price=Decimal("50000"),
                mark_price=Decimal("50500"),
                stop_loss=Decimal("49500"),
                opened_at=old_dt,
                closed_at=old_dt,
            )
            sess.add(pos)
            sess.flush()
            ord_rec = PaperOrderRecord(
                idempotency_key="ord-protect",
                account_id=acc.id,
                position_id=pos.id,
                evaluation_id=ev_long.id,
                symbol="BTCUSD",
                side="LONG",
                requested_quantity=Decimal("1"),
                filled_quantity=Decimal("1"),
                status="FILLED",
            )
            sess.add(ord_rec)
            sess.flush()
            sess.add(
                PaperFillRecord(
                    order_id=ord_rec.id,
                    position_id=pos.id,
                    fill_role="ENTRY",
                    side="BUY",
                    base_price=Decimal("50000"),
                    fill_price=Decimal("50000"),
                    quantity=Decimal("1"),
                )
            )
            sess.add(
                RiskEventRecord(
                    event_type="RISK_APPROVED",
                    severity="INFO",
                    symbol="BTCUSD",
                    evaluation_id=ev_long.id,
                    approved=True,
                    reason="Audit protected",
                    created_at=old_dt,
                )
            )

        settings = Settings(
            _env_file=None,
            retention_soak_days=14,
            retention_resolved_alerts_days=30,
            retention_provisional_candle_hours=24,
            retention_no_trade_evaluations_days=7,
            retention_batch_size=50,
        )
        telemetry = SystemTelemetryService(settings=settings, database_manager=db)
        res = telemetry.run_retention_cleanup()
        assert res["soak_deleted"] == 1
        assert res["alerts_deleted"] == 1
        assert res["provisional_deleted"] == 1
        assert res["stale_evaluations_deleted"] == 1

        # All protected tables and records remain untouched
        with db.session() as sess:
            assert sess.query(SoakHealthSnapshotRecord).count() == 1
            assert sess.query(SystemAlertRecord).count() == 1
            assert sess.query(CandleRecord).filter(CandleRecord.is_complete.is_(True)).count() == 1
            assert sess.query(TradeJournalRecord).count() == 1
            assert sess.query(PaperPositionRecord).count() == 1
            assert sess.query(PaperOrderRecord).count() == 1
            assert sess.query(PaperFillRecord).count() == 1
            assert sess.query(RiskEventRecord).count() == 1
            assert sess.query(StrategyEvaluationRecord).count() == 2  # journaled NO_TRADE + LONG preserved

        # DB outage during retention cleanup handles gracefully without raising
        db.close()
        outage_res = telemetry.run_retention_cleanup()
        assert outage_res == {
            "soak_deleted": 0,
            "alerts_deleted": 0,
            "provisional_deleted": 0,
            "stale_evaluations_deleted": 0,
        }
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Phase 3: Backtest pagination (>2,000), explicit limits, per-side fill accounting & OOS guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase3_backtest_bounds_pagination_fills_accounting_and_validation(
    tmp_path: Path,
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "phase3_bt.db")

    # 1. Schema validation prevents Inf/NaN, blank symbol, inverted window
    with pytest.raises(ValidationError):
        BacktestConfig(initial_capital=float("inf"))
    with pytest.raises(ValidationError):
        HistoricalDataset(
            symbol="   ",
            start_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
            end_time=datetime(2026, 1, 2, tzinfo=timezone.utc),
            series_by_resolution={},
        )
    with pytest.raises(ValidationError):
        HistoricalDataset(
            symbol="BTCUSD",
            start_time=datetime(2026, 1, 2, tzinfo=timezone.utc),
            end_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
            series_by_resolution={},
        )

    # 2. Chunked REST deduplication & overfitting PF=None edge case
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    overlap_calls = 0

    def dup_handler(request: httpx.Request) -> httpx.Response:
        nonlocal overlap_calls
        overlap_calls += 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": [
                    {
                        "time": int(t0.timestamp()),
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.5,
                        "volume": 10.0,
                    },
                    {
                        "time": int((t0 + timedelta(minutes=5)).timestamp()),
                        "open": 100.5,
                        "high": 102.0,
                        "low": 100.0,
                        "close": 101.0,
                        "volume": 12.0,
                    },
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://mock.delta", transport=httpx.MockTransport(dup_handler)
    ) as hc:
        rc = DeltaRestClient(base_url="https://mock.delta", client=hc)
        deduped = await _fetch_chunked_raw_candles(
            rc,
            symbol="BTCUSD",
            resolution="5m",
            interval_seconds=300,
            start=t0,
            end=t0 + timedelta(minutes=10),
            max_candles_per_request=2,
        )
        assert overlap_calls >= 2
        assert [item.time for item in deduped] == [
            int(t0.timestamp()),
            int((t0 + timedelta(minutes=5)).timestamp()),
        ]

    # Overfitting warning fires when IS had 0 losses (profit_factor=None) and OOS PF < 1.0
    base_cfg = BacktestConfig()
    is_res = BacktestResult(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        evaluation_start=t0,
        evaluation_end=t0 + timedelta(hours=10),
        config=base_cfg,
        config_hash="abc",
        data_validation=HistoricalDataValidationReport(is_valid=True, symbol="BTCUSD"),
        journal=[],
        metrics=compute_backtest_metrics([], base_cfg).model_copy(
            update={"executed_trades": 5, "profit_factor": None, "net_pnl": 500.0}
        ),
    )
    oos_res = is_res.model_copy(
        update={
            "metrics": compute_backtest_metrics([], base_cfg).model_copy(
                update={"executed_trades": 5, "profit_factor": 0.6, "net_pnl": -150.0}
            )
        }
    )
    diag = evaluate_overfitting_risk(is_res, oos_res)
    assert any("zero losing trades" in w.lower() for w in diag.risk_warnings)

    # 3. DB pagination loads > 2,000 stored candles without silent truncation + entry/exit TradeFill attribution
    now_utc = datetime.now(timezone.utc)
    aligned_now = now_utc.replace(minute=(now_utc.minute // 15) * 15, second=0, microsecond=0)
    with db.session() as sess:
        MarketDataRepository.upsert_instrument(
            sess, symbol="BTCUSD", instrument_kind=InstrumentKind.PERPETUAL
        )
        # Seed 2,200 completed 15m candles + 100 1h + 60 4h + 3 daily candles inside lookback=30d
        c15 = [
            _make_candle("BTCUSD", "15m", aligned_now - timedelta(minutes=15 * (2205 - i)))
            for i in range(2200)
        ]
        c5 = [
            _make_candle("BTCUSD", "5m", aligned_now - timedelta(minutes=5 * (2205 - i)))
            for i in range(2200)
        ]
        c1h = [
            _make_candle("BTCUSD", "1h", aligned_now - timedelta(hours=(220 - i)))
            for i in range(200)
        ]
        c4h = [
            _make_candle("BTCUSD", "4h", aligned_now - timedelta(hours=4 * (120 - i)))
            for i in range(100)
        ]
        MarketDataRepository.upsert_candles(sess, symbol="BTCUSD", resolution="15m", candles=c15, source="delta_rest")
        MarketDataRepository.upsert_candles(sess, symbol="BTCUSD", resolution="5m", candles=c5, source="delta_rest")
        MarketDataRepository.upsert_candles(sess, symbol="BTCUSD", resolution="1h", candles=c1h, source="delta_rest")
        MarketDataRepository.upsert_candles(sess, symbol="BTCUSD", resolution="4h", candles=c4h, source="delta_rest")
        prev_day = aligned_now.replace(hour=0, minute=0) - timedelta(days=1)
        MarketDataRepository.upsert_daily_candles(
            sess,
            symbol="BTCUSD",
            candles=[
                DailyCandle(
                    symbol="BTCUSD",
                    timestamp=prev_day,
                    close_time=prev_day + timedelta(days=1),
                    open=49900.0,
                    high=50500.0,
                    low=49500.0,
                    close=50200.0,
                    volume=5000.0,
                    is_complete=True,
                    is_future=False,
                )
            ],
        )

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_enabled=True,
        database_url=db_url,
        market_data_enabled=False,
        backtest_max_lookback_days=30,
        backtest_max_candles_per_timeframe=9000,
        backtest_db_page_size=500,
    )
    app = create_app(settings=settings, database_manager=db)
    with TestClient(app) as client:
        # Exceeds lookback limit -> explicit 422
        over_days = client.post(
            "/backtests/run",
            json={"symbol": "BTCUSD", "trigger_timeframe": "15m", "lookback_days": 45},
        )
        assert over_days.status_code == 422

        # Exceeds candle capacity (30d * 288 5m = 8641 <= 9000, let's verify 15m 2200 bars loads cleanly > 2000!)
        ok_resp = client.post(
            "/backtests/run",
            json={
                "symbol": "BTCUSD",
                "trigger_timeframe": "15m",
                "lookback_days": 30,
                "train_ratio": None,
                "fetch_missing_from_exchange": False,
            },
        )
        assert ok_resp.status_code == 200, ok_resp.text
        detail = ok_resp.json()
        # Crucially > 2000 total evaluations proving DB pagination did NOT truncate at 2,000!
        assert detail["total_evaluations"] == 2200

        # Verify entry & exit TradeFillRecord persist distinct fees/slippage & stop base_price
        from app.backtesting.schemas import TradeJournalEntry

        sample_entry = TradeJournalEntry(
            journal_id="TEST-FILL-SPLIT",
            instrument="BTCUSD",
            market_type=InstrumentKind.PERPETUAL,
            timeframe="15m",
            signal_timestamp=aligned_now - timedelta(hours=2),
            direction="LONG",
            execution_status="EXECUTED",
            outcome="LOSS",
            entry_zone=EntryZone(low=49950.0, high=50050.0, reference_price=50000.0),
            planned_entry_price=50000.0,
            stop_loss=49500.0,
            targets=[TargetLevel(label="tp1", price=51000.0, risk_reward=2.0)],
            selected_target_label="tp1",
            selected_target_price=51000.0,
            planned_risk_reward=2.0,
            entry_fill_timestamp=aligned_now - timedelta(hours=1),
            entry_fill_price=50025.0,
            exit_timestamp=aligned_now,
            exit_price=49475.0,
            exit_reason="STOP_LOSS",
            quantity=1.0,
            fees=5.0,
            slippage_cost=50.0,
            entry_fee=2.5,
            exit_fee=2.5,
            entry_slippage_cost=25.0,
            exit_slippage_cost=25.0,
            exit_base_price=49500.0,
            gross_pnl=-550.0,
            net_pnl=-555.0,
            realized_r=-1.05,
        )
        with db.session() as sess:
            run_rec = sess.query(BacktestRunRecord).filter_by(id=detail["id"]).one()
            strat_rec = sess.query(StrategyDefinitionRecord).first()
            cfg_rec = sess.query(StrategyConfigRecord).first()
            inst_rec = sess.query(InstrumentRecord).filter_by(symbol="BTCUSD").one()  # type: ignore[name-defined]
            j_rec = BacktestRepository._insert_journal_entry(
                sess,
                entry=sample_entry,
                run_record=run_rec,
                strategy=strat_rec,
                cfg_record=cfg_rec,
                instrument=inst_rec,
            )
            sess.flush()
            fills = sorted(j_rec.fills, key=lambda f: f.fill_role)
            assert len(fills) == 2
            assert fills[0].fill_role == "entry"
            assert fills[0].fee_amount == Decimal("2.5000000000")
            assert fills[0].slippage_amount == Decimal("25.0000000000")
            assert fills[1].fill_role == "exit"
            assert fills[1].base_price == Decimal("49500.0000000000")
            assert fills[1].fee_amount == Decimal("2.5000000000")
            assert fills[1].slippage_amount == Decimal("25.0000000000")
    db.close()


# ---------------------------------------------------------------------------
# Phase 4: In-memory Paper fixes, WS reconnect reset, Hydration gaps, RAG, Redaction, Options
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase4_paper_in_memory_fixes_rag_bounds_secret_redaction_and_options(
    tmp_path: Path,
) -> None:
    # 1. In-memory PaperTradingService fixes (no NameError on reject, entry fee PnL, lockout, replay when paused, performance breakdown)
    clk = [datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)]
    paper = PaperTradingService(
        database_manager=None,
        risk_config=RiskConfig(
            risk_per_trade_pct=Decimal("0.015"),
            max_open_positions=2,
            max_daily_loss_pct=Decimal("0.01"),
            max_daily_loss_abs=Decimal("4"),
            min_risk_reward=Decimal("2.0"),
        ),
        paper_config=PaperTradingConfig(
            starting_balance=Decimal("1000"),
            fee_rate=Decimal("0.001"),
            slippage_bps=Decimal("0"),
        ),
        utc_now_fn=lambda: clk[0],
    )
    prod = DeltaProduct.model_validate(
        {
            "id": 1,
            "symbol": "BTCUSD",
            "contract_type": "perpetual_futures",
            "state": "live",
            "trading_status": "operational",
            "tick_size": "0.5",
            "contract_value": "0.001",
            "underlying_asset": {"symbol": "BTC"},
        }
    )
    # Risk rejection in-memory must NOT raise NameError('session')
    rejected = paper.execute_proposal(
        idempotency_key="rej-mem-1",
        symbol="BTCUSD",
        direction="LONG",
        entry_price=Decimal("50000"),
        stop_loss=Decimal("49000"),
        targets=[{"label": "tp1", "price": "50500"}],  # RR=0.5 < min 2.0
        product=prod,
    )
    assert rejected.executed is False

    # Approved entry subtracts entry fee from realized_pnl & daily_realized_pnl
    ok = paper.execute_proposal(
        idempotency_key="ok-mem-1",
        symbol="BTCUSD",
        direction="LONG",
        entry_price=Decimal("50000"),
        stop_loss=Decimal("49500"),
        targets=[{"label": "tp1", "price": "51500"}],
        product=prod,
    )
    assert ok.executed is True
    acct = paper.get_account_summary()
    assert acct.realized_pnl < Decimal("0")
    assert acct.daily_realized_pnl == acct.realized_pnl

    # Idempotent replay succeeds even if is_trading_paused is turned ON later
    paper.update_configs(paper_config=PaperTradingConfig(is_trading_paused=True))
    replay = paper.execute_proposal(
        idempotency_key="ok-mem-1",
        symbol="BTCUSD",
        direction="LONG",
        entry_price=Decimal("50000"),
        stop_loss=Decimal("49500"),
        targets=[{"label": "tp1", "price": "51500"}],
        product=prod,
    )
    assert replay.idempotent_replay is True and replay.executed is True

    # Stop loss hits > 1% daily loss -> in-memory process_market_bar activates lockout_until
    paper.update_configs(paper_config=PaperTradingConfig(is_trading_paused=False))
    clk[0] = clk[0] + timedelta(minutes=5)
    paper.process_market_bar(
        symbol="BTCUSD",
        high_price=Decimal("50100"),
        low_price=Decimal("49400"),
        close_price=Decimal("49450"),
        bar_timestamp=clk[0],
    )
    assert paper.get_account_summary().lockout_until is not None

    # Performance summary respects execution_mode filter & populates breakdown/daily_series/rejections
    assert paper.get_performance_summary(execution_mode="backtest").executed_trades == 0
    perf = paper.get_performance_summary(execution_mode="paper")
    assert perf.executed_trades == 1
    assert perf.rejected_signals == 1
    assert len(perf.by_instrument) == 1
    assert len(perf.daily_series) == 1

    # Next UTC day clears lockout_until & rolls daily_realized_pnl
    clk[0] = clk[0] + timedelta(days=1)
    next_day_acct = paper.get_account_summary()
    assert next_day_acct.daily_realized_pnl == Decimal("0")
    assert next_day_acct.lockout_until is None

    # 2. Internal gap detection during hydrate_confirmed_candles
    sm = CandleStreamManager()
    t_h0 = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    sm.hydrate_confirmed_candles(
        "BTCUSD",
        "1h",
        [
            _make_candle("BTCUSD", "1h", t_h0),
            _make_candle("BTCUSD", "1h", t_h0 + timedelta(hours=2)),
        ],
    )
    assert sm.get_missing_timestamps("BTCUSD", "1h") == [t_h0 + timedelta(hours=1)]

    # 3. WS session clears tracker.last_candle_at across reconnects so stale loop never fires
    now_clk = [1000.0]
    ws = DeltaPublicWsClient(
        connect_fn=lambda _: asyncio.sleep(0, result=FakeWebSocket([])),  # type: ignore[arg-type]
        heartbeat_interval=5.0,
        pong_timeout=2.0,
        stale_feed_timeout=10.0,
        initial_feed_grace_period=20.0,
        clock_fn=lambda: now_clk[0],
    )
    await ws.subscribe_candles(["BTCUSD"], ["5m"])
    tracker = ws._feed_trackers[("BTCUSD", "5m")]
    tracker.last_candle_at = 500.0  # stale prior to outage
    now_clk[0] = 2000.0

    class _ImmediateCloseWs(FakeWebSocket):
        async def recv(self) -> str:
            ws._stopping = True
            raise asyncio.TimeoutError

    fake_sock = _ImmediateCloseWs([])
    await ws._run_session(fake_sock, is_reconnect=True, attempt=1)
    assert tracker.last_candle_at is None
    assert tracker.grace_until == 2020.0

    # 4. RAG memory cap + DB list_documents count without chunk load
    rag = RagService()
    rag.max_memory_documents = 3
    for idx in range(5):
        rag.ingest_document(
            KnowledgeDocumentInput(
                source_key=f"notes/doc-{idx}",
                title=f"Doc {idx}",
                doc_type="trading_note",
                content=f"Liquidity sweep checklist rule number {idx}.",
            )
        )
    docs, total_docs = rag.list_documents()
    assert total_docs == 3 and len(docs) == 3

    # 5. Secret redaction coverage (postgres://, psycopg2, case-insensitive, api_secret, Basic auth)
    raw_log = (
        "postgres://user:Secr3tPass@127.0.0.1:5432/tradosphere "
        "postgresql+psycopg2://tradosphere:P4ss@localhost/db "
        "bearer mytok12345 Basic YWRtaW46c2VjcmV0 "
        "X-Api-Key: secretkey999 api_secret=topsecretval password=hiddenpwd"
    )
    redacted = redact_secrets(raw_log)
    for secret_frag in ("Secr3tPass", "P4ss", "mytok12345", "YWRtaW46c2VjcmV0", "secretkey999", "topsecretval", "hiddenpwd"):
        assert secret_frag not in redacted
    assert "postgres://" not in _sanitize_text(raw_log)

    # 6. Options list_underlyings filters expired contracts & malformed expiry string doesn't crash analyze_chain
    now_opt = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    expired_dt = (now_opt - timedelta(hours=1)).isoformat()
    valid_dt = (now_opt + timedelta(days=2)).isoformat()

    def opt_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "id": 10,
                            "symbol": "C-BTC-50000-EXP",
                            "contract_type": "call_options",
                            "state": "expired",
                            "trading_status": "settled",
                            "settlement_time": expired_dt,
                            "underlying_asset": {"symbol": "BTC"},
                        },
                        {
                            "id": 11,
                            "symbol": "C-BTC-51000-BAD",
                            "contract_type": "call_options",
                            "state": "live",
                            "trading_status": "operational",
                            "settlement_time": "not-a-timestamp",
                            "underlying_asset": {"symbol": "BTC"},
                        },
                        {
                            "id": 12,
                            "symbol": "C-ETH-3000-LIVE",
                            "contract_type": "call_options",
                            "state": "live",
                            "trading_status": "operational",
                            "settlement_time": valid_dt,
                            "strike_price": "3000",
                            "contract_value": "0.01",
                            "tick_size": "0.1",
                            "underlying_asset": {"symbol": "ETH"},
                        },
                    ],
                    "meta": {"after": None},
                },
            )
        if request.url.path == "/v2/tickers":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {"symbol": "C-BTC-50000-EXP", "contract_type": "call_options", "underlying_asset_symbol": "BTC", "spot_price": "50000"},
                        {"symbol": "C-BTC-51000-BAD", "contract_type": "call_options", "underlying_asset_symbol": "BTC", "spot_price": "50000"},
                        {"symbol": "C-ETH-3000-LIVE", "contract_type": "call_options", "underlying_asset_symbol": "ETH", "spot_price": "3000"},
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        base_url="https://mock.delta", transport=httpx.MockTransport(opt_handler)
    ) as ohc:
        orc = DeltaRestClient(base_url="https://mock.delta", client=ohc)
        opt_svc = OptionsAnalyticsService(
            settings=Settings(_env_file=None),
            rest_client=orc,
            utc_now_fn=lambda: now_opt,
        )
        underlyings = await opt_svc.list_underlyings()
        assert [u.underlying_symbol for u in underlyings] == ["ETH"]
        # Bad settlement_time does not raise ValueError in analyze_chain
        btc_chain = await opt_svc.analyze_chain(underlying_symbol="BTC")
        assert btc_chain.data_source_status == "available"
