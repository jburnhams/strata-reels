"""timeline renders

Revision ID: c5a7e1f39b64
Revises: b1f4d2a6c8e3
Create Date: 2026-12-08 23:50:00.000000

The project timeline rendered to a file: the full render or a quicker preview of a window. Nothing existing changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5a7e1f39b64"
down_revision: str | Sequence[str] | None = "b1f4d2a6c8e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "timeline_renders",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("profile", sa.String(length=20), nullable=False),
        sa.Column("skip", sa.JSON(), nullable=False),
        sa.Column("start", sa.String(length=40), nullable=True),
        sa.Column("end", sa.String(length=40), nullable=True),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("file", sa.String(length=200), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("bytes", sa.BigInteger(), nullable=True),
        sa.Column("manifest", sa.JSON(), nullable=True),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_timeline_renders_job_id_jobs")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_timeline_renders_project_id_projects")),
        sa.ForeignKeyConstraint(
            ["revision_id"], ["timeline_revisions.id"], name=op.f("fk_timeline_renders_revision_id_timeline_revisions")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_timeline_renders")),
    )
    with op.batch_alter_table("timeline_renders", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_timeline_renders_key"), ["key"], unique=False)
        batch_op.create_index(batch_op.f("ix_timeline_renders_project_id"), ["project_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_timeline_renders_revision_id"), ["revision_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("timeline_renders")
