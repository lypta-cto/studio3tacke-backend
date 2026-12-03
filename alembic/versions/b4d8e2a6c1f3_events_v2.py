"""events v2: a length while the date is to be set, needs invoice on a booking

- Sessions: `duration_minutes` — the planned length of a session whose date
  is still to be set ("three hours, the day to agree"). A dated session's
  length stays its end − start; this is null for those.
- Bookings: `needs_invoice` — whether its payments need an invoice (null:
  when the payer is a company, as before). An event's orderer decides it
  once and every payment line on it carries it.

Both columns are nullable and start empty, so the rows already there read
exactly as before. Downgrade drops them.

Revision ID: b4d8e2a6c1f3
Revises: 9c2e7d41b5a8
Create Date: 2026-12-03 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d8e2a6c1f3"
down_revision: str | None = "9c2e7d41b5a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("studio_sessions", sa.Column("duration_minutes", sa.Integer(), nullable=True))
    op.add_column("studio_bookings", sa.Column("needs_invoice", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("studio_bookings", "needs_invoice")
    op.drop_column("studio_sessions", "duration_minutes")
