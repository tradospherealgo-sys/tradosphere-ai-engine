"""Transactional SQLAlchemy repositories for market data, strategy, journal, and backtests."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, selectinload

from app.backtesting.schemas import (
    BacktestResult,
    TradeJournalEntry,
    TrainTestBacktestResult,
)
from app.database.models import (
    BacktestRunRecord,
    CandleRecord,
    InstrumentRecord,
    StrategyConfigRecord,
    StrategyDefinitionRecord,
    StrategyEvaluationRecord,
    TradeFillRecord,
    TradeJournalRecord,
    _uuid_str,
)
from app.exchange.schemas import DeltaProduct, InstrumentKind
from app.market_data.normalizer import NormalizedCandle
from app.strategy.schemas import DailyCandle, StrategyConfig, TradeSetup


def to_decimal(value: Decimal | int | float | str | None) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        return Decimal(cleaned)
    return Decimal(str(value))


def _parse_product_expiry(value: str | None) -> datetime | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware UTC")
    return dt.astimezone(timezone.utc)


def compute_strategy_config_hash(config: StrategyConfig) -> str:
    return hashlib.sha256(config.model_dump_json().encode("utf-8")).hexdigest()


def _upsert_stmt(session: Session, table: Any, rows: list[dict[str, Any]]) -> Any:
    dialect_name = session.get_bind().dialect.name
    if dialect_name == "postgresql":
        return pg_insert(table).values(rows)
    if dialect_name == "sqlite":
        return sqlite_insert(table).values(rows)
    raise RuntimeError(f"Unsupported SQL dialect for upsert: {dialect_name!r}")


class MarketDataRepository:
    """Repository for instruments, normalized candles, and completed daily candles."""

    @staticmethod
    def upsert_instrument(
        session: Session,
        *,
        symbol: str,
        exchange: str = "delta_india",
        instrument_kind: InstrumentKind | str = InstrumentKind.UNKNOWN,
        product: DeltaProduct | None = None,
    ) -> InstrumentRecord:
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise ValueError("symbol must be non-empty")

        kind_val = (
            instrument_kind.value
            if isinstance(instrument_kind, InstrumentKind)
            else str(instrument_kind)
        )
        now = datetime.now(timezone.utc)
        existing = session.scalar(
            select(InstrumentRecord).where(
                InstrumentRecord.exchange == exchange,
                InstrumentRecord.symbol == clean_symbol,
            )
        )
        if existing is not None:
            if product is not None:
                meta = dict(product.model_extra or {})
                if product.product_specs:
                    meta["product_specs"] = dict(product.product_specs)
                existing.exchange_product_id = product.id
                existing.instrument_kind = product.instrument_kind.value
                existing.base_asset = (
                    product.underlying_asset.symbol if product.underlying_asset else None
                )
                existing.quote_asset = (
                    product.quoting_asset.symbol if product.quoting_asset else None
                )
                existing.settlement_asset = (
                    product.settling_asset.symbol if product.settling_asset else None
                )
                existing.contract_value = to_decimal(product.contract_value)
                existing.tick_size = to_decimal(product.tick_size)
                existing.strike_price = to_decimal(product.strike_price)
                existing.expiry_at = _parse_product_expiry(product.settlement_time)
                existing.is_tradable = product.is_tradable
                existing.trading_status = product.trading_status
                existing.state = product.state
                existing.metadata_json = meta or None
                existing.updated_at = now
            return existing

        ins_meta = dict(product.model_extra or {}) if product is not None else {}
        if product is not None and product.product_specs:
            ins_meta["product_specs"] = dict(product.product_specs)
        record = InstrumentRecord(
            exchange=exchange,
            exchange_product_id=product.id if product else None,
            symbol=clean_symbol,
            instrument_kind=product.instrument_kind.value if product else kind_val,
            base_asset=(
                product.underlying_asset.symbol
                if (product and product.underlying_asset)
                else None
            ),
            quote_asset=(
                product.quoting_asset.symbol
                if (product and product.quoting_asset)
                else None
            ),
            settlement_asset=(
                product.settling_asset.symbol
                if (product and product.settling_asset)
                else None
            ),
            contract_value=to_decimal(product.contract_value) if product else None,
            tick_size=to_decimal(product.tick_size) if product else None,
            strike_price=to_decimal(product.strike_price) if product else None,
            option_type=(
                "call"
                if (product and product.instrument_kind == InstrumentKind.CALL_OPTION)
                else (
                    "put"
                    if (product and product.instrument_kind == InstrumentKind.PUT_OPTION)
                    else None
                )
            ),
            expiry_at=(
                _parse_product_expiry(product.settlement_time) if product else None
            ),
            is_tradable=product.is_tradable if product else False,
            trading_status=product.trading_status if product else None,
            state=product.state if product else None,
            metadata_json=(ins_meta or None) if product is not None else None,
        )
        session.add(record)
        session.flush()
        return record

    @classmethod
    def upsert_candles(
        cls,
        session: Session,
        *,
        symbol: str,
        resolution: str,
        candles: Sequence[NormalizedCandle],
        source: str,
        exchange: str = "delta_india",
        ws_update_timestamp_us: int | None = None,
        instrument_id: str | None = None,
    ) -> int:
        if not candles:
            return 0
        resolved_instrument_id = instrument_id or cls.upsert_instrument(
            session, symbol=symbol, exchange=exchange
        ).id
        now = datetime.now(timezone.utc)

        confirmed_rows: list[dict[str, Any]] = []
        provisional_rows: list[dict[str, Any]] = []
        for c in candles:
            open_utc = _ensure_utc(c.timestamp)
            close_utc = _ensure_utc(c.close_time)
            is_complete = bool(c.is_complete and not c.is_future)
            is_provisional = not is_complete
            row = {
                "id": _uuid_str(),
                "instrument_id": resolved_instrument_id,
                "resolution": resolution,
                "open_time": open_utc,
                "close_time": close_utc,
                "open": to_decimal(c.open),
                "high": to_decimal(c.high),
                "low": to_decimal(c.low),
                "close": to_decimal(c.close),
                "volume": to_decimal(c.volume),
                "is_complete": is_complete,
                "is_provisional": is_provisional,
                "is_future": bool(c.is_future),
                "source": source,
                "ws_update_timestamp_us": ws_update_timestamp_us,
                "ingested_at": now,
                "updated_at": now,
            }
            if is_complete:
                confirmed_rows.append(row)
            else:
                provisional_rows.append(row)

        count = 0
        chunk_size = 500
        if confirmed_rows:
            for idx in range(0, len(confirmed_rows), chunk_size):
                chunk = confirmed_rows[idx : idx + chunk_size]
                stmt = _upsert_stmt(session, CandleRecord, chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["instrument_id", "resolution", "open_time"],
                    set_={
                        "close_time": stmt.excluded.close_time,
                        "open": stmt.excluded.open,
                        "high": stmt.excluded.high,
                        "low": stmt.excluded.low,
                        "close": stmt.excluded.close,
                        "volume": stmt.excluded.volume,
                        "is_complete": stmt.excluded.is_complete,
                        "is_provisional": stmt.excluded.is_provisional,
                        "is_future": stmt.excluded.is_future,
                        "source": stmt.excluded.source,
                        "ws_update_timestamp_us": stmt.excluded.ws_update_timestamp_us,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                session.execute(stmt)
                count += len(chunk)

        if provisional_rows:
            # Provisional updates never overwrite an already confirmed candle.
            for idx in range(0, len(provisional_rows), chunk_size):
                chunk = provisional_rows[idx : idx + chunk_size]
                stmt = _upsert_stmt(session, CandleRecord, chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["instrument_id", "resolution", "open_time"],
                    set_={
                        "close_time": stmt.excluded.close_time,
                        "open": stmt.excluded.open,
                        "high": stmt.excluded.high,
                        "low": stmt.excluded.low,
                        "close": stmt.excluded.close,
                        "volume": stmt.excluded.volume,
                        "is_complete": stmt.excluded.is_complete,
                        "is_provisional": stmt.excluded.is_provisional,
                        "is_future": stmt.excluded.is_future,
                        "source": stmt.excluded.source,
                        "ws_update_timestamp_us": stmt.excluded.ws_update_timestamp_us,
                        "updated_at": stmt.excluded.updated_at,
                    },
                    where=(CandleRecord.is_complete.is_(False)),
                )
                session.execute(stmt)
                count += len(chunk)

        return count

    @classmethod
    def upsert_ws_candle_batch(
        cls,
        session: Session,
        items: Sequence[tuple[NormalizedCandle, int | None]],
        *,
        source: str = "delta_ws",
        exchange: str = "delta_india",
    ) -> int:
        """Persist a batch of provisional WS candles resolving each instrument once."""
        if not items:
            return 0
        instrument_ids: dict[str, str] = {}
        now = datetime.now(timezone.utc)
        rows: list[dict[str, Any]] = []
        for candle, ws_ts_us in items:
            inst_id = instrument_ids.get(candle.symbol)
            if inst_id is None:
                inst_id = cls.upsert_instrument(
                    session, symbol=candle.symbol, exchange=exchange
                ).id
                instrument_ids[candle.symbol] = inst_id
            open_utc = _ensure_utc(candle.timestamp)
            close_utc = _ensure_utc(candle.close_time)
            rows.append(
                {
                    "id": _uuid_str(),
                    "instrument_id": inst_id,
                    "resolution": candle.resolution,
                    "open_time": open_utc,
                    "close_time": close_utc,
                    "open": to_decimal(candle.open),
                    "high": to_decimal(candle.high),
                    "low": to_decimal(candle.low),
                    "close": to_decimal(candle.close),
                    "volume": to_decimal(candle.volume),
                    "is_complete": False,
                    "is_provisional": True,
                    "is_future": False,
                    "source": source,
                    "ws_update_timestamp_us": ws_ts_us,
                    "ingested_at": now,
                    "updated_at": now,
                }
            )
        stmt = _upsert_stmt(session, CandleRecord, rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_id", "resolution", "open_time"],
            set_={
                "close_time": stmt.excluded.close_time,
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "volume": stmt.excluded.volume,
                "is_complete": stmt.excluded.is_complete,
                "is_provisional": stmt.excluded.is_provisional,
                "is_future": stmt.excluded.is_future,
                "source": stmt.excluded.source,
                "ws_update_timestamp_us": stmt.excluded.ws_update_timestamp_us,
                "updated_at": stmt.excluded.updated_at,
            },
            where=(CandleRecord.is_complete.is_(False)),
        )
        session.execute(stmt)
        return len(rows)

    @classmethod
    def upsert_daily_candles(
        cls,
        session: Session,
        *,
        symbol: str,
        candles: Sequence[DailyCandle],
        source: str = "delta_rest",
        exchange: str = "delta_india",
    ) -> int:
        completed: list[dict[str, Any]] = []
        if not candles:
            return 0
        instrument = cls.upsert_instrument(session, symbol=symbol, exchange=exchange)
        now = datetime.now(timezone.utc)

        for d in candles:
            if not d.is_complete or d.is_future:
                raise ValueError(
                    f"Only completed non-future daily candles may be persisted (got {d.timestamp.isoformat()})"
                )
            open_utc = _ensure_utc(d.timestamp)
            close_utc = _ensure_utc(d.close_time)
            completed.append(
                {
                    "id": _uuid_str(),
                    "instrument_id": instrument.id,
                    "resolution": "1d",
                    "open_time": open_utc,
                    "close_time": close_utc,
                    "open": to_decimal(d.open),
                    "high": to_decimal(d.high),
                    "low": to_decimal(d.low),
                    "close": to_decimal(d.close),
                    "volume": to_decimal(d.volume),
                    "is_complete": True,
                    "is_provisional": False,
                    "is_future": False,
                    "source": source,
                    "ws_update_timestamp_us": None,
                    "ingested_at": now,
                    "updated_at": now,
                }
            )

        stmt = _upsert_stmt(session, CandleRecord, completed)
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_id", "resolution", "open_time"],
            set_={
                "close_time": stmt.excluded.close_time,
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "volume": stmt.excluded.volume,
                "is_complete": stmt.excluded.is_complete,
                "is_provisional": stmt.excluded.is_provisional,
                "is_future": stmt.excluded.is_future,
                "source": stmt.excluded.source,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        session.execute(stmt)
        return len(completed)

    @staticmethod
    def get_candles(
        session: Session,
        *,
        symbol: str,
        resolution: str,
        exchange: str = "delta_india",
        start: datetime | None = None,
        end: datetime | None = None,
        include_provisional: bool = False,
        limit: int = 200,
        offset: int = 0,
        newest_first: bool = False,
    ) -> tuple[list[CandleRecord], int]:
        instrument = session.scalar(
            select(InstrumentRecord).where(
                InstrumentRecord.exchange == exchange,
                InstrumentRecord.symbol == symbol.strip(),
            )
        )
        if instrument is None:
            return [], 0

        conditions: list[Any] = [
            CandleRecord.instrument_id == instrument.id,
            CandleRecord.resolution == resolution,
        ]
        if not include_provisional:
            conditions.append(CandleRecord.is_complete.is_(True))
        if start is not None:
            conditions.append(CandleRecord.open_time >= _ensure_utc(start))
        if end is not None:
            conditions.append(CandleRecord.open_time <= _ensure_utc(end))

        total = int(
            session.scalar(select(func.count(CandleRecord.id)).where(*conditions)) or 0
        )
        order_expr = (
            CandleRecord.open_time.desc()
            if newest_first
            else CandleRecord.open_time.asc()
        )
        rows = list(
            session.scalars(
                select(CandleRecord)
                .where(*conditions)
                .order_by(order_expr)
                .limit(limit)
                .offset(offset)
            )
        )
        return rows, total

    @classmethod
    def get_daily_candles(
        cls,
        session: Session,
        *,
        symbol: str,
        exchange: str = "delta_india",
        limit: int = 30,
    ) -> list[DailyCandle]:
        rows, _ = cls.get_candles(
            session,
            symbol=symbol,
            resolution="1d",
            exchange=exchange,
            include_provisional=False,
            limit=limit,
            offset=0,
            newest_first=True,
        )
        rows = sorted(rows, key=lambda r: r.open_time)
        return [
            DailyCandle(
                symbol=symbol.strip(),
                timestamp=r.open_time,
                close_time=r.close_time,
                open=float(r.open),
                high=float(r.high),
                low=float(r.low),
                close=float(r.close),
                volume=float(r.volume),
                is_complete=r.is_complete,
                is_future=r.is_future,
            )
            for r in rows
        ]


class StrategyRepository:
    """Repository for versioned strategy definitions, configs, and signal evaluations."""

    @staticmethod
    def ensure_strategy_and_config(
        session: Session,
        *,
        name: str,
        version: str,
        config: StrategyConfig,
        description: str | None = None,
    ) -> tuple[StrategyDefinitionRecord, StrategyConfigRecord]:
        strategy = session.scalar(
            select(StrategyDefinitionRecord).where(
                StrategyDefinitionRecord.name == name,
                StrategyDefinitionRecord.version == version,
            )
        )
        if strategy is None:
            strategy = StrategyDefinitionRecord(
                name=name,
                version=version,
                description=description,
            )
            session.add(strategy)
            session.flush()

        cfg_hash = compute_strategy_config_hash(config)
        cfg_record = session.scalar(
            select(StrategyConfigRecord).where(
                StrategyConfigRecord.strategy_id == strategy.id,
                StrategyConfigRecord.config_hash == cfg_hash,
            )
        )
        if cfg_record is None:
            cfg_record = StrategyConfigRecord(
                strategy_id=strategy.id,
                config_hash=cfg_hash,
                parameters_json=json.loads(config.model_dump_json()),
            )
            session.add(cfg_record)
            session.flush()

        return strategy, cfg_record

    @classmethod
    def record_evaluation(
        cls,
        session: Session,
        setup: TradeSetup,
        *,
        strategy_name: str = "tradosphere_mtf_liquidity_sweep",
        strategy_version: str = "1.0.0",
        strategy_config: StrategyConfig | None = None,
        evaluation_key: str | None = None,
        backtest_run_id: str | None = None,
        exchange: str = "delta_india",
    ) -> StrategyEvaluationRecord:
        cfg = strategy_config or StrategyConfig()
        strategy, cfg_record = cls.ensure_strategy_and_config(
            session,
            name=strategy_name,
            version=strategy_version,
            config=cfg,
        )
        instrument = MarketDataRepository.upsert_instrument(
            session,
            symbol=setup.instrument,
            exchange=exchange,
            instrument_kind=setup.market_type,
        )
        eval_utc = _ensure_utc(setup.setup_timestamp)
        key = evaluation_key or hashlib.sha256(
            f"{strategy.id}:{cfg_record.config_hash}:{instrument.id}:{setup.relevant_timeframe}:{eval_utc.isoformat()}:{backtest_run_id or 'live'}".encode(
                "utf-8"
            )
        ).hexdigest()

        existing = session.scalar(
            select(StrategyEvaluationRecord).where(
                StrategyEvaluationRecord.evaluation_key == key
            )
        )
        if existing is not None:
            return existing

        record = StrategyEvaluationRecord(
            evaluation_key=key,
            strategy_id=strategy.id,
            strategy_config_id=cfg_record.id,
            instrument_id=instrument.id,
            backtest_run_id=backtest_run_id,
            trigger_timeframe=setup.relevant_timeframe or "15m",
            evaluation_time=eval_utc,
            direction=setup.direction,
            is_underlying_only=setup.is_underlying_only,
            entry_zone_low=to_decimal(setup.entry_zone.low) if setup.entry_zone else None,
            entry_zone_high=to_decimal(setup.entry_zone.high) if setup.entry_zone else None,
            stop_loss=to_decimal(setup.stop_loss),
            planned_risk_reward=to_decimal(setup.risk_reward),
            targets_json=[json.loads(t.model_dump_json()) for t in setup.targets]
            if setup.targets
            else [],
            evidence_json=json.loads(setup.evidence.model_dump_json())
            if setup.evidence
            else None,
            data_quality_json=json.loads(setup.data_quality.model_dump_json()),
            rejection_reasons_json=list(setup.rejection_reasons),
        )
        session.add(record)
        session.flush()
        return record

    @staticmethod
    def list_evaluations(
        session: Session,
        *,
        symbol: str | None = None,
        direction: str | None = None,
        strategy_name: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[tuple[StrategyEvaluationRecord, str, str, str]], int]:
        stmt = (
            select(
                StrategyEvaluationRecord,
                InstrumentRecord.symbol,
                StrategyDefinitionRecord.name,
                StrategyConfigRecord.config_hash,
            )
            .join(
                InstrumentRecord,
                StrategyEvaluationRecord.instrument_id == InstrumentRecord.id,
            )
            .join(
                StrategyDefinitionRecord,
                StrategyEvaluationRecord.strategy_id == StrategyDefinitionRecord.id,
            )
            .join(
                StrategyConfigRecord,
                StrategyEvaluationRecord.strategy_config_id == StrategyConfigRecord.id,
            )
        )
        count_stmt = (
            select(func.count(StrategyEvaluationRecord.id))
            .join(
                InstrumentRecord,
                StrategyEvaluationRecord.instrument_id == InstrumentRecord.id,
            )
            .join(
                StrategyDefinitionRecord,
                StrategyEvaluationRecord.strategy_id == StrategyDefinitionRecord.id,
            )
        )

        filters: list[Any] = []
        if symbol:
            filters.append(InstrumentRecord.symbol == symbol.strip())
        if direction:
            filters.append(StrategyEvaluationRecord.direction == direction)
        if strategy_name:
            filters.append(StrategyDefinitionRecord.name == strategy_name.strip())
        if start is not None:
            filters.append(StrategyEvaluationRecord.evaluation_time >= _ensure_utc(start))
        if end is not None:
            filters.append(StrategyEvaluationRecord.evaluation_time <= _ensure_utc(end))

        if filters:
            stmt = stmt.where(*filters)
            count_stmt = count_stmt.where(*filters)

        total = int(session.scalar(count_stmt) or 0)
        rows = list(
            session.execute(
                stmt.order_by(StrategyEvaluationRecord.evaluation_time.desc())
                .limit(limit)
                .offset(offset)
            ).all()
        )
        return [(r[0], r[1], r[2], r[3]) for r in rows], total


class BacktestRepository:
    """Transactional persistence for backtest runs, journal entries, and simulated fills."""

    @staticmethod
    def persist_backtest_result(
        session: Session,
        result: BacktestResult,
        *,
        run_key: str,
        strategy_name: str = "tradosphere_mtf_liquidity_sweep",
        strategy_version: str = "1.0.0",
        train_test: TrainTestBacktestResult | None = None,
        exchange: str = "delta_india",
    ) -> BacktestRunRecord:
        existing = session.scalar(
            select(BacktestRunRecord).where(BacktestRunRecord.run_key == run_key)
        )
        if existing is not None:
            return existing

        strategy, cfg_record = StrategyRepository.ensure_strategy_and_config(
            session,
            name=strategy_name,
            version=strategy_version,
            config=result.config.strategy_config,
        )
        instrument = MarketDataRepository.upsert_instrument(
            session,
            symbol=result.symbol,
            exchange=exchange,
            instrument_kind=result.market_type,
        )

        m = result.metrics
        run_record = BacktestRunRecord(
            run_key=run_key,
            strategy_id=strategy.id,
            strategy_config_id=cfg_record.id,
            instrument_id=instrument.id,
            backtest_config_hash=result.config_hash,
            backtest_config_json=json.loads(result.config.model_dump_json()),
            dataset_metadata_json={
                "symbol": result.symbol,
                "market_type": result.market_type.value,
                "timeframe_counts": result.data_validation.timeframe_counts,
                "assumptions": result.assumptions,
            },
            validation_report_json=json.loads(result.data_validation.model_dump_json()),
            trigger_timeframe=result.config.trigger_timeframe,
            evaluation_start=_ensure_utc(result.evaluation_start),
            evaluation_end=_ensure_utc(result.evaluation_end),
            initial_capital=to_decimal(m.initial_capital),
            final_equity=to_decimal(m.final_equity),
            total_evaluations=m.total_evaluations,
            total_signals=m.total_signals,
            executed_trades=m.executed_trades,
            rejected_evaluations=m.rejected_evaluations,
            gross_pnl=to_decimal(m.gross_pnl),
            net_pnl=to_decimal(m.net_pnl),
            total_funding_pnl=to_decimal(m.total_funding_pnl),
            total_fees=to_decimal(m.total_fees),
            total_slippage=to_decimal(m.total_slippage),
            win_rate=to_decimal(m.win_rate),
            profit_factor=to_decimal(m.profit_factor),
            max_drawdown=to_decimal(m.max_drawdown),
            max_drawdown_pct=to_decimal(m.max_drawdown_pct),
            expectancy=to_decimal(m.expectancy),
            average_realized_r=to_decimal(m.average_realized_r),
            metrics_json=json.loads(m.model_dump_json()),
            split_info_json=json.loads(train_test.split_info.model_dump_json())
            if train_test
            else None,
            overfitting_diagnostics_json=json.loads(
                train_test.diagnostics.model_dump_json()
            )
            if train_test
            else None,
        )
        session.add(run_record)
        session.flush()

        for entry in result.journal:
            BacktestRepository._insert_journal_entry(
                session,
                entry=entry,
                run_record=run_record,
                strategy=strategy,
                cfg_record=cfg_record,
                instrument=instrument,
            )

        session.flush()
        return run_record

    @staticmethod
    def _insert_journal_entry(
        session: Session,
        *,
        entry: TradeJournalEntry,
        run_record: BacktestRunRecord,
        strategy: StrategyDefinitionRecord,
        cfg_record: StrategyConfigRecord,
        instrument: InstrumentRecord,
    ) -> TradeJournalRecord:
        eval_key = hashlib.sha256(
            f"{run_record.id}:{entry.journal_id}".encode("utf-8")
        ).hexdigest()
        eval_record = StrategyEvaluationRecord(
            evaluation_key=eval_key,
            strategy_id=strategy.id,
            strategy_config_id=cfg_record.id,
            instrument_id=instrument.id,
            backtest_run_id=run_record.id,
            trigger_timeframe=entry.timeframe,
            evaluation_time=_ensure_utc(entry.signal_timestamp),
            direction=entry.direction,
            is_underlying_only=instrument.instrument_kind not in ("call_options", "put_options"),
            entry_zone_low=to_decimal(entry.entry_zone.low) if entry.entry_zone else None,
            entry_zone_high=to_decimal(entry.entry_zone.high)
            if entry.entry_zone
            else None,
            stop_loss=to_decimal(entry.stop_loss),
            planned_risk_reward=to_decimal(entry.planned_risk_reward),
            targets_json=[json.loads(t.model_dump_json()) for t in entry.targets]
            if entry.targets
            else [],
            evidence_json=json.loads(entry.evidence.model_dump_json())
            if entry.evidence
            else None,
            data_quality_json=None,
            rejection_reasons_json=list(entry.rejection_reasons),
        )
        session.add(eval_record)
        session.flush()

        journal_record = TradeJournalRecord(
            idempotency_key=eval_key,
            backtest_run_id=run_record.id,
            evaluation_id=eval_record.id,
            strategy_id=strategy.id,
            strategy_config_id=cfg_record.id,
            instrument_id=instrument.id,
            execution_mode="backtest",
            journal_code=entry.journal_id,
            timeframe=entry.timeframe,
            signal_timestamp=_ensure_utc(entry.signal_timestamp),
            direction=entry.direction,
            execution_status=entry.execution_status,
            outcome=entry.outcome,
            entry_zone_low=to_decimal(entry.entry_zone.low) if entry.entry_zone else None,
            entry_zone_high=to_decimal(entry.entry_zone.high)
            if entry.entry_zone
            else None,
            planned_entry_price=to_decimal(entry.planned_entry_price),
            stop_loss=to_decimal(entry.stop_loss),
            selected_target_label=entry.selected_target_label,
            selected_target_price=to_decimal(entry.selected_target_price),
            planned_risk_reward=to_decimal(entry.planned_risk_reward),
            entry_fill_timestamp=_ensure_utc(entry.entry_fill_timestamp)
            if entry.entry_fill_timestamp
            else None,
            entry_fill_price=to_decimal(entry.entry_fill_price),
            exit_timestamp=_ensure_utc(entry.exit_timestamp)
            if entry.exit_timestamp
            else None,
            exit_price=to_decimal(entry.exit_price),
            exit_reason=entry.exit_reason,
            both_sl_tp_touched=entry.both_sl_tp_touched,
            bars_held=entry.bars_held,
            quantity=to_decimal(entry.quantity) or Decimal("0"),
            fees=to_decimal(entry.fees) or Decimal("0"),
            slippage_cost=to_decimal(entry.slippage_cost) or Decimal("0"),
            gross_pnl=to_decimal(entry.gross_pnl) or Decimal("0"),
            funding_pnl=to_decimal(entry.funding_pnl) or Decimal("0"),
            net_pnl=to_decimal(entry.net_pnl) or Decimal("0"),
            realized_r=to_decimal(entry.realized_r),
            targets_json=[json.loads(t.model_dump_json()) for t in entry.targets]
            if entry.targets
            else [],
            evidence_json=json.loads(entry.evidence.model_dump_json())
            if entry.evidence
            else None,
            rejection_reasons_json=list(entry.rejection_reasons),
        )
        session.add(journal_record)
        session.flush()

        if (
            entry.execution_status == "EXECUTED"
            and entry.entry_fill_timestamp is not None
            and entry.entry_fill_price is not None
            and entry.exit_timestamp is not None
            and entry.exit_price is not None
        ):
            entry_side = "buy" if entry.direction == "LONG" else "sell"
            exit_side = "sell" if entry.direction == "LONG" else "buy"
            entry_fee_dec = to_decimal(entry.entry_fee) or Decimal("0")
            exit_fee_dec = to_decimal(entry.exit_fee)
            if exit_fee_dec is None or (entry_fee_dec == 0 and exit_fee_dec == 0 and entry.fees > 0):
                exit_fee_dec = to_decimal(entry.fees) or Decimal("0")
            entry_slip_dec = to_decimal(entry.entry_slippage_cost) or Decimal("0")
            exit_slip_dec = to_decimal(entry.exit_slippage_cost)
            if exit_slip_dec is None or (entry_slip_dec == 0 and exit_slip_dec == 0 and entry.slippage_cost > 0):
                exit_slip_dec = to_decimal(entry.slippage_cost) or Decimal("0")

            inferred_exit_base = entry.exit_base_price
            if inferred_exit_base is None:
                if entry.exit_reason and "STOP_LOSS" in entry.exit_reason:
                    inferred_exit_base = entry.stop_loss
                elif entry.exit_reason == "TAKE_PROFIT":
                    inferred_exit_base = entry.selected_target_price
                else:
                    inferred_exit_base = entry.exit_price

            session.add_all(
                [
                    TradeFillRecord(
                        journal_entry_id=journal_record.id,
                        fill_role="entry",
                        side=entry_side,
                        fill_timestamp=_ensure_utc(entry.entry_fill_timestamp),
                        base_price=to_decimal(entry.planned_entry_price),
                        fill_price=to_decimal(entry.entry_fill_price),
                        quantity=to_decimal(entry.quantity) or Decimal("0"),
                        fee_amount=entry_fee_dec,
                        slippage_amount=entry_slip_dec,
                        reason="LIMIT_ENTRY",
                    ),
                    TradeFillRecord(
                        journal_entry_id=journal_record.id,
                        fill_role="exit",
                        side=exit_side,
                        fill_timestamp=_ensure_utc(entry.exit_timestamp),
                        base_price=to_decimal(inferred_exit_base),
                        fill_price=to_decimal(entry.exit_price),
                        quantity=to_decimal(entry.quantity) or Decimal("0"),
                        fee_amount=exit_fee_dec,
                        slippage_amount=exit_slip_dec,
                        reason=entry.exit_reason,
                    ),
                ]
            )

        return journal_record

    @staticmethod
    def list_runs(
        session: Session,
        *,
        symbol: str | None = None,
        strategy_name: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[tuple[BacktestRunRecord, str, str, str]], int]:
        stmt = (
            select(
                BacktestRunRecord,
                InstrumentRecord.symbol,
                StrategyDefinitionRecord.name,
                StrategyDefinitionRecord.version,
            )
            .join(InstrumentRecord, BacktestRunRecord.instrument_id == InstrumentRecord.id)
            .join(
                StrategyDefinitionRecord,
                BacktestRunRecord.strategy_id == StrategyDefinitionRecord.id,
            )
        )
        count_stmt = (
            select(func.count(BacktestRunRecord.id))
            .join(InstrumentRecord, BacktestRunRecord.instrument_id == InstrumentRecord.id)
            .join(
                StrategyDefinitionRecord,
                BacktestRunRecord.strategy_id == StrategyDefinitionRecord.id,
            )
        )
        filters: list[Any] = []
        if symbol:
            filters.append(InstrumentRecord.symbol == symbol.strip())
        if strategy_name:
            filters.append(StrategyDefinitionRecord.name == strategy_name.strip())
        if filters:
            stmt = stmt.where(*filters)
            count_stmt = count_stmt.where(*filters)

        total = int(session.scalar(count_stmt) or 0)
        rows = list(
            session.execute(
                stmt.order_by(BacktestRunRecord.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).all()
        )
        return [(r[0], r[1], r[2], r[3]) for r in rows], total

    @staticmethod
    def get_run(
        session: Session, run_id: str
    ) -> tuple[BacktestRunRecord, str, str, str] | None:
        row = session.execute(
            select(
                BacktestRunRecord,
                InstrumentRecord.symbol,
                StrategyDefinitionRecord.name,
                StrategyDefinitionRecord.version,
            )
            .join(InstrumentRecord, BacktestRunRecord.instrument_id == InstrumentRecord.id)
            .join(
                StrategyDefinitionRecord,
                BacktestRunRecord.strategy_id == StrategyDefinitionRecord.id,
            )
            .where(BacktestRunRecord.id == run_id)
        ).first()
        if row is None:
            return None
        return row[0], row[1], row[2], row[3]

    @staticmethod
    def list_journal_entries(
        session: Session,
        *,
        symbol: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        direction: str | None = None,
        strategy_name: str | None = None,
        outcome: str | None = None,
        execution_mode: str | None = None,
        backtest_run_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[tuple[TradeJournalRecord, str, str]], int]:
        stmt = (
            select(
                TradeJournalRecord,
                InstrumentRecord.symbol,
                StrategyDefinitionRecord.name,
            )
            .options(selectinload(TradeJournalRecord.fills))
            .join(InstrumentRecord, TradeJournalRecord.instrument_id == InstrumentRecord.id)
            .join(
                StrategyDefinitionRecord,
                TradeJournalRecord.strategy_id == StrategyDefinitionRecord.id,
            )
        )
        count_stmt = (
            select(func.count(TradeJournalRecord.id))
            .join(InstrumentRecord, TradeJournalRecord.instrument_id == InstrumentRecord.id)
            .join(
                StrategyDefinitionRecord,
                TradeJournalRecord.strategy_id == StrategyDefinitionRecord.id,
            )
        )
        filters: list[Any] = []
        if symbol:
            filters.append(InstrumentRecord.symbol == symbol.strip())
        if start is not None:
            filters.append(TradeJournalRecord.signal_timestamp >= _ensure_utc(start))
        if end is not None:
            filters.append(TradeJournalRecord.signal_timestamp <= _ensure_utc(end))
        if direction:
            filters.append(TradeJournalRecord.direction == direction)
        if strategy_name:
            filters.append(StrategyDefinitionRecord.name == strategy_name.strip())
        if outcome:
            filters.append(TradeJournalRecord.outcome == outcome)
        if execution_mode:
            filters.append(TradeJournalRecord.execution_mode == execution_mode)
        if backtest_run_id:
            filters.append(TradeJournalRecord.backtest_run_id == backtest_run_id)

        if filters:
            stmt = stmt.where(*filters)
            count_stmt = count_stmt.where(*filters)

        total = int(session.scalar(count_stmt) or 0)
        rows = list(
            session.execute(
                stmt.order_by(TradeJournalRecord.signal_timestamp.desc())
                .limit(limit)
                .offset(offset)
            ).all()
        )
        return [(r[0], r[1], r[2]) for r in rows], total
