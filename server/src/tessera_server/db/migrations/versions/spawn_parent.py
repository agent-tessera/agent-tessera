"""Record the parent instance of a spawned child.

Fresh installs create the columns via `Base.metadata.create_all` in 0001.
This revision adds them when upgrading a database created before spawn.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add parent columns on `instances` when they are missing."""
    bind = op.get_bind()
    columns = {column["name"] for column in inspect(bind).get_columns("instances")}
    with op.batch_alter_table("instances") as batch:
        if "parent_instance_id" not in columns:
            batch.add_column(sa.Column("parent_instance_id", sa.String(length=32), nullable=True))
        if "parent_run_id" not in columns:
            batch.add_column(sa.Column("parent_run_id", sa.String(length=64), nullable=True))


def downgrade() -> None:
    """Remove the parent columns from `instances`."""
    bind = op.get_bind()
    columns = {column["name"] for column in inspect(bind).get_columns("instances")}
    with op.batch_alter_table("instances") as batch:
        if "parent_run_id" in columns:
            batch.drop_column("parent_run_id")
        if "parent_instance_id" in columns:
            batch.drop_column("parent_instance_id")
