"""Add persistent perpetual funding-rate accounting columns.

Revision ID: 0005_funding_accounting
Revises: 0004_runtime_settings
Create Date: 2026-12-18 10:15:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005_funding_accounting"
down_revision: Union[str, Sequence[str], None] = "0004_runtime_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DECIMAL = sa.Numeric(28, 10, asdecimal=True)
_UTC_DT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column(
        "backtest_runs",
        sa.Column("total_funding_pnl", _DECIMAL, nullable=False, server_default="0"),
    )
    op.add_column(
        "trade_journal_entries",
        sa.Column("funding_pnl", _DECIMAL, nullable=False, server_default="0"),
    )
    op.add_column(
        "paper_accounts",
        sa.Column("total_funding_pnl", _DECIMAL, nullable=False, server_default="0"),
    )
    op.add_column(
        "paper_positions",
        sa.Column("funding_pnl", _DECIMAL, nullable=False, server_default="0"),
    )
    op.add_column(
        "paper_positions",
        sa.Column(
            "funding_interval_seconds",
            sa.Integer(),
            nullable=False,
            server_default="28800",
        ),
    )
    op.add_column(
        "paper_positions",
        sa.Column("last_funding_at", _UTC_DT, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("paper_positions", "last_funding_at")
    op.drop_column("paper_positions", "funding_interval_seconds")
    op.drop_column("paper_positions", "funding_pnl")
    op.drop_column("paper_accounts", "total_funding_pnl")
    op.drop_column("trade_journal_entries", "funding_pnl")
    op.drop_column("backtest_runs", "total_funding_pnl")
