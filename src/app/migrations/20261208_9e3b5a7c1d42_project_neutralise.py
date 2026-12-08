"""project neutralise

Revision ID: 9e3b5a7c1d42
Revises: 4d8a1c6e9b27
Create Date: 2026-12-08 09:00:00.000000

Whether a project's renders get each shot's colour fix; on for every project that exists.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9e3b5a7c1d42"
down_revision: str | Sequence[str] | None = "4d8a1c6e9b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(sa.Column("neutralise", sa.Boolean(), server_default=sa.true(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_column("neutralise")
