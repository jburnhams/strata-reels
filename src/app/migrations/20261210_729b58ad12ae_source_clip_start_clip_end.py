"""source clip_start clip_end

Revision ID: 729b58ad12ae
Revises: d3f6a8b1c4e7
Create Date: 2026-12-10 19:58:43.105412

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "729b58ad12ae"
down_revision: str | Sequence[str] | None = "d3f6a8b1c4e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("sources", schema=None) as batch_op:
        batch_op.add_column(sa.Column("clip_start", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("clip_end", sa.Float(), nullable=True))
        batch_op.drop_constraint(batch_op.f("uq_sources_fingerprint"), type_="unique")
        batch_op.create_index(batch_op.f("ix_sources_fingerprint"), ["fingerprint"], unique=False)
        batch_op.create_index(
            "uq_sources_whole_fingerprint",
            ["fingerprint"],
            unique=True,
            sqlite_where=sa.text("clip_start IS NULL AND clip_end IS NULL"),
            postgresql_where=sa.text("clip_start IS NULL AND clip_end IS NULL"),
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("sources", schema=None) as batch_op:
        batch_op.drop_index("uq_sources_whole_fingerprint")
        batch_op.drop_index(batch_op.f("ix_sources_fingerprint"))
        batch_op.create_unique_constraint(
            batch_op.f("uq_sources_fingerprint"), ["fingerprint"], postgresql_nulls_not_distinct=False
        )
        batch_op.drop_column("clip_end")
        batch_op.drop_column("clip_start")
