"""The job queue's schema for procrastinate 3.12

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-07 12:00:00.000000

Procrastinate's own migrations from 3.10 (``procrastinate_3.10.0.sql``) to
3.12: 3.11 fetches jobs without a lock faster, 3.12 adds a lock mode to
jobs (deferring now calls ``procrastinate_defer_jobs_v2``) and an index on
the lock. Copied, so that this migration stays as it is when procrastinate
moves on.
"""

from pathlib import Path

from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"

HERE = Path(__file__).parent.parent


def upgrade() -> None:
    op.execute((HERE / "procrastinate_3.12.0.sql").read_text())


def downgrade() -> None:
    op.execute((HERE / "procrastinate_3.12.0_down.sql").read_text())
