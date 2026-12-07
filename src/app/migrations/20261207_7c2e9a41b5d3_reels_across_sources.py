"""reels across sources

Revision ID: 7c2e9a41b5d3
Revises: 5b1c0d7e2a41
Create Date: 2026-12-07 23:00:00.000000

A reel's tape may be None: the reel is cut from every tape of its project.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c2e9a41b5d3"
down_revision: str | Sequence[str] | None = "5b1c0d7e2a41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("reels", schema=None) as batch_op:
        batch_op.alter_column("source_id", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    """Downgrade schema (a reel across the project has no one tape: it goes to the project's first)."""
    op.execute(
        "UPDATE reels SET source_id = (SELECT min(source_id) FROM project_sources WHERE project_sources.project_id = reels.project_id) "
        "WHERE source_id IS NULL"
    )
    with op.batch_alter_table("reels", schema=None) as batch_op:
        batch_op.alter_column("source_id", existing_type=sa.Integer(), nullable=False)
