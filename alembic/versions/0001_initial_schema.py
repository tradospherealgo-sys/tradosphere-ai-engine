"""Initial PostgreSQL-compatible Tradosphere AI schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-16 00:00:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_DECIMAL = sa.Numeric(precision=28, scale=10)
_UTC_DT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("external_ref", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("external_ref"),
    )

    op.create_table(
        "instruments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("exchange", sa.String(length=32), nullable=False),
        sa.Column("exchange_product_id", sa.BigInteger(), nullable=True),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("instrument_kind", sa.String(length=32), nullable=False),
        sa.Column("base_asset", sa.String(length=32), nullable=True),
        sa.Column("quote_asset", sa.String(length=32), nullable=True),
        sa.Column("settlement_asset", sa.String(length=32), nullable=True),
        sa.Column("contract_value", _DECIMAL, nullable=True),
        sa.Column("tick_size", _DECIMAL, nullable=True),
        sa.Column("strike_price", _DECIMAL, nullable=True),
        sa.Column("option_type", sa.String(length=16), nullable=True),
        sa.Column("expiry_at", _UTC_DT, nullable=True),
        sa.Column("is_tradable", sa.Boolean(), nullable=False),
        sa.Column("trading_status", sa.String(length=64), nullable=True),
        sa.Column("state", sa.String(length=32), nullable=True),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("exchange", "symbol", name="uq_instruments_exchange_symbol"),
    )
    op.create_index("ix_instruments_symbol", "instruments", ["symbol"], unique=False)
    op.create_index(
        "ix_instruments_kind_tradable",
        "instruments",
        ["instrument_kind", "is_tradable"],
        unique=False,
    )

    op.create_table(
        "candles",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=False),
        sa.Column("resolution", sa.String(length=16), nullable=False),
        sa.Column("open_time", _UTC_DT, nullable=False),
        sa.Column("close_time", _UTC_DT, nullable=False),
        sa.Column("open", _DECIMAL, nullable=False),
        sa.Column("high", _DECIMAL, nullable=False),
        sa.Column("low", _DECIMAL, nullable=False),
        sa.Column("close", _DECIMAL, nullable=False),
        sa.Column("volume", _DECIMAL, nullable=False),
        sa.Column("is_complete", sa.Boolean(), nullable=False),
        sa.Column("is_provisional", sa.Boolean(), nullable=False),
        sa.Column("is_future", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("ws_update_timestamp_us", sa.BigInteger(), nullable=True),
        sa.Column("ingested_at", _UTC_DT, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "instrument_id",
            "resolution",
            "open_time",
            name="uq_candles_instrument_res_open",
        ),
    )
    op.create_index(
        "ix_candles_lookup",
        "candles",
        ["instrument_id", "resolution", "is_complete", "open_time"],
        unique=False,
    )

    op.create_table(
        "strategy_definitions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", "version", name="uq_strategy_name_version"),
    )

    op.create_table(
        "strategy_configs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("strategy_id", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("parameters_json", _JSON, nullable=False),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["strategy_id"], ["strategy_definitions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "strategy_id", "config_hash", name="uq_strategy_config_strategy_hash"
        ),
    )
    op.create_index(
        "ix_strategy_configs_config_hash",
        "strategy_configs",
        ["config_hash"],
        unique=False,
    )

    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("run_key", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("strategy_id", sa.String(length=36), nullable=False),
        sa.Column("strategy_config_id", sa.String(length=36), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=False),
        sa.Column("backtest_config_hash", sa.String(length=64), nullable=False),
        sa.Column("backtest_config_json", _JSON, nullable=False),
        sa.Column("dataset_metadata_json", _JSON, nullable=False),
        sa.Column("validation_report_json", _JSON, nullable=False),
        sa.Column("trigger_timeframe", sa.String(length=16), nullable=False),
        sa.Column("evaluation_start", _UTC_DT, nullable=False),
        sa.Column("evaluation_end", _UTC_DT, nullable=False),
        sa.Column("initial_capital", _DECIMAL, nullable=False),
        sa.Column("final_equity", _DECIMAL, nullable=False),
        sa.Column("total_evaluations", sa.Integer(), nullable=False),
        sa.Column("total_signals", sa.Integer(), nullable=False),
        sa.Column("executed_trades", sa.Integer(), nullable=False),
        sa.Column("rejected_evaluations", sa.Integer(), nullable=False),
        sa.Column("gross_pnl", _DECIMAL, nullable=False),
        sa.Column("net_pnl", _DECIMAL, nullable=False),
        sa.Column("total_fees", _DECIMAL, nullable=False),
        sa.Column("total_slippage", _DECIMAL, nullable=False),
        sa.Column("win_rate", _DECIMAL, nullable=True),
        sa.Column("profit_factor", _DECIMAL, nullable=True),
        sa.Column("max_drawdown", _DECIMAL, nullable=False),
        sa.Column("max_drawdown_pct", _DECIMAL, nullable=False),
        sa.Column("expectancy", _DECIMAL, nullable=True),
        sa.Column("average_realized_r", _DECIMAL, nullable=True),
        sa.Column("metrics_json", _JSON, nullable=False),
        sa.Column("split_info_json", _JSON, nullable=True),
        sa.Column("overfitting_diagnostics_json", _JSON, nullable=True),
        sa.Column("ai_research_notes_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["strategy_config_id"], ["strategy_configs.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"], ["strategy_definitions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_key"),
    )
    op.create_index(
        "ix_backtest_runs_backtest_config_hash",
        "backtest_runs",
        ["backtest_config_hash"],
        unique=False,
    )
    op.create_index(
        "ix_backtest_runs_instrument_created",
        "backtest_runs",
        ["instrument_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_backtest_runs_strategy_created",
        "backtest_runs",
        ["strategy_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "strategy_evaluations",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("evaluation_key", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("strategy_id", sa.String(length=36), nullable=False),
        sa.Column("strategy_config_id", sa.String(length=36), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=False),
        sa.Column("backtest_run_id", sa.String(length=36), nullable=True),
        sa.Column("trigger_timeframe", sa.String(length=16), nullable=False),
        sa.Column("evaluation_time", _UTC_DT, nullable=False),
        sa.Column("direction", sa.String(length=16), nullable=False),
        sa.Column("is_underlying_only", sa.Boolean(), nullable=False),
        sa.Column("entry_zone_low", _DECIMAL, nullable=True),
        sa.Column("entry_zone_high", _DECIMAL, nullable=True),
        sa.Column("stop_loss", _DECIMAL, nullable=True),
        sa.Column("planned_risk_reward", _DECIMAL, nullable=True),
        sa.Column("targets_json", _JSON, nullable=True),
        sa.Column("evidence_json", _JSON, nullable=True),
        sa.Column("data_quality_json", _JSON, nullable=True),
        sa.Column("rejection_reasons_json", _JSON, nullable=False),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["backtest_run_id"], ["backtest_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["strategy_config_id"], ["strategy_configs.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"], ["strategy_definitions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("evaluation_key"),
    )
    op.create_index(
        "ix_eval_direction_time",
        "strategy_evaluations",
        ["direction", "evaluation_time"],
        unique=False,
    )
    op.create_index(
        "ix_eval_instrument_time",
        "strategy_evaluations",
        ["instrument_id", "evaluation_time"],
        unique=False,
    )
    op.create_index(
        "ix_eval_strategy_time",
        "strategy_evaluations",
        ["strategy_id", "evaluation_time"],
        unique=False,
    )

    op.create_table(
        "trade_journal_entries",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("backtest_run_id", sa.String(length=36), nullable=True),
        sa.Column("evaluation_id", sa.String(length=36), nullable=False),
        sa.Column("strategy_id", sa.String(length=36), nullable=False),
        sa.Column("strategy_config_id", sa.String(length=36), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=False),
        sa.Column("execution_mode", sa.String(length=16), nullable=False),
        sa.Column("journal_code", sa.String(length=64), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("signal_timestamp", _UTC_DT, nullable=False),
        sa.Column("direction", sa.String(length=16), nullable=False),
        sa.Column("execution_status", sa.String(length=32), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("entry_zone_low", _DECIMAL, nullable=True),
        sa.Column("entry_zone_high", _DECIMAL, nullable=True),
        sa.Column("planned_entry_price", _DECIMAL, nullable=True),
        sa.Column("stop_loss", _DECIMAL, nullable=True),
        sa.Column("selected_target_label", sa.String(length=64), nullable=True),
        sa.Column("selected_target_price", _DECIMAL, nullable=True),
        sa.Column("planned_risk_reward", _DECIMAL, nullable=True),
        sa.Column("entry_fill_timestamp", _UTC_DT, nullable=True),
        sa.Column("entry_fill_price", _DECIMAL, nullable=True),
        sa.Column("exit_timestamp", _UTC_DT, nullable=True),
        sa.Column("exit_price", _DECIMAL, nullable=True),
        sa.Column("exit_reason", sa.String(length=64), nullable=True),
        sa.Column("both_sl_tp_touched", sa.Boolean(), nullable=False),
        sa.Column("bars_held", sa.Integer(), nullable=False),
        sa.Column("quantity", _DECIMAL, nullable=False),
        sa.Column("fees", _DECIMAL, nullable=False),
        sa.Column("slippage_cost", _DECIMAL, nullable=False),
        sa.Column("gross_pnl", _DECIMAL, nullable=False),
        sa.Column("net_pnl", _DECIMAL, nullable=False),
        sa.Column("realized_r", _DECIMAL, nullable=True),
        sa.Column("targets_json", _JSON, nullable=True),
        sa.Column("evidence_json", _JSON, nullable=True),
        sa.Column("rejection_reasons_json", _JSON, nullable=False),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["backtest_run_id"], ["backtest_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["evaluation_id"], ["strategy_evaluations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["strategy_config_id"], ["strategy_configs.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"], ["strategy_definitions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_journal_direction_outcome",
        "trade_journal_entries",
        ["direction", "outcome"],
        unique=False,
    )
    op.create_index(
        "ix_journal_instrument_signal",
        "trade_journal_entries",
        ["instrument_id", "signal_timestamp"],
        unique=False,
    )
    op.create_index(
        "ix_journal_strategy_outcome",
        "trade_journal_entries",
        ["strategy_id", "outcome"],
        unique=False,
    )

    op.create_table(
        "trade_fills",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("journal_entry_id", sa.String(length=36), nullable=False),
        sa.Column("fill_role", sa.String(length=16), nullable=False),
        sa.Column("side", sa.String(length=16), nullable=False),
        sa.Column("fill_timestamp", _UTC_DT, nullable=False),
        sa.Column("base_price", _DECIMAL, nullable=True),
        sa.Column("fill_price", _DECIMAL, nullable=False),
        sa.Column("quantity", _DECIMAL, nullable=False),
        sa.Column("fee_amount", _DECIMAL, nullable=False),
        sa.Column("slippage_amount", _DECIMAL, nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(
            ["journal_entry_id"], ["trade_journal_entries.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("journal_entry_id", "fill_role", name="uq_trade_fill_role"),
    )
    op.create_index(
        "ix_trade_fills_timestamp", "trade_fills", ["fill_timestamp"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_trade_fills_timestamp", table_name="trade_fills")
    op.drop_table("trade_fills")
    op.drop_index("ix_journal_strategy_outcome", table_name="trade_journal_entries")
    op.drop_index("ix_journal_instrument_signal", table_name="trade_journal_entries")
    op.drop_index("ix_journal_direction_outcome", table_name="trade_journal_entries")
    op.drop_table("trade_journal_entries")
    op.drop_index("ix_eval_strategy_time", table_name="strategy_evaluations")
    op.drop_index("ix_eval_instrument_time", table_name="strategy_evaluations")
    op.drop_index("ix_eval_direction_time", table_name="strategy_evaluations")
    op.drop_table("strategy_evaluations")
    op.drop_index("ix_backtest_runs_strategy_created", table_name="backtest_runs")
    op.drop_index("ix_backtest_runs_instrument_created", table_name="backtest_runs")
    op.drop_index("ix_backtest_runs_backtest_config_hash", table_name="backtest_runs")
    op.drop_table("backtest_runs")
    op.drop_index("ix_strategy_configs_config_hash", table_name="strategy_configs")
    op.drop_table("strategy_configs")
    op.drop_table("strategy_definitions")
    op.drop_index("ix_candles_lookup", table_name="candles")
    op.drop_table("candles")
    op.drop_index("ix_instruments_kind_tradable", table_name="instruments")
    op.drop_index("ix_instruments_symbol", table_name="instruments")
    op.drop_table("instruments")
    op.drop_table("accounts")
