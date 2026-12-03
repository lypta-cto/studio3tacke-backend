"""money v1: books, wallet, refunds, expense groups, payment links, counts

- Accounts: kind `wallet` (cash Milica holds for the studio).
- Entries: kind `refund` (money given back, reduces income); `book` —
  `studio` for every line so far, `radnja` for the sole proprietorship's own
  (its tax); links to what a line pays for (booking, course block, voucher,
  sale), the session an expense was spent on, the client who paid, the team
  member a payout went to, and the count an adjustment came from.
- A booking's `money_entry_id` moves onto the line (`money_entries.booking_id`,
  with the booking's payer as the line's client) and the column goes: a
  booking can now be paid in several lines (advances).
- A payout line whose counterparty is one of the team ("Tijana") points at
  that team member.
- Categories: `expense_group` (fixed / variable / materials / marketing /
  payouts / other), read from the seeded names; any other expense category
  is `other`. A book that already has categories gets the three v1 adds:
  Services (kiln firing…), Profit split, Taxes & fees. (An empty book is
  seeded by the app on first open, as before.)
- `money_counts`: "5.4. izbrojano 74000" — counted vs expected.

Revision ID: 35c57cde0577
Revises: 44d98ed60ad5
Create Date: 2026-12-03 15:02:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "35c57cde0577"
down_revision: str | None = "44d98ed60ad5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

book = postgresql.ENUM("studio", "radnja", name="money_book")
expense_group = postgresql.ENUM(
    "fixed", "variable", "materials", "marketing", "payouts", "other", name="money_expense_group"
)

# Seeded names (without the hint in brackets) → group. The import of her
# notes added "Owner draw": money she took out, a payout.
GROUPS = {
    "rent": "fixed",
    "taxes & fees": "fixed",
    "electricity & utilities": "variable",
    "ads": "marketing",
    "packaging & print": "marketing",
    "clay & glazes": "materials",
    "tools & equipment": "materials",
    "furniture & shelves": "materials",
    "supplies": "materials",
    "team payouts": "payouts",
    "profit split": "payouts",
    "owner draw": "payouts",
}

# (name, direction, group, icon, colour) — added to a book already in use
ADDED = [
    ("Services (kiln firing…)", "income", None, "i-lucide-flame", "orange"),
    ("Profit split", "expense", "payouts", "i-lucide-split", "purple"),
    ("Taxes & fees", "expense", "fixed", "i-lucide-landmark", "slate"),
]

LINKS = [
    # (column, table, ondelete)
    ("client_id", "studio_clients", "RESTRICT"),
    ("team_member_id", "team_members", "RESTRICT"),
    ("booking_id", "studio_bookings", "SET NULL"),
    ("enrollment_id", "studio_enrollments", "SET NULL"),
    ("voucher_id", "studio_vouchers", "SET NULL"),
    ("sale_id", "studio_sales", "SET NULL"),
    ("session_id", "studio_sessions", "SET NULL"),
    ("count_id", "money_counts", "CASCADE"),
]


def _base(name: str) -> str:
    return name.split(" (")[0].strip().lower()


def upgrade() -> None:
    bind = op.get_bind()

    # Nothing below uses the new values, so they can be added in this transaction
    op.execute("ALTER TYPE money_account_kind ADD VALUE IF NOT EXISTS 'wallet' BEFORE 'other'")
    op.execute("ALTER TYPE money_entry_kind ADD VALUE IF NOT EXISTS 'refund'")

    # --- Counts
    op.create_table(
        "money_counts",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("counted", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("expected", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["money_accounts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("account_id", "created_by_id", "date"):
        op.create_index(op.f(f"ix_money_counts_{column}"), "money_counts", [column], unique=False)

    # --- Categories: groups, and the three v1 adds for a book in use
    expense_group.create(bind, checkfirst=True)
    op.add_column(
        "money_categories",
        sa.Column(
            "expense_group",
            postgresql.ENUM(name="money_expense_group", create_type=False),
            nullable=True,
        ),
    )
    categories = list(bind.execute(sa.text("SELECT id, name, direction FROM money_categories")))
    for category_id, name, direction in categories:
        if direction != "expense":
            continue
        bind.execute(
            sa.text(
                "UPDATE money_categories SET expense_group = CAST(:g AS money_expense_group) "
                "WHERE id = :id"
            ),
            {"g": GROUPS.get(_base(name), "other"), "id": category_id},
        )
    if categories:
        taken = {(_base(name), direction) for _, name, direction in categories}
        for name, direction, group, icon, color in ADDED:
            if (_base(name), direction) in taken:
                continue
            last = bind.scalar(
                sa.text(
                    "SELECT COALESCE(MAX(sort_order), 0) FROM money_categories "
                    "WHERE direction = CAST(:d AS money_direction)"
                ),
                {"d": direction},
            )
            bind.execute(
                sa.text(
                    "INSERT INTO money_categories "
                    "(id, name, direction, expense_group, icon, color, archived, sort_order) "
                    "VALUES (:id, :name, CAST(:d AS money_direction), "
                    "CAST(:g AS money_expense_group), :icon, :color, false, :order)"
                ),
                {
                    "id": uuid.uuid4(),
                    "name": name,
                    "d": direction,
                    "g": group,
                    "icon": icon,
                    "color": color,
                    "order": last + 1,
                },
            )

    # --- Entries: the book, and what a line is for
    book.create(bind, checkfirst=True)
    op.add_column(
        "money_entries",
        sa.Column(
            "book",
            postgresql.ENUM(name="money_book", create_type=False),
            server_default="studio",
            nullable=False,
        ),
    )
    for column, table, ondelete in LINKS:
        op.add_column("money_entries", sa.Column(column, sa.Uuid(), nullable=True))
        op.create_index(op.f(f"ix_money_entries_{column}"), "money_entries", [column], unique=False)
        op.create_foreign_key(
            f"money_entries_{column}_fkey",
            "money_entries",
            table,
            [column],
            ["id"],
            ondelete=ondelete,
        )

    # A booking's line points at the booking now, with its payer as the client
    op.execute(
        "UPDATE money_entries e SET booking_id = b.id, client_id = b.client_id "
        "FROM studio_bookings b WHERE b.money_entry_id = e.id"
    )
    # A payout to one of the team names them
    op.execute(
        "UPDATE money_entries e SET team_member_id = t.id FROM team_members t, money_categories c "
        "WHERE e.category_id = c.id AND c.expense_group = 'payouts' AND e.kind = 'expense' "
        "AND lower(trim(e.counterparty)) = lower(t.name)"
    )

    op.drop_constraint("studio_bookings_money_entry_id_fkey", "studio_bookings", type_="foreignkey")
    op.drop_index(op.f("ix_studio_bookings_money_entry_id"), table_name="studio_bookings")
    op.drop_column("studio_bookings", "money_entry_id")


def _recreate_enum(name: str, values: list[str], table: str, column: str, fallback: str) -> None:
    """Postgres cannot drop an enum value: rows with a value that goes take
    `fallback`, and the type is made again with the old values."""
    quoted = ", ".join(f"'{value}'" for value in values)
    op.execute(f"ALTER TYPE {name} RENAME TO {name}_v1")
    op.execute(f"CREATE TYPE {name} AS ENUM ({quoted})")
    op.execute(
        f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {name} USING "
        f"(CASE WHEN {column}::text IN ({quoted}) THEN {column}::text ELSE '{fallback}' END)"
        f"::{name}"
    )
    op.execute(f"DROP TYPE {name}_v1")


def downgrade() -> None:
    bind = op.get_bind()

    # The booking's line goes back on the booking (its first income line)
    op.add_column("studio_bookings", sa.Column("money_entry_id", sa.Uuid(), nullable=True))
    op.execute(
        "UPDATE studio_bookings b SET money_entry_id = ("
        "SELECT e.id FROM money_entries e WHERE e.booking_id = b.id AND e.kind = 'income' "
        "ORDER BY e.date, e.created_at LIMIT 1)"
    )
    op.create_index(
        op.f("ix_studio_bookings_money_entry_id"),
        "studio_bookings",
        ["money_entry_id"],
        unique=False,
    )
    op.create_foreign_key(
        "studio_bookings_money_entry_id_fkey",
        "studio_bookings",
        "money_entries",
        ["money_entry_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Adjustment lines stay as ordinary lines; the counts go
    for column, _, _ in reversed(LINKS):
        op.drop_constraint(f"money_entries_{column}_fkey", "money_entries", type_="foreignkey")
        op.drop_index(op.f(f"ix_money_entries_{column}"), table_name="money_entries")
        op.drop_column("money_entries", column)
    # The radnja's lines join the one book there was
    op.drop_column("money_entries", "book")
    book.drop(bind, checkfirst=True)

    op.drop_column("money_categories", "expense_group")
    expense_group.drop(bind, checkfirst=True)
    # The added categories stay: lines may use them

    for column in ("date", "created_by_id", "account_id"):
        op.drop_index(op.f(f"ix_money_counts_{column}"), table_name="money_counts")
    op.drop_table("money_counts")

    # A refund was money out: it stays out, as an expense — in "Other
    # expense", not in the income category it gave back (an expense in an
    # income category would be refused by the first version's rules)
    if bind.scalar(sa.text("SELECT count(*) FROM money_entries WHERE kind = 'refund'")):
        other = bind.scalar(
            sa.text(
                "SELECT id FROM money_categories WHERE direction = 'expense' "
                "AND lower(name) = 'other expense' ORDER BY archived, sort_order LIMIT 1"
            )
        )
        if other is None:
            other = uuid.uuid4()
            bind.execute(
                sa.text(
                    "INSERT INTO money_categories "
                    "(id, name, direction, icon, color, archived, sort_order) "
                    "VALUES (:id, 'Other expense', 'expense', 'i-lucide-circle-minus', "
                    "'neutral', false, (SELECT COALESCE(MAX(sort_order), 0) + 1 "
                    "FROM money_categories WHERE direction = 'expense'))"
                ),
                {"id": other},
            )
        bind.execute(
            sa.text("UPDATE money_entries SET category_id = :c WHERE kind = 'refund'"),
            {"c": other},
        )
    _recreate_enum(
        "money_entry_kind", ["income", "expense", "transfer"], "money_entries", "kind", "expense"
    )
    _recreate_enum(
        "money_account_kind", ["cash", "bank", "other"], "money_accounts", "kind", "other"
    )
