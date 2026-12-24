"""timelines

Revision ID: b1f4d2a6c8e3
Revises: 9e3b5a7c1d42
Create Date: 2026-12-08 19:30:00.000000

A project's timeline and its saved revisions. Nothing existing changes; a timeline is made when it is first edited.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b1f4d2a6c8e3"
down_revision: str | Sequence[str] | None = "9e3b5a7c1d42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "timelines",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_timelines_project_id_projects")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_timelines")),
        sa.UniqueConstraint("project_id", name=op.f("uq_timelines_project_id")),
    )
    op.create_table(
        "timeline_revisions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("timeline_id", sa.Integer(), nullable=False),
        sa.Column("base_id", sa.Integer(), nullable=True),
        sa.Column("author", sa.String(length=200), nullable=False),
        sa.Column("label", sa.String(length=200), nullable=False),
        sa.Column("doc", sa.JSON(), nullable=False),
        sa.Column("duration", sa.String(length=40), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["base_id"], ["timeline_revisions.id"], name=op.f("fk_timeline_revisions_base_id_timeline_revisions")
        ),
        sa.ForeignKeyConstraint(
            ["timeline_id"], ["timelines.id"], name=op.f("fk_timeline_revisions_timeline_id_timelines")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_timeline_revisions")),
    )
    with op.batch_alter_table("timeline_revisions", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_timeline_revisions_timeline_id"), ["timeline_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("timeline_revisions")
    op.drop_table("timelines")
