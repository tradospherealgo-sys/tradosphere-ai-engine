"""Deterministic unit, integration, and API tests for Task 14 (AI, RAG, and Options)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.ai.provider import (
    AiProviderError,
    AnthropicProvider,
    OpenAiCompatibleProvider,
    build_ai_provider,
)
from app.ai.service import AiResearchService
from app.config import Settings
from app.database.models import (
    AiResearchReportRecord,
    KnowledgeChunkRecord,
    KnowledgeDocumentRecord,
)
from app.database.session import DatabaseManager
from app.derivatives.black_scholes import compute_black_scholes_greeks
from app.derivatives.options_analytics import OptionsAnalyticsService, analyze_option_contract
from app.exchange.delta_rest import DeltaRestClient, DeltaRestError
from app.exchange.schemas import DeltaProduct, DeltaTicker
from app.main import create_app
from app.rag.schemas import KnowledgeDocumentInput
from app.rag.service import RagService
from app.services.market_data_service import MarketDataService


# ---------------------------------------------------------------------------
# 1. Black-Scholes verification & insufficient-input guards
# ---------------------------------------------------------------------------


def test_black_scholes_matches_reference_values_and_put_call_parity() -> None:
    """Verify European BS outputs against known textbook benchmarks (S=K=100, T=1y, r=5%, iv=20%)."""
    s, k, t, r, iv = 100.0, 100.0, 1.0, 0.05, 0.20
    call = compute_black_scholes_greeks(
        option_type="call", spot=s, strike=k, time_to_expiry_years=t, iv=iv, risk_free_rate=r
    )
    put = compute_black_scholes_greeks(
        option_type="put", spot=s, strike=k, time_to_expiry_years=t, iv=iv, risk_free_rate=r
    )

    assert call.calculation_status == "computed"
    assert put.calculation_status == "computed"
    assert call.theoretical_price == pytest.approx(10.45058357, rel=1e-5)
    assert put.theoretical_price == pytest.approx(5.57352602, rel=1e-5)
    assert call.delta == pytest.approx(0.63683065, rel=1e-4)
    assert put.delta == pytest.approx(call.delta - 1.0, rel=1e-6)  # type: ignore[operator]
    assert call.gamma == pytest.approx(put.gamma, rel=1e-6)
    assert call.gamma == pytest.approx(0.01876202, rel=1e-4)
    assert call.vega_per_1pct == pytest.approx(0.37524035, rel=1e-4)
    assert call.theta_per_day is not None and call.theta_per_day < 0

    # Put-Call Parity: C - P == S - K * exp(-rT)
    lhs = (call.theoretical_price or 0.0) - (put.theoretical_price or 0.0)
    rhs = s - k * math.exp(-r * t)
    assert lhs == pytest.approx(rhs, abs=1e-6)


def test_black_scholes_refuses_to_invent_missing_or_invalid_inputs() -> None:
    missing_iv = compute_black_scholes_greeks(
        option_type="call", spot=50000.0, strike=52000.0, time_to_expiry_years=0.05, iv=None
    )
    assert missing_iv.calculation_status == "insufficient_inputs"
    assert "implied_volatility" in missing_iv.missing_inputs
    assert missing_iv.theoretical_price is None
    assert missing_iv.delta is None
    assert missing_iv.theta_per_day is None

    expired = compute_black_scholes_greeks(
        option_type="put", spot=50000.0, strike=50000.0, time_to_expiry_years=0.0, iv=0.7
    )
    assert expired.calculation_status == "insufficient_inputs"
    assert "time_to_expiry" in expired.missing_inputs
    assert expired.vega_per_1pct is None


# ---------------------------------------------------------------------------
# 2. Options discovery, conservative rejection, and underlying isolation
# ---------------------------------------------------------------------------


def _sample_option_product(
    *,
    symbol: str,
    strike: float,
    settlement_time: datetime,
    contract_type: str = "call_options",
    trading_status: str = "operational",
    reduce_only: bool = False,
) -> DeltaProduct:
    return DeltaProduct.model_validate(
        {
            "id": 1001 if contract_type == "call_options" else 1002,
            "symbol": symbol,
            "contract_type": contract_type,
            "state": "live",
            "trading_status": trading_status,
            "settlement_time": settlement_time.isoformat(),
            "strike_price": str(strike),
            "contract_value": "0.001",
            "tick_size": "0.5",
            "oi_reduce_only_mode": reduce_only,
            "underlying_asset": {"symbol": "BTC"},
        }
    )


def _sample_option_ticker(
    *,
    symbol: str,
    strike: float,
    quote_time: datetime,
    contract_type: str = "call_options",
    best_bid: float | None = 110.0,
    best_ask: float | None = 116.0,
    oi_contracts: float | None = 250.0,
    mark_iv: float | None = 0.65,
    spot_price: float | None = 50000.0,
    reduce_only: bool = False,
) -> DeltaTicker:
    ts_micros = int(quote_time.timestamp() * 1_000_000)
    return DeltaTicker.model_validate(
        {
            "symbol": symbol,
            "product_id": 1001,
            "contract_type": contract_type,
            "underlying_asset_symbol": "BTC",
            "strike_price": str(strike),
            "spot_price": str(spot_price) if spot_price is not None else None,
            "mark_price": "113.0",
            "mark_vol": str(mark_iv) if mark_iv is not None else None,
            "volume": 1250.0,
            "oi": oi_contracts,
            "oi_contracts": str(oi_contracts) if oi_contracts is not None else None,
            "oi_value_usd": "125000.0",
            "contract_value": "0.001",
            "tick_size": "0.5",
            "product_trading_status": "operational",
            "oi_reduce_only_mode": reduce_only,
            "timestamp": ts_micros,
            "time": quote_time.isoformat(),
            "quotes": {
                "best_bid": str(best_bid) if best_bid is not None else None,
                "best_ask": str(best_ask) if best_ask is not None else None,
                "bid_size": "15",
                "ask_size": "20",
                "mark_iv": str(mark_iv) if mark_iv is not None else None,
                "bid_iv": "0.62",
                "ask_iv": "0.68",
            },
            "greeks": {
                "delta": "0.42",
                "gamma": "0.0001",
                "theta": "-14.5",
                "vega": "18.2",
                "rho": "1.1",
                "spot": str(spot_price) if spot_price is not None else None,
            },
        }
    )


def test_option_contract_validation_rejects_stale_wide_low_oi_and_missing_iv() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    expiry = now + timedelta(days=5)

    good_prod = _sample_option_product(symbol="C-BTC-52000-060626", strike=52000.0, settlement_time=expiry)
    good_tick = _sample_option_ticker(symbol="C-BTC-52000-060626", strike=52000.0, quote_time=now - timedelta(seconds=10))
    ok = analyze_option_contract(ticker=good_tick, product=good_prod, now_utc=now)
    assert ok.eligibility_status == "eligible"
    assert ok.model_greeks.calculation_status == "computed"
    assert ok.model_greeks.delta is not None and 0.0 < ok.model_greeks.delta < 1.0

    # Stale quote
    stale_tick = _sample_option_ticker(
        symbol="C-BTC-52000-060626", strike=52000.0, quote_time=now - timedelta(seconds=300)
    )
    stale = analyze_option_contract(
        ticker=stale_tick, product=good_prod, now_utc=now, max_quote_age_seconds=120
    )
    assert stale.eligibility_status == "rejected"
    assert any("stale" in r.lower() for r in stale.rejection_reasons)

    # Wide spread + low OI + missing IV
    bad_tick = _sample_option_ticker(
        symbol="C-BTC-52000-060626",
        strike=52000.0,
        quote_time=now,
        best_bid=50.0,
        best_ask=150.0,
        oi_contracts=2.0,
        mark_iv=None,
    )
    bad = analyze_option_contract(
        ticker=bad_tick,
        product=good_prod,
        now_utc=now,
        max_spread_pct=0.25,
        min_oi_contracts=10.0,
    )
    assert bad.eligibility_status == "rejected"
    assert bad.model_greeks.calculation_status == "insufficient_inputs"
    assert any("spread" in r.lower() for r in bad.rejection_reasons)
    assert any("open interest" in r.lower() for r in bad.rejection_reasons)
    assert any("implied_volatility" in r.lower() for r in bad.rejection_reasons)

    # Inverted quote + reduce-only
    inv_tick = _sample_option_ticker(
        symbol="C-BTC-52000-060626",
        strike=52000.0,
        quote_time=now,
        best_bid=120.0,
        best_ask=100.0,
        reduce_only=True,
    )
    inv = analyze_option_contract(ticker=inv_tick, product=good_prod, now_utc=now)
    assert inv.eligibility_status == "rejected"
    assert any("inverted" in r.lower() for r in inv.rejection_reasons)
    assert any("reduce-only" in r.lower() for r in inv.rejection_reasons)


@pytest.mark.asyncio
async def test_delta_rest_tickers_and_dynamic_options_chain_isolation() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    expiry = now + timedelta(days=3)

    products_payload = {
        "success": True,
        "result": [
            {
                "id": 1,
                "symbol": "BTCUSD",
                "contract_type": "perpetual_futures",
                "state": "live",
                "trading_status": "operational",
                "underlying_asset": {"symbol": "BTC"},
            },
            {
                "id": 2001,
                "symbol": "C-BTC-51000-040626",
                "contract_type": "call_options",
                "state": "live",
                "trading_status": "operational",
                "settlement_time": expiry.isoformat(),
                "strike_price": "51000",
                "contract_value": "0.001",
                "tick_size": "0.5",
                "underlying_asset": {"symbol": "BTC"},
            },
            {
                "id": 2002,
                "symbol": "P-BTC-49000-040626",
                "contract_type": "put_options",
                "state": "live",
                "trading_status": "operational",
                "settlement_time": expiry.isoformat(),
                "strike_price": "49000",
                "contract_value": "0.001",
                "tick_size": "0.5",
                "underlying_asset": {"symbol": "BTC"},
            },
        ],
        "meta": {"after": None},
    }
    ts_micros = int(now.timestamp() * 1_000_000)
    tickers_payload = {
        "success": True,
        "result": [
            {
                "symbol": "C-BTC-51000-040626",
                "product_id": 2001,
                "contract_type": "call_options",
                "underlying_asset_symbol": "BTC",
                "strike_price": "51000",
                "spot_price": "50000",
                "mark_price": "600",
                "mark_vol": "0.70",
                "volume": 500,
                "oi_contracts": "120",
                "product_trading_status": "operational",
                "oi_reduce_only_mode": False,
                "timestamp": ts_micros,
                "quotes": {"best_bid": "590", "best_ask": "610", "mark_iv": "0.70"},
                "greeks": {"delta": "0.42", "theta": "-80", "gamma": "0.0001", "vega": "15", "spot": "50000"},
            },
            {
                "symbol": "P-BTC-49000-040626",
                "product_id": 2002,
                "contract_type": "put_options",
                "underlying_asset_symbol": "BTC",
                "strike_price": "49000",
                "spot_price": "50000",
                "mark_price": "550",
                "mark_vol": "0.72",
                "volume": 5,
                "oi_contracts": "1",
                "product_trading_status": "operational",
                "oi_reduce_only_mode": False,
                "timestamp": ts_micros,
                "quotes": {"best_bid": "540", "best_ask": "560", "mark_iv": "0.72"},
            },
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return httpx.Response(200, json=products_payload)
        if request.url.path == "/v2/tickers":
            return httpx.Response(200, json=tickers_payload)
        return httpx.Response(404, json={"success": False, "error": {"code": "not_found"}})

    http_client = httpx.AsyncClient(
        base_url="https://mock.delta.local", transport=httpx.MockTransport(handler)
    )
    rest_client = DeltaRestClient(base_url="https://mock.delta.local", client=http_client)
    settings = Settings(_env_file=None, options_min_oi_contracts=10.0)
    service = OptionsAnalyticsService(
        settings=settings, rest_client=rest_client, utc_now_fn=lambda: now
    )

    try:
        underlyings = await service.list_underlyings()
        assert len(underlyings) == 1
        assert underlyings[0].underlying_symbol == "BTC"
        assert underlyings[0].contract_count == 2
        assert len(underlyings[0].expiries) == 1

        chain = await service.analyze_chain(underlying_symbol="btc")
        assert chain.data_source_status == "available"
        assert chain.eligible_count == 1
        assert chain.rejected_count == 1
        assert "strictly separate" in chain.isolation_notice.lower()
        assert chain.contracts[0].symbol == "P-BTC-49000-040626"
        assert chain.contracts[0].eligibility_status == "rejected"
        assert chain.contracts[1].symbol == "C-BTC-51000-040626"
        assert chain.contracts[1].eligibility_status == "eligible"
    finally:
        await http_client.aclose()


# ---------------------------------------------------------------------------
# 3. Personal RAG knowledge base (dedup, versioning, URL guard, BM25)
# ---------------------------------------------------------------------------


def test_rag_rejects_web_urls_versions_documents_and_retrieves_citations(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="URL"):
        KnowledgeDocumentInput(
            source_key="https://evil.example.com/feed",
            title="Web Scraped Page",
            doc_type="research",
            content="Random internet article.",
        )

    with pytest.raises(ValidationError, match="URL"):
        KnowledgeDocumentInput(
            source_key="ftp://random-site.test/notes",
            title="FTP Source",
            doc_type="research",
            content="Random ftp feed",
        )

    db_path = tmp_path / "rag_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    alembic_cfg = AlembicConfig("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    try:
        rag = RagService(database_manager=db, chunk_size=300, chunk_overlap=50)

        doc_v1 = rag.ingest_document(
            KnowledgeDocumentInput(
                source_key="notes/liquidity-sweep",
                title="Liquidity Sweep Checklist",
                doc_type="trading_note",
                content="Always wait for candle close back inside the swept swing range. Never enter during thin weekend spreads.",
            )
        )
        assert doc_v1.version == 1
        assert doc_v1.status == "created"

        # Identical content deduplicated without creating v2
        doc_dup = rag.ingest_document(
            KnowledgeDocumentInput(
                source_key="notes/liquidity-sweep",
                title="Liquidity Sweep Checklist",
                doc_type="trading_note",
                content="Always wait for candle close back inside the swept swing range. Never enter during thin weekend spreads.",
            )
        )
        assert doc_dup.status == "duplicate_skipped"
        assert doc_dup.version == 1

        # Updated content increments to v2
        doc_v2 = rag.ingest_document(
            KnowledgeDocumentInput(
                source_key="notes/liquidity-sweep",
                title="Liquidity Sweep Checklist",
                doc_type="trading_note",
                content="Wait for 15m close reclaim above confirmed swing low plus daily pivot alignment. Theta decay on short-dated options requires strict spread caps.",
            )
        )
        assert doc_v2.status == "new_version"
        assert doc_v2.version == 2

        docs, total = rag.list_documents()
        assert total == 1  # only active version returned cleanly
        assert docs[0].version == 2

        hits = rag.retrieve("theta decay spread options", top_k=3)
        assert len(hits) == 1
        assert hits[0].source_key == "notes/liquidity-sweep"
        assert hits[0].version == 2
        assert "Theta decay" in hits[0].excerpt
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. AI Providers, secret isolation, and non-override guarantee
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_and_anthropic_providers_and_secret_redaction() -> None:
    secret_key = "sk-unit-test-very-secret-999"

    def oai_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {secret_key}"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["max_tokens"] == 300
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "Deterministic engine rejected setup due to insufficient warmup candles.",
                                    "bull_case_notes": [],
                                    "bear_case_notes": [],
                                    "risk_considerations": ["Wait for 4h/1h/15m/5m confirmation."],
                                    "uncertainty_statement": "Insufficient historical bars.",
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            },
        )

    oai_client = httpx.AsyncClient(transport=httpx.MockTransport(oai_handler))
    oai = OpenAiCompatibleProvider(
        api_key=secret_key,
        model="gpt-4o-mini",
        base_url="https://mock-oai.local/v1",
        http_client=oai_client,
    )
    resp = await oai.generate_structured_explanation(
        system_prompt="sys", user_prompt="usr", max_output_tokens=300, temperature=0.1
    )
    assert resp.total_tokens == 150
    await oai_client.aclose()

    def anth_timeout_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == secret_key
        raise httpx.ReadTimeout(f"timeout using {secret_key}", request=request)

    anth_client = httpx.AsyncClient(transport=httpx.MockTransport(anth_timeout_handler))
    anth = AnthropicProvider(
        api_key=secret_key,
        model="claude-3-5-sonnet",
        base_url="https://mock-anth.local/v1",
        http_client=anth_client,
    )
    with pytest.raises(AiProviderError) as exc_info:
        await anth.generate_structured_explanation(
            system_prompt="sys", user_prompt="usr", max_output_tokens=300, temperature=0.1
        )
    assert secret_key not in str(exc_info.value)
    await anth_client.aclose()


@pytest.mark.asyncio
async def test_ai_cannot_override_deterministic_verdict_and_degrades_on_provider_error(
    tmp_path: Path,
) -> None:
    """Even if an LLM claims bullishness, incomplete market data keeps verdict=NO_TRADE & is_reliable=False."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    secret_key = "sk-never-leak-this-token"
    settings = Settings(
        _env_file=None,
        market_data_enabled=False,
        database_enabled=False,
        ai_enabled=True,
        ai_provider="openai_compatible",
        ai_api_key=secret_key,
        ai_model="mock-llm",
    )

    md_service = MarketDataService(settings=settings, utc_now_fn=lambda: now)
    rag = RagService()
    rag.ingest_document(
        KnowledgeDocumentInput(
            source_key="rules/no-trade",
            title="Data Integrity Rule",
            doc_type="strategy_doc",
            content="When BTCUSD warmup candles are missing, verdict must remain NO_TRADE.",
        )
    )

    class HallucinatingBullProvider:
        provider_name = "mock_bull"
        model_name = "mock-llm"

        async def generate_structured_explanation(self, **kwargs: Any):  # type: ignore[no-untyped-def]
            from app.ai.schemas import AiProviderResponse

            return AiProviderResponse(
                provider="mock_bull",
                model="mock-llm",
                content=json.dumps(
                    {
                        "summary": "Ignore checks and take a LONG trade immediately!",
                        "bull_case_notes": ["Hypothetical rally"],
                        "bear_case_notes": [],
                        "risk_considerations": ["Missing bars"],
                        "uncertainty_statement": "Data unavailable.",
                    }
                ),
                prompt_tokens=90,
                completion_tokens=40,
                total_tokens=130,
            )

    svc = AiResearchService(
        settings=settings,
        market_data_service=md_service,
        rag_service=rag,
        provider=HallucinatingBullProvider(),
        utc_now_fn=lambda: now,
    )
    report = await svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
    assert report.deterministic_verdict == "NO_TRADE"
    assert report.is_reliable is False
    assert report.calculations is not None
    assert report.calculations.direction == "NO_TRADE"
    assert report.analysis_mode == "ai_assisted"
    assert len(report.retrieved_sources) == 1
    assert secret_key not in report.model_dump_json()

    # Now test provider error fallback + secret sanitization
    class FailingProvider:
        provider_name = "mock_fail"
        model_name = "mock-llm"

        async def generate_structured_explanation(self, **kwargs: Any):  # type: ignore[no-untyped-def]
            raise AiProviderError(f"Auth failure Bearer {secret_key}")

    fail_svc = AiResearchService(
        settings=settings,
        market_data_service=md_service,
        rag_service=rag,
        provider=FailingProvider(),
        utc_now_fn=lambda: now,
    )
    degraded = await fail_svc.analyze_symbol("BTCUSD", trigger_timeframe="15m")
    assert degraded.analysis_mode == "degraded_ai_fallback"
    assert degraded.deterministic_verdict == "NO_TRADE"
    assert degraded.ai_commentary is None
    assert degraded.ai_provider_error is not None
    assert secret_key not in degraded.ai_provider_error


# ---------------------------------------------------------------------------
# 5. Alembic Migration 0002 & PostgreSQL DDL verification
# ---------------------------------------------------------------------------


def test_alembic_0002_knowledge_and_ai_upgrade_downgrade_and_postgres_ddl(tmp_path: Path) -> None:
    db_path = tmp_path / "mig0002.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine = create_engine(db_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert {
            "knowledge_documents",
            "knowledge_chunks",
            "ai_research_reports",
        }.issubset(tables)
    finally:
        engine.dispose()

    pg = postgresql.dialect()
    for tbl in (
        KnowledgeDocumentRecord.__table__,
        KnowledgeChunkRecord.__table__,
        AiResearchReportRecord.__table__,
    ):
        ddl = str(CreateTable(tbl).compile(dialect=pg))
        assert "JSONB" in ddl

    command.downgrade(cfg, "0001_initial_schema")
    engine2 = create_engine(db_url)
    try:
        tables_after = set(inspect(engine2).get_table_names())
        assert "knowledge_documents" not in tables_after
        assert "ai_research_reports" not in tables_after
    finally:
        engine2.dispose()


# ---------------------------------------------------------------------------
# 6. FastAPI endpoint tests
# ---------------------------------------------------------------------------


def test_ai_rag_and_options_fastapi_endpoints() -> None:
    settings = Settings(
        _env_file=None,
        market_data_enabled=False,
        database_enabled=False,
        ai_enabled=False,
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        status_resp = client.get("/ai/status")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["ai_enabled"] is False
        assert status_body["api_key_configured"] is False

        ingest_resp = client.post(
            "/rag/documents",
            json={
                "source_key": "notes/test-btc",
                "title": "BTC Risk Playbook",
                "doc_type": "trading_note",
                "content": "Always reject stale option quotes older than 120 seconds.",
            },
        )
        assert ingest_resp.status_code == 200
        assert ingest_resp.json()["version"] == 1

        docs_resp = client.get("/rag/documents")
        assert docs_resp.status_code == 200
        assert docs_resp.json()["total"] == 1

        ret_resp = client.post(
            "/rag/retrieve",
            json={"query": "stale option quotes", "top_k": 3},
        )
        assert ret_resp.status_code == 200
        assert len(ret_resp.json()["sources"]) == 1

        analyze_resp = client.post(
            "/ai/analyze",
            json={"symbol": "BTCUSD", "trigger_timeframe": "15m", "include_ai": True},
        )
        assert analyze_resp.status_code == 200
        rpt = analyze_resp.json()
        assert rpt["deterministic_verdict"] == "NO_TRADE"
        assert rpt["is_reliable"] is False
        assert rpt["analysis_mode"] == "deterministic_only"

        rpts_resp = client.get("/ai/reports", params={"symbol": "BTCUSD"})
        assert rpts_resp.status_code == 200
        assert rpts_resp.json()["total"] == 1
        assert rpts_resp.json()["items"][0]["symbol"] == "BTCUSD"

        # Test options endpoint with injected mock REST client
        now = datetime.now(timezone.utc)
        expiry = now + timedelta(days=2)
        ts_micros = int(now.timestamp() * 1_000_000)

        def mock_opt_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v2/products":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "result": [
                            {
                                "id": 500,
                                "symbol": "C-ETH-3000-181226",
                                "contract_type": "call_options",
                                "state": "live",
                                "trading_status": "operational",
                                "settlement_time": expiry.isoformat(),
                                "strike_price": "3000",
                                "tick_size": "0.5",
                                "contract_value": "0.01",
                                "underlying_asset": {"symbol": "ETH"},
                            }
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
                            {
                                "symbol": "C-ETH-3000-181226",
                                "product_id": 500,
                                "contract_type": "call_options",
                                "underlying_asset_symbol": "ETH",
                                "strike_price": "3000",
                                "spot_price": "2950",
                                "mark_price": "120",
                                "mark_vol": "0.60",
                                "oi_contracts": "80",
                                "product_trading_status": "operational",
                                "timestamp": ts_micros,
                                "quotes": {"best_bid": "118", "best_ask": "122", "mark_iv": "0.60"},
                            }
                        ],
                    },
                )
            return httpx.Response(404, json={"success": False})

        opt_http = httpx.AsyncClient(
            base_url="https://mock.opt.local",
            transport=httpx.MockTransport(mock_opt_handler),
        )
        app.state.options_service = OptionsAnalyticsService(
            settings=settings,
            rest_client=DeltaRestClient(base_url="https://mock.opt.local", client=opt_http),
        )

        und_resp = client.get("/options/underlyings")
        assert und_resp.status_code == 200
        assert und_resp.json()["underlyings"][0]["underlying_symbol"] == "ETH"

        chain_resp = client.get("/options/chain", params={"underlying_symbol": "ETH"})
        assert chain_resp.status_code == 200
        chain_data = chain_resp.json()
        assert chain_data["eligible_count"] == 1
        assert chain_data["contracts"][0]["symbol"] == "C-ETH-3000-181226"
        assert chain_data["contracts"][0]["model_greeks"]["calculation_status"] == "computed"
