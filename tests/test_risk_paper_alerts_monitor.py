"""Comprehensive unit, integration, API, and recovery tests for Risk, Paper Trading,
Alerts, Autonomous Strategy Monitor, Multi-Provider AI, Options IV, Backtest API, and Soak Telemetry.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import httpx
import pytest

from tests._market_stubs import ticker_response_json
from app.ai.provider import AiProviderRegistry, GeminiProvider, OpenAiCompatibleProvider
from app.ai.service import AiResearchService
from app.alerts.service import AlertService
from app.config import Settings
from app.core.logging import redact_secrets
from app.core.telemetry import SystemTelemetryService
from app.database.session import DatabaseManager
from app.derivatives.black_scholes import compute_black_scholes_greeks, solve_implied_volatility
from app.derivatives.options_analytics import analyze_option_contract
from app.exchange.delta_rest import DeltaRestClient
from app.exchange.delta_ws import DeltaPublicWsClient
from app.exchange.schemas import DeltaProduct, DeltaTicker, InstrumentKind
from app.main import create_app
from app.market_data.normalizer import RESOLUTION_SECONDS
from app.paper_trading.schemas import PaperTradingConfig
from app.paper_trading.service import PaperTradingService
from app.risk.engine import evaluate_trade_risk
from app.risk.schemas import (
    ContractSpec,
    OpenPositionExposure,
    OptionQuoteSnapshot,
    RiskAccountSnapshot,
    RiskConfig,
    RiskTradeProposal,
)
from app.services.market_data_service import MarketDataService
from app.services.strategy_monitor import StrategyMonitorService


def _upgrade_sqlite(tmp_path: Path, name: str = "test_complete.db") -> tuple[str, DatabaseManager]:
    db_path = tmp_path / name
    db_url = f"sqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    return db_url, db


def _build_candles(symbol: str, res: str, count: int, end_open: datetime) -> list[dict[str, Any]]:
    step = RESOLUTION_SECONDS[res]  # type: ignore[index]
    start_s = int(end_open.timestamp()) - (count - 1) * step
    rows: list[dict[str, Any]] = []
    px = 50000.0
    for i in range(count):
        t = start_s + i * step
        o = px + i * 25.0
        c = o + 20.0
        rows.append(
            {
                "time": t,
                "open": o,
                "high": c + 15.0,
                "low": o - 10.0,
                "close": c,
                "volume": 200.0 + i,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 1. Deterministic Risk Engine Tests (Decimal, fail-closed, options checks)
# ---------------------------------------------------------------------------


def test_risk_engine_decimal_sizing_limits_cooldowns_and_options() -> None:
    now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    cfg = RiskConfig(
        risk_per_trade_pct=Decimal("0.01"),
        max_daily_loss_pct=Decimal("0.03"),
        max_open_positions=2,
        max_total_exposure_pct=Decimal("0.80"),
        max_exposure_per_instrument_pct=Decimal("0.50"),
        max_exposure_per_underlying_pct=Decimal("0.60"),
        min_risk_reward=Decimal("1.5"),
        cooldown_minutes_after_loss=30,
        cooldown_minutes_between_trades=5,
    )
    spec = ContractSpec(
        symbol="BTCUSD",
        underlying_symbol="BTC",
        instrument_kind=InstrumentKind.PERPETUAL,
        tick_size=Decimal("0.5"),
        contract_value=Decimal("0.001"),
        min_quantity=Decimal("1"),
        quantity_step=Decimal("1"),
        is_tradable=True,
    )
    account = RiskAccountSnapshot(
        equity=Decimal("10000"),
        available_cash=Decimal("10000"),
        daily_realized_pnl=Decimal("0"),
    )
    # 100 risk budget -> stop dist 500 * 0.001 = 0.5/contract -> 200 contracts = 10000 notional,
    # capped by max_exposure_per_instrument_pct (0.50 * 10000 = 5000 -> 100 contracts)
    decision = evaluate_trade_risk(
        proposal=RiskTradeProposal(
            symbol="BTCUSD",
            underlying_symbol="BTC",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49500"),
            target_price=Decimal("51000"),
            evaluation_time=now,
            contract_spec=spec,
        ),
        account=account,
        config=cfg,
    )
    assert decision.approved is True
    assert decision.computed_quantity == Decimal("100")
    assert decision.notional_exposure == Decimal("5000.000")
    assert decision.planned_risk_reward == Decimal("2")

    # Fail closed on missing contract spec
    missing_spec = evaluate_trade_risk(
        proposal=RiskTradeProposal(
            symbol="BTCUSD",
            underlying_symbol="BTC",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49500"),
            target_price=Decimal("51000"),
            evaluation_time=now,
            contract_spec=None,
        ),
        account=account,
        config=cfg,
    )
    assert missing_spec.approved is False
    assert any("missing" in r.lower() for r in missing_spec.rejection_reasons)

    # Reject post-loss cooldown & max open positions & daily loss lockout
    locked_account = RiskAccountSnapshot(
        equity=Decimal("10000"),
        available_cash=Decimal("10000"),
        daily_realized_pnl=Decimal("-350"),
        last_loss_at=now - timedelta(minutes=10),
        open_positions=[
            OpenPositionExposure(
                symbol="ETHUSD",
                underlying_symbol="ETH",
                instrument_kind=InstrumentKind.PERPETUAL,
                notional_exposure=Decimal("2000"),
            ),
            OpenPositionExposure(
                symbol="XRPUSD",
                underlying_symbol="XRP",
                instrument_kind=InstrumentKind.PERPETUAL,
                notional_exposure=Decimal("2000"),
            ),
        ],
    )
    blocked = evaluate_trade_risk(
        proposal=RiskTradeProposal(
            symbol="BTCUSD",
            underlying_symbol="BTC",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49500"),
            target_price=Decimal("51000"),
            evaluation_time=now,
            contract_spec=spec,
        ),
        account=locked_account,
        config=cfg,
    )
    assert blocked.approved is False
    assert blocked.trigger_lockout is True
    assert len(blocked.rejection_reasons) >= 3

    # Options-specific risk checks (reject stale/low OI/short expiry)
    opt_spec = ContractSpec(
        symbol="C-BTC-52000-020826",
        underlying_symbol="BTC",
        instrument_kind=InstrumentKind.CALL_OPTION,
        tick_size=Decimal("0.5"),
        contract_value=Decimal("0.001"),
        min_quantity=Decimal("1"),
        quantity_step=Decimal("1"),
        is_tradable=True,
        settlement_time=now + timedelta(hours=1),
    )
    opt_rejected = evaluate_trade_risk(
        proposal=RiskTradeProposal(
            symbol=opt_spec.symbol,
            underlying_symbol="BTC",
            direction="LONG",
            entry_price=Decimal("200"),
            stop_loss=Decimal("150"),
            target_price=Decimal("320"),
            evaluation_time=now,
            contract_spec=opt_spec,
            option_quote=OptionQuoteSnapshot(
                best_bid=Decimal("190"),
                best_ask=Decimal("250"),
                mark_price=Decimal("220"),
                oi_contracts=Decimal("2"),
                quote_timestamp=now - timedelta(seconds=300),
                is_tradable=True,
            ),
        ),
        account=account,
        config=cfg,
    )
    assert opt_rejected.approved is False
    assert any("expiry" in r.lower() for r in opt_rejected.rejection_reasons)
    assert any("stale" in r.lower() for r in opt_rejected.rejection_reasons)
    assert any("spread" in r.lower() for r in opt_rejected.rejection_reasons)
    assert any("open interest" in r.lower() for r in opt_rejected.rejection_reasons)


# ---------------------------------------------------------------------------
# 2. Paper Trading Lifecycle, Partial Exits, Restart Recovery & Journal
# ---------------------------------------------------------------------------


def test_paper_trading_lifecycle_partial_exits_idempotency_and_restart_recovery(
    tmp_path: Path,
) -> None:
    db_url, db1 = _upgrade_sqlite(tmp_path, "paper_lifecycle.db")
    t0 = datetime(2026, 8, 2, 10, 0, tzinfo=timezone.utc)
    alerts = AlertService(database_manager=db1)
    svc1 = PaperTradingService(
        database_manager=db1,
        alert_service=alerts,
        risk_config=RiskConfig(
            risk_per_trade_pct=Decimal("0.02"),
            max_exposure_per_instrument_pct=Decimal("0.50"),
        ),
        paper_config=PaperTradingConfig(
            starting_balance=Decimal("10000"),
            fee_rate=Decimal("0.0005"),
            slippage_bps=Decimal("0"),
            partial_exit_ratio=Decimal("0.5"),
            move_stop_to_breakeven_after_tp1=True,
        ),
        utc_now_fn=lambda: t0,
    )

    try:
        from app.exchange.schemas import DeltaProduct

        btc_product = DeltaProduct.model_validate(
            {
                "id": 1,
                "symbol": "BTCUSD",
                "contract_type": "perpetual_futures",
                "state": "live",
                "trading_status": "operational",
                "tick_size": "0.1",
                "contract_value": "0.001",
                "underlying_asset": {"symbol": "BTC"},
            }
        )
        outcome = svc1.execute_proposal(
            idempotency_key="paper-btc-001",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[
                {"label": "tp_1", "price": "51500", "risk_reward": "1.5"},
                {"label": "tp_2", "price": "53000", "risk_reward": "3.0"},
            ],
            product=btc_product,
        )
        assert outcome.executed is True
        assert outcome.position is not None
        qty = outcome.position.initial_quantity
        assert qty == Decimal("100")

        # Idempotent replay returns exact existing order without duplicating position
        replay = svc1.execute_proposal(
            idempotency_key="paper-btc-001",
            symbol="BTCUSD",
            direction="LONG",
            entry_price=Decimal("50000"),
            stop_loss=Decimal("49000"),
            targets=[{"label": "tp_1", "price": "51500"}],
        )
        assert replay.idempotent_replay is True
        _, open_total = svc1.list_positions(status="OPEN")
        assert open_total == 1

        # Trigger TP1 partial exit (50% closed, stop moves to breakeven)
        updated = svc1.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("51600"),
            low_price=Decimal("50000"),
            close_price=Decimal("51500"),
            bar_timestamp=t0 + timedelta(minutes=15),
        )
        assert len(updated) == 1
        assert updated[0].status == "OPEN"
        assert updated[0].remaining_quantity == Decimal("50")
        assert updated[0].stop_loss == Decimal("50000")
    finally:
        db1.close()

    # Simulated Restart Recovery with fresh PaperTradingService against same DB
    db2 = DatabaseManager(enabled=True, database_url=db_url)
    db2.connect()
    try:
        svc2 = PaperTradingService(
            database_manager=db2,
            utc_now_fn=lambda: t0 + timedelta(minutes=30),
        )
        positions_open, total_open = svc2.list_positions(status="OPEN")
        assert total_open == 1
        assert positions_open[0].remaining_quantity == Decimal("50")

        # Trigger TP2 final exit
        closed = svc2.process_market_bar(
            symbol="BTCUSD",
            high_price=Decimal("53100"),
            low_price=Decimal("51400"),
            close_price=Decimal("53000"),
            bar_timestamp=t0 + timedelta(minutes=30),
        )
        assert closed[0].status == "CLOSED"
        assert closed[0].realized_pnl > Decimal("0")
        assert closed[0].realized_r is not None and closed[0].realized_r > Decimal("0")

        perf = svc2.get_performance_summary(execution_mode="paper")
        assert perf.executed_trades == 1
        assert perf.winning_trades == 1
        assert perf.net_pnl > Decimal("0")

        acc = svc2.get_account_summary()
        assert acc.open_positions_count == 0
        assert acc.equity > Decimal("10000")
    finally:
        db2.close()


# ---------------------------------------------------------------------------
# 3. Deduplicated Alerts & Worker Supervision
# ---------------------------------------------------------------------------


def test_alert_deduplication_ack_resolve_and_reactivate(tmp_path: Path) -> None:
    _, db = _upgrade_sqlite(tmp_path, "alerts.db")
    try:
        alerts = AlertService(database_manager=db)
        a1 = alerts.raise_alert(
            alert_key="ws:BTCUSD",
            category="WEBSOCKET",
            severity="WARNING",
            symbol="BTCUSD",
            title="WS Disconnect",
            message="Disconnected",
        )
        a2 = alerts.raise_alert(
            alert_key="ws:BTCUSD",
            category="WEBSOCKET",
            severity="ERROR",
            symbol="BTCUSD",
            title="WS Disconnect",
            message="Disconnected again",
        )
        assert a1.id == a2.id
        assert a2.occurrence_count == 2

        acked = alerts.acknowledge_alert(a2.id)
        assert acked is not None and acked.status == "ACKNOWLEDGED"

        resolved = alerts.resolve_alert("ws:BTCUSD")
        assert resolved is not None and resolved.status == "RESOLVED"

        reactivated = alerts.raise_alert(
            alert_key="ws:BTCUSD",
            category="WEBSOCKET",
            severity="ERROR",
            symbol="BTCUSD",
            title="WS Disconnect",
            message="Disconnected 3rd time",
        )
        assert reactivated.status == "ACTIVE"
        assert reactivated.occurrence_count == 3
    finally:
        db.close()


@pytest.mark.asyncio
async def test_worker_supervision_restarts_and_alerts_on_crash() -> None:
    settings = Settings(_env_file=None, market_data_enabled=False)
    alerts = AlertService()
    md = MarketDataService(settings=settings, alert_service=alerts)
    attempts = 0

    async def flaky_worker() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("boom")
        md._stopping = True

    md._stopping = False
    await md._supervise_worker("backfill", flaky_worker)
    assert attempts == 2
    assert md._worker_restarts["backfill"] == 1
    items, total = alerts.list_alerts(category="WORKER")
    assert total == 1
    assert items[0].status == "RESOLVED"


# ---------------------------------------------------------------------------
# 4. Multi-Provider AI Registry, Gemini Native Adapter, Secret Redaction & RAG Upload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_provider_ai_registry_gemini_fallback_and_secret_redaction() -> None:
    captured_urls: list[str] = []
    captured_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        captured_headers.append(dict(request.headers))
        if "generativelanguage.googleapis.com" in str(request.url):
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "Deterministic NO_TRADE preserved.",
                                    "bull_case_notes": [],
                                    "bear_case_notes": [],
                                    "risk_considerations": ["Awaiting confirmation"],
                                    "uncertainty_statement": "Insufficient sweep",
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # Gemini native adapter parses response directly when healthy
        gemini_ok_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": json.dumps(
                                                {
                                                    "summary": "Gemini grounded summary",
                                                    "bull_case_notes": ["EMA aligned"],
                                                    "bear_case_notes": [],
                                                    "risk_considerations": ["Check spread"],
                                                    "uncertainty_statement": "Monitor 15m close",
                                                }
                                            )
                                        }
                                    ]
                                }
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 80,
                            "candidatesTokenCount": 40,
                            "totalTokenCount": 120,
                        },
                    },
                )
            )
        )
        gem = GeminiProvider(
            api_key="AIzaSySecretTestKey123456",
            model="gemini-2.5-flash",
            http_client=gemini_ok_client,
        )
        gem_resp = await gem.generate_structured_explanation(
            system_prompt="sys", user_prompt="usr", max_output_tokens=100, temperature=0.0
        )
        assert gem_resp.provider == "gemini"
        assert gem_resp.total_tokens == 120
        await gemini_ok_client.aclose()

        # Registry lists all 7 providers & enforces controlled fallback only when enabled
        settings = Settings(
            _env_file=None,
            ai_enabled=True,
            ai_provider="gemini",
            gemini_api_key="AIzaSySecretTestKey123456",
            groq_api_key="gsk_secret_groq_key_12345",
            ai_allow_fallback=True,
            ai_fallback_providers=["groq"],
        )
        reg = AiProviderRegistry(settings, http_client=http)
        statuses = reg.list_statuses()
        assert len(statuses) == 7
        assert {s.provider_id for s in statuses} == {
            "openai",
            "gemini",
            "anthropic",
            "groq",
            "openrouter",
            "openai_compatible",
            "local_openai",
        }
        # Never expose secret values in statuses
        assert "AIzaSy" not in json.dumps([s.model_dump(mode="json") for s in statuses])
        assert "gsk_" not in json.dumps([s.model_dump(mode="json") for s in statuses])
        gem_status = next(s for s in statuses if s.provider_id == "gemini")
        assert gem_status.model == "gemini-3.5-flash-lite"

        ai_svc = AiResearchService(settings=settings, provider_registry=reg)
        report = await ai_svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
        assert report.analysis_mode == "ai_assisted"
        assert report.provider == "groq"
        assert report.token_usage == {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
        }
        assert any("x-goog-api-key" in h for h in captured_headers)

        # Secret redaction filter
        masked = redact_secrets(
            "Err Bearer sk-abc12345678 AIzaSyTestKey123456 postgresql+psycopg://u:pw@127.0.0.1:5432/db"
        )
        assert "sk-abc" not in masked
        assert "AIzaSy" not in masked
        assert "pw" not in masked
    finally:
        await http.aclose()


# ---------------------------------------------------------------------------
# 5. Options IV Solver, Backtest API, Soak Telemetry, and PostgreSQL DDL Check
# ---------------------------------------------------------------------------


def test_options_iv_solver_recovers_volatility_without_fabricating_exchange_iv() -> None:
    bs = compute_black_scholes_greeks(
        option_type="call",
        spot=50000.0,
        strike=51000.0,
        time_to_expiry_years=0.05,
        iv=0.68,
        risk_free_rate=0.0,
    )
    assert bs.theoretical_price is not None
    solved_iv = solve_implied_volatility(
        option_type="call",
        market_price=bs.theoretical_price,
        spot=50000.0,
        strike=51000.0,
        time_to_expiry_years=0.05,
        risk_free_rate=0.0,
    )
    assert solved_iv == pytest.approx(0.68, abs=1e-4)

    # Arbitrage-violating price returns None
    assert (
        solve_implied_volatility(
            option_type="call",
            market_price=60000.0,
            spot=50000.0,
            strike=51000.0,
            time_to_expiry_years=0.05,
        )
        is None
    )


def test_end_to_end_api_routes_rag_upload_backtest_paper_alerts_and_soak(
    tmp_path: Path,
) -> None:
    db_url, db = _upgrade_sqlite(tmp_path, "api_e2e.db")
    eval_now = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    daily_prev = eval_now.replace(hour=0, minute=0) - timedelta(days=1)
    candles_by_res = {
        "4h": _build_candles("BTCUSD", "4h", 40, eval_now - timedelta(hours=4)),
        "1h": _build_candles("BTCUSD", "1h", 40, eval_now - timedelta(hours=1)),
        "15m": _build_candles("BTCUSD", "15m", 80, eval_now - timedelta(minutes=15)),
        "5m": _build_candles("BTCUSD", "5m", 80, eval_now - timedelta(minutes=5)),
        "1d": [
            {
                "time": int(daily_prev.timestamp()),
                "open": 49800.0,
                "high": 51000.0,
                "low": 49500.0,
                "close": 50500.0,
                "volume": 5000.0,
            }
        ],
    }

    def rest_handler(request: httpx.Request) -> httpx.Response:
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
        if request.url.path == "/v2/history/candles":
            res = request.url.params.get("resolution", "15m")
            return httpx.Response(
                200, json={"success": True, "result": candles_by_res.get(res, [])}
            )
        if request.url.path == "/v2/tickers/BTCUSD":
            # Live executable price at the manual limit, so the paper entry is marketable.
            return httpx.Response(200, json=ticker_response_json("BTCUSD", 50000.0))
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_enabled=True,
        database_url=db_url,
        market_data_enabled=False,
    )
    app = create_app(settings=settings, database_manager=db)
    http = httpx.AsyncClient(
        base_url="https://mock.delta", transport=httpx.MockTransport(rest_handler)
    )
    md = MarketDataService(
        settings=settings,
        rest_client=DeltaRestClient(base_url="https://mock.delta", client=http),
        database_manager=db,
    )
    app.state.market_data_service = md

    try:
        with TestClient(app) as client:
            # 1. Security headers present
            h_resp = client.get("/health")
            assert h_resp.status_code == 200
            assert h_resp.headers.get("x-content-type-options") == "nosniff"
            assert h_resp.headers.get("x-frame-options") == "DENY"

            # 2. AI providers registry
            prov_resp = client.get("/ai/providers")
            assert prov_resp.status_code == 200
            assert len(prov_resp.json()["providers"]) == 7

            # 3. RAG file upload validation (reject unsupported extension, accept .md)
            bad_up = client.post(
                "/rag/documents/upload",
                json={
                    "filename": "malware.exe",
                    "source_key": "uploads/bad",
                    "title": "Bad",
                    "doc_type": "trading_note",
                    "content": "hello",
                },
            )
            assert bad_up.status_code == 422

            good_up = client.post(
                "/rag/documents/upload",
                json={
                    "filename": "playbook.md",
                    "source_key": "uploads/playbook",
                    "title": "Playbook",
                    "doc_type": "strategy_doc",
                    "content": "Always confirm EMA9 alignment across 4H, 1H, 15M, 5M.",
                },
            )
            assert good_up.status_code == 200
            assert good_up.json()["status"] == "created"

            # 4. Paper trading order -> close -> performance summary
            ord_resp = client.post(
                "/paper/orders",
                json={
                    "symbol": "BTCUSD",
                    "direction": "LONG",
                    "entry_price": 50000,
                    "stop_loss": 49500,
                    "targets": [51000],
                },
            )
            assert ord_resp.status_code == 200
            ord_data = ord_resp.json()
            assert ord_data["executed"] is True
            pos_id = ord_data["position"]["id"]

            close_resp = client.post(
                f"/paper/positions/{pos_id}/close",
                json={"exit_price": 50800, "reason": "TEST_EXIT"},
            )
            assert close_resp.status_code == 200
            assert close_resp.json()["status"] == "CLOSED"

            perf_resp = client.get("/performance/summary", params={"execution_mode": "paper"})
            assert perf_resp.status_code == 200
            assert perf_resp.json()["executed_trades"] == 1
            assert perf_resp.json()["winning_trades"] == 1

            # 5. Backtest execution API
            bt_resp = client.post(
                "/backtests/run",
                json={
                    "symbol": "BTCUSD",
                    "trigger_timeframe": "15m",
                    "lookback_days": 7,
                    "initial_capital": 10000,
                    "position_notional": 1000,
                    "fee_rate": 0.0005,
                    "slippage_bps": 5,
                    "train_ratio": 0.7,
                    "fetch_missing_from_exchange": True,
                },
            )
            assert bt_resp.status_code == 200
            assert bt_resp.json()["trigger_timeframe"] == "15m"

            # 6. System resource & soak telemetry + retention cleanup
            sys_resp = client.get("/health/system")
            assert sys_resp.status_code == 200
            soak_resp = client.get("/monitoring/soak")
            assert soak_resp.status_code == 200
            assert soak_resp.json()["soak_72h_completed"] is False

            telemetry: SystemTelemetryService = app.state.telemetry_service
            cleanup_res = telemetry.run_retention_cleanup()
            assert "soak_deleted" in cleanup_res
    finally:
        asyncio.run(http.aclose())
        db.close()


def test_alembic_postgresql_offline_ddl_renders_all_tables(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify Alembic migrations 0001..0003 render valid PostgreSQL DDL cleanly."""
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option(
        "sqlalchemy.url", "postgresql+psycopg://tradosphere:test@127.0.0.1:5432/tradosphere"
    )
    command.upgrade(cfg, "head", sql=True)
    ddl = capsys.readouterr().out
    for table in (
        "paper_accounts",
        "paper_positions",
        "paper_orders",
        "paper_fills",
        "risk_configs",
        "risk_events",
        "system_alerts",
        "soak_health_snapshots",
    ):
        assert f"CREATE TABLE {table}" in ddl


@pytest.mark.asyncio
async def test_all_seven_ai_providers_health_timeouts_and_selection() -> None:
    """Verify all 7 AI provider adapters, runtime selection, health checks, and timeout errors."""
    seen_auth: dict[str, tuple[str, dict[str, str]]] = {}

    def multi_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        headers = {k.lower(): v for k, v in request.headers.items()}
        if "timeout.local" in url:
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if "error.local" in url:
            return httpx.Response(502, json={"error": "bad gateway"})
        if "generativelanguage.googleapis.com" in url:
            seen_auth["gemini"] = (url, headers)
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
                    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "totalTokenCount": 8},
                },
            )
        if "api.anthropic.com" in url:
            seen_auth["anthropic"] = (url, headers)
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": '{"ok": true}'}],
                    "usage": {"input_tokens": 5, "output_tokens": 3},
                },
            )
        # OpenAI-compatible (OpenAI, Groq, OpenRouter, custom, local)
        if "api.openai.com" in url:
            seen_auth["openai"] = (url, headers)
        elif "api.groq.com" in url:
            seen_auth["groq"] = (url, headers)
        elif "openrouter.ai" in url:
            seen_auth["openrouter"] = (url, headers)
        elif "127.0.0.1:11434" in url:
            seen_auth["local_openai"] = (url, headers)
        else:
            seen_auth["openai_compatible"] = (url, headers)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(multi_handler))
    try:
        settings = Settings(
            _env_file=None,
            ai_enabled=False,
            ai_provider="disabled",
            openai_api_key="sk-openai-test-12345",
            gemini_api_key="AIzaSyGeminiTest12345",
            anthropic_api_key="sk-ant-test-12345",
            groq_api_key="gsk_groq_test_12345",
            openrouter_api_key="sk-or-test-12345",
            ai_api_key="sk-custom-test-12345",
            ai_api_base_url="https://custom.ai.local/v1",
            local_ai_enabled=True,
            local_ai_base_url="http://127.0.0.1:11434/v1",
        )
        reg = AiProviderRegistry(settings, http_client=http)

        # Health check every single one of the 7 providers
        for pid in (
            "openai",
            "gemini",
            "anthropic",
            "groq",
            "openrouter",
            "openai_compatible",
            "local_openai",
        ):
            st = await reg.check_health(pid)
            assert st.last_health_ok is True, f"{pid} failed health check: {st.last_error}"
            assert st.total_requests == 1
            assert st.total_tokens == 8

        assert seen_auth["gemini"][1]["x-goog-api-key"] == "AIzaSyGeminiTest12345"
        assert seen_auth["anthropic"][1]["x-api-key"] == "sk-ant-test-12345"
        assert seen_auth["openrouter"][1].get("x-title") == "Tradosphere AI"
        assert "authorization" not in seen_auth["local_openai"][1]

        # Timeout handling (configured via settings; runtime arbitrary base_url override is rejected)
        timeout_reg = AiProviderRegistry(
            settings.model_copy(update={"ai_api_base_url": "https://timeout.local/v1"}),
            http_client=http,
        )
        timeout_st = await timeout_reg.check_health("openai_compatible")
        assert timeout_st.last_health_ok is False
        assert timeout_st.last_error is not None and "timed out" in timeout_st.last_error.lower()

        # HTTP error handling without secret leakage
        err_reg = AiProviderRegistry(
            settings.model_copy(update={"ai_api_base_url": "https://error.local/v1"}),
            http_client=http,
        )
        err_st = await err_reg.check_health("openai_compatible")
        assert err_st.last_health_ok is False
        assert err_st.last_error is not None and "502" in err_st.last_error
        assert "sk-custom" not in err_st.last_error
    finally:
        await http.aclose()

    # FastAPI runtime selection + unconfigured health check + 422 on unknown provider
    # Selecting a provider requires it to be configured; this used to pass only when a
    # real GEMINI_API_KEY leaked in from the shell environment.
    app = create_app(
        settings=Settings(
            _env_file=None,
            market_data_enabled=False,
            database_enabled=False,
            gemini_api_key="test-gemini-key",
        )
    )
    with TestClient(app) as client:
        sel = client.put("/ai/providers/select", json={"provider_id": "gemini", "model": "gemini-2.5-flash"})
        assert sel.status_code == 200
        assert sel.json()["active_provider"] == "gemini"

        bad_sel = client.put("/ai/providers/select", json={"provider_id": "unknown_vendor"})
        assert bad_sel.status_code == 422

        unconf = client.post("/ai/providers/anthropic/health")
        assert unconf.status_code == 200
        assert unconf.json()["last_health_ok"] is False
        assert "not configured" in (unconf.json()["last_error"] or "").lower()
