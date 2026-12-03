"""
Money — the studio's cash book.

Milica keeps it today as running lines in her phone's Notes ("+8000 radionica",
"-3100 reklame", "podigla 10000", "vraćeno u teglu"). Every line becomes an
entry: money in, money out, money given back (a refund), or money moved
between two of her own places (the cash jar, the bank account, her wallet).
Balances are never stored — they are the opening balance plus every entry
since, worked out in `app/services/money.py`.

v1 adds:

- **Books.** Every line is in the studio's book or the radnja's (Milica's sole
  proprietorship: its tax, its own costs). Accounts are physical places and
  hold both; profit is per book.
- **What a line pays for.** An income line (or a refund) may point at the
  booking, course block, voucher or sale it pays for; an expense at the
  session (an event) it was spent on and at the team member it paid out to.
- **Expense groups** on categories: fixed, variable, materials, marketing,
  payouts, other.
- **Counts.** "5 Apr: counted 74 000" — a count of an account on a day; the
  difference from what the book expected is written as an adjustment line
  that points back at the count.

Workspace-wide rows: there is one studio, so no owner column.
"""

import datetime as dt
import enum
import uuid
from decimal import Decimal

from sqlalchemy import Boolean, Date, Enum, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


def _enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    return Enum(enum_cls, name=name, values_callable=lambda cls: [m.value for m in cls])


class AccountKind(enum.StrEnum):
    CASH = "cash"  # the jar in the studio ("tegla")
    BANK = "bank"  # the current account ("račun")
    WALLET = "wallet"  # cash Milica holds for the studio ("27 u novčaniku")
    OTHER = "other"  # a card, anything else


class Direction(enum.StrEnum):
    INCOME = "income"
    EXPENSE = "expense"


class EntryKind(enum.StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    # Her own money changing place: "podigla" (bank → jar), "vraćeno u
    # teglu". Moves a balance, is neither income nor expense.
    TRANSFER = "transfer"
    # Money given back to a customer ("one couldn't come, we refunded her
    # 4000"). Leaves the account and reduces the income of its (income)
    # category — never a silent edit of the payment.
    REFUND = "refund"


class Book(enum.StrEnum):
    STUDIO = "studio"  # the studio's own book — every view starts here
    RADNJA = "radnja"  # Milica's sole proprietorship: its tax, its own costs


class ExpenseGroup(enum.StrEnum):
    """How she reads her expenses — "how much goes into marketing"."""

    FIXED = "fixed"  # rent, the radnja's tax
    VARIABLE = "variable"  # electricity, kiln firing costs
    MATERIALS = "materials"  # clay, glazes, tools, supplies (dm, Pepco, Temu, Jysk…)
    MARKETING = "marketing"  # ads, promotion, business cards, print
    PAYOUTS = "payouts"  # to Milica, Tijana, Stefan: wages and profit split
    OTHER = "other"


class MoneyAccount(UUIDMixin, TimestampMixin, Base):
    """A place money sits: the cash jar, the bank account, a wallet.

    `currency` is the account's own: the opening balance is in it and new
    entries start in it. An entry in another currency (50 EUR in the jar) is
    still allowed — the account then shows a balance per currency, never
    converted.
    """

    __tablename__ = "money_accounts"

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[AccountKind] = mapped_column(
        _enum(AccountKind, "money_account_kind"), default=AccountKind.CASH, nullable=False
    )
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)

    # What was in it on the day the book starts. Entries before that day are
    # refused (they would be counted twice).
    opening_balance: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0, nullable=False)
    opening_date: Mapped[dt.date] = mapped_column(Date, nullable=False)

    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class MoneyCategory(UUIDMixin, TimestampMixin, Base):
    """What money came in for or went out on: Workshop, Rent, Ads… Seeded in
    English, renamed freely; archived rather than deleted once in use."""

    __tablename__ = "money_categories"

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    direction: Mapped[Direction] = mapped_column(
        _enum(Direction, "money_direction"), nullable=False
    )
    # Optional decoration: a Tailwind palette name ("emerald") and a lucide icon
    color: Mapped[str | None] = mapped_column(String(30))
    icon: Mapped[str | None] = mapped_column(String(60))
    # Expense categories only: the group the month breaks down by
    group: Mapped[ExpenseGroup | None] = mapped_column(
        "expense_group", _enum(ExpenseGroup, "money_expense_group")
    )

    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class MoneyEntry(UUIDMixin, TimestampMixin, Base):
    """One line of the cash book.

    The amount is always positive; `kind` says which way it went. A transfer
    leaves `account_id` and lands in `to_account_id`, in the same currency,
    and has no category. The rules live in `app/services/money.py`.
    """

    __tablename__ = "money_entries"

    date: Mapped[dt.date] = mapped_column(Date, index=True, nullable=False)
    kind: Mapped[EntryKind] = mapped_column(_enum(EntryKind, "money_entry_kind"), nullable=False)

    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    # A card charge in another currency ("-40e reklame" on the bank account):
    # `amount` is what left the account, in its currency; this is what the
    # charge was in. Shown, never summed.
    original_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    original_currency: Mapped[str | None] = mapped_column(String(3))

    # RESTRICT: an account with history cannot vanish — archive it instead
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("money_accounts.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    to_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("money_accounts.id", ondelete="RESTRICT"), index=True
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("money_categories.id", ondelete="RESTRICT"), index=True
    )

    # Who paid or was paid, as she writes it: "Lara", "Tijana", "Mezulić"
    counterparty: Mapped[str | None] = mapped_column(String(255), index=True)
    note: Mapped[str | None] = mapped_column(Text)

    # A company paid ("firma vaučer", "tim bilding"): an invoice is owed from
    # Fakturify. Only a flag for now — nothing is sent anywhere.
    needs_invoice: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    book: Mapped[Book] = mapped_column(
        _enum(Book, "money_book"), default=Book.STUDIO, server_default="studio", nullable=False
    )

    # Who paid (or was paid back), as a client profile. The counterparty
    # text stays what is shown in the ledger.
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True
    )
    # A payout: which of the team it went to
    team_member_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("team_members.id", ondelete="RESTRICT"), index=True
    )

    # What an income line (or a refund) pays for — at most one of these.
    # SET NULL: the line is the money and outlives what it was for.
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_bookings.id", ondelete="SET NULL"), index=True
    )
    enrollment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_enrollments.id", ondelete="SET NULL"), index=True
    )
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_vouchers.id", ondelete="SET NULL"), index=True
    )
    sale_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_sales.id", ondelete="SET NULL"), index=True
    )
    # An expense spent on a session — an event's materials, a team
    # building's lunch — so the event shows what it earned
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_sessions.id", ondelete="SET NULL"), index=True
    )
    # The count this line is the difference of (an adjustment). Such a line
    # moves the balance but is not income or expense: it corrects history.
    count_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("money_counts.id", ondelete="CASCADE"), index=True
    )

    # Whoever typed it; the line outlives the account that wrote it
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )


class MoneyCount(UUIDMixin, TimestampMixin, Base):
    """She counted an account on a day: "5.4. izbrojano 74000" — the balance
    was that at the end of the day. `expected` is what the book said then
    (every line up to that day, earlier counts included); the difference
    (counted − expected) is the adjustment line (`money_entries.count_id`).
    Both are worked out again whenever an earlier line or count changes
    (`app/services/money.py:recount`), whatever order they were typed in."""

    __tablename__ = "money_counts"

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("money_accounts.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    date: Mapped[dt.date] = mapped_column(Date, index=True, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    # An overdrawn bank account counts below zero
    counted: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    expected: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
