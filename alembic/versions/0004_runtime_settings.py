"""Add non-secret runtime_settings table for persistent UI/service configuration.

Revision ID: 0004_runtime_settings
Revises: 0003_paper_risk_alerts
Create Date: 2026-12-18 04:30:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0004_runtime_settings"
down_revision: Union[str, Sequence[str], None] = "0003_paper_risk_alerts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_UTC_DT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "runtime_settings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("setting_key", sa.String(length=64), nullable=False),
        sa.Column("value_json", _JSON, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("setting_key", name="uq_runtime_settings_key"),
    )


def downgrade() -> None:
    op.drop_table("runtime_settings")
