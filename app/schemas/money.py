"""Money — accounts, categories, entries and the month's sums."""

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.money import AccountKind, Direction, EntryKind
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
    archived: bool
    sort_order: int


# --- Entries ----------------------------------------------------------------


class EntryFields(BaseModel):
    date: dt.date | None = None
    kind: EntryKind | None = None
    amount: PositiveMoney | None = None
    currency: Currency | None = None
    account_id: uuid.UUID | None = None
    to_account_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    counterparty: str | None = Field(default=None, max_length=255)
    note: str | None = Field(default=None, max_length=2000)
    needs_invoice: bool | None = None

    @field_validator("counterparty", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class EntryCreate(EntryFields):
    """A missing date is today in Belgrade; a missing currency the account's."""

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
    account_id: uuid.UUID
    to_account_id: uuid.UUID | None
    category_id: uuid.UUID | None
    counterparty: str | None
    note: str | None
    needs_invoice: bool
    created_by_id: uuid.UUID | None
    created_at: dt.datetime
    updated_at: dt.datetime

    @field_serializer("amount")
    def _number(self, value: Decimal) -> float:
        return float(value)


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
    balance plus every movement before the month; closing adds the month."""

    account_id: uuid.UUID
    name: str
    kind: AccountKind
    archived: bool
    currency: str
    opening: float
    income: float
    expense: float
    transfers_in: float
    transfers_out: float
    closing: float


class CurrencyTotals(BaseModel):
    currency: str
    opening: float
    income: float
    expense: float
    net: float
    closing: float


class CategoryMonth(BaseModel):
    category_id: uuid.UUID
    name: str
    direction: Direction
    color: str | None
    icon: str | None
    currency: str
    amount: float
    count: int
    # Of the month's income (or expenses) in that currency, 0–1
    share: float


class InvoiceTotals(BaseModel):
    currency: str
    amount: float
    count: int


class MonthSummary(BaseModel):
    month: str
    start: dt.date
    end: dt.date  # the last day of the month
    accounts: list[AccountMonth]
    totals: list[CurrencyTotals]
    categories: list[CategoryMonth]
    # Income marked "needs invoice" this month (for Fakturify, later)
    to_invoice: list[InvoiceTotals]
    entry_count: int


class FlowTotals(BaseModel):
    currency: str
    income: float
    expense: float
    net: float


class YearMonth(BaseModel):
    month: str
    totals: list[FlowTotals]


class YearSummary(BaseModel):
    year: int
    months: list[YearMonth]
    totals: list[FlowTotals]
