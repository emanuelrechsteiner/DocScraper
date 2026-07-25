"""add users.subscription_status/current_period_end/cancel_at_period_end

Persists real Stripe subscription state (Fix 2/3, api/services/billing.py
`_handle_subscription_updated_db`) instead of leaving the dashboard's
subscription fields as permanent placeholders.

Revision ID: c4d8f2a6b913
Revises: 7a2e9f4c1b6d
Create Date: 2026-07-25 00:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4d8f2a6b913"
down_revision: Union[str, None] = "7a2e9f4c1b6d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("subscription_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column(
            "cancel_at_period_end",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "cancel_at_period_end")
    op.drop_column("users", "current_period_end")
    op.drop_column("users", "subscription_status")
