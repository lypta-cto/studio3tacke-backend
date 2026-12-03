"""review fixes: original amount of a card charge, sessions to schedule, refunded vouchers

- Entries: `original_amount` / `original_currency` — a card charge in EUR on
  the RSD bank account keeps the RSD that left the account in `amount` and
  the 40 EUR it was in here (shown, never summed).
- Sessions: `starts_at` / `ends_at` may be null — "date to be set" (a
  birthday booked before the day is agreed).
- Vouchers: status `refunded` — the money went back in full; not redeemable.
- Categories: "Owner draw" (from the import of her notes) is merged into
  "Profit split" — one category for "we took 30 000 each". Its lines move
  there; it is renamed when there is no Profit split yet.

Downgrade: a session still to schedule gets the day it was made (and the
program's length), a refunded voucher becomes `expired`, the original amount
goes (the amount in the account's currency stays). The merge is not undone.

Revision ID: 9c2e7d41b5a8
Revises: 35c57cde0577
Create Date: 2026-12-03 19:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c2e7d41b5a8"
down_revision: str | None = "35c57cde0577"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _merge_owner_draw(bind) -> None:
    rows = list(
        bind.execute(
            sa.text(
                "SELECT id, lower(name) FROM money_categories WHERE direction = 'expense' "
                "AND lower(name) IN ('owner draw', 'profit split') ORDER BY sort_order"
            )
        )
    )
    draws = [cid for cid, name in rows if name == "owner draw"]
    splits = [cid for cid, name in rows if name == "profit split"]
    if not draws:
        return
    if not splits:
        keep = draws.pop(0)
        bind.execute(
            sa.text(
                "UPDATE money_categories SET name = 'Profit split', expense_group = 'payouts', "
                "icon = COALESCE(icon, 'i-lucide-split'), color = COALESCE(color, 'purple') "
                "WHERE id = :id"
            ),
            {"id": keep},
        )
    else:
        keep = splits[0]
    for draw in draws:
        bind.execute(
            sa.text("UPDATE money_entries SET category_id = :keep WHERE category_id = :draw"),
            {"keep": keep, "draw": draw},
        )
        bind.execute(sa.text("DELETE FROM money_categories WHERE id = :id"), {"id": draw})


def upgrade() -> None:
    bind = op.get_bind()

    op.add_column(
        "money_entries",
        sa.Column("original_amount", sa.Numeric(precision=12, scale=2), nullable=True),
    )
    op.add_column(
        "money_entries", sa.Column("original_currency", sa.String(length=3), nullable=True)
    )

    op.alter_column(
        "studio_sessions", "starts_at", existing_type=sa.DateTime(timezone=True), nullable=True
    )
    op.alter_column(
        "studio_sessions", "ends_at", existing_type=sa.DateTime(timezone=True), nullable=True
    )

    # Nothing below uses the new value, so it can be added in this transaction
    op.execute("ALTER TYPE studio_voucher_status ADD VALUE IF NOT EXISTS 'refunded'")

    _merge_owner_draw(bind)


def downgrade() -> None:
    # Postgres cannot drop an enum value: refunded vouchers become expired
    op.execute("ALTER TYPE studio_voucher_status RENAME TO studio_voucher_status_v1")
    op.execute("CREATE TYPE studio_voucher_status AS ENUM ('sold', 'redeemed', 'expired')")
    op.execute(
        "ALTER TABLE studio_vouchers ALTER COLUMN status TYPE studio_voucher_status USING "
        "(CASE WHEN status::text = 'refunded' THEN 'expired' ELSE status::text END)"
        "::studio_voucher_status"
    )
    op.execute("DROP TYPE studio_voucher_status_v1")

    # A session still to schedule is put on the day it was made
    op.execute("UPDATE studio_sessions s SET starts_at = s.created_at WHERE s.starts_at IS NULL")
    op.execute(
        "UPDATE studio_sessions s SET ends_at = s.starts_at + make_interval(mins => "
        "(SELECT p.duration_minutes FROM studio_programs p WHERE p.id = s.program_id)) "
        "WHERE s.ends_at IS NULL"
    )
    op.alter_column(
        "studio_sessions", "ends_at", existing_type=sa.DateTime(timezone=True), nullable=False
    )
    op.alter_column(
        "studio_sessions", "starts_at", existing_type=sa.DateTime(timezone=True), nullable=False
    )

    op.drop_column("money_entries", "original_currency")
    op.drop_column("money_entries", "original_amount")
