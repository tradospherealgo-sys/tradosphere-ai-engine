"""Isolated deterministic tests for PostgreSQL-compatible DB persistence, migrations, daily 1d integration, and APIs."""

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
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.backtesting import BacktestConfig, HistoricalDataset, run_backtest
from app.config import Settings
from app.database import (
    BacktestRepository,
    BacktestRunRecord,
    Base,
    CandleRecord,
    DatabaseManager,
    MarketDataRepository,
    StrategyEvaluationRecord,
    StrategyRepository,
    TradeFillRecord,
    TradeJournalRecord,
)
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.delta_ws import DeltaPublicWsClient
from app.exchange.schemas import InstrumentKind
from app.main import create_app
from app.market_data.daily import normalize_daily_candles
from app.market_data.normalizer import (
    MalformedCandleError,
    NormalizedCandle,
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
)
from app.services.market_data_service import MarketDataService
from app.strategy.schemas import DailyCandle


class _MockWsConn:
    def __init__(self) -> None:
        self._incoming: asyncio.Queue[object] = asyncio.Queue()
        self.sent: list[str] = []
        self.closed = False

    def push(self, item: object) -> None:
        self._incoming.put_nowait(item)

    async def send(self, message: str | bytes) -> None:
        text = message if isinstance(message, str) else message.decode()
        self.sent.append(text)
        parsed = json.loads(text)
        if parsed.get("type") == "subscribe":
            self._incoming.put_nowait(
                json.dumps(
                    {
                        "type": "subscriptions",
                        "channels": parsed["payload"]["channels"],
                    }
                )
            )

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[return-value]

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True


def _make_candle(
    symbol: str,
    res: str,
    ts: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    v: float = 10.0,
    *,
    is_complete: bool = True,
) -> NormalizedCandle:
    return NormalizedCandle(
        symbol=symbol,
        resolution=res,  # type: ignore[arg-type]
        timestamp=ts,
        close_time=ts + timedelta(seconds=RESOLUTION_SECONDS[res]),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=v,
        is_complete=is_complete,
        is_future=False,
    )


def _trend_candles(
    symbol: str,
    res: str,
    end_time: datetime,
    count: int,
    *,
    start_price: float,
    step_delta: float,
) -> list[NormalizedCandle]:
    step = timedelta(seconds=RESOLUTION_SECONDS[res])
    first = end_time - step * count
    items: list[NormalizedCandle] = []
    for i in range(count):
        base = start_price + i * step_delta
        o = base
        c = base + 0.4 * step_delta
        h = max(o, c) + 0.3
        l = min(o, c) - 0.3
        items.append(_make_candle(symbol, res, first + step * i, o, h, l, c))
    return items


def test_alembic_migrations_upgrade_downgrade_and_postgresql_ddl(tmp_path: Path) -> None:
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    alembic_cfg = AlembicConfig("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(alembic_cfg, "head")

    engine = create_engine(db_url)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        expected_tables = {
            "accounts",
            "instruments",
            "candles",
            "strategy_definitions",
            "strategy_configs",
            "backtest_runs",
            "strategy_evaluations",
            "trade_journal_entries",
            "trade_fills",
            "alembic_version",
        }
        assert expected_tables.issubset(tables)
        candle_uniques = {uc["name"] for uc in inspector.get_unique_constraints("candles")}
        assert "uq_candles_instrument_res_open" in candle_uniques
    finally:
        engine.dispose()

    command.downgrade(alembic_cfg, "base")
    engine2 = create_engine(db_url)
    try:
        tables_after = set(inspect(engine2).get_table_names())
        assert "candles" not in tables_after
        assert "trade_journal_entries" not in tables_after
    finally:
        engine2.dispose()

    # Verify PostgreSQL dialect DDL emits NUMERIC(28, 10), TIMESTAMPTZ, and JSONB cleanly
    pg_dialect = postgresql.dialect()
    candles_ddl = str(CreateTable(Base.metadata.tables["candles"]).compile(dialect=pg_dialect))
    assert "NUMERIC(28, 10)" in candles_ddl
    assert "TIMESTAMP WITH TIME ZONE" in candles_ddl
    assert "uq_candles_instrument_res_open" in candles_ddl

    evals_ddl = str(
        CreateTable(Base.metadata.tables["strategy_evaluations"]).compile(dialect=pg_dialect)
    )
    assert "JSONB" in evals_ddl


def test_db_lifecycle_duplicate_prevention_rollback_and_decimal_precision(tmp_path: Path) -> None:
    db_path = tmp_path / "repo_test.db"
    db = DatabaseManager(enabled=True, database_url=f"sqlite:///{db_path.as_posix()}")
    status = db.connect()
    assert status.connected is True
    assert status.status == "connected"
    Base.metadata.create_all(db.engine)  # type: ignore[arg-type]

    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    # 1. Exact decimal precision & duplicate candle upsert protection
    with db.session() as session:
        provisional = _make_candle(
            "BTCUSD", "5m", t0, 91234.1234567891, 91235.5, 91233.0, 91234.9, 12.34567891,
            is_complete=False,
        )
        MarketDataRepository.upsert_candles(
            session, symbol="BTCUSD", resolution="5m", candles=[provisional], source="delta_ws"
        )
        # Promote provisional -> confirmed
        confirmed = _make_candle(
            "BTCUSD", "5m", t0, 91234.1234567891, 91236.0, 91232.0, 91235.1234567895, 50.0,
            is_complete=True,
        )
        MarketDataRepository.upsert_candles(
            session, symbol="BTCUSD", resolution="5m", candles=[confirmed], source="delta_rest"
        )
        # Attempt stale provisional overwrite -> MUST NOT overwrite confirmed!
        stale_ws = _make_candle(
            "BTCUSD", "5m", t0, 90000.0, 90001.0, 89999.0, 90000.5, 1.0, is_complete=False
        )
        MarketDataRepository.upsert_candles(
            session, symbol="BTCUSD", resolution="5m", candles=[stale_ws], source="delta_ws"
        )

    with db.session() as session:
        rows, total = MarketDataRepository.get_candles(
            session, symbol="BTCUSD", resolution="5m", include_provisional=True
        )
        assert total == 1
        assert rows[0].is_complete is True
        assert rows[0].is_provisional is False
        assert rows[0].open == Decimal("91234.1234567891")
        assert rows[0].close == Decimal("91235.1234567895")

    # 2. Transaction rollback atomicity
    with pytest.raises(RuntimeError, match="forced abort"):
        with db.session() as session:
            MarketDataRepository.upsert_instrument(session, symbol="ETHUSD")
            raise RuntimeError("forced abort")

    with db.session() as session:
        rows_eth, total_eth = MarketDataRepository.get_candles(
            session, symbol="ETHUSD", resolution="5m", include_provisional=True
        )
        assert rows_eth == [] and total_eth == 0
        from app.database.models import InstrumentRecord

        assert session.scalar(
            select(InstrumentRecord).where(InstrumentRecord.symbol == "ETHUSD")
        ) is None

    db.close()
    assert db.get_status().connected is False


def test_backtest_journal_persistence_idempotency_and_api_queries(tmp_path: Path) -> None:
    db_path = tmp_path / "bt_api.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    alembic_cfg = AlembicConfig("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()

    # Run real deterministic strategy backtest on valid bullish setup dataset
    eval_end = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    prev_day = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    step = timedelta(minutes=15)
    first_15m = eval_end - step * 40
    candles_15m: list[NormalizedCandle] = []
    for i in range(40):
        dt = first_15m + step * i
        if i < 15:
            o, h, l, c = 94.0 + i * 0.2, 97.5 + i * 0.2, 93.5 + i * 0.2, 94.2 + i * 0.2
        elif i in (15, 16, 17):
            o, h, l, c = 96.0, 96.5, 93.8 - (i - 15) * 0.3, 94.0
        elif i == 18:
            o, h, l, c = 94.0, 94.5, 92.60, 93.4
        elif i in (19, 20, 21):
            o, h, l, c = 93.5 + (i - 19) * 0.4, 95.5 + (i - 19) * 0.5, 93.1, 94.2 + (i - 19) * 0.5
        elif i == 22:
            o, h, l, c = 95.5, 99.0, 95.0, 96.0
        elif i in (23, 24):
            o, h, l, c = 96.0, 97.0, 93.2, 93.6
        elif i == 25:
            o, h, l, c = 93.4, 94.0, 92.10, 93.10
        elif i <= 31:
            base = 93.5 + (i - 25) * 1.4
            o, h, l, c = base, base + 0.8, base - 0.3, base + 0.6
        elif i == 32:
            o, h, l, c = 96.0, 96.2, 92.75, 95.0
        else:
            base = 96.0 + (i - 32) * 3.0
            o, h, l, c = base, base + 2.5, base - 0.5, base + 2.0
        candles_15m.append(_make_candle("BTCUSD", "15m", dt, o, h, l, c))

    dataset = HistoricalDataset(
        symbol="BTCUSD",
        market_type=InstrumentKind.PERPETUAL,
        start_time=first_15m,
        end_time=eval_end,
        series_by_resolution={
            "4h": NormalizedCandleSeries(
                symbol="BTCUSD",
                resolution="4h",
                candles=_trend_candles("BTCUSD", "4h", eval_end, 35, start_price=80.0, step_delta=1.0),
                missing_timestamps=[],
            ),
            "1h": NormalizedCandleSeries(
                symbol="BTCUSD",
                resolution="1h",
                candles=_trend_candles("BTCUSD", "1h", eval_end, 35, start_price=85.0, step_delta=0.8),
                missing_timestamps=[],
            ),
            "15m": NormalizedCandleSeries(
                symbol="BTCUSD", resolution="15m", candles=candles_15m, missing_timestamps=[]
            ),
            "5m": NormalizedCandleSeries(
                symbol="BTCUSD",
                resolution="5m",
                candles=_trend_candles("BTCUSD", "5m", eval_end, 60, start_price=90.0, step_delta=0.4),
                missing_timestamps=[],
            ),
        },
        daily_candles=[
            DailyCandle(
                symbol="BTCUSD",
                timestamp=prev_day,
                close_time=prev_day + timedelta(days=1),
                open=95.0,
                high=112.0,
                low=90.0,
                close=101.0,
                volume=1000.0,
                is_complete=True,
                is_future=False,
            )
        ],
    )

    cfg1 = BacktestConfig(fee_rate=0.0005, slippage_bps=5.0)
    res1 = run_backtest(dataset, config=cfg1)

    with db.session() as session:
        MarketDataRepository.upsert_candles(
            session, symbol="BTCUSD", resolution="15m", candles=candles_15m, source="delta_rest"
        )
        MarketDataRepository.upsert_daily_candles(
            session, symbol="BTCUSD", candles=dataset.daily_candles, source="delta_rest"
        )
        run1 = BacktestRepository.persist_backtest_result(session, res1, run_key="run-v1")
        # Task retry with identical run_key MUST NOT duplicate records
        run1_retry = BacktestRepository.persist_backtest_result(session, res1, run_key="run-v1")
        assert run1_retry.id == run1.id

        # Second backtest with modified config creates separate immutable history
        cfg2 = BacktestConfig(fee_rate=0.001, slippage_bps=10.0)
        res2 = run_backtest(dataset, config=cfg2)
        run2 = BacktestRepository.persist_backtest_result(session, res2, run_key="run-v2")
        assert run2.id != run1.id

        assert session.query(BacktestRunRecord).count() == 2
        assert session.query(TradeJournalRecord).count() == len(res1.journal) + len(res2.journal)
        assert session.query(TradeFillRecord).count() >= 4  # entry+exit fills for both runs
        assert session.query(StrategyEvaluationRecord).count() == len(res1.journal) + len(res2.journal)

    # Query via FastAPI endpoints (with market_data_enabled=False)
    settings = Settings(
        _env_file=None,
        market_data_enabled=False,
        database_enabled=True,
        database_url=db_url,
    )
    app = create_app(settings=settings, database_manager=db)
    with TestClient(app) as client:
        assert client.get("/health").json()["status"] == "healthy"
        assert client.get("/health/ready").status_code == 200
        assert client.get("/health/database").status_code == 200
        assert client.get("/health/database").json()["status"] == "connected"

        hist = client.get(
            "/market-data/history",
            params={"symbol": "BTCUSD", "resolution": "15m", "limit": 10, "offset": 5},
        )
        assert hist.status_code == 200
        assert hist.json()["total"] == 40
        assert len(hist.json()["items"]) == 10

        # Naive query timestamps rejected cleanly
        assert client.get(
            "/market-data/history",
            params={"symbol": "BTCUSD", "resolution": "15m", "start": "2026-12-15T00:00:00"},
        ).status_code == 422

        sigs = client.get(
            "/strategy/signals",
            params={"symbol": "BTCUSD", "direction": "NO_TRADE", "limit": 5},
        )
        assert sigs.status_code == 200
        assert sigs.json()["total"] > 0

        journal = client.get(
            "/journal/entries",
            params={
                "symbol": "BTCUSD",
                "direction": "LONG",
                "outcome": "WIN",
                "backtest_run_id": run1.id,
            },
        )
        assert journal.status_code == 200
        j_data = journal.json()
        assert j_data["total"] >= 1
        assert len(j_data["items"][0]["fills"]) == 2
        assert Decimal(str(j_data["items"][0]["fees"])) > Decimal("0")

        runs = client.get("/backtests/runs", params={"symbol": "BTCUSD"})
        assert runs.status_code == 200
        assert runs.json()["total"] == 2

        detail = client.get(f"/backtests/runs/{run1.id}")
        assert detail.status_code == 200
        assert detail.json()["backtest_config_hash"] == res1.config_hash
        assert client.get("/backtests/runs/nonexistent").status_code == 404

    db.close()


@pytest.mark.asyncio
async def test_daily_session_boundaries_rollover_cache_and_failure_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "daily_svc.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    alembic_cfg = AlembicConfig("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    # Test strict UTC boundary rejection on unaligned 1d timestamps
    with pytest.raises(MalformedCandleError, match="00:00Z"):
        normalize_daily_candles(
            [
                {
                    "time": int(datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc).timestamp()),
                    "open": 100.0,
                    "high": 110.0,
                    "low": 95.0,
                    "close": 105.0,
                    "volume": 500.0,
                }
            ],
            symbol="BTCUSD",
        )

    day_14 = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    day_15 = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    current_clock = [datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)]
    daily_fetch_calls: list[int] = []
    fail_daily = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "meta": {"after": None, "before": None, "limit": 100, "total_count": 1},
                    "result": [
                        {
                            "id": 1,
                            "symbol": "BTCUSD",
                            "contract_type": "perpetual_futures",
                            "state": "live",
                            "trading_status": "operational",
                        }
                    ],
                },
            )
        if request.url.path == "/v2/history/candles":
            res = request.url.params.get("resolution")
            if res == "1d":
                daily_fetch_calls.append(int(current_clock[0].timestamp()))
                if fail_daily[0]:
                    return httpx.Response(502, text="bad gateway")
                # Return completed days plus forming day (today) so service filters forming out
                rows = [
                    {
                        "time": int(day_14.timestamp()),
                        "open": 95.0,
                        "high": 112.0,
                        "low": 90.0,
                        "close": 101.0,
                        "volume": 1000.0,
                    }
                ]
                if current_clock[0] >= datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc):
                    rows.append(
                        {
                            "time": int(day_15.timestamp()),
                            "open": 101.0,
                            "high": 115.0,
                            "low": 98.0,
                            "close": 110.0,
                            "volume": 1200.0,
                        }
                    )
                else:
                    # Include Dec 15 forming candle on Dec 15 to verify it is NEVER stored as complete
                    rows.append(
                        {
                            "time": int(day_15.timestamp()),
                            "open": 101.0,
                            "high": 120.0,
                            "low": 99.0,
                            "close": 118.0,
                            "volume": 300.0,
                        }
                    )
                return httpx.Response(200, json={"success": True, "result": rows})
            return httpx.Response(200, json={"success": True, "result": []})
        return httpx.Response(404)

    ws = _MockWsConn()

    async def connect_fn(_: str) -> _MockWsConn:
        return ws

    settings = Settings(
        _env_file=None,
        market_data_symbols=["BTCUSD"],
        market_data_resolutions=["5m"],
        market_data_daily_lookback_days=1,
        market_data_daily_refresh_interval_seconds=60.0,
        market_data_ws_persist_flush_interval_seconds=0.05,
        database_enabled=True,
        database_url=db_url,
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest_client = DeltaRestClient(client=http_client, max_retries=0, retry_backoff_seconds=0.0)
    ws_client = DeltaPublicWsClient(connect_fn=connect_fn)
    db = DatabaseManager.from_settings(settings)
    service = MarketDataService(
        settings=settings,
        rest_client=rest_client,
        ws_client=ws_client,
        database_manager=db,
        utc_now_fn=lambda: current_clock[0],
    )

    try:
        await service.start()
        assert len(daily_fetch_calls) == 1
        assert service.get_health_status().daily_data.status == "ready"
        completed_days = await service.get_completed_daily_candles("BTCUSD")
        assert [d.timestamp for d in completed_days] == [day_14]

        # Re-invoking before UTC midnight avoids duplicate 1d REST API calls
        await service.refresh_daily_candles()
        assert len(daily_fetch_calls) == 1

        # Push WS provisional candle and verify non-blocking DB write
        c_open = int(datetime(2026, 12, 15, 9, 55, tzinfo=timezone.utc).timestamp())
        ws.push(
            json.dumps(
                {
                    "type": "candlestick_5m",
                    "sy": "BTCUSD",
                    "res": "5m",
                    "cst": c_open * 1_000_000,
                    "ts": (c_open + 30) * 1_000_000,
                    "o": 100.0,
                    "h": 101.0,
                    "l": 99.5,
                    "c": 100.5,
                    "v": 50.0,
                }
            )
        )
        for _ in range(30):
            if service.get_health_status().persistence.successful_writes >= 3:
                break
            await asyncio.sleep(0.02)

        with db.session() as session:
            db_daily = MarketDataRepository.get_daily_candles(session, symbol="BTCUSD")
            assert [d.timestamp for d in db_daily] == [day_14]
            ws_rows, ws_total = MarketDataRepository.get_candles(
                session, symbol="BTCUSD", resolution="5m", include_provisional=True
            )
            assert ws_total == 1 and ws_rows[0].is_provisional is True

        # Advance past UTC midnight -> fails first (degraded, no fabricated pivot), then recovers!
        current_clock[0] = datetime(2026, 12, 16, 0, 5, tzinfo=timezone.utc)
        fail_daily[0] = True
        await service.refresh_daily_candles()
        assert len(daily_fetch_calls) == 2
        assert service.get_health_status().daily_data.status == "degraded"

        fail_daily[0] = False
        await service.refresh_daily_candles()
        assert len(daily_fetch_calls) == 3
        assert service.get_health_status().daily_data.status == "ready"
        completed_after = await service.get_completed_daily_candles("BTCUSD")
        assert [d.timestamp for d in completed_after] == [day_14, day_15]

        # Strategy evaluation receives completed daily sessions seamlessly & persists evaluation
        setup = await service.evaluate_strategy("BTCUSD")
        assert setup.direction == "NO_TRADE"
        with db.session() as session:
            evals, eval_total = StrategyRepository.list_evaluations(session, symbol="BTCUSD")
            assert eval_total == 1
            assert evals[0][0].direction == "NO_TRADE"
    finally:
        await service.stop()
        await http_client.aclose()


@pytest.mark.asyncio
async def test_persistence_disabled_and_database_failure_visibility() -> None:
    # 1. Persistence disabled retains full app liveness and reports disabled clearly
    disabled_settings = Settings(
        _env_file=None, market_data_enabled=False, database_enabled=False
    )
    app_disabled = create_app(settings=disabled_settings)
    with TestClient(app_disabled) as client:
        assert client.get("/health").json()["status"] == "healthy"
        db_resp = client.get("/health/database")
        assert db_resp.status_code == 200
        assert db_resp.json()["status"] == "disabled"
        assert db_resp.json()["enabled"] is False
        assert client.get(
            "/market-data/history", params={"symbol": "BTCUSD", "resolution": "5m"}
        ).status_code == 503

    # 2. Database enabled but unreachable -> API stays up, readiness returns 503, writes record failure cleanly
    bad_settings = Settings(
        _env_file=None,
        market_data_enabled=False,
        database_enabled=True,
        database_url="postgresql+psycopg://tradosphere:super_secret_pw@127.0.0.1:1/nonexistent",
        database_pool_timeout_seconds=1.0,
    )
    service = MarketDataService(settings=bad_settings)
    app_bad_db = create_app(settings=bad_settings, market_data_service=service)
    with TestClient(app_bad_db) as client:
        # Liveness stays up, but the service must not claim to be healthy.
        assert client.get("/health/live").status_code == 200
        overall = client.get("/health").json()
        assert overall["status"] == "unhealthy"
        assert any(c["name"] == "database" and c["state"] == "fail" for c in overall["checks"])
        assert "super_secret_pw" not in str(overall)
        assert client.get("/health/ready").status_code == 503
        db_resp = client.get("/health/database")
        assert db_resp.status_code == 503
        body = db_resp.json()
        assert body["enabled"] is True
        assert body["connected"] is False
        assert body["status"] == "unavailable"
        assert "super_secret_pw" not in json.dumps(body)

        # Simulated write fails cleanly, does NOT claim success
        await service._run_db_write(
            lambda: (_ for _ in ()).throw(RuntimeError("DB down"))
        )
        p_status = service.get_health_status().persistence
        assert p_status.last_write_ok is False
        assert p_status.failed_writes == 1
        assert p_status.status == "unavailable"
