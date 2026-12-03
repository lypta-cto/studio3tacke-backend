"""studio v1: group bookings, moves, course blocks, events, services, vouchers, sales

- Programs: kinds `event` and `service` join `workshop` and `course`; an
  event's type; a child price; a course's `classes_per_block` (4 for every
  course already in the book).
- Sessions: `rescheduled_from`, where a session with people on it was first
  planned.
- Bookings become group orders: seats (adults, children, and the cancelled
  ones), price per adult and per child, a discount, the total, whether the
  payer is one of the seats, `marked_paid` (settled with no line in the
  book), and the course block a class belongs to. Every existing booking is
  one adult at its old price: `adult_price` = `total` = `price`, and
  `marked_paid` where it was paid with no Money line. (Paid *with* a line
  stays paid through that line — the next revision points it at the booking
  — and its total is the line's amount: less than the price is a discount,
  more raises the price, no price makes it a lump sum.)
- New: booking attendees, booking moves, course blocks (enrollments) and
  their members, vouchers, sales points, products and sales.

Revision ID: 44d98ed60ad5
Revises: 14176e6807f8
Create Date: 2026-12-03 15:01:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "44d98ed60ad5"
down_revision: str | None = "14176e6807f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

event_type = postgresql.ENUM("team_building", "birthday", "other", name="studio_event_type")


def _existing(name: str) -> postgresql.ENUM:
    """An enum type that is already in the database."""
    return postgresql.ENUM(name=name, create_type=False)


def _timestamps() -> list[sa.Column]:
    return [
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
    ]


def upgrade() -> None:
    bind = op.get_bind()

    # --- Programs. ADD VALUE commits with the migration; nothing below uses
    # the new values, so it can run inside the same transaction.
    op.execute("ALTER TYPE studio_program_kind ADD VALUE IF NOT EXISTS 'event'")
    op.execute("ALTER TYPE studio_program_kind ADD VALUE IF NOT EXISTS 'service'")
    event_type.create(bind, checkfirst=True)
    op.add_column(
        "studio_programs", sa.Column("event_type", _existing("studio_event_type"), nullable=True)
    )
    op.add_column(
        "studio_programs",
        sa.Column("child_price", sa.Numeric(precision=12, scale=2), nullable=True),
    )
    op.add_column("studio_programs", sa.Column("classes_per_block", sa.Integer(), nullable=True))
    op.execute("UPDATE studio_programs SET classes_per_block = 4 WHERE kind = 'course'")

    # --- Sessions
    op.add_column(
        "studio_sessions",
        sa.Column("rescheduled_from", sa.DateTime(timezone=True), nullable=True),
    )

    # --- Course blocks (before bookings point at them)
    op.create_table(
        "studio_enrollments",
        sa.Column("program_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("classes_per_block", sa.Integer(), nullable=False),
        sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("discount_amount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("discount_percent", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("total", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column(
            "status",
            sa.Enum("active", "finished", "cancelled", name="studio_enrollment_status"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["client_id"], ["studio_clients.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["program_id"], ["studio_programs.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_studio_enrollments_client_id"), "studio_enrollments", ["client_id"], unique=False
    )
    op.create_index(
        op.f("ix_studio_enrollments_program_id"), "studio_enrollments", ["program_id"], unique=False
    )
    op.create_index(
        op.f("ix_studio_enrollments_starts_on"), "studio_enrollments", ["starts_on"], unique=False
    )
    op.create_table(
        "studio_enrollment_members",
        sa.Column("enrollment_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["studio_clients.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["enrollment_id"], ["studio_enrollments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("enrollment_id", "client_id", name="uq_studio_enrollment_member"),
    )
    op.create_index(
        op.f("ix_studio_enrollment_members_client_id"),
        "studio_enrollment_members",
        ["client_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_studio_enrollment_members_enrollment_id"),
        "studio_enrollment_members",
        ["enrollment_id"],
        unique=False,
    )

    # --- Bookings become group orders; every row so far is one adult
    op.add_column(
        "studio_bookings",
        sa.Column("payer_attends", sa.Boolean(), server_default="true", nullable=False),
    )
    for column in ("adults", "children", "cancelled_adults", "cancelled_children"):
        op.add_column(
            "studio_bookings",
            sa.Column(
                column,
                sa.Integer(),
                server_default="1" if column == "adults" else "0",
                nullable=False,
            ),
        )
    for column in ("adult_price", "child_price", "discount_amount", "total"):
        op.add_column(
            "studio_bookings", sa.Column(column, sa.Numeric(precision=12, scale=2), nullable=True)
        )
    op.add_column(
        "studio_bookings",
        sa.Column("discount_percent", sa.Numeric(precision=5, scale=2), nullable=True),
    )
    op.add_column(
        "studio_bookings",
        sa.Column("marked_paid", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("studio_bookings", sa.Column("enrollment_id", sa.Uuid(), nullable=True))
    op.add_column(
        "studio_bookings",
        sa.Column("is_makeup", sa.Boolean(), server_default="false", nullable=False),
    )
    op.execute(
        "UPDATE studio_bookings SET adult_price = price, total = price, "
        "marked_paid = (paid AND money_entry_id IS NULL)"
    )
    # Paid through a line: what was paid is what it cost — so a booking paid
    # 3 500 at a price of 4 000 does not turn "partly paid". Less than the
    # price is a discount, more raises the price, no price is a lump sum.
    op.execute(
        "UPDATE studio_bookings b SET total = e.amount, "
        "adult_price = CASE WHEN b.adult_price IS NOT NULL AND e.amount > b.adult_price "
        "THEN e.amount ELSE b.adult_price END, "
        "discount_amount = CASE WHEN b.adult_price IS NOT NULL AND e.amount < b.adult_price "
        "THEN b.adult_price - e.amount ELSE NULL END "
        "FROM money_entries e WHERE b.paid AND b.money_entry_id = e.id "
        "AND e.kind = 'income' AND e.currency = b.currency"
    )
    # The model sets it on every insert; the default was only for the rows above
    op.alter_column("studio_bookings", "marked_paid", server_default=None)
    op.create_index(
        op.f("ix_studio_bookings_enrollment_id"), "studio_bookings", ["enrollment_id"], unique=False
    )
    op.create_foreign_key(
        "studio_bookings_enrollment_id_fkey",
        "studio_bookings",
        "studio_enrollments",
        ["enrollment_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_column("studio_bookings", "paid")
    op.drop_column("studio_bookings", "price")

    op.create_table(
        "studio_booking_attendees",
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("child", sa.Boolean(), nullable=False),
        sa.Column("status", _existing("studio_booking_status"), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["booking_id"], ["studio_bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["studio_clients.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("booking_id", "client_id", name="uq_studio_booking_attendee"),
    )
    op.create_index(
        op.f("ix_studio_booking_attendees_booking_id"),
        "studio_booking_attendees",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_studio_booking_attendees_client_id"),
        "studio_booking_attendees",
        ["client_id"],
        unique=False,
    )
    op.create_table(
        "studio_booking_moves",
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("from_session_id", sa.Uuid(), nullable=True),
        sa.Column("to_session_id", sa.Uuid(), nullable=True),
        sa.Column("from_starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("to_starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["booking_id"], ["studio_bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["from_session_id"], ["studio_sessions.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["to_session_id"], ["studio_sessions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("booking_id", "from_session_id", "to_session_id"):
        op.create_index(
            op.f(f"ix_studio_booking_moves_{column}"),
            "studio_booking_moves",
            [column],
            unique=False,
        )

    # --- Sales points, products, sales
    op.create_table(
        "studio_sales_points",
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "kind", sa.Enum("studio", "shop", name="studio_sales_point_kind"), nullable=False
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "studio_products",
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "studio_sales",
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("kind", sa.Enum("product", "service", name="studio_sale_kind"), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=True),
        sa.Column("program_id", sa.Uuid(), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("total", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=True),
        sa.Column("sales_point_id", sa.Uuid(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["client_id"], ["studio_clients.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["product_id"], ["studio_products.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["program_id"], ["studio_programs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["sales_point_id"], ["studio_sales_points.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in (
        "client_id",
        "created_by_id",
        "date",
        "product_id",
        "program_id",
        "sales_point_id",
    ):
        op.create_index(op.f(f"ix_studio_sales_{column}"), "studio_sales", [column], unique=False)

    # --- Vouchers
    op.create_table(
        "studio_vouchers",
        sa.Column("code", sa.String(length=40), nullable=False),
        sa.Column("buyer_id", sa.Uuid(), nullable=False),
        sa.Column("recipient_id", sa.Uuid(), nullable=True),
        sa.Column("recipient_name", sa.String(length=160), nullable=True),
        sa.Column("program_kind", _existing("studio_program_kind"), nullable=True),
        sa.Column("program_id", sa.Uuid(), nullable=True),
        sa.Column("value", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("channel", _existing("studio_channel"), nullable=True),
        sa.Column("sold_on", sa.Date(), nullable=False),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column(
            "status",
            sa.Enum("sold", "redeemed", "expired", name="studio_voucher_status"),
            nullable=False,
        ),
        sa.Column("redeemed_on", sa.Date(), nullable=True),
        sa.Column("redeemed_booking_id", sa.Uuid(), nullable=True),
        sa.Column("redeemed_enrollment_id", sa.Uuid(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["buyer_id"], ["studio_clients.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["program_id"], ["studio_programs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["recipient_id"], ["studio_clients.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["redeemed_booking_id"], ["studio_bookings.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["redeemed_enrollment_id"], ["studio_enrollments.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
    )
    for column in (
        "buyer_id",
        "program_id",
        "recipient_id",
        "redeemed_booking_id",
        "redeemed_enrollment_id",
        "sold_on",
    ):
        op.create_index(
            op.f(f"ix_studio_vouchers_{column}"), "studio_vouchers", [column], unique=False
        )


def downgrade() -> None:
    bind = op.get_bind()

    op.drop_table("studio_vouchers")
    sa.Enum(name="studio_voucher_status").drop(bind, checkfirst=True)
    op.drop_table("studio_sales")
    sa.Enum(name="studio_sale_kind").drop(bind, checkfirst=True)
    op.drop_table("studio_products")
    op.drop_table("studio_sales_points")
    sa.Enum(name="studio_sales_point_kind").drop(bind, checkfirst=True)
    op.drop_table("studio_booking_moves")
    op.drop_table("studio_booking_attendees")

    # Bookings: one price again (the adult seat's), paid if settled by hand
    # or through a Money line (the line is back on the booking by now)
    op.add_column(
        "studio_bookings", sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=True)
    )
    op.add_column(
        "studio_bookings",
        sa.Column("paid", sa.Boolean(), server_default="false", nullable=False),
    )
    op.execute(
        "UPDATE studio_bookings SET price = adult_price, "
        "paid = (marked_paid OR money_entry_id IS NOT NULL)"
    )
    op.alter_column("studio_bookings", "paid", server_default=None)
    op.drop_constraint("studio_bookings_enrollment_id_fkey", "studio_bookings", type_="foreignkey")
    op.drop_index(op.f("ix_studio_bookings_enrollment_id"), table_name="studio_bookings")
    for column in (
        "is_makeup",
        "enrollment_id",
        "marked_paid",
        "total",
        "discount_percent",
        "discount_amount",
        "child_price",
        "adult_price",
        "cancelled_children",
        "cancelled_adults",
        "children",
        "adults",
        "payer_attends",
    ):
        op.drop_column("studio_bookings", column)

    op.drop_table("studio_enrollment_members")
    op.drop_table("studio_enrollments")
    sa.Enum(name="studio_enrollment_status").drop(bind, checkfirst=True)

    op.drop_column("studio_sessions", "rescheduled_from")

    op.drop_column("studio_programs", "classes_per_block")
    op.drop_column("studio_programs", "child_price")
    op.drop_column("studio_programs", "event_type")
    event_type.drop(bind, checkfirst=True)
    # Postgres cannot drop an enum value: events and services become
    # workshops, and the type is made again with the two old values
    op.execute("ALTER TYPE studio_program_kind RENAME TO studio_program_kind_v1")
    op.execute("CREATE TYPE studio_program_kind AS ENUM ('workshop', 'course')")
    op.execute(
        "ALTER TABLE studio_programs ALTER COLUMN kind TYPE studio_program_kind USING "
        "(CASE WHEN kind::text IN ('workshop', 'course') THEN kind::text ELSE 'workshop' END)"
        "::studio_program_kind"
    )
    op.execute("DROP TYPE studio_program_kind_v1")
