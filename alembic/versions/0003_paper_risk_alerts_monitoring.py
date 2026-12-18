"""Add paper trading, risk controls, alerts, and soak monitoring tables.

Revision ID: 0003_paper_risk_alerts
Revises: 0002_knowledge_and_ai
Create Date: 2026-12-16 14:00:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0003_paper_risk_alerts"
down_revision: Union[str, Sequence[str], None] = "0002_knowledge_and_ai"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_DECIMAL = sa.Numeric(precision=28, scale=10)
_UTC_DT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "paper_accounts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("account_key", sa.String(length=64), nullable=False),
        sa.Column("starting_balance", _DECIMAL, nullable=False),
        sa.Column("cash_balance", _DECIMAL, nullable=False),
        sa.Column("realized_pnl", _DECIMAL, nullable=False),
        sa.Column("total_fees_paid", _DECIMAL, nullable=False),
        sa.Column("total_slippage_paid", _DECIMAL, nullable=False),
        sa.Column("daily_realized_pnl", _DECIMAL, nullable=False),
        sa.Column("daily_utc_date", sa.String(length=16), nullable=False),
        sa.Column("last_trade_at", _UTC_DT, nullable=True),
        sa.Column("last_loss_at", _UTC_DT, nullable=True),
        sa.Column("lockout_until", _UTC_DT, nullable=True),
        sa.Column("is_trading_paused", sa.Boolean(), nullable=False),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_key"),
    )

    op.create_table(
        "paper_positions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("instrument_id", sa.String(length=36), nullable=True),
        sa.Column("evaluation_id", sa.String(length=36), nullable=True),
        sa.Column("journal_entry_id", sa.String(length=36), nullable=True),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("underlying_symbol", sa.String(length=32), nullable=False),
        sa.Column("instrument_kind", sa.String(length=32), nullable=False),
        sa.Column("side", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("initial_quantity", _DECIMAL, nullable=False),
        sa.Column("remaining_quantity", _DECIMAL, nullable=False),
        sa.Column("contract_value", _DECIMAL, nullable=False),
        sa.Column("tick_size", _DECIMAL, nullable=False),
        sa.Column("entry_price", _DECIMAL, nullable=False),
        sa.Column("mark_price", _DECIMAL, nullable=False),
        sa.Column("stop_loss", _DECIMAL, nullable=False),
        sa.Column("targets_json", _JSON, nullable=False),
        sa.Column("next_target_index", sa.Integer(), nullable=False),
        sa.Column("initial_risk_amount", _DECIMAL, nullable=False),
        sa.Column("realized_pnl", _DECIMAL, nullable=False),
        sa.Column("unrealized_pnl", _DECIMAL, nullable=False),
        sa.Column("fees_paid", _DECIMAL, nullable=False),
        sa.Column("slippage_paid", _DECIMAL, nullable=False),
        sa.Column("exit_reason", sa.String(length=64), nullable=True),
        sa.Column("opened_at", _UTC_DT, nullable=False),
        sa.Column("closed_at", _UTC_DT, nullable=True),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["paper_accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["evaluation_id"], ["strategy_evaluations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["instrument_id"], ["instruments.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["journal_entry_id"], ["trade_journal_entries.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_paper_positions_account_status",
        "paper_positions",
        ["account_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_paper_positions_symbol_status",
        "paper_positions",
        ["symbol", "status"],
        unique=False,
    )

    op.create_table(
        "paper_orders",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("position_id", sa.String(length=36), nullable=True),
        sa.Column("evaluation_id", sa.String(length=36), nullable=True),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("side", sa.String(length=16), nullable=False),
        sa.Column("order_type", sa.String(length=16), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("requested_quantity", _DECIMAL, nullable=False),
        sa.Column("filled_quantity", _DECIMAL, nullable=False),
        sa.Column("limit_price", _DECIMAL, nullable=True),
        sa.Column("avg_fill_price", _DECIMAL, nullable=True),
        sa.Column("stop_loss", _DECIMAL, nullable=True),
        sa.Column("targets_json", _JSON, nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["paper_accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["evaluation_id"], ["strategy_evaluations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["position_id"], ["paper_positions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        "ix_paper_orders_account_created",
        "paper_orders",
        ["account_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "paper_fills",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("order_id", sa.String(length=36), nullable=False),
        sa.Column("position_id", sa.String(length=36), nullable=False),
        sa.Column("fill_role", sa.String(length=32), nullable=False),
        sa.Column("side", sa.String(length=16), nullable=False),
        sa.Column("base_price", _DECIMAL, nullable=False),
        sa.Column("fill_price", _DECIMAL, nullable=False),
        sa.Column("quantity", _DECIMAL, nullable=False),
        sa.Column("fee_amount", _DECIMAL, nullable=False),
        sa.Column("slippage_amount", _DECIMAL, nullable=False),
        sa.Column("realized_pnl", _DECIMAL, nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("fill_timestamp", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["paper_orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["position_id"], ["paper_positions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_paper_fills_position_time",
        "paper_fills",
        ["position_id", "fill_timestamp"],
        unique=False,
    )

    op.create_table(
        "risk_configs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("config_key", sa.String(length=64), nullable=False),
        sa.Column("risk_json", _JSON, nullable=False),
        sa.Column("paper_json", _JSON, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("config_key"),
    )

    op.create_table(
        "risk_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("evaluation_id", sa.String(length=36), nullable=True),
        sa.Column("approved", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("details_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["evaluation_id"], ["strategy_evaluations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_risk_events_symbol_created",
        "risk_events",
        ["symbol", "created_at"],
        unique=False,
    )

    op.create_table(
        "system_alerts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("alert_key", sa.String(length=128), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("occurrence_count", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", _UTC_DT, nullable=False),
        sa.Column("last_seen_at", _UTC_DT, nullable=False),
        sa.Column("resolved_at", _UTC_DT, nullable=True),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("alert_key"),
    )
    op.create_index(
        "ix_system_alerts_status_last_seen",
        "system_alerts",
        ["status", "last_seen_at"],
        unique=False,
    )
    op.create_index(
        "ix_system_alerts_category_key",
        "system_alerts",
        ["category", "alert_key"],
        unique=False,
    )

    op.create_table(
        "soak_health_snapshots",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("recorded_at", _UTC_DT, nullable=False),
        sa.Column("uptime_seconds", sa.Numeric(precision=18, scale=3), nullable=False),
        sa.Column("rss_mb", sa.Numeric(precision=12, scale=3), nullable=False),
        sa.Column("cpu_pct", sa.Numeric(precision=8, scale=3), nullable=False),
        sa.Column("ws_status", sa.String(length=32), nullable=False),
        sa.Column("ws_reconnects", sa.Integer(), nullable=False),
        sa.Column("db_status", sa.String(length=32), nullable=False),
        sa.Column("db_failed_writes", sa.Integer(), nullable=False),
        sa.Column("pending_candles", sa.Integer(), nullable=False),
        sa.Column("missing_candles", sa.Integer(), nullable=False),
        sa.Column("open_paper_positions", sa.Integer(), nullable=False),
        sa.Column("ws_queue_depth", sa.Integer(), nullable=False),
        sa.Column("worker_states_json", _JSON, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_soak_snapshots_recorded_at",
        "soak_health_snapshots",
        ["recorded_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_soak_snapshots_recorded_at", table_name="soak_health_snapshots")
    op.drop_table("soak_health_snapshots")
    op.drop_index("ix_system_alerts_category_key", table_name="system_alerts")
    op.drop_index("ix_system_alerts_status_last_seen", table_name="system_alerts")
    op.drop_table("system_alerts")
    op.drop_index("ix_risk_events_symbol_created", table_name="risk_events")
    op.drop_table("risk_events")
    op.drop_table("risk_configs")
    op.drop_index("ix_paper_fills_position_time", table_name="paper_fills")
    op.drop_table("paper_fills")
    op.drop_index("ix_paper_orders_account_created", table_name="paper_orders")
    op.drop_table("paper_orders")
    op.drop_index("ix_paper_positions_symbol_status", table_name="paper_positions")
    op.drop_index("ix_paper_positions_account_status", table_name="paper_positions")
    op.drop_table("paper_positions")
    op.drop_table("paper_accounts")
