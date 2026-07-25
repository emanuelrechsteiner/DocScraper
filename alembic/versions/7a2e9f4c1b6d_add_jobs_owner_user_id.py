"""add jobs.owner_user_id for dashboard-submitted job ownership

Revision ID: 7a2e9f4c1b6d
Revises: 31d1c2251f30
Create Date: 2026-07-25 00:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7a2e9f4c1b6d"
down_revision: Union[str, None] = "31d1c2251f30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "jobs", sa.Column("owner_user_id", sa.String(length=64), nullable=True)
    )
    op.create_index("ix_jobs_owner_user_id", "jobs", ["owner_user_id"])


def downgrade() -> None:
    op.drop_index("ix_jobs_owner_user_id", table_name="jobs")
    op.drop_column("jobs", "owner_user_id")
