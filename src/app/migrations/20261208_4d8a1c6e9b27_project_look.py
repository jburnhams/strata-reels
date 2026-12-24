"""project look

Revision ID: 4d8a1c6e9b27
Revises: 7c2e9a41b5d3
Create Date: 2026-12-08 00:30:00.000000

A project's look (a colour treatment applied to every render of it) and its strength.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4d8a1c6e9b27"
down_revision: str | Sequence[str] | None = "7c2e9a41b5d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(sa.Column("look", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("look_strength", sa.Float(), server_default="1.0", nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_column("look_strength")
        batch_op.drop_column("look")
