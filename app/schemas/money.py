"""Money — accounts, categories, entries and the month's sums."""

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.money import AccountKind, Book, Direction, EntryKind, ExpenseGroup
from app.schemas.common import Currency, PositiveMoney


def _blank_is_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


# --- Accounts ---------------------------------------------------------------


class AccountFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: AccountKind | None = None
    currency: Currency | None = None
    # An overdrawn account opens below zero, so no lower bound here
    opening_balance: Decimal | None = Field(default=None, max_digits=12, decimal_places=2)
    opening_date: dt.date | None = None
    archived: bool | None = None
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class AccountCreate(AccountFields):
    name: str = Field(min_length=1, max_length=120)


class AccountUpdate(AccountFields):
    """A PATCH changes only what it names."""


class AccountRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: AccountKind
    currency: str
    opening_balance: Decimal
    opening_date: dt.date
    archived: bool
    sort_order: int

    @field_serializer("opening_balance")
    def _number(self, value: Decimal) -> float:
        return float(value)


# --- Categories -------------------------------------------------------------


class CategoryFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    direction: Direction | None = None
    color: str | None = Field(default=None, max_length=30)
    icon: str | None = Field(default=None, max_length=60)
    # Expense categories only; a new expense category without one is `other`
    group: ExpenseGroup | None = None
    archived: bool | None = None
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class CategoryCreate(CategoryFields):
    name: str = Field(min_length=1, max_length=120)
    direction: Direction


class CategoryUpdate(CategoryFields):
    """A PATCH changes only what it names."""


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    direction: Direction
    color: str | None
    icon: str | None
    group: ExpenseGroup | None
    archived: bool
    sort_order: int


# --- Entries ----------------------------------------------------------------


class EntryFields(BaseModel):
    date: dt.date | None = None
    kind: EntryKind | None = None
    amount: PositiveMoney | None = None
    currency: Currency | None = None
    # A card charge in another currency: what it was in (shown, not summed);
    # `amount` is then what left the account, in its currency
    original_amount: PositiveMoney | None = None
    original_currency: Currency | None = None
    account_id: uuid.UUID | None = None
    to_account_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    counterparty: str | None = Field(default=None, max_length=255)
    note: str | None = Field(default=None, max_length=2000)
    needs_invoice: bool | None = None
    book: Book | None = None
    # Who paid (a client profile) and, for a payout, which of the team
    client_id: uuid.UUID | None = None
    team_member_id: uuid.UUID | None = None
    # What an income line or a refund pays for — at most one
    booking_id: uuid.UUID | None = None
    enrollment_id: uuid.UUID | None = None
    voucher_id: uuid.UUID | None = None
    sale_id: uuid.UUID | None = None
    # The session (an event) an expense was spent on
    session_id: uuid.UUID | None = None

    @field_validator("counterparty", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class EntryCreate(EntryFields):
    """A missing date is today in Belgrade; a missing currency the account's;
    a missing book the studio's."""

    kind: EntryKind
    amount: PositiveMoney
    account_id: uuid.UUID


class EntryUpdate(EntryFields):
    """A PATCH changes only what it names; the result must still follow the rules."""


class EntryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    date: dt.date
    kind: EntryKind
    amount: Decimal
    currency: str
    original_amount: Decimal | None
    original_currency: str | None
    account_id: uuid.UUID
    to_account_id: uuid.UUID | None
    category_id: uuid.UUID | None
    counterparty: str | None
    note: str | None
    needs_invoice: bool
    book: Book
    client_id: uuid.UUID | None
    team_member_id: uuid.UUID | None
    booking_id: uuid.UUID | None
    enrollment_id: uuid.UUID | None
    voucher_id: uuid.UUID | None
    sale_id: uuid.UUID | None
    session_id: uuid.UUID | None
    # Set on an adjustment: the count it is the difference of. Such a line
    # is not income or expense (it corrects the balance)
    count_id: uuid.UUID | None
    created_by_id: uuid.UUID | None
    created_at: dt.datetime
    updated_at: dt.datetime
    # On a write only: worth telling her, e.g. more was paid than was due
    warning: str | None = None

    @field_serializer("amount", "original_amount")
    def _number(self, value: Decimal | None) -> float | None:
        return None if value is None else float(value)


class Counterparty(BaseModel):
    """A name she has typed before, with what it was last used for — picking
    "Lara" can fill in Workshop and the cash jar."""

    name: str
    uses: int
    last_date: dt.date
    last_kind: EntryKind
    last_category_id: uuid.UUID | None
    last_account_id: uuid.UUID


# --- Sums -------------------------------------------------------------------


class AccountMonth(BaseModel):
    """One account in one currency over one month. Opening is the opening
    balance plus every movement before the month; closing adds the month.

    Balances are physical — the jar holds both books' money — so
    `other_books` is what the other book's lines moved (signed), and
    closing = opening + income − expense + transfers in − transfers out +
    other_books + adjustments. `income` is already net of `refunds`;
    `adjustments` are the count differences (signed), in neither."""

    account_id: uuid.UUID
    name: str
    kind: AccountKind
    archived: bool
    currency: str
    opening: float
    income: float
    refunds: float
    expense: float
    transfers_in: float
    transfers_out: float
    other_books: float
    adjustments: float
    closing: float


class CurrencyTotals(BaseModel):
    """`income` is net of `refunds`; `net` = income − expense (the book's
    result); `payouts` is the expenses in the payouts group (wages and the
    profit split — inside `expense`), `net_before_payouts` = net + payouts,
    what the studio earned before the team took its share; `closing` is
    physical (every book)."""

    currency: str
    opening: float
    income: float
    refunds: float
    expense: float
    net: float
    payouts: float
    net_before_payouts: float
    other_books: float
    # Count differences (signed): they move the balance and are in neither
    # income nor expense — "Count differences" on their own
    adjustments: float
    closing: float


class CategoryMonth(BaseModel):
    category_id: uuid.UUID
    name: str
    direction: Direction
    color: str | None
    icon: str | None
    group: ExpenseGroup | None
    currency: str
    # Income categories: net of refunds
    amount: float
    count: int
    # Of the month's income (or expenses) in that currency, 0–1
    share: float


class GroupMonth(BaseModel):
    """Expenses of one group in one currency."""

    group: ExpenseGroup
    currency: str
    amount: float
    count: int
    share: float


class CurrencyAmount(BaseModel):
    currency: str
    amount: float


class PayoutMonth(BaseModel):
    """Payout lines of the month per team member (null: not assigned)."""

    team_member_id: uuid.UUID | None
    name: str
    currency: str
    amount: float
    count: int


class InvoiceTotals(BaseModel):
    currency: str
    amount: float
    count: int


class MonthSummary(BaseModel):
    month: str
    book: Book
    start: dt.date
    end: dt.date  # the last day of the month
    accounts: list[AccountMonth]
    totals: list[CurrencyTotals]
    categories: list[CategoryMonth]
    groups: list[GroupMonth]
    # The marketing group on its own: "how much goes into marketing"
    marketing: list[CurrencyAmount]
    payouts: list[PayoutMonth]
    # Income marked "needs invoice" this month (for Fakturify, later)
    to_invoice: list[InvoiceTotals]
    entry_count: int


class FlowTotals(BaseModel):
    """Like the month's totals: income net of refunds, expenses, net, the
    payouts in them and the net before them; count differences apart."""

    currency: str
    income: float
    expense: float
    net: float
    payouts: float
    net_before_payouts: float
    adjustments: float


class YearMonth(BaseModel):
    month: str
    totals: list[FlowTotals]


class YearSummary(BaseModel):
    year: int
    book: Book
    months: list[YearMonth]
    totals: list[FlowTotals]


# --- Balance and counts ---------------------------------------------------------


class CountBrief(BaseModel):
    id: uuid.UUID
    date: dt.date
    counted: float
    expected: float
    difference: float


class AccountBalance(BaseModel):
    account_id: uuid.UUID
    name: str
    kind: AccountKind
    archived: bool
    currency: str
    balance: float
    # The last count of this account in this currency, on or before the date
    last_count: CountBrief | None = None


class BalanceTotals(BaseModel):
    """Cash = the jar and wallets; bank = bank accounts; other = the rest."""

    currency: str
    cash: float
    bank: float
    other: float
    total: float


class Balance(BaseModel):
    """Where the money is at the end of `date` — every book (it is physical)."""

    date: dt.date
    accounts: list[AccountBalance]
    totals: list[BalanceTotals]


class CountCreate(BaseModel):
    """A missing date is today; a missing currency the account's."""

    account_id: uuid.UUID
    # An overdrawn bank account counts below zero
    counted: Decimal = Field(max_digits=12, decimal_places=2)
    date: dt.date | None = None
    currency: Currency | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class CountRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    account_name: str
    date: dt.date
    currency: str
    counted: float
    expected: float
    # counted − expected: above zero more was there than the book said
    difference: float
    note: str | None
    # The adjustment line written for the difference (none when it matched)
    entry: EntryRead | None
    created_at: dt.datetime
