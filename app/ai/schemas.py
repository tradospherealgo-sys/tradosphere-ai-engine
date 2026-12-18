"""Typed schemas for AI provider responses and grounded market intelligence."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.market_data.normalizer import SupportedResolution


class AiProviderStatusItem(BaseModel):
    """Non-sensitive runtime status and usage telemetry for a registered AI provider."""

    provider_id: str
    display_name: str
    adapter_type: str
    configured: bool
    active: bool
    requires_api_key: bool = True
    base_url: str
    model: str
    last_health_ok: bool | None = None
    last_checked_at: datetime | None = None
    last_latency_ms: float | None = None
    last_error: str | None = None
    last_error_category: str | None = None
    total_requests: int = 0
    total_tokens: int = 0
    total_cost_usd: float | None = None
    supports_structured_json: bool = True
    supports_streaming: bool = False
    supports_tools: bool = False


class AiProviderResponse(BaseModel):
    """Normalized LLM provider completion with bounded token/latency accounting."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    estimated_cost_usd: float | None = None


class AiStructuredInterpretation(BaseModel):
    """Validated JSON commentary generated strictly from verified context."""

    model_config = ConfigDict(frozen=True)

    summary: str = Field(min_length=1, max_length=2000)
    bull_case_notes: list[str] = Field(default_factory=list)
    bear_case_notes: list[str] = Field(default_factory=list)
    risk_considerations: list[str] = Field(default_factory=list)
    uncertainty_statement: str = Field(min_length=1, max_length=1000)


class VerifiedFactItem(BaseModel):
    """Single factual observation traced directly to market data or exchange API."""

    model_config = ConfigDict(frozen=True)

    label: str
    value: str
    source: str
    timestamp: datetime | None = None


class DeterministicCalculationSummary(BaseModel):
    """Read-only snapshot of deterministic strategy outputs (immutable by AI)."""

    model_config = ConfigDict(frozen=True)

    direction: Literal["LONG", "SHORT", "NO_TRADE"]
    trigger_timeframe: SupportedResolution
    is_underlying_only: bool
    entry_zone_low: float | None = None
    entry_zone_high: float | None = None
    stop_loss: float | None = None
    planned_risk_reward: float | None = None
    target_labels_and_prices: list[dict[str, object]] = Field(default_factory=list)
    ema_alignment: str | None = None
    matched_levels: list[str] = Field(default_factory=list)
    liquidity_sweeps_count: int = 0
    rejection_reasons: list[str] = Field(default_factory=list)
    daily_pivots_summary: dict[str, float] | None = None


class CitedKnowledgeSource(BaseModel):
    """Retrieved personal note / documentation chunk with explicit provenance."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    source_key: str
    title: str
    version: int
    doc_type: str
    chunk_index: int
    excerpt: str
    score: float


class AiIntelligenceReport(BaseModel):
    """Grounded AI research report cleanly isolating facts, math, RAG, and commentary."""

    model_config = ConfigDict(frozen=True)

    report_id: str | None = None
    symbol: str
    trigger_timeframe: SupportedResolution
    generated_at: datetime
    analysis_mode: Literal["deterministic_only", "ai_assisted", "degraded_ai_fallback"]
    provider: str | None = None
    model: str | None = None
    is_reliable: bool
    reliability_warnings: list[str] = Field(default_factory=list)
    deterministic_verdict: Literal["LONG", "SHORT", "NO_TRADE", "UNAVAILABLE"]

    facts: list[VerifiedFactItem] = Field(default_factory=list)
    calculations: DeterministicCalculationSummary | None = None
    retrieved_sources: list[CitedKnowledgeSource] = Field(default_factory=list)
    ai_commentary: AiStructuredInterpretation | None = None
    ai_provider_error: str | None = None
    ai_error_category: str | None = None
    token_usage: dict[str, int] | None = None
    estimated_cost_usd: float | None = None
    safety_notice: str = (
        "Deterministic strategy rules and data-quality gates cannot be overridden by AI. "
        "Manual analysis only; automated order execution is disabled."
    )
