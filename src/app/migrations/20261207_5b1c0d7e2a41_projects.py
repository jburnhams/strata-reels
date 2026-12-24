"""projects

Revision ID: 5b1c0d7e2a41
Revises: 3a740f8560a6
Create Date: 2026-12-07 21:00:00.000000

Projects collect sources. Everything already there goes into one project called "Library" (made only when there is a
source or a reel), in source order, and every reel takes its project from that: no result or override is touched, so
nothing is analysed again.
"""

import datetime
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b1c0d7e2a41"
down_revision: str | Sequence[str] | None = "3a740f8560a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    projects = op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_projects")),
        sa.UniqueConstraint("name", name=op.f("uq_projects_name")),
    )
    project_sources = op.create_table(
        "project_sources",
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("added", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_project_sources_project_id_projects")),
        sa.ForeignKeyConstraint(["source_id"], ["sources.id"], name=op.f("fk_project_sources_source_id_sources")),
        sa.PrimaryKeyConstraint("project_id", "source_id", name=op.f("pk_project_sources")),
    )
    with op.batch_alter_table("project_sources", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_project_sources_source_id"), ["source_id"], unique=False)

    # The reels get their project in three steps: a nullable column, the backfill, then NOT NULL.
    with op.batch_alter_table("reels", schema=None) as batch_op:
        batch_op.add_column(sa.Column("project_id", sa.Integer(), nullable=True))

    bind = op.get_bind()
    source_ids = [r[0] for r in bind.execute(sa.text("SELECT id FROM sources ORDER BY id"))]
    reel_count = bind.execute(sa.text("SELECT count(*) FROM reels")).scalar() or 0
    if source_ids or reel_count:
        now = datetime.datetime.now(datetime.UTC)
        bind.execute(sa.insert(projects).values(name="Library", created=now))
        library = bind.execute(sa.text("SELECT id FROM projects WHERE name = 'Library'")).scalar_one()
        for position, source_id in enumerate(source_ids, start=1):
            bind.execute(
                sa.insert(project_sources).values(project_id=library, source_id=source_id, position=position, added=now)
            )
        bind.execute(sa.text("UPDATE reels SET project_id = :p"), {"p": library})

    with op.batch_alter_table("reels", schema=None) as batch_op:
        batch_op.alter_column("project_id", existing_type=sa.Integer(), nullable=False)
        batch_op.create_index(batch_op.f("ix_reels_project_id"), ["project_id"], unique=False)
        batch_op.create_foreign_key(batch_op.f("fk_reels_project_id_projects"), "projects", ["project_id"], ["id"])


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("reels", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("fk_reels_project_id_projects"), type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_reels_project_id"))
        batch_op.drop_column("project_id")
    with op.batch_alter_table("project_sources", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_project_sources_source_id"))
    op.drop_table("project_sources")
    op.drop_table("projects")
