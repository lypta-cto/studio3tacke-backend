"""
Money — the studio's cash book.

Milica keeps it today as running lines in her phone's Notes ("+8000 radionica",
"-3100 reklame", "podigla 10000", "vraćeno u teglu"). Every line becomes an
entry: money in, money out, or money moved between two of her own places (the
cash jar, the bank account, her wallet). Balances are never stored — they are
the opening balance plus every entry since, worked out in
`app/services/money.py`.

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
    OTHER = "other"  # her wallet, a card, anything else


class Direction(enum.StrEnum):
    INCOME = "income"
    EXPENSE = "expense"


class EntryKind(enum.StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    # Her own money changing place: "podigla" (bank → jar), "vraćeno u
    # teglu". Moves a balance, is neither income nor expense.
    TRANSFER = "transfer"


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

    # Whoever typed it; the line outlives the account that wrote it
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
