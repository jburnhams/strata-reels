"""source looks

Revision ID: d3f6a8b1c4e7
Revises: c5a7e1f39b64
Create Date: 2026-12-09 11:00:00.000000

A source's look in a project (colour studio): the look id and its strength on the project-source link; none for every existing row.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3f6a8b1c4e7"
down_revision: str | Sequence[str] | None = "c5a7e1f39b64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("project_sources", schema=None) as batch_op:
        batch_op.add_column(sa.Column("look", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("look_strength", sa.Float(), server_default="1.0", nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("project_sources", schema=None) as batch_op:
        batch_op.drop_column("look_strength")
        batch_op.drop_column("look")
