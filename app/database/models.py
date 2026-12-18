"""Extensible SQLAlchemy ORM schema for market data, strategy, journal, and backtests."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.database.types import ExactDecimal, JsonColumn, UtcDateTime


def _uuid_str() -> str:
    return str(uuid.uuid4())


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base for all Tradosphere persistent tables."""


class AccountRecord(Base):
    """Future multi-user / portfolio account isolation boundary."""

    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    external_ref: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )


class InstrumentRecord(Base):
    """Exchange instrument metadata supporting spot, futures, perpetuals, and options."""

    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol", name="uq_instruments_exchange_symbol"),
        Index("ix_instruments_kind_tradable", "instrument_kind", "is_tradable"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False, default="delta_india")
    exchange_product_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    instrument_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    base_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quote_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    settlement_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    contract_value: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    tick_size: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    strike_price: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    option_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    expiry_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    is_tradable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trading_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )

    candles: Mapped[list[CandleRecord]] = relationship(back_populates="instrument")


class CandleRecord(Base):
    """Normalized historical/live OHLCV candle with strict uniqueness & status flags."""

    __tablename__ = "candles"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "resolution",
            "open_time",
            name="uq_candles_instrument_res_open",
        ),
        Index(
            "ix_candles_lookup",
            "instrument_id",
            "resolution",
            "is_complete",
            "open_time",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    instrument_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    resolution: Mapped[str] = mapped_column(String(16), nullable=False)
    open_time: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    close_time: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)

    open: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    high: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    low: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    close: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    volume: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)

    is_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_provisional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_future: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="delta_rest")
    ws_update_timestamp_us: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    ingested_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )

    instrument: Mapped[InstrumentRecord] = relationship(back_populates="candles")


class StrategyDefinitionRecord(Base):
    """Named strategy and immutable version identifier."""

    __tablename__ = "strategy_definitions"
    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_strategy_name_version"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    account_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class StrategyConfigRecord(Base):
    """Immutable hashed strategy parameter snapshot."""

    __tablename__ = "strategy_configs"
    __table_args__ = (
        UniqueConstraint(
            "strategy_id", "config_hash", name="uq_strategy_config_strategy_hash"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    strategy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_definitions.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    parameters_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class BacktestRunRecord(Base):
    """Immutable historical backtest run snapshot and metrics summary."""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        Index("ix_backtest_runs_instrument_created", "instrument_id", "created_at"),
        Index("ix_backtest_runs_strategy_created", "strategy_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    run_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    account_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    strategy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_config_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_configs.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )

    backtest_config_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    backtest_config_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    dataset_metadata_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    validation_report_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)

    trigger_timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    evaluation_start: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    evaluation_end: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)

    initial_capital: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    final_equity: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    total_evaluations: Mapped[int] = mapped_column(Integer, nullable=False)
    total_signals: Mapped[int] = mapped_column(Integer, nullable=False)
    executed_trades: Mapped[int] = mapped_column(Integer, nullable=False)
    rejected_evaluations: Mapped[int] = mapped_column(Integer, nullable=False)

    gross_pnl: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    net_pnl: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    total_funding_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    total_fees: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    total_slippage: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    win_rate: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    profit_factor: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    max_drawdown: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    max_drawdown_pct: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    expectancy: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    average_realized_r: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)

    metrics_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    split_info_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    overfitting_diagnostics_json: Mapped[dict[str, Any] | None] = mapped_column(
        JsonColumn, nullable=True
    )
    ai_research_notes_json: Mapped[dict[str, Any] | None] = mapped_column(
        JsonColumn, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class StrategyEvaluationRecord(Base):
    """Persistent record of every strategy evaluation (LONG, SHORT, NO_TRADE)."""

    __tablename__ = "strategy_evaluations"
    __table_args__ = (
        Index("ix_eval_instrument_time", "instrument_id", "evaluation_time"),
        Index("ix_eval_strategy_time", "strategy_id", "evaluation_time"),
        Index("ix_eval_direction_time", "direction", "evaluation_time"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    evaluation_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    account_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    strategy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_config_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_configs.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    backtest_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=True
    )

    trigger_timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    evaluation_time: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    is_underlying_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    entry_zone_low: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    entry_zone_high: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    stop_loss: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    planned_risk_reward: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(28, 10), nullable=True
    )

    targets_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonColumn, nullable=True)
    evidence_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    data_quality_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    rejection_reasons_json: Mapped[list[str]] = mapped_column(
        JsonColumn, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class TradeJournalRecord(Base):
    """Persistent trade journal linking strategy evidence, orders, execution, and P&L."""

    __tablename__ = "trade_journal_entries"
    __table_args__ = (
        Index("ix_journal_instrument_signal", "instrument_id", "signal_timestamp"),
        Index("ix_journal_strategy_outcome", "strategy_id", "outcome"),
        Index("ix_journal_direction_outcome", "direction", "outcome"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    account_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    backtest_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=True
    )
    evaluation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_evaluations.id", ondelete="CASCADE"), nullable=False
    )
    strategy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_config_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategy_configs.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )

    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="backtest")
    journal_code: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    signal_timestamp: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    execution_status: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)

    entry_zone_low: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    entry_zone_high: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    planned_entry_price: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(28, 10), nullable=True
    )
    stop_loss: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    selected_target_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    selected_target_price: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(28, 10), nullable=True
    )
    planned_risk_reward: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(28, 10), nullable=True
    )

    entry_fill_timestamp: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    entry_fill_price: Mapped[Decimal | None] = mapped_column(
        ExactDecimal(28, 10), nullable=True
    )
    exit_timestamp: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    exit_price: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    both_sl_tp_touched: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    bars_held: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    quantity: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    fees: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    slippage_cost: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    gross_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    funding_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    net_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    realized_r: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)

    targets_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonColumn, nullable=True)
    evidence_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    rejection_reasons_json: Mapped[list[str]] = mapped_column(
        JsonColumn, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)

    fills: Mapped[list[TradeFillRecord]] = relationship(
        back_populates="journal_entry", cascade="all, delete-orphan"
    )


class TradeFillRecord(Base):
    """Individual simulated/paper entry or exit fill tied to a trade journal entry."""

    __tablename__ = "trade_fills"
    __table_args__ = (
        UniqueConstraint("journal_entry_id", "fill_role", name="uq_trade_fill_role"),
        Index("ix_trade_fills_timestamp", "fill_timestamp"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    journal_entry_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("trade_journal_entries.id", ondelete="CASCADE"),
        nullable=False,
    )
    fill_role: Mapped[str] = mapped_column(String(16), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    fill_timestamp: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    base_price: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    fill_price: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    fee_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    slippage_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)

    journal_entry: Mapped[TradeJournalRecord] = relationship(back_populates="fills")


class KnowledgeDocumentRecord(Base):
    """Versioned personal trading notes, strategy docs, and research documents for RAG."""

    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint("source_key", "version", name="uq_knowledge_doc_source_version"),
        Index("ix_knowledge_docs_type_active", "doc_type", "is_active"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    source_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    raw_content: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )

    chunks: Mapped[list[KnowledgeChunkRecord]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class KnowledgeChunkRecord(Base):
    """Chunked, keyword-indexed text units linked cleanly to document versions."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_knowledge_chunk_doc_idx"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    keywords_json: Mapped[dict[str, int]] = mapped_column(
        JsonColumn, nullable=False, default=dict
    )
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)

    document: Mapped[KnowledgeDocumentRecord] = relationship(back_populates="chunks")


class AiResearchReportRecord(Base):
    """Auditable persisted record separating facts, calculations, and AI commentary."""

    __tablename__ = "ai_research_reports"
    __table_args__ = (
        Index("ix_ai_reports_symbol_created", "symbol", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    account_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    instrument_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("instruments.id", ondelete="SET NULL"), nullable=True
    )
    evaluation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("strategy_evaluations.id", ondelete="SET NULL"), nullable=True
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    analysis_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_reliable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    facts_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    calculations_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    interpretation: Mapped[str | None] = mapped_column(Text, nullable=True)
    uncertainty_notes_json: Mapped[list[str]] = mapped_column(
        JsonColumn, nullable=False, default=list
    )
    cited_sources_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JsonColumn, nullable=False, default=list
    )
    token_usage_json: Mapped[dict[str, int] | None] = mapped_column(
        JsonColumn, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class PaperAccountRecord(Base):
    """Virtual paper-trading account balance, equity tracking, and daily risk state."""

    __tablename__ = "paper_accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    account_key: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, default="default"
    )
    starting_balance: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("10000")
    )
    cash_balance: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("10000")
    )
    realized_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    total_funding_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    total_fees_paid: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    total_slippage_paid: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    daily_realized_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    daily_utc_date: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    last_trade_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    last_loss_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    lockout_until: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    is_trading_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )


class PaperPositionRecord(Base):
    """Persistent simulated open or closed paper-trading position."""

    __tablename__ = "paper_positions"
    __table_args__ = (
        Index("ix_paper_positions_account_status", "account_id", "status"),
        Index("ix_paper_positions_symbol_status", "symbol", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    account_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("instruments.id", ondelete="SET NULL"), nullable=True
    )
    evaluation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("strategy_evaluations.id", ondelete="SET NULL"), nullable=True
    )
    journal_entry_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("trade_journal_entries.id", ondelete="SET NULL"), nullable=True
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    underlying_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    instrument_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="perpetual")
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")

    initial_quantity: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    remaining_quantity: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    contract_value: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("1")
    )
    tick_size: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0.01")
    )
    entry_price: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    mark_price: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    targets_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JsonColumn, nullable=False, default=list
    )
    next_target_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    initial_risk_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    realized_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    unrealized_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    fees_paid: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    slippage_paid: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    funding_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    funding_interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=28800
    )
    last_funding_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )


class PaperOrderRecord(Base):
    """Persistent simulated paper order audit log."""

    __tablename__ = "paper_orders"
    __table_args__ = (
        Index("ix_paper_orders_account_created", "account_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    account_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False
    )
    position_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("paper_positions.id", ondelete="SET NULL"), nullable=True
    )
    evaluation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("strategy_evaluations.id", ondelete="SET NULL"), nullable=True
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False, default="LIMIT")
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="ENTRY")
    requested_quantity: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    filled_quantity: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    limit_price: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    avg_fill_price: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    stop_loss: Mapped[Decimal | None] = mapped_column(ExactDecimal(28, 10), nullable=True)
    targets_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JsonColumn, nullable=False, default=list
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )


class PaperFillRecord(Base):
    """Individual virtual execution fill (entry, partial exit, stop-loss, target, close)."""

    __tablename__ = "paper_fills"
    __table_args__ = (
        Index("ix_paper_fills_position_time", "position_id", "fill_timestamp"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    order_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("paper_orders.id", ondelete="CASCADE"), nullable=False
    )
    position_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("paper_positions.id", ondelete="CASCADE"), nullable=False
    )
    fill_role: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    base_price: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(ExactDecimal(28, 10), nullable=False)
    fee_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    slippage_amount: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    realized_pnl: Mapped[Decimal] = mapped_column(
        ExactDecimal(28, 10), nullable=False, default=Decimal("0")
    )
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fill_timestamp: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class RiskConfigRecord(Base):
    """Persisted runtime risk & paper-trading configuration."""

    __tablename__ = "risk_configs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    config_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, default="default")
    risk_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    paper_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )


class RiskEventRecord(Base):
    """Audit trail of risk approvals, rejections, lockouts, and cooldown blocks."""

    __tablename__ = "risk_events"
    __table_args__ = (
        Index("ix_risk_events_symbol_created", "symbol", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    evaluation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("strategy_evaluations.id", ondelete="SET NULL"), nullable=True
    )
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)


class SystemAlertRecord(Base):
    """Deduplicated persistent operational, strategy, risk, and health alerts."""

    __tablename__ = "system_alerts"
    __table_args__ = (
        Index("ix_system_alerts_status_last_seen", "status", "last_seen_at"),
        Index("ix_system_alerts_category_key", "category", "alert_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    alert_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    occurrence_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)


class SoakHealthSnapshotRecord(Base):
    """Periodic runtime telemetry snapshots for 72-hour endurance verification."""

    __tablename__ = "soak_health_snapshots"
    __table_args__ = (
        Index("ix_soak_snapshots_recorded_at", "recorded_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    recorded_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, default=_utc_now)
    uptime_seconds: Mapped[Decimal] = mapped_column(ExactDecimal(18, 3), nullable=False)
    rss_mb: Mapped[Decimal] = mapped_column(ExactDecimal(12, 3), nullable=False)
    cpu_pct: Mapped[Decimal] = mapped_column(ExactDecimal(8, 3), nullable=False)
    ws_status: Mapped[str] = mapped_column(String(32), nullable=False)
    ws_reconnects: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    db_status: Mapped[str] = mapped_column(String(32), nullable=False)
    db_failed_writes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pending_candles: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_candles: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    open_paper_positions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ws_queue_depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    worker_states_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)


class RuntimeSettingRecord(Base):
    """Persisted non-secret runtime application settings (e.g., AI provider selection)."""

    __tablename__ = "runtime_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    setting_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    value_json: Mapped[dict[str, Any]] = mapped_column(JsonColumn, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), nullable=False, default=_utc_now, onupdate=_utc_now
    )
