"""FastAPI router for grounded AI intelligence, personal RAG knowledge, and Delta options."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Callable, Literal, TypeVar

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError

from app.ai.schemas import (
    AiIntelligenceReport,
    AiProviderStatusItem,
    CitedKnowledgeSource,
)
from app.ai.service import AiResearchService
from app.ai.url_security import AiProviderUrlError
from app.config import Settings, get_settings
from app.core.logging import redact_secrets
from app.database.session import DatabaseManager, DatabaseUnavailableError
from app.derivatives.options_analytics import OptionsAnalyticsService
from app.derivatives.schemas import (
    OptionContractAnalysis,
    OptionsChainResponse,
    UnderlyingOptionsSummary,
)
from app.exchange.delta_rest import DeltaRestError
from app.market_data.normalizer import SupportedResolution
from app.rag.schemas import (
    IngestDocumentResult,
    KnowledgeDocType,
    KnowledgeDocumentInput,
    KnowledgeDocumentSummary,
)
from app.rag.service import RagService
from app.services.market_data_service import MarketDataService

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ai-and-options"])


def _get_settings(request: Request) -> Settings:
    existing = getattr(request.app.state, "settings", None)
    if existing is not None:
        return existing
    resolved = get_settings()
    request.app.state.settings = resolved
    return resolved


def _get_database_manager(request: Request) -> DatabaseManager | None:
    return getattr(request.app.state, "database_manager", None)


def _get_market_data_service(request: Request) -> MarketDataService | None:
    return getattr(request.app.state, "market_data_service", None)


def _get_rag_service(request: Request) -> RagService:
    existing = getattr(request.app.state, "rag_service", None)
    if existing is not None:
        return existing
    settings = _get_settings(request)
    db_mgr = _get_database_manager(request)
    svc = RagService(
        database_manager=db_mgr,
        chunk_size=settings.rag_chunk_size_chars,
        chunk_overlap=settings.rag_chunk_overlap_chars,
    )
    request.app.state.rag_service = svc
    return svc


def _get_ai_service(request: Request) -> AiResearchService:
    existing = getattr(request.app.state, "ai_service", None)
    if existing is not None:
        return existing
    settings = _get_settings(request)
    db_mgr = _get_database_manager(request)
    md_svc = _get_market_data_service(request)
    rag_svc = _get_rag_service(request)
    svc = AiResearchService(
        settings=settings,
        market_data_service=md_svc,
        rag_service=rag_svc,
        database_manager=db_mgr,
    )
    request.app.state.ai_service = svc
    return svc


def _get_options_service(request: Request) -> OptionsAnalyticsService:
    existing = getattr(request.app.state, "options_service", None)
    if existing is not None:
        return existing
    settings = _get_settings(request)
    md_svc = _get_market_data_service(request)
    svc = OptionsAnalyticsService(
        settings=settings,
        market_data_service=md_svc,
    )
    request.app.state.options_service = svc
    return svc


class AiConfigStatusResponse(BaseModel):
    """Non-sensitive AI & options configuration status (never includes secrets)."""

    ai_enabled: bool
    ai_provider: str
    ai_model: str
    api_key_configured: bool
    ai_allow_fallback: bool = False
    ai_fallback_providers: list[str] = Field(default_factory=list)
    options_max_quote_age_seconds: int
    options_max_spread_pct: float
    options_min_oi_contracts: float
    daily_token_budget: int = 0
    tokens_used_today: int = 0
    budget_exhausted: bool = False


class AiProvidersListResponse(BaseModel):
    active_provider: str
    allow_fallback: bool
    fallback_providers: list[str]
    providers: list[AiProviderStatusItem]


class SelectAiProviderRequest(BaseModel):
    provider_id: str = Field(min_length=1, max_length=64)
    model: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=256)


class AnalyzeSymbolRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)
    trigger_timeframe: SupportedResolution = "15m"
    question: str | None = Field(default=None, max_length=1000)
    include_ai: bool = True
    top_k_sources: int = Field(default=5, ge=1, le=20)


class PaginatedAiReportsResponse(BaseModel):
    items: list[AiIntelligenceReport]
    total: int
    limit: int
    offset: int


class PaginatedKnowledgeDocumentsResponse(BaseModel):
    items: list[KnowledgeDocumentSummary]
    total: int
    limit: int
    offset: int


class RagRetrieveRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    doc_types: list[KnowledgeDocType] | None = None
    top_k: int = Field(default=5, ge=1, le=20)


class RagRetrieveResponse(BaseModel):
    query: str
    sources: list[CitedKnowledgeSource]


class UnderlyingsListResponse(BaseModel):
    underlyings: list[UnderlyingOptionsSummary] = Field(default_factory=list)
    status: Literal["available", "error"] = "available"
    error_message: str | None = None


class AnalyzeContractRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=64)


_T = TypeVar("_T")


async def _run_rag_db_op(
    db_mgr: DatabaseManager | None, fn: Callable[[], _T]
) -> _T:
    try:
        if db_mgr is not None and db_mgr.enabled:
            status = await db_mgr.aensure_connected()
            if not status.connected:
                raise HTTPException(
                    status_code=503,
                    detail=f"PostgreSQL database is unavailable ({status.last_error or status.status})",
                )
            return await db_mgr.run_in_thread(fn)
        return fn()
    except HTTPException:
        raise
    except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database operation unavailable ({type(exc).__name__})",
        ) from exc


async def _ensure_ai_registry_loaded(request: Request) -> AiResearchService:
    ai_service = _get_ai_service(request)
    reg = getattr(ai_service, "provider_registry", None)
    if reg is None:
        # A degraded or substituted AI service has no registry to hydrate; let the
        # endpoint's own error handling turn its failure into a clean 503.
        return ai_service
    db_mgr = _get_database_manager(request)
    if (
        not reg._loaded_from_db
        and db_mgr is not None
        and db_mgr.enabled
        and (await db_mgr.aensure_connected()).connected
    ):
        try:
            await db_mgr.run_in_thread(reg.load_persisted_selection_sync)
        except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
            logger.warning(
                "AI provider DB hydration skipped (%s); using configured defaults",
                type(exc).__name__,
            )
    return ai_service


@router.get("/ai/status", response_model=AiConfigStatusResponse)
async def get_ai_status(request: Request) -> AiConfigStatusResponse:
    """Report non-sensitive AI provider and options screening configuration."""
    settings = _get_settings(request)
    ai_service = await _ensure_ai_registry_loaded(request)
    reg = ai_service.provider_registry
    active_id = reg.active_provider_id
    active_item = next((p for p in reg.list_statuses() if p.provider_id == active_id), None)
    await ai_service.tokens_used_today()
    budget = ai_service.budget_status()
    return AiConfigStatusResponse(
        daily_token_budget=int(budget["daily_token_budget"]),
        tokens_used_today=int(budget["tokens_used_today"]),
        budget_exhausted=bool(budget["budget_exhausted"]),
        ai_enabled=active_id != "disabled",
        ai_provider=active_id,
        ai_model=active_item.model if active_item else settings.ai_model,
        api_key_configured=active_item.configured if active_item else (settings.ai_api_key is not None),
        ai_allow_fallback=settings.ai_allow_fallback,
        ai_fallback_providers=list(settings.ai_fallback_providers),
        options_max_quote_age_seconds=settings.options_max_quote_age_seconds,
        options_max_spread_pct=settings.options_max_spread_pct,
        options_min_oi_contracts=settings.options_min_oi_contracts,
    )


@router.get("/ai/providers", response_model=AiProvidersListResponse)
async def list_ai_providers(request: Request) -> AiProvidersListResponse:
    """List all 7 supported AI provider adapters with non-sensitive health & usage."""
    settings = _get_settings(request)
    ai_service = await _ensure_ai_registry_loaded(request)
    reg = ai_service.provider_registry
    return AiProvidersListResponse(
        active_provider=reg.active_provider_id,
        allow_fallback=settings.ai_allow_fallback,
        fallback_providers=list(settings.ai_fallback_providers),
        providers=reg.list_statuses(),
    )


@router.put("/ai/providers/select", response_model=AiProvidersListResponse)
async def select_ai_provider(
    request: Request,
    payload: SelectAiProviderRequest,
) -> AiProvidersListResponse:
    """Switch active AI provider/model at runtime and persist non-secret selection."""
    settings = _get_settings(request)
    ai_service = await _ensure_ai_registry_loaded(request)
    reg = ai_service.provider_registry
    prev_state = reg.snapshot_selection_state()
    try:
        providers = reg.select_provider(
            provider_id=payload.provider_id.strip(),
            model=payload.model,
            base_url=payload.base_url,
            persist=False,
        )
    except (AiProviderUrlError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    db_mgr = _get_database_manager(request)
    if db_mgr is not None and db_mgr.enabled:
        try:
            await _run_rag_db_op(db_mgr, reg.save_persisted_selection_sync)
        except Exception:
            reg.restore_selection_state(prev_state)
            raise
    return AiProvidersListResponse(
        active_provider=reg.active_provider_id,
        allow_fallback=settings.ai_allow_fallback,
        fallback_providers=list(settings.ai_fallback_providers),
        providers=providers,
    )


@router.post("/ai/providers/{provider_id}/health", response_model=AiProviderStatusItem)
async def check_ai_provider_health(
    request: Request,
    provider_id: str,
) -> AiProviderStatusItem:
    """Run a bounded health probe against the specified AI provider adapter."""
    ai_service = _get_ai_service(request)
    reg = ai_service.provider_registry
    try:
        return await reg.check_health(provider_id.strip())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/ai/analyze", response_model=AiIntelligenceReport)
async def analyze_symbol_with_ai(
    request: Request,
    payload: AnalyzeSymbolRequest,
) -> AiIntelligenceReport:
    """Run deterministic evaluation, RAG lookup, and bounded grounded AI explanation."""
    clean_symbol = payload.symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")

    ai_service = await _ensure_ai_registry_loaded(request)
    try:
        return await ai_service.analyze_symbol(
            clean_symbol,
            trigger_timeframe=payload.trigger_timeframe,
            question=payload.question,
            include_ai=payload.include_ai,
            top_k_sources=payload.top_k_sources,
        )
    except (DatabaseUnavailableError, SQLAlchemyError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database operation unavailable ({type(exc).__name__})",
        ) from exc
    except (AiProviderUrlError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=redact_secrets(str(exc)),
        ) from exc
    except DeltaRestError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Exchange data fetch failed ({type(exc).__name__}): {redact_secrets(str(exc))}",
        ) from exc
    except Exception as exc:
        logger.warning("Unexpected AI analysis failure (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500,
            detail=f"AI analysis failed ({type(exc).__name__})",
        ) from exc


@router.get("/ai/reports", response_model=PaginatedAiReportsResponse)
async def list_ai_reports(
    request: Request,
    symbol: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedAiReportsResponse:
    """List persisted or recent in-session grounded AI intelligence reports."""
    ai_service = _get_ai_service(request)
    try:
        items, total = await ai_service.list_reports(symbol=symbol, limit=limit, offset=offset)
    except (DatabaseUnavailableError, SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database operation unavailable ({type(exc).__name__})",
        ) from exc
    return PaginatedAiReportsResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/rag/documents", response_model=IngestDocumentResult)
async def ingest_rag_document(
    request: Request,
    payload: KnowledgeDocumentInput,
) -> IngestDocumentResult:
    """Ingest or version a curated personal note, strategy doc, or research document."""
    rag_service = _get_rag_service(request)
    db_mgr = _get_database_manager(request)
    return await _run_rag_db_op(db_mgr, lambda: rag_service.ingest_document(payload))


_ALLOWED_RAG_EXTENSIONS = frozenset({".txt", ".md", ".markdown", ".json", ".csv"})
_MAX_UPLOAD_BYTES = 200_000


class RagFileUploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    source_key: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=255)
    doc_type: KnowledgeDocType
    content: str = Field(min_length=1, max_length=_MAX_UPLOAD_BYTES)


@router.post("/rag/documents/upload", response_model=IngestDocumentResult)
async def upload_rag_document(
    request: Request,
    payload: RagFileUploadRequest,
) -> IngestDocumentResult:
    """Validate and ingest a local UTF-8 text/markdown/json/csv file payload."""
    filename = payload.filename.strip().lower()
    if not any(filename.endswith(ext) for ext in _ALLOWED_RAG_EXTENSIONS):
        raise HTTPException(
            status_code=422,
            detail="Unsupported file type; allowed extensions: .txt, .md, .markdown, .json, .csv",
        )
    if len(payload.content.encode("utf-8")) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum allowed size of {_MAX_UPLOAD_BYTES} bytes",
        )

    doc_input = KnowledgeDocumentInput(
        source_key=payload.source_key,
        title=payload.title,
        doc_type=payload.doc_type,
        content=payload.content,
        metadata={"uploaded_filename": payload.filename.strip()},
    )
    rag_service = _get_rag_service(request)
    db_mgr = _get_database_manager(request)
    return await _run_rag_db_op(db_mgr, lambda: rag_service.ingest_document(doc_input))


@router.get("/rag/documents", response_model=PaginatedKnowledgeDocumentsResponse)
async def list_rag_documents(
    request: Request,
    doc_type: KnowledgeDocType | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PaginatedKnowledgeDocumentsResponse:
    """List indexed personal knowledge documents with pagination."""
    rag_service = _get_rag_service(request)
    db_mgr = _get_database_manager(request)
    items, total = await _run_rag_db_op(
        db_mgr, lambda: rag_service.list_documents(doc_type=doc_type, limit=limit, offset=offset)
    )
    return PaginatedKnowledgeDocumentsResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/rag/retrieve", response_model=RagRetrieveResponse)
async def retrieve_rag_chunks(
    request: Request,
    payload: RagRetrieveRequest,
) -> RagRetrieveResponse:
    """Retrieve ranked personal knowledge excerpts for an explicit query."""
    rag_service = _get_rag_service(request)
    db_mgr = _get_database_manager(request)
    sources = await _run_rag_db_op(
        db_mgr,
        lambda: rag_service.retrieve(
            payload.query,
            doc_types=payload.doc_types,
            top_k=payload.top_k,
        ),
    )
    return RagRetrieveResponse(query=payload.query, sources=sources)


@router.get("/options/underlyings", response_model=UnderlyingsListResponse)
async def list_option_underlyings(request: Request) -> UnderlyingsListResponse:
    """Dynamically discover option underlyings and available settlement dates."""
    options_service = _get_options_service(request)
    try:
        underlyings = await options_service.list_underlyings()
        return UnderlyingsListResponse(underlyings=underlyings, status="available")
    except DeltaRestError as exc:
        return UnderlyingsListResponse(
            underlyings=[],
            status="error",
            error_message=str(exc),
        )


@router.get("/options/chain", response_model=OptionsChainResponse)
async def get_options_chain(
    request: Request,
    underlying_symbol: str = Query(..., min_length=1, max_length=24),
    expiry: datetime | None = Query(default=None),
    option_type: Literal["call", "put"] | None = Query(default=None),
    eligible_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=300),
) -> OptionsChainResponse:
    """Inspect discovered Delta India option chain with liquidity/spread/Greeks validation."""
    if not underlying_symbol.strip():
        raise HTTPException(status_code=422, detail="underlying_symbol must be non-empty")
    if expiry is not None and expiry.tzinfo is None:
        raise HTTPException(
            status_code=422, detail="expiry must include a timezone offset (UTC)"
        )

    options_service = _get_options_service(request)
    try:
        return await options_service.analyze_chain(
            underlying_symbol=underlying_symbol,
            expiry=expiry.astimezone(timezone.utc) if expiry is not None else None,
            option_type=option_type,
            eligible_only=eligible_only,
            limit=limit,
        )
    except (DatabaseUnavailableError, SQLAlchemyError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database operation unavailable ({type(exc).__name__})",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=redact_secrets(str(exc)),
        ) from exc
    except DeltaRestError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Exchange options fetch failed ({type(exc).__name__}): {redact_secrets(str(exc))}",
        ) from exc
    except Exception as exc:
        logger.warning("Unexpected options chain failure (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail=f"Options analytics unavailable ({type(exc).__name__})",
        ) from exc


@router.post("/options/analyze-contract", response_model=OptionContractAnalysis)
async def analyze_single_option_contract(
    request: Request,
    payload: AnalyzeContractRequest,
) -> OptionContractAnalysis:
    """Inspect and validate one specific Delta India option contract."""
    clean_symbol = payload.symbol.strip()
    if not clean_symbol:
        raise HTTPException(status_code=422, detail="symbol must be non-empty")
    options_service = _get_options_service(request)
    try:
        result = await options_service.analyze_single_contract(clean_symbol)
    except DeltaRestError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Exchange ticker fetch failed ({type(exc).__name__}): {redact_secrets(str(exc))}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=redact_secrets(str(exc)),
        ) from exc
    except Exception as exc:
        logger.warning("Unexpected single contract analysis failure (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail=f"Option contract analysis unavailable ({type(exc).__name__})",
        ) from exc

    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"Option ticker '{clean_symbol}' not found on Delta India",
        )
    return result
